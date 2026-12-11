# Revamp tests: sessions

Status: done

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

### Counts

| `tests/smoke/sessions.py` | Tests | Checks | Lines | `-m sessions` |
|---|---|---|---|---|
| Before | 47 | 627 | 5917 | 9 s |
| After | 61 | 627 | 6037 | 6 s (31 s with `-j 1`) |

The file grew by 120 lines: each of the seven splits needs its own imports,
fixture and docstring, and this module is mostly invariants, so almost
nothing qualified for DELETE. The split tests now run in parallel, so the
module is faster, and a failure names its topic. `--quick` was green twice
(6499 checks each run), and `-m sessions -j 1` was green once.

### Verdict table (written before editing)

| Test | Verdict | Reason |
|---|---|---|
| test_session_migration | KEEP | Migrates a real v1 file (`load_session_dict` `migrate_shells`, version < 3); a legacy dict is the point. |
| test_persistence_resume | SPLIT | Five topics in one: immediate save + BOM, legacy unpinned restore, auto-created resume intent, never-silent saves (SAVE-SKIP, SAVE-FAIL, heartbeat), SAVE-DEGRADE. All invariants, all kept. |
| test_restore_missing_folders | SPLIT | ~400 lines of independent sections: the window restore, sleepers held at launch, look counts on an offline folder, the board when the workspace folder is away. |
| test_transcript_backups | TIGHTEN | Data-loss guard. Two fixed `sleep(1.1)` calls become `os.utime`; docstring. |
| test_launch_backup_gates_starts | KEEP | Data-loss guard (a resume before the copy). |
| test_session_pinning | SPLIT | Pinning, agent env stripping and Claude readiness are three invariants in one test; each gets its own name. |
| test_two_claude_agents_one_folder_resume_their_own | KEEP | The `--resume` never `--continue` invariant end to end. |
| test_session_recovery | SPLIT | ~300 lines: the pure `resolve_live_ids` rules, verify-before-resume at start (+ `written_nowhere`), and the manager's live sync. |
| test_session_hook_tracking | TIGHTEN | Keep every check (the `startup` matcher exclusion is a known silent failure); drop version history from the docstring. |
| test_session_hook_arming | KEEP | Hook arming per agent, observed through `effective_args()` and env. |
| test_resume_picker | KEEP | Picker contents, exclusion of busy ids, `--resume <id>` argv, model defaults, permission mode. |
| test_resume_list_reads_off_the_gui_thread | TIGHTEN | A local `pump` copy shadows `harness.pump`; use the harness one. |
| test_resume_list_skips_and_reports | KEEP | RESUME-LIST-FAIL audit and the lookup holding no workspace (the closure check is private, but nothing public can see it). |
| test_wake_and_resume_all | TIGHTEN | Inline legacy-key dict becomes the current-version helper; behavior unchanged. |
| test_screen_snapshots | SPLIT | ~345 lines: the snapshot store, the restored screen on a card, the window round trip, and a corrupt pyte buffer. |
| test_boot_veil | KEEP | Veil lifecycle, checked in pixels where it matters. |
| test_boot_veil_lifts_for_trust_dialog | KEEP | Trust dialog never counts as the prompt (task delivery). |
| test_autostart_skips_discarded_replay | TIGHTEN | Inline legacy dict to helper. Its one `time.sleep` models a slow window build (no condition to wait on), so it stays. |
| test_autostart_skips_agents_closed_during_settle | TIGHTEN | Inline legacy dict to helper. |
| test_launch_starts_active_workspace_first | TIGHTEN | Inline legacy dict to helper. |
| test_launch_queue_edges | TIGHTEN | Inline legacy dict to helper; docstring drops "found by review". |
| test_restart_veil | KEEP | Restart veil lifecycle. |
| test_held_start_veil | KEEP | Held start shows the loader, a held-for-good one the banner. |
| test_resume_fallback | TIGHTEN | Drop the two private-flag checks (`_resume_attempt`, `_resume_fallback_done`); the start counts already prove one relaunch and no loop. |
| test_requested_stop_is_not_an_error | KEEP | Badge colour after a requested stop, observed via `workspace_stats`. |
| test_agent_kind_is_always_an_enum | TIGHTEN | Guards SAVE-DEGRADE. Drop the check that asserts Qt's own behavior (delete reason 5), keep the Qt value as the input. |
| test_combo_boxes_drop_down | KEEP | App QSS behavior. Belongs elsewhere (see Moves for later). |
| test_gemini_session_pinning | TIGHTEN | Docstring drops the "folded in from" history. |
| test_multi_agent_session_isolation | TIGHTEN | Drop "agent1 has its pinned session_id" (reads back what the test just set) and the sync check (no Gemini store exists, so sync cannot change anything); fix the docstring. |
| test_grok_one_resume_per_folder | TIGHTEN | Docstring drops "review finding #10". |
| test_gemini_pin_attribution | TIGHTEN | Docstring drops "review finding #9" and states the behavior. |
| test_last_active_marks_dirty | TIGHTEN | Read the saved minute through `to_session_dict()`, not `_agent_dict`. |
| test_last_active_stop_marks_dirty | KEEP | Persisted-field mutation marks dirty (CLAUDE.md rule). |
| test_focus_report_never_wakes_a_card | KEEP | Focus report never wakes a sleeper. |
| test_sleep_recap_reader | KEEP | Recap parsing rules. |
| test_sleep_idle_agents | SPLIT | The agent's sleep rules and save record (manager only) vs the Options switches, tick and card (a window). |
| test_sleep_idle_ignores_focus_and_redraws | KEEP | What counts as activity. |
| test_sleep_spares_a_running_command | KEEP | Background command holds the sleep. |
| test_sleep_only_real_commands_hold | KEEP | Which processes hold the sleep. |
| test_sleep_spares_background_agents | KEEP | Sub-agents hold the sleep. |
| test_sleep_spares_timers | REWRITE (one check) | "a launch reads from the end of the old conversation" asserted the private `_launch_files` offset; it now asserts that a job in the conversation before launch holds nothing. |
| test_scheduled_message_wakes_sleeping_agent | KEEP | Scheduled message wakes a sleeper, staggered. |
| test_sleep_at_launch | KEEP | Launch leaves idle agents asleep only with both switches on. |
| test_grok_cards_are_pinned | KEEP | Grok pinning, `--resume <id>`. |
| test_grok_header_follows_the_session | KEEP | Grok header reads grok's own files. |
| test_grok_pin_follows_the_live_session | KEEP | Grok live repin, never onto a folder-mate. |
| test_session_save_audit | KEEP | SAVE line, LOAD-FAIL, `.json.1`, SAVE-FAIL: invariants. |

