# Startup, session file and self-update

Status: ready-for-agent

Findings: #6 (P1), the startup guard (new, agreed), #5 (P2), #12 (P2), and
#2's self-update call. Spec: `../spec.md`.

This ticket owns `main.py`, `app/session_store.py`, `app/self_update.py`
and `app/widgets/self_update_dialog.py`. No other ticket edits them.

## A. #6: a bad session file stops AI Hive from opening (P1)

### What happens now

- `SessionStore.load()` (`app/session_store.py:20-38`) catches only
  `json.JSONDecodeError` and `OSError`. A file that isn't valid UTF-8
  raises `UnicodeDecodeError`, a `ValueError` subclass, which escapes.
  Reproduced with a cp1252 `…`, which is what PowerShell 5.1 `Set-Content`
  writes. CLAUDE.md records that session.json has been hand-edited with
  PowerShell before.
- `main()` calls `store.load()` with no guard (`main.py:417-418`), and the
  launcher is `pythonw` (`AI Hive.bat`). So the app exits with no message on
  every launch, and the file is not even renamed to `.json.bak`.
- A valid JSON file whose root isn't an object (`[]`, `"x"`) returns `{}`
  without the `.bak` rename (`session_store.py:27-28, 38`). The next save
  then copies that file over `.json.1` (`save`, lines 50-51).
- After a real LOAD-FAIL, `session.json` is renamed to `.json.bak`. The
  first save skips the `.json.1` copy because no session.json exists yet,
  but the second save copies the new, nearly empty session over `.json.1`.
  The last good generation is then gone.
- Malformed fields crash startup too. Examples are
  `session.get("ui", {}).get(...)` at `main.py:430` when `"ui": null`, and
  `wd.get(...)` in `WorkspaceManager.load_session_dict`
  (`app/workspace_manager.py:1252`) when a workspace entry isn't an object.

### Fix (agreed)

1. Catch `ValueError` in `load()`, which covers both decode errors. Treat a
   non-object root as a failed load too: rename it to `.json.bak` and write
   the `LOAD-FAIL` audit line.
2. On a failed load, try `session.json.1`. If it parses to an object, use
   it, write an audit line (e.g. `LOAD-RECOVER from .json.1`) and show a
   visible notice once the window is up. For example, the store records
   where the session came from and the main window shows one message.
3. Protect the backup until recovery is settled. Before anything can save
   after a failed load, copy `.json.1` aside to a name nothing rotates
   (e.g. `session.json.1.keep`, plus a timestamp if that name exists).
   Never overwrite or delete it. CLAUDE.md: "The session file is never
   deleted."
4. Normalize the shape with backward-compatible defaults before anything
   reads it: `ui` must be an object or `{}`, `workspaces` a list of
   objects, `terminals` a list of objects. Skip invalid entries with an
   audit line and never raise. Startup readers like `main.py:420` and
   `:430` must survive anything `load()` returns.

### Rules that apply

- Keep the `SAVE-SKIP`, `SAVE-FAIL` and `SAVE-DEGRADE` audit lines and
  `_agent_dict_safe` (CLAUDE.md).
- Saves stay atomic and keep `session.json.1`.
- No `SESSION_VERSION` bump. The shape doesn't change.

## B. Startup guard (new, agreed)

### What happens now

`main.py` guards only the PySide6 import (`main.py:27-35`, through
`_fatal`, `main.py:14-24`). The `app` imports at `main.py:130-138` and
everything in `main()` are unguarded. Under `pythonw` any exception there
exits with no window and no message.

### Fix (agreed)

- Wrap the app imports and the startup part of `main()` so any exception
  reaches `_fatal` with the exception type and message, and with the path
  of a log file holding the traceback (best effort, e.g. next to
  `session.log` in the app-data folder).
- When a third-party import fails (`ImportError`/`ModuleNotFoundError` for
  something in `requirements.txt`), the message names the exact recovery
  command: `.venv\Scripts\python.exe -m pip install -r requirements.txt`,
  run from the AI Hive folder.
- Let `SystemExit` through. Catch `Exception`, not `BaseException`.
- Don't touch the single-instance mutex logic (`_single_instance_guard`
  fails closed) or `window.quit_on_close = True` (CLAUDE.md).
- `_fatal` already honors `AI_HIVE_NO_MSGBOX`. Keep that, since tests rely
  on it.

## C. #5: a failed package install leaves the new code active (P2)

### What happens now

- `self_update.apply()` (`app/self_update.py:325-374`) fast-forwards first
  (line 352) and runs pip afterwards (366-372).
