# Revamp tests: window

Status: claimed

Spec: `../spec.md`. Read it first.

This ticket owns these files. No other ticket edits them.

| File | Lines | Tests | Test time |
|---|---|---|---|
| `tests/smoke/window.py` | 7031 | 51 | 56 s |

## Leads

- `test_app` (550 lines) and `test_scheduled_send` / `test_scheduled_send_delivery_rules` (500+ each) are SPLIT candidates. Split them along their `# --- N.` sections where those don't depend on each other.
- The model-picker tests (`test_codex_model_picker`, `test_grok_model_picker`, `test_gemini_model_picker_plan_gating`, `test_plan_gated_model_choices`) may fold into one table-driven test.
- The perf tests (`test_perf_*`, 7 tests) check `perf_audit` internals heavily. Keep the guarantees: no PERF line or timer from `create_main_window`, and stall and hang detection.
- `test_workspace_repoint_and_card_controls`, `test_hook_feed_pipe_and_submit_guards` and `test_render_clipboard_and_perm_mode` are leftover grab-bags. Split them by topic, inside this file only.
- The `topbar_extras` / `options_panel_*` layout tests are pixel-geometry tests. Keep the user-visible guarantees (nothing clipped, fits a 1366x760 laptop).

## Answer

## Comments

### Verdict table (written before editing)

Baseline: 51 tests, 828 checks, 7030 lines, `-m window` 14 s.

