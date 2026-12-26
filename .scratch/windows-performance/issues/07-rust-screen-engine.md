# Rust screen engine

Status: ready-for-agent
Type: task
Blocked by: 03, 06

Spec: `../spec.md`. This ticket owns `native/aihive-term` and a
`RustScreenModel` next to `PyteScreenModel` in `app/screen_model.py`.

## Why

pyte is the only measured CPU hot path:

- `feed` of 117k to 140k chars took 68 to 138 ms on the GUI thread
  (`PERF stall` lines on the user's machine).
- A full 512 KiB replay takes about 1.25 s (`terminal_card.py`), which is
  why replays are capped. Restoring a large card at startup costs 0.4 to
  0.6 s, and a 14-agent launch stalled the GUI up to 1.2 s.
- pyte has correctness gaps the app patches around: it drops text after a
  zero-width code point (`grapheme_cells.py` replaces its `draw`),
  mis-parses private-marker CSI as SGR, and ignores DECSET private modes.

A Rust VT parser should cut parsing cost by one to two orders of magnitude
and remove those patches.

## What to do

1. Implement the `ScreenModel` interface from ticket 06 in Rust (PyO3,
   `abi3`), as `RustScreenModel`.
2. Recommended: the `vte` crate for parsing plus an own grid, written to
   match the behavior the suite pins today: pyte's semantics plus the
   ConPTY grapheme model documented in `app/grapheme_cells.py` (VS16 makes a
   cluster two cells, zero-width joins the cell before the cursor, a
   two-cell cluster wraps whole, and so on). `alacritty_terminal` is the
   alternative; it reflows on resize, which pyte can't, but its semantics
   differ from what the tests pin. Treat reflow as a later ticket.
3. Differential test, the gate for this ticket:
   - `tools/screen_diff.py <folder>`: feeds every raw VT file in a folder
     through both models, in chunks of varied sizes (escapes split across
     chunks), at the recorded sizes, and reports the first differing cell,
     cursor or history count.
   - Run it by hand over the user's screen snapshots
     (`<session-dir>\screens\`) and `RENDER-DUP` dumps. **These hold the
     user's conversations: read them in place, never copy them into the
     repo or a test fixture.**
   - Commit synthetic fixtures for the suite instead: Claude-like frames,
     emoji and grapheme cases from `grapheme_cells.py`, scroll regions,
     alternate screen, ED 3, wide characters at the last column.
4. Switch: an Options-free internal setting, `AIHIVE_SCREEN_ENGINE=rust|pyte`
   in the environment, default `rust` when `native_loader` finds the module,
   `pyte` otherwise. pyte stays as the fallback.
5. Run the whole suite under both engines (a runner flag or env var).

## Constraints

- `request_repaint` takes a ROW away and gives it back, never a column, and
  `RENDER-DUP` must keep working. Read `docs/agents/terminal-rendering.md`
  before starting.
- History is capped at `HISTORY_LINES` like now; the pushed counter must
  keep counting past the cap (`_CountingDeque` semantics).
- Release the GIL while parsing (`py.allow_threads`) so ticket 08 can move
  parsing off the GUI thread.

## Done when

- `tools/screen_diff.py` shows no differences on the synthetic fixtures and
  on the user's local snapshots (report the run under `## Comments`, without
  any of the content).
- Full suite green under both engines.
- `PERF` feed on the same replay is at least 10x faster; put the numbers in
  the commit message.

## Comments

- The feed numbers above predate f1a8f71 (0.79.1), which made the pyte feed
  about 1.9x faster. Measure a new baseline first.
