# Revamp tests: the small modules

Status: claimed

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

### Baseline (before)

| Module | Tests | Checks | Lines | `-m` seconds |
|---|---|---|---|---|
| reply_marks | 14 | 145 | 1435 | 3 |
| word_starts | 10 | 100 | 647 | 4 |
| board | 9 | 96 | 789 | 4 |
| runner | 4 | 28 | 214 | 8 |
| harness | 0 | 0 | 344 | - |
| e2e | 2 | 27 (static) | 389 | not run (real claude) |

Checks exclude the runner's own "suite: no test launched a real AI CLI" line.

### Verdict table (written before editing)

| Module | Test | Verdict | Reason |
|---|---|---|---|
| reply_marks | test_reply_marks_need_a_submitted_turn | TIGHTEN | `a._resume_attempt = True` simulates nothing: the settle guard is `_turn_open` (terminal_agent.py:3462), `_resume_attempt` only drives the fast-fail fallback (:4413). Drop it and the two private `_turn_open`/`_turn_mark_uid` checks; the observable check right after each covers the same thing. |
| reply_marks | test_reply_marks_recovered_after_reprint | KEEP | Recovery after a late reprint; the rescan budget is private but nothing public can see it. |
| reply_marks | test_reply_stamp_survives_a_reopen | TIGHTEN | Behavior is current. Docstring drops the version number. Under 300 lines and its sections share agents and cards, so no SPLIT. |
| reply_marks | test_reply_stamp_repaint_and_merge | KEEP | Repaint request and the merge slack are both live (`_STAMP_MERGE_SLACK`). |
| reply_marks | test_transcript_reply_times | TIGHTEN | Two checks are implied by the list equality checks above them (sidechain skipped, tool result does not end a turn). Fold them into the names. |
| reply_marks | test_recovered_prompts_are_cached | TIGHTEN | Read-count guarantee is right. A silent `return` without ConPTY becomes `harness.skip`. |
| reply_marks | test_reply_marks_recovered_from_transcript | TIGHTEN | Its footer-regex checks repeat inputs of test_reply_anchor_for_codex_and_gemini_screens exactly ("? for shortcuts", "← for agents", the "Cooked ... shell still running" footer). The one unique input ("✻ Worked for 16m 36s", no clock) moves into that test's loop. |
| reply_marks | test_reply_marks_inline | TIGHTEN | Docstring drops the removed-badge history. Checks stay, including the fixture-border guard. |
| reply_marks | test_reply_stamp_time_comes_from_stop_hook | KEEP | Stop hook time, live and through the manager. |
| reply_marks | test_reply_stamps_survive_a_reprojection | MERGE (survivor) | Takes in the old-wipe test below. |
| reply_marks | test_reply_stamps_survive_replaying_an_old_wipe | MERGE into test_reply_stamps_survive_a_reprojection | Same fixture (a running Claude agent and card at a projection width), same feature (a projection never drops the agent's marks), under 60 lines. The assertions differ: the first guards `_clear_for_projection`'s `_reprojecting` hold, this one the hold in `_replay_with_marks` over an ED 3 inside the replayed stream. Both halves survive the merge, and each gets a mutation check. |
| reply_marks | test_reply_anchor_for_codex_and_gemini_screens | KEEP | Gains the unique footer input from above. |
| reply_marks | test_codex_reply_times_from_rollout | KEEP | Rollout parsing, miss cache, race. |
| reply_marks | test_reply_times_option_toggle | KEEP | Switch, pixels, persistence through a real close and reopen. |
| word_starts | test_word_starts_token_rules | TIGHTEN | The `__import__("app.word_starts")` idiom becomes a plain import. |
| word_starts | test_word_starts_whole_row_and_wrap | KEEP | Separate feature (wrap, child bold) from the token rules; shares only the `_bolded` helper. |
| word_starts | test_word_starts_accents_and_wide | KEEP | Unicode cells; same reasoning. |
| word_starts | test_word_starts_option_toggle | REWRITE (one check) | "named Bionic reading and its tooltip says anchor" is copy. Checks meaning instead: label and every tooltip non-empty, the ON and OFF tooltips differ, no em dash. |
| word_starts | test_word_starts_paint | KEEP | Pixel equality with the child's own bold. |
| word_starts | test_word_starts_overlays | KEEP | Find overlay and cursor keep the prefix. |
| word_starts | test_word_starts_rows | KEEP | Wrap across rows and the view top; the cache bound is the guarantee. |
| word_starts | test_word_starts_spans_rest | KEEP | Head/rest spans and the row mask. |
| word_starts | test_word_starts_strength_paint | KEEP | Contrast levels by ink. |
| word_starts | test_word_starts_strength_option | KEEP | Contrast row, per-font levels, persistence. |
| board | test_board_rotation | TIGHTEN | "the first rotation's note says to read the archive only if needed" repeats the check before it: that check asserts the board gains `ARCHIVE_NOTE`, which holds the phrase (coordination.py:111). The new-board check of the same phrase stays (agent instruction). |
| board | test_board_pipe_rejects_bad_frames | KEEP | GUI-thread pipe safety. |
| board | test_board_roster_task | KEEP | Roster task column, no dirty on title, write only on change. |
| board | test_activity_panel_task_matches_board | KEEP | Panel task box vs board. |
| board | test_board_survives_hand_edits | KEEP | Data loss guard (log dropped on hand edit). |
| board | test_board_never_creates_the_project_folder | KEEP | Never recreate a renamed folder. |
| board | test_log_activity_is_scoped_to_the_workspace | KEEP | Invariant: log_activity only, scoped by AIHIVE_WS. |
| board | test_bridge_files_follow_the_store | KEEP | Guards the real app's mcp folder. |
| board | test_board_pipe_round_trip | TIGHTEN | A silent `return` without QtNetwork becomes `harness.skip`. |
| runner | test_parallel_runner | KEEP | Suite guard (never delete). |
| runner | test_drop_windows | KEEP | Suite guard. |
| runner | test_stale_temp_sweep | KEEP | Suite guard. |
| runner | test_sandbox_profile | KEEP | Suite guard: sandbox profile. |
| harness | (no tests) | KEEP | Sandbox profile and real-AI-launch guard; no change needed. |
| e2e | test_lifecycle_e2e | KEEP | Never touch; docstring already states the journey. |
| e2e | test_e2e_trust_dialog_accept | KEEP | Docstring states the behavior and the incident. |

## Comments
