# Per-agent account button on the card

Status: needs-triage
Blocked by: 01

Today an agent that exists can only be moved to another login from
Accounts and integrations > Move agents here, by picking it from a list
(`AccountsDialog.move_agents`, `_pick_agents`). A quicker way would be on
the agent itself.

## Where it goes

Not a right-click menu. The card's header had one and it was removed
because users forgot it existed (`_CardHeader` docstring, "There is
no right-click menu any more", `app/widgets/terminal_card.py`). Per-agent
actions live in the hover tray (`_HeaderTools`). Add an Account button
there, shown only for a switchable provider (`accounts.SWITCHABLE`) with
more than one login, that opens a small menu of that provider's logins with
the current one ticked.

## What it reuses

- The rows can come from `PillAccountMenu` (`app/widgets/pill_account_menu.py`)
  or share its `row_text`, so a login reads the same in both menus. The
  usage cache is `MainWindow._pill_usage` (`PILL_USAGE_TTL_S`), filled by
  `_read_pill_usages`. Reuse it so the two menus don't read the usage
  endpoint twice.
- A pick calls `MainWindow._switch_agent_account(ws_id, agent, account_id)`
  and shows its "why not" string on the card when it refuses.
- `accounts.login_known` for the "not signed in" note, as the pill menu
  does.

## Why it waits for 01

A one-click move makes the gaps in 01 much easier to hit: an unrecorded
Codex or Muse conversation starting fresh, a Codex draft lost, the wrong
model on the new login.

## Tests

`tests/smoke/accounts.py`, next to `test_switch_agent_account_flow`: the
button shows only with a second login, a pick moves a stopped agent, and a
refusal is shown, not swallowed.
