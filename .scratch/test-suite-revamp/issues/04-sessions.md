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

## Comments
