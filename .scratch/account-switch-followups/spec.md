# Account switching: follow-ups to the usage pill menu

Status: needs-triage

## What shipped

Right-click on a usage pill opens a menu of that provider's logins with
each one's usage. Picking one sets the login **new** agents start on
(`accounts.Registry.active`, the same setting as Accounts and integrations'
"Use for new agents"). Running agents keep their own login and nothing
restarts. Gemini's menu only says agy has one login.

Where it lives:

- `app/widgets/pill_account_menu.py`: `PillAccountMenu`, `row_text`. The
  module docstring has the rules (only the default moves, the pill keeps
  reading Main, keyring logins).
- `app/widgets/main_window.py`: `MainWindow._open_pill_account_menu`
  (builds the menu, reuses an extra login's reading for
  `PILL_USAGE_TTL_S`), `_read_pill_usages` / `_on_pill_usages` (off-thread
  usage reads), `_pick_pill_account` (writes the default, then
  `AccountsDialog.reload_registry`).
- `app/widgets/ornaments.py`: `UsagePillBadge.contextMenuEvent` emits
  `accountMenuRequested`, and `MENU_HINT` ends every pill tooltip.
- `app/accounts.py`: `login_known` (None for a Codex login kept in the OS
  keyring).
- Tests: `tests/smoke/accounts.py` `test_usage_pill_account_menu`,
  `test_accounts_dialog_reloads_the_registry`.

## Why the pill keeps reading the Main login

The pill's reading is more than a readout. Claude's drives plan-limit
auto-continue, and Claude's and Codex's set the review-limit clock
(`MainWindow._review_spent_until`). Both assume the Main login, so pointing
a pill at another login would make those features act on the wrong one.

## Left out on purpose

Three tasks, in the order to do them. 01 comes first: 02 and 03 both call
`MainWindow._switch_agent_account`, and 01 fixes gaps in it.

- [01 Close the gaps in moving an agent by hand](issues/01-manual-move-gaps.md)
- [02 Per-agent account button on the card](issues/02-card-account-button.md)
- [03 Move agents from the pill menu](issues/03-pill-move-agents.md)

The findings come from a cross-check with Codex, Grok, Muse and Gemini on
2026-12-05, each one confirmed in the code.
