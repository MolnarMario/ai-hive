# Paint from styled runs

Status: ready-for-agent
Type: task
Blocked by: 07

Spec: `../spec.md`. This ticket owns `TerminalView.paintEvent` and the
helpers it calls for text drawing.

## Why

`paintEvent` walks the grid cell by cell in Python. The user's log has
paints of 47 to 195 ms at 154x34. Every cell crosses from the screen model
into Python and gets its own style lookup. The Rust engine can hand back each
visible row as runs of same-style text, so Python makes one `drawText` per
run instead of per cell.

## What to do

1. Add a bulk call to the Rust model: for rows a..b, the runs
   `(col, width_in_cells, text, style_id)` plus a small style table. Wide
   characters and grapheme clusters keep their cell widths.
2. `paintEvent` draws backgrounds per run and text per run, then the
   overlays it draws today on top: selection, link underlines, Bionic-reading
   word starts (`word_starts.py`), reply marks, the cursor, the input caret.
   Overlays that need per-cell positions compute them from the run's column
   and width, not by asking for cells again.
3. Cache rows that didn't change (the model's dirty set) as pixmaps or
   per-row draw lists, and only rebuild changed rows.
4. Keep the pyte fallback drawing the old way, or give `PyteScreenModel` a
   Python version of the same runs call.

## Constraints

- Monospace cell alignment must hold exactly: a run's glyphs may not drift
  from the cell grid (fallback fonts, emoji). Draw at each cluster's cell
  position when a run holds anything that isn't plain single-width text.
- Read `docs/agents/terminal-rendering.md` first; repaint rules apply.

## Done when

- `PERF` paint at 154x34 on the same replay is at least 5x faster; numbers
  in the commit message.
- The same replays render pixel-identical before and after. The suite only
  saves screenshots (`tests/smoke/harness.py`, `SHOTS`) and never compares
  them, so add a check that renders a set of synthetic screens (colors,
  wide and emoji clusters, selection, links, cursor) with the old and new
  paint path and compares the images.
- Full suite green under both engines.

## Comments

- The paint numbers above predate 8d60d24 (0.81.2), which reuses unchanged
  terminal pixels and may cover part of step 3. Measure a new baseline
  first.
