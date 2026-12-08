# Move agents from the pill menu

Status: needs-triage
Blocked by: 01

The pill menu that shipped (`PillAccountMenu`,
`app/widgets/pill_account_menu.py`) only sets where **new** agents start.
Moving agents that already run is in Accounts and integrations > Move
agents here. This adds that to the pill menu.

## Shape

One item per login under the picker, or one submenu: "Move N agents here"
for each login other agents of that provider run on. N counts across every
workspace (`MainWindow._account_agents`). It opens the existing agent
picker (`AccountsDialog._pick_agents`) rather than moving everyone at once,
since a move stops and resumes each agent.

## Rules it must keep

- Moving goes through `MainWindow._switch_agent_account` only, and
  inherits its refusals: mid-turn, a draft, `stop_would_lose`, STARTING or
  STOPPING, a lane change in flight.
- A stopped agent is not started: it records the new login for its next
  start (`_adopt_stopped`).
- Picking a login in the menu must still not move anyone. The two actions
  stay separate. The docstring of `pill_account_menu.py` ("ONLY THE
  DEFAULT MOVES") gets a line saying the move item is the exception, and
  why.
- Moving several agents on one login at once means several processes
  share one `auth.json`. Codex refresh tokens are single-use
  (`app/accounts.py` docstring), so consider starting the moved agents a
  few seconds apart.

## Why it waits for 01

Same gaps as 02: a bulk move hits an unrecorded conversation or a Codex
draft more often than a single move does.

## Tests

`tests/smoke/accounts.py`, next to `test_usage_pill_account_menu`: N
counts the right agents, the item opens the picker instead of moving, and
picking a login alone still moves nobody.
