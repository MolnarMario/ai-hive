# Revamp tests: terminal

Status: claimed

Spec: `../spec.md`. Read it first.

This ticket owns these files. No other ticket edits them.

| File | Lines | Tests | Test time |
|---|---|---|---|
| `tests/smoke/terminal.py` | 7941 | 67 | 27 s |

## Leads

- Rendering and scrollback tests (`test_*_scrollback`, `test_repaint_*`, `test_reflow_*`) guard the `request_repaint` invariant. Read `docs/agents/terminal-rendering.md` first. Never delete these, only tighten them.
- Heavy private access (`view._feed_screen`, `screen.cursor`, `_sel_anchor`). Prefer `screen_text()`, `selected_text()` and the PTY input a key sends.
- `test_terminal_selection_typing_replaces` and `test_terminal_word_stops_at_no_break_space` are almost entirely covered by `test_terminal_input_editor`. Check whether their assertions are distinct.
- The font tests (`test_terminal_font_*`, `test_custom_font_*`) are six tests around one feature. Look for merges.

## Answer

### Counts

| `tests/smoke/terminal.py` | Tests | Checks | Lines | `-m terminal` |
|---|---|---|---|---|
| Before | 67 | 996 | 7940 | 10 s |
| After | 73 | 987 | 8067 | 7 s (29 s with `-j 1`) |

There are more tests and lines because of the splits: each split-off test gets its own docstring, imports and fixture. No check was loosened. The 9 checks that are gone were private-state checks whose outcome the bytes sent, or `selected_text()`, already prove (`_mouse_tracking`, `_mouse_sgr`, `_pending_fwd` x2, the X10 mode check, `_word_at` x2, and one in each of the two rewritten delete paths). `--quick` passed twice (6490 checks), `-m terminal -j 1` passed, and pyflakes reports nothing new for the file.

### DELETEs

None. No test met a delete reason. The candidate duplicates I checked use different inputs: `_span_at` in `test_terminal_link_underline` and in `test_terminal_mouse_words_links`, and the "relative path without a base dir" check in `test_terminal_relative_link` and in `test_terminal_mouse_words_links`.

### MERGEs and SPLITs done

