# Revamp tests: lanes

Status: done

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

| `tests/smoke/lanes.py` | Lines | Tests | Checks | `-m lanes` |
|---|---|---|---|---|
| Before | 9292 | 71 | 1065 | 48 s |
| After | 9231 | 70 | 1074 | 38 s |

The test count is 71 - 3 merged + 1 split off + 1 table test = 70. The
check count went up: the table test checks four providers each, and the
roster merge added a board.md check. The suite wall time is noisy here,
because up to ten other lanes run their own suites on this machine.
`-m lanes -j 1` passes (no hidden order dependence) and `--quick` passed
twice: 6508 passed, 0 failed both times (70 s and 66 s). The
module commit's body says 9237 lines and 106 s, from a run while the
machine was busy. The numbers in this table are the measured ones.

### Verdict table (written before any edit)

| # | Test | Verdict | Reason |
|---|---|---|---|
| 1 | test_agent_lanes_switch | TIGHTEN | Drop the private `bar._agent_lanes` reads: the button's checked state shows the same thing. |
| 2 | test_new_workspace_lanes_box | KEEP | Dialog and window behavior through public widgets, plus the clone path. |
| 3 | test_lanes_core | KEEP | Lane identity, creation, junction-safe removal and repair: CLAUDE.md lane invariants. |
| 4 | test_lane_ops_serial | MERGE | Takes in test_lane_fetch_side_queue: same LaneOps fixture, same feature (the per-repo queue). |
| 5 | test_lanes_persistence | TIGHTEN | Persisted-field invariant; docstring loses the version history. |
| 6 | test_lane_notices_wait_while_the_board_is_away | KEEP | Nothing public sees the skipped writes; it asserts the guarantee (no writes, then all). |
| 7 | test_lane_foreign_repo_at_lane_path | KEEP | A missing or foreign lane folder is never swapped or touched (data loss). |
| 8 | test_lanes_window | SPLIT | The New Agent dialog's per-kind tick section is independent: it becomes test_lane_dialog_tick_by_kind. |
| 9 | test_lane_awareness_core | KEEP | Overlap and conflict detection on real repos. |
| 10 | test_lane_hooks | TIGHTEN | Hook behavior and the exact pre-approved review command (contract); drop the "review finding" history and a local re-import. |
| 11 | test_lane_roster_columns | REWRITE + MERGE | Reads `board._render_roster`; rewritten through `update_roster` and roster.md, merged into test_lane_roster_file (same board fixture). |
| 12 | test_lane_file_map | KEEP | Lane paths fold to one repo row; no public view of the rows exists. |
| 13 | test_lane_service_window | TIGHTEN | Replace the fixed 0.4 s sleep with a bounded wait on the poll's own event. |
| 14 | test_lane_poll_folded_reads | KEEP | The folded reads must equal the separate reads, edge cases included. |
| 15 | test_lanes_no_upstream | KEEP | Lane branch upstream and no `--track`, `-D` or `--force`: CLAUDE.md invariant. |
| 16 | test_lanes_retire_busy | TIGHTEN | Lane removal invariant; use `harness.pump` and drop a local re-import. |
| 17 | test_lane_tick_edges_in_the_window | TIGHTEN | Behavior is right; check names lose the "lanes-fix" round prefix. |
| 18 | test_lanes_gui_thread_git | KEEP | No git on the GUI thread and no credential prompt; distinct inputs from test_lane_ops_serial. |
| 19 | test_lane_stop_nudge | KEEP | Stop-hook decision text is an agent instruction (contract). |
| 20 | test_lane_overlap_rounds | KEEP | Notice dedup per round, through the real hook subprocess. |
| 21 | test_lane_switch_off_sticks | TIGHTEN | Replace the fixed 1 s event loop with a bounded wait for lanes.json to say disabled. |
| 22 | test_lane_roster_file | MERGE | Target of #11; docstring covers both. |
| 23 | test_lane_include_local_changes | MERGE | Same .worktreeinclude `.env` fixture as #24; the two become one test. |
| 24 | test_lane_include_deletions | MERGE | Into #23 (named test_lane_include_local_changes). Docstring loses "A50" and "P2". |
| 25 | test_lane_refresh_keeps_local_files | TIGHTEN | Docstring loses "Review fix #2". |
| 26 | test_lane_link_scan_fails_closed | TIGHTEN | Junction invariant; docstring loses "Review fix #8". |
| 27 | test_lane_include_walk | KEEP | Pathspec exclusion of junction folders. |
| 28 | test_lane_fetch_side_queue | MERGE + REWRITE | Into #4; its 2.1 s of fixed sleeps become events (the fetch holds until the create's callback releases it). |
| 29 | test_lane_update_refused_while_working | TIGHTEN | Drop the exact switch-tooltip check (duplicate of #1's tooltip check, reason 4); rename the "lanes-37" checks. |
| 30 | test_integrator_lane_not_a_peer | KEEP | Integrator lane is nobody's overlap peer. |
| 31 | test_lane_scopes_model | KEEP | Toggle persistence and the live-map guard. |
| 32 | test_lane_scopes_window | TIGHTEN | The explainer check pins its copy; check that it opens, has text and no em dash. Docstring loses "Phase B". |
| 33 | test_restart_in_own_lane | KEEP | Restart in own lane ordering: CLAUDE.md invariant. |
| 34 | test_make_integrator_without_lane | KEEP | Integrator through Restart in own lane. |
| 35 | test_restored_laned_agent_without_pin_starts_fresh | KEEP | `--resume`, never `--continue`: invariant. |
| 36 | test_lanes_landed_as_other_commits | KEEP | Real git edge cases for lane retirement. |
| 37 | test_task_done_flag_core | KEEP | Task done flag: invariant. |
| 38 | test_task_done_is_verified | KEEP | Task done verification: invariant. |
| 39 | test_task_done_empty_flag_beside_other_empty_flags | KEEP | Task done flag edge case (patch-id collision). |
| 40 | test_task_done_merged_from_another_lane | KEEP | Task done flag edge case (foreign flag). |
| 41 | test_done_chip_follows_the_flagged_commit | KEEP | Chip state follows the flagged commit. |
| 42 | test_landed_commit_core | KEEP | Landed detection on real git. |
| 43 | test_close_merged_agents_from_integrator_chip | KEEP | Close merged agents gating. |
| 44 | test_close_merged_agents_closes_the_whole_batch | KEEP | Not a duplicate of #51: it drives the busy-after-reflow race, #51 does not. |
| 45 | test_task_done_waits_for_the_user | KEEP | Auto-ship and "never types into the integrator": invariant. |
| 46 | test_ship_lanes_from_integrator_chip | KEEP | Ship request and draft clearing; sections share one integrator state, so no split. |
| 47 | test_auto_ship_plan | KEEP | Pure auto-ship planning: invariant. |
| 48 | test_auto_ship_from_integrator_chip | KEEP | Over 300 lines, but each section builds on the auto-ship state the one before left: not independent, so no split. |
| 49 | test_ship_wakes_only_the_asleep_integrator | TIGHTEN | Comment loses "review fix #2". |
| 50 | test_ship_confirm_dont_ask_again | KEEP | Persisted UI choice. |
| 51 | test_close_merged_dont_ask_again | KEEP | Persisted UI choice, separate from #50's. |
| 52 | test_closing_many_cards_is_one_reflow | KEEP | Hidden-page skip and lone-close retile are inputs #53 never drives. |
| 53 | test_close_merged_fades_then_closes_in_one_reflow | KEEP | Fade then one retile through Close merged agents. |
| 54 | test_session_v7_drops_the_queue | TIGHTEN | `SESSION_VERSION == 7` fails on any later bump; assert the saved version is the current one (at least 7). Check names lose "v7:". |
| 55 | test_lane_uncommitted_notices | KEEP | The kept-lane message a user acts on. |
| 56 | test_repeat_last_agent | KEEP | Ctrl+Shift+T lane rule: invariant. |
| 57 | test_repeat_after_resume_starts_on_opus_high | TIGHTEN | Drop a redundant local `import json`. |
| 58 | test_lane_prompt | TIGHTEN | Agent instructions stay; drop tombstone clauses `smoke_test`, `pytest`, `README check count` (none in app/). |
| 59 | test_integrator_prompt | TIGHTEN | Drop the `smoke_test` tombstone clause. |
| 60 | test_codex_lanes_get_the_review | TIGHTEN | Shared-flow checks move to the new table test; drop the "written by" and "Opus" tombstone clauses. |
| 61 | test_gemini_lanes_get_the_review | TIGHTEN | Shared-flow checks to the table test; drop the single-lane ship check (duplicate of #60's, reason 4). |
| 62 | test_muse_lanes_get_their_rules_file | TIGHTEN | Shared-flow checks to the table test. |
| 63 | test_muse_lanes_carry_the_project_claude_md | TIGHTEN | Drop the "Edit CLAUDE.md" tombstone check (phrase in no app file). |
| 64 | test_grok_lanes_get_the_review | TIGHTEN | Shared-flow checks to the table test; drop the ship check (duplicate of #60's, reason 4). |
| new | test_provider_lanes_share_the_flow | REWRITE | One table over Codex, Gemini, Grok and Muse: merge, review, Task done order, REVIEW_RULES, named reviewers, no lane means no text, LANE_KINDS. |
| 65 | test_lane_menu_copies_branch_name | KEEP | Menu action through the real card. |
| 66 | test_reviewers_dialog_choice_grays_and_keeps_values | KEEP | Reviewer selection UI (invariant). Move for later. |
| 67 | test_reviewers_pick_persist_and_reach_the_runner | TIGHTEN | Reviewer selection invariant; comment loses "Sol review:". Move for later. |
| 68 | test_shared_lane_core | KEEP | Shared lanes are never each other's peer. |
| 69 | test_shared_lane_window | KEEP | Only the last agent's close retires a shared lane: invariant. |
| 70 | test_lane_diff_reads_what_the_lane_adds | KEEP | Diff of `<base>...HEAD` on real git. |
| 71 | test_view_changes_from_lane_chip | KEEP | View changes window through the chip. |

### DELETEs (checks only; no whole test was deleted)

| Check | Reason | Evidence |
|---|---|---|
| test_lane_update_refused_while_working: the switch tooltip's exact copy | 4 | test_agent_lanes_switch checks the same tooltip on the same button |
| test_gemini_lanes_get_the_review: the single-lane ship request | 4 | test_codex_lanes_get_the_review drives the same input; `MainWindow._type_ship` (app/widgets/main_window.py:8171) reads only `view.branch` and `view.done`, never the agent's kind. Gemini's batch check (a Codex and a Gemini lane) stays and now also checks the Gemini lane and the one-line text. |
| test_grok_lanes_get_the_review: the ship request | 4 | Same as above |
| test_lane_prompt: `smoke_test`, `pytest`, `README check count` not in the prompt | 2 | None of the three appears anywhere in app/ or main.py |
| test_integrator_prompt: `smoke_test` not in the prompt | 2 | Same (the `app/__init__` clause stays: that path is in app/mcp_server.py and app/self_update.py) |
| test_codex_lanes_get_the_review: `written by` and `Opus` not in the ship request | 2 | The per-author extra review pass is gone from `_type_ship`; the remaining "written by" hits in app/ are comments in unrelated modules |
| test_muse_lanes_carry_the_project_claude_md: "Edit CLAUDE.md" not in the rules | 2 | The phrase appears in no app file |

Kept on purpose: `codex review` and `claude -p` not in a lane prompt. Both
phrases still exist in app/ (reviewers.py, terminal_agent.py), and a lane
prompt naming one would break the "only the user picks reviewers" rule.
`sandbox keeps .git` stays as "only Codex is told", because the phrase is in
coordination.py:357.

### REWRITEs and their mutation checks

Each mutation was applied to app code, the named test run with `-k ... -j 1`,
the file restored, and `git diff --stat -- app main.py` came back empty.

| Rewritten test | Mutation | Result |
|---|---|---|
| test_lane_ops_serial (fetch side queue, events instead of 2.1 s of sleeps) | app/lane_ops.py: the fetch joins the repo's main FIFO (`qkey = job.key`) | FAIL `laneops: a create submitted while a fetch hangs finishes first` (`['fetch', 'create']`) |
| test_lane_roster_file (lane columns through `update_roster` and roster.md, not `_render_roster`) | app/coordination.py: lane columns never added | FAIL, 4 checks |
| test_provider_lanes_share_the_flow (table over 4 providers) | app/widgets/main_window.py: Grok left out of LANE_KINDS | FAIL `grok lane: ... may give it a lane` |
| test_provider_lanes_share_the_flow | app/coordination.py: REVIEW_RULES dropped from the provider lane text | FAIL for all four providers |
| test_lane_switch_off_sticks (bounded wait instead of a fixed 1 s) | app/lane_service.py: the disable write never retried | FAIL `lanes-off: once the hook lets go, lanes.json says disabled` |

### Unsure

- test_auto_ship_from_integrator_chip (about 356 lines) and
  test_ship_lanes_from_integrator_chip (about 292) are long. Each section
  builds on the state the one before it left, so I kept them whole rather
  than split them into tests that rebuild the same window.
- test_closing_many_cards_is_one_reflow has no unique branch coverage, but
  it drives inputs test_close_merged_fades_then_closes_in_one_reflow never
  does (a hidden page skipping the fade, a lone close retiling at once).
  KEEP.
- test_close_merged_agents_closes_the_whole_batch is not inside
  test_close_merged_dont_ask_again: only it simulates the reflow redraw
  that made every agent after the first read as busy. KEEP.

### App bugs found

None.

### Moves for later (files this ticket does not own)

- test_reviewers_dialog_choice_grays_and_keeps_values and
  test_reviewers_pick_persist_and_reach_the_runner test app/reviewers.py
  and the Reviewers dialog, not lanes: a reviewers module.
- test_closing_many_cards_is_one_reflow tests WorkspacePage's batched
  removal and fade, with no lane in it: the cards/workspace page module.
- The LaneChip sizing checks inside test_task_done_waits_for_the_user
  (width, height, squeezed text) are header widget tests.
- test_repeat_last_agent and test_repeat_after_resume_starts_on_opus_high
  test Ctrl+Shift+T as a whole; only one check is about lanes.

## Comments
