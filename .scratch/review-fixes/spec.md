# Code review fixes (AI Hive 0.60.6)

Status: ready-for-agent

Fixes for the code review of AI Hive 0.60.6 at `8785eb8`. A GPT-6.2 Sol
review listed 18 findings. Claude (Opus 5.5) checked each one against the
code, reproduced two of them, and then argued the ranking and the fixes
through with GPT-6.2 Sol (high) until both agreed. This spec is that agreed
result. The six tickets under `issues/` group the findings so that one
agent can fix each group without touching another group's code.

The tickets stand on their own. The original review
(`AI-HIVE-CODE-REVIEW.md` in the user's main checkout) isn't in the repo,
and you don't need it.

Line numbers below are as of `8785eb8`. If one has moved, search for the
function name.

## How to use this

- Take ONE ticket. Set its `Status:` line to `claimed` and commit that
  first. One agent per ticket, each in its own lane.
- Read the whole ticket before you write code. Each one gives the current
  behavior with code references, the fix both reviewers agreed on, the
  tests to add and the traps to avoid.
- Where a ticket says "agreed", the design question is settled. Where it
  says "your call", pick the simplest thing that meets "Done when".
- If something in a ticket turns out to be wrong when you check the code,
  say so under `## Comments` in that ticket and fix what is really there.
- Follow CLAUDE.md. The invariants it lists are not optional, and several
  tickets name the ones that apply to them.
- Every fix needs a regression check in `tests/smoke/<area>.py`
  (CLAUDE.md "Verifying changes"). Run the area module (`-m <area>`), then
  `--quick` before you flag the work.
- Don't bump the version, edit CHANGELOG.md or change the README check
  count. The integrator does that.
- Ship through the normal lane flow in `docs/agents/integration.md`
  ("Lane agents"): merge origin/main, area tests, GPT-6-Luna review, then
  the `Task done` commit. When you finish, set the ticket's `Status:` to
  `resolved`.

## Agreed ranking

| Rank | Finding | Severity | Ticket |
|---|---|---|---|
| 1 | #3 An unavailable project folder permanently redirects a workspace to `~` | P1 | 02 |
| 2 | #6 A bad session file stops AI Hive from opening, with no message, and the good backup gets rotated away | P1 | 01 |
| 3 | #2 Sync silently overwrites gitignored local files | P1 | 03 |
| 4 | #11 A scheduled send fires hours late after the PC sleeps | P1 | 04 |
| 5 | #4 Scheduled sends combine into one prompt, append to a draft, or report a dropped message as sent | P2 | 04 |
| 6 | #10 Two Grok cards in one folder resume the same conversation | P2 | 05 |
| 7 | #8 Lane removal proceeds when the junction scan could not read a folder | P2 | 03 |
| 8 | #1 A failed clone can delete a folder some other process created | P2 | 03 |
| 9 | #9 A Gemini card gets repinned by activity outside AI Hive or in another folder | P2 | 05 |
| 10 | #5 A failed package install after a self-update leaves the new code active | P2 | 01 |
| 11 | #12 Manual self-update installs a different commit than the one it showed | P2 | 01 |
| 12 | #13 Workspace sync can move a branch the user switched to mid-sync | P2/P3 | 03 |
| 13 | #7 Lane restore and repair accept a different repository at the lane path | P3 | 02 |
| 14 | #16 A refused Claude migration still launches the older native binary | P3 | 05 |
| 15 | #15 A failed Job Object assignment goes unnoticed | P3 | 06 |
| 16 | #14 The board pipe decodes oversized frames and trusts the request shape | P3 | 06 |
| 17 | #18 The smoke harness inherits `CODEX_HOME` and git discovery from the caller | P3 | 06 |
| 18 | #17 The schedule confirmation can say "tomorrow" for the day after | P3 | 04 |

One more fix came out of the discussion and is in ticket 01: a startup
guard in `main.py`. Only the PySide6 import is guarded today, so under
`pythonw` any startup exception (a bad session file, a missing package)
exits with no message at all. That silent exit is what turns #5 and #6
into "AI Hive will not open".

## Tickets

| Ticket | Findings | Main files |
|---|---|---|
| [01 Startup, session file and self-update](issues/01-startup-session-update.md) | #6, startup guard, #5, #12, and #2's self-update call | `app/session_store.py`, `main.py`, `app/self_update.py`, `app/widgets/self_update_dialog.py` |
| [02 Restore that trusts a missing or foreign folder](issues/02-restore-missing-folders.md) | #3, #7 | `app/workspace_manager.py` (`load_session_dict`), `app/coordination.py` (`ensure`), `app/process_worker.py` (piped cwd), `app/lanes.py` (identity) |
| [03 Git operations that can lose local files](issues/03-git-operations.md) | #2, #13, #8, #1 | `app/workspace_sync.py`, `app/lanes.py` (`refresh_lane`, `directory_links`), `clone_default_branch` in `app/widgets/main_window.py` |
| [04 Scheduled sends](issues/04-scheduled-sends.md) | #11, #4, #17 | `app/widgets/main_window.py` (scheduled delivery), `app/terminal_agent.py` (`nudge`, submits), `app/scheduled_send.py` |
| [05 Provider resume and pinning](issues/05-provider-resume.md) | #10, #9, #16 | `app/terminal_agent.py` (`_recover_missing_resume_target`), `app/session_sync.py`, `app/workspace_manager.py` (`sync_live_sessions`), `app/cli_install.py`, `app/providers.py`, README |
| [06 Hardening](issues/06-hardening.md) | #15, #14, #18 | `app/process_worker.py`/`app/pty_worker.py` (job assign), `app/orchestrator_bridge.py`, `tests/smoke/harness.py` |

None of the tickets blocks another. The order to staff them is 01, 02 and
03 first (data loss and "will not open"), then 04, then 05, then 06.

## Where the tickets share files

These spots are split on purpose. Stay inside your own ticket's part.

- `main.py`: only ticket 01 edits it. Ticket 05 puts its Grok guard in
  `TerminalAgent._recover_missing_resume_target`, not in main.py's restore
  loop.
- `app/self_update.py`: only ticket 01. That includes the
  `--no-overwrite-ignore` flag from #2 on the self-update merge
  (`self_update.py:352`).
- `app/lanes.py`: ticket 02 owns `_is_worktree`, `repair_lane` and the
  identity check `lane_status` relies on. Ticket 03 owns `directory_links`,
  `_discard_fresh_lane`, the junction guard in `remove_lane` and
  `refresh_lane`.
- `app/workspace_manager.py`: ticket 02 owns `load_session_dict`, ticket 05
  owns `sync_live_sessions`.
- `app/widgets/main_window.py`: ticket 02 owns `autostart_active_workspace`
  and its hold logic, ticket 03 owns `clone_default_branch` and its dialog
  caller, and ticket 04 owns `_tick_schedules`, `_deliver_scheduled` and
  the schedule dialog's `_send_now`.

## Facts already established (no need to re-check)

- Git 2.51.2 (the installed version): `git merge --ff-only` overwrites a
  gitignored local file that an incoming commit starts tracking, and exits
  0. With `--no-overwrite-ignore` it aborts with "The following untracked
  working tree files would be overwritten by merge". Reproduced on a
  scratch repo.
- A `session.json` in cp1252 with `…` (byte 0x85), which is what
  PowerShell 5.1 `Set-Content` writes, makes `SessionStore.load()` raise
  `UnicodeDecodeError`. That error is a `ValueError`, not a
  `json.JSONDecodeError` or an `OSError`, so it escapes `load()`.
  Reproduced.
- The venv runs Python 3.13, so `os.path.isjunction` and
  `DirEntry.is_junction` exist.
