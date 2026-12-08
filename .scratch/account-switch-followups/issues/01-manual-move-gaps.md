# Close the gaps in moving an agent by hand

Status: needs-triage

Moving an agent to another login by hand goes through
`MainWindow._switch_agent_account` (`app/widgets/main_window.py`). Today
only Accounts and integrations' "Move agents here" calls it this way
(`AccountsDialog.move_agents`). The automatic out-of-usage move wraps it
in `MainWindow._fallback_switch`, which guards more. The pill menu that
shipped (`_pick_pill_account`) never calls it: it only sets the default.
These gaps exist today, independent of the pill menu.

## 1. An unrecorded Codex or Muse conversation starts fresh

`_fallback_switch` refuses a Codex or Muse agent with no `spec.session_id`
("AI Hive has not seen this conversation's id yet"). The CLI picks the id,
and AI Hive records it a few seconds after the session is written.
`_switch_agent_account` has no such check, so a hand move in that window
restarts the agent as a new chat instead of resuming it.

Fix: move that check into `_switch_agent_account`, so every path has it.

## 2. A Codex draft is not seen, so a move can discard it

`_switch_agent_account` refuses while `card.has_draft()` is true. But
`TerminalView.has_draft` (`app/widgets/terminal_view.py`) only recognises
a prompt row starting with `_INPUT_PROMPTS = (">", "❯")`. Codex draws `›`,
so has_draft is always False for Codex, and a move stops the agent with the
typed text still in its box.

The same check guards the idle sleep and the account fallback's "never
while typing" rule (CLAUDE.md, Accounts), so those miss Codex drafts too.
Adding `›` touches every `_INPUT_PROMPTS` user (selection, click-to-place,
submit detection). Check that each still holds for Codex, and give the fix
its own regression check in `tests/smoke/terminal.py`.

## 3. The model is not adjusted for the new login

`_fallback_switch` picks a model the new login offers
(`account_fallback.fallback_model`, set with `manager.set_agent_model`
before the switch). A hand move keeps the agent's model, so it can land on
a login that doesn't offer it (a cheaper Codex plan), or one whose Opus week
is spent.

Fix options: reuse `fallback_model` in `_switch_agent_account`, or warn in
the move picker. Either way, say on the card which model it runs now.

## Related, not a bug

A hand move clears the agent's switch-back record (`switch_back`) on
purpose: a move the user made overrides the plan to move back.
