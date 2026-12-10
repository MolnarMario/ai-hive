# Revamp tests: sessions

Status: claimed

Spec: `../spec.md`. Read it first.

This ticket owns these files. No other ticket edits them.

| File | Lines | Tests | Test time |
|---|---|---|---|
| `tests/smoke/sessions.py` | 5918 | 47 | 32 s |

## Leads

- This module is mostly CLAUDE.md invariants (pinning, `--resume`, save audit, restore). Expect TIGHTEN, not DELETE.
- `test_persistence_resume` mixes four topics. Split it.
- The sleep tests (`test_sleep_*`, 8 tests) and the Grok/Gemini pin tests overlap heavily. Read them side by side.
- Many tests build full session dicts inline, including legacy keys (`is_orchestrator`, `assignment`, `auto_created`). One helper that builds a current-version terminal dict would remove hundreds of lines. Keep legacy dicts only in tests that are about migrating them.

## Answer

Baseline (before edits): `tests/smoke/sessions.py` 5917 lines, 47 tests, 627 checks, `-m sessions` 9 s, all green.

Progress: claimed and baselined only. Verdict table not written yet; no test edited.

## Comments
