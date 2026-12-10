# Revamp tests: the small modules

Status: ready-for-agent

Spec: `../spec.md`. Read it first.

This ticket owns these files. No other ticket edits them.

| File | Lines | Tests | Test time |
|---|---|---|---|
| `tests/smoke/reply_marks.py` | 1436 | 14 | 1 s |
| `tests/smoke/word_starts.py` | 648 | 10 | 2 s |
| `tests/smoke/board.py` | 790 | 9 | 2 s |
| `tests/smoke/runner.py` | 215 | 4 | 8 s |
| `tests/smoke/harness.py` | 345 | 0 | 0 s |
| `tests/smoke/e2e.py` | 390 | 2 | 0 s |

## Leads

- This ticket alone owns `harness.py`. If another ticket needs a shared helper, it asks here under Comments.
- `e2e.py`: read only, and change nothing but docstrings. Its timeouts guard close/reopen data loss.
- `reply_marks.py`: `test_reply_stamps_survive_a_reprojection` and `test_reply_stamps_survive_replaying_an_old_wipe` cover each other at 95-99%. Check whether their assertions differ.
- `word_starts.py`: the small tokenizer tests are fine as separate tests. Merge only if they really share a fixture.

## Answer

## Comments
