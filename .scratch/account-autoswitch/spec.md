# Automatic account fallback

Status: ready-for-agent

## What the user wants

When an agent's account runs out of usage and another login of the same
provider still has room, AI Hive should move the work there on its own,
so every task carries on. That applies to agents and to their reviews.
Today the user has to notice, open a dialog and press a button, and
reviews are worse: they need a switch the user didn't know existed.

The user's words: "it's obvious that users basically want this to happen
on its own. switching the account should 'plug in' the account with
leftover usage so all the tasks can be continued if the initial account
is blocked by a usage limit being hit."

## What happens today (as of `1b25443`)

Read `app/account_fallback.py`'s module docstring first. In short:

- **Agents.** A cut-off (the limit latch, `TerminalAgent.is_limit_blocked`)
  calls `MainWindow._offer_account_switch` (`app/widgets/main_window.py`,
  search the name). It reads the other logins' usage off the GUI thread
  and, when one has room (`account_fallback.candidates`), shows
  `AccountSwitchDialog` (`app/widgets/account_switch_dialog.py`). Nothing
  moves until the user presses "Switch and continue", which runs
  `_fallback_switch`: same model when that login lists it, else the
  strongest it lists, then `_switch_agent_account` (stop and resume on the
  new login, conversation kept) and `_carry_on_after_switch` types the
  carry-on line. Gated by the `account_offer` option (on by default).
- **Switching back** is opt-in: `account_switch_back` (off by default),
  `_check_switch_backs`, record in `AgentSpec.switch_back`.
- **Reviews.** `aihive-review` (`app/reviewers.py`) runs a reviewer with
  the agent's own environment, so it uses the agent's login. With
  `review_account_fallback` on (OFF by default) AI Hive writes the
  provider's other logins into the agent's reviewers file
  (`reviewers.clean_accounts`, `_retry_on_accounts`) and the runner
  retries a reviewer that ran out of usage on them. Off, the review stops,
  leaves a limit note, and `app/review_limits.py` types the review command
  back in after the reset.
- **Options** live in Options > Accounts and integrations
  (`app/widgets/accounts_dialog.py`, `FALLBACK_OPTIONS`), saved in the
  session's `ui` block (`MainWindow.account_options`,
  `set_account_option`, the `ui.get("account_offer")` reads in the load).

How the user got stuck: Main (Plus) hit its 5 h limit, Go had 0% used and
was marked "New agents: yes". Their lane agent's review still ran on Main
three times. "New agents" only applies to agents started later, and the
review retry switch was off.

## The change (agreed with the user)

1. **Agents move by themselves.** Replace the offer with an automatic
   move. On a cut-off, when another login of that provider has room, AI
   Hive runs what "Switch and continue" runs today without asking: same
   model if that login lists it, else its strongest, same effort, then the
   carry-on line. One option controls it in Accounts and integrations,
   "Move an agent that runs out of usage to another account with room",
   ON by default. Off brings back today's offer dialog. Keep the
   `account_offer` key or migrate it (your call, but an existing session
   that has `account_offer: false` must not suddenly auto-move: treat an
   explicit false as off).
2. **Reviews retry on another login by default.** `review_account_fallback`
   defaults to ON. Again, an explicit saved `false` stays off.
3. **Switching back** stays as it is (opt-in). Your call whether the
   automatic move should record a switch-back using the option's value,
   as the dialog's checkbox default does today. It should.
4. **Tell the user what happened.** An automatic move must never be
   silent: a notice on the card (`agent.notice`, e.g. "[moved to the
   account Go: Main ran out of usage, resets 17:31]", plus the model when
   it changed), the existing `ACCOUNT-FALLBACK` audit line with an
   `auto=yes` field, and the event log entry the manual move makes, if
   any.

## Rules that must hold (read before coding)

- **CLAUDE.md changes with this.** Its Accounts invariant says "An
  account fallback only offers: an agent moves to another login on the
  user's Switch". The user has now decided otherwise. Update that bullet
  to: the move is automatic when the user's option is on (default on),
  never mid-turn (a cut-off agent is not mid-turn), and never while the
  user is typing in the card. Update `app/account_fallback.py`'s docstring
  ("THE USER DECIDES THE SWITCH") and README's feature text the same way.
  Do NOT touch the README check count or CHANGELOG (the integrator does).
- Every other Accounts rule still holds: never log out, never sign in
  over a login, never copy, write or delete a login file. A move only
  points the agent at another account folder (`accounts.HOME_VAR`).
- Gemini (agy) is never switched (`accounts.SWITCHABLE`).
- A login whose usage can't be read is not a target. Keep today's retry
  (`ACCOUNT_OFFER_TRIES`) for unreadable readings.
- No move while `_fallback_switch` would refuse today: carry-on already in
  flight (`_resume_pending`, `submit_in_flight`), Codex or Muse with no
  pinned `session_id` yet (retry a few seconds later instead of giving
  up), agent no longer blocked.
- Don't fight the plan-limit auto-continue. When an agent is moved, the
  limit ledger records RESUMED as `_fallback_switch` already does. Make
  sure the auto-continue doesn't also type into the moved agent.
- Don't ping-pong. If the target login is cut off too, the next cut-off
  may move the agent again to a third login with room, or back to the
  first only once its limit has reset. Never move twice for one cut-off
  (`_account_offer_seen` keys by `limit_cut_off_at`).
- Lanes: the agent's cwd and lane stay exactly as they are. A move is a
  restart in place (`_switch_agent_account`), which already respects this.
  Check that a laned agent's restart keeps its lane instructions and
  reviewers file.
- New persisted fields follow CLAUDE.md's three-part rule (dirty/save,
  `load_session_dict`, `SESSION_VERSION` + migration if the shape
  changes).
- No em dash in any user-visible string.

## Tests (tests/smoke/accounts.py, next to test_account_fallback_offer_and_switch_back)

Stub the usage readings and the worker. Never start a real CLI.

- Cut-off with another login that has room, option on (default): the
  agent moves with no dialog, same model when listed, else the
  strongest; a notice lands on the card; the audit line says `auto=yes`;
  the carry-on line is typed once.
- Option off: today's offer dialog appears and nothing moves on its own.
- A saved session with `account_offer: false` (or the migrated key) loads
  as off. A session without the key loads as on. Same for
  `review_account_fallback`.
- No login has room, or none can be read: nothing moves, the
  `ACCOUNT-OFFER-NONE` line is logged, unreadable readings retry.
- One cut-off moves the agent at most once.
- The user has a draft in the card: no move until it is sent or cleared
  (or no carry-on line typed into it, at minimum, as today).
- A new agent's reviewers file lists the other logins by default.

## Done when

- An agent cut off by its usage limit continues on another login with
  room by itself, the user sees a card notice saying where it went and
  why, and Accounts and integrations has the one switch to turn it off.
- `aihive-review` retries on another login by default.
- CLAUDE.md, the `account_fallback` docstring and README describe the new
  behavior.
- `tests\smoke_test.py --quick` passes, plus the new checks above.

## Comments
