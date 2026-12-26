# Windows performance: fix the hangs, then move the hot paths to Rust

Status: ready-for-agent

Goal: make AI Hive faster and more responsive on Windows without rewriting
it. Most of the app stays Python and Qt. Only the pieces that measurably cost
CPU time or process start-ups move to Rust, and each one keeps its Python
version as the reference and the fallback.

## Evidence (the user's machine, 2026-12-05 to 2026-12-08)

From the `PERF` lines in `%APPDATA%\AIHive\AI Hive\session.log`
(`app/perf_audit.py` explains each field):

- **Startup** took 0.8 to 3.4 s. `imports` (mostly PySide6) dominates. Rust
  does not help here, so startup is out of scope.
- **129 stalls** (GUI thread busy over 150 ms): 10 were mostly `feed`
  (pyte parsing 117k to 140k chars in 68 to 138 ms), 9 were mostly `paint`
  (up to 195 ms at 154x34), and **110 named neither**.
- **3 hangs**. Two lasted 21 to 22 s, both in
  `TerminalView._classify_link` called from `paintEvent` via
  `_rescan_links`: an `os.path.exists()` on the GUI thread.
- Code comments record more measured costs of pyte: a full 512 KiB replay
  takes about 1.25 s (`terminal_card.py`, `REPLAY_PROJECT_CAP`), restoring a
  large card at startup takes 0.4 to 0.6 s per card and a 14-agent launch
  stalled the GUI up to 1.2 s (`main_window.py`, launch queue docstring).
- Python process start-up measured 36 to 99 ms. Claude runs
  `pythonw session_hook.py` at the end of every turn of every agent, and laned
  agents also run it on every edit and every prompt. Each Claude agent also
  keeps a `pythonw -m app.mcp_server` alive (two processes, because the venv
  launcher starts the base interpreter). The Python processes running at the
  time used about 610 MB together.

## Decisions so far

- No full Rust rewrite, no UI rewrite. Qt is already C++, the UI glue is not
  the bottleneck, and the 54k lines of Python tests are what protect the
  invariants in `CLAUDE.md`.
- The worst problem (the 22 s hangs) is blocking I/O on the GUI thread. Fix
  it in Python first (ticket 01). Rust would not fix it.
- Explain the 110 unnamed stalls before optimizing anything else on a guess
  (ticket 02).
- Rust pieces ship prebuilt and never require a Rust toolchain on the user's
  machine. Every Rust piece has a Python fallback that runs when the binary
  is missing or fails to load (ticket 03).
- The terminal engine moves behind a Python seam first (ticket 06), so the
  existing tests check the Rust engine through the same interface, and a
  differential test compares it to pyte byte for byte (ticket 07).
- Out of scope: Linux/macOS, startup import time, sessions, lanes, git,
  accounts, reviewers and process lifecycle. Those are I/O bound and hold
  most of the hard-won invariants.

## Tickets

01 and 02 shipped in 0.76.0. The status line in each ticket is current.

| # | Ticket | Kind | Blocked by |
|---|---|---|---|
| 01 | [Link check off the GUI thread](issues/01-link-check-off-gui-thread.md) | Python | none |
| 02 | [Name the unexplained stalls](issues/02-name-the-unexplained-stalls.md) | Python | none |
| 03 | [Rust build and shipping](issues/03-rust-build-and-shipping.md) | infra, needs a user decision | none |
| 04 | [Rust session hook](issues/04-rust-session-hook.md) | Rust | 03 |
| 05 | [Rust MCP server](issues/05-rust-mcp-server.md) | Rust | 03 |
| 06 | [Screen model seam](issues/06-screen-model-seam.md) | Python refactor | none |
| 07 | [Rust screen engine](issues/07-rust-screen-engine.md) | Rust | 03, 06 |
| 08 | [Parse PTY output off the GUI thread](issues/08-parse-off-gui-thread.md) | Rust + Python | 07 |
| 09 | [Paint from styled runs](issues/09-paint-from-styled-runs.md) | Rust + Python | 07 |
| 10 | [Transcript parsing](issues/10-transcript-parsing.md) | maybe | 02 |

01, 02, 03 and 06 can run in parallel. 04 and 05 are small and independent
of each other.

## Rules every ticket follows

- Read `CLAUDE.md` first. Every bug fix gets a regression check in
  `tests/smoke/<area>.py`.
- Test with `.venv\Scripts\python.exe tests\smoke_test.py --quick` while
  working and the full suite before flagging the work done.
- Measure before and after with the `PERF` lines and put both numbers in the
  commit message. A change that doesn't move a number isn't done.
- Lane agents don't bump `__version__` or edit `CHANGELOG.md`; the integrator
  does that (`docs/agents/integration.md`).
- No em dash in any string the user sees.
