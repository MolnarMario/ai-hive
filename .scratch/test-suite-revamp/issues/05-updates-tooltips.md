# Revamp tests: updates and tooltips

Status: ready-for-agent

Spec: `../spec.md`. Read it first.

This ticket owns these files. No other ticket edits them.

| File | Lines | Tests | Test time |
|---|---|---|---|
| `tests/smoke/updates.py` | 4277 | 11 | 72 s |
| `tests/smoke/tooltips.py` | 305 | 4 | 2 s |

## Leads

- `test_cli_native_migration` (785 lines), `test_self_update` (680) and `test_cli_auto_update` (600) are SPLIT candidates along their numbered sections. The parallel runner gains from the split, and a failure then names its area.
- `test_workspace_sync` takes 33 s, the slowest test in the suite, and it bounds the wall time of the whole run. After a split its parts run in parallel. Keep every check.
- `inspect.getsource` checks ("create_main_window does no install work") guard the rule that the suite's factory never runs installers. Keep them.

## Answer

## Comments
