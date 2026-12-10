# Revamp tests: sidebar, attention and processes

Status: claimed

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

### Baseline (before)

| Module | Tests | Checks | Lines | `-m` seconds |
|---|---|---|---|---|
| sidebar | 34 | 370 | 3075 | 9 |
| attention | 19 | 248 | 1996 | 3 |
| processes | 28 | 291 | 2463 | 12 |

### Verdicts

#### attention.py

| Test | Verdict | Reason |
|---|---|---|
| test_agent_waiting | KEEP | Scrape waiting on a Claude agent; absorbs test_agent_hook_waiting. |
| test_agent_hook_waiting | MERGE -> test_agent_waiting | 43 lines, same bare TerminalAgent, same feature (the three waiting sources). |
| test_codex_title_waiting | KEEP | Codex title marker, split escapes, open approval holds the turn. |
| test_notification_chime | KEEP | Synth WAV and the agentWaiting rising edge from the scrape path. |
| test_chime_toggles | TIGHTEN | Drop the label-copy checks and `_sound_on`/`_reply_sound_on`; `isChecked()` and the icon carry the state. |
| test_custom_chime_sounds | KEEP | Validation errors name the fix; copy, persist, restore, reset. |
| test_reply_chime | TIGHTEN | Drop the `_SOUNDS` envelope-shape check (sound design data, not behavior; distinct files already checked). |
| test_taskbar_badge | TIGHTEN | Absorbs test_bg_shell_taskbar_state; `bar._taskbar_badge` -> `isChecked()`; description copy -> names the count. |
| test_bg_shell_taskbar_state | MERGE -> test_taskbar_badge | Same MainWindow + `_taskbar_badge_spec` state table, one more row of it. |
| test_hook_prompt_events | KEEP | Hook settings argv/matchers (SessionStart must stay resume\|clear\|compact) and dispatch. |
| test_manager_prompt_events_sync | KEEP | Manager reads hook events, sticky tool prompt, stale turn question. |
| test_tool_prompt_needs_transcript_call | KEEP | Phantom AskUserQuestion regression. |
| test_subagent_tool_prompt_needs_its_transcript | KEEP | Sub-agent phantom regression. |
| test_input_echo_not_busy | MERGE -> test_agent_busy_activity | 42 lines, same bare TerminalAgent, same feature (what lights the working pulse). |
| test_resize_redraw_not_busy | TIGHTEN | Drop "code review:"/"Luna:" prefixes from comments. |
| test_agent_busy_activity | KEEP | Merge target; drop the `_last_input_ts` check (the echo check right after observes it). |
| test_event_log | SPLIT | 290 lines of independent sections: storage/uid, hub + window, MainWindow wiring. Copy checks on describe()/Log button -> meaning. |
| test_chime_sound_menu_second_click_closes | KEEP | Menu replay regression. |
| test_jump_to_waiting_agent | KEEP | Ctrl+Shift+J order and wrap. |

#### sidebar.py

| Test | Verdict | Reason |
|---|---|---|
| test_tiling | TIGHTEN | Add docstring; drop the auto n=3 cells check, an exact duplicate of the table row for n=3. |
| test_layout_popup_placement | KEEP | Popup stays in the window and on screen. |
| test_sidebar_count_badge | TIGHTEN | Absorbs the badge `ws_state`/stopped-grey checks from test_collapsed_sidebar_rail (badge feature, not rail). |
| test_row_name_fades_under_badges | KEEP | Measured ink. |
| test_row_name_color_follows_active | KEEP | Gold name follows the selection. |
| test_working_pulses_share_one_phase | KEEP | Shared breath clock. |
| test_collapsed_sidebar_rail | TIGHTEN | Badge-state checks move to the badge test; toggle tooltip copy dropped (icon name carries state); rail tooltip -> names workspace and count. |
| test_sidebar_reorder | MERGE -> test_workspace_reorder | 31 lines; same feature as test_manager_reorder_persist (workspace order). Asserts read the `reordered` signal, not `_ws_node_ids`. |
| test_manager_reorder_persist | MERGE -> test_workspace_reorder | 28 lines, same feature. |
| test_agent_card_reorder | KEEP | Card drag, gating, manager order and dirty. |
| test_workspace_header | TIGHTEN | Drop `_header_level`/`_header_compact` shape checks where label text and fit already show the level. |
| test_workspace_header_trash_and_repo_seam | KEEP | Painted icons, hover red, seam pixels. |
| test_repo_dropdown_second_click_closes | KEEP | Replay regression. |
| test_sidebar_categories | KEEP | Merge target for the category model tests. |
| test_manager_categories_persist | MERGE -> test_sidebar_categories | 48 lines, same feature; keeps the v3 migration check. |
| test_restore_builds_rows_once | KEEP | Restore performance guarantee. |
| test_category_container | MERGE -> test_sidebar_categories | 33 lines, same Sidebar+category fixture. |
| test_category_row_hover | KEEP | Hover look, drag clears it. |
| test_category_row_click_toggles | KEEP | Click/double-click/drag on a category row. |
| test_agent_inline_expansion | KEEP | Inline agent list. |
| test_fsopen_helpers | KEEP | Missing-path no-ops, /select quoting regression. |
| test_open_workspace_terminal | KEEP | Guards the Ctrl+C and env-stripping invariants for the header terminal. |
| test_filetypes_icons | TIGHTEN | Takes the file-type checks test_agent_file_map duplicated. |
| test_sidebar_file_tree | KEEP | Lazy tree, reveal, open set. |
| test_sidebar_search | KEEP | Highlights and expansion restore. |
| test_sidebar_header_fit | KEEP | Header geometry at every width. |
| test_reveal_agent | MERGE -> test_workspace_click_focuses_lead_agent | 31 lines, same MainWindow fixture; its "card was located" check held whether or not reveal worked (card_for always finds it); merged as a cross-workspace reveal that checks focus. |
| test_new_agent_autofocus | MERGE -> test_new_agent_count | 53 lines; test_new_agent_count's window part runs the same patched dialog. Merged by opening into a non-active workspace and checking the switch and keyboard focus. |
| test_workspace_click_focuses_lead_agent | KEEP | Merge target. |
| test_new_agent_count | KEEP | Merge target. |
| test_agent_file_map | TIGHTEN | File-type icon block moves to test_filetypes_icons (overlapping checks were exact duplicates); docstring history dropped. |
| test_workspace_clone_default_branch | SPLIT | 245 lines, 6 s, independent sections: default-branch/config clones vs destination-safety races (data loss guards). Dialog note check is copy only: DELETE that check. |
| test_new_workspace_creates_missing_folder | KEEP | Errors name the fix. |
| test_new_workspace_clone_creates_missing_folder | KEEP | Same for the clone page. |