| Test | Verdict | Reason |
|---|---|---|
| test_ai_title_summary | KEEP | /resume title precedence and latest-title parsing, as the app does it now. |
| test_codex_resume_title_in_terminal_header | TIGHTEN | Right, but has no docstring: add one. |
| test_live_model_effort | SPLIT | 432 lines of independent sections: model display + picker, transcript reading, permission-mode flags, badge + chip ink, manager poll, summary fit. |
| test_new_agent_starts_on_opus_high | KEEP | Dialog start pick, observed through `result_spec`. |
| test_new_agent_default_names_saved_pick | KEEP | The Default label's value (effort, model, mode) is what the user reads to know what Default launches. |
| test_claude_model_table_lookups | KEEP | Alias -> full id for per-model effort; pure lookup. |
| test_gemini_settings_reader | KEEP | Cached reader keeps last good, drops deleted file. |
| test_new_card_names_what_claude_starts_on | KEEP | Seed badge before any transcript. |
| test_narrow_header_drops_words_not_letters | KEEP | Whole-word shortening order, no clipping, settles. |
| test_repo_activity_cache | KEEP | Cache, stale refresh, failed refresh keeps list, folder change drops it. |
| test_repo_connect | KEEP | Connect refuses unreachable/nested repos, inits + adds origin. |
| test_perf_stall_probe | TIGHTEN | Drop two private checks the stall line already proves (feed hook, tick reset). Keeps: no PERF line or timer from `create_main_window`, the stall line, the rate limit. |
| test_perf_hang_stack | KEEP | Hang detection: fold, live dump, caps, failed re-arm. |
| test_perf_sections | KEEP | Exclusive time per section, gc/subprocess hooks, stall `top=`. |
| test_perf_section_overhead | KEEP | Probe cost budget. |
| test_perf_where_of | KEEP | `at=` field shape. |
| test_perf_summary_tool | KEEP | tools/perf_summary.py read-only summary. |
| test_perf_startup_line | KEEP | PERF startup fields; main() measures each phase. |
| test_repo_activity_browser_url | KEEP | Origin forms -> browser URL. |
| test_no_em_dashes_in_visible_text | KEEP | Invariant (no em dash). |
| test_app | SPLIT | 552 lines. Workspaces + rename, tiling + maximize, card header (tokens, tools, summary), line-mode input (history, hints), and the real-process lifecycle (stream, stdin, cwd, retention, close, shutdown, restore) are independent. Drop the copy check on the "Restore down" tooltip (check that it changes). Drop the `naming:` dup of the other-workspace numbering, see providers row. |
| test_codex_model_picker | KEEP | Not folded into one table test: each provider has its own catalog format, its own async ask and its own fallback list, so a shared table would hide the differences the checks are about. |
| test_plan_gated_model_choices | KEEP | Plan gating for Codex, Claude and the Reviewers dialog. |
| test_grok_model_picker | KEEP | Catalog, hidden/unsafe ids, half-written catalog. |
| test_gemini_model_picker_plan_gating | KEEP | agy parse, plan gating, async redraw keeps the pick. |
| test_providers_grid_and_workspace | SPLIT | Provider argv, explicit grid and the window part (folder, board, activity panel) are independent. Docstring drops "Was test_v2_features". `numbering:` checks DELETE (reason 4: same as test_app's naming checks, which stay). |
| test_workspace_repoint_and_card_controls | SPLIT | Grab-bag: repoint (path, board, layout), line-card font, activity button. Check names lose the `fix` prefix. |
| test_render_clipboard_and_perm_mode | SPLIT | Underline stays as its own test. Clipboard check DELETE (reason 4: terminal.py `test_terminal_mouse_tracking_click` drags a selection and reads `selected_text`). Permission-mode and ultracode checks MERGE into the permission-mode flags test; "unknown mode never reaches the CLI" DELETE (reason 4: same input path as "mode: a bogus mode is dropped"). |
| test_themes | KEEP | Under 300 lines; skins, persistence, ornaments, icon assets, contrast. |
| test_saved_look_before_widgets | KEEP | No app restyle after the first card (startup perf), fonts hold. |
| test_single_instance_guard | KEEP | Invariant (mutex). |
| test_only_the_user_renames | KEEP | Invariant (renaming, SAVE-DEGRADE keeps custom_name). |
| test_session_load_recovery | TIGHTEN | Invariant (.bak, .json.1). Docstring drops "review finding #6". |
| test_hook_feed_pipe_and_submit_guards | SPLIT | Grab-bag. #1 hook re-arm KEEP as own test. #2 esc carry KEEP as own test (a memory bound only private state shows). #3 pipe DELETE (reason 4: board.py `test_board_pipe_rejects_bad_frames` "an oversized fragment is still dropped unread"). #4 MERGE into test_task_submit_waits_for_echo (restart after the echo, inside the floor: not covered there). #5 REWRITE through `scroll_by` + `visible_text`: the view stays on the same lines, instead of `_scroll_offset` arithmetic and the deque type. |
| test_task_submit_waits_for_echo | KEEP | Invariant (task delivery timing). Takes #4 above. |
| test_scheduled_send | SPLIT | 568 lines: parsing, the agent queue, delivery as a nudge, persistence (MISSED on load, degraded save), the Ctrl+Shift+Enter gesture, the composer, the chips. |
| test_scheduled_send_delivery_rules | SPLIT | 533 lines, one window: expiry, one submit in flight, the give-up deadline, the in-flight list, drafts and hidden workspaces, Send now. Shared fixture becomes one helper. |
| test_topbar_extras_autosize | KEEP | Pills never overlap or squeeze. |
| test_options_panel | TIGHTEN | The exact-caption check is copy: replace it with "every switch has a caption in words" (glyphs are covered by test_options_panel_rows). |
| test_keep_awake | KEEP | Policy, one call per change, release on close. |
| test_options_panel_rows | KEEP | 13px body, icon font, no clipped caption. |
| test_options_panel_fits_a_laptop | KEEP | Fits 1366x760, scrolls when short, stacks when narrow. |
| test_options_panel_refits_while_open | KEEP | Refit while open, inside its border. |
| test_topbar_extras_grow_with_window | KEEP | Row grows, window minimum stays small. |
| test_fullscreen_f11 | KEEP | F11 reveal/restore contract. |
| test_fullscreen_from_maximized_skips_restore_size | KEEP | Restore rect lent and handed back. |
| test_fullscreen_squares_window_edges | KEEP | Edges squared and handed back. |
| test_new_agent_full_terminal_box_hidden_for_ai | KEEP | Row hidden for AI kinds. |
| test_ctrl_tab_cycles_agents | KEEP | Cycle order, maximize hand-on, shortcuts help. |
| test_new_agent_spawns_at_card_size | KEEP | Spawn size equals the settled card size. |
| test_menus_and_combos_open_instantly | KEEP | Effects off after setup. |
