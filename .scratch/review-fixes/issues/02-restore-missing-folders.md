# Restore that trusts a missing or foreign folder

Status: ready-for-agent

Findings: #3 (P1, rank 1 overall) and #7 (P3). Spec: `../spec.md`.

This ticket owns `WorkspaceManager.load_session_dict`,
`MainWindow.autostart_active_workspace` and the hold logic around it,
`WorkspaceBoard.ensure`, the piped worker's working directory, and the lane
identity check (`lanes._is_worktree`, `repair_lane`, and what
`lane_status` relies on). Ticket 03 also edits `app/lanes.py`, but only
`directory_links`, `_discard_fresh_lane`, the junction guard in
`remove_lane` and `refresh_lane`. Ticket 05 edits `sync_live_sessions` in
the same file as you. Stay out of those.

## A. #3: an unavailable project folder permanently redirects a workspace (P1)

### What happens now

- `load_session_dict` (`app/workspace_manager.py:1252-1255`) replaces a
  workspace's `project_path` with `os.path.expanduser("~")` whenever the
  saved folder doesn't exist at load time.
- A non-laned agent's missing `cwd` is replaced with the workspace path
  (`:1276-1279`), which by then may be `~`.
- `to_session_dict` saves `w.project_path` (`:1223`) and each agent's spec,
  so the next save makes the substitution permanent.
- `autostart_active_workspace` (`app/widgets/main_window.py:9485-9534`)
  starts every agent that was running, with no hold, so the agents boot in
  the home folder.
- Likely triggers: a drive that mounts late at login (USB, network share,
  OneDrive, BitLocker), or a project folder that was renamed or moved.
- Laned agents already do this right: a missing lane folder holds the start
  and queues a repair at the same path (`:1276`, `:1281-1283`,
  `MainWindow._start_lane_repairs` at `main_window.py:5995`).

Two more ways a missing folder gets masked (Sol found these, and Claude
checked them). Both become live bugs as soon as the paths stop being
replaced:

- `WorkspaceBoard.ensure()` (`app/coordination.py:310-319`) runs
  `os.makedirs(<project>/.aihive)`. That recreates a missing project folder
  as an empty one whenever its parent exists (a renamed or moved folder).
  The next `isdir` check then passes and agents start in an empty folder.
  Its caller's comment at `workspace_manager.py:1041` ("project dir missing
  / read-only") assumes it fails instead. `ensure()` is also called from
  `coordination.py:341`, `:440` and `app/lane_service.py:393`.
- The piped worker sets a working directory only if it exists
  (`app/process_worker.py:1050-1051`). Otherwise the child inherits AI
  Hive's own working directory, the app folder.

### Fix (agreed)

1. Keep configured paths as saved. Don't replace a workspace's
   `project_path` or an agent's `cwd` when the folder is missing. Track
   "missing right now" at runtime only. If you add a persisted field,
   CLAUDE.md's three-part rule applies (dirty/save, `load_session_dict`,
   `SESSION_VERSION`). Try not to need one.
2. Hold every affected start with a visible reason. For an agent whose
   `cwd` is missing, call `agent.hold_start(...)`
   (`app/terminal_agent.py:895`) with a reason that names the folder and
   says what to do (e.g. "[folder not found: D:\proj. Reconnect the drive,
   then press a key to try again]"). Leave `coming` False.
3. Keep autostart intent across saves. Today a held agent is saved with
   `"running": false` (`workspace_manager.py:1086-1088` counts only
   running, queued, asleep, or auto-created agents). That means one save
   while the drive is away loses the autostart for good. A held agent
   whose folder is missing and which was restored as running
   (`autostart_on_restore`) must keep saving as running.
4. Retry. When something tries to start a held, folder-missing agent (a
   keypress, a workspace switch, Resume all), re-check the folder. If it
   is back, release the hold and start. Nothing new is needed for a
   keypress to reach the start path: a held start already goes through
   `TerminalAgent._held()` (`terminal_agent.py:958-965`).
5. Let the user choose a replacement folder explicitly. If there is
   already a way to change a workspace's folder, reuse it. If not, a retry
   is enough for this ticket, and you can file the replacement picker as a
   follow-up under `## Comments`.