Sleep vs Grok/Gemini pin overlap (from the leads): read side by side, the
sleep tests each drive a different hold (command, MCP line, sub-agent,
timer, focus, launch) and the Grok/Gemini tests different providers'
stores; no two drive the same input to the same assertion, so none merge.

### What changed

- New helpers `_saved_agent` / `_saved_session` build a session record
  through `build_spec(...).to_dict()` at the current `SESSION_VERSION`.
  Seven tests that built v3 dicts with `is_orchestrator`, `assignment` and
  `auto_created` inline now use them. Legacy dicts are left only where
  migration is the subject: `test_session_migration` and
  `test_legacy_session_restore`. `_wait_until` replaces three local copies.
- Splits: `test_persistence_resume` became `test_save_is_immediate_and_bom_tolerant`,
  `test_legacy_session_restore`, `test_save_is_never_silent` and
  `test_save_degrade_is_audited`. `test_restore_missing_folders` became itself,
  `test_restore_missing_folder_sleepers`, `test_missing_folder_look_counts` and
  `test_missing_workspace_folder_board`. `test_session_pinning` became itself,
  `test_agent_env_strips_nested_markers` and `test_claude_readiness_is_the_input_footer`.
  `test_session_recovery` became `test_resolve_live_ids`,
  `test_restore_verifies_resume_target` and `test_sync_live_sessions_claude`.
  `test_screen_snapshots` became `test_screen_snapshot_store`,
  `test_restored_screen_on_card`, `test_screen_snapshot_round_trip` and
  `test_corrupt_screen_reads`. `test_sleep_idle_agents` became itself and
  `test_sleep_window`.
- `test_transcript_backups`: two `sleep(1.1)` replaced by `os.utime`.
- `test_resume_list_reads_off_the_gui_thread`: its local `pump` copy is gone (now `harness.pump`).
- Docstrings: "review finding #N", "found by review", "folded in from" and
  version history are gone, and each docstring states the behavior first.

### DELETEs (checks only, no test deleted)

| Check | Reason | Evidence |
|---|---|---|
| agent-kind: Qt really does hand back a plain str | 5 (tests Qt) | It asserts QComboBox behavior, not AI Hive's. The Qt value is still the input to `build_spec`, and a new check feeds it a plain str too. |
| resume-fallback: attempt flagged (`_resume_attempt`) | private noise | The start counts (1, then 2, then no third) are the observable guarantee. |
| resume-fallback: fallback marked done (`_resume_fallback_done`) | private noise | Same: "no infinite relaunch loop" checks it through the start count. |
| iso: agent1 has its pinned session_id (before the second add) | noise | It read back the value the test had just set. It is replaced by a check after the duplicate add that the first agent keeps its pin. |
| iso: sync_live_sessions keeps agent1 and agent2 distinct | cannot fail | No Gemini store exists in that test, so sync has nothing to read. The dedupe check before it already guarantees distinct pins. |

### REWRITEs and mutation checks

Each mutation went into `app/` locally and was reverted, and
`git diff --stat -- app main.py` was empty afterwards.

| Rewritten check | Mutation | Result |
|---|---|---|
| persist: a stopped task-created agent keeps its resume intent (now restored from a legacy record, not set by attribute) | dropped `or (a.auto_created and a.autostart_on_restore)` in `WorkspaceManager._agent_dict` | FAILED |
| persist: degrade checks, read through `to_session_dict()` instead of `_agent_dict_safe` | dropped `task` from the fallback record; silenced the SAVE-DEGRADE audit | both FAILED |
| timers: a job in the conversation before this launch holds nothing (was: `_launch_files` offset is 3 or 4) | `_note_conversation` launch offset forced to 0 | FAILED |

### Unsure

- `test_resume_list_skips_and_reports` reads the busy-id closure's cells
  (private) to prove the lookup holds no workspace. Nothing public can see
  it, because a removed workspace's agents are disposed either way, so I kept it.
- `test_autostart_skips_discarded_replay` has a fixed sleep. It models a
  slow window build that makes the settle backstops overdue, so there is no
  condition to wait on, and I kept it.

### App bugs found

None.

### Moves for later

- `test_combo_boxes_drop_down` is app-theme behavior: it belongs with the window/theme tests.
- `test_corrupt_screen_reads`, `test_boot_veil`, `test_boot_veil_lifts_for_trust_dialog`,
  `test_restart_veil`, `test_held_start_veil` and `test_restored_screen_on_card` are
  card/terminal behavior: they belong in `terminal.py`.
- `test_agent_env_strips_nested_markers` belongs with the process tests.
- `test_grok_header_follows_the_session` and the Gemini parser half of
  `test_gemini_session_pinning` are header parsing, not sessions.

## Comments
