# Revamp tests: lanes

Status: claimed

Spec: `../spec.md`. Read it first.

This ticket owns these files. No other ticket edits them.

| File | Lines | Tests | Test time |
|---|---|---|---|
| `tests/smoke/lanes.py` | 9292 | 71 | 256 s |

## Leads

- `lanes.py` alone is the largest ticket. Test names with no unique coverage: `test_lane_include_local_changes` (inside `test_lane_include_deletions`), `test_lane_ops_serial`, `test_lanes_gui_thread_git`, `test_lane_fetch_side_queue`, `test_lane_roster_columns`, `test_close_merged_agents_closes_the_whole_batch` (inside `test_close_merged_dont_ask_again`), `test_closing_many_cards_is_one_reflow`. Read them, don't assume.
- The per-provider lane tests (`test_codex_/gemini_/grok_/muse_lanes_get_*`) share a shape. Look for one table-driven test with per-provider rows where the differences allow it.
- About 110 exact-text checks on prompts live here. Most guard agent rules (keep them); copy-only ones go.
- The slow git tests (`test_task_done_*`, `test_landed_commit_core`, `test_lanes_landed_as_other_commits`, 10 to 15 s each) pin real git edge cases. Keep their checks. If they share a repo setup, sharing one fixture repo is fine, as long as each test stays independent.

## Answer

Baseline (before edits): `tests/smoke/lanes.py` 9292 lines, 71 tests,
1065 checks, `-m lanes` 48 s wall (8 workers, 2026-12-10).

Progress: claimed and baseline recorded. Verdict table and edits not
started (stopped on a usage limit).

## Comments
