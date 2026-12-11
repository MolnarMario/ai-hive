# Revamp tests: window

Status: done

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

### Counts

| `tests/smoke/window.py` | Before | After |
|---|---|---|
| Tests | 51 | 77 |
| Checks | 828 | 819 |
| Lines | 7030 | 7268 |
| `-m window` (8 workers) | 14 s | 7 s |
| `-m window -j 1` | not measured | 59 s |

Lines went up: each split test got its own docstring, imports and fixture.
The shared fixtures became module helpers (`_app_window`, `_assert_tiling`,
`_wait_until`, `_sched_agent`, `_sched_window`, `_sched_rules_window`,
`_repoint_window`, `_assistant_turn`, `_model_pick`, `_mode_record`). The
parallel run halved because `test_app` and the two 500-line scheduled-send
tests no longer each run as one block.

### Splits (where each part went)

- test_live_model_effort -> test_claude_model_display_and_picker,
  test_transcript_reads_model_effort_and_mode,
  test_permission_mode_launch_flags, test_model_badge_on_agent_and_card,
  test_manager_poll_adopts_live_mode, test_task_summary_fits_header.
- test_app -> test_app_workspaces_and_rename, test_app_tiling_and_maximize,
  test_card_header_tokens_and_tools, test_line_mode_card_history_and_hints,
  and test_app (real processes: stream, stdin, cwd, retention, close,
  job-tree shutdown, restore).
- test_providers_grid_and_workspace -> test_provider_launch_args,
  test_explicit_grid_layouts, test_workspace_folder_board_and_activity_panel.
- test_workspace_repoint_and_card_controls ->
  test_workspace_repoint_takes_agents_and_board,
  test_line_card_font_survives_global_change,
  test_activity_button_follows_workspace.
- test_render_clipboard_and_perm_mode -> test_private_csi_never_underlines;
  its mode and effort checks merged into test_permission_mode_launch_flags.
- test_hook_feed_pipe_and_submit_guards ->
  test_hook_rearmed_on_restore_without_bridge, test_esc_carry_is_bounded,
  test_scrollback_stays_anchored_past_history_cap; #4 merged into
  test_task_submit_waits_for_echo.
- test_scheduled_send -> test_schedule_parsing, test_schedule_queue_on_agent,
  test_schedule_delivery_is_a_nudge, test_schedule_persistence,
  test_schedule_gesture, test_schedule_composer, test_schedule_chips.
- test_scheduled_send_delivery_rules -> test_sched_rules_expiry,
  test_sched_rules_one_submit_in_flight,
  test_sched_rules_deadline_between_text_and_enter,
  test_sched_rules_entry_in_flight, test_sched_rules_waits_for_an_empty_box,
  test_sched_rules_send_now.

Check names lost their `harden:`, `fix ...:`, `perm-mode:` and
`ultracode:` prefixes, and repeated names were made unique within their
test (`tiling applied: n=3 (after restore)`, the per-pill autosize check).

### DELETEs (11 checks, no whole test)

| Check | Reason | Evidence |
|---|---|---|
| clipboard: selection text | 4 | terminal.py `test_terminal_mouse_tracking_click`, "drag while tracking still yields a copyable selection" (drag over "hello", `selected_text() == "hello"`). Ours set `_sel_anchor` by hand. |
| perm-mode: an unknown mode never reaches the CLI | 4 | Same `build_invocation(permission_mode=<bogus>)` path as "mode: a bogus mode is dropped rather than launched", which stays. |
| harden: an oversized newline-less pipe request is dropped | 4 | board.py `test_board_pipe_rejects_bad_frames`, "an oversized fragment is still dropped unread" (same no-newline input over `_MAX_REQUEST_BYTES`, same abort). |
| numbering: Alpha next is Agent 2, numbering: Beta resets to Agent 1 | 4 | test_app_workspaces_and_rename `naming:` checks (seeded numbering, other workspace resets to Agent 1). |
| perf: feed records itself as the longest feed | 4 | In the same test, "perf: a 300 ms feed writes exactly one stall line naming it" proves the feed hook end to end (`feed=`, `feed_chars=5000`). |
| perf: a tick resets the longest feed | 4 | In the same test, "perf: a stall in the next window is written again" asserts that stall reads `feed=0 feed_chars=0 agent=-`. |
| harden: terminal history uses the counting deque | 3 | A shape check; the scrollback rewrite asserts the behavior the deque exists for. |
| harden: history saturated at the cap | 3 | Now the rewrite's setup (`HISTORY_LINES + 200` lines fed). |
| harden: the task-submit Enter fires in the normal case | 4 | "submit-echo: the Enter follows the echo at once past the floor". |

### REWRITEs and mutation checks

Each mutation was made in `app/`, the test run, the file restored with
`git checkout`, and `git diff --stat -- app main.py` came back empty.

| Check | Rewrite | Mutation | Result |
|---|---|---|---|
| scrollback: a full history keeps the view on the same lines | `scroll_by(40)`, then `visible_text()` unchanged after more output; was `_scroll_offset == 40 + grown` | `terminal_view.py`: `if before and grown:` -> `if False and ...` | FAILED (the view moved from line2131 to line2134) |
| maximize: the button's tooltip changes to the restore action | non-empty and different from the tiled tooltip; was `== "Restore down"` | `terminal_card.py`: both branches "Maximize (focus this agent)" | FAILED. A first, weaker mutation ("Maximize" against "Maximize (focus this agent)") passed, correctly: the tooltips still differed. |
| options: every switch has its own caption in words | captions have words and are distinct; was six exact strings | not run (no invariant; glyph-free captions are covered by test_options_panel_rows) | - |
| submit-echo: a restart after the echo, inside the floor, drops the Enter (merged #4, task delivery invariant) | moved, not rewritten | `terminal_agent.py` `restart()`: `_submit_gen += 1` and `_drop_pending_submits()` -> `pass` | FAILED, together with the existing restart-before-echo check |

### Unsure

- test_perf_section_overhead is a timing budget (under 1% of a tick). It
  passed in every run here, but it measures the machine.
- "fullscreen: the top edge reveals in 750 ms" pins a constant. Kept: it is
  a product number, not an implementation detail.
- test_esc_carry_is_bounded still reads `_esc_carry`: nothing public shows
  a memory bound. Kept, as the spec allows.

### App bugs found

None.

### Moves for later

- test_private_csi_never_underlines, test_esc_carry_is_bounded and
  test_scrollback_stays_anchored_past_history_cap test `TerminalView`
  only: they belong in `tests/smoke/terminal.py` (ticket 02).
- test_hook_rearmed_on_restore_without_bridge is session-hook behavior and
  could join the hook tests in `tests/smoke/sessions.py` (ticket 04).
- The sidebar half of test_schedule_chips (`AgentRow`'s clock) could live
  in `tests/smoke/sidebar.py` (ticket 08).

### Verification

`-m window` green after every batch; pyflakes clean on window.py;
`--quick` twice: 6490 passed, 0 failed (464 of 465 tests) both times;
`-m window -j 1`: 819 passed.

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

## Comments