6. Records whose path was never set (empty string) keep today's default
   (`~`). Only a configured path is preserved.
7. `WorkspaceBoard.ensure()` must never create the project folder. Check
   `os.path.isdir(self.project_path)` first, create only the `.aihive`
   folder with `os.mkdir`, and return False when the project folder is
   missing.
8. Piped worker: when `spec.cwd` is set but missing, fail the start with a
   clear message. Never inherit AI Hive's folder.
9. Workspace sync and the board must not act on a missing folder either.
   Spot-check that sync skips with a sentence rather than erroring
   repeatedly.

### Rules that apply

- A laned agent's cwd never leaves its lane, and the existing lane-repair
  path stays as it is (CLAUDE.md, "Agent lanes").
- Agents belong to the model (`TerminalAgent` parented to
  `WorkspaceManager`). Teardown goes through the manager.
- Don't start anything from `load_session_dict`. It creates agents idle,
  and the caller decides what starts.
- Watch for a GUI-thread stall. `os.path.isdir` on an unreachable network
  path can block for seconds. If retries poll, do it off the GUI thread or
  only on user action.

## B. #7: lane restore and repair accept a different repository at the lane path (P3)

### What happens now

- `lanes._is_worktree(root)` (`app/lanes.py:463-467`) checks only that
  `<root>/.git` exists and that `git rev-parse --show-toplevel` equals
  `root`.
- `repair_lane` (`:559`) and `lane_status` (`:659`) trust that result, and
  restore doesn't check at all when the folder exists (`load_session_dict`,
  `workspace_manager.py:1276`).
- Concrete sequence (Sol): the main repo is re-cloned, the old lane folder
  is kept to salvage files, and its broken `.git` pointer is replaced by
  making that folder a standalone repo. The path and toplevel now match,
  but the git common dir differs. The old agent then resumes its lane
  conversation inside that other repository, and repair adds the shared
  dependency junctions there.
- It needs deliberate reuse of the exact path, hence P3. The fix is cheap.

### Fix (agreed)

- Verify identity, not just shape. Inside a lane, `common_dir(root)` must
  equal `common_dir(repo)` (helper at `lanes.py:201`). Optionally, the
  repo's `git worktree list --porcelain` should also list `root`. Apply
  this in `_is_worktree` (or a new identity helper that it and
  `lane_status` use), so repair, status and removal all get it.
- At restore, `load_session_dict` runs on the GUI thread, and lane git
  calls belong on the `lane_ops` queue (CLAUDE.md). Use
  `lanes.read_common_dir(path)` (`lanes.py:208`, "common_dir without
  running git, for callers on the GUI thread") to compare the lane folder
  with the repo. On a mismatch, treat the lane like a missing one: hold the
  start with a reason and queue it for repair.
- Repair must then refuse (`LaneError("exists", ...)`) without touching the
  folder, and the card stays held with a reason that says the folder at the
  lane path belongs to another repository.

## Tests

- `tests/smoke/sessions.py` (restore, near `test_persistence_resume`):
  - save a workspace and agents whose folders then disappear, and reload:
    the configured paths survive a save, nothing starts, the hold reason
    names the folder, and `"running"` stays true in the saved file;
  - recreate the folder and trigger a start: the agent starts in the right
    folder;
  - a record with an empty path still defaults to `~`.
- `tests/smoke/board.py`: `ensure()` on a missing project folder returns
  False and creates nothing.
- `tests/smoke/processes.py`: a piped spec with a missing cwd fails its
  start and doesn't run in the app folder. Stub the program, and never
  start a real AI CLI (CLAUDE.md).
- `tests/smoke/lanes.py`: a standalone repo at a lane's root is rejected
  by the identity check, restore holds the agent, and `repair_lane`
  raises without changing the folder.
- Every test agent's cwd is `SCRATCH_CWD` or a temp folder, never a real
  project (CLAUDE.md).

## Done when

- A missing workspace or agent folder never rewrites the saved path, never
  starts an agent elsewhere, and never gets silently recreated.
- Held agents keep their autostart intent across saves and start once the
  folder is back.
- A lane folder that belongs to another repository is never started in or
  repaired into.
