# Screen model seam

Status: ready-for-agent
Type: task (pure refactor, no behavior change)
Blocked by: none

Spec: `../spec.md`. This ticket owns the pyte-facing code in
`app/widgets/terminal_view.py` and the few places outside it that reach into
pyte (`app/widgets/terminal_card.py`, `app/grapheme_cells.py`,
`app/screen_snapshot.py`, `app/soft_wrap.py`, `app/input_caret.py`).
Ticket 07 waits on this one.

## Why

The terminal view uses pyte directly in about 107 places
(`self.screen.*`, `self.stream`, `history.top.pushed`), plus the
`_FastHistoryScreen` subclass and the grapheme draw that replaces pyte's
`Screen.draw`. A Rust engine can't slot in under that. A narrow interface
first lets the Rust engine (ticket 07) plug in behind it, and lets the
existing tests check either engine through the same calls.

## What to do

1. Read every pyte use and write down what the view actually needs. Expect
   roughly: `feed(text)`, `resize(cols, rows)`, `reset()`, size, cursor
   (position, hidden), a row of cells by index on screen and in history
   (each cell's text and style: fg, bg, bold, italics, underline, reverse,
   strikethrough), the total pushed-history count and history length, the
   dirty-row set, and the modes the view reads.
2. Define it as a Python class, `ScreenModel`, in a new Qt-free module
   (`app/screen_model.py`), with a `PyteScreenModel` that wraps the current
   pyte objects and moves `_FastHistoryScreen`, the history counter and the
   grapheme draw behind it.
3. Decide where the view's pre-pass belongs. `TerminalView.feed` strips
   private-marker CSI before pyte sees it, carries partial escapes between
   chunks, tracks DECSET modes pyte ignores (bracketed paste, mouse modes,
   cursor keys) and splits frames. Move the parts that are about parsing
   into the model; keep the parts that are about the view in the view.
   Write the split down in the module docstring; ticket 07 implements the
   model half in Rust.
4. Switch every caller to the interface. Nothing outside
   `app/screen_model.py` imports pyte afterwards; add a smoke check that
   greps for it.
5. Prefer bulk calls over per-cell ones where the view loops (for example
   "the text of rows a..b", "the styled cells of row r"), since every call
   will cross into Rust later.

## Constraints

- No behavior change. The full suite must pass unchanged, including every
  terminal-rendering check (`docs/agents/terminal-rendering.md`:
  `request_repaint` row take-back, `RENDER-DUP`).
- Don't move rendering logic into the model. The model is the grid; painting,
  selection, links, word starts and reply marks stay in the view.
- `feed` and `paintEvent` `PERF` timings must not get worse. Compare
  before/after on a replay of a real screen (`tools/render_replay.py`).

## Done when

- pyte is imported only in `app/screen_model.py`.
- Full suite green, `PERF` feed and paint not worse on the same replay.
