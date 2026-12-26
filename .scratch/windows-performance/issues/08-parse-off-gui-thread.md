# Parse PTY output off the GUI thread

Status: ready-for-agent
Type: task
Blocked by: 07

Spec: `../spec.md`. This ticket owns the output path from
`app/pty_worker.py` into `TerminalView.feed`.

## Why

Today a daemon thread per agent reads pywinpty, hands chunks to the GUI
thread through a queued signal, a 33 ms timer batches them, and
`TerminalView.feed` parses them on the GUI thread (`pty_worker.py`
docstring). Even with the Rust engine, a 15-agent hive parses every byte on
one thread that also paints and handles input. With the engine releasing the
GIL, parsing can happen on the reader thread instead, and the GUI thread only
learns which rows changed.

## What to do

1. Keep pywinpty and the spawn exactly as they are. Owning ConPTY in Rust is
   out of scope: the spawn carries the Job Object, the Ctrl+C flag
   (`enable_ctrl_c_for_children`) and the stripped environment
   (`agent_environment`), and those are invariants in `CLAUDE.md`.
2. The reader thread feeds the Rust model directly. The model guards its
   grid with a lock; the GUI thread reads a consistent snapshot of the
   visible rows when it paints.
3. The GUI thread gets a coalesced "changed" signal (at most one per
   frame), not the bytes.
4. Everything that reacts to the byte stream must still see it, in order:
   the raw VT tail for `screen_snapshot.py`, the replay buffer, `RENDER-DUP`
   detection, the task-delivery check that Claude drew the typed text before
   Enter (`_write_task_to_pty`, 350 ms minimum), prompt and limit detection.
   List every consumer of the current `feed` path before changing it, and
   keep each one either on the GUI thread with the same ordering or make it
   thread-safe.
5. A resize must not race a parse: resize takes the same lock, and the
   `request_repaint` row take-back keeps its order with respect to output.

## Constraints

- Never call `QProcess.terminate()`; don't change stop or kill.
- Task delivery timing (`_write_task_to_pty`) must not change: a CR read in
  the same chunk as the text is swallowed as part of the paste.
- The pyte fallback keeps the current GUI-thread path.

## Done when

- With 10 agents streaming output, the `PERF stall` count with `feed` as
  the top section drops to zero (ticket 02's line format).
- Full suite green, including the e2e test.
- First-task delivery checks in the suite still pass.