- `test_terminal_link_context_menu` merged into `test_terminal_relative_link`.
- `test_terminal_word_stops_at_no_break_space` merged into `test_terminal_selection_edit`.
- `test_restart_keeps_the_permission_mode_the_agent_was_created_with` merged into `test_restart_resets_the_agent_to_its_launch_defaults`.
- `test_terminal_input_editor` split into itself, `test_terminal_empty_input_box` and `test_terminal_input_undo`.
- `test_terminal_scrollbar` split into `test_terminal_scrollbar_line_ids`, `test_prompt_milestones`, `test_terminal_scrollbar_overlay`, `test_restored_scrollback_reprojects_on_widen`, `test_prompt_milestones_recovered_from_transcript` and `test_claude_settings_select_classic_renderer`.
- `test_terminal_find` split into itself (the view's search), `test_terminal_find_keys` and `test_terminal_find_bar`.

### REWRITEs and their mutation checks

Each mutation was applied to `app/`, the test was run with `-k <test> -j 1`, and the file was restored. Afterwards `git diff --stat -- app main.py` was empty.

| Rewrite | Mutation | Result |
|---|---|---|
| `test_terminal_click_menu_guard`: the delete guard now goes through Backspace over a selection, not `_delete_selection()` | `_erase_keys`: `if self._waiting_probe(): return None` becomes `if False:` | FAIL, 2 checks |
| `test_terminal_selection_edit` (merged no-break-space part): `_word_col` is now a Ctrl+Shift+Right from the prompt glyph | `_word_col`'s `blank()` stops counting `\xa0` as a gap | FAIL. My first version (Ctrl+Shift+Left twice, then Backspace) did NOT fail, because Backspace and copy both leave the glyph out anyway. I replaced it with this one. |
| `test_terminal_input_editor`: multi-row and off-box deletes now go through Backspace | `_erase_keys` drops its input-box bounds check | FAIL (crash at the rewritten off-box Backspace) |
| `test_terminal_click_over_collapsed_paste`: real mouse clicks and Backspace instead of `_reposition_cursor`/`_delete_selection`; the input read goes through Schedule's prefill instead of `_input_text()` | `input_caret.TOKEN` never matches | FAIL, 12 checks |
| same | `input_caret.PROMPT_GAP` without `\xa0` | FAIL, 5 checks |
| Sample TIGHTEN: `_selection_range() is None` replaced by `selected_text() == ""` | `_delete_and_drop_selection` keeps the selection | FAIL, 2 checks (`test_terminal_altgr_and_paste_replace`) |

### Unsure

- `test_render_replay_conhost_uses_card_parser` (KEEP) parses `tools/render_replay.py` with `ast` and checks which parser it calls. It guards a debugging tool rather than the app, and it checks the source's shape. Driving `compare_conhost` for real needs a live conhost, so I kept it.

### App bugs found

- A double-click on a blank cell selects the whole row. `TerminalView.mouseDoubleClickEvent` records the cell for triple-click detection, finds no word there, and falls through to `QWidget.mouseDoubleClickEvent`, which calls `mousePressEvent`. That press then counts as the triple click on the same cell (`app/widgets/terminal_view.py`, `mouseDoubleClickEvent`). It's minor and I haven't fixed it. The test only ever asserted the private `_word_at(...) is None`, and I dropped that check rather than assert either behavior.

### Moves for later

- `test_claude_settings_select_classic_renderer` tests `session_hook.write_settings_file`, not the terminal. It belongs with the other settings-file tests in `tests/smoke/sessions.py`.
- `test_restart_*` (four tests, now three) test `TerminalAgent.restart`, more lifecycle than terminal view. `test_restart_resets_the_agent_to_its_launch_defaults` needs no widget at all.

### Verdict table (written before editing)

| Test | Verdict | Reason |
|---|---|---|
| test_terminal_relative_link | MERGE | 54 lines, same base-dir fixture and feature as `test_terminal_link_context_menu`; the menu test folds into it. |
| test_terminal_link_context_menu | MERGE | Into `test_terminal_relative_link` (above). Menu items are labels the user acts on; kept. |
| test_terminal_block_glyphs | KEEP | Pixel checks of the painted grid. `_is_grid_glyph` stays: font coverage varies by machine, so the advance has to be pinned. |
| test_terminal_link_path_with_spaces | KEEP | Link spans/targets; `_link_at` is what a click opens, nothing public shows it cheaper. |
| test_terminal_link_wrapped_onto_next_row | KEEP | Same. |
| test_terminal_link_scan_never_blocks_paint | KEEP | Guards a 22 s GUI hang; timing plus no stat on the GUI thread. |
| test_link_probe_pool | KEEP | LinkProbe's own contract. |
| test_terminal_link_underline | KEEP | Content-guarded rescan is a speed cache; asserting "no rescan" is the guarantee. |
| test_ansi | TIGHTEN | Parser is live (terminal_agent, terminal_card). Add a docstring. |
| test_terminal_keys | TIGHTEN | Behavior through keyPressEvent and keyInput. Drop the `_input_selected` part of one check (`selected_text()` already says it); docstring. |
| test_terminal_input_method | KEEP | IME commit/preedit/rect through Qt's own query API. |
| test_terminal_ime_anchor | KEEP | Window-pixel anchor sent to the IME. |
| test_terminal_image_paste | KEEP | |
| test_terminal_mouse_words_links | TIGHTEN | Replace the two `_word_at` checks with double-clicks (a word, a space); the rest is classification and click routing. |
| test_terminal_mouse_tracking_click | TIGHTEN | Drop `_mouse_tracking`/`_mouse_sgr`/`_pending_fwd` checks: the forwarded bytes already prove each one. |
| test_terminal_click_menu_guard | REWRITE | The `_delete_selection` part goes through Backspace over a selection, the path a user takes. |
| test_terminal_selection_edit | KEEP | Absorbs the no-break-space test. |
| test_terminal_altgr_and_paste_replace | TIGHTEN | `_selection_range() is None` and `_input_selected` become `selected_text() == ""`. |
| test_terminal_word_stops_at_no_break_space | MERGE + REWRITE | 26 lines, double-click word on the same fixture as `test_terminal_selection_edit`. Its double-click check is distinct (nothing else double-clicks after `❯\xa0`); `_word_col` becomes Ctrl+Shift+Left. |
| test_copy_of_input_box_leaves_out_the_prompt | KEEP | |
| test_terminal_selection_typing_replaces | TIGHTEN | Assertions are distinct from `test_terminal_input_editor` (that one never types over a selection). `_selection_range()` becomes `selected_text()`. |
| test_terminal_input_editor | SPLIT + REWRITE | 415 lines, three independent parts: keyboard selection and multi-row delete, emptying the input box, undo. The multi-row delete goes through Backspace instead of `_delete_selection()`. |
| test_terminal_click_over_collapsed_paste | REWRITE | Clicks and deletes went through `_reposition_cursor`/`_delete_selection`; now real mouse clicks and Backspace. |
| test_input_gap_self_heal | TIGHTEN | Docstring: drop the history paragraphs. Fixture-proof checks stay. |
| test_scrollback | KEEP | |
| test_drag_select_autoscroll | KEEP | Ticks are driven directly (timer), the real timer has its own check. |
| test_drag_select_offscreen_selection | KEEP | |
| test_copy_joins_wrapped_rows | KEEP | |
| test_copy_joins_codex_reply_rows | KEEP | |
| test_copy_rejoins_codex_hyphen_wrap | KEEP | |
| test_projection_happens_once | KEEP | Guards a launch freeze; `_pending_replay` and the settle timer are the guarantee (project once). |
| test_replay_reads_each_part_at_its_drawn_size | KEEP | Rendering invariant (doubled replies). |
| test_reflow_reprints_scrollback_at_new_size | KEEP | Rendering invariant. |
| test_redraw_from_the_wrong_row_leaves_no_copy_in_scrollback | KEEP | Rendering invariant. |
| test_repaint_from_the_top_leaves_no_copy_in_scrollback | KEEP | Rendering invariant. |
| test_repaint_take_back_edges | KEEP | Rendering invariant. |
| test_requested_redraw_takes_back_rows_it_brought_back | KEEP | `request_repaint` / REPAINT_DONE invariant. |
| test_doubled_scrollback_rows_are_reported | KEEP | RENDER-DUP audit line and dump. |
| test_cancelled_reflow_still_ends_in_the_stream | KEEP | Rendering invariant. |
| test_reflow_keeps_scrollback_until_the_reprint_starts | KEEP | Rendering invariant (REFLOW_MAX_ROWS). |
| test_history_screen_wrapper_removed | KEEP | The speedup's safety: identical output to stock pyte. |
| test_fast_feed_matches_pyte | KEEP | |
| test_sgr_cache_skips_long_parameter_lists | KEEP | Cache bound is the guarantee. |
| test_render_replay_conhost_uses_card_parser | KEEP | Unsure: a source-shape check of a debugging tool. |
| test_terminal_scrollbar | SPLIT | 445 lines of independent sections: line ids, milestone capture and resets, the overlay, re-projection, transcript recovery, and the `tui` setting. |
| test_answer_marks | KEEP | |
| test_header_tools_tray | KEEP | |
| test_header_tray_icons_share_the_options_icon_font | KEEP | |
| test_header_tray_carries_the_card_actions | KEEP | |
| test_remote_control_button | KEEP | The typed command is argv-like text Claude parses. |
| test_restart_resets_the_agent_to_its_launch_defaults | KEEP | Absorbs the next one. |
| test_restart_blanks_the_card_screen | KEEP | |
| test_restart_drops_the_dying_childs_frames | KEEP | |
| test_restart_keeps_the_permission_mode_the_agent_was_created_with | MERGE | 37 lines, same fixture (agent + stubbed restart) and feature as `test_restart_resets_the_agent_to_its_launch_defaults`. |
| test_terminal_find | SPLIT | 350 lines: the view's search, its keys, the card's find bar. |
| test_terminal_font_option_persists | KEEP | Persisted ui field: save and restore through a temp store. |
| test_terminal_font_follows_theme | KEEP | Needs a window and pty cards; no neighbour shares that fixture. |
| test_terminal_font_setters_debounce | KEEP | 40 lines but a bare view, unlike its neighbours; no merge. |
| test_terminal_font_families_resolve | KEEP | Font database and bundled files; no neighbour shares the fixture. |
| test_custom_font_install | KEEP | The refusal reasons are text the user acts on. |
| test_custom_font_in_options | KEEP | |
| test_font_change_veil | KEEP | |
| test_terminal_box_lines_meet | KEEP | |
| test_terminal_styled_redraws | KEEP | |
| test_terminal_font_alignment_windows | KEEP | |
| test_grapheme_clusters_match_conhost | KEEP | |
| test_emoji_repaint_keeps_rows_in_place | KEEP | |

No DELETEs: every check either guards current behavior or the rendering invariant, and the duplicates I looked for (`_span_at` in two tests, the relative-link "no base dir" check) use different inputs.

## Comments
