# Link check off the GUI thread

Status: done
Type: task
Blocked by: none

Spec: `../spec.md`. This ticket owns the link code in
`app/widgets/terminal_view.py` (`_rescan_links`, `_row_links`,
`_classify_link`, `_link_at`, `_span_at` and their callers).

## What happens now

`paintEvent` (`terminal_view.py`, around line 4970) builds a signature of the
visible rows and, when it changed, calls `_rescan_links(lines)`.
`_rescan_links` -> `_row_links` -> `_classify_link` calls `os.path.exists()`
and `os.path.isdir()` for every path-looking token, and `_row_links` extends a
path with spaces up to `_SPACED_PATH_WORDS` (8) more words, one stat per try.

All of that runs on the GUI thread, inside a paint. The signature changes on
almost every frame Claude draws (spinner, streaming text), so the scan runs
many times a second while an agent works.

A stat on a path that names a slow, sleeping or missing network location
(a mapped drive, `\\server\share`, a OneDrive placeholder) can block for
tens of seconds. The user's log has two hangs of 21 and 22 s with this stack:

```
PERF hang gap=22310 stack=app/widgets/terminal_view.py:3817 _classify_link
  < _row_links < _rescan_links < paintEvent < event < main.py:812 main
```

`_link_at` (a Ctrl+click or right-click) also calls `_classify_link`
directly on the GUI thread.

## What to do

1. Paint must never touch the filesystem. Split classification in two:
   - a pure, synchronous part: tokenizing, URL detection and the path-shape
     pre-filter (`_maybe_link`). URLs underline immediately.
   - a filesystem part (exists / isdir and the spaced-path extension) that
     runs on a worker thread.
2. Cache filesystem answers by absolute path with a short lifetime (a few
   seconds; a file Claude just wrote should underline soon after). A token
   whose answer isn't cached yet just isn't underlined until the worker
   answers; the worker's answer triggers one `update()`.
3. Coalesce: only the newest visible screen's tokens matter. Drop queued
   requests for screens that are already gone, and never queue the same path
   twice.
4. One slow path must not block the rest. Use a small pool (2 to 4 threads)
   or a per-path timeout, and remember a path that timed out as "not a link"
   for longer (a minute), so a dead network share isn't retried every frame.
5. Skip UNC paths (`\\server\...`) and paths on drive letters that
   `GetDriveTypeW` reports as `DRIVE_REMOTE` or `DRIVE_NO_ROOT_DIR` in the
   background scan entirely. Ctrl+click still opens them (step 6).
6. `_link_at` on a click may block briefly, because the user asked for it,
   but put it behind the same worker with a timeout (about 2 s) and do
   nothing if it doesn't answer in time.
7. Keep everything the module docstring promises: spaced paths join into one
   link, the underline and the click use the same span, relative paths
   resolve against `set_base_dir`, hover does no filesystem work.

## Constraints

- No em dash in user-visible strings.
- The worker must be torn down cleanly when the view is deleted (cards are
  deleted and recreated; agents outlive cards, see `CLAUDE.md`).
- Don't add filesystem work anywhere else on the paint path.

## Done when

- A stub `os.path.exists` that sleeps 5 s no longer stalls `paintEvent`
  (regression check in `tests/smoke/terminal.py`: paint returns in well under
  `perf_audit.STALL_MS` with the stub in place, and the link appears after
  the worker answers).
- Existing link checks in `tests/smoke/terminal.py` still pass (spaced paths,
  relative paths, painted span equals clicked span).
- No `PERF hang` with `_classify_link` on its stack after a day of real use.

## Comments

- Shipped in 0.76.0 (`app/link_probe.py`, commit 9c0c941).
