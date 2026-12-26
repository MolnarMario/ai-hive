# Transcript parsing

Status: needs-triage
Type: research
Blocked by: 02

Spec: `../spec.md`. Go ahead only if ticket 02's measurements show
transcript work causing stalls.

## Why it might matter

Claude transcripts are JSONL files that grow to tens of MB.
`file_activity.parse_transcript` reads a whole transcript, and
`agent_file_map.py` calls `file_activity.activity_for_agent` for every agent
when it refreshes, which looks like GUI-thread work.
`workspace_manager.py` calls `transcripts.scan_tool_use`, and
`transcripts.py` backs transcripts up on a worker thread. Python worker
threads still hold the GIL while they parse JSON, so even worker-thread
parsing can make the GUI late.

None of this is measured yet. It may explain part of the 110 unnamed stalls,
or none of them.

## What to do, in order, stopping when the stalls are gone

1. From ticket 02's summary, find which transcript calls show up and how
   long they take.
2. Move any transcript parsing that runs on the GUI thread to a worker
   (Python), with results applied on the GUI thread.
3. Make the parsing incremental: remember each file's size and offset, and
   parse only the appended lines (transcripts are append-only; a file that
   got smaller was rewritten, so start over).
4. Only if parsing on workers still causes GIL stalls after 2 and 3: a Rust
   function in `aihive-term` (or a new crate) that scans a JSONL range with
   the GIL released and returns just the fields `file_activity` and
   `transcripts.scan_tool_use` need.

## Constraints

- `transcripts.py` backups are a data-safety feature: don't change what is
  copied, when, or the `.max.jsonl` high-water rule.
- Every reader stays best-effort: a malformed line is skipped, never raised.

## Done when

- Ticket 02's summary shows no transcript cause above 20 ms, or this ticket
  is closed as not needed with the numbers that show it.
