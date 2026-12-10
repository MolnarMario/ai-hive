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

Baseline (2026-12-10, before any edit): `tests/smoke/terminal.py` 7940 lines, 67 tests, 996 checks, `-m terminal` 10 s, all green.

Progress: claimed and baselined only. The verdict table and all edits are still to do (the agent hit its usage limit).

## Comments