#### processes.py

| Test | Verdict | Reason |
|---|---|---|
| test_winjob_process_ids | MERGE -> test_winjob_process_ids_and_kill | 43 lines, same real WinJob + python children fixture, same feature. `job._handle` check dropped (assign succeeding shows it). |
| test_winjob_process_ids_and_kill | KEEP | Merge target. |
| test_winjob_assign_failure_is_reported | TIGHTEN | 11 s: find the wait and stub it if the check survives. Guards the Job Object invariant. |
| test_bg_shell_workspace_stats | REWRITE | Shared `_bg_rig` fixture; `_bg_extra_since is None` -> the debounce restarts (gear stays dark a debounce after the first extra); `_bg_baseline is None` at exit -> a restarted agent relearns its resting level. |
| test_bg_shell_settle_relearn | REWRITE | `_bg_rig`; intermediate `_bg_baseline` values dropped where the observable outcome (steady count never lights, later job lights) is the guarantee. |
| test_bg_shell_settle_skips_commands | TIGHTEN | `_bg_rig`. Baseline pid checks stay: nothing public shows what the settle window adopted for Claude (its CLI-line processes are overhead anyway). |
| test_bg_shell_kill_extras | MERGE -> test_bg_shell_kill | Same rig, same feature (the kill menu's two actions). |
| test_bg_shell_extra_pids_and_kill_pid | MERGE -> test_bg_shell_kill | Same. |
| test_bg_shell_live_ui | KEEP | Absorbs test_card_bg_mark_compact. |
| test_card_bg_mark_compact | MERGE -> test_bg_shell_live_ui | 23 lines, same card + flagged agent fixture. |
| test_cli_tooling_classifier | KEEP | Classifier table. |
| test_bg_shell_ignores_cli_tooling | TIGHTEN | `_bg_rig`; drop `_bg_baseline == 2` (the "arrivals never light the gear" check observes it). |
| test_cli_tooling_real_process | KEEP | Real image paths. |
| test_hive_bridge_classifier | KEEP | Argv the config passes. |
| test_bg_shell_ignores_late_hive_bridge | TIGHTEN | `_bg_rig`; drop `_bg_baseline == 1`. |
| test_hive_bridge_real_process | KEEP | Real command lines. |
| test_winjob_breakaway_only_on_request | KEEP | Kernel flags, real processes. |
| test_winjob_keeps_children_that_ask | KEEP | Same. |
| test_winjob_keeps_git_bash_children | KEEP | Same, real Git Bash. |
| test_codex_version_from_shims | KEEP | Shim layouts. |
| test_codex_launches_without_daemon | KEEP | Argv a CLI parses. |
| test_gemini_runs_only_on_agy | TIGHTEN | Drop `"Gemini CLI" not in prov.display` (reason 2, negative copy). |
| test_pty | KEEP | Ctrl+C invariant on a real pty. |
| test_pty_width_at_launch | KEEP | Spawn width. |
| test_windowless_console | KEEP | Real pythonw probe. |
| test_piped_worker_missing_cwd_fails | KEEP | Missing cwd fails, names the folder. |
| test_new_agent_type_list_icons | KEEP | (Move for later.) |
| test_terminal_cards | KEEP | Admin route never runs a bare shell; em dash check stays (invariant). |
