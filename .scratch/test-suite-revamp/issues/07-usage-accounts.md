# Revamp tests: usage and accounts

Status: ready-for-agent

Spec: `../spec.md`. Read it first.

This ticket owns these files. No other ticket edits them.

| File | Lines | Tests | Test time |
|---|---|---|---|
| `tests/smoke/usage.py` | 3123 | 21 | 5 s |
| `tests/smoke/accounts.py` | 2606 | 22 | 13 s |

## Leads

- About 80 references to review rounds in `accounts.py`. Drop round narration from docstrings and check names.
- The accounts rules in CLAUDE.md (never logout, never write login files, Codex sandbox marker) are never-delete.
- `test_plan_usage` (380 lines, 67 checks) and `test_usage_poll_policy` (360, 62) are SPLIT candidates.
- The pill geometry tests (`test_usage_pill_*`, `test_usage_pills_*`) overlap. Read them together.

## Answer

## Comments
