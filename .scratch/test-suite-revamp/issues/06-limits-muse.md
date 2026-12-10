# Revamp tests: limits and muse

Status: ready-for-agent

Spec: `../spec.md`. Read it first.

This ticket owns these files. No other ticket edits them.

| File | Lines | Tests | Test time |
|---|---|---|---|
| `tests/smoke/limits.py` | 3555 | 17 | 35 s |
| `tests/smoke/muse.py` | 822 | 8 | 0 s |

## Leads

- `test_limit_detection_hardening` is "one check per finding" of an audit. Retitle its checks by behavior and split it if its sections are independent.
- Many tests feed screen text fixtures for one detector. Look for table-driven merges where the fixture shape is the same.
- Usage-limit handling and auto-continue are user-facing reliability features. Use mutation checks on every REWRITE.

## Answer

## Comments