- If pip fails or is interrupted, only an in-memory flag knows:
  `MainWindow._app_restart_needs_pip` (`app/widgets/main_window.py:7643`)
  hides the restart button. A normal reopen through `AI Hive.bat` imports
  the new code straight away.
- A missing dependency then either crashes startup (silently, see B) or
  degrades quietly. Without `tzdata`, `limit_banner._zone` returns None
  and plan-limit reset clocks are read in the local zone
  (`app/limit_banner.py:433-441`).
- Later checks count the new version as installed, so the chance to retry
  the package step is lost.

### Fix (agreed: a durable marker, plus the guard from B)

- Before the merge, when `requirements.txt` differs between the old head
  and the target, write a marker that records the interrupted install:
  from-commit, to-commit and time. Clear it only after pip succeeds.
  Suggested location: the checkout's own git dir (e.g.
  `.git/aihive-update-pending.json`). It is never tracked and stays tied
  to this checkout, the same idea as the lane include manifest
  (`lanes.INCLUDE_MANIFEST`). Your call, if you have a better place.
- If the merge is refused or fails, clear the marker right away. The
  checkout is still on the old commit, and there's nothing to recover
  (GPT-6-Luna's review of this ticket).
- At startup, before importing `app` modules (stdlib only at that point),
  `main.py` checks for the marker. Act on it only if the checkout's HEAD
  really is the marker's to-commit: read `.git/HEAD` and resolve its ref
  from the loose ref file or `packed-refs`. If HEAD differs, or can't be
  resolved without git, discard the marker with an audit line and start
  normally. That also covers a crash between the merge and clearing the
  marker after a failed merge.
- When the marker is valid, offer recovery: run the pip command (with a
  simple progress message), or show the command through `_fatal`-style UI
  and let the user choose. After a successful pip run, clear the marker
  and continue.
- Keep the in-place update and the user-chosen restart. Both are
  documented design.
- Installing packages BEFORE the merge was discussed and not agreed: pip
  can change the live venv and then the merge can refuse. Don't do it as
  the only fix.

## D. #12: manual update installs a different commit than it showed (P2)

### What happens now

- `check()` records the exact commit it read (`base.commit`,
  `self_update.py:278-281`) and shows that commit's version and notes.
- The dialog's `_on_update` calls `self_update.apply(runner, repo)`
  without a target (`app/widgets/self_update_dialog.py:216`), so `apply`
  merges whatever `origin/main` is NOW.
- Lane agents and the integrator fetch all day in this repo, so the ref
  moves.
- The background path already passes the checked commit
  (`self_update.py:388-394`).

### Fix (agreed)

Pass `target=self._check.commit`. If the check has no commit, refuse and
ask for a new check instead of falling back to `origin/main`.

## E. #2, self-update part

The rest of #2 is in ticket 03. This part only covers the self-update
merge.

- `self_update.py:352` runs `git merge --ff-only --quiet <target>`, which
  overwrites gitignored files an incoming commit starts tracking. Add
  `--no-overwrite-ignore`.
- When git refuses with "would be overwritten", return a sentence the user
  can act on: name the file and say to move it aside, then update again.

## Tests

- `tests/smoke/window.py`: `test_review_fixes` already covers LOAD-FAIL
  around line 3284. Add checks for:
  - a cp1252 file: `load()` doesn't raise, `.bak` is written, and a valid
    `.json.1` is recovered and kept aside;
  - a `[]` root;
  - `"ui": null` and a non-object workspace entry;
  - two saves after a failed load: the kept copy of `.json.1` is still
    there and unchanged.
- The startup guard: factor the message building and the guarded call into
  small functions and test those. Don't launch `main.py` in a subprocess:
  it takes the single-instance mutex and starts the real app.
- `tests/smoke/updates.py` (`test_self_update`): a scratch repo where pip
  is stubbed to fail. Check that the marker exists after `apply` and is
  cleared by a later successful pip. Also check:
  - a refused merge leaves no marker;
  - a marker whose to-commit isn't HEAD is discarded at startup without
    running pip. Also move `origin/main` between
  `check` and the dialog's apply, and check that HEAD equals the checked
  commit. Add an ignored-file collision on the self-update merge.
- Use temp `SessionStore` paths only. A test that touches the real
  `%APPDATA%` session wipes the user's workspaces (CLAUDE.md).

## Done when

- A cp1252, truncated, `[]` or field-malformed session.json never stops AI
  Hive from opening. A valid `.json.1` is restored with a visible notice,
  and the last good generation survives any number of later saves.
- Any startup exception shows a message instead of exiting silently.
- An interrupted package install is detected on the next launch and can be
  retried before the new code is imported.
- The manual updater installs exactly the commit it displayed.
- The self-update merge refuses to overwrite ignored files.
