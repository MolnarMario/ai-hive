# Name the unexplained stalls

Status: done
Type: research + task
Blocked by: none

Spec: `../spec.md`. This ticket owns `app/perf_audit.py` and the small
timing hooks it adds elsewhere.

## Why

`StallProbe` (`app/perf_audit.py`) names only two causes of a stall:
`TerminalView.feed` and `TerminalView.paintEvent`. In the user's log, 110 of
129 stalls had neither (`feed=0 paint=0`), so nobody knows what froze the
window. Optimizing anything else before knowing that is guessing. Ticket 10
waits on this one.

## What to do

1. Add a small, cheap section timer to `perf_audit`: a context manager or
   decorator `perf_section("name")` that adds elapsed time to a per-tick
   accumulator, only on the GUI thread, near zero cost when nothing stalls.
   The existing `_perf_feed_s` / `_perf_paint_s` globals in `terminal_view`
   can become two sections of it.
2. Wrap the likely suspects (read the code to find more):
   - session saves (`SessionStore` save path and `_agent_dict_safe`)
   - lane snapshot results applied on the GUI thread (`lane_service.py`,
     the `lanesChanged` handlers in `main_window.py`)
   - anything that runs `subprocess` or `git` on the GUI thread
   - transcript work on the GUI thread
     (`file_activity.activity_for_agent` from `agent_file_map.py`,
     `transcripts.scan_tool_use` from `workspace_manager.py`)
   - the session-sync and usage-poll timers (`session_sync.py`,
     `usage_poll.py`)
   - widget builds: dialogs, the sidebar rebuild, the event log window
   - Python garbage collection: `gc.callbacks` gives the start and stop of
     each collection, which can be long with large pyte histories.
3. Extend the `PERF stall` line with the top two named sections over 20 ms,
   for example `top=save:140,gc:60`. Keep the line format backwards
   compatible: add fields, don't rename the existing ones.
4. Add `tools/perf_summary.py`: reads a `session.log` path from argv and
   prints counts and total time per cause, plus how many stalls stay
   unnamed. Read-only; never touches the live log except to read it.

## Constraints

- The probe must stay cheap: measure the overhead in a test and keep it
  under 1 percent of a 50 ms tick.
- Do not change `STALL_MS`, `TICK_MS`, `HANG_S` or the line rate limits.
- Tests use temp `SessionStore` paths only, never the real `%APPDATA%`.

## Done when

- A test makes a fake section sleep past `STALL_MS` and checks the
  `PERF stall` line names it.
- After the user runs the app for a day, `tools/perf_summary.py` names the
  cause of most stalls. Append the summary under `## Comments` here; it
  decides whether ticket 10 goes ahead and may justify new tickets.

## Comments

- Shipped in 0.76.0 (`app/perf_sections.py`, `tools/perf_summary.py`,
  commit 6cbc738).
- Still open: the `tools/perf_summary.py` summary after a day of real use.
  Ticket 10 waits on it.
