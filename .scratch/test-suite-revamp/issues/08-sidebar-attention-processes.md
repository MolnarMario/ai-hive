# Revamp tests: sidebar, attention and processes

Status: ready-for-agent

Spec: `../spec.md`. Read it first.

This ticket owns these files. No other ticket edits them.

| File | Lines | Tests | Test time |
|---|---|---|---|
| `tests/smoke/sidebar.py` | 3076 | 34 | 17 s |
| `tests/smoke/attention.py` | 1997 | 19 | 3 s |
| `tests/smoke/processes.py` | 2464 | 28 | 29 s |

## Leads

- `processes.py`: the `test_bg_shell_*` cluster (9 tests) and the `test_winjob_*` tests overlap. `test_winjob_assign_failure_is_reported` takes 10.6 s; see whether a stub can stand in for the real wait without losing the check.
- `attention.py`: the waiting, busy and hook tests (`test_agent_waiting`, `test_agent_hook_waiting`, `test_agent_busy_activity`, `test_input_echo_not_busy`) are each mostly covered by another. Read them together.
- `sidebar.py`: the category tests (`test_sidebar_categories`, `test_category_*`, `test_manager_categories_persist`) and the reorder tests may merge per feature.

## Answer

## Comments
