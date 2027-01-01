"""The session file and resuming agents: migration, persistence, pinning
with --resume, recovery, hooks, snapshots and the boot veil."""

import os
import shutil
import tempfile
from pathlib import Path

from .harness import SCRATCH_CWD, check, pump, resume_list_loaded


def _saved_agent(kind, name, cwd, *, running=False, pty=True, session_id=""):
    """One agent record as this version's save writes it."""
    from app.process_worker import AgentKind, build_spec
    spec = build_spec(AgentKind(kind), name, cwd=str(cwd), pty=pty)
    spec.session_id = session_id
    return {**spec.to_dict(), "running": running}


def _saved_session(path, workspaces, active=None):
    """A session dict at the current SESSION_VERSION. `workspaces` maps each
    workspace id, which is also its name, to its agent records; every
    workspace's folder is `path`. The first workspace is active unless
    `active` names another."""
    from app.workspace_manager import SESSION_VERSION
    ids = list(workspaces)
    return {"version": SESSION_VERSION, "active": active or ids[0],
            "workspaces": [{"id": i, "name": i, "project_path": str(path),
                            "layout": "auto", "terminals": terms}
                           for i, terms in workspaces.items()]}


def _wait_until(pred, timeout_ms=4000, step=50):
    """Pump events until pred() holds or the timeout ends; pred()'s last
    answer."""
    import time
    deadline = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < deadline:
        if pred():
            return True
        pump(step)
    return pred()


def test_session_migration():
    """A pre-v2 line-mode shell agent upgrades to interactive on load, and a
    current file's explicit line-mode shell stays line mode."""
    from app.pty_worker import HAS_CONPTY
    from app.workspace_manager import WorkspaceManager

    legacy = {
        "version": 1, "active": "w1",
        "workspaces": [{
            "id": "w1", "name": "Legacy", "project_path": os.path.expanduser("~"),
            "terminals": [
                {"kind": "powershell", "name": "Agent 1", "role": "",
                 "cwd": os.path.expanduser("~"), "user_program": "",
                 "user_args": [], "pty": False, "running": True},
                {"kind": "custom", "name": "Script", "role": "",
                 "cwd": os.path.expanduser("~"), "user_program": "x.exe",
                 "user_args": [], "pty": False, "running": False},
            ],
        }],
    }
    mgr = WorkspaceManager()
    mgr.load_session_dict(legacy)
    agents = mgr.workspaces[0].agents
    ps = next(a for a in agents if a.spec.kind.value == "powershell")
    custom = next(a for a in agents if a.spec.kind.value == "custom")
    check("migration: legacy PowerShell upgraded to interactive",
          ps.spec.pty is HAS_CONPTY and ps.is_pty is HAS_CONPTY)
    check("migration: non-shell agent left as-is", custom.spec.pty is False)
    check("migration: session now persists as current version",
          mgr.to_session_dict()["version"] >= 2)

    # a current-version session with an explicit line-mode shell is respected
    mgr2 = WorkspaceManager()
    current = mgr.to_session_dict()
    current["workspaces"][0]["terminals"][0]["pty"] = False  # explicit opt-out
    mgr2.load_session_dict(current)
    ps2 = next(a for a in mgr2.workspaces[0].agents
               if a.spec.kind.value == "powershell")
    check("migration: explicit line-mode in v2 session is preserved",
          ps2.spec.pty is False)


def test_save_is_immediate_and_bom_tolerant():
    """A new agent is on disk at once, before any debounce or close, so an
    abrupt kill keeps it. A UTF-8 BOM never makes a valid session look
    corrupt: a BOM-adding editor once got a session renamed to .bak and the
    user's workspaces wiped."""
    import json as _json
    from PySide6.QtWidgets import QApplication

    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-persist-"))
    sp = tmp / "s.json"
    store = SessionStore(path=sp)
    win = create_main_window(store)
    win.show()
    pump(120)
    ws = win.manager.workspaces[0]
    win.manager.add_terminal(ws.id, build_spec(AgentKind.CMD, "KeepMe", cwd=str(tmp)),
                             autostart=False)
    # read disk WITHOUT closing or waiting for the debounce: models a kill
    on_disk = _json.loads(sp.read_text(encoding="utf-8"))
    names = [t["name"] for t in on_disk["workspaces"][0]["terminals"]]
    check("persist: agent saved immediately (survives a kill)", "KeepMe" in names, names)
    win.close(); pump(120)

    bomp = tmp / "bom.json"
    payload = {"version": 3, "active": "b", "workspaces": [
        {"id": "b", "name": "BomWs", "project_path": str(tmp), "layout": "auto",
         "terminals": []}]}
    bomp.write_bytes(b"\xef\xbb\xbf" + _json.dumps(payload).encode("utf-8"))
    loaded = SessionStore(path=bomp).load()
    check("persist: BOM-prefixed session still loads (not wiped)",
          [w["name"] for w in loaded.get("workspaces", [])] == ["BomWs"], loaded)
    check("persist: ...and is not archived as unreadable", bomp.exists())
    shutil.rmtree(tmp, ignore_errors=True)


def test_legacy_session_restore():
    """A session saved before pinning (v3, with the old orchestrator and
    assignment keys) still restores: its running Claude agent resumes once
    with --continue, the only resume it can have, and a saved 'working'
    assignment comes back idle, since nothing would ever move it on. An
    agent created by a task in an older version keeps its resume-on-open
    intent even while its process is dead, or it went dormant for good."""
    from PySide6.QtWidgets import QApplication

    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from app.terminal_agent import AssignmentState
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-legacy-"))
    store = SessionStore(path=tmp / "s.json")
    store.save({"version": 3, "active": "w", "workspaces": [{
        "id": "w", "name": "R", "project_path": str(tmp), "layout": "auto",
        "terminals": [{"kind": "claude", "name": "Coder", "role": "Claude Code",
                       "cwd": str(tmp), "user_program": "", "user_args": [],
                       "pty": True, "provider": "claude", "model": "", "effort": "",
                       "custom_command": "", "font_px": 0, "is_orchestrator": False,
                       "running": True, "task": "x", "assignment": "working",
                       "auto_created": True}]}]})
    win = create_main_window(store)
    win.show(); pump(120)
    ws = win.manager.workspaces[0]
    ag = ws.agents[0]
    check("persist: a running LEGACY unpinned Claude agent resumes (--continue)",
          ag.spec.resume and "--continue" in ag.spec.effective_args())
    check("persist: a saved 'working' assignment restores as idle",
          ag.assignment is AssignmentState.IDLE, ag.assignment)
    win.manager.add_terminal(
        ws.id, build_spec(AgentKind.CMD, "Manual", cwd=str(tmp)), autostart=False)
    check("persist: precondition - the restored task agent is not running",
          not ag.is_running())
    dumped = {t["name"]: t["running"]
              for t in win.manager.to_session_dict()["workspaces"][0]["terminals"]}
    check("persist: a stopped task-created agent keeps its resume intent "
          "(running=True)", dumped.get("Coder") is True, dumped)
    check("persist: an idle user agent is not force-resumed (running=False)",
          dumped.get("Manual") is False, dumped)
    win.close(); pump(120)
    shutil.rmtree(tmp, ignore_errors=True)


def test_save_is_never_silent():
    """A save that does not happen says so in session.log: one skipped while
    the window closes logs SAVE-SKIP, an exception building the payload logs
    SAVE-FAIL, and the heartbeat re-saves a change a skipped save stranded.
    A live incident had a workspace's agents in the running window but never
    on disk, with nothing in the log."""
    import json as _json
    from PySide6.QtWidgets import QApplication

    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-save-guard-"))
    sp = tmp / "guard.json"
    win = create_main_window(SessionStore(path=sp))
    win.show(); pump(120)
    logp = sp.with_suffix(".log")
    ws = win.manager.workspaces[0]

    # a failed quit leaves a window that takes new work and must not save it
    # silently
    win._closing = True
    win._save_now()
    win._closing = False
    log_txt = logp.read_text(encoding="utf-8") if logp.exists() else ""
    check("persist: suppressed save is logged, never silent",
          "SAVE-SKIP closing" in log_txt, log_txt[-200:])

    boom = win._session_payload
    win._session_payload = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    win._save_session()
    win._session_payload = boom
    log_txt = logp.read_text(encoding="utf-8")
    check("persist: payload-build error logged as SAVE-FAIL (not silent)",
          "SAVE-FAIL payload" in log_txt, log_txt[-200:])

    win._closing = True                       # suppress the add's own save
    win.manager.add_terminal(
        ws.id, build_spec(AgentKind.CMD, "Rescued", cwd=str(tmp)),
        autostart=False)
    win._closing = False
    disk_before = _json.loads(sp.read_text(encoding="utf-8"))
    names_before = [t["name"] for t in disk_before["workspaces"][0]["terminals"]]
    check("persist: precondition - the suppressed add is not on disk yet",
          "Rescued" not in names_before, names_before)
    win._heartbeat_save()
    disk_after = _json.loads(sp.read_text(encoding="utf-8"))
    names_after = [t["name"] for t in disk_after["workspaces"][0]["terminals"]]
    check("persist: heartbeat re-saves stranded state (bounds worst-case loss)",
          "Rescued" in names_after, names_after)
    win.close(); pump(120)
    shutil.rmtree(tmp, ignore_errors=True)


def test_save_degrade_is_audited():
    """One agent that cannot be serialized never drops the others from the
    save, and its own record degrades to a fallback that keeps pty, model,
    effort and task and still restores as the same kind of agent. The
    degrade writes a SAVE-DEGRADE line naming the agent and the exception:
    two agents were once written as fallbacks on every save, silently, and
    the file could not say why. An agent the manager made reaches
    session.log from deep inside its own scrape (a NO-LATCH line)."""
    from PySide6.QtWidgets import QApplication

    from app.process_worker import AgentKind, AgentSpec, build_spec
    from app.session_store import SessionStore
    from app.workspace_manager import WorkspaceManager
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-degrade-"))

    mgr = WorkspaceManager()
    lines = []
    mgr.audit = lines.append
    ws = mgr.create_workspace("WS5", str(tmp))
    mgr.add_terminal(ws.id, build_spec(AgentKind.CMD, "Good", cwd=str(tmp)),
                     autostart=False)
    degraded = mgr.add_terminal(ws.id, build_spec(
        AgentKind.CLAUDE, "Degraded", cwd=str(tmp), pty=True, model="opus",
        effort="high"), autostart=False)
    degraded.current_task = "keep me"
    saved_assignment = degraded.assignment
    degraded.assignment = object()             # .value raises -> degrade path
    try:
        terms = mgr.to_session_dict()["workspaces"][0]["terminals"]
    finally:
        degraded.assignment = saved_assignment     # restore before teardown
    by = {t["name"]: t for t in terms}
    check("persist: bad agent cannot abort the whole save (good survives)",
          "Good" in by, list(by))
    check("persist: a degraded save is audited with the exception",
          any(m.startswith("SAVE-DEGRADE") and "Degraded" in m
              and "AttributeError" in m for m in lines), lines)
    rec = by.get("Degraded", {})
    check("persist: the fallback record keeps pty", rec.get("pty") is True, rec)
    check("persist: the fallback record keeps model/effort/task",
          rec.get("model") == "opus" and rec.get("effort") == "high"
          and rec.get("task") == "keep me", rec)
    back = AgentSpec.from_dict(rec) if rec else None
    check("persist: the fallback record still restores as a pty claude agent",
          back is not None and back.pty is True and back.provider == "claude")
    # a bare manager has no audit hook, and a degrade must not need one
    mgr.audit = None
    degraded.assignment = object()
    try:
        names = [t["name"] for t in
                 mgr.to_session_dict()["workspaces"][0]["terminals"]]
    finally:
        degraded.assignment = saved_assignment
    check("persist: degrading without an audit hook does not raise",
          "Degraded" in names, names)
    for w in list(mgr.workspaces):
        mgr.remove_workspace(w.id)

    sp = tmp / "wired.json"
    win = create_main_window(SessionStore(path=sp))
    win.show(); pump(120)
    wired = win.manager.add_terminal(
        win.manager.workspaces[0].id,
        build_spec(AgentKind.CLAUDE, "Wired", cwd=str(tmp), pty=True),
        autostart=False)
    wired._prompt_ready = False          # as during a resume replay
    wired._screen_tail = ("You've hit your session limit \xb7 resets 3am "
                          "(Europe/Bucharest)\n")
    wired._on_idle_timeout()
    win.close(); pump(120)
    logged = sp.with_suffix(".log").read_text(encoding="utf-8", errors="replace")
    check("persist: a manager-wired agent's NO-LATCH reaches session.log",
          "NO-LATCH" in logged and "Wired" in logged,
          [l for l in logged.splitlines() if "LIMIT" in l][-3:])
    shutil.rmtree(tmp, ignore_errors=True)


def test_restore_missing_folders():
    """A workspace and agents whose folders are missing at launch (a drive
    that mounts late, a folder renamed or moved) are never redirected: the
    configured paths survive a save, the launch restore starts nothing, the
    hold names the folder, nothing recreates the folder, and the saved file
    keeps "running" so the autostart is not lost. Once the folder is back a
    start runs in it, and Change folder points a held agent at a new one."""
    from types import SimpleNamespace
    import json as _json
    import threading
    from PySide6.QtWidgets import QApplication

    from app import terminal_agent
    from app.session_store import SessionStore
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-missing-"))
    proj = tmp / "drive" / "proj"          # its parent stays, it goes
    custom = tmp / "custom"
    term = {"kind": "cmd", "role": "", "user_program": "", "user_args": [],
            "pty": False, "running": True}
    store = SessionStore(path=tmp / "s.json")
    store.save({"version": 7, "active": "w", "workspaces": [{
        "id": "w", "name": "Away", "project_path": str(proj),
        "layout": "auto", "terminals": [
            {**term, "name": "Follows", "cwd": str(proj)},
            {**term, "name": "Custom", "cwd": str(custom)},
            {**term, "name": "Idle", "cwd": str(proj), "running": False},
            {"kind": "claude", "name": "Coder", "provider": "claude",
             "pty": True, "cwd": str(proj), "running": True}]}]})
    proj.parent.mkdir(parents=True)

    win = create_main_window(store)
    win.show(); pump(120)
    ws = win.manager.workspaces[0]
    by = {a.spec.name: a for a in ws.agents}
    started = []
    for a in ws.agents:
        a.worker.start = (lambda a=a: started.append((a.spec.name,
                                                      a.spec.cwd)))
    looks = []
    real_ta_isdir = terminal_agent.os.path.isdir

    def ta_isdir(p):
        # os.path is shared: the window's repo-state thread may look at the
        # workspace folder meanwhile, and only the GUI thread's looks count
        if threading.current_thread() is threading.main_thread():
            looks.append(p)
        return real_ta_isdir(p)
    terminal_agent.os.path.isdir = ta_isdir
    # the restore's look must still count as recent here, and on a busy
    # machine building the window can outlast the real interval
    launch_recheck = terminal_agent.FOLDER_RECHECK_S
    terminal_agent.FOLDER_RECHECK_S = 3600.0
    try:
        win.autostart_active_workspace()
    finally:
        terminal_agent.os.path.isdir = real_ta_isdir
        terminal_agent.FOLDER_RECHECK_S = launch_recheck
    pump(150)
    check("missing folder: the autostart right after the restore does not "
          "look for each held folder again", looks == [], looks)
    check("missing folder: the workspace keeps its configured folder",
          ws.project_path == str(proj), ws.project_path)
    check("missing folder: each agent keeps its own folder",
          by["Follows"].spec.cwd == str(proj)
          and by["Custom"].spec.cwd == str(custom)
          and by["Coder"].spec.cwd == str(proj),
          [a.spec.cwd for a in ws.agents])
    check("missing folder: the launch restore starts nothing", started == [],
          started)
    check("missing folder: every agent is held for its folder",
          all(a.folder_missing() for a in ws.agents),
          [a.start_hold() for a in ws.agents])
    held = by["Custom"].start_hold()
    check("missing folder: the hold names the folder and what to do (a "
          "line-mode card retries with Restart)",
          str(custom) in held and "press Restart" in held, held)
    check("missing folder: ...a terminal card with a key",
          "press a key" in by["Coder"].start_hold(), by["Coder"].start_hold())
    card = win._pages[ws.id].card_for(by["Coder"].id)
    banner = card.overlay.text() if card is not None else ""
    check("missing folder: a terminal card's stopped banner names the folder "
          "(notices never reach it)", f"folder not found: {proj}" in banner,
          banner)
    check("missing folder: ...wrapped, with the whole reason as its tooltip",
          card is not None and card.overlay.wordWrap()
          and f"folder not found: {proj}" in card.overlay.toolTip())
    by["Coder"].mark_asleep()
    by["Coder"].start()
    check("missing folder: a held start never stays under a sleep screen",
          not by["Coder"].is_asleep() and started == [])
    shown = "".join(t for _s, t in by["Follows"].log)
    check("missing folder: the hold is shown on the card",
          f"folder not found: {proj}" in shown, shown[-300:])
    check("missing folder: ...once, though the autostart tried it too",
          shown.count(f"folder not found: {proj}") == 1, shown[-300:])
    check("missing folder: nothing recreated the project folder",
          not proj.exists() and not custom.exists())
    check("missing folder: the restore is audited",
          "RESTORE-HOLD folder" in _session_log_text(store), "")

    win._save_now()
    saved = _json.loads((tmp / "s.json").read_text(encoding="utf-8"))
    sw = saved["workspaces"][0]
    st = {t["name"]: t for t in sw["terminals"]}
    check("missing folder: a save keeps the configured paths",
          sw["project_path"] == str(proj)
          and st["Follows"]["cwd"] == str(proj)
          and st["Custom"]["cwd"] == str(custom), sw)
    check("missing folder: ...and keeps the held agents running",
          st["Follows"]["running"] is True and st["Custom"]["running"] is True
          and st["Coder"]["running"] is True, st)
    check("missing folder: ...but not one that was stopped",
          st["Idle"]["running"] is False, st["Idle"])
    idle_log = "".join(t for _s, t in by["Idle"].log)
    check("missing folder: a stopped line-mode card says why at restore "
          "(no autostart tries it)", f"folder not found: {proj}" in idle_log
          and "press Restart" in idle_log, idle_log[-300:])

    # a switch while the folder is still away looks for it once on the GUI
    # thread, not once per held agent in it (isdir on an offline share
    # blocks the GUI)
    looks = []
    real_isdir = os.path.isdir
    old_recheck = terminal_agent.FOLDER_RECHECK_S
    terminal_agent.FOLDER_RECHECK_S = 0.0
    import threading as _th
    # GUI-thread looks only: the repo-state probe runs on its own thread
    os.path.isdir = lambda p: ((looks.append(str(p))
                                if _th.current_thread() is _th.main_thread()
                                else None), real_isdir(p))[1]
    try:
        away = win.manager.create_workspace("Away", str(tmp))
        win.manager.set_active(away.id); pump(50)
        looks.clear()
        win.manager.set_active(ws.id); pump(50)
    finally:
        os.path.isdir = real_isdir
        terminal_agent.FOLDER_RECHECK_S = old_recheck
    check("missing folder: opening the workspace looks for a missing folder "
          "once, whatever the agents held in it",
          looks.count(str(proj)) == 1 and started == []
          and by["Follows"].folder_missing()
          and by["Coder"].folder_missing(), looks)
    win.manager.remove_workspace(away.id)

    # the drive comes back: the next start runs, in the configured folder
    proj.mkdir()
    old_recheck = terminal_agent.FOLDER_RECHECK_S
    by["Follows"].start()
    check("missing folder: a retry right away does not look again (no "
          "isdir per keystroke)", started == [] and by["Follows"].folder_missing())
    terminal_agent.FOLDER_RECHECK_S = 0.0
    try:
        # opening the workspace again retries what the launch held
        other = win.manager.create_workspace("Other", str(tmp))
        # a Claude CLI still being updated: folder recovery waits for it too
        win.manager.cli_updates = SimpleNamespace(
            wait_text=lambda p: "updating it" if p == "claude" else "")
        win.manager.set_active(other.id); pump(50)
        win.manager.set_active(ws.id); pump(50)
        installing = list(started)
        coder_log = "".join(t for _s, t in by["Coder"].log)
        win.manager.cli_updates = None
        by["Coder"].end_cli_wait()
        win.manager.set_active(other.id); pump(50)
        win.manager.set_active(ws.id); pump(50)
        switched = list(started)
        by["Follows"].start()
        by["Coder"].start()
        by["Custom"].start()
    finally:
        terminal_agent.FOLDER_RECHECK_S = old_recheck
    check("missing folder: opening the workspace again starts the held "
          "agents whose folder is back", ("Follows", str(proj)) in switched
          and ("Coder", str(proj)) in switched, switched)
    check("missing folder: ...but not one the user left stopped",
          not any(n == "Idle" for n, _c in switched), switched)
    check("missing folder: a recovered agent whose CLI is still installing "
          "is not started", not any(n == "Coder" for n, _c in installing)
          and ("Follows", str(proj)) in installing, installing)
    check("missing folder: ...and its card says why",
          "[updating it]" in coder_log, coder_log[-300:])
    check("missing folder: once it is back the agent starts in it",
          ("Follows", str(proj)) in started and ("Coder", str(proj)) in started,
          started)
    check("missing folder: ...and its hold is gone",
          not by["Follows"].start_hold() and not by["Follows"].restore_held())
    check("missing folder: a Claude agent gets the board once its folder is "
          "back", any(".aihive" in d for d in by["Coder"].spec.extra_dirs),
          by["Coder"].spec.extra_dirs)
    check("missing folder: an agent whose folder is still away stays held",
          not any(n == "Custom" for n, _c in started)
          and by["Custom"].folder_missing())

    # Change folder: an agent following the workspace moves with it, and
    # its next start looks in the new folder at once
    proj2 = tmp / "proj2"
    proj2.mkdir()
    shutil.rmtree(proj)
    by["Idle"].spec.cwd = str(proj).replace(os.sep, "/").upper()
    win.manager.set_workspace_path(ws.id, str(proj2))
    by["Idle"].start()
    check("missing folder: Change folder releases a held agent into the new "
          "folder, whatever spelling its saved path has",
          ("Idle", str(proj2)) in started, started)
    win.close(); pump(150)
    shutil.rmtree(tmp, ignore_errors=True)


def test_restore_missing_folder_sleepers():
    """An agent asleep at close and held at launch: one held for a lane
    repair keeps its sleep (the repair's release then starts nothing), and
    one held for its folder is awake to show why but still saves as asleep
    and running, so the next launch can sleep it again. Its folder coming
    back never starts it: only the user's key does."""
    import json as _json
    from PySide6.QtWidgets import QApplication

    from app import terminal_agent
    from app.session_store import SessionStore
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-missing-sleep-"))

    lane_root = tmp / "lanes" / "a-1"
    store2 = SessionStore(path=tmp / "s2.json")
    store2.save({"version": 7, "active": "z", "workspaces": [{
        "id": "z", "name": "Sleepy", "project_path": str(tmp),
        "layout": "auto", "terminals": [
            {"kind": "claude", "name": "LaneSleeper", "provider": "claude", "session_id": "11111111-1111-4111-8111-111111111111",
             "pty": True, "cwd": str(lane_root), "running": True,
             "asleep": True, "lane": {"root": str(lane_root),
                                      "branch": "hive/a-1", "base": "main",
                                      "repo": str(tmp / "norepo")}},
            {"kind": "claude", "name": "FolderSleeper", "provider": "claude", "session_id": "22222222-2222-4222-8222-222222222222",
             "pty": True, "cwd": str(tmp / "away2"), "running": True,
             "asleep": True}]}]})
    win = create_main_window(store2)
    win.show(); pump(120)
    win._sleep_idle = win._sleep_at_startup = False
    zs = {a.spec.name: a for a in win.manager.workspaces[0].agents}
    started = []
    for a in zs.values():
        a.worker.start = lambda n=a.spec.name: started.append(n)
    old_recheck = terminal_agent.FOLDER_RECHECK_S
    terminal_agent.FOLDER_RECHECK_S = 0.0
    (tmp / "away2").mkdir()         # its folder is back before the launch looks
    try:
        win.autostart_active_workspace()
        win._retry_folder_holds(win.manager.workspaces[0])
        pump(100)
    finally:
        terminal_agent.FOLDER_RECHECK_S = old_recheck
    check("missing folder: a sleeper whose folder came back waits for the "
          "user", started == [], started)
    check("missing folder: an agent held for its lane repair keeps its sleep",
          zs["LaneSleeper"].is_asleep(), zs["LaneSleeper"].start_hold())
    check("missing folder: one held for its folder is awake to show why",
          not zs["FolderSleeper"].is_asleep()
          and zs["FolderSleeper"].folder_missing())
    win._save_now()
    z = {t["name"]: t for t in _json.loads(
        (tmp / "s2.json").read_text(encoding="utf-8"))["workspaces"][0][
            "terminals"]}
    check("missing folder: ...and still saves as asleep and running",
          z["FolderSleeper"]["asleep"] is True
          and z["FolderSleeper"]["running"] is True, z["FolderSleeper"])
    held = zs["FolderSleeper"]
    held.spec.to_dict = lambda: 1 / 0
    rec = win.manager._agent_dict_safe(held)
    del held.spec.to_dict
    check("missing folder: ...also in the degraded record",
          rec["asleep"] is True, rec)
    check("missing folder: waking a held sleeper to type into it reports "
          "that nothing started", win._wake_agent(zs["LaneSleeper"]) is False
          and zs["LaneSleeper"].start_hold(), zs["LaneSleeper"].start_hold())
    terminal_agent.FOLDER_RECHECK_S = 0.0
    try:
        zs["FolderSleeper"].start()
    finally:
        terminal_agent.FOLDER_RECHECK_S = old_recheck
    check("missing folder: ...and a key starts it", started == ["FolderSleeper"],
          started)
    win.close(); pump(150)
    shutil.rmtree(tmp, ignore_errors=True)


def test_missing_folder_look_counts():
    """A missing folder on an offline share can block for seconds per look,
    and the window is not up yet at load. Loading a workspace looks at its
    folder a few times at most, whatever its agents, and writes no roster
    into it. Agents starting in a row look once, and a look that outlasts
    the recheck interval starts that interval when it ends."""
    import time
    from PySide6.QtWidgets import QApplication

    import app.workspace_manager as wm_mod
    from app import terminal_agent
    from app.workspace_manager import WorkspaceManager

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-missing-looks-"))
    term = {"kind": "cmd", "role": "", "user_program": "", "user_args": [],
            "pty": False, "running": True}
    mine = tmp / "mine"
    mine.mkdir()

    gone_ws = tmp / "offline-share"
    looks = []
    real_isdir = os.path.isdir

    def counting_isdir(p):
        if (os.path.normcase(os.path.normpath(str(p)))
                == os.path.normcase(str(gone_ws))):
            looks.append(p)
        return real_isdir(p)
    # any file look inside it is a look at the share too (the board file)
    under = []
    real_isfile = os.path.isfile

    def counting_isfile(p):
        if os.path.normcase(os.path.normpath(str(p))).startswith(
                os.path.normcase(str(gone_ws)) + os.sep):
            under.append(p)
        return real_isfile(p)
    wm_mod.os.path.isdir = counting_isdir
    wm_mod.os.path.isfile = counting_isfile
    try:
        mgr = WorkspaceManager()
        mgr.load_session_dict({"version": 7, "workspaces": [{
            "id": "o", "name": "Offline", "project_path": str(gone_ws),
            "terminals": [{"kind": "claude", "name": f"C{i}",
                           "provider": "claude", "pty": True,
                           "cwd": str(gone_ws), "running": True}
                          for i in range(4)] + [
                {"kind": "openai", "name": f"X{i}", "provider": "openai",
                 "pty": True, "cwd": str(tmp / f"xl{i}"), "running": True,
                 "lane": {"root": str(tmp / f"xl{i}"), "branch": f"hive/x{i}",
                          "base": "main", "repo": str(gone_ws)}}
                for i in range(3)]}]})
    finally:
        wm_mod.os.path.isdir = real_isdir
        wm_mod.os.path.isfile = real_isfile
    check("missing folder: seven agents (three Codex lanes) in an offline "
          "workspace cost a few looks, not one or more each",
          len(looks) <= 2, len(looks))
    check("missing folder: ...and the load writes no roster into it (no "
          "look for its board file)", under == [], under)
    for w in list(mgr.workspaces):
        mgr.remove_workspace(w.id)

    # agents with folders of their own starting in a row while the
    # workspace folder is away: one look at it, not one per start
    away3 = tmp / "away3"
    mgr = WorkspaceManager()
    mgr.load_session_dict({"version": 7, "workspaces": [{
        "id": "r", "name": "Row", "project_path": str(away3), "terminals": [
            {"kind": "claude", "name": f"R{i}", "provider": "claude",
             "pty": True, "cwd": str(mine), "running": True}
            for i in range(3)]}]})
    row = mgr.workspaces[0].agents
    for a in row:
        a.worker.start = lambda: None
    board_looks = []
    real_isdir = os.path.isdir

    def away3_isdir(p):
        if (os.path.normcase(os.path.normpath(str(p)))
                == os.path.normcase(str(away3))):
            board_looks.append(p)
        return real_isdir(p)
    wm_mod.os.path.isdir = away3_isdir
    try:
        for a in row:
            a.start()
    finally:
        wm_mod.os.path.isdir = real_isdir
    check("missing folder: three starts in a row look for the away "
          "workspace folder once", len(board_looks) == 1, len(board_looks))
    for w in list(mgr.workspaces):
        mgr.remove_workspace(w.id)

    # a look that outlasts the recheck interval (a dead share): the
    # interval runs from its end, so keys queued meanwhile don't each look
    mgr = WorkspaceManager()
    mgr.load_session_dict({"version": 7, "workspaces": [{
        "id": "s", "name": "Slow", "project_path": str(tmp), "terminals": [
            {**term, "name": "Slow", "cwd": str(tmp / "slow-share")}]}]})
    slow = mgr.workspaces[0].agents[0]
    clock = [time.monotonic() + 100.0]
    slow_looks = []

    def slow_isdir(p):
        slow_looks.append(p)
        clock[0] += 2 * terminal_agent.FOLDER_RECHECK_S
        return False

    class _Clock:
        def __getattr__(self, name):
            return getattr(time, name)

        @staticmethod
        def monotonic():
            return clock[0]
    real_time = terminal_agent.time
    terminal_agent.time = _Clock()
    terminal_agent.os.path.isdir = slow_isdir
    try:
        slow.start()
        slow.start()
    finally:
        terminal_agent.os.path.isdir = real_isdir
        terminal_agent.time = real_time
    check("missing folder: a slow look starts the recheck interval when it "
          "ends", len(slow_looks) == 1, len(slow_looks))
    for w in list(mgr.workspaces):
        mgr.remove_workspace(w.id)
    app.processEvents()
    shutil.rmtree(tmp, ignore_errors=True)


def test_missing_workspace_folder_board():
    """A record whose path was never set still defaults to ~. When the
    workspace folder is away but an agent's own folder is there, the agent
    is not held: it starts without the board and gets it on its next start
    once the workspace folder is back, and a laned agent keeps its lane
    rules meanwhile."""
    from PySide6.QtWidgets import QApplication

    from app.workspace_manager import WorkspaceManager

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-missing-board-"))
    term = {"kind": "cmd", "role": "", "user_program": "", "user_args": [],
            "pty": False, "running": True}

    mgr = WorkspaceManager()
    mgr.load_session_dict({"version": 7, "workspaces": [{
        "id": "e", "name": "Empty", "project_path": "", "terminals": [
            {**term, "name": "NoCwd", "cwd": ""}]}]})
    home = os.path.expanduser("~")
    e = mgr.workspaces[0]
    check("missing folder: a workspace with no path still defaults to ~",
          e.project_path == home and e.agents[0].spec.cwd == home
          and not e.agents[0].start_hold(),
          (e.project_path, e.agents[0].spec.cwd))
    for w in list(mgr.workspaces):
        mgr.remove_workspace(w.id)

    # the workspace folder is away but a Claude agent's own folder is not:
    # it starts, and it gets the board once the workspace is back
    away = tmp / "away"
    mine = tmp / "mine"
    mine.mkdir()
    mgr = WorkspaceManager()
    mgr.load_session_dict({"version": 7, "workspaces": [{
        "id": "a", "name": "Away", "project_path": str(away), "terminals": [
            {"kind": "claude", "name": "Mine", "provider": "claude",
             "pty": True, "cwd": str(mine), "running": True},
            {"kind": "claude", "name": "Laner", "provider": "claude",
             "pty": True, "cwd": str(tmp / "lanes" / "b-1"),
             "lane": {"root": str(tmp / "lanes" / "b-1"),
                      "branch": "hive/b-1", "base": "main",
                      "repo": str(away)}}]}]})
    laner = mgr.workspaces[0].agents[1]
    check("missing folder: a laned Claude agent keeps its lane rules while "
          "the workspace folder is away (the board waits)",
          "Task done" in laner.spec.system_prompt
          and not laner.spec.extra_dirs, laner.spec.system_prompt[:200])
    own = mgr.workspaces[0].agents[0]
    own.worker.start = lambda: None
    check("missing folder: an agent whose own folder is there is not held, "
          "and has no board yet", not own.start_hold()
          and not own.spec.extra_dirs and not away.exists())
    away.mkdir()
    own.start()
    check("missing folder: ...its next start gives it the board",
          own.spec.extra_dirs == [str(away / ".aihive")], own.spec.extra_dirs)
    for w in list(mgr.workspaces):
        mgr.remove_workspace(w.id)
    shutil.rmtree(tmp, ignore_errors=True)


def _session_log_text(store) -> str:
    """The store's audit log (its path with .log), or "" when there is
    none."""
    try:
        return Path(store.path).with_suffix(".log").read_text(
            encoding="utf-8", errors="replace")
    except OSError:
        return ""


def test_transcript_backups():
    """AI Hive snapshots each pinned agent's Claude transcript on app start
    and close. The high-water copy (<id>.max.jsonl) is never replaced by
    anything smaller, so a truncated transcript can rotate through the
    snapshots but never destroy the full copy. Two concurrent resumes once
    cut a conversation back to its first 34 lines."""
    from app import transcripts

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-tb-"))
    check("backup: project dir encoding matches Claude's",
          transcripts.encode_project_dir(r"C:\Users\Mario\Downloads\hive-test2")
          == "C--Users-Mario-Downloads-hive-test2")

    # fake transcript + a stub agent pointing at it via a patched path
    bdir = str(tmp / "backups")
    src = tmp / "conv.jsonl"
    sid = "12345678-1234-4123-8123-123456789abc"

    class _Spec:
        provider = "claude"
        cwd = str(tmp)
        session_id = sid

    class _Agent:
        spec = _Spec()

    real_tp = transcripts.transcript_path
    transcripts.transcript_path = lambda cwd, s: str(src)
    try:
        src.write_text("line1\nline2\nline3\n" * 40, encoding="utf-8")
        n = transcripts.backup_for_agents([_Agent()], bdir)
        newest = Path(bdir) / f"{sid}.jsonl"
        high = Path(bdir) / f"{sid}.max.jsonl"
        check("backup: first snapshot written", n == 1 and newest.exists())
        check("backup: high-water copy created", high.exists())
        full_size = newest.stat().st_size

        # unchanged source -> no re-copy
        n = transcripts.backup_for_agents([_Agent()], bdir)
        check("backup: unchanged transcript not re-copied", n == 0)

        # the incident: transcript truncated -> snapshot rotates, but the
        # high-water copy keeps the FULL version. Each rewrite gets a later
        # whole-second mtime, as a real append a while later would.
        stamp = [src.stat().st_mtime]

        def rewrite(text):
            src.write_text(text, encoding="utf-8")
            stamp[0] += 2
            os.utime(src, (stamp[0], stamp[0]))
        rewrite("line1\n")
        n = transcripts.backup_for_agents([_Agent()], bdir)
        check("backup: truncated version snapshotted", n == 1)
        check("backup: previous snapshot rotated to .1",
              (Path(bdir) / f"{sid}.jsonl.1").stat().st_size == full_size)
        check("backup: high-water copy NEVER shrinks",
              high.stat().st_size == full_size,
              (high.stat().st_size, full_size))

        # growth replaces the high-water copy
        rewrite("x" * (full_size + 100))
        transcripts.backup_for_agents([_Agent()], bdir)
        check("backup: larger transcript raises the high-water mark",
              high.stat().st_size == full_size + 100)
    finally:
        transcripts.transcript_path = real_tp
    shutil.rmtree(tmp, ignore_errors=True)


def test_launch_backup_gates_starts():
    """The launch's transcript backup copies on a worker while the window
    builds, and TerminalAgent.start() waits for it: a resume that began
    before the copy could truncate the only transcript (it happened once).
    Here the copy blocks until another thread releases it, so a start can
    only find its fresh snapshot on disk at spawn time if it waited."""
    import threading

    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    from app import transcripts
    from app.process_worker import WorkerState
    from app.session_store import SessionStore
    from main import create_main_window

    QApplication.instance() or QApplication([])
    home = Path(tempfile.mkdtemp(prefix="ai-hive-backup-gate-"))
    cwd = str(home / "project")
    os.makedirs(cwd)
    bdir = home / "transcripts"
    store = SessionStore(path=home / "session.json")
    sids = {"Run": "backup-gate-run", "Stopped": "backup-gate-stopped"}
    store.save(_saved_session(cwd, {"w1": [
        _saved_agent("claude", name, cwd, running=name == "Run",
                     session_id=sid) for name, sid in sids.items()]}))
    sources = {}
    for name, sid in sids.items():
        src = Path(transcripts.transcript_path(cwd, sid))
        src.parent.mkdir(parents=True, exist_ok=True)
        src.write_text('{"type": "user"}\n' * 20, encoding="utf-8")
        sources[name] = src

    def fresh(name):
        """The newest snapshot of `name`'s transcript is its current text."""
        snap = bdir / f"{sids[name]}.jsonl"
        return (snap.is_file()
                and snap.stat().st_size == sources[name].stat().st_size)

    spawned = {}

    def stub(agent):
        def start():
            spawned[agent.spec.name] = fresh(agent.spec.name)
            agent.worker._set_state(WorkerState.STARTING)
        agent.worker.start = start

    release = threading.Event()
    real_backup = transcripts.backup_transcripts

    def held_backup(entries, backup_dir):
        release.wait(30)   # bounded: a broken gate fails, never hangs
        return real_backup(entries, backup_dir)

    def held_start(fn):
        """Run fn() while a fresh launch backup is held, releasing it from
        another thread a moment later."""
        # the last backup must be over first, or start_backup's own wait for
        # it would let this copy finish before fn() runs
        transcripts.wait_for_backup()
        release.clear()
        transcripts.start_backup(
            transcripts.backup_entries(win.manager.all_agents()), str(bdir))
        threading.Timer(0.2, release.set).start()
        fn()

    transcripts.backup_transcripts = held_backup
    win = None
    try:
        win = create_main_window(store)
        check("backup gate: the window build does not wait for the copy",
              not transcripts._backup_idle.is_set()
              and not bdir.exists())
        win.show()
        agents = {a.spec.name: a for a in win.manager.all_agents()}
        for agent in agents.values():
            stub(agent)
        threading.Timer(0.2, release.set).start()
        agents["Run"].start()   # Resume all, a menu Start, anything
        check("backup gate: a start asked for during the copy waits for it",
              spawned.get("Run") is True, spawned)

        # a keypress on the stopped card, during a second launch backup
        card = next(c for p in win._pages.values() for c in p.cards
                    if c.agent is agents["Stopped"])
        transcripts.wait_for_backup()   # or it copies the text written next
        sources["Stopped"].write_text('{"type": "user"}\n' * 30,
                                      encoding="utf-8")
        check("backup gate: precondition - the snapshot is stale",
              not fresh("Stopped"))
        held_start(lambda: QTest.keyClick(card.terminal, Qt.Key.Key_A))
        check("backup gate: a keypress start on a stopped card waits too",
              spawned.get("Stopped") is True, spawned)

        # a backup that raises: starts go ahead, as when a copy failed, and
        # it writes nothing to the audit log
        log = store.path.with_suffix(".log")
        before = log.read_text(encoding="utf-8") if log.exists() else ""

        def boom(entries, backup_dir):
            raise OSError("disk gone")

        transcripts.backup_transcripts = boom
        transcripts.start_backup([("claude", cwd, sids["Run"])], str(bdir))
        # a hung gate fails the check instead of the run
        guard = threading.Timer(20, transcripts._backup_idle.set)
        guard.start()
        transcripts.wait_for_backup()
        hung = not guard.is_alive()
        guard.cancel()
        after = log.read_text(encoding="utf-8") if log.exists() else ""
        agents["Run"].worker._set_state(WorkerState.IDLE)
        spawned.clear()
        agents["Run"].start()
        check("backup gate: a backup that raises still lets starts proceed",
              not hung and "Run" in spawned, (hung, spawned))
        check("backup gate: ...and leaves the audit log as it was",
              after == before, after[len(before):])

        # one copy that fails skips that transcript, never the others
        transcripts.backup_transcripts = real_backup
        real_one = transcripts._backup_one

        def picky(src, backup_dir, session_id):
            if session_id == sids["Run"]:
                raise OSError("locked")
            return real_one(src, backup_dir, session_id)

        transcripts._backup_one = picky
        try:
            sources["Stopped"].write_text('{"type": "user"}\n' * 40,
                                          encoding="utf-8")
            n = transcripts.backup_transcripts(
                transcripts.backup_entries(agents.values()), str(bdir))
        finally:
            transcripts._backup_one = real_one
        check("backup gate: a failed copy skips only its own transcript",
              n == 1 and fresh("Stopped"), n)
    finally:
        release.set()
        transcripts.backup_transcripts = real_backup
        transcripts.wait_for_backup()
        if win is not None:
            for agent in win.manager.all_agents():
                agent.worker._set_state(WorkerState.IDLE)
            win.close()
        for src in sources.values():
            src.unlink(missing_ok=True)
        shutil.rmtree(home, ignore_errors=True)


def test_session_pinning():
    """Each Claude agent owns ONE conversation, pinned by session id: fresh
    starts declare --session-id, resumes target --resume <id>, a restart or
    a failed resume gets a new id, and the id survives a save. Never
    --continue when pinned: "most recent in this folder" made two agents in
    one folder race for the same conversation on relaunch, and one
    transcript was destroyed. Only an unpinned legacy agent continues."""
    import re as _re
    from app.process_worker import AgentKind, AgentSpec, build_spec
    from app.terminal_agent import AgentStatus, TerminalAgent

    uuid_re = _re.compile(
        r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

    def stub(agent, counter):
        agent.worker = type("W", (), {
            "start": lambda s: counter.__setitem__("n", counter["n"] + 1),
            "restart": lambda s: counter.__setitem__("n", counter["n"] + 1),
            "is_running": lambda s: False, "dispose": lambda s: None})()

    spec = build_spec(AgentKind.CLAUDE, "Pin", cwd=SCRATCH_CWD, pty=True)
    agent = TerminalAgent(spec)
    stub(agent, {"n": 0})
    agent.start()  # fresh start mints an identity
    sid1 = spec.session_id
    check("pin: fresh start mints a session id", bool(uuid_re.match(sid1)), sid1)
    fresh_args = spec.effective_args()
    check("pin: fresh launch declares --session-id",
          "--session-id" in fresh_args and sid1 in fresh_args, fresh_args)

    spec.resume = True
    args = spec.effective_args()
    check("pin: resume targets THIS conversation (--resume <id>)",
          "--resume" in args and args[args.index("--resume") + 1] == sid1, args)
    check("pin: pinned resume never uses --continue", "--continue" not in args)
    agent.start()  # resume start keeps the pin
    check("pin: resume keeps the pinned id", spec.session_id == sid1)
    agent.start()  # deliberate fresh start rotates it
    check("pin: next fresh start rotates the id",
          spec.session_id != sid1 and bool(uuid_re.match(spec.session_id)))
    agent.restart()
    rotated = spec.session_id
    check("pin: manual restart is a new conversation (new id)",
          rotated != sid1 and bool(uuid_re.match(rotated)))

    # legacy sessions (no pin) still resume via --continue, once
    legacy = build_spec(AgentKind.CLAUDE, "Legacy", cwd=SCRATCH_CWD, pty=True)
    legacy.session_id = ""
    legacy.resume = True
    check("pin: legacy unpinned resume falls back to --continue",
          "--continue" in legacy.effective_args())

    # a failed resume (conversation gone) relaunches fresh under a NEW id
    gone = "11111111-1111-4111-8111-111111111111"
    spec2 = build_spec(AgentKind.CLAUDE, "Fb", cwd=SCRATCH_CWD, pty=True)
    spec2.session_id = gone
    spec2.resume = True
    a2 = TerminalAgent(spec2)
    c2 = {"n": 0}
    stub(a2, c2)
    a2.start()
    a2._prompt_ready = False
    a2.status = AgentStatus.RUNNING
    a2._on_finished(1, False)  # died before the prompt -> fresh-fallback
    check("pin: failed resume relaunches fresh under a new id",
          c2["n"] == 2 and spec2.session_id != gone
          and bool(uuid_re.match(spec2.session_id)), spec2.session_id)

    # the pin survives save/restore
    back = AgentSpec.from_dict(spec2.to_dict())
    check("pin: session id survives save/restore",
          back.session_id == spec2.session_id)


def test_agent_env_strips_nested_markers():
    """An agent never inherits CLAUDECODE or CLAUDE_CODE_*: a claude that
    sees them thinks it is nested and writes no transcript, so its
    conversation can never be resumed. This bites whenever AI Hive itself
    runs from a Claude Code terminal."""
    from app.pty_worker import agent_environment
    had = os.environ.get("CLAUDECODE")
    os.environ["CLAUDECODE"] = "1"
    os.environ["CLAUDE_CODE_TEST_MARKER"] = "x"
    env = agent_environment()
    os.environ.pop("CLAUDE_CODE_TEST_MARKER", None)
    if had is None:
        os.environ.pop("CLAUDECODE", None)
    else:
        os.environ["CLAUDECODE"] = had
    check("env: nested claude markers stripped from agent env",
          "CLAUDECODE" not in env and "CLAUDE_CODE_TEST_MARKER" not in env)
    check("env: ...and the rest of the environment is kept",
          any(k.upper() == "PATH" for k in env))


def test_claude_readiness_is_the_input_footer():
    """A Claude agent is ready for a task when its input-box footer is on
    screen, even when the footer arrives split across output chunks. The
    folder-trust dialog also turns on bracketed paste and never turns it
    off, so paste-enable alone would type a queued task into the dialog.
    Other pty agents (PSReadLine) are ready on paste-enable."""
    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import TerminalAgent

    spec3 = build_spec(AgentKind.CLAUDE, "Trust", cwd=SCRATCH_CWD, pty=True)
    a3 = TerminalAgent(spec3)
    a3._on_pty_output("", "Do you trust\x1b[20Gthis\x1b[26Gfolder?\x1b[?2004h")
    check("ready: trust dialog does not trip prompt-ready",
          not a3._prompt_ready)
    a3._on_pty_output("", "\x1b[2G? for shortcuts \x1b[38;2;1;2;3m- more")
    check("ready: input-box footer marks Claude readiness", a3._prompt_ready)
    # split across chunks: the rolling tail must still assemble the footer
    a5 = TerminalAgent(build_spec(AgentKind.CLAUDE, "Split", cwd=SCRATCH_CWD,
                                  pty=True))
    a5._on_pty_output("", "\x1b[?2004h? for sho")
    a5._on_pty_output("", "rtcuts")
    check("ready: footer split across chunks still detected", a5._prompt_ready)
    # non-Claude ptys (PSReadLine etc.) keep the paste-enable signal
    a4 = TerminalAgent(build_spec(AgentKind.POWERSHELL, "Sh", cwd=SCRATCH_CWD,
                                  pty=True))
    a4._on_pty_output("", "\x1b[?2004h")
    check("ready: non-claude pty still ready on paste-enable", a4._prompt_ready)


def test_two_claude_agents_one_folder_resume_their_own():
    """THE historical data-loss bug, at the level where it lived: two Claude
    agents in ONE folder, the app closes, the app reopens. Each must resume
    its OWN conversation by id. With --continue both raced for the folder's
    newest conversation and one transcript was destroyed. The e2e test covers
    one real agent; this covers the pair without launching anything."""
    from PySide6.QtWidgets import QApplication
    from app.process_worker import AgentKind, build_spec
    from app.workspace_manager import WorkspaceManager

    QApplication.instance() or QApplication([])
    folder = Path(tempfile.mkdtemp(prefix="ai-hive-pair-"))
    mgr = WorkspaceManager()
    ws = mgr.create_workspace("Pair", str(folder))
    pair = []
    for name in ("Left", "Right"):
        a = mgr.add_terminal(ws.id, build_spec(AgentKind.CLAUDE, name,
                                               cwd=str(folder)),
                             autostart=False)
        a.worker.start = lambda: None      # mint the pin, launch nothing
        a.start()
        pair.append(a)
    ids = {a.spec.name: a.spec.session_id for a in pair}
    check("pair: two agents in one folder get two different pins",
          all(ids.values()) and ids["Left"] != ids["Right"], ids)

    # what a save writes. Taken without any close, so it is also what an
    # abrupt kill leaves on disk; both were running.
    data = mgr.to_session_dict()
    for w in data["workspaces"]:
        for t in w["terminals"]:
            t["running"] = True
    # through the real reopen path: create_main_window is what marks every
    # restored Claude agent for a one-shot resume
    from app.session_store import SessionStore
    from main import create_main_window
    store = SessionStore(path=folder / "s.json")
    store.save(data)
    win = create_main_window(store)
    restored = {a.spec.name: a for w in win.manager.workspaces
                for a in w.agents if a.spec.provider == "claude"}
    check("pair: both come back, each with its own pin",
          {n: a.spec.session_id for n, a in restored.items()} == ids,
          {n: a.spec.session_id for n, a in restored.items()})
    for name, a in restored.items():
        args = a.spec.effective_args()
        check(f"pair: {name} resumes ITS conversation (--resume <own id>)",
              "--resume" in args
              and args[args.index("--resume") + 1] == ids[name]
              and "--continue" not in args, args)
    win._save_timer.stop()
    win.close()
    for a in pair:
        a.dispose()
    shutil.rmtree(folder, ignore_errors=True)


def test_resolve_live_ids():
    """The filesystem rules for a Claude pin: a lone agent follows the
    conversation it is really writing, written since its start, but a real
    conversation is never demoted to a newer empty stub and a folder two
    agents share is never reshuffled, however the transcripts look. A stale
    pin once brought back a closed morning thread, and mtime guessing in a
    shared folder pushed a 9 MB chat onto an empty /recap stub, three times."""
    from app.session_sync import AgentInfo, resolve_live_ids

    A = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    B = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    C = "cccccccc-cccc-cccc-cccc-cccccccccccc"
    D = "dddddddd-dddd-dddd-dddd-dddddddddddd"

    # -- reconciliation logic (pure, filesystem injected) ------------------
    files = {A: 1000.0, B: 2000.0}
    drift = AgentInfo("k", "C:/proj", A, 500.0)  # pinned old, B written since
    check("recover: drift to the conversation the agent is really writing",
          resolve_live_ids([drift], lister=lambda c: dict(files)) == {"k": B})
    live = AgentInfo("k", "C:/proj", B, 500.0)
    check("recover: pinned to the live conversation is a no-op",
          resolve_live_ids([live], lister=lambda c: dict(files)) == {})
    stale_only = AgentInfo("k", "C:/proj", C, 9000.0)  # nothing since start
    check("recover: a transcript written before this run is never adopted",
          resolve_live_ids([stale_only], lister=lambda c: dict(files)) == {})
    # two agents share a folder: the filesystem can't say which agent owns
    # which transcript (a resume touches them all at launch), so a multi-agent
    # folder is left EXACTLY as launched -- NEVER auto-reshuffled. Mis-
    # attribution swapped two live conversations and pushed a good chat onto an
    # empty /recap stub (a real, thrice-repeated incident).
    two = {A: 1000.0, B: 5000.0, D: 3000.0}
    a1 = AgentInfo("a1", "C:/proj", A, 500.0)
    a2 = AgentInfo("a2", "C:/proj", B, 500.0)
    check("recover: a multi-agent folder is never auto-reshuffled",
          resolve_live_ids([a1, a2], lister=lambda c: dict(two)) == {})

    # a substantial pinned conversation must NOT be demoted to a fresh empty
    # stub, even though the stub was written more recently (the left-card-came-
    # back-blank incident: a stray /recap-only session stranded a 10 MB chat)
    big, stub = 50000, 300  # bytes
    sz = {A: big, D: stub}
    demote = {A: 1000.0, D: 2000.0}  # D newer but empty
    keeps = AgentInfo("k", "C:/proj", A, 500.0)
    check("recover: a real conversation is never demoted to an empty stub",
          resolve_live_ids([keeps], lister=lambda c: dict(demote),
                           sizer=lambda c, s: sz.get(s, 0)) == {})
    # but when the current pin is ITSELF a stub, following the newer one is fine
    sz2 = {A: stub, D: stub + 10}
    check("recover: a stub pin still follows the newer conversation",
          resolve_live_ids([keeps], lister=lambda c: dict(demote),
                           sizer=lambda c, s: sz2.get(s, 0)) == {"k": D})

    # THE INCIDENT (three times over): two agents in one folder, and mtime
    # correlation swapped them -- one agent's substantial conversation got
    # pushed onto the other's empty /recap stub, orphaning a 9 MB chat. With two
    # agents present NOTHING is auto-repointed, however tempting the transcripts
    # look: a hot conversation, a tiny stub, a stale pin -- all left alone.
    S = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"  # a stub launch pin
    X = "ffffffff-ffff-ffff-ffff-ffffffffffff"  # a hot conversation
    inc = {S: 600.0, C: 1000.0, X: 3000.0}
    sw = AgentInfo("sw", "C:/proj", S, 500.0)
    idle = AgentInfo("idle", "C:/proj", C, 500.0)
    check("recover: two-agent folder untouched even with a hot transcript",
          resolve_live_ids([sw, idle], lister=lambda c: dict(inc),
                           sizer=lambda c, sid: {S: 2_000, C: 1_000_000,
                                                 X: 700_000}.get(sid, 0)) == {})


def test_restore_verifies_resume_target():
    """A restored Claude agent whose pin Claude never wrote starts fresh
    under a new pin instead of running `--resume` on it, never takes another
    conversation in its folder, and never falls back to --continue. A pin
    that exists, in any project folder, resumes. When the projects folder
    cannot be read, the resume stands. An agent closed before its first
    message once reopened under "No conversation found with session ID"."""
    from app import session_sync
    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import TerminalAgent

    A = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    C = "cccccccc-cccc-cccc-cccc-cccccccccccc"
    D = "dddddddd-dddd-dddd-dddd-dddddddddddd"

    home = Path(tempfile.mkdtemp(prefix="ai-hive-home-"))
    cwd = Path(tempfile.mkdtemp(prefix="ai-hive-cwd-"))
    proj = home / ".claude" / "projects" / (
        session_sync.transcripts.encode_project_dir(str(cwd)))
    proj.mkdir(parents=True)
    (proj / f"{D}.jsonl").write_text("{}\n", encoding="utf-8")  # the real convo
    old_home, old_up = os.environ.get("HOME"), os.environ.get("USERPROFILE")
    os.environ["HOME"] = os.environ["USERPROFILE"] = str(home)
    try:
        def restore(name, folder, pin):
            """A restored Claude agent's first start, as main.py arms it.
            Returns the agent and the argv its child was launched with."""
            spec = build_spec(AgentKind.CLAUDE, name, cwd=str(folder), pty=True)
            spec.session_id, spec.resume = pin, True
            agent = TerminalAgent(spec)
            agent._verify_resume_target = True
            agent.seed_pty_replay("last session's screen")
            launched = {}
            agent.worker = type("W", (), {
                "start": lambda s: launched.setdefault(
                    "args", agent.spec.effective_args()),
                "restart": lambda s: None,
                "is_running": lambda s: False, "dispose": lambda s: None})()
            agent.start()
            return agent, launched.get("args", [])

        # THE BUG: an agent closed before anyone typed to it has a pin Claude
        # never wrote, and `--resume <pin>` printed "No conversation found
        # with session ID" above the new TUI. Its fresh lane has no
        # transcripts at all.
        empty_cwd = Path(tempfile.mkdtemp(prefix="ai-hive-empty-"))
        a_new, args = restore("New", empty_cwd, C)
        check("recover: a never-written pin launches fresh, not --resume",
              "--resume" not in args and "--session-id" in args, args)
        check("recover: ...under a new pin",
              a_new.spec.session_id not in ("", C)
              and args[args.index("--session-id") + 1]
              == a_new.spec.session_id, (a_new.spec.session_id, args))
        check("recover: ...not counted as a resume attempt",
              a_new._resume_attempt is False)
        check("recover: ...and the never-used screen is wiped",
              a_new.pty_replay() == "" and a_new._fresh_screen is True)
        shutil.rmtree(empty_cwd, ignore_errors=True)

        # the same agent in a folder other conversations live in starts
        # fresh too: resuming the newest one there gave it a stranger's chat
        (proj / f"{A}.jsonl").write_text("x" * 50000, encoding="utf-8")
        a_used, args = restore("Used", cwd, C)
        check("recover: a never-written pin never takes a folder's conversation",
              "--resume" not in args
              and a_used.spec.session_id not in (A, C, D),
              (a_used.spec.session_id, args))

        # no pin at all (WorkspaceManager clears one a folder-mate holds
        # too): never `--continue`, which opens the folder's newest
        # conversation, maybe that folder-mate's
        a_dup, args = restore("Dup", cwd, "")
        check("recover: a restored agent with no pin never runs --continue",
              "--continue" not in args and "--resume" not in args
              and "--session-id" in args
              and a_dup.spec.session_id not in ("", A, C, D),
              (a_dup.spec.session_id, args))

        # pinned id that DOES exist is left exactly as-is
        a_keep, args = restore("Keep", cwd, D)
        check("recover: an existing pinned conversation is never disturbed",
              a_keep.spec.session_id == D and "--resume" in args
              and args[args.index("--resume") + 1] == D, args)
        check("recover: ...and its restored screen stays",
              a_keep.pty_replay() == "last session's screen")

        # a pin written under ANOTHER folder still resumes: the CLI finds it
        # from any cwd, so a miss in the agent's own folder proves nothing
        E = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"
        other = home / ".claude" / "projects" / "C--somewhere-else"
        other.mkdir(parents=True)
        (other / f"{E}.jsonl").write_text("{}\n", encoding="utf-8")
        a_far, args = restore("Far", cwd, E)
        check("recover: a pin written in another folder still resumes",
              a_far.spec.session_id == E and "--resume" in args
              and a_far._resume_attempt is True, args)

        check("recover: written_nowhere knows a pin from any folder",
              session_sync.written_nowhere(C)
              and not session_sync.written_nowhere(E)
              and not session_sync.written_nowhere(D))
        check("recover: written_nowhere never judges a non-uuid pin",
              not session_sync.written_nowhere("")
              and not session_sync.written_nowhere("not-a-session"))
        # a projects "folder" scandir can't list (here a file) is an OSError
        # other than a missing folder: unknown, so the resume stands
        odd = home / "odd-config"
        odd.mkdir()
        (odd / "projects").write_text("", encoding="utf-8")
        old_cfg = os.environ.get("CLAUDE_CONFIG_DIR")
        try:
            os.environ["CLAUDE_CONFIG_DIR"] = str(odd)
            unreadable = session_sync.written_nowhere(C)
            bare = home / "bare-config"     # Claude's config dir, no projects
            bare.mkdir()
            os.environ["CLAUDE_CONFIG_DIR"] = str(bare)
            no_root = session_sync.written_nowhere(C)
            # a config dir on a drive not mounted yet raises the same
            # FileNotFoundError and proves nothing
            os.environ["CLAUDE_CONFIG_DIR"] = str(home / "no-such-config")
            no_config = session_sync.written_nowhere(C)
        finally:
            if old_cfg is None:
                os.environ.pop("CLAUDE_CONFIG_DIR", None)
            else:
                os.environ["CLAUDE_CONFIG_DIR"] = old_cfg
        check("recover: an unreadable projects folder keeps the resume",
              unreadable is False)

        # one project folder the scan is denied could hold the pin, and
        # isfile() would have read that as "not there"
        (home / ".claude" / "projects" / "stray.txt").write_text(
            "", encoding="utf-8")
        check("recover: a stray file in the projects folder is not a doubt",
              session_sync.written_nowhere(C))
        real_stat = session_sync.os.stat

        def denied_stat(path, *a, **kw):
            if str(path).endswith(f"{C}.jsonl"):
                raise PermissionError(13, "denied", str(path))
            return real_stat(path, *a, **kw)
        session_sync.os.stat = denied_stat
        try:
            denied = session_sync.written_nowhere(C)
        finally:
            session_sync.os.stat = real_stat
        check("recover: a project folder it can't look in keeps the resume",
              denied is False)
        check("recover: no projects folder at all means never written",
              no_root is True)
        check("recover: a missing config dir keeps the resume",
              no_config is False)
    finally:
        if old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = old_home
        if old_up is None:
            os.environ.pop("USERPROFILE", None)
        else:
            os.environ["USERPROFILE"] = old_up
        shutil.rmtree(home, ignore_errors=True)
        shutil.rmtree(cwd, ignore_errors=True)


def test_sync_live_sessions_claude():
    """The manager's live sync of Claude pins: it reports a folder-mate's
    pin, never reshuffles a folder two running agents share, tracks a lone
    agent to the conversation it is writing (and marks the session dirty),
    and counts a folder-mate the launch queue has not started yet."""
    from app import session_sync
    from app.process_worker import AgentKind, build_spec
    from app.workspace_manager import WorkspaceManager

    A = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    C = "cccccccc-cccc-cccc-cccc-cccccccccccc"
    D = "dddddddd-dddd-dddd-dddd-dddddddddddd"

    home = Path(tempfile.mkdtemp(prefix="ai-hive-home-"))
    cwd = Path(tempfile.mkdtemp(prefix="ai-hive-cwd-"))
    proj = home / ".claude" / "projects" / (
        session_sync.transcripts.encode_project_dir(str(cwd)))
    proj.mkdir(parents=True)
    (proj / f"{D}.jsonl").write_text("{}\n", encoding="utf-8")
    (proj / f"{A}.jsonl").write_text("x" * 50000, encoding="utf-8")
    old_home, old_up = os.environ.get("HOME"), os.environ.get("USERPROFILE")
    os.environ["HOME"] = os.environ["USERPROFILE"] = str(home)
    try:
        mgr = WorkspaceManager()
        ws = mgr.create_workspace("Rec", project_path=str(cwd))
        s_peer = build_spec(AgentKind.CLAUDE, "Peer", cwd=str(cwd), pty=True)
        s_peer.session_id = D
        peer = mgr.add_terminal(ws.id, s_peer, autostart=False)
        s_drift = build_spec(AgentKind.CLAUDE, "Drift", cwd=str(cwd), pty=True)
        s_drift.session_id = C
        drifter = mgr.add_terminal(ws.id, s_drift, autostart=False)
        check("recover: manager reports a folder-mate's pinned id",
              mgr.sibling_session_ids(drifter) == {D})
        for ag in (peer, drifter):
            ag.worker = type("W", (), {"is_running": lambda s: True})()
            ag._session_started = 1.0
        os.utime(proj / f"{A}.jsonl", (10.0, 10.0))  # a newer transcript appears
        changed_multi = mgr.sync_live_sessions()
        check("recover: sync NEVER reshuffles a multi-agent folder",
              changed_multi == [] and s_drift.session_id == C
              and s_peer.session_id == D, (changed_multi, s_drift.session_id))

        # a LONE agent in its folder IS tracked -- the unambiguous, safe case:
        # it follows the conversation it is actually writing
        solo_cwd = Path(tempfile.mkdtemp(prefix="ai-hive-solo-"))
        sproj = home / ".claude" / "projects" / (
            session_sync.transcripts.encode_project_dir(str(solo_cwd)))
        sproj.mkdir(parents=True)
        (sproj / f"{A}.jsonl").write_text("x" * 50000, encoding="utf-8")  # real
        os.utime(sproj / f"{A}.jsonl", (10.0, 10.0))
        ws2 = mgr.create_workspace("Solo", project_path=str(solo_cwd))
        s_solo = build_spec(AgentKind.CLAUDE, "Solo", cwd=str(solo_cwd), pty=True)
        s_solo.session_id = C  # its real conversation A is on disk, newer
        solo = mgr.add_terminal(ws2.id, s_solo, autostart=False)
        solo.worker = type("W", (), {"is_running": lambda s: True})()
        solo._session_started = 1.0
        dirty = {"n": 0}
        mgr.dirty.connect(lambda: dirty.__setitem__("n", dirty["n"] + 1))
        changed_solo = mgr.sync_live_sessions()
        check("recover: a lone agent is tracked to its live conversation",
              s_solo.session_id == A
              and any(c[0] == solo.id for c in changed_solo),
              (s_solo.session_id, changed_solo))
        check("recover: a pin change marks the session dirty (persisted)",
              dirty["n"] >= 1)
        shutil.rmtree(solo_cwd, ignore_errors=True)

        # a folder-mate the launch queue has not started yet still counts:
        # it resumes its pin there within seconds, so the running agent is
        # not alone and must not be mtime-pinned onto its conversation
        q_cwd = Path(tempfile.mkdtemp(prefix="ai-hive-queued-"))
        qproj = home / ".claude" / "projects" / (
            session_sync.transcripts.encode_project_dir(str(q_cwd)))
        qproj.mkdir(parents=True)
        (qproj / f"{D}.jsonl").write_text("x" * 50000, encoding="utf-8")
        os.utime(qproj / f"{D}.jsonl", (10.0, 10.0))  # touched after the start
        ws3 = mgr.create_workspace("Queued", project_path=str(q_cwd))
        s_run = build_spec(AgentKind.CLAUDE, "Run", cwd=str(q_cwd), pty=True)
        s_run.session_id = C
        runner = mgr.add_terminal(ws3.id, s_run, autostart=False)
        runner.worker = type("W", (), {"is_running": lambda s: True})()
        runner._session_started = 1.0
        s_wait = build_spec(AgentKind.CLAUDE, "Wait", cwd=str(q_cwd), pty=True)
        s_wait.session_id = D
        waiter = mgr.add_terminal(ws3.id, s_wait, autostart=False)
        waiter.queue_start()
        changed_q = mgr.sync_live_sessions()
        check("recover: a queued folder-mate keeps the running agent's pin",
              s_run.session_id == C and s_wait.session_id == D
              and not any(c[0] in (runner.id, waiter.id) for c in changed_q),
              (s_run.session_id, changed_q))
        waiter.end_start_queue()
        mgr.sync_live_sessions()
        check("recover: ...and it was the queue that kept it",
              s_run.session_id == D, s_run.session_id)
        shutil.rmtree(q_cwd, ignore_errors=True)
    finally:
        if old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = old_home
        if old_up is None:
            os.environ.pop("USERPROFILE", None)
        else:
            os.environ["USERPROFILE"] = old_up
        shutil.rmtree(home, ignore_errors=True)
        shutil.rmtree(cwd, ignore_errors=True)


def test_session_hook_tracking():
    """The AUTHORITATIVE live-id path: a Claude SessionStart hook reports each
    agent's real current conversation (keyed by AIHIVE_AGENT_ID), so an in-TUI
    /resume or /clear is captured even in a MULTI-AGENT folder -- the case the
    filesystem cannot disambiguate and which mtime correlation must refuse.
    Without it, a close and reopen after an in-TUI switch brought back the
    wrong conversation. The settings file, the map round trip and the sync
    are driven here with an injected mapping file."""
    import json
    from app import session_hook, session_sync
    from app.process_worker import AgentKind, build_spec
    from app.workspace_manager import WorkspaceManager

    A = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"  # agent 1 launch pin
    B = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"  # agent 2 launch pin
    N1 = "11111111-1111-1111-1111-111111111111"  # agent 1 switched-to convo
    N2 = "22222222-2222-2222-2222-222222222222"  # agent 2 switched-to convo

    d = Path(tempfile.mkdtemp(prefix="ai-hive-hook-"))
    settings_path = str(d / "aihive_session_hook.json")
    map_path = str(d / "live_sessions.jsonl")

    # -- settings file carries a SessionStart hook pointing at the map --------
    session_hook.write_settings_file(settings_path, map_path)
    s = json.loads(Path(settings_path).read_text(encoding="utf-8"))
    hook_cmd = s.get("hooks", {}).get("SessionStart", [{}])[0].get(
        "hooks", [{}])[0].get("command", "")
    check("hook: --settings file defines a SessionStart command hook",
          "SessionStart" in s.get("hooks", {}) and "session_hook.py" in hook_cmd
          and map_path in hook_cmd, hook_cmd)
    # CRITICAL: the matcher must EXCLUDE 'startup'. A startup firing is
    # redundant (the launch id already equals the pin) AND perturbs the TUI's
    # launch settle so a freshly-spawned agent drops its first task-submit Enter
    # and silently never runs the task (verified live). Only in-TUI switches.
    matcher = s["hooks"]["SessionStart"][0].get("matcher", "")
    check("hook: matcher fires on in-TUI switches but NOT startup",
          "startup" not in matcher and "resume" in matcher and "clear" in matcher,
          matcher)
    # only hooks and the two allowed commands, all of which Claude merges
    # across sources, so --settings never clobbers the user's own
    check("hook: settings file holds only the hooks and the Planner's two "
          "commands", sorted(s) == ["hooks", "permissions"]
          and s["permissions"] == {"allow": [
              "Bash(aihive-plan new)", "PowerShell(aihive-plan new)",
              "Bash(aihive-consult)", "PowerShell(aihive-consult)"]},
          {k: v for k, v in s.items() if k != "hooks"})

    # -- reset + append + read round-trip, keyed by agent id ------------------
    def write_hook_line(agent_id, session_id):
        old = os.environ.get(session_hook.AGENT_ID_ENV)
        os.environ[session_hook.AGENT_ID_ENV] = agent_id
        try:
            session_hook._append_record(map_path, {
                "session_id": session_id, "transcript_path": f"{session_id}.jsonl",
                "cwd": str(d), "source": "resume",
                "hook_event_name": "SessionStart"})
        finally:
            if old is None:
                os.environ.pop(session_hook.AGENT_ID_ENV, None)
            else:
                os.environ[session_hook.AGENT_ID_ENV] = old

    session_hook.reset_map(map_path)
    check("hook: reset truncates the mapping file",
          session_hook.read_live_map(map_path) == {})
    write_hook_line("AG1", A)      # startup lines
    write_hook_line("AG2", B)
    write_hook_line("AG1", N1)     # AG1 switched conversations in-TUI
    live = session_hook.read_live_map(map_path)
    check("hook: read_live_map returns each agent's LATEST reported id",
          live["AG1"]["session_id"] == N1 and live["AG2"]["session_id"] == B,
          {k: v["session_id"] for k, v in live.items()})

    # -- THE multi-agent case: two agents share ONE folder, and the hook lets
    #    each pin follow its OWN switch with NO guessing and NO swap ----------
    mgr = WorkspaceManager()
    mgr.session_map_path = map_path
    ws = mgr.create_workspace("Hook", project_path=str(d))
    s1 = build_spec(AgentKind.CLAUDE, "A1", cwd=str(d), pty=True)
    s1.session_id = A
    a1 = mgr.add_terminal(ws.id, s1, autostart=False)
    s2 = build_spec(AgentKind.CLAUDE, "A2", cwd=str(d), pty=True)
    s2.session_id = B
    a2 = mgr.add_terminal(ws.id, s2, autostart=False)
    for ag in (a1, a2):
        ag.worker = type("W", (), {"is_running": lambda s: True})()
        ag._session_started = 1.0

    # rewrite the map so each agent's LIVE id is keyed by its real agent id
    session_hook.reset_map(map_path)
    write_hook_line(a1.id, N1)   # agent 1 switched to N1
    write_hook_line(a2.id, N2)   # agent 2 switched to N2
    dirty = {"n": 0}
    mgr.dirty.connect(lambda: dirty.__setitem__("n", dirty["n"] + 1))
    changed = mgr.sync_live_sessions()
    check("hook: multi-agent folder IS tracked when the child reports its id",
          s1.session_id == N1 and s2.session_id == N2,
          (s1.session_id, s2.session_id))
    check("hook: each agent follows its OWN conversation (no swap/orphan)",
          {c[0]: c[2] for c in changed} == {a1.id: N1, a2.id: N2},
          changed)
    check("hook: an authoritative pin change marks the session dirty",
          dirty["n"] >= 1)

    # a second sync with the SAME map is a no-op (pins already match) ----------
    check("hook: re-sync with unchanged map changes nothing",
          mgr.sync_live_sessions() == [])

    # a garbled reported id is ignored -- never becomes a bogus --resume target
    session_hook.reset_map(map_path)
    write_hook_line(a1.id, "not-a-valid-uuid")
    write_hook_line(a2.id, N2)  # unchanged
    check("hook: an invalid reported id is refused",
          mgr.sync_live_sessions() == [] and s1.session_id == N1)

    # an agent the hook has NOT reported in a multi-agent folder is left alone:
    # the filesystem fallback still refuses to guess who owns what
    session_hook.reset_map(map_path)          # nobody reported
    check("hook: no hook report + multi-agent folder -> untouched (no guess)",
          mgr.sync_live_sessions() == []
          and s1.session_id == N1 and s2.session_id == N2)

    # THE SUBTLE one: when one agent is hook-covered and its switch left a hot
    # transcript on disk, its UNCOVERED folder-mate must NOT be mtime-stolen
    # onto that transcript. The fallback must see BOTH agents (a multi-agent
    # folder) and refuse to guess -- dropping the covered agent from the mtime
    # pass would make the sibling look solo and grab the wrong conversation.
    s1.session_id, s2.session_id = A, B  # reset pins for this scenario
    old_home, old_up = os.environ.get("HOME"), os.environ.get("USERPROFILE")
    home = Path(tempfile.mkdtemp(prefix="ai-hive-hookhome-"))
    os.environ["HOME"] = os.environ["USERPROFILE"] = str(home)
    try:
        proj = home / ".claude" / "projects" / (
            session_sync.transcripts.encode_project_dir(str(d)))
        proj.mkdir(parents=True)
        (proj / f"{N1}.jsonl").write_text("x" * 50000, encoding="utf-8")  # a1 switch
        (proj / f"{B}.jsonl").write_text("x" * 50000, encoding="utf-8")   # a2 own
        os.utime(proj / f"{B}.jsonl", (10.0, 10.0))       # older
        os.utime(proj / f"{N1}.jsonl", (9999.0, 9999.0))  # newest -> mtime bait
        session_hook.reset_map(map_path)
        write_hook_line(a1.id, N1)   # only agent 1 reports (covered)
        changed = mgr.sync_live_sessions()
        check("hook: a covered agent's hot transcript never mtime-steals a sibling",
              s2.session_id == B, (s2.session_id, changed))
        check("hook: the covered agent still tracks its own reported id",
              s1.session_id == N1)
    finally:
        for _k, _v in (("HOME", old_home), ("USERPROFILE", old_up)):
            if _v is None:
                os.environ.pop(_k, None)
            else:
                os.environ[_k] = _v
        shutil.rmtree(home, ignore_errors=True)

    shutil.rmtree(d, ignore_errors=True)


def test_session_hook_arming():
    """Every Claude agent is armed with the shared SessionStart hook BEFORE it
    starts (and re-armed on restore): --settings points at the shared hook file
    and AIHIVE_AGENT_ID == the agent id sync_live_sessions matches on. Non-Claude
    agents are never armed. Runs a real (offscreen) MainWindow like the e2e."""
    from PySide6.QtWidgets import QApplication
    from app import session_hook
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-arm-"))
    store = SessionStore(path=tmp / "s.json")
    win = create_main_window(store)  # first-run: Workspace 1 + a PowerShell agent
    try:
        # the shared hook plumbing is written into the session dir at startup
        check("arm: shared hook settings file written at startup",
              (tmp / "aihive_session_hook.json").is_file())
        check("arm: shared mapping file created at startup",
              (tmp / "live_sessions.jsonl").is_file())

        ws = win.manager.workspaces[0]
        # the first-run PowerShell agent must NOT be armed (not a Claude agent)
        ps = ws.agents[0]
        check("arm: a non-Claude agent gets no hook settings",
              not ps.spec.settings_path
              and session_hook.AGENT_ID_ENV not in ps.spec.env)

        # a Claude agent, added the normal way (arm_agent runs in add_terminal)
        spec = build_spec(AgentKind.CLAUDE, "Armed", cwd=str(tmp), pty=True)
        agent = win.manager.add_terminal(ws.id, spec, autostart=False)
        check("arm: a Claude agent gets --settings for the shared hook file",
              agent.spec.settings_path == win._hook_settings_path
              and "--settings" in agent.spec.effective_args())
        check("arm: AIHIVE_AGENT_ID == the agent id (maps a hook line back)",
              agent.spec.env.get(session_hook.AGENT_ID_ENV) == agent.id)
    finally:
        win.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_resume_picker():
    """The New-Agent dialog offers resumable Claude conversations from the
    workspace folder, excludes any a running agent still holds, and pins the
    chosen one so it launches with --resume <id>."""
    import json
    import uuid

    from PySide6.QtWidgets import QApplication

    from app import session_sync
    from app.widgets.main_window import AddTerminalDialog

    QApplication.instance() or QApplication([])

    # -- _first_user_text: first REAL user message; wrappers/tool lines skipped
    d = Path(tempfile.mkdtemp(prefix="ai-hive-resume-"))

    def convo(name, entries):
        p = d / name
        p.write_text("\n".join(json.dumps(x) for x in entries) + "\n",
                     encoding="utf-8")
        return str(p)

    real = convo("real.jsonl", [
        {"type": "user", "message": {"role": "user",
         "content": "<command-name>/clear</command-name>"}},   # wrapper -> skip
        {"type": "user", "message": {"role": "user",
         "content": "fix the parser bug"}}])
    blocks = convo("blocks.jsonl", [
        {"type": "user", "message": {"content": [
            {"type": "text", "text": "add dark mode"}]}}])
    empty = convo("empty.jsonl", [{"type": "system", "subtype": "init"}])
    check("resume: first user text (string content)",
          session_sync._first_user_text(real) == "fix the parser bug")
    check("resume: first user text (block content)",
          session_sync._first_user_text(blocks) == "add dark mode")
    check("resume: no user message -> empty preview",
          session_sync._first_user_text(empty) == "")
    shutil.rmtree(d, ignore_errors=True)

    # -- conversation_previews + the dialog, against a temp ~/.claude ----------
    home = Path(tempfile.mkdtemp(prefix="ai-hive-rhome-"))
    cwd = Path(tempfile.mkdtemp(prefix="ai-hive-rcwd-"))
    proj = home / ".claude" / "projects" / (
        session_sync.transcripts.encode_project_dir(str(cwd)))
    proj.mkdir(parents=True)
    A, B, BUSY = (str(uuid.UUID(int=1)), str(uuid.UUID(int=2)),
                  str(uuid.UUID(int=3)))
    (proj / f"{A}.jsonl").write_text(json.dumps(
        {"type": "user", "message": {"role": "user",
         "content": "resume me please"}}) + "\n", encoding="utf-8")
    (proj / f"{B}.jsonl").write_text("{}\n", encoding="utf-8")  # stub
    (proj / f"{BUSY}.jsonl").write_text(json.dumps(
        {"type": "user", "message": {"role": "user",
         "content": "in use"}}) + "\n", encoding="utf-8")
    os.utime(proj / f"{A}.jsonl", (300, 300))     # newest
    os.utime(proj / f"{B}.jsonl", (200, 200))
    os.utime(proj / f"{BUSY}.jsonl", (100, 100))
    old_home, old_up = os.environ.get("HOME"), os.environ.get("USERPROFILE")
    os.environ["HOME"] = os.environ["USERPROFILE"] = str(home)
    try:
        previews = session_sync.conversation_previews(str(cwd))
        check("resume: previews sorted newest-first",
              [c.session_id for c in previews] == [A, B, BUSY], previews)
        check("resume: preview text parsed off the transcript",
              previews[0].preview == "resume me please", previews[0])

        dlg = AddTerminalDialog("Agent 9", cwd=str(cwd), busy_ids={BUSY})
        resume_list_loaded(dlg)
        ids = [dlg.resume_combo.itemData(i)
               for i in range(dlg.resume_combo.count())]
        check("resume: Claude picker offers New + folder conversations",
              ids and ids[0] == "" and A in ids and B in ids, ids)
        check("resume: a running agent's conversation is excluded",
              BUSY not in ids, ids)
        check("resume: picker is shown for Claude with conversations",
              not dlg.resume_combo.isHidden())

        dlg.resume_combo.setCurrentIndex(ids.index(A))
        spec = dlg.result_spec(cwd=str(cwd))
        check("resume: chosen conversation pins the spec (--resume <id>)",
              spec.resume and spec.session_id == A
              and spec.effective_args()[-2:] == ["--resume", A], spec)

        # a fresh agent starts on Opus/High, but a resumed conversation keeps
        # the model it was saved with: no --model/--effort unless picked
        check("resume: Ctrl+Shift+T after a resume repeats Opus/High",
              dlg.repeat_pick() == ("opus", "high"), dlg.repeat_pick())
        check("resume: a resumed conversation launches on Default",
              (spec.model, spec.effort) == ("", "")
              and "--model" not in spec.effective_args()
              and "--effort" not in spec.effective_args(),
              spec.effective_args())

        dlg.resume_combo.setCurrentIndex(0)  # 'New conversation'
        fresh = dlg.result_spec(cwd=str(cwd))
        check("resume: 'New conversation' starts fresh (no resume)",
              not fresh.resume and not fresh.session_id)
        check("resume: back to a new conversation starts on Opus/High",
              (fresh.model, fresh.effort) == ("opus", "high"),
              (fresh.model, fresh.effort))

        # a Model the user picked by hand survives the resume choice
        dlg.model_combo.setCurrentIndex(dlg.model_combo.findData("sonnet"))
        dlg.model_combo.activated.emit(dlg.model_combo.currentIndex())
        dlg.resume_combo.setCurrentIndex(ids.index(A))
        picked = dlg.result_spec(cwd=str(cwd))
        check("resume: a hand-picked model is kept on resume",
              (picked.model, picked.effort) == ("sonnet", ""),
              (picked.model, picked.effort))
        check("resume: Ctrl+Shift+T keeps the hand pick",
              dlg.repeat_pick() == ("sonnet", ""), dlg.repeat_pick())
        dlg.resume_combo.setCurrentIndex(0)

        # -- permission-mode (Shift+Tab) picker: Claude-only, default = Normal
        mode_vals = [dlg.mode_combo.itemData(i)
                     for i in range(dlg.mode_combo.count())]
        check("perm-mode: dialog offers the Shift+Tab modes for Claude",
              not dlg.mode_combo.isHidden() and mode_vals[0] == ""
              and "acceptEdits" in mode_vals and "plan" in mode_vals, mode_vals)
        check("perm-mode: default selection carries no flag",
              dlg.result_spec(cwd=str(cwd)).permission_mode == "")
        dlg.mode_combo.setCurrentIndex(mode_vals.index("plan"))
        pm_dlg_spec = dlg.result_spec(cwd=str(cwd))
        check("perm-mode: chosen mode flows into the spec",
              pm_dlg_spec.permission_mode == "plan"
              and pm_dlg_spec.effective_args()[-2:] == ["--permission-mode", "plan"],
              pm_dlg_spec.effective_args())
    finally:
        for k, v in (("HOME", old_home), ("USERPROFILE", old_up)):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(home, ignore_errors=True)
        shutil.rmtree(cwd, ignore_errors=True)


def test_resume_list_reads_off_the_gui_thread():
    """The New Agent dialog shows before its resume list is read. The read
    runs once, on a worker thread. Until it lands the picker says Loading
    and OK already works: it starts a new conversation, the picker's
    default. The list leaves out what is busy when it lands, and a dialog
    closed first drops it without an error."""
    import sys
    import threading

    from PySide6.QtCore import QCoreApplication, QEvent, Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QDialog

    from app import lanes, session_sync
    from app.process_worker import AgentKind
    from app.widgets.main_window import AddTerminalDialog

    app = QApplication.instance() or QApplication([])
    Conv = session_sync.Conversation
    A, LATE = ("11111111-0000-4000-8000-00000000000a",
               "11111111-0000-4000-8000-00000000000b")
    KEPT, LIVE = ("22222222-0000-4000-8000-00000000000c",
                  "22222222-0000-4000-8000-00000000000d")
    repo = os.path.join(SCRATCH_CWD, "repo")
    lanes_dir = repo + ".lanes"

    def lane_conv(sid, name, mtime):
        root = os.path.join(lanes_dir, name)
        return lanes.LaneConversation(
            session_id=sid, mtime=mtime, preview="a lane chat", root=root,
            cwd=root, branch="hive/" + name, repo=repo)

    release, reads, off_gui = threading.Event(), [], []

    def previews(cwd):
        reads.append(cwd)
        off_gui.append(threading.current_thread() is not threading.main_thread())
        release.wait(10)
        return [Conv(A, 400.0, "resume me", 9000),
                Conv(LATE, 300.0, "started after the dialog opened", 9000)]

    def lane_convs(_repo, exclude_roots=(), exclude_ids=()):
        return [lane_conv(KEPT, "kept-111111", 200.0),
                lane_conv(LIVE, "live-222222", 100.0)]

    def ids(dlg):
        return [dlg.resume_combo.itemData(i)
                for i in range(dlg.resume_combo.count())]

    def runnable(dlg):
        # with no claude on PATH the dialog asks for a command instead, and
        # OK waits for that too
        if not dlg.command_edit.isHidden():
            dlg.command_edit.setText("claude")
        return dlg

    errors = []
    old_hook, sys.excepthook = sys.excepthook, (
        lambda *exc: errors.append(exc[1]))
    real_previews, real_lanes = (session_sync.conversation_previews,
                                 lanes.lane_conversations)
    session_sync.conversation_previews = previews
    lanes.lane_conversations = lane_convs
    try:
        busy, live = set(), set()
        dlg = runnable(AddTerminalDialog(
            "Agent 9", cwd=SCRATCH_CWD, repo_root=repo,
            busy_ids=lambda: busy, live_lane_roots=lambda: live))
        dlg.show()
        app.processEvents()
        check("resume async: the dialog is up before the list is read",
              dlg.isVisible() and dlg.resume_pending())
        check("resume async: the picker says Loading, and can't be opened",
              not dlg.resume_combo.isHidden()
              and dlg.resume_combo.currentText().startswith(
                  "Loading conversations")
              and not dlg.resume_combo.isEnabled(), ids(dlg))
        # the first opening after startup took seconds to read: OK must not
        # wait for it, a new conversation is the picker's default anyway
        check("resume async: OK is on while the list is pending",
              dlg._ok_btn.isEnabled())
        loading_size = (dlg.width(), dlg.resume_combo.width())
        ps = dlg.kind_combo.findData(AgentKind.POWERSHELL)
        dlg.kind_combo.setCurrentIndex(ps)
        dlg.kind_combo.setCurrentIndex(dlg.kind_combo.findData(AgentKind.CLAUDE))
        check("resume async: back on Claude it is still Loading, OK on",
              dlg.resume_pending() and dlg._ok_btn.isEnabled()
              and not dlg.resume_combo.isHidden())
        # an agent starts on LATE and a card takes the live lane meanwhile
        busy.add(LATE)
        live.add(os.path.join(lanes_dir, "live-222222"))
        release.set()
        check("resume async: the list arrives", resume_list_loaded(dlg))
        got = ids(dlg)
        check("resume async: the list is read once, off the GUI thread",
              len(reads) == 1 and off_gui == [True], (reads, off_gui))
        check("resume async: New, then the folder and lane conversations, "
              "newest first", got == ["", A, KEPT], got)
        check("resume async: a conversation busy when the list lands is "
              "left out", LATE not in got, got)
        check("resume async: a lane with a card when the list lands is left "
              "out", LIVE not in got and LIVE not in dlg._lane_convs, got)
        check("resume async: the picker and OK come on with the list",
              dlg.resume_combo.isEnabled() and dlg._ok_btn.isEnabled())
        check("resume async: the dialog and picker keep their width when the "
              "list lands",
              (dlg.width(), dlg.resume_combo.width()) == loading_size
              and dlg.resume_combo.width() == dlg.model_combo.width(),
              (loading_size, dlg.width(), dlg.resume_combo.width(),
               dlg.model_combo.width()))
        dlg.resume_combo.setCurrentIndex(got.index(KEPT))
        check("resume async: a lane conversation still revives its lane",
              dlg.revive_lane() is not None
              and dlg.revive_lane().session_id == KEPT)
        dlg.kind_combo.setCurrentIndex(ps)
        dlg.kind_combo.setCurrentIndex(dlg.kind_combo.findData(AgentKind.CLAUDE))
        check("resume async: a Type flip after it landed reads nothing again",
              len(reads) == 1 and ids(dlg) == got, (reads, ids(dlg)))
        QTest.keyClick(dlg, Qt.Key.Key_Return)
        check("resume async: once the list is in, Enter is OK",
              dlg.result() == QDialog.DialogCode.Accepted)
        dlg.deleteLater()

        # an empty folder: the Loading row goes once the list says so
        release.clear()
        reads.clear()
        session_sync.conversation_previews = lambda cwd: (
            reads.append(cwd), release.wait(10), [])[-1]
        lanes.lane_conversations = lambda *a, **k: []
        empty = runnable(AddTerminalDialog("Agent 9", cwd=SCRATCH_CWD,
                                           repo_root=repo))
        empty.show()
        app.processEvents()
        release.set()
        resume_list_loaded(empty)
        check("resume async: with nothing to resume the picker goes away",
              empty.resume_combo.isHidden() and empty._ok_btn.isEnabled()
              and ids(empty) == [""], ids(empty))
        check("resume async: ...and the open dialog closes its row's gap",
              empty.height() == empty.sizeHint().height(),
              (empty.height(), empty.sizeHint().height()))
        empty.deleteLater()

        # closed while pending: the late list is dropped, quietly
        release.clear()
        reads.clear()
        returned = threading.Event()

        def slow(cwd):
            reads.append(cwd)
            release.wait(10)
            returned.set()
            return [Conv(A, 400.0, "resume me", 9000)]
        session_sync.conversation_previews = slow
        gone = AddTerminalDialog("Agent 9", cwd=SCRATCH_CWD, repo_root=repo)
        gone.show()
        app.processEvents()
        gone.reject()
        release.set()
        returned.wait(10)
        pump(400)           # several polls of the Job's queue
        check("resume async: a dialog closed first drops the late list",
              returned.is_set() and not gone.resume_pending()
              and ids(gone) == [None]
              and gone.resume_combo.currentText().startswith(
                  "Loading conversations"), ids(gone))
        gone.deleteLater()

        # Enter while pending: a fresh conversation, and the list that lands
        # afterwards changes nothing
        release.clear()
        returned.clear()
        reads.clear()
        quick = runnable(AddTerminalDialog(
            "Agent 9", cwd=SCRATCH_CWD, repo_root=repo))
        quick.show()
        app.processEvents()
        QTest.keyClick(quick, Qt.Key.Key_Return)
        spec = quick.result_spec(cwd=SCRATCH_CWD)
        check("resume async: Enter while the list is pending starts a new "
              "conversation",
              quick.result() == QDialog.DialogCode.Accepted
              and not spec.resume and spec.session_id != A
              and quick.revive_lane() is None,
              (quick.result(), spec.resume, spec.session_id))
        release.set()
        returned.wait(10)
        pump(400)
        check("resume async: ...and the late list is dropped",
              not quick.resume_pending() and ids(quick) == [None],
              ids(quick))
        quick.deleteLater()

        # deleted while pending: the Job goes with it
        release.clear()
        returned.clear()
        dead = AddTerminalDialog("Agent 9", cwd=SCRATCH_CWD, repo_root=repo)
        app.processEvents()
        dead.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        release.set()
        returned.wait(10)
        pump(400)
        check("resume async: ...and no error, closed or deleted",
              errors == [], errors)
    finally:
        release.set()
        session_sync.conversation_previews = real_previews
        lanes.lane_conversations = real_lanes
        sys.excepthook = old_hook


def test_resume_list_skips_and_reports():
    """The resume list's lane read skips what is busy when it starts, so it
    parses no transcript the list would drop. A read that raises leaves a
    RESUME-LIST-FAIL line in session.log and still offers a fresh
    conversation. The New Agent click hands the dialog a busy-id lookup
    that holds the workspace's id, not the workspace."""
    from PySide6.QtWidgets import QApplication, QDialog

    from app import lanes, session_sync
    from app.session_store import SessionStore
    from app.widgets.main_window import AddTerminalDialog
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    BUSY = "33333333-0000-4000-8000-00000000000e"
    repo = os.path.join(SCRATCH_CWD, "repo")
    live_root = os.path.join(repo + ".lanes", "live-333333")
    asked = []

    def lane_convs(_repo, exclude_roots=(), exclude_ids=()):
        asked.append((tuple(exclude_roots), frozenset(exclude_ids)))
        return []

    def broken(_cwd):
        raise RuntimeError("reader bug")

    real_previews, real_lanes = (session_sync.conversation_previews,
                                 lanes.lane_conversations)
    session_sync.conversation_previews = lambda _cwd: []
    lanes.lane_conversations = lane_convs
    try:
        dlg = AddTerminalDialog("Agent 9", cwd=SCRATCH_CWD, repo_root=repo,
                                busy_ids=lambda: {BUSY},
                                live_lane_roots=lambda: {live_root, ""})
        resume_list_loaded(dlg)
        check("resume skip: the lane read skips the busy ids and live lanes "
              "of when it started",
              asked == [((live_root,), frozenset({BUSY}))], asked)
        dlg.deleteLater()

        lines = []
        session_sync.conversation_previews = broken
        bad = AddTerminalDialog("Agent 9", cwd=SCRATCH_CWD, repo_root=repo,
                                audit=lines.append)
        if not bad.command_edit.isHidden():
            bad.command_edit.setText("claude")
        resume_list_loaded(bad)
        check("resume skip: a read that raises leaves a RESUME-LIST-FAIL line",
              lines == ["RESUME-LIST-FAIL RuntimeError: reader bug"], lines)
        check("resume skip: ...and the dialog still offers a fresh "
              "conversation, OK on",
              [bad.resume_combo.itemData(i)
               for i in range(bad.resume_combo.count())] == [""]
              and bad._ok_btn.isEnabled())
        bad.deleteLater()
    finally:
        session_sync.conversation_previews = real_previews
        lanes.lane_conversations = real_lanes

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-resume-skip-"))
    store = SessionStore(path=tmp / "session.json")
    win = create_main_window(store)
    win._save_timer.stop()
    ws = win.manager.create_workspace("Skip", SCRATCH_CWD)
    seen = []

    def fake_exec(d):
        resume_list_loaded(d)
        seen.append(d)
        return QDialog.DialogCode.Rejected
    orig = AddTerminalDialog.exec
    AddTerminalDialog.exec = fake_exec
    try:
        win._on_add_terminal_clicked(ws.id)
    finally:
        AddTerminalDialog.exec = orig
    dlg = seen[-1] if seen else None
    cells = [c.cell_contents for c in
             (getattr(getattr(dlg, "_busy_ids", None), "__closure__", None)
              or ())]
    check("resume skip: the click's busy-id lookup holds no workspace",
          dlg is not None and not any(c is ws for c in cells), cells)
    check("resume skip: the click wires session.log in as the audit",
          dlg is not None and dlg._audit == win._store_audit)
    from app.process_worker import AgentKind, build_spec
    spec = build_spec(AgentKind.CLAUDE, "Waiting", cwd=SCRATCH_CWD, pty=True)
    spec.session_id = "sid-waiting"
    waiting = win.manager.add_terminal(ws.id, spec, autostart=False)
    idle = dlg._busy_ids() if dlg is not None else None
    waiting.queue_start()
    check("resume skip: a conversation whose agent is about to start is "
          "taken, one whose agent is stopped is not",
          idle == set() and dlg._busy_ids() == {"sid-waiting"}, idle)
    win.manager.remove_workspace(ws.id)
    check("resume skip: ...and asks nothing of a deleted workspace",
          dlg is not None and dlg._busy_ids() == set())
    if dlg is not None:
        dlg.deleteLater()
    win.close()
    shutil.rmtree(tmp, ignore_errors=True)


def test_wake_and_resume_all():
    """The hive comes back WHOLE on reopen: previously-running agents
    autostart in EVERY workspace (not just the active one), every restored
    Claude agent carries one-shot resume for whenever it next starts, and a
    stopped pty card is never a dead black screen — it shows a wake banner
    and starts on the first keystroke. (The regression: a user switching to a
    non-active workspace found an unlabeled black terminal that ate input.)"""
    from PySide6.QtWidgets import QApplication

    from app.process_worker import AgentKind, build_spec
    from app.pty_worker import HAS_CONPTY
    from app.session_store import SessionStore
    from app.terminal_agent import TerminalAgent
    from app.widgets.terminal_card import TerminalCard
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-wake-"))
    store = SessionStore(path=tmp / "s.json")
    store.save(_saved_session(tmp, {
        "Front": [_saved_agent("cmd", "Stopped", tmp, pty=False)],
        "Back": [_saved_agent("cmd", "BgRunner", tmp, pty=False, running=True),
                 _saved_agent("claude", "Coder", tmp)]}))

    win = create_main_window(store)
    win.show(); pump(150)
    mgr = win.manager
    back = next(w for w in mgr.workspaces if w.name == "Back")
    front = next(w for w in mgr.workspaces if w.name == "Front")
    bg = next(a for a in back.agents if a.spec.name == "BgRunner")
    coder = next(a for a in back.agents if a.spec.name == "Coder")
    stopped = front.agents[0]

    check("wake: a restored unpinned Claude carries one-shot --continue",
          coder.spec.resume and "--continue" in coder.spec.effective_args())
    win.autostart_active_workspace()
    check("wake: running agent in a NON-active workspace autostarts",
          _wait_until(lambda: bg.is_running(), 15000))
    pump(300)
    check("wake: stopped agents stay stopped (no side-effect runs)",
          not stopped.is_running() and not coder.is_running())
    win.close(); pump(250)

    # stopped pty card: visible banner + press-any-key wake
    if HAS_CONPTY:
        spec = build_spec(AgentKind.POWERSHELL, "Waker", cwd=str(tmp), pty=True)
        ag = TerminalAgent(spec)
        card = TerminalCard(ag)
        card.resize(640, 400); card.show(); pump(150)
        check("wake: stopped pty card shows the wake banner",
              card.overlay.isVisible())
        card._on_key_input("x")  # the first keystroke wakes the terminal
        check("wake: keystroke starts the session",
              _wait_until(lambda: ag.is_running(), 15000))
        pump(200)
        check("wake: banner hides once running", not card.overlay.isVisible())
        card.detach()
        ag.dispose(); pump(250)
    shutil.rmtree(tmp, ignore_errors=True)


def test_screen_snapshot_store():
    """A stopped card's last screen is kept on disk, keyed on (cwd, pinned
    conversation) because agent ids are minted fresh on every load, in a
    file of its own, never in session.json. It round-trips byte for byte,
    keeps the tail when capped, degrades to empty when unreadable, is pruned
    when no agent claims it, and seeds a restored agent once; a deliberate
    restart drops it."""
    import pathlib

    from app import screen_snapshot
    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import TerminalAgent

    tmp = pathlib.Path(tempfile.mkdtemp(prefix="aihive-screens-"))

    # -- keying -----------------------------------------------------------
    k = screen_snapshot.key_of(str(tmp), "sess-1")
    check("screens: key is stable for the same (cwd, conversation)",
          k == screen_snapshot.key_of(str(tmp), "sess-1"))
    check("screens: a different conversation is a different key",
          k != screen_snapshot.key_of(str(tmp), "sess-2"))
    check("screens: a different folder is a different key",
          k != screen_snapshot.key_of(str(tmp / "other"), "sess-1"))
    check("screens: the key is filesystem-safe",
          k.isalnum() and len(k) <= 24, k)

    # -- round-trip -------------------------------------------------------
    vt = "hello \x1b[32mworld\x1b[0m\r\n> the conversation\r\n"
    check("screens: save reports success", screen_snapshot.save(
        str(tmp), str(tmp), "sess-1", vt))
    check("screens: raw VT round-trips byte for byte",
          screen_snapshot.load(str(tmp), str(tmp), "sess-1") == vt)
    check("screens: a conversation with no snapshot loads empty",
          screen_snapshot.load(str(tmp), str(tmp), "nope") == "")
    check("screens: an empty screen is not written",
          not screen_snapshot.save(str(tmp), str(tmp), "sess-x", ""))
    check("screens: a pin-less agent is never keyed",
          not screen_snapshot.save(str(tmp), str(tmp), "", vt))
    check("screens: the snapshot is NOT in session.json",
          not (tmp / "session.json").exists())

    # oversized screens are capped, and the TAIL is what survives
    big = ("x" * 10) + ("y" * (screen_snapshot.MAX_BYTES + 500))
    screen_snapshot.save(str(tmp), str(tmp), "sess-big", big)
    got = screen_snapshot.load(str(tmp), str(tmp), "sess-big")
    check("screens: an oversized screen is capped",
          len(got) == screen_snapshot.MAX_BYTES, len(got))
    check("screens: the capped screen keeps the TAIL (the recent output)",
          got.endswith("y" * 100) and not got.startswith("x"))

    # a corrupt/unreadable snapshot degrades to an empty card, never a raise
    bad = pathlib.Path(screen_snapshot._path(
        str(tmp), screen_snapshot.key_of(str(tmp), "sess-bad")))
    bad.write_bytes(b"\xff\xfe\x00raw")
    check("screens: an unreadable snapshot degrades to empty, never raises",
          isinstance(screen_snapshot.load(str(tmp), str(tmp), "sess-bad"), str))

    # -- pruning ----------------------------------------------------------
    removed = screen_snapshot.prune(str(tmp), {k})
    check("screens: unclaimed snapshots are pruned",
          removed >= 2 and screen_snapshot.load(
              str(tmp), str(tmp), "sess-big") == "")
    check("screens: a claimed snapshot survives pruning",
          screen_snapshot.load(str(tmp), str(tmp), "sess-1") == vt)

    # -- seeding a restored agent -----------------------------------------
    spec = build_spec(AgentKind.CLAUDE, "Restored", cwd=str(tmp), pty=True)
    spec.session_id = "sess-1"
    agent = TerminalAgent(spec)
    check("screens: keys_for_agents reports the agent's pin",
          screen_snapshot.keys_for_agents([agent]) == {k})
    check("screens: a restored agent is seeded with its last screen",
          agent.seed_pty_replay(vt) and agent.pty_replay() == vt)
    check("screens: seeding never overwrites a screen already there",
          not agent.seed_pty_replay("clobber")
          and agent.pty_replay() == vt)
    check("screens: an empty snapshot seeds nothing",
          not TerminalAgent(build_spec(
              AgentKind.CLAUDE, "Blank", cwd=str(tmp),
              pty=True)).seed_pty_replay(""))
    # restart() is a DELIBERATE fresh session: the old screen must not linger
    agent.worker = type("_W", (), {"restart": lambda s: None,
                                   "is_running": lambda s: False,
                                   "dispose": lambda s: None})()
    agent.restart()
    check("screens: a deliberate restart drops the restored screen",
          agent.pty_replay() == "")
    agent.dispose()
    shutil.rmtree(tmp, ignore_errors=True)


def test_restored_screen_on_card():
    """A card over a restored screen paints it at its settled size, once,
    under a slim footer. An agent that starts before any settled size gets a
    clean terminal instead of a mangled fragment, a keystroke wake keeps the
    conversation, a wake that resumes drops it (the resume reprints it), and
    an empty stopped card keeps the centred wake banner."""
    import pathlib

    from PySide6.QtWidgets import QApplication

    from app.process_worker import AgentKind, build_spec
    from app.pty_worker import HAS_CONPTY
    from app.terminal_agent import TerminalAgent

    if not HAS_CONPTY:
        return
    from app.widgets.terminal_card import TerminalCard
    QApplication.instance() or QApplication([])
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="aihive-screens-card-"))

    seeded = TerminalAgent(build_spec(
        AgentKind.POWERSHELL, "Seeded", cwd=str(tmp), pty=True))
    seeded.seed_pty_replay("the previous conversation\r\n")
    card = TerminalCard(seeded)
    card.resize(640, 400); card.show(); pump(150)
    # the tiling grid resizes the card AFTER it is built, and pyte drops
    # lines off the TOP when it shrinks: without the one-shot re-render,
    # a short restored screen is gone before the user ever sees it
    check("screens: the restored card paints its conversation",
          "the previous conversation" in card.terminal.screen_text())
    check("screens: the re-render is one-shot (a retile cannot repeat it)",
          card._pending_replay == "")
    check("screens: the banner still says the terminal is not live",
          card.overlay.isVisible())
    check("screens: ...as a slim footer, not a box over the conversation",
          card._overlay_compact
          and card.overlay.height() < 40
          and card.overlay.y() > card.terminal.height() // 2)
    card.detach(); seeded.dispose(); pump(150)

    # An AUTOSTARTED agent is already running long before the first
    # settled size arrives: the launch starts agents synchronously right
    # after show(), while TerminalView debounces its resize by 120ms. So
    # gating the re-render on "not running" skipped exactly the cards that
    # needed it, and every restored-and-resumed card came back showing a
    # mangled narrow fragment in the top-left of a full-width terminal.
    from app.process_worker import WorkerState
    line = "R" * 60
    waking = TerminalAgent(build_spec(
        AgentKind.POWERSHELL, "Waking", cwd=str(tmp), pty=True))
    waking.seed_pty_replay(line + "\r\n")
    card3 = TerminalCard(waking)
    waking.worker.state = WorkerState.RUNNING  # the launch autostart...
    card3.terminal.screen.reset()              # ...before any settled size
    card3._rerender_restored()
    check("screens: an autostarted card still re-renders its restored "
          "screen at the settled size",
          line in card3.terminal.screen_text())
    card3.detach(); waking.dispose(); pump(50)

    # ...but once the child has actually drawn, the screen is its own and
    # a stale re-feed would fight it
    live = TerminalAgent(build_spec(
        AgentKind.POWERSHELL, "Live", cwd=str(tmp), pty=True))
    live.seed_pty_replay(line + "\r\n")
    card4 = TerminalCard(live)
    live._pty_buffer.append("output from the child\r\n")
    card4.terminal.screen.reset()
    card4._rerender_restored()
    check("screens: ...but never over a child that has since written",
          line not in card4.terminal.screen_text())
    card4.detach(); live.dispose(); pump(50)

    # A card whose agent STARTS before it ever got a real size drops the
    # restored screen entirely. The launch autostart runs synchronously
    # right after show(), ahead of TerminalView's 120ms resize debounce,
    # and recover_blocked_at_startup's starts land a moment later as
    # resumes, which drop it anyway — so this is EVERY agent that comes
    # back running,
    # and leaving the seed there parked each of their cards on a mangled
    # narrow fragment until the TUI finished booting. An empty terminal
    # that fills in a few seconds is the pre-snapshot behavior; the whole
    # point of the feature is the card that stays STOPPED.
    from app.terminal_agent import AgentStatus
    launching = TerminalAgent(build_spec(
        AgentKind.POWERSHELL, "Launching", cwd=str(tmp), pty=True))
    launching.seed_pty_replay("OLD-CONVERSATION\r\n")
    card5 = TerminalCard(launching)
    check("screens: a restored card starts out showing its conversation",
          "OLD-CONVERSATION" in card5.terminal.screen_text())
    card5._on_status(AgentStatus.STARTING)  # the launch autostart
    check("screens: an agent starting before the first settled size gets "
          "a clean terminal, not a mangled fragment",
          "OLD-CONVERSATION" not in card5.terminal.screen_text())
    check("screens: ...and the seed is dropped on the AGENT too, so a "
          "retile cannot replay it under the child",
          launching.pty_replay() == "")
    card5.detach(); launching.dispose(); pump(50)

    # ...but a card WOKEN by a keystroke has long since re-rendered at its
    # real size, and its conversation must still be there to scroll up out
    # of the way, exactly as a real terminal's would
    woken = TerminalAgent(build_spec(
        AgentKind.POWERSHELL, "Woken", cwd=str(tmp), pty=True))
    woken.seed_pty_replay("KEPT-CONVERSATION\r\n")
    card6 = TerminalCard(woken)
    card6.resize(640, 400); card6.show(); pump(150)  # settles, re-renders
    check("screens: a settled restored card has consumed its replay",
          card6._pending_replay == "")
    card6._on_status(AgentStatus.STARTING)  # the waking keystroke
    check("screens: waking a stopped card KEEPS the conversation on screen",
          "KEPT-CONVERSATION" in card6.terminal.screen_text()
          and "KEPT-CONVERSATION" in woken.pty_replay())
    card6.detach(); woken.dispose(); pump(50)

    # ...unless that wake RESUMES a conversation, which reprints the whole
    # thing itself. Then the snapshot below is a duplicate, hard-wrapped
    # for the width the card had in the PREVIOUS session -- the half-width
    # scrollback bug arriving by the one door the launch autostart (which
    # drops the seed outright) does not cover.
    resumed = TerminalAgent(build_spec(
        AgentKind.POWERSHELL, "Resumed", cwd=str(tmp), pty=True))
    resumed.seed_pty_replay("LAST-SESSION-WIDTH\r\n")
    card7 = TerminalCard(resumed)
    card7.resize(640, 400); card7.show(); pump(150)
    check("screens: precondition - the resumed card settled on the seed",
          "LAST-SESSION-WIDTH" in card7.terminal.screen_text()
          and card7._pending_replay == "")
    resumed.spec.resume = "sess-abc"        # this launch reopens a chat
    card7._on_status(AgentStatus.STARTING)
    check("screens: a wake that RESUMES drops the stale-width snapshot "
          "instead of stacking it above the reprint",
          "LAST-SESSION-WIDTH" not in card7.terminal.screen_text()
          and resumed.pty_replay() == "")
    card7.detach(); resumed.dispose(); pump(50)

    # an agent with NOTHING to show keeps the original centred banner:
    # that card really is a dead black screen and must say so
    blank = TerminalAgent(build_spec(
        AgentKind.POWERSHELL, "Blank", cwd=str(tmp), pty=True))
    card2 = TerminalCard(blank)
    card2.resize(640, 400); card2.show(); pump(150)
    check("screens: an empty stopped card keeps the centred wake banner",
          card2.overlay.isVisible() and not card2._overlay_compact
          and "press any key to start" in card2.overlay.text())
    card2.detach(); blank.dispose(); pump(150)
    shutil.rmtree(tmp, ignore_errors=True)


def test_screen_snapshot_round_trip():
    """Close the app with a card left stopped and reopen it: the
    conversation is on the card under a slim footer, not a wall of dead
    terminals, and the screen lives in its own file, not session.json. An
    agent that was running comes back to a clean terminal its child fills,
    never a fragment of the last session's screen. The pieces all passed
    while this round trip was still broken."""
    import pathlib

    from PySide6.QtWidgets import QApplication

    from app import screen_snapshot
    from app.pty_worker import HAS_CONPTY
    from app.session_store import SessionStore
    from main import create_main_window

    if not HAS_CONPTY:
        return
    QApplication.instance() or QApplication([])

    home = pathlib.Path(tempfile.mkdtemp(prefix="aihive-screen-e2e-"))
    store = SessionStore(path=home / "session.json")
    store.save(_saved_session(home, {"Solo": [_saved_agent(
        "powershell", "Keeper", home, session_id="screen-e2e-1")]}))

    win = create_main_window(store)
    win.show(); pump(200)
    agent = win.manager.workspaces[0].agents[0]
    # stand in for a conversation the agent had before the app closed
    agent.seed_pty_replay("\r\n" * 4 + "MARKER-FROM-LAST-SESSION\r\n")
    win.close(); pump(300)

    snap = screen_snapshot.load(str(home), str(home), "screen-e2e-1")
    check("screens: closing the app writes the card's screen to disk",
          "MARKER-FROM-LAST-SESSION" in snap)
    check("screens: the screen is a file of its own, not session.json",
          "MARKER-FROM-LAST-SESSION" not in
          (home / "session.json").read_text(encoding="utf-8"))

    win2 = create_main_window(store)
    win2.show(); pump(300)
    agent2 = win2.manager.workspaces[0].agents[0]
    check("screens: reopening seeds the restored agent from disk",
          "MARKER-FROM-LAST-SESSION" in agent2.pty_replay())
    check("screens: ...and it is still NOT running (restored as left)",
          not agent2.is_running())
    card3 = win2._pages[win2.manager.workspaces[0].id].cards[0]
    check("screens: ...and the reopened CARD shows the conversation",
          _wait_until(lambda: "MARKER-FROM-LAST-SESSION"
                     in card3.terminal.screen_text(), 4000),
          card3.terminal.screen_text()[-200:])
    check("screens: ...under a slim footer, not a wall of dead terminals",
          card3.overlay.isVisible() and card3._overlay_compact)
    win2.close(); pump(300)

    # ...and the OTHER half of the round-trip, which is the launch the
    # user actually looks at: an agent that was RUNNING comes back to a
    # CLEAN terminal that its child fills in a few seconds, never a
    # fragment of last night's screen. autostart_active_workspace() runs
    # synchronously right after show(), ahead of TerminalView's 120ms
    # resize debounce, so the restored screen never gets a settled size
    # and pyte cannot reflow what was drawn at the pre-layout width.
    store.save(_saved_session(home, {"Solo": [_saved_agent(
        "powershell", "Runner", home, running=True,
        session_id="screen-e2e-1")]}))
    win3 = create_main_window(store)
    runner = win3.manager.workspaces[0].agents[0]
    check("screens: a restored RUNNING agent is seeded like any other",
          "MARKER-FROM-LAST-SESSION" in runner.pty_replay())
    run_card = win3._pages[win3.manager.workspaces[0].id].cards[0]
    check("screens: ...and its card starts out showing that screen",
          "MARKER-FROM-LAST-SESSION" in run_card.terminal.screen_text())
    # main.py's exact order: show(), then autostart, with no turn of the
    # event loop in between. Pumping here instead would let the resize
    # settle first and test the WAKE path by accident.
    win3.show(); win3.autostart_active_workspace(); pump(600)
    check("screens: ...but the launch autostart hands it a clean terminal",
          "MARKER-FROM-LAST-SESSION"
          not in run_card.terminal.screen_text(),
          run_card.terminal.screen_text()[:160])
    check("screens: ...and drops the stale seed off the agent as well",
          "MARKER-FROM-LAST-SESSION" not in runner.pty_replay())
    win3.close(); pump(300)
    shutil.rmtree(home, ignore_errors=True)


def test_corrupt_screen_reads():
    """A corrupted terminal buffer still reads as text and never raises. A
    wide character whose leading cell is later overwritten leaves pyte an
    empty stub cell, and pyte's own `display` raised IndexError on it. Every
    restored card reads its screen while it is built, so one corrupted .vt
    snapshot crashed the app at startup, silently under pythonw."""

    from PySide6.QtWidgets import QApplication

    from app.widgets.terminal_view import TerminalView
    QApplication.instance() or QApplication([])
    corrupt = TerminalView(rows=3, cols=20)
    corrupt.feed("\x1b[1;1HあX\x1b[1;1HY")
    try:
        text = corrupt.screen_text()
    except Exception as exc:
        text = exc
    check("screens: a corrupted pyte buffer still reads in screen_text() "
          "instead of crashing the app",
          isinstance(text, str) and text.startswith("YX"), repr(text)[:80])


def test_boot_veil():
    """A launching terminal shows a loader, not the child's half-drawn frame.

    The regression: every reopen parked each restored card on a mangled narrow
    fragment in its top-left corner (the child's first frames, drawn at the
    pre-layout width, which pyte cannot reflow) until the conversation finished
    replaying. The veil covers exactly the launch-to-prompt window, and must
    ALWAYS lift again: on readiness, on a keystroke, on the agent stopping, or
    on its own backstop timer.

    It covers a SECOND window for the same reason: a card built over a restored
    .vt snapshot projects an 8 KiB cut of it at the pre-layout width, and
    main.py paints that frame (show()) before autostart_active_workspace raises
    any veil -- reported as "gibberish in the top left corner, then the loader,
    then it looks normal". A REBUILD of a live agent must still paint at once,
    so the gate is TerminalAgent.has_pristine_seed(), not merely "has a
    replay"."""
    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import AgentStatus, TerminalAgent

    # -- the agent-side signal --------------------------------------------
    spec = build_spec(AgentKind.CLAUDE, "Booting", cwd=SCRATCH_CWD, pty=True)
    agent = TerminalAgent(spec)
    seen = []
    agent.prompt_ready_changed.connect(seen.append)
    agent._on_pty_output("stdout", "Claude Code is booting")
    check("boot-veil: a booting child is not reported ready",
          seen == [] and not agent.prompt_ready())
    agent._on_pty_output("stdout", "? for shortcuts")
    check("boot-veil: the ready footer announces an interactive prompt",
          seen == [True] and agent.prompt_ready())
    agent._on_pty_output("stdout", "? for shortcuts")
    check("boot-veil: readiness is edge-only, never once per output burst",
          seen == [True])

    class _StubWorker:
        state = None
        def start(self): pass
        def restart(self): pass
        def is_running(self): return False
        def dispose(self): pass
    agent.worker = _StubWorker()
    agent.start()
    check("boot-veil: a (re)start re-arms readiness and says so",
          seen == [True, False] and not agent.prompt_ready())
    agent.dispose()

    # -- the widget --------------------------------------------------------
    from PySide6.QtCore import QAbstractAnimation, Qt
    from PySide6.QtWidgets import QApplication

    from app.widgets.ornaments import BootVeil
    QApplication.instance() or QApplication([])

    from PySide6.QtWidgets import QWidget
    host = QWidget()          # a real parent, so raise_() is a stacking op
    host.resize(400, 240)     # rather than an offscreen window request
    veil = BootVeil(host)
    veil.resize(400, 240)
    check("boot-veil: a fresh veil is down and idle", not veil.is_active())
    veil.begin("restoring conversation…")
    check("boot-veil: begin() covers the terminal and starts the sweep",
          veil.is_active() and veil._spin.state() ==
          QAbstractAnimation.State.Running)
    veil.finish()
    pump(500)  # the fade is 260ms
    check("boot-veil: finish() dissolves it and stops animating",
          not veil.is_active()
          and veil._spin.state() != QAbstractAnimation.State.Running)
    veil.begin("starting…")
    veil.dismiss()
    check("boot-veil: dismiss() drops it at once",
          not veil.is_active()
          and veil._spin.state() != QAbstractAnimation.State.Running)
    veil.deleteLater(); host.deleteLater()

    # -- the card ----------------------------------------------------------
    from app.pty_worker import HAS_CONPTY
    if not HAS_CONPTY:
        return
    from app.widgets.terminal_card import BOOT_VEIL_MAX_MS, TerminalCard

    booting = TerminalAgent(build_spec(
        AgentKind.POWERSHELL, "Boot", cwd=SCRATCH_CWD, pty=True))
    card = TerminalCard(booting)
    card.resize(640, 400); card.show(); pump(150)
    check("boot-veil: a stopped card shows the wake banner, not the loader",
          not card.boot.is_active())
    card._on_status(AgentStatus.STARTING)   # the launch autostart
    check("boot-veil: a launching card is covered while its child boots",
          card.boot.is_active())
    check("boot-veil: ...over the whole terminal, so no fragment shows through",
          card.boot.geometry() == card.terminal.rect())
    check("boot-veil: ...and it never takes the keyboard from the child",
          card.boot.focusPolicy() == Qt.FocusPolicy.NoFocus)
    # the point of the feature, in PIXELS: whatever the booting child paints
    # underneath must not reach the user. Checking a flag would have passed
    # just as happily with the veil sitting at the wrong geometry or behind
    # the terminal.
    from PySide6.QtGui import QColor

    from app.ui_theme import Palette
    card.terminal.feed("BOOT-FRAGMENT-" + "#" * 40 + "\r\n")
    pump(60)
    img = card.terminal.grab().toImage()
    ground = QColor(Palette.BG_CONSOLE).rgb()
    top_rows = [img.pixel(x, y) for y in (3, 6, 9)
                for x in range(0, min(240, img.width()), 3)]
    check("boot-veil: the child's first frames are covered in pixels, not "
          "merely hidden behind a flag",
          top_rows and all(p == ground for p in top_rows))
    booting._set_prompt_ready(True)
    pump(500)
    check("boot-veil: the prompt going live lifts it",
          not card.boot.is_active())

    # typing means the user wants the terminal, whatever the child has said
    from app.process_worker import WorkerState
    booting._set_prompt_ready(False)
    card._on_status(AgentStatus.STARTING)
    booting.worker.state = WorkerState.RUNNING   # the child is live, if quiet
    card._on_key_input("x")
    check("boot-veil: typing drops it immediately",
          not card.boot.is_active() and not card._boot_timer.isActive())

    # a stopped agent hands the screen back to the wake banner
    card._on_status(AgentStatus.STARTING)
    card._on_status(AgentStatus.EXITED_OK)
    check("boot-veil: a stopped agent drops it (the wake banner owns that)",
          not card.boot.is_active() and card.overlay.isVisible())

    # ...and a child that never reports readiness at all still gets its
    # terminal back: the veil is bounded, never a permanent cover
    card._on_status(AgentStatus.STARTING)
    check("boot-veil: the backstop timer is armed while covered",
          card._boot_timer.isActive() and 0 < card._boot_timer.interval()
          <= BOOT_VEIL_MAX_MS)
    card._dismiss_boot_veil()
    check("boot-veil: ...and firing it uncovers the terminal",
          not card.boot.is_active())
    card.detach(); booting.dispose(); pump(100)

    # -- the restored snapshot, which is painted BEFORE any child exists ---
    # main.py seeds every pty agent from screen_snapshot and only then shows
    # the window, so this frame reaches the user unless the constructor itself
    # covers it.
    from app.ui_theme import Palette as _Pal

    restored = TerminalAgent(build_spec(
        AgentKind.POWERSHELL, "Restored", cwd=SCRATCH_CWD, pty=True))
    snapshot = "RESTORED-SNAPSHOT-" + "=" * 60 + "\r\n"
    check("boot-veil: a restored snapshot seeds the agent's buffer",
          restored.seed_pty_replay(snapshot) and restored.has_pristine_seed())
    rcard = TerminalCard(restored)
    check("boot-veil: a card built over a restored snapshot is covered from "
          "its constructor, before the window ever paints",
          rcard.boot.is_active() and rcard._boot_seed)
    # before the view's resize debounce settles, on purpose: this models the
    # window's FIRST paint, which is the frame main.py used to leak. The
    # debounce is held open here rather than raced (a pump(30) under a 120ms
    # timer failed whenever the event loop stalled), and released below.
    rcard.resize(640, 400); rcard.show()
    rcard.terminal._resize_timer.setInterval(60000)   # restarts it, held
    pump(30)
    # the constructor's own _on_status(IDLE) runs the not-running branch, which
    # used to dismiss the veil unconditionally -- the wake banner may only own
    # the screen once there is something readable under it
    check("boot-veil: ...and the wake banner does not take it away",
          rcard.boot.is_active())
    rimg = rcard.terminal.grab().toImage()
    rground = QColor(_Pal.BG_CONSOLE).rgb()
    rrows = [rimg.pixel(x, y) for y in (3, 6, 9)
             for x in range(0, min(240, rimg.width()), 3)]
    check("boot-veil: ...in pixels: the mangled seed never reaches the user",
          rrows and all(p == rground for p in rrows))
    # release the debounce: the resize lands NOW, as a settled layout's does
    rcard.terminal._resize_timer.setInterval(120)
    rcard.terminal.flush_resize()
    # the settled-width projection IS the stopped card's final picture
    pump(500)  # past the 260ms fade
    check("boot-veil: the settled-width projection dissolves it",
          not rcard.boot.is_active() and not rcard._boot_seed)
    check("boot-veil: ...revealing the conversation it was holding back",
          "RESTORED-SNAPSHOT" in rcard.terminal.screen_text())
    rcard.detach(); restored.dispose(); pump(50)

    # an agent that AUTOSTARTS hands the veil straight to the booting child,
    # with no gap: drop_restored_screen clears the seed, _on_status re-raises
    auto = TerminalAgent(build_spec(
        AgentKind.POWERSHELL, "Auto", cwd=SCRATCH_CWD, pty=True))
    auto.seed_pty_replay(snapshot)
    acard = TerminalCard(auto)
    acard.resize(640, 400); acard.show(); pump(50)
    acard.drop_restored_screen()
    check("boot-veil: dropping the seed hands ownership to the child branch",
          not acard._boot_seed)
    acard._on_status(AgentStatus.STARTING)
    check("boot-veil: ...and the launching child keeps the terminal covered",
          acard.boot.is_active())
    auto._set_prompt_ready(True)
    pump(500)
    check("boot-veil: ...until its prompt goes live",
          not acard.boot.is_active())
    acard.detach(); auto.dispose(); pump(50)

    # the regression guard for the OTHER half: a retile rebuilds cards over a
    # LIVE agent's buffer, which must paint instantly and never flash a loader
    live = TerminalAgent(build_spec(
        AgentKind.POWERSHELL, "Live", cwd=SCRATCH_CWD, pty=True))
    live._on_pty_output("pty", "LIVE-CHILD-OUTPUT\r\n")   # a live conversation
    check("boot-veil: a buffer a child wrote is not a restored snapshot",
          live.pty_replay() and not live.has_pristine_seed())
    lcard = TerminalCard(live)
    lcard.resize(640, 400); lcard.show(); pump(150)
    check("boot-veil: a card rebuilt over a live buffer raises no loader",
          not lcard.boot.is_active() and not lcard._boot_seed)
    check("boot-veil: ...and paints its conversation immediately",
          "LIVE-CHILD-OUTPUT" in lcard.terminal.screen_text())
    lcard.detach(); live.dispose(); pump(50)


def test_boot_veil_lifts_for_trust_dialog():
    """A dialog Claude shows before its prompt lifts the loader at once.

    The regression: every new lane is a folder Claude has never seen, so its
    first child opens on the folder-trust dialog about 4 s after the spawn.
    The veil only lifted on the input-box footer, which comes AFTER the user
    answers that dialog, so the dialog sat hidden under "starting..." until
    the 25 s backstop. It must not count as the prompt, though: readiness
    gates task delivery, and a task typed into the dialog would be lost."""
    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import TerminalAgent

    class _StubWorker:
        state = None
        def start(self): pass
        def restart(self): pass
        def is_running(self): return False
        def dispose(self): pass

    agent = TerminalAgent(build_spec(AgentKind.CLAUDE, "Trusting",
                                     cwd=SCRATCH_CWD, pty=True))
    agent.worker = _StubWorker()
    shown, ready = [], []
    agent.dialog_before_prompt.connect(lambda: shown.append(1))
    agent.start()
    agent.prompt_ready_changed.connect(ready.append)
    agent._on_pty_output("stdout", "Claude Code is booting")
    check("trust-veil: a booting child shows no dialog yet", shown == [])
    # the classic renderer positions words with cursor moves, not spaces
    agent._on_pty_output(
        "stdout", "\x1b[1mAccessing workspace:\x1b[0m\r\n"
        "Quick\x1b[7Gsafety\x1b[14Gcheck\r\n> No, exit\r\n"
        "  Yes,\x1b[7GI\x1b[9Gtrust\x1b[15Gthis\x1b[20Gfolder\r\n"
        "Enter to confirm · Esc to cancel")
    check("trust-veil: the trust dialog is announced", shown == [1])
    check("trust-veil: ...but it is not the prompt (a task would land in "
          "the dialog)", ready == [] and not agent.prompt_ready())
    agent._on_pty_output("stdout", "Enter to confirm")
    check("trust-veil: announced once per start, not per redraw",
          shown == [1])

    agent.start()
    agent._on_pty_output("stdout", "Yes, I trust this folder")
    check("trust-veil: a new start announces its own dialog again",
          shown == [1, 1])
    agent._on_pty_output("stdout", "? for shortcuts")
    agent._on_pty_output("stdout", "Enter to confirm")
    check("trust-veil: a dialog after the prompt is live is not a boot "
          "dialog", shown == [1, 1] and agent.prompt_ready())
    from app.process_worker import WorkerState
    agent.restart()
    # restart() drops output until its new child is on the way
    agent._on_worker_state(WorkerState.STARTING)
    agent._on_pty_output("stdout", "Enter to confirm")
    check("trust-veil: a restart (a fresh conversation) watches for it too",
          shown == [1, 1, 1])
    # a resume replays the conversation before its prompt, and the old text
    # can say anything, this very sentence included
    agent.spec.resume = True
    agent.spec.session_id = ""     # nothing to verify on disk
    agent._verify_resume_target = False
    agent.start()
    agent._on_pty_output("stdout", "click Yes, I trust this folder, then "
                         "Enter to confirm")
    check("trust-veil: a resume's replayed text never lifts the veil",
          shown == [1, 1, 1])
    # a burst whose dialog the 600-char tail missed is caught once the
    # child goes quiet, from the longer screen tail, as readiness is
    agent.spec.resume = False
    agent.start()
    agent._screen_tail = ("Yes, I trust this folder  Enter to confirm "
                          + "x" * 1000)
    agent._on_idle_timeout()
    check("trust-veil: the idle recheck finds a dialog the burst missed",
          shown == [1, 1, 1, 1] and not agent.prompt_ready())
    agent.dispose()

    from app.pty_worker import HAS_CONPTY
    if not HAS_CONPTY:
        return
    from PySide6.QtWidgets import QApplication

    from app.terminal_agent import AgentStatus
    from app.widgets.terminal_card import TerminalCard
    QApplication.instance() or QApplication([])

    booting = TerminalAgent(build_spec(AgentKind.CLAUDE, "Boot",
                                       cwd=SCRATCH_CWD, pty=True))
    card = TerminalCard(booting)
    card.resize(640, 400); card.show(); pump(150)
    booting.status = AgentStatus.STARTING   # as the worker's start sets it
    card._on_status(AgentStatus.STARTING)
    check("trust-veil: the launching card is covered",
          card.boot.is_active())
    booting.dialog_before_prompt.emit()
    pump(500)   # the fade is 260ms
    check("trust-veil: a dialog before the prompt uncovers the card",
          not card.boot.is_active() and not card._boot_timer.isActive())
    # the regression the integration review caught: every activity change
    # reran _on_status, which saw a live child without a prompt and covered
    # the dialog again 2 s later, until the 25 s backstop
    booting.status = AgentStatus.RUNNING
    card._on_status(AgentStatus.RUNNING)
    card._on_activity(True)
    card._on_activity(False)
    check("trust-veil: an activity change leaves the dialog uncovered",
          not card.boot.is_active() and not card._boot_timer.isActive())
    booting.status = AgentStatus.IDLE
    card._on_status(AgentStatus.IDLE)
    booting.status = AgentStatus.STARTING
    card._on_status(AgentStatus.STARTING)
    check("trust-veil: the next child boots under the veil again",
          card.boot.is_active())
    card.detach(); booting.dispose(); pump(50)


def test_autostart_skips_discarded_replay():
    """The launch autostart drops each starting card's restored screen BEFORE
    settle_layout, so the flush there projects nothing it would wipe a moment
    later. Dropped after it, every autostarting card paid a full replay of
    its snapshot through pyte (0.4 to 0.6 s for a large one) under the boot
    veil, for nothing. The sizes still settle before any spawn, and a card
    left stopped still projects its snapshot, once: settle_layout holds the
    overdue settle backstops, which used to project it at its constructor's
    width first."""
    import pathlib
    import time

    from PySide6.QtWidgets import QApplication

    from app import screen_snapshot
    from app.process_worker import WorkerState
    from app.pty_worker import HAS_CONPTY
    from app.session_store import SessionStore
    from app.widgets import terminal_card as tc
    from main import create_main_window

    if not HAS_CONPTY:
        return
    QApplication.instance() or QApplication([])

    home = pathlib.Path(tempfile.mkdtemp(prefix="aihive-autostart-"))
    store = SessionStore(path=home / "session.json")
    # far past REPLAY_SEED_CAP, so a full projection can't pass for the seed
    body = "".join(f"old line {i} " + "o" * 40 + "\r\n" for i in range(1500))
    names = {"w1": [("Run A", True), ("Run B", True), ("Stopped", False)],
             "w2": [("Hidden A", True), ("Hidden B", True)]}
    workspaces = {}
    for ws_id, agents in names.items():
        terms = []
        for name, running in agents:
            sid = "autostart-" + name.replace(" ", "-").lower()
            screen_snapshot.save(str(home), str(home), sid,
                                 f"HEAD-{sid}\r\n" + body + f"TAIL-{sid}\r\n")
            terms.append(_saved_agent("powershell", name, home,
                                      running=running, session_id=sid))
        workspaces[ws_id] = terms
    store.save(_saved_session(home, workspaces))

    full = {}
    real_replay = tc.TerminalCard._replay_with_marks

    def counting(self, replay, cap=None, recover=True):
        if cap is None or cap > tc.REPLAY_SEED_CAP:
            full[self.agent.spec.name] = full.get(self.agent.spec.name, 0) + 1
        return real_replay(self, replay, cap=cap, recover=recover)

    spawned = {}

    def stub_start(agent):
        worker = agent.worker

        def start():
            # what PtyWorker.start reports, without a child
            spawned[agent.spec.name] = (worker.rows, worker.cols)
            worker._set_state(WorkerState.STARTING)
        return start

    tc.TerminalCard._replay_with_marks = counting
    try:
        win = create_main_window(store)
        # a real window build outlasts the settle backstop (1.6 s for one
        # user), so every backstop is overdue by the time autostart pumps
        time.sleep(tc.REPLAY_SETTLE_MS / 1000 + 0.15)
        agents = {a.spec.name: a for a in win.manager.all_agents()}
        for agent in agents.values():
            agent.worker.start = stub_start(agent)
        card_of = {}
        for page in win._pages.values():
            for card in page.cards:
                card_of[card.agent.spec.name] = card
        check("autostart-replay: precondition - every agent is seeded",
              all(a.has_pristine_seed() for a in agents.values()))
        # main()'s order: show(), then autostart, no turn of the loop between
        win.show(); win.autostart_active_workspace()
        starters = [n for n, a in agents.items() if a.autostart_on_restore]
        check("autostart-replay: precondition - four agents autostart",
              sorted(starters) == ["Hidden A", "Hidden B", "Run A", "Run B"],
              starters)
        check("autostart-replay: the active workspace spawns at once",
              sorted(spawned) == ["Run A", "Run B"], sorted(spawned))
        check("autostart-replay: ...and the hidden one's agents queue",
              agents["Hidden A"].start_queued()
              and agents["Hidden B"].start_queued())
        deadline = time.monotonic() + 5
        while len(spawned) < len(starters) and time.monotonic() < deadline:
            pump(50)
        check("autostart-replay: every autostarting agent was spawned",
              sorted(spawned) == sorted(starters), sorted(spawned))
        check("autostart-replay: no full projection for a card that starts",
              not any(full.get(n) for n in starters), full)
        check("autostart-replay: the boot veil is up on every starting card",
              all(card_of[n].boot.is_active() for n in starters),
              {n: card_of[n].boot.is_active() for n in starters})
        sizes = {n: (card_of[n].terminal.screen.lines,
                     card_of[n].terminal.screen.columns) for n in starters}
        check("autostart-replay: each spawn got its card's settled size, "
              "hidden workspace included",
              all(spawned[n] == sizes[n] for n in starters),
              (spawned, sizes))
        pump(tc.REPLAY_SETTLE_MS + 300)   # past every settle backstop
        check("autostart-replay: ...and no backstop timer projects one later",
              not any(full.get(n) for n in starters), full)
        check("autostart-replay: ...nor did a later pass change those sizes",
              all(spawned[n] == (card_of[n].terminal.screen.lines,
                                 card_of[n].terminal.screen.columns)
                  for n in starters))
        check("autostart-replay: the stopped card projects its snapshot once",
              full.get("Stopped") == 1, full)
        stopped = card_of["Stopped"].terminal.screen_text()
        check("autostart-replay: ...and shows it",
              "TAIL-autostart-stopped" in stopped, stopped[-200:])
        check("autostart-replay: ...and it was never started",
              "Stopped" not in spawned)
        for agent in agents.values():
            agent.worker._set_state(WorkerState.IDLE)
        win.close(); pump(300)

        # the backstop exists for a card whose size never changes, so no
        # sizeChanged ever projects it: a held one must still project
        from app.process_worker import AgentKind, build_spec
        from app.terminal_agent import TerminalAgent
        quiet = TerminalAgent(build_spec(
            AgentKind.POWERSHELL, "Quiet", cwd=str(home), pty=True))
        quiet.seed_pty_replay("HEAD-quiet\r\n" + body)
        qcard = tc.TerminalCard(quiet)
        check("autostart-replay: holding an armed backstop stops it",
              qcard.hold_settle_backstop()
              and not qcard._settle_timer.isActive())
        check("autostart-replay: ...and a second hold owes nothing",
              not qcard.hold_settle_backstop())
        qcard.release_settle_backstop()
        check("autostart-replay: releasing it projects a card no resize did",
              qcard._pending_replay == "" and full.get("Quiet") == 1, full)
        qcard.release_settle_backstop()
        check("autostart-replay: ...once", full.get("Quiet") == 1, full)
        qcard.detach(); quiet.dispose(); pump(50)
    finally:
        tc.TerminalCard._replay_with_marks = real_replay
        shutil.rmtree(home, ignore_errors=True)


def test_autostart_skips_agents_closed_during_settle():
    """The launch autostart picks its agents, then settle_layout pumps the
    event loop before any of them starts. A close that lands in those pumps
    disposes its agent, and starting it anyway spawned a child that no card
    and no workspace owned. Only agents still in their workspace start."""
    import pathlib

    from PySide6.QtWidgets import QApplication

    from app.process_worker import WorkerState
    from app.pty_worker import HAS_CONPTY
    from app.session_store import SessionStore
    from main import create_main_window

    if not HAS_CONPTY:
        return
    QApplication.instance() or QApplication([])

    home = pathlib.Path(tempfile.mkdtemp(prefix="aihive-autostart-close-"))
    store = SessionStore(path=home / "session.json")
    store.save(_saved_session(home, {
        "w1": [_saved_agent("powershell", n, home, running=True)
               for n in ("Keep", "Closed")],
        "w2": [_saved_agent("powershell", "Gone", home, running=True)]}))

    spawned = []

    def stub_start(agent):
        def start():
            spawned.append(agent.spec.name)
            agent.worker._set_state(WorkerState.STARTING)
        return start

    try:
        win = create_main_window(store)
        agents = {a.spec.name: a for a in win.manager.all_agents()}
        for agent in agents.values():
            agent.worker.start = stub_start(agent)
        check("autostart-close: precondition - three agents autostart",
              all(a.autostart_on_restore for a in agents.values()),
              sorted(agents))
        real_settle = win.settle_layout

        def settle_with_closes():
            # what a queued card close and workspace delete do when they
            # run inside settle_layout's pumps
            win.manager.remove_terminal("w1", agents["Closed"].id)
            win.manager.remove_workspace("w2")
            real_settle()

        win.settle_layout = settle_with_closes
        error = None
        try:
            win.show(); win.autostart_active_workspace()
        except RuntimeError as exc:     # a start on a deleted agent
            error = exc
        check("autostart-close: the launch survives the closes", error is None,
              error)
        check("autostart-close: only the agent still in its workspace starts",
              spawned == ["Keep"], spawned)
        agents["Keep"].worker._set_state(WorkerState.IDLE)
        win.close(); pump(300)
    finally:
        shutil.rmtree(home, ignore_errors=True)


def test_launch_starts_active_workspace_first():
    """The launch restore starts the active workspace's agents and queues the
    rest. Starting every workspace at once put 14 CLI boots and their resumed
    conversations on the machine and the GUI thread together, and the two
    agents the user was looking at loaded behind all of them. The queue waits
    for the visible agents' prompts, then keeps LAUNCH_BOOT_LIMIT booting at
    once. Opening a workspace, or a keystroke on a queued card, starts it
    now, and a queued agent still saves as running."""
    import pathlib
    import time

    from PySide6.QtWidgets import QApplication

    from app.process_worker import WorkerState
    from app.pty_worker import HAS_CONPTY
    from app.session_store import SessionStore
    from app.widgets import main_window as mw
    from main import create_main_window

    if not HAS_CONPTY:
        return
    QApplication.instance() or QApplication([])

    def wait_for(pred, timeout_s=5.0):
        deadline = time.monotonic() + timeout_s
        while not pred() and time.monotonic() < deadline:
            pump(25)
        return pred()

    home = pathlib.Path(tempfile.mkdtemp(prefix="aihive-launch-queue-"))
    store = SessionStore(path=home / "session.json")
    layout = {"w1": ["Front"], "w2": ["Back A", "Back B", "Back C"],
              "w3": ["Other"], "w4": ["Woken"], "w5": ["Late"]}
    store.save(_saved_session(home, {
        ws_id: [_saved_agent("claude", n, home, running=True) for n in names]
        for ws_id, names in layout.items()}))

    spawned = []

    def stub_start(agent):
        def start():
            spawned.append(agent.spec.name)
            agent.worker._set_state(WorkerState.STARTING)
        return start

    real_cap = mw.LAUNCH_BOOT_MAX_S
    win = None
    try:
        win = create_main_window(store)
        agents = {a.spec.name: a for a in win.manager.all_agents()}
        for agent in agents.values():
            agent.worker.start = stub_start(agent)
        cards = {c.agent.spec.name: c for page in win._pages.values()
                 for c in page.cards}
        win.show(); win.autostart_active_workspace()
        check("launch-queue: only the active workspace starts at launch",
              spawned == ["Front"], spawned)
        queued = [n for n, a in agents.items() if a.start_queued()]
        check("launch-queue: every other running agent is queued",
              sorted(queued) == ["Back A", "Back B", "Back C", "Late",
                                 "Other", "Woken"], queued)
        check("launch-queue: a queued card shows the loader, not the "
              "stopped banner",
              cards["Back A"].boot.is_active()
              and not cards["Back A"].overlay.isVisible())
        saved = {t["name"]: t["running"]
                 for ws in win.manager.to_session_dict()["workspaces"]
                 for t in ws["terminals"]}
        check("launch-queue: a queued agent still saves as running",
              saved.get("Back C") is True, saved)

        pump(mw.LAUNCH_QUEUE_TICK_MS * 4)
        check("launch-queue: nothing else starts while Front boots",
              spawned == ["Front"], spawned)

        agents["Front"]._became_prompt_ready()
        check("launch-queue: Front's prompt lets the queue go",
              wait_for(lambda: len(spawned) == 3), spawned)
        check("launch-queue: ...in order, one per tick",
              spawned == ["Front", "Back A", "Back B"], spawned)
        pump(mw.LAUNCH_QUEUE_TICK_MS * 3)
        check("launch-queue: ...and no more than LAUNCH_BOOT_LIMIT boot "
              "at once", len(spawned) == 1 + mw.LAUNCH_BOOT_LIMIT, spawned)

        win.manager.set_active("w3")
        check("launch-queue: opening a workspace starts its queued agents "
              "at once", spawned[-1] == "Other", spawned)

        cards["Woken"]._on_key_input("x")
        check("launch-queue: a keystroke on a queued card starts it",
              spawned[-1] == "Woken" and not agents["Woken"].start_queued(),
              spawned)
        check("launch-queue: ...and the queue counts that boot as its own",
              wait_for(lambda: any(a is agents["Woken"]
                                   for a, _w, _s in win._launch_boots)))

        # Other is in the active workspace now, so the queue waits on it
        # even with room under the limit
        agents["Back A"]._became_prompt_ready()
        agents["Back B"]._became_prompt_ready()
        pump(mw.LAUNCH_QUEUE_TICK_MS * 3)
        check("launch-queue: the newly opened workspace's boot holds the "
              "queue", "Back C" not in spawned, spawned)

        # opened while a window resize is still reaching the pages: the page
        # has its old size, so its agents wait for the layout, then go first
        win.stack.layout_pending = lambda: True
        win.manager.set_active("w5")
        pump(mw.LAUNCH_QUEUE_TICK_MS * 3)
        check("launch-queue: a workspace opened mid-resize waits for the "
              "layout", "Late" not in spawned, spawned)
        del win.stack.layout_pending
        check("launch-queue: ...and starts once it settles, past the limit",
              wait_for(lambda: "Late" in spawned)
              and "Back C" not in spawned, spawned)

        # a boot that never shows a prompt (a trust dialog, a plain shell)
        # stops holding the queue
        mw.LAUNCH_BOOT_MAX_S = 0.2
        check("launch-queue: a boot with no prompt stops counting",
              wait_for(lambda: "Back C" in spawned), spawned)
        check("launch-queue: each agent started exactly once",
              sorted(spawned) == sorted(agents), spawned)
        check("launch-queue: the drained queue stops its timer",
              wait_for(lambda: not win._launch_timer.isActive()))
    finally:
        mw.LAUNCH_BOOT_MAX_S = real_cap
        if win is not None:
            for agent in win.manager.all_agents():
                agent.worker._set_state(WorkerState.IDLE)
            win.close(); pump(300)
        shutil.rmtree(home, ignore_errors=True)


def test_launch_queue_edges():
    """The launch queue's less common paths. A workspace opened inside settle_layout's pumps starts at once. A queued
    agent whose lane cannot be restored shows the stopped banner, and its
    reason once. Opening a workspace counts a boot a keystroke already
    started. A start that raises ends its card's loader and strands nobody
    else. A closed agent's boot stops holding the queue."""
    import pathlib
    import time

    from PySide6.QtWidgets import QApplication

    from app.process_worker import WorkerState
    from app.pty_worker import HAS_CONPTY
    from app.session_store import SessionStore
    from main import create_main_window

    if not HAS_CONPTY:
        return
    QApplication.instance() or QApplication([])

    def wait_for(pred, timeout_s=5.0):
        deadline = time.monotonic() + timeout_s
        while not pred() and time.monotonic() < deadline:
            pump(25)
        return pred()

    home = pathlib.Path(tempfile.mkdtemp(prefix="aihive-launch-edges-"))
    store = SessionStore(path=home / "session.json")
    layout = {"w1": ["Front"], "w2": ["Raise A", "Raise B"],
              "w3": ["Closed"], "w4": ["Early"], "w5": ["Lane"],
              "w6": ["Switched"], "w7": ["After"]}
    store.save(_saved_session(home, {
        ws_id: [_saved_agent("claude", n, home, running=True) for n in names]
        for ws_id, names in layout.items()}))

    spawned = []

    def stub_start(agent):
        def start():
            spawned.append(agent.spec.name)
            agent.worker._set_state(WorkerState.STARTING)
        return start

    def raising_start():
        raise RuntimeError("spawn failed")

    win = None
    try:
        win = create_main_window(store)
        agents = {a.spec.name: a for a in win.manager.all_agents()}
        for agent in agents.values():
            agent.worker.start = stub_start(agent)
        agents["Raise A"].worker.start = raising_start
        # a real close kills on its own time: the worker keeps reading as
        # running for a while after it
        agents["Closed"].worker.dispose = lambda: None
        cards = {c.agent.spec.name: c for page in win._pages.values()
                 for c in page.cards}

        # a click or a close inside settle_layout's pumps opens w6 before
        # its agent is in the queue
        real_settle = win.settle_layout

        def settle():
            win.manager.set_active("w6")
            real_settle()
        win.settle_layout = settle
        win.show(); win.autostart_active_workspace()
        del win.settle_layout
        check("launch-edges: a workspace opened while the launch settles "
              "starts at once", spawned == ["Front", "Switched"], spawned)

        lane = agents["Lane"]
        notices = []
        real_notice = lane.notice
        lane.notice = lambda text: (notices.append(text), real_notice(text))
        win._finish_lane_repair(
            "w5", lane.id, lane.spec.uid, "Lane",
            {"root": str(home / "lane"), "branch": "hive/lane"}, False, None,
            RuntimeError("the folder is gone"))
        check("launch-edges: a queued agent whose lane is lost shows the "
              "stopped banner", not lane.start_coming()
              and not lane.start_queued())

        cards["Early"]._on_key_input("x")
        win.manager.set_active("w4")
        check("launch-edges: opening a workspace counts a boot a keystroke "
              "started", any(a is agents["Early"]
                             for a, _w, _s in win._launch_boots),
              win._launch_boots)

        try:
            win._start_queued_in("w2")
            raised = False
        except RuntimeError:
            raised = True
        check("launch-edges: precondition - the first start raised", raised)
        check("launch-edges: a start that raises ends its card's loader",
              not agents["Raise A"].start_coming())
        check("launch-edges: ...and leaves the workspace's others queued",
              agents["Raise B"].start_queued()
              and any(a is agents["Raise B"] for _w, a in win._launch_queue))

        win.manager.set_active("w3")
        check("launch-edges: precondition - Closed boots in the open "
              "workspace", "Closed" in spawned, spawned)
        win.manager.remove_terminal("w3", agents["Closed"].id)
        for name in ("Front", "Switched", "Early"):
            agents[name]._became_prompt_ready()
        # LAUNCH_BOOT_MAX_S is 8 s, so a stale boot would hold this long past
        # the wait
        check("launch-edges: a closed agent's boot stops holding the queue",
              wait_for(lambda: "After" in spawned, 2.0), spawned)
        check("launch-edges: the agent behind the raise still started",
              "Raise B" in spawned, spawned)
        check("launch-edges: the lost lane's reason shows once",
              sum("could not be restored" in n for n in notices) == 1,
              notices)
    finally:
        if win is not None:
            for agent in win.manager.all_agents():
                agent.worker._set_state(WorkerState.IDLE)
            win.close(); pump(300)
        shutil.rmtree(home, ignore_errors=True)


def test_restart_veil():
    """Restart covers the card from the click, not from STARTING.

    The regression: Restart on a running agent left the old frame frozen on
    screen for seconds while the worker killed the child (STOPPING), so
    nothing said the click had landed. The veil now goes up on the click,
    says "restarting", and stays through STOPPING, the exit and IDLE until
    the new child's prompt is live. A restart that never gets a new child
    hands the card back to the wake banner instead of covering it."""
    from PySide6.QtWidgets import QApplication

    from app.process_worker import AgentKind, build_spec
    from app.pty_worker import HAS_CONPTY
    from app.terminal_agent import AgentStatus, TerminalAgent
    QApplication.instance() or QApplication([])
    if not HAS_CONPTY:
        return
    from app.widgets.terminal_card import TerminalCard

    agent = TerminalAgent(build_spec(
        AgentKind.POWERSHELL, "Restart", cwd=SCRATCH_CWD, pty=True))
    card = TerminalCard(agent)
    card.resize(640, 400); card.show(); pump(100)

    def to(status):
        agent.status = status
        card._on_status(status)

    # stub the worker side: a running child is killed first (STOPPING)
    agent.status = AgentStatus.RUNNING
    agent.restart = lambda: to(AgentStatus.STOPPING)
    card.btn_restart.click()
    check("restart-veil: the click covers the card while the old child dies",
          card.boot.is_active() and card._restarting
          and card.boot._caption == "restarting…")
    to(AgentStatus.EXITED_OK)   # PtyWorker._on_exit: DEAD, IDLE, start()
    to(AgentStatus.IDLE)
    to(AgentStatus.STARTING)
    pump(30)                    # past the queued _settle_restart
    check("restart-veil: the exit and IDLE on the way do not drop it, "
          "and no wake banner flashes",
          card.boot.is_active() and not card.overlay.isVisible())
    check("restart-veil: ...and it still says restarting once the new child "
          "boots", card.boot._caption == "restarting…")
    agent._set_prompt_ready(True)
    pump(500)                   # the fade is 260ms
    check("restart-veil: the new prompt lifts it and clears the flag",
          not card.boot.is_active() and not card._restarting)

    # a restart whose new child never comes: the stopped card gets its
    # wake banner back rather than a loader that spins for 25 seconds
    agent._set_prompt_ready(False)
    to(AgentStatus.RUNNING)
    agent.restart = lambda: to(AgentStatus.STOPPING)
    card.btn_restart.click()
    to(AgentStatus.EXITED_ERR)
    pump(30)
    check("restart-veil: a restart that ends stopped drops the veil and "
          "shows the wake banner",
          not card.boot.is_active() and not card._restarting
          and card.overlay.isVisible())

    # a held restart (the start is on hold) changes nothing: no veil
    agent.restart = lambda: None
    card.btn_restart.click()
    check("restart-veil: a restart that does nothing raises no veil",
          not card.boot.is_active() and not card._restarting)
    card.detach(); agent.dispose(); pump(50)


def test_held_start_veil():
    """A new laned agent waits for its git worktree before its child starts.

    The regression: the card was built stopped and the wake banner ("terminal
    not running, press any key to start") sat on it for the second or so the
    worktree took, which read as an error. A start that is held but coming
    shows the boot loader for the whole wait. A hold that stays (a lane that
    could not be restored) still shows the banner."""
    from PySide6.QtWidgets import QApplication

    from app.process_worker import AgentKind, build_spec
    from app.pty_worker import HAS_CONPTY
    from app.terminal_agent import AgentStatus, TerminalAgent
    QApplication.instance() or QApplication([])
    if not HAS_CONPTY:
        return
    from app.widgets.terminal_card import TerminalCard

    agent = TerminalAgent(build_spec(
        AgentKind.POWERSHELL, "Held", cwd=SCRATCH_CWD, pty=True))
    card = TerminalCard(agent)
    card.resize(640, 400); card.show(); pump(100)
    check("held-start: a plain stopped card shows the wake banner",
          card.overlay.isVisible() and not card.boot.is_active())

    agent.hold_start("[creating this agent's lane...]", coming=True)
    check("held-start: a start that is coming shows the loader, not the "
          "banner", card.boot.is_active() and not card.overlay.isVisible()
          and card.boot._caption == "starting…")
    pump(60)
    check("held-start: ...and a repaint does not bring the banner back",
          card.boot.is_active() and not card.overlay.isVisible())

    def fake_start():
        agent.status = AgentStatus.STARTING
        card._on_status(AgentStatus.STARTING)
    agent.start = fake_start
    agent.release_start(run=True)
    check("held-start: the release hands the loader to the booting child "
          "with no banner between",
          card.boot.is_active() and not card.overlay.isVisible()
          and not agent.start_coming())

    # a hold that stays: the lane could not be restored, so no child comes
    agent.status = AgentStatus.IDLE
    card._on_status(AgentStatus.IDLE)
    agent.hold_start("[lane could not be restored]", coming=True)
    agent.hold_start("[lane could not be restored]")
    check("held-start: a hold that stays gives the card its banner back",
          not card.boot.is_active() and card.overlay.isVisible())
    agent.release_start()

    # Restart in own lane: the stopped child left prompt_ready set
    agent._prompt_ready = True
    agent.hold_start("[creating this agent's lane...]", coming=True)
    check("held-start: a stale prompt_ready from the stopped child does not "
          "keep the loader down",
          card.boot.is_active() and not card.overlay.isVisible())
    check("held-start: the wait has no veil timeout (a slow worktree never "
          "leaves a blank card)", not card._boot_timer.isActive())
    restarts = []
    agent.restart = lambda: restarts.append(1)
    card._on_restart_clicked()
    check("held-start: a Restart click during the wait is not a restart",
          restarts and not card._restarting)

    def broken_start():
        raise RuntimeError("spawn failed")
    agent.start = broken_start
    try:
        agent.release_start(run=True)
    except RuntimeError:
        pass
    check("held-start: a start that raises still ends the wait",
          not agent.start_coming() and card.overlay.isVisible()
          and not card.boot.is_active())
    card.detach(); agent.dispose(); pump(50)


def test_resume_fallback():
    """A resume launch that dies before the interactive prompt comes up
    (Claude prints 'No conversation found' and exits) relaunches once, fresh,
    so the card is never left black. A resume that reached its prompt, or
    one the user stopped, is not relaunched. A resumed card once opened
    all black and took no input."""
    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import AgentStatus, TerminalAgent

    spec = build_spec(AgentKind.CLAUDE, "Resumed", cwd=SCRATCH_CWD,
                      pty=True)
    spec.resume = True
    agent = TerminalAgent(spec)

    calls = {"start": 0}

    class _StubWorker:
        def start(self): calls["start"] += 1
        def is_running(self): return False
        def dispose(self): pass
    agent.worker = _StubWorker()

    agent.start()  # models the restore launch (--continue)
    check("resume-fallback: initial launch invoked", calls["start"] == 1)
    check("resume-fallback: one-shot resume flag cleared", spec.resume is False)

    # the process exits fast, before the TUI prompt (no ESC[?2004h seen)
    agent._prompt_ready = False
    agent.status = AgentStatus.RUNNING     # a natural exit, not a user Stop
    agent._on_finished(1, False)
    check("resume-fallback: relaunched fresh after fast fail", calls["start"] == 2)

    # a second death must NOT loop forever
    agent._on_finished(1, False)
    check("resume-fallback: no infinite relaunch loop", calls["start"] == 2)

    # a resume that DID reach the prompt, then exits, must NOT relaunch
    spec2 = build_spec(AgentKind.CLAUDE, "Coder", cwd=SCRATCH_CWD, pty=True)
    spec2.resume = True
    a2 = TerminalAgent(spec2)
    c2 = {"start": 0}
    a2.worker = type("W", (), {"start": lambda s: c2.__setitem__("start", c2["start"] + 1),
                               "is_running": lambda s: False, "dispose": lambda s: None})()
    a2.start()
    a2._prompt_ready = True               # the interactive UI came up fine
    a2.status = AgentStatus.RUNNING
    a2._on_finished(0, False)
    check("resume-fallback: healthy session not relaunched on exit", c2["start"] == 1)

    # a user Stop (STOPPING) of a not-yet-ready resume must NOT relaunch either
    spec3 = build_spec(AgentKind.CLAUDE, "Stopped", cwd=SCRATCH_CWD, pty=True)
    spec3.resume = True
    a3 = TerminalAgent(spec3)
    c3 = {"start": 0}
    a3.worker = type("W", (), {"start": lambda s: c3.__setitem__("start", c3["start"] + 1),
                               "is_running": lambda s: False, "dispose": lambda s: None})()
    a3.start()
    a3._prompt_ready = False
    a3.status = AgentStatus.STOPPING      # user asked it to stop
    a3._on_finished(0, False)
    check("resume-fallback: user-stopped resume not relaunched", c3["start"] == 1)


def test_requested_stop_is_not_an_error():
    """A stop AI Hive asked for (sleep to free memory, Stop, Restart) ends
    in the stop's grace kill, exit code 1. It recorded EXITED_ERR, so every
    agent put to sleep turned its workspace badge red with nothing wrong."""
    from PySide6.QtWidgets import QApplication

    from app.process_worker import WorkerState
    from app.terminal_agent import AgentStatus
    from app.widgets.sidebar import ws_state
    from app.workspace_manager import WorkspaceManager

    QApplication.instance() or QApplication([])
    mgr = WorkspaceManager()
    ws = mgr.create_workspace("Stops", SCRATCH_CWD)
    agent, calls, live = _sleepy_claude(mgr, ws.id, "Sleeper", SCRATCH_CWD)

    # the real worker's order: STOPPING on stop(), DEAD, then finished(1)
    agent.put_to_sleep()
    agent._on_worker_state(WorkerState.STOPPING)
    live["on"] = False
    agent._on_worker_state(WorkerState.DEAD)
    agent._on_finished(1, False)
    stats = mgr.workspace_stats(ws.id)
    check("requested-stop: a sleep's kill exit is not an error",
          calls == ["stop"] and agent.status is AgentStatus.EXITED_OK
          and stats["error"] == 0, (calls, agent.status, stats))
    check("requested-stop: a workspace whose agents all sleep reads grey",
          stats["asleep"] == 1 and ws_state(stats) == "stopped", stats)
    # waking restarts the child: the badge follows the live process
    agent._wake()
    live["on"] = True
    agent._on_worker_state(WorkerState.RUNNING)
    stats = mgr.workspace_stats(ws.id)
    check("requested-stop: ...and green once one is awake again",
          stats["asleep"] == 0 and ws_state(stats) == "idle", stats)

    # a hand Stop: no sleeper left, but no running child either, so grey
    # (keying grey on the sleepers alone left this row green)
    agent.stop()
    agent._on_worker_state(WorkerState.STOPPING)
    live["on"] = False
    agent._on_worker_state(WorkerState.DEAD)
    agent._on_finished(1, False)
    stats = mgr.workspace_stats(ws.id)
    check("requested-stop: a hand-stopped workspace reads grey, not green",
          agent.status is AgentStatus.EXITED_OK and stats["asleep"] == 0
          and ws_state(stats) == "stopped", (agent.status, stats))

    # a pipe worker's kill reports a crash exit; a stop asked for it
    live["on"] = True
    agent._set_status(AgentStatus.RUNNING)
    agent._on_worker_state(WorkerState.STOPPING)
    live["on"] = False
    agent._on_finished(1, True)
    check("requested-stop: a killed pipe child after Stop is not a crash",
          agent.status is AgentStatus.EXITED_OK, agent.status)

    # an exit nobody asked for still reads as the error it is
    live["on"] = True
    agent._set_status(AgentStatus.RUNNING)
    live["on"] = False
    agent._on_finished(1, False)
    stats = mgr.workspace_stats(ws.id)
    check("requested-stop: an unrequested error exit still turns the "
          "badge red", agent.status is AgentStatus.EXITED_ERR
          and stats["error"] == 1 and ws_state(stats) == "error",
          (agent.status, stats))
    agent._set_status(AgentStatus.RUNNING)
    agent._on_finished(0, True)
    check("requested-stop: an unrequested crash is still a crash",
          agent.status is AgentStatus.CRASHED, agent.status)


def test_agent_kind_is_always_an_enum():
    """`build_spec` coerces `kind` to the enum, so an agent can always be
    serialized. QComboBox.currentData() hands a str-mixin enum back as a
    plain str, and `AgentSpec.to_dict` then failed on every save: the agent
    degraded to a record that lost its model, effort, permission mode, role
    and task on the next restore. One session logged 832 SAVE-DEGRADE
    lines."""
    from PySide6.QtWidgets import QApplication, QComboBox
    from app.process_worker import AgentKind, build_spec

    app = QApplication.instance() or QApplication([])

    combo = QComboBox()
    combo.addItem("Claude Code", AgentKind.CLAUDE)
    from_qt = combo.currentData()      # what the New Agent dialog hands over

    spec = build_spec(from_qt, "Agent 1", cwd=SCRATCH_CWD)
    check("agent-kind: build_spec coerces a combo's kind back to the enum",
          spec.kind is AgentKind.CLAUDE)
    check("agent-kind: ...and a plain str too",
          build_spec("claude", "Agent 2", cwd=SCRATCH_CWD).kind
          is AgentKind.CLAUDE)
    check("agent-kind: so the agent serializes instead of degrading",
          spec.to_dict()["kind"] == "claude")
    check("agent-kind: an enum in still comes out unchanged",
          build_spec(AgentKind.CMD, "S", cwd=SCRATCH_CWD).kind is AgentKind.CMD)


def test_combo_boxes_drop_down():
    """Every combo uses a plain dropdown list, not Fusion's overlay popup.

    With the overlay style the list is placed so the current item sits over
    the box, which put long lists above the combo ("dropdowns going up")."""
    from PySide6.QtWidgets import (QApplication, QComboBox, QStyle,
                                   QStyleOptionComboBox)
    from app import ui_theme

    app = QApplication.instance() or QApplication([])
    old = app.styleSheet()
    try:
        app.setStyleSheet(ui_theme.build_qss())
        combo = QComboBox()
        combo.addItems(["a", "b", "c"])
        opt = QStyleOptionComboBox()
        combo.initStyleOption(opt)
        hint = combo.style().styleHint(
            QStyle.StyleHint.SH_ComboBox_Popup, opt, combo)
        check("combo: popup is a dropdown list, not an overlay", hint == 0)
    finally:
        app.setStyleSheet(old)


def test_gemini_session_pinning():
    """Gemini (agy) agents pin their conversation like Claude ones: a pinned
    id resumes with --conversation <id>, only an unpinned one falls back to
    --continue. Also the model/effort, permission-mode and title parsers the
    card header reads."""
    import json as _json
    from app import providers, transcripts
    from app.process_worker import AgentKind, build_spec
    from app.workspace_manager import WorkspaceManager

    sid = "da3a8077-8c47-4e46-92a4-f40637e999ad"
    spec = build_spec(AgentKind.GEMINI, "G", cwd=SCRATCH_CWD,
                      model="Gemini 3.6 Flash (High)")
    spec.session_id, spec.resume = sid, True
    args = spec.effective_args()
    check("gemini-pin: a pinned agent resumes with --conversation <id>",
          "--conversation" in args
          and args[args.index("--conversation") + 1] == sid
          and "--continue" not in args, args)
    spec.session_id = ""
    args = spec.effective_args()
    check("gemini-pin: an unpinned agent falls back to --continue",
          "--continue" in args and "--conversation" not in args, args)

    cases = [("Gemini 3.8 Flash (High)", ("Gemini 3.8 Flash", "high")),
             ("gemini-3.8-flash-medium", ("Gemini 3.8 Flash", "medium")),
             ("Claude Sonnet 4.6 (Thinking)", ("Claude Sonnet 4.6", "thinking"))]
    for raw, want in cases:
        got = transcripts.parse_gemini_model_effort(raw)
        check(f"gemini-pin: {raw} parses to {want}", tuple(got) == want, got)
    check("gemini-pin: a control variant keeps its family",
          transcripts.parse_gemini_model_effort(
              "gemini-3.7-flash-control")[0] == "Gemini 3.7 Flash")

    low = build_spec(AgentKind.GEMINI, "L", cwd=SCRATCH_CWD,
                     model="Gemini 3.8 Flash (Low)")
    check("gemini-pin: build_spec reads the effort out of the model label "
          "and passes the label as ONE argv entry",
          low.effort == "low" and low.args == ["--model",
                                               "Gemini 3.8 Flash (Low)"],
          (low.effort, low.args))

    check("gemini-pin: permission modes display as the card's words",
          [providers.gemini_permission_mode_display(m)
           for m in ("accept-edits", "always-proceed", "plan", "")]
          == ["auto", "bypass", "plan", "manual"])

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-gemtitle-"))
    db = tmp / "conversations.json"
    db.write_text(_json.dumps({"conversations": {
        "s1": {"summary": {"ID": "s1", "Title": "Custom Title",
                           "Preview": "Preview Text"}},
        "s2": {"summary": {"ID": "s2", "Title": "",
                           "Preview": "Preview Fallback"}}}}),
        encoding="utf-8")
    check("gemini-pin: the title is the conversation's Title",
          transcripts._read_gemini_ai_title(str(db), "s1") == "Custom Title")
    check("gemini-pin: ...falling back to its Preview when untitled",
          transcripts._read_gemini_ai_title(str(db), "s2")
          == "Preview Fallback")

    wm = WorkspaceManager()
    ws = wm.create_workspace("G", SCRATCH_CWD)
    agent = wm.add_terminal(ws.id, build_spec(
        AgentKind.GEMINI, "Badge", cwd=SCRATCH_CWD,
        model="Gemini 3.7 Flash (High)"), autostart=False)
    check("gemini-pin: the header badge is seeded from the chosen model",
          "Gemini 3.7 Flash" in agent.model_badge()
          and "high" in agent.model_badge(), agent.model_badge())
    shutil.rmtree(tmp, ignore_errors=True)


def test_multi_agent_session_isolation():
    """Two Gemini agents in one folder never share a pin: adding one whose
    pin a folder-mate already holds clears its copy, so the two can never
    resume into one conversation."""
    from PySide6.QtWidgets import QApplication
    from app.process_worker import AgentKind, build_spec
    from app.workspace_manager import WorkspaceManager

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-iso-test-"))
    mgr = WorkspaceManager()
    ws = mgr.create_workspace("Test", str(tmp))

    spec1 = build_spec(AgentKind.GEMINI, "Gemini 1", cwd=str(tmp))
    spec1.session_id = "11111111-1111-1111-1111-111111111111"
    agent1 = mgr.add_terminal(ws.id, spec1, autostart=False)

    check("iso: sibling_session_ids of agent1 is empty",
          mgr.sibling_session_ids(agent1) == set())

    # Add a second Gemini agent with a DUPLICATE session_id
    spec2 = build_spec(AgentKind.GEMINI, "Gemini 2", cwd=str(tmp))
    spec2.session_id = "11111111-1111-1111-1111-111111111111"  # duplicate!
    agent2 = mgr.add_terminal(ws.id, spec2, autostart=False)

    check("iso: sibling_session_ids of agent2 sees agent1 pin",
          mgr.sibling_session_ids(agent2) == {"11111111-1111-1111-1111-111111111111"})
    check("iso: agent2 duplicate pin was disallocated on wire",
          agent2.spec.session_id != "11111111-1111-1111-1111-111111111111")
    check("iso: ...and the first agent keeps it",
          agent1.spec.session_id == "11111111-1111-1111-1111-111111111111")
    for w in list(mgr.workspaces):
        mgr.remove_workspace(w.id)
    shutil.rmtree(tmp, ignore_errors=True)


def _recording(agent, seen: dict, notices: list):
    """Stub `agent`'s worker: a start records the argv it would launch and
    looks RUNNING, and every notice is kept. Nothing is spawned."""
    from app.process_worker import WorkerState

    def start():
        seen[agent.spec.name] = agent.spec.effective_args()
        agent.worker._set_state(WorkerState.STARTING)
    agent.worker.start = start
    real_notice = agent.notice

    def notice(text):
        notices.append((agent.spec.name, text))
        real_notice(text)
    agent.notice = notice


def test_grok_one_resume_per_folder():
    """A Grok card saved before pinning resumes with `--continue`, which
    opens the folder's most recent conversation, so only the first Grok card
    to start in a folder resumes and its folder-mates start fresh and say
    why. Two agents on one conversation once truncated a Claude
    transcript."""
    from PySide6.QtWidgets import QApplication
    from app.process_worker import AgentKind, WorkerState, build_spec
    from app.workspace_manager import WorkspaceManager

    QApplication.instance() or QApplication([])
    other = Path(tempfile.mkdtemp(prefix="ai-hive-grok-"))
    mgr = WorkspaceManager()
    ws = mgr.create_workspace("Grok", SCRATCH_CWD)
    audits = []
    mgr._audit = audits.append
    seen, notices = {}, []
    # the same folder spelled differently is still the same folder
    cwds = {"G1": SCRATCH_CWD, "G2": SCRATCH_CWD.upper() + os.sep,
            "Solo": str(other)}
    agents = {}
    for name, cwd in cwds.items():
        a = mgr.add_terminal(ws.id, build_spec(AgentKind.GROK, name, cwd=cwd,
                                               pty=True), autostart=False)
        a.spec.resume = True               # armed the way main.py restores
        a._verify_resume_target = True
        a.audit = audits.append
        _recording(a, seen, notices)
        agents[name] = a
    for a in agents.values():
        a.start()
    check("grok-folder: the first Grok card in the folder resumes",
          "--continue" in seen["G1"], seen)
    check("grok-folder: its folder-mate starts fresh",
          "--continue" not in seen["G2"], seen)
    check("grok-folder: ...and says why on its card",
          any(n == "G2" and "another Grok card in this folder" in t
              for n, t in notices), notices)
    check("grok-folder: a Grok card alone in its folder still resumes",
          "--continue" in seen["Solo"]
          and not any(n == "Solo" for n, _ in notices), (seen, notices))
    check("grok-folder: the shared folder is audited",
          any("GROK-SHARED-FOLDER" in a and "'G2'" in a and "fresh" in a
              for a in audits), audits)

    # a later wake (sleep, a keypress) is guarded the same way: G1 stops and
    # sleeps, G2 is running, so G1's resume would open G2's conversation
    agents["G1"].worker._set_state(WorkerState.DEAD)
    agents["G1"].spec.resume = True
    seen.clear()
    agents["G1"].start()
    check("grok-folder: a wake whose folder-mate is running starts fresh",
          "--continue" not in seen["G1"], seen)

    # a folder-mate whose child ran and ended still took the conversation
    agents["G2"].worker._set_state(WorkerState.RUNNING)
    agents["G2"].worker._set_state(WorkerState.DEAD)
    agents["G1"].worker._set_state(WorkerState.DEAD)
    agents["G1"].spec.resume = True
    seen.clear()
    agents["G1"].start()
    check("grok-folder: a folder-mate that ran during this launch, now "
          "stopped, still makes a resume start fresh",
          "--continue" not in seen["G1"], seen)

    # ...but a spawn that failed (STARTING, then DEAD, never RUNNING) opened
    # nothing, so it must not cost a folder-mate its resume
    third = Path(tempfile.mkdtemp(prefix="ai-hive-grok-"))
    pair = []
    for name in ("Broken", "Works"):
        a = mgr.add_terminal(ws.id, build_spec(AgentKind.GROK, name,
                                               cwd=str(third), pty=True),
                             autostart=False)
        a.spec.resume, a._verify_resume_target = True, True
        _recording(a, seen, notices)
        pair.append(a)
    pair[0].start()
    pair[0].worker._set_state(WorkerState.DEAD)
    pair[1].start()
    check("grok-folder: a folder-mate whose spawn failed leaves the resume "
          "to the next card", "--continue" in seen["Works"], seen)

    # Restart is a fresh session: a restore's armed resume must not ride
    # along into worker.restart(), which skips start()'s guard
    pair[0].spec.resume, pair[0]._verify_resume_target = True, True
    restarted = []
    pair[0].worker.restart = (
        lambda a=pair[0]: restarted.append(a.spec.effective_args()))
    pair[0].restart()
    check("grok-folder: Restart drops a pending resume, so it never runs "
          "--continue into the folder-mate's chat",
          restarted and "--continue" not in restarted[0]
          and pair[0].spec.resume is False, restarted)

    # the folder is the one the CLI works in: a --cwd in the card's args
    a1 = mgr.add_terminal(ws.id, build_spec(
        AgentKind.GROK, "CwdA", cwd=SCRATCH_CWD, pty=True,
        args=["--cwd", str(third)]), autostart=False)
    a2 = mgr.add_terminal(ws.id, build_spec(
        AgentKind.GROK, "CwdB", cwd=str(other), pty=True,
        args=[f"--cwd={third}"]), autostart=False)
    # a child keeps the folder it launched in when its workspace moves
    agents["G2"]._launch_cwd = SCRATCH_CWD
    agents["G2"].spec.cwd = str(third)
    check("grok-folder: a card whose workspace moved still holds the folder "
          "its child launched in",
          agents["G2"] in mgr.folder_mates(agents["G1"]),
          [m.spec.name for m in mgr.folder_mates(agents["G1"])])
    check("grok-folder: ...and does not claim the folder it moved to",
          agents["G2"] not in mgr.folder_mates(pair[1]),
          [m.spec.name for m in mgr.folder_mates(pair[1])])
    agents["G2"].worker._set_state(WorkerState.DEAD)
    agents["G2"].worker._set_state(WorkerState.STARTING)   # spawn in the
    agents["G2"].worker._set_state(WorkerState.DEAD)       # new folder fails
    check("grok-folder: ...not even after a spawn there that failed",
          agents["G2"] not in mgr.folder_mates(pair[1]),
          [m.spec.name for m in mgr.folder_mates(pair[1])])
    agents["G2"].spec.cwd = SCRATCH_CWD
    check("grok-folder: cards whose --cwd names one folder are folder-mates",
          a2 in mgr.folder_mates(a1) and pair[0] in mgr.folder_mates(a1)
          and agents["G1"] not in mgr.folder_mates(a1),
          [m.spec.name for m in mgr.folder_mates(a1)])
    shutil.rmtree(other, ignore_errors=True)
    shutil.rmtree(third, ignore_errors=True)


def _gemini_fixture(base: Path, convs: dict, last: dict):
    """A fake Antigravity CLI store. `convs` maps a session id to
    (mtime, [workspace folders] or None for no metadata)."""
    import json as _json
    (base / "conversations").mkdir(parents=True, exist_ok=True)
    (base / "cache").mkdir(parents=True, exist_ok=True)
    meta = {}
    for sid, (mtime, folders) in convs.items():
        db = base / "conversations" / f"{sid}.db"
        db.write_bytes(b"x")
        os.utime(db, (mtime, mtime))
        if folders is not None:
            meta[sid] = {"summary": {"ID": sid, "WorkspaceURIs": [
                "file:///" + f.replace("\\", "/") for f in folders]}}
    (base / "cache" / "conversation_metadata.json").write_text(
        _json.dumps({"conversations": meta}), encoding="utf-8")
    (base / "cache" / "last_conversations.json").write_text(
        _json.dumps(last), encoding="utf-8")


def test_gemini_pin_attribution():
    """A Gemini card's pin follows only conversations attributed to its own
    folder and written during its own run: a stopped card is not repinned by
    later outside activity, a conversation without metadata is nobody's, a
    restart's outgoing child never takes the fresh pin back, and an
    unpinned card with a folder-mate starts fresh instead of --continue.
    Live sync once repinned stopped cards and took a metadata-less
    conversation as every folder's, pinning a card to another folder's
    chat."""
    import time as _time
    from PySide6.QtWidgets import QApplication
    from app import session_sync
    from app.process_worker import AgentKind, WorkerState, build_spec
    from app.workspace_manager import WorkspaceManager

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-gempin-"))
    store = tmp / "agy"
    folder = tmp / "proj"
    elsewhere = tmp / "elsewhere"
    folder.mkdir()
    elsewhere.mkdir()
    s_old = "aaaaaaaa-0000-4000-8000-000000000001"
    s_new = "aaaaaaaa-0000-4000-8000-000000000002"
    s_bare = "aaaaaaaa-0000-4000-8000-000000000003"
    s_gone = "aaaaaaaa-0000-4000-8000-000000000009"
    now = _time.time()
    real_dir = session_sync.gemini_dir
    session_sync.gemini_dir = lambda: str(store)
    try:
        _gemini_fixture(store, {s_old: (now - 300, [str(folder)])}, {})
        mgr = WorkspaceManager()
        ws = mgr.create_workspace("Gem", str(folder))
        a = mgr.add_terminal(ws.id, build_spec(AgentKind.GEMINI, "Gem",
                                               cwd=str(folder), pty=True),
                             autostart=False)
        a.spec.session_id = s_old
        # a Gemini outside AI Hive opens a newer conversation in the folder
        _gemini_fixture(store, {s_old: (now - 300, [str(folder)]),
                                s_new: (now - 10, [str(folder)])},
                        {str(folder): s_new})
        mgr.sync_live_sessions()
        check("gemini-attr: a stopped card's pin survives a newer "
              "conversation in its folder", a.spec.session_id == s_old,
              a.spec.session_id)
        a.worker._set_state(WorkerState.RUNNING)
        mgr.sync_live_sessions()
        check("gemini-attr: a running card adopts the attributed "
              "conversation", a.spec.session_id == s_new, a.spec.session_id)

        # a newer conversation with no metadata is nobody's
        _gemini_fixture(store, {s_new: (now - 10, [str(folder)]),
                                s_bare: (now, None)}, {})
        mgr.sync_live_sessions()
        check("gemini-attr: live sync never adopts a conversation without "
              "metadata", a.spec.session_id == s_new, a.spec.session_id)
        check("gemini-attr: ...nor does another folder's lookup",
              session_sync.get_gemini_live_session(str(elsewhere)) is None
              and session_sync.best_gemini_recovery_id(str(elsewhere))
              is None)
        # the folder's cache entry names a conversation whose metadata lists
        # only another folder: conflicting evidence is no attribution. With
        # no metadata yet (Gemini writes it late) the entry still counts
        s_theirs = "aaaaaaaa-0000-4000-8000-000000000004"
        _gemini_fixture(store, {s_new: (now - 10, [str(folder)]),
                                s_theirs: (now, [str(elsewhere)])},
                        {str(folder): s_theirs})
        check("gemini-attr: a cache entry contradicted by the "
              "conversation's own folders is not the folder's",
              set(session_sync.list_gemini_transcripts(str(folder)))
              == {s_new}
              and s_theirs in session_sync.list_gemini_transcripts(
                  str(elsewhere)),
              session_sync.list_gemini_transcripts(str(folder)))
        _gemini_fixture(store, {s_new: (now - 10, [str(folder)]),
                                s_theirs: (now, None)},
                        {str(folder): s_theirs})
        check("gemini-attr: ...one with no metadata yet still is",
              s_theirs in session_sync.list_gemini_transcripts(str(folder)),
              session_sync.list_gemini_transcripts(str(folder)))
        a.worker._set_state(WorkerState.DEAD)

        # only conversations written during the card's run are candidates: a
        # brand-new chat still waiting for its metadata must not hand the pin
        # to an older attributed one
        win = tmp / "win"
        win.mkdir()
        w_old = "bbbbbbbb-0000-4000-8000-000000000001"
        w_new = "bbbbbbbb-0000-4000-8000-000000000002"
        w_switch = "bbbbbbbb-0000-4000-8000-000000000003"
        w_out = "bbbbbbbb-0000-4000-8000-000000000004"
        minted = "bbbbbbbb-0000-4000-8000-0000000000ff"
        w = mgr.add_terminal(ws.id, build_spec(AgentKind.GEMINI, "Win",
                                               cwd=str(win), pty=True),
                             autostart=False)
        w.spec.session_id = minted
        w._run_started_at = now - 60
        w.worker._set_state(WorkerState.RUNNING)
        _gemini_fixture(store, {w_old: (now - 300, [str(win)]),
                                w_new: (now - 5, None)}, {})
        mgr.sync_live_sessions()
        check("gemini-attr: a chat awaiting metadata keeps the pin off an "
              "older attributed chat", w.spec.session_id == minted,
              w.spec.session_id)
        _gemini_fixture(store, {w_old: (now - 300, [str(win)]),
                                w_new: (now - 5, [str(win)])}, {})
        mgr.sync_live_sessions()
        check("gemini-attr: ...and adopts it once the metadata lands",
              w.spec.session_id == w_new, w.spec.session_id)
        # the user switches conversation and stops before the next tick
        _gemini_fixture(store, {w_new: (now - 5, [str(win)]),
                                w_switch: (now - 1, [str(win)])}, {})
        w.worker._set_state(WorkerState.DEAD)
        mgr.sync_live_sessions()
        check("gemini-attr: a switch just before Stop is still captured by "
              "the pass after the run ends", w.spec.session_id == w_switch,
              w.spec.session_id)
        _gemini_fixture(store, {w_switch: (now - 1, [str(win)]),
                                w_out: (now + 60, [str(win)])},
                        {str(win): w_out})
        mgr.sync_live_sessions()
        check("gemini-attr: ...and later outside activity leaves the "
              "stopped card's pin alone", w.spec.session_id == w_switch,
              w.spec.session_id)

        def ended_card(name, pin, ran_for=30.0):
            """A Gemini card in its own folder whose run just ended."""
            d = tmp / name
            d.mkdir()
            c = mgr.add_terminal(ws.id, build_spec(AgentKind.GEMINI, name,
                                                   cwd=str(d), pty=True),
                                 autostart=False)
            c.spec.session_id = pin
            c._run_started_at = _time.time() - ran_for
            c.worker._set_state(WorkerState.RUNNING)
            return c, d

        # metadata Gemini writes after the first post-exit pass still counts
        l_new = "cccccccc-0000-4000-8000-000000000001"
        late, late_dir = ended_card("late", minted)
        _gemini_fixture(store, {l_new: (_time.time() - 2, None)}, {})
        late.worker._set_state(WorkerState.DEAD)
        mgr.sync_live_sessions()
        _gemini_fixture(store, {l_new: (_time.time() - 2, [str(late_dir)])},
                        {})
        mgr.sync_live_sessions()
        check("gemini-attr: metadata that lands after the card exits is "
              "still reconciled", late.spec.session_id == l_new,
              late.spec.session_id)

        # an outside Gemini writing just after the exit never wins
        e_old = "cccccccc-0000-4000-8000-000000000002"
        e_ext = "cccccccc-0000-4000-8000-000000000003"
        ex_card, ex_dir = ended_card("exited", e_old)
        _gemini_fixture(store, {e_old: (_time.time() - 20, [str(ex_dir)])}, {})
        ex_card.worker._set_state(WorkerState.DEAD)
        _gemini_fixture(store, {
            e_old: (_time.time() - 20, [str(ex_dir)]),
            e_ext: (ex_card._run_ended_at + 1.5, [str(ex_dir)])}, {})
        mgr.sync_live_sessions()
        check("gemini-attr: a conversation written just after the exit is "
              "not the card's", ex_card.spec.session_id == e_old,
              ex_card.spec.session_id)

        # the folder's cache entry is shared by every Gemini in the folder:
        # a change to it alone (another client opening an older chat) is
        # ambiguous and keeps the pin; the chat's own write decides
        c_a = "cccccccc-0000-4000-8000-000000000004"
        c_b = "cccccccc-0000-4000-8000-000000000005"
        cs_dir = tmp / "cache-switch"
        cs_dir.mkdir()
        cs = mgr.add_terminal(ws.id, build_spec(AgentKind.GEMINI, "Cache",
                                                cwd=str(cs_dir), pty=True),
                              autostart=False)
        cs._run_started_at = _time.time() - 5
        cs.worker._set_state(WorkerState.RUNNING)
        a_files = {c_a: (_time.time() - 2, [str(cs_dir)]),
                   c_b: (now - 400, [str(cs_dir)])}
        _gemini_fixture(store, a_files, {str(cs_dir): c_a})
        cs.spec.session_id = c_a
        mgr.sync_live_sessions()
        _gemini_fixture(store, a_files, {str(cs_dir): c_b})
        mgr.sync_live_sessions()
        check("gemini-attr: a cache-only change never moves a running card "
              "off the chat it is writing", cs.spec.session_id == c_a,
              cs.spec.session_id)
        _gemini_fixture(store, {c_a: a_files[c_a][0:1] + ([str(cs_dir)],),
                                c_b: (_time.time() - 0.5, [str(cs_dir)])},
                        {str(cs_dir): c_b})
        mgr.sync_live_sessions()
        check("gemini-attr: ...the switched-to chat counts once its file is "
              "written", cs.spec.session_id == c_b, cs.spec.session_id)
        cs.worker._set_state(WorkerState.DEAD)

        # Stop pressed, child not gone yet: it is still writing, so a switch
        # in those seconds is still picked up
        st_new = "cccccccc-0000-4000-8000-000000000007"
        st, st_dir = ended_card("stopping", minted)
        st.worker._set_state(WorkerState.STOPPING)
        _gemini_fixture(store, {st_new: (_time.time() - 0.5, [str(st_dir)])},
                        {})
        mgr.sync_live_sessions()
        check("gemini-attr: a card whose Stop is still pending is reconciled",
              st.spec.session_id == st_new, st.spec.session_id)
        st.worker._set_state(WorkerState.DEAD)

        # Restart mints the fresh pin while the outgoing child still stops:
        # that child's writes must not take it back
        rp_old = "cccccccc-0000-4000-8000-000000000008"
        rp, rp_dir = ended_card("replacing", rp_old)
        _gemini_fixture(store, {rp_old: (_time.time() - 1, [str(rp_dir)])}, {})
        rp._session_started = _time.time()      # what restart() stamps
        rp.spec.session_id = minted             # ...and the pin it mints
        rp.worker._set_state(WorkerState.STOPPING)
        mgr.sync_live_sessions()
        check("gemini-attr: a restart's outgoing child never takes back the "
              "fresh pin", rp.spec.session_id == minted, rp.spec.session_id)
        rp.worker._set_state(WorkerState.DEAD)
        mgr.sync_live_sessions()
        check("gemini-attr: ...nor after it exits, before the new child "
              "starts", rp.spec.session_id == minted, rp.spec.session_id)

        # after the exit, another client writing the pinned chat drops it out
        # of the window: that must not hand the pin back to an older chat
        f_a = "cccccccc-0000-4000-8000-000000000009"
        f_b = "cccccccc-0000-4000-8000-00000000000a"
        fb, fb_dir = ended_card("fallback", minted)
        run_files = {f_a: (_time.time() - 20, [str(fb_dir)]),
                     f_b: (_time.time() - 5, [str(fb_dir)])}
        _gemini_fixture(store, run_files, {})
        mgr.sync_live_sessions()
        fb.worker._set_state(WorkerState.DEAD)
        _gemini_fixture(store, {f_a: run_files[f_a],
                                f_b: (fb._run_ended_at + 5, [str(fb_dir)])},
                        {})
        mgr.sync_live_sessions()
        check("gemini-attr: a later outside write to the pinned chat never "
              "repins a stopped card to an older one",
              fb.spec.session_id == f_b, fb.spec.session_id)

        # Restart: the old child's last writes, just before the new child
        # starts, are not the new run's
        r_old = "cccccccc-0000-4000-8000-000000000006"
        rs, rs_dir = ended_card("restarted", minted)
        _gemini_fixture(store, {r_old: (_time.time() - 0.5, [str(rs_dir)])},
                        {})
        rs.worker._set_state(WorkerState.STARTING)   # the replacement child
        rs.worker._set_state(WorkerState.RUNNING)
        mgr.sync_live_sessions()
        check("gemini-attr: after a restart the replaced child's writes "
              "never take the fresh pin", rs.spec.session_id == minted,
              rs.spec.session_id)
        rs.worker._set_state(WorkerState.DEAD)

        # missing-pin recovery: the pin is gone, only the bare one is left
        _gemini_fixture(store, {s_bare: (now, None)}, {})
        seen, notices = {}, []
        b = mgr.add_terminal(ws.id, build_spec(AgentKind.GEMINI, "Lost",
                                               cwd=str(elsewhere), pty=True),
                             autostart=False)
        b.spec.session_id = s_gone
        b.spec.resume, b._verify_resume_target = True, True
        _recording(b, seen, notices)
        b.start()
        check("gemini-attr: missing-pin recovery never adopts a conversation "
              "without metadata", s_bare not in seen["Lost"], seen)

        # no pin and nothing attributed: --continue alone, fresh with a mate
        c = mgr.add_terminal(ws.id, build_spec(AgentKind.GEMINI, "Alone",
                                               cwd=str(elsewhere / "x"),
                                               pty=True), autostart=False)
        (elsewhere / "x").mkdir()
        c.spec.session_id = ""
        c.spec.resume, c._verify_resume_target = True, True
        _recording(c, seen, notices)
        c.start()
        check("gemini-attr: an unpinned card alone in its folder still "
              "resumes with --continue", "--continue" in seen["Alone"], seen)
        b.worker._set_state(WorkerState.DEAD)
        b.spec.session_id = ""
        b.spec.resume, b._verify_resume_target = True, True
        d = mgr.add_terminal(ws.id, build_spec(AgentKind.GEMINI, "Mate",
                                               cwd=str(elsewhere), pty=True),
                             autostart=False)
        d.spec.session_id = "aaaaaaaa-0000-4000-8000-00000000000d"
        b.start()
        check("gemini-attr: an unpinned card with a folder-mate starts fresh "
              "instead of --continue",
              "--continue" not in seen["Lost"]
              and "--conversation" not in seen["Lost"]
              and any(n == "Lost" and "starting fresh" in t
                      for n, t in notices), (seen, notices))
    finally:
        session_sync.gemini_dir = real_dir
        shutil.rmtree(tmp, ignore_errors=True)


def _sleepy_claude(mgr, ws_id, name, cwd, sid="5ee9a6e7-0000-4000-8000-00000000000a"):
    """A pty Claude agent whose worker is stubbed to look RUNNING at its
    prompt, so the sleep rules can be driven without a real child. Records
    every stop and start the agent asks its worker for."""
    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import AgentStatus

    agent = mgr.add_terminal(ws_id, build_spec(AgentKind.CLAUDE, name,
                                               cwd=cwd, pty=True),
                             autostart=False)
    agent.spec.session_id = sid
    calls = []
    live = {"on": True}
    agent.worker.is_running = lambda: live["on"]
    agent.worker.stop = lambda *a: calls.append("stop")
    agent.worker.start = lambda: calls.append("start")
    # a job holding the agent alone: nothing runs in it, so sleep may stop it
    agent.worker.pid = lambda: 4242
    agent.worker.job_process_ids = lambda: [4242]
    agent._set_status(AgentStatus.RUNNING)
    agent._prompt_ready = True
    return agent, calls, live


def test_last_active_marks_dirty():
    """The end of a busy burst marks the session dirty when it moves the
    saved last_active minute, and only then, so a working agent doesn't
    rewrite the file on every burst. It once rode on the 20 s heartbeat
    alone, against the rule that a persisted field's change marks dirty."""
    from PySide6.QtWidgets import QApplication

    from app.workspace_manager import WorkspaceManager

    QApplication.instance() or QApplication([])
    mgr = WorkspaceManager()
    ws = mgr.create_workspace("LastActive", SCRATCH_CWD)
    agent, _calls, _live = _sleepy_claude(mgr, ws.id, "Busy", SCRATCH_CWD)
    agent._session_started = 0.0
    agent._last_reply_ts = 100 * 60 + 5
    agent.activity_changed.emit(False)   # settles the starting minute
    dirties = []
    mgr.dirty.connect(lambda: dirties.append(1))

    agent._last_reply_ts = 101 * 60 + 5
    agent.activity_changed.emit(True)
    check("last active: a burst starting marks nothing", not dirties,
          len(dirties))
    agent.activity_changed.emit(False)
    check("last active: a burst ending in a new minute marks dirty",
          len(dirties) == 1, len(dirties))
    agent._last_reply_ts = 101 * 60 + 40
    agent.activity_changed.emit(False)
    check("last active: another burst in the same minute marks nothing",
          len(dirties) == 1, len(dirties))
    agent._last_reply_ts = 102 * 60 + 1
    agent.activity_changed.emit(False)
    check("last active: the next minute marks dirty again",
          len(dirties) == 2, len(dirties))
    rec = mgr.to_session_dict()["workspaces"][0]["terminals"][0]
    check("last active: the save record carries that minute",
          rec["last_active"] == 102 * 60, rec["last_active"])


def test_last_active_stop_marks_dirty():
    """A reply Claude gives on its own after a background task opens no
    turn, so only its Stop hook moves last_active, and nothing marked the
    session dirty for it: a crash before the next burst saved the older
    minute, and a launch that keeps idle agents asleep then slept an agent
    that had just replied."""
    import time

    from PySide6.QtWidgets import QApplication

    from app import session_hook as sh
    from app.workspace_manager import WorkspaceManager

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-stopdirty-"))
    try:
        events = str(tmp / "events.jsonl")
        sh.reset_events(events)
        mgr = WorkspaceManager()
        mgr.prompt_events_path = events
        ws = mgr.create_workspace("StopDirty", SCRATCH_CWD)
        agent, _calls, _live = _sleepy_claude(mgr, ws.id, "Background",
                                              SCRATCH_CWD)
        agent._session_started = time.time() - 7200
        dirties = []
        mgr.dirty.connect(lambda: dirties.append(1))

        def stop(kind):
            os.environ[sh.AGENT_ID_ENV] = agent.id
            try:
                sh._append_event(events, kind)
            finally:
                os.environ.pop(sh.AGENT_ID_ENV, None)
            mgr.sync_prompt_events()

        stop(sh.EV_TURN_CLEAR)
        check("last active stop: a Stop that moves the minute marks dirty",
              len(dirties) == 1 and time.time() - agent.last_active_at() < 60,
              len(dirties))
        dirties.clear()
        agent._last_reply_ts = time.time() + 120   # already in a later minute
        stop(sh.EV_TURN_SET)
        check("last active stop: a Stop that moves nothing marks nothing",
              dirties == [], len(dirties))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_focus_report_never_wakes_a_card():
    """The view's focus mode (?1004) outlives a child that slept, so
    clicking from a sleeping card to another sent it "\\x1b[O", and the card
    took that for a key: it woke the agent Free up RAM had just put to
    sleep and pulled focus back to it. A focus report reaches a running
    child and does nothing else."""
    import time

    from PySide6.QtWidgets import QApplication

    from app.terminal_agent import AgentStatus
    from app.widgets.terminal_card import TerminalCard
    from app.workspace_manager import WorkspaceManager

    QApplication.instance() or QApplication([])
    mgr = WorkspaceManager()
    ws = mgr.create_workspace("FocusWake", SCRATCH_CWD)
    agent, calls, live = _sleepy_claude(mgr, ws.id, "Left behind",
                                        SCRATCH_CWD)
    sent = []
    agent.worker.write = lambda data: sent.append(data) or True
    card = TerminalCard(agent)
    try:
        card._on_key_input("\x1b[I")
        check("focus wake: a running child still gets the focus report",
              sent == ["\x1b[I"], sent)
        agent._session_started = time.time() - 7200
        agent.put_to_sleep()
        live["on"] = False
        agent._set_status(AgentStatus.EXITED_OK)
        calls.clear()
        sent.clear()
        card._on_key_input("\x1b[O")
        card._on_key_input("\x1b[I")
        check("focus wake: a focus report leaves a sleeping agent asleep",
              agent.is_asleep() and calls == [] and sent == [],
              (agent.is_asleep(), calls, sent))
        agent._wake()
        card._on_key_input("\x1b[I")
        check("focus wake: ...and starts no stopped agent",
              calls == [] and sent == [], (calls, sent))
        card._on_key_input("x")
        check("focus wake: a real key still starts it", calls == ["start"],
              calls)
    finally:
        card.detach()
        card.deleteLater()


def test_sleep_recap_reader():
    """The sleep screen's recap is Claude's newest `away_summary` record,
    without the terminal's /config hint, and only while no reply or real
    prompt has come after it: a recap the work moved past is stale."""
    import json as _json
    import tempfile
    from pathlib import Path

    from app import transcripts

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-recap-"))
    path = tmp / "conv.jsonl"

    def write(*recs):
        path.write_text("".join(_json.dumps(r) + "\n" for r in recs),
                        encoding="utf-8")
        transcripts._RECAP_CACHE.clear()
        return transcripts._read_latest_recap(str(path))

    prompt = {"type": "user", "message": {"role": "user", "content": "go"}}
    reply = {"type": "assistant",
             "message": {"content": [{"type": "text", "text": "done"}]}}
    tool = {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "t", "content": "ok"}]}}
    meta = {"type": "user", "isMeta": True, "message": {"content": "ctx"}}
    old = {"type": "system", "subtype": "away_summary",
           "content": "Old recap."}
    new = {"type": "system", "subtype": "away_summary",
           "content": "You asked for X. Next, Y. (disable recaps in /config)"}
    side = dict(reply, isSidechain=True)
    check("recap: the newest one wins, without the /config hint",
          write(prompt, reply, old, prompt, reply, new)
          == "You asked for X. Next, Y.")
    check("recap: a reply after it makes it stale",
          write(prompt, reply, new, reply) == "")
    check("recap: a real prompt after it makes it stale",
          write(prompt, reply, new, prompt) == "")
    check("recap: tool results, meta and sub-agent records leave it current",
          write(prompt, reply, new, tool, meta, side)
          == "You asked for X. Next, Y.")
    check("recap: none written reads empty", write(prompt, reply) == "")
    check("recap: a missing file reads empty",
          transcripts._read_latest_recap(str(tmp / "nope.jsonl")) == "")
    check("recap: no session id reads empty",
          transcripts.latest_recap(str(tmp), "") == "")
    write(prompt, reply, new)
    pad = {"type": "progress", "data": "x" * 4096}
    with open(path, "a", encoding="utf-8") as fh:
        for _ in range(transcripts._RECAP_TAIL_BYTES // 4096 + 4):
            fh.write(_json.dumps(pad) + "\n")
    transcripts._RECAP_CACHE.clear()
    check("recap: one older than the tail is found by the full scan",
          transcripts._read_latest_recap(str(path))
          == "You asked for X. Next, Y.")


def test_sleep_idle_agents():
    """Options > Free up RAM, the agent's side: which agents may sleep, and
    what a sleep does to the agent and its save record. A sleeping agent
    saves as running and asleep with its last activity, so the next launch
    can decide whether it stays asleep."""
    import time

    from PySide6.QtWidgets import QApplication

    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import AgentStatus
    from app.workspace_manager import WorkspaceManager

    QApplication.instance() or QApplication([])
    mgr = WorkspaceManager()
    ws = mgr.create_workspace("Sleep", SCRATCH_CWD)
    agent, calls, live = _sleepy_claude(mgr, ws.id, "Sleeper", SCRATCH_CWD)
    hour = 3600.0
    now = time.time()
    agent._session_started = now - 60
    check("sleep: an agent active a minute ago is not due",
          not agent.sleep_due(hour, now))
    agent._session_started = now - 2 * hour
    check("sleep: an agent idle past the hours is due",
          agent.sleep_due(hour, now))
    agent._last_key_ts = now - 30
    check("sleep: a key typed into it counts as activity",
          not agent.sleep_due(hour, now))
    agent._last_key_ts = 0.0
    for attr, label in (("_busy", "working"), ("_waiting", "asking the user"),
                        ("_limit_blocked", "cut off by the plan limit")):
        setattr(agent, attr, True)
        due = agent.sleep_due(hour, now)
        setattr(agent, attr, False)
        check(f"sleep: never while {label}", not due)
    agent._prompt_ready = False
    check("sleep: never before its prompt is up", not agent.sleep_due(hour, now))
    agent._prompt_ready = True
    shell = mgr.add_terminal(ws.id, build_spec(
        AgentKind.POWERSHELL, "Shell", cwd=SCRATCH_CWD, pty=True),
        autostart=False)
    check("sleep: a shell has nothing to resume, so it never sleeps",
          not shell.can_sleep())
    pinless, _c, _l = _sleepy_claude(mgr, ws.id, "Pinless", SCRATCH_CWD, sid="")
    check("sleep: a Claude agent without a pinned id never sleeps",
          not pinless.can_sleep())

    seen = []
    agent.asleep_changed.connect(seen.append)
    agent.put_to_sleep()
    live["on"] = False
    agent._set_status(AgentStatus.EXITED_OK)
    check("sleep: put_to_sleep stops the child and arms a resume",
          calls == ["stop"] and agent.spec.resume and agent.is_asleep()
          and seen == [True], (calls, agent.spec.resume, seen))
    check("sleep: the board roster says asleep",
          agent.roster_row()["status"] == "asleep")
    rec = next(t for t in mgr.to_session_dict()["workspaces"][0]["terminals"]
               if t["name"] == "Sleeper")
    check("sleep: a sleeping agent saves as running, with its last activity",
          rec["running"] is True
          and abs(rec["last_active"] - (now - 2 * hour)) <= 60
          and rec["asleep"] is True, rec)
    mgr2 = WorkspaceManager()
    mgr2.load_session_dict(mgr.to_session_dict())
    back = next(a for a in mgr2.workspaces[0].agents
                if a.spec.name == "Sleeper")
    check("sleep: load restores the saved last activity, to the minute",
          abs(back.last_active_at() - (now - 2 * hour)) <= 60,
          back.last_active_at())
    check("sleep: load remembers it was asleep", back.restored_asleep)
    mgr3 = WorkspaceManager()
    old = mgr.to_session_dict()
    for t in old["workspaces"][0]["terminals"]:
        t.pop("last_active", None)
    mgr3.load_session_dict(old)
    check("sleep: a session without last_active loads as unknown (0)",
          all(a.last_active_at() == 0.0 for a in mgr3.workspaces[0].agents))
    agent.start()
    check("sleep: any start wakes it", not agent.is_asleep()
          and calls[-1] == "start" and seen == [True, False], (calls, seen))



def test_sleep_window():
    """Options > Free up RAM, the window's side: the switches and hours and
    how they save and restore, the tick that sleeps idle agents and spares
    busy ones, the card's sleep screen with its summary and recap, a wake
    during the stop's grace, and an unsent prompt that keeps its agent
    awake (the stop's Ctrl+C would clear it)."""
    import time

    from PySide6.QtWidgets import QApplication

    from app.session_store import SessionStore
    from app.terminal_agent import AgentStatus
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)
    hour = 3600.0
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-sleep-"))
    win = create_main_window(SessionStore(path=tmp / "s.json"))
    win.show(); pump(120)
    tb = win.top_bar
    check("sleep: off by default, its two rows hidden",
          not win._sleep_idle and not tb.sleep_idle_btn.isChecked()
          and tb.sleep_startup_btn.isHidden() and tb.sleep_hours_label.isHidden())
    tb.set_sleep_at_startup(False)
    win._sleep_at_startup = False
    tb.sleep_idle_btn.click()
    ui = win._session_payload()["ui"]
    check("sleep: turning it on shows the rows and turns startup on",
          win._sleep_idle and win._sleep_at_startup
          and not tb.sleep_startup_btn.isHidden()
          and tb.sleep_startup_btn.isChecked()
          and ui["sleep_idle"] is True and ui["sleep_at_startup"] is True, ui)
    check("sleep: the tick runs only while it is on", win._sleep_timer.isActive())
    check("sleep: the default is one hour", win._sleep_hours == 1
          and tb.sleep_hours_label.text() == "1 h")
    tb.sleep_hours_dec_btn.click()
    check("sleep: the hours stop at one", win._sleep_hours == 1)
    tb.sleep_hours_inc_btn.click()
    check("sleep: + adds an hour and saves it", win._sleep_hours == 2
          and win._session_payload()["ui"]["sleep_hours"] == 2)
    tb.sleep_startup_btn.click()
    check("sleep: the startup switch turns off on its own",
          win._sleep_at_startup is False and win._sleep_idle)
    tb.sleep_idle_btn.click()
    check("sleep: turning it off stops the tick and hides the rows",
          not win._sleep_idle and not win._sleep_timer.isActive()
          and tb.sleep_startup_btn.isHidden())
    tb.sleep_idle_btn.click()
    check("sleep: turning it on again turns startup back on",
          win._sleep_at_startup is True)
    win._restore_ui_state({"ui": {"sleep_idle": True, "sleep_hours": 99,
                                  "sleep_at_startup": False}})
    check("sleep: restore reads the switches and drops bad hours",
          win._sleep_idle and win._sleep_hours == 1
          and not win._sleep_at_startup
          and not tb.sleep_startup_btn.isChecked())
    win._restore_ui_state({"ui": {}})
    check("sleep: a session without the keys loads it off, startup on",
          not win._sleep_idle and win._sleep_at_startup
          and not win._sleep_timer.isActive())

    wws = win.manager.workspaces[0]
    idle, icalls, ilive = _sleepy_claude(win.manager, wws.id, "Idle",
                                         SCRATCH_CWD)
    busy, bcalls, _bl = _sleepy_claude(
        win.manager, wws.id, "Busy", SCRATCH_CWD,
        sid="5ee9a6e7-0000-4000-8000-00000000000b")
    idle._session_started = time.time() - 2 * hour
    busy._session_started = time.time() - 2 * hour
    busy._busy = True
    win._sleep_tick()
    check("sleep: the tick does nothing while the switch is off",
          icalls == [] and bcalls == [])
    win._sleep_idle = True
    win._sleep_tick()
    check("sleep: the tick sleeps the idle agent and spares the busy one",
          icalls == ["stop"] and bcalls == [] and idle.is_asleep()
          and not busy.is_asleep(), (icalls, bcalls))
    busy._busy = False
    ilive["on"] = False
    idle._set_status(AgentStatus.EXITED_OK)
    pump(50)
    card = win._pages[wws.id].card_for(idle.id)
    check("sleep: the card shows the sleep screen, not the stopped banner",
          not card.sleep_screen.isHidden() and card.overlay.isHidden())
    check("sleep: the header glyph reads asleep",
          card.glyph.property("state") == "asleep")
    check("sleep: no recap on disk, so no recap line",
          card.sleep_screen.recap.isHidden())
    idle.recap = lambda: "We ported the lexer. Next, the parser."
    idle.set_ai_title("Port the parser to the new grammar")
    check("sleep: the sleep screen shows the conversation's summary",
          card.sleep_screen.summary.text()
          == "Port the parser to the new grammar",
          card.sleep_screen.summary.text())
    check("sleep: ...and Claude's recap under it",
          not card.sleep_screen.recap.isHidden()
          and card.sleep_screen.recap.text()
          == "We ported the lexer. Next, the parser.",
          card.sleep_screen.recap.text())
    del idle.recap
    win._finished_lanes = lambda _ws, _a: ["a done lane"]
    _lanes, why = win._ship_state(wws, idle)
    check("sleep: an asleep integrator can take Ship finished lanes (the "
          "ship wakes it)", why == "", why)
    del win._finished_lanes
    card.sleep_screen.resume_btn.click()
    check("sleep: a click resumes the conversation",
          icalls[-1] == "start" and not idle.is_asleep()
          and card.sleep_screen.isHidden(), icalls)

    # a wake during the stop's grace waits for the exit, and the dying
    # child never gets the key
    ilive["on"] = True
    idle._set_status(AgentStatus.RUNNING)
    idle._session_started = time.time() - 2 * hour
    idle.put_to_sleep()
    idle._set_status(AgentStatus.STOPPING)
    sent = []
    idle.worker.write = lambda data: sent.append(data) or True
    icalls.clear()
    card._on_key_input("x")
    check("sleep: a key while the child exits starts nothing yet",
          icalls == [] and sent == [] and card._wake_pending, icalls)
    ilive["on"] = False
    idle._set_status(AgentStatus.EXITED_ERR)
    pump(50)
    check("sleep: ...and resumes once it has exited",
          icalls == ["start"] and not idle.is_asleep(), icalls)

    # a prompt typed but not sent keeps its agent awake: the stop's
    # Ctrl+C would clear it
    ilive["on"] = True
    idle._set_status(AgentStatus.RUNNING)
    idle._prompt_ready = True
    idle._session_started = time.time() - 2 * hour
    icalls.clear()
    term = card.terminal
    term.feed("\x1b[2J\x1b[H> half a prompt")
    check("sleep: the view sees an unsent prompt", term.has_draft())
    lines = []
    idle.audit = lines.append
    win._sleep_tick()
    win._sleep_tick()
    check("sleep: the tick leaves an agent with an unsent prompt awake",
          icalls == [] and not idle.is_asleep(), icalls)
    check("sleep: ...and says so once, not once a minute",
          lines == ["SLEEP-HOLD agent='Idle' unsent prompt"], lines)
    term.feed("\x1b[2J\x1b[H> ")
    check("sleep: an empty box is no draft", not term.has_draft())
    term.feed("\x1b[2J\x1b[H> Try \"fix the tests\"\x1b[1;3H")
    check("sleep: Claude's hint behind a caret at the start is no draft",
          not term.has_draft())
    # what Claude 2.1.316 really paints: a no-break space after the glyph,
    # which read as typed text and kept every idle agent awake
    term.feed("\x1b[2J\x1b[H❯\xa0Try \"fix the tests\"\x1b[1;3H")
    check("sleep: the no-break space after Claude's prompt is no draft",
          not term.has_draft())
    term.feed("\x1b[2J\x1b[H❯\xa0hi")
    check("sleep: text after Claude's real prompt is a draft",
          term.has_draft())
    term.feed("\x1b[2J\x1b[H> first line\r\n  second")
    check("sleep: a second line of input is a draft", term.has_draft())
    term.feed("\x1b[2J\x1b[H› Ask Codex anything\x1b[1;3H")
    check("sleep: a box without a '>' prompt is never read as a draft",
          not term.has_draft())
    win._sleep_idle = False
    for a in list(wws.agents):
        win._close_agent(wws.id, a.id)
    win.close(); pump(120)
    shutil.rmtree(tmp, ignore_errors=True)


def test_sleep_idle_ignores_focus_and_redraws():
    """Free up RAM never slept an agent anyone looked at. A focus change
    sends the child "\\x1b[I"/"\\x1b[O" through write(), which stamped it as
    a key, and output with no turn open (a workspace switch's redraw,
    Claude's away recap) stamped it as work, so every look gave the agent a
    fresh idle hour. Measured live: an agent idle two hours past a one hour
    setting read active "now" the moment a dialog took its focus. Only a
    real key, a submit, a start, a turn's output or a Stop counts."""
    import time

    from PySide6.QtWidgets import QApplication

    from app.terminal_agent import TURN_QUIET_S
    from app.workspace_manager import WorkspaceManager

    QApplication.instance() or QApplication([])
    mgr = WorkspaceManager()
    ws = mgr.create_workspace("SleepFocus", SCRATCH_CWD)
    agent, _calls, _live = _sleepy_claude(mgr, ws.id, "Looked at",
                                          SCRATCH_CWD)
    agent.worker.write = lambda data: True
    hour = 3600.0
    idle_since = time.time() - 2 * hour
    agent._session_started = idle_since

    agent.write("\x1b[O")
    agent.write("\x1b[I")
    check("sleep focus: focus reports are not activity",
          agent.last_active_at() == idle_since
          and agent.sleep_due(hour), agent.last_active_at() - idle_since)
    check("sleep focus: a focus report still opens the echo window",
          time.time() - agent._last_input_ts < 5)

    agent._last_input_ts = 0.0          # past the echo window
    agent._mark_busy()                  # a redraw or recap, no turn open
    agent._idle_timer.stop()
    agent._on_idle_timeout()
    check("sleep focus: output with no turn open is not activity",
          agent.last_active_at() == idle_since
          and agent.sleep_due(hour), agent.last_active_at() - idle_since)

    agent.write("x")
    check("sleep focus: a real key still counts",
          not agent.sleep_due(hour))
    agent._last_key_ts = 0.0

    agent._last_submit_ts = time.time() - 30
    agent._awaiting_reply = True        # a turn submitted 30 s ago
    agent._last_input_ts = 0.0
    agent._mark_busy()
    agent._idle_timer.stop()
    agent._on_idle_timeout()
    check("sleep focus: a turn's output counts",
          time.time() - agent._last_reply_ts < 5)
    agent._awaiting_reply = False
    agent._last_submit_ts = 0.0
    agent._last_reply_ts = 0.0

    agent._last_submit_ts = time.time() - TURN_QUIET_S - 60
    agent._last_work_ts = agent._last_submit_ts
    agent._awaiting_reply = True        # a turn whose Stop never came
    agent._mark_busy()
    agent._idle_timer.stop()
    agent._on_idle_timeout()
    check("sleep focus: output long after an unclosed turn is a redraw",
          agent._last_reply_ts == 0.0, agent._last_reply_ts)
    agent._awaiting_reply = False
    agent._last_submit_ts = 0.0

    agent.note_reply_stopped(time.time() - 3 * hour)
    check("sleep focus: a Stop older than the idle time moves nothing",
          agent.last_active_at() == idle_since)
    agent.note_reply_stopped(time.time() - 10)
    check("sleep focus: a Stop with no turn open counts (Claude replied "
          "on its own)", not agent.sleep_due(hour))
    agent.note_reply_stopped(time.time() - 3 * hour)
    check("sleep focus: a late older Stop never moves it back",
          time.time() - agent.last_active_at() < 60)


def test_sleep_spares_a_running_command():
    """An agent waiting on a background shell has nothing to show for it but
    the shell: no output, no key, no turn open, so its idle clock runs out
    while the work goes on. sleep_due read the gear's flag, which goes dark
    for 6 to 8 s after any output (Claude's away recap, a redraw) and comes
    back after its debounce. The sleep tick looks every minute and only has
    to land in that gap once, and the stop ends the shell. Live: BG-SHELL
    relit four times in 30 minutes on one agent, count=6 baseline=1 each
    time, with the same command running throughout. The sleep now asks the
    job itself, and a command that ended leaves the agent time to act on it."""
    import time

    from PySide6.QtWidgets import QApplication

    import app.process_worker as process_worker_mod
    import app.terminal_agent as terminal_agent_mod
    from app.terminal_agent import (BG_SHELL_DEBOUNCE_S, BG_SHELL_SETTLE_S,
                                    BG_SHELL_WARMUP_S, SLEEP_AFTER_COMMAND_S)
    from app.workspace_manager import WorkspaceManager

    QApplication.instance() or QApplication([])
    mgr = WorkspaceManager()
    ws = mgr.create_workspace("SleepShell", SCRATCH_CWD)
    agent, _calls, _live = _sleepy_claude(mgr, ws.id, "Waiting", SCRATCH_CWD)
    audited = []
    agent.audit = audited.append
    root, mcp, bash, server, git = 100, 104, 108, 112, 116
    parents = {mcp: root, bash: root, server: bash, git: root}
    job = [root, mcp]
    hour = 3600.0
    fake_now = [1_000_000.0]
    saved = (time.time, process_worker_mod.process_image_path,
             terminal_agent_mod.is_shell_pid,
             terminal_agent_mod.process_parent_id)
    time.time = lambda: fake_now[0]
    process_worker_mod.process_image_path = lambda pid: ""
    terminal_agent_mod.is_shell_pid = lambda pid: pid == bash
    terminal_agent_mod.process_parent_id = lambda pid: parents.get(pid, 0)
    agent.worker.pid = lambda: root
    agent.worker.job_process_ids = lambda: list(job)
    agent._session_started = fake_now[0]

    def advance(seconds):
        """Let time pass, with the 2 s poll ticking through it."""
        end = fake_now[0] + seconds
        while fake_now[0] < end:
            fake_now[0] = min(end, fake_now[0] + 2.0)
            agent.poll_bg_shell()

    try:
        advance(BG_SHELL_WARMUP_S + BG_SHELL_SETTLE_S + 2)
        check("sleep command: the job at rest is learned, Claude's own "
              "children as overhead", agent._bg_baseline == 1
              and agent._bg_baseline_pids == {root, mcp},
              (agent._bg_baseline, agent._bg_baseline_pids))

        job[:] = [root, mcp, bash, server]   # a turn starts a long command
        advance(BG_SHELL_DEBOUNCE_S + 2)
        check("sleep command: the gear lights", agent.is_bg_shell_busy())
        advance(2 * hour)
        check("sleep command: an hour past idle it is still not due",
              not agent.sleep_due(hour))

        # Claude's recap when the user comes back: output with no turn open.
        # The poll drops the gear for it, so nothing reads it until the next
        # poll after the output ends.
        agent._mark_busy()
        agent.poll_bg_shell()
        agent._idle_timer.stop()
        agent._on_idle_timeout()
        check("sleep command: the output put the gear out (the gap)",
              not agent.is_busy() and not agent.is_bg_shell_busy())
        check("sleep command: the command still holds the sleep in the gap",
              not agent.sleep_due(hour))
        agent.poll_bg_shell()
        check("sleep command: the gear is back on the next poll, not a "
              "debounce later", agent.is_bg_shell_busy())

        # the end of a command is the very moment the agent acts on it, and
        # its reply opens no turn, so nothing has moved the idle clock
        agent._last_reply_ts = 0.0
        idle_since = agent.last_active_at()
        job[:] = [root, mcp]
        agent.poll_bg_shell()
        check("sleep command: the gear clears when the command ends",
              not agent.is_bg_shell_busy())
        check("sleep command: an agent just freed by its command gets time "
              "to react", not agent.sleep_due(hour))
        advance(SLEEP_AFTER_COMMAND_S + 2)
        check("sleep command: an agent that did not react can sleep",
              agent.last_active_at() == idle_since and agent.sleep_due(hour))

        # ...and when it does react, a silent tool can outlast the two
        # minutes, so the reply counts as activity like any other
        job[:] = [root, mcp, bash]
        advance(BG_SHELL_DEBOUNCE_S + 2)
        job[:] = [root, mcp]
        agent.poll_bg_shell()
        agent._last_input_ts = 0.0
        agent._mark_busy()              # Claude's reply, no turn open
        agent._idle_timer.stop()
        agent._on_idle_timeout()
        advance(SLEEP_AFTER_COMMAND_S + 2)
        check("sleep command: output right after a command restarts the idle "
              "clock", agent.last_active_at() > idle_since
              and not agent.sleep_due(hour))
        advance(hour)
        check("sleep command: ...for one idle period",
              agent.sleep_due(hour))

        job[:] = [root, mcp, git]       # a git a poll happens to catch
        agent.poll_bg_shell()
        check("sleep command: a git Claude runs for itself holds nothing",
              agent.sleep_due(hour))
        job[:] = [root, mcp]
        agent.poll_bg_shell()
        check("sleep command: a process gone inside the debounce is no "
              "command", agent.sleep_due(hour))

        job[:] = [root, mcp, bash]
        audited.clear()
        check("sleep command: a command no poll has seen yet holds the sleep",
              not agent.sleep_due(hour))
        check("sleep command: a second look at the same hold writes no "
              "second line", not agent.sleep_due(hour)
              and len(audited) == 1 and "SLEEP-HOLD" in audited[0]
              and "pid 108" in audited[0], audited)
        job[:] = [root, bash]
        check("sleep command: a command that replaced a resting process "
              "holds it too",
              agent._bg_baseline_pids == {root, mcp}
              and not agent.sleep_due(hour))
        job[:] = [root]
        check("sleep command: a resting process leaving is no command",
              agent.sleep_due(hour))
        audited.clear()
        job[:] = []
        check("sleep command: a job that can't be read holds the sleep, and "
              "says so", not agent.sleep_due(hour)
              and audited == ["SLEEP-HOLD agent='Waiting' job unreadable"],
              audited)
    finally:
        (time.time, process_worker_mod.process_image_path,
         terminal_agent_mod.is_shell_pid,
         terminal_agent_mod.process_parent_id) = saved


def test_sleep_only_real_commands_hold():
    """An MCP server that came up after the baseline settled, or replaced a
    resting one, kept its agent awake for good: the gear stayed lit, the
    kill menu offered the server, sleep_due read the gear, and nothing said
    why. Claude runs every command
    through a shell, so a process whose parents reach claude.exe with no
    shell on the way is claude's own. Measured on 2.1.318: the Bash tool is
    bash then bash, the PowerShell tool is cmd then powershell, and an MCP
    server is `cmd /c npx` or a direct child. A broken line still holds: it
    can be a server whose shell has exited. The other CLIs aren't known to
    use a shell, so anything extra holds for them."""
    import time

    from PySide6.QtWidgets import QApplication

    import app.process_worker as process_worker_mod
    import app.terminal_agent as terminal_agent_mod
    from app.workspace_manager import WorkspaceManager

    QApplication.instance() or QApplication([])
    mgr = WorkspaceManager()
    ws = mgr.create_workspace("SleepLines", SCRATCH_CWD)
    agent, _calls, _live = _sleepy_claude(mgr, ws.id, "Lines", SCRATCH_CWD)
    audited = []
    agent.audit = audited.append
    hour = 3600.0
    root, shell, child, grand = 100, 104, 108, 112
    parents = {}
    shells = set()
    job = [root]
    saved = (process_worker_mod.process_image_path,
             terminal_agent_mod.is_shell_pid,
             terminal_agent_mod.process_parent_id)
    process_worker_mod.process_image_path = lambda pid: ""
    terminal_agent_mod.is_shell_pid = lambda pid: pid in shells
    terminal_agent_mod.process_parent_id = lambda pid: parents.get(pid, 0)
    agent.worker.pid = lambda: root
    agent.worker.job_process_ids = lambda: list(job)
    agent._session_started = time.time() - 2 * hour
    agent._bg_baseline = 1
    agent._bg_baseline_pids = {root}

    def arrange(members, kin, shell_pids=()):
        job[:] = [root, *members]
        parents.clear()
        parents.update(kin)
        shells.clear()
        shells.update(shell_pids)

    try:
        arrange([child], {child: root})     # the late MCP server
        agent.poll_bg_shell()
        agent._bg_extra_since = time.time() - 60
        agent.poll_bg_shell()
        check("sleep lines: a late MCP server lights no gear",
              not agent.is_bg_shell_busy())
        check("sleep lines: ...isn't in the kill menu",
              agent.bg_shell_extra_pids() == [], agent.bg_shell_extra_pids())
        check("sleep lines: ...and doesn't hold the sleep",
              agent.sleep_due(hour))
        check("sleep lines: ...and it is no command to wait out",
              agent._bg_seen_ts == 0.0, agent._bg_seen_ts)
        before = agent.last_active_at()
        agent._last_input_ts = 0.0
        agent._mark_busy()
        agent._idle_timer.stop()
        agent._on_idle_timeout()
        check("sleep lines: ...so a redraw beside it is no reply",
              agent.last_active_at() == before)

        arrange([child, grand], {child: root, grand: child})
        check("sleep lines: `cmd /c npx` under claude holds nothing",
              agent.sleep_due(hour))
        holds = lambda: [a for a in audited if "SLEEP-HOLD" in a]
        check("sleep lines: nothing held, so nothing was written",
              holds() == [], audited)

        arrange([child, shell, grand], {child: root, shell: child,
                                        grand: shell}, [shell])
        check("sleep lines: the PowerShell tool's cmd, shell and command "
              "hold it", not agent.sleep_due(hour))
        check("sleep lines: ...and the line names what is running",
              len(holds()) == 1 and "commands:" in holds()[0]
              and "pid 108" not in holds()[0] and "pid 104" in holds()[0]
              and "pid 112" in holds()[0], audited)
        agent._bg_extra_since = time.time() - 60
        agent.poll_bg_shell()
        check("sleep lines: the gear lights for that, and its menu lists "
              "the command, not the cmd above it",
              agent.is_bg_shell_busy()
              and sorted(agent.bg_shell_extra_pids()) == [shell, grand],
              agent.bg_shell_extra_pids())

        arrange([shell, grand], {shell: root, grand: shell}, [shell])
        check("sleep lines: the Bash tool's shell holds it",
              not agent.sleep_due(hour))

        arrange([grand], {grand: 9999})
        check("sleep lines: a line that breaks still holds it (a server "
              "whose shell has exited)", not agent.sleep_due(hour))

        arrange([child], {child: root})
        agent.spec.provider = "gemini"
        check("sleep lines: for another CLI any extra holds it",
              not agent.sleep_due(hour))
        agent.spec.provider = "claude"
        agent._bg_seen_ts = 0.0         # the two minutes after the shell above
        check("sleep lines: for Claude that same process does not",
              agent.sleep_due(hour))
    finally:
        (process_worker_mod.process_image_path,
         terminal_agent_mod.is_shell_pid,
         terminal_agent_mod.process_parent_id) = saved


def test_sleep_spares_background_agents():
    """A background sub-agent runs inside claude.exe, so the job shows
    nothing, and it is silent on the card, so a stop ended it with no sign.
    Claude's own record is <agent>.meta.json, which gets `"finished":true`
    when one ends. An unfinished one needs an end too, since a crash leaves
    it unfinished for good, and that end has to outlast the 5-hour plan
    limit: one real sub-agent sat 7036 s on it, then carried on."""
    import json
    import time

    from PySide6.QtWidgets import QApplication

    from app import transcripts
    from app.transcripts import SUBAGENT_SILENT_S
    from app.workspace_manager import WorkspaceManager

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-subagents-"))
    grace = 120.0
    hour = 3600.0
    now = time.time()
    since = now - 7 * hour              # this launch started 7 h ago

    def sub_agent(parent, agent_id, age, meta, folder="subagents"):
        where = Path(os.path.splitext(parent)[0]) / folder
        where.mkdir(parents=True, exist_ok=True)
        body = where / f"agent-{agent_id}.jsonl"
        body.write_text('{"type":"user"}\n', encoding="utf-8")
        os.utime(body, (now - age, now - age))
        if isinstance(meta, str):
            (where / f"agent-{agent_id}.meta.json").write_text(
                meta, encoding="utf-8")
        elif meta is not None:
            (where / f"agent-{agent_id}.meta.json").write_text(
                json.dumps(meta), encoding="utf-8")

    def found(number, age, meta, **kw):
        parent = str(tmp / f"conv{number}.jsonl")
        sub_agent(parent, "a1", age, meta, **kw)
        return transcripts.working_subagents(parent, since, now, grace)

    running = {"description": "scan the leads", "requestShape": "background"}
    done = {**running, "finished": True}
    try:
        check("sub-agents: one at work is named by its description",
              found(1, 60, running) == ["scan the leads"])
        check("sub-agents: one that finished long ago is not",
              found(2, 600, done) == [])
        check("sub-agents: one that just finished is, since Claude answers "
              "it with no submit", found(3, 30, done) == ["scan the leads"])
        check("sub-agents: two hours silent on a plan limit still counts",
              found(4, 2 * hour, running) == ["scan the leads"])
        check("sub-agents: longer than that limit's window does not, so a "
              "crash can't hold it for good",
              found(5, SUBAGENT_SILENT_S + 1, running) == [],
              SUBAGENT_SILENT_S)
        earlier = str(tmp / "conv6.jsonl")
        sub_agent(earlier, "a1", 2 * hour, running)
        check("sub-agents: unfinished from before this launch is dead",
              transcripts.working_subagents(earlier, now - hour, now, grace)
              == [])
        check("sub-agents: an older Claude's meta with no `finished` key "
              "reads as at work", found(7, 60, {"description": "old"})
              == ["old"])
        check("sub-agents: no meta at all reads as at work, by its id",
              found(8, 60, None) == ["a1"])
        check("sub-agents: a broken meta reads as at work",
              found(9, 60, "{not json") == ["a1"])
        check("sub-agents: Claude 2.1.317's deeper folders are searched",
              found(10, 60, running, folder="subagents/workflows/w1")
              == ["scan the leads"])
        check("sub-agents: a conversation without any has none",
              transcripts.working_subagents(str(tmp / "none.jsonl"), since,
                                            now, grace) == [])
        check("sub-agents: a path that is no transcript has none",
              transcripts.working_subagents(str(tmp / "none"), since, now,
                                            grace) == [])

        mgr = WorkspaceManager()
        ws = mgr.create_workspace("SleepSub", SCRATCH_CWD)
        agent, _calls, _live = _sleepy_claude(mgr, ws.id, "Parent", SCRATCH_CWD)
        audited = []
        agent.audit = audited.append
        agent._session_started = now - 3 * hour
        parent = transcripts.transcript_path(SCRATCH_CWD,
                                             agent.spec.session_id)
        check("sub-agents: the agent starts due", agent.sleep_due(hour))
        sub_agent(parent, "b2", 2 * hour, running)
        check("sub-agents: a silent one past the idle hours holds the sleep",
              not agent.sleep_due(hour))
        check("sub-agents: ...and the log says which",
              audited == ["SLEEP-HOLD agent='Parent' sub-agents: "
                          "['scan the leads']"], audited)
        agent.poll_bg_shell()
        agent._note_conversation()
        agent.spec.session_id = "5ee9a6e7-0000-4000-8000-00000000000d"
        agent.poll_bg_shell()
        agent._note_conversation()
        check("sub-agents: /clear moves the pin, and the work outlives it",
              not agent.sleep_due(hour) and len(agent._launch_files) == 2)
        sub_agent(parent, "b2", 2 * hour, done)
        check("sub-agents: its finish frees the agent", agent.sleep_due(hour))

        saved = transcripts.working_subagents
        transcripts.working_subagents = lambda *a: 1 / 0
        try:
            audited.clear()
            check("sub-agents: a check that raises holds the sleep",
                  not agent.sleep_due(hour))
            check("sub-agents: ...and says so",
                  len(audited) == 1 and "check failed" in audited[0], audited)
        finally:
            transcripts.working_subagents = saved

        real_getmtime = transcripts.os.path.getmtime

        def denied(name):
            # the patch is process-wide, so only this test's own files fail
            if str(name).startswith(os.path.dirname(parent)):
                raise PermissionError(13, "locked", name)
            return real_getmtime(name)

        transcripts.os.path.getmtime = denied
        try:
            check("sub-agents: a transcript it can't read holds the sleep",
                  not agent.sleep_due(hour))
        finally:
            transcripts.os.path.getmtime = real_getmtime
        agent.spec.provider = "openai"
        sub_agent(parent, "b2", 2 * hour, running)
        check("sub-agents: only Claude writes these",
              agent.sleep_due(hour))
        agent.spec.provider = "claude"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.rmtree(os.path.dirname(transcripts.transcript_path(
            SCRATCH_CWD, "x")), ignore_errors=True)


def _iso(when):
    import datetime
    return datetime.datetime.fromtimestamp(
        when, datetime.timezone.utc).isoformat().replace("+00:00", "Z")


def _tool_call(when, name, args, call_id, sidechain=False):
    """A tool call as Claude writes it to the transcript (measured)."""
    import json
    return json.dumps({
        "type": "assistant", "timestamp": _iso(when), "isSidechain": sidechain,
        "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": call_id, "name": name, "input": args}]},
    }, separators=(",", ":")) + "\n"


def _tool_answer(call_id, result, is_error=False):
    import json
    block = {"tool_use_id": call_id, "type": "tool_result",
             "content": "Scheduled it."}
    if is_error:
        block["is_error"] = True
    return json.dumps({
        "type": "user", "toolUseResult": result,
        "message": {"role": "user", "content": [block]},
    }, separators=(",", ":")) + "\n"


def test_sleep_spares_timers():
    """Claude keeps cron jobs and `/loop` wakeups in memory only, so a sleep
    lost them for good and silently. CronCreate's docs: "the job is gone
    when Claude exits", and `durable` has no effect. A one-shot job holds
    until the fire time Claude recorded, a recurring one until its 7-day
    expiry, and a wakeup until its delay is up. What an earlier run set is
    already gone."""
    import time

    from PySide6.QtWidgets import QApplication

    from app import transcripts
    from app.transcripts import CRON_EXPIRE_S
    from app.workspace_manager import WorkspaceManager

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-timers-"))
    grace = 120.0
    hour = 3600.0
    now = time.time()
    since = now - hour
    made = now - 60
    count = [0]

    def pending(*lines, at=None, launch=since):
        count[0] += 1
        path = tmp / f"conv{count[0]}.jsonl"
        path.write_text("".join(lines), encoding="utf-8")
        return transcripts.pending_timers(str(path), 0, launch,
                                          now if at is None else at, grace)

    once = _tool_call(made, "CronCreate", {"cron": "37 11 20 12 *",
                                           "prompt": "x", "recurring": False},
                      "t1")
    once_done = _tool_answer("t1", {"id": "cd5ec5e5", "recurring": False,
                                    "durable": False,
                                    "nextFireAt": (now + 5 * hour) * 1000})
    every = _tool_call(made, "CronCreate", {"cron": "23 */6 * * *",
                                            "prompt": "x"}, "t2")
    every_done = _tool_answer("t2", {"id": "7e6e5c3f", "recurring": True,
                                     "durable": False,
                                     "nextFireAt": (now + hour) * 1000})
    wake = (_tool_call(made, "ScheduleWakeup", {"delaySeconds": 1800,
                                                "prompt": "x"}, "t3")
            + _tool_answer("t3", {}))
    try:
        check("timers: a one-shot job holds until it fires",
              pending(once, once_done) == ["cron cd5ec5e5"])
        check("timers: ...and a little past that",
              pending(once, once_done, at=now + 5 * hour + grace - 1)
              == ["cron cd5ec5e5"])
        check("timers: ...then no longer",
              pending(once, once_done, at=now + 5 * hour + grace + 1) == [])
        check("timers: a recurring job holds past its next fire",
              pending(every, every_done, at=now + 3 * hour)
              == ["cron 7e6e5c3f"])
        check("timers: ...until its 7 days are up",
              pending(every, every_done, at=made + CRON_EXPIRE_S + 1) == [])
        check("timers: a deleted job holds nothing",
              pending(every, every_done,
                      _tool_call(made + 5, "CronDelete", {"id": "7e6e5c3f"},
                                 "t4"),
                      _tool_answer("t4", {"id": "7e6e5c3f"})) == [])
        check("timers: a job from before this launch is already gone",
              pending(every, every_done, launch=now) == [])
        check("timers: a failed create holds nothing",
              pending(every, _tool_answer("t2", "bad cron", is_error=True))
              == [])
        check("timers: a denied delete leaves the job alive",
              pending(every, every_done,
                      _tool_call(made + 5, "CronDelete", {"id": "7e6e5c3f"},
                                 "t4"),
                      _tool_answer("t4", "no", is_error=True))
              == ["cron 7e6e5c3f"])
        check("timers: a delete with no answer yet leaves it alive too",
              pending(every, every_done,
                      _tool_call(made + 5, "CronDelete", {"id": "7e6e5c3f"},
                                 "t4")) == ["cron 7e6e5c3f"])
        check("timers: a delete with a nonsense id doesn't raise",
              pending(every, every_done,
                      _tool_call(made + 5, "CronDelete", {"id": ["a", "b"]},
                                 "t4"),
                      _tool_answer("t4", "no")) == ["cron 7e6e5c3f"])
        check("timers: a sub-agent's job in this file lives in this process",
              pending(_tool_call(made, "CronCreate", {"cron": "1 2 3 4 *"},
                                 "t5", sidechain=True),
                      _tool_answer("t5", {"id": "side1234", "recurring": True,
                                          "nextFireAt": now * 1000}))
              == ["cron side1234"])
        check("timers: a record with no time still counts, by the file's",
              pending(every.replace('"timestamp"', '"timestampX"'),
                      every_done) == ["cron 7e6e5c3f"])
        check("timers: a result it can't read still holds, by the schedule",
              pending(every, _tool_answer("t2", "a new shape"))
              == ["cron 23 */6 * * *"])
        check("timers: a mention of the tool is no job",
              pending('{"type":"attachment","x":"\\"name\\":\\"CronCreate\\"",'
                      '"name":"CronCreate"}\n', "not json\n") == [])

        check("timers: a wakeup holds until its delay is up",
              pending(wake, at=now + 1000) == ["wakeup"])
        check("timers: ...and a little past that",
              pending(wake, at=made + 1800 + grace - 1) == ["wakeup"])
        check("timers: ...then no longer",
              pending(wake, at=made + 1800 + grace + 1) == [])
        check("timers: the loop's own stop ends it", pending(
            wake, _tool_call(made + 5, "ScheduleWakeup", {"stop": True},
                             "t6"), _tool_answer("t6", {})) == [])
        check("timers: the newest wakeup replaces the last", pending(
            wake, _tool_call(made + 5, "ScheduleWakeup",
                             {"delaySeconds": 60}, "t7"),
            _tool_answer("t7", {}), at=now + 1000) == [])
        check("timers: a failed replacement leaves the wakeup alive", pending(
            wake, _tool_call(made + 5, "ScheduleWakeup",
                             {"delaySeconds": 60}, "t7"),
            _tool_answer("t7", "no", is_error=True), at=now + 1000)
            == ["wakeup"])
        check("timers: so does a failed stop", pending(
            wake, _tool_call(made + 5, "ScheduleWakeup", {"stop": True}, "t6"),
            _tool_answer("t6", "no", is_error=True)) == ["wakeup"])
        check("timers: a wakeup with no result yet counts", pending(
            _tool_call(made, "ScheduleWakeup", {"delaySeconds": 1800}, "t3"),
            at=now + 1000) == ["wakeup"])
        check("timers: a stop with no result yet ends nothing", pending(
            wake, _tool_call(made + 5, "ScheduleWakeup", {"stop": True},
                             "t6")) == ["wakeup"])
        check("timers: a failed wakeup holds nothing", pending(
            _tool_call(made, "ScheduleWakeup", {"delaySeconds": 1800}, "t3"),
            _tool_answer("t3", "no", is_error=True)) == [])
        check("timers: a wakeup from before this launch is gone",
              pending(wake, launch=now) == [])
        check("timers: no file means none",
              transcripts.pending_timers(str(tmp / "nope.jsonl"), 0, since,
                                         now, grace) == [])
        locked = tmp / "locked.jsonl"
        locked.mkdir()                  # exists, and open() is refused
        check("timers: a transcript it can't read counts",
              transcripts.pending_timers(str(locked), 0, since, now, grace)
              == ["unreadable locked.jsonl"])

        split = tmp / "split.jsonl"
        split.write_text(every + every_done, encoding="utf-8")
        check("timers: reading starts where the launch found the file",
              transcripts.pending_timers(str(split), len(every + every_done),
                                         since, now, grace) == [])
        with open(split, "a", encoding="utf-8") as fh:
            fh.write(once + once_done)
        check("timers: ...so only this launch's lines are read",
              transcripts.pending_timers(str(split), len(every + every_done),
                                         since, now, grace)
              == ["cron cd5ec5e5"])

        parent = tmp / "family.jsonl"
        parent.write_text("", encoding="utf-8")
        kid = tmp / "family" / "subagents" / "agent-k1.jsonl"
        kid.parent.mkdir(parents=True)
        kid.write_text(every + every_done, encoding="utf-8")
        check("timers: a sub-agent's own transcript counts",
              transcripts.pending_timers(str(parent), 0, since, now, grace)
              == ["cron 7e6e5c3f"])
        with open(parent, "a", encoding="utf-8") as fh:
            fh.write(_tool_call(made + 5, "CronDelete", {"id": "7e6e5c3f"},
                                "t8") + _tool_answer("t8", {"id": "7e6e5c3f"}))
        check("timers: ...and its job can be deleted from the conversation",
              transcripts.pending_timers(str(parent), 0, since, now, grace)
              == [])
        old = time.time() - 2 * hour
        os.utime(kid, (old, old))
        check("timers: a sub-agent of an earlier launch is gone",
              transcripts.pending_timers(str(parent), 0, since, now, grace)
              == [])

        path = tmp / "growing.jsonl"
        path.write_text(once + once_done, encoding="utf-8")
        first = transcripts.pending_timers(str(path), 0, since, now, grace)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(_tool_call(made + 5, "CronDelete", {"id": "cd5ec5e5"},
                                "t8") + _tool_answer("t8", {"id": "cd5ec5e5"}))
        check("timers: a transcript that grew is read again",
              first == ["cron cd5ec5e5"] and transcripts.pending_timers(
                  str(path), 0, since, now, grace) == [])

        mgr = WorkspaceManager()
        ws = mgr.create_workspace("SleepTimers", SCRATCH_CWD)
        agent, _calls, _live = _sleepy_claude(
            mgr, ws.id, "Timed", SCRATCH_CWD,
            sid="5ee9a6e7-0000-4000-8000-00000000000c")
        audited = []
        agent.audit = audited.append
        agent._session_started = now - 3 * hour
        file = Path(transcripts.transcript_path(SCRATCH_CWD,
                                                agent.spec.session_id))
        file.parent.mkdir(parents=True, exist_ok=True)
        # a job set in this conversation before this launch died with the
        # last child: the launch reads on from where the file ended
        file.write_text(every + every_done, encoding="utf-8")
        agent._launch_files = {}
        agent._note_conversation(launch=True)
        check("timers: a job in the conversation before this launch holds "
              "nothing", agent.sleep_due(hour) and audited == [], audited)
        file.write_text(once + once_done, encoding="utf-8")
        agent._launch_files = {}
        check("timers: a job set this launch holds the sleep",
              not agent.sleep_due(hour))
        check("timers: ...and the log says which",
              audited == ["SLEEP-HOLD agent='Timed' timers: "
                          "['cron cd5ec5e5']"], audited)
        file.write_text(once + once_done + _tool_call(
            made + 5, "CronDelete", {"id": "cd5ec5e5"}, "t9")
            + _tool_answer("t9", {"id": "cd5ec5e5"}), encoding="utf-8")
        check("timers: its delete frees the agent", agent.sleep_due(hour))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.rmtree(os.path.dirname(transcripts.transcript_path(
            SCRATCH_CWD, "x")), ignore_errors=True)


def test_scheduled_message_wakes_sleeping_agent():
    """A message scheduled for an agent asleep to free memory wakes it when
    it comes due, and goes in once the resumed prompt is up. Only an agent
    with a message due wakes, one per tick, so a batch due together boots
    staggered. A message already past the give-up wakes nothing: it would
    go MISSED before the boot finished."""
    import time

    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication

    from app.session_store import SessionStore
    from app.terminal_agent import AgentStatus
    from app.widgets.main_window import SCHEDULE_GIVE_UP_S
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-sched-wake-"))
    win = create_main_window(SessionStore(path=tmp / "s.json"))
    win.show(); pump(120)
    wws = win.manager.workspaces[0]
    sent = {}

    def sleeper(name, n):
        agent, calls, live = _sleepy_claude(
            win.manager, wws.id, name, SCRATCH_CWD,
            sid=f"5ee9a6e7-0000-4000-8000-0000000005{n:02d}")
        live["on"] = False
        agent._set_status(AgentStatus.EXITED_OK)
        # put_to_sleep's arming, minus the transcript check: the pinned
        # conversation is taken as there
        agent.spec.resume = True
        agent._verify_resume_target = False
        agent.mark_asleep()
        sent[name] = []

        def nudge(text, on_done=None, deadline=0.0):
            if not (agent._prompt_ready and live["on"]):
                return False
            sent[name].append(text)
            if on_done is not None:     # the Enter goes in after the return
                QTimer.singleShot(0, lambda: on_done(True))
            return True
        agent.nudge = nudge
        return agent, calls, live

    now = time.time()
    first, fcalls, flive = sleeper("Due first", 1)
    second, scalls, slive = sleeper("Due second", 2)
    late, lcalls, _ll = sleeper("Long overdue", 3)
    later, tcalls, _tl = sleeper("Due tomorrow", 4)
    first.schedule_message("carry on", now - 2)
    second.schedule_message("and you", now - 1)
    late.schedule_message("too late", now - SCHEDULE_GIVE_UP_S - 60)
    later.schedule_message("tomorrow", now + 86400)
    check("sched wake: all four start asleep",
          all(a.is_asleep() for a in (first, second, late, later)))
    audits = []
    win._schedule_audit = audits.append

    win._tick_schedules()
    check("sched wake: a due message wakes its agent, one per tick",
          fcalls == ["start"] and scalls == [] and not first.is_asleep()
          and second.is_asleep(), (fcalls, scalls))
    check("sched wake: nothing is typed before the prompt is up",
          sent["Due first"] == [] and first.pending_scheduled())
    check("sched wake: a message past the give-up wakes nothing",
          lcalls == [] and late.is_asleep()
          and late.missed_scheduled(), lcalls)
    check("sched wake: an agent with nothing due sleeps on",
          tcalls == [] and later.is_asleep())

    # the resumed child is up at its prompt
    flive["on"] = True
    first._set_status(AgentStatus.RUNNING)
    first._prompt_ready = True
    win._card_for_agent(first.id).terminal.feed("\x1b[2J\x1b[H\u276f\xa0")
    win._tick_schedules()
    pump(20)            # the Enter's outcome comes after the tick
    check("sched wake: the next tick delivers into the woken agent",
          sent["Due first"] == ["carry on"]
          and not first.pending_scheduled(), sent["Due first"])
    check("sched wake: ...and wakes the next agent with a message due",
          scalls == ["start"] and not second.is_asleep(), scalls)
    check("sched wake: each wake is audited",
          [ln.split(" late=")[0] for ln in audits
           if ln.startswith("WAKE")]
          == ["WAKE agent=Due first", "WAKE agent=Due second"], audits)
    check("sched wake: the far-off message still sleeps",
          tcalls == [] and later.is_asleep() and later.pending_scheduled())

    for a in list(wws.agents):
        win._close_agent(wws.id, a.id)
    win.close(); pump(120)
    shutil.rmtree(tmp, ignore_errors=True)


def test_sleep_at_launch():
    """With both Free up RAM switches on, a launch leaves an agent that was
    idle for the hours at close asleep. Either switch off, or a session with
    no recorded activity, and it resumes as it always did. One already
    asleep at close stays asleep whatever the switches say: turning either
    off once resumed every sleeping agent at the next launch."""
    import time

    from PySide6.QtWidgets import QApplication

    from app.session_store import SessionStore
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-sleeplaunch-"))
    win = create_main_window(SessionStore(path=tmp / "s.json"))
    win.show(); pump(120)
    ws = win.manager.workspaces[0]
    now = time.time()
    cases = {}
    for i, (name, last) in enumerate((("Old", now - 6 * 3600),
                                      ("Fresh", now - 60),
                                      ("Unknown", 0.0))):
        agent, calls, live = _sleepy_claude(
            win.manager, ws.id, name, SCRATCH_CWD,
            sid=f"5ee9a6e7-0000-4000-8000-00000000001{i}")
        live["on"] = False
        agent._set_status(agent.status.IDLE)
        agent._prompt_ready = False
        agent.restore_last_active(last)
        agent._session_started = 0.0
        agent.autostart_on_restore = True
        agent.spec.resume = True
        cases[name] = (agent, calls)

    # slept at close after 2 hours, then the hours went up to 5
    agent, calls, live = _sleepy_claude(
        win.manager, ws.id, "Slept", SCRATCH_CWD,
        sid="5ee9a6e7-0000-4000-8000-000000000019")
    live["on"] = False
    agent._set_status(agent.status.IDLE)
    agent.restore_last_active(now - 2 * 3600)
    agent.restored_asleep = True
    agent.autostart_on_restore = True
    cases["Slept"] = (agent, calls)
    win._sleep_hours = 5

    def launch(idle_on, startup_on):
        for agent, calls in cases.values():
            calls.clear()
            agent._asleep = False
            agent._session_started = 0.0
        win._sleep_idle, win._sleep_at_startup = idle_on, startup_on
        win.autostart_active_workspace()
        pump(50)
        return {n: (a.is_asleep(), list(c)) for n, (a, c) in cases.items()}

    got = launch(True, True)
    check("sleep launch: the agent idle past the hours stays asleep",
          got["Old"] == (True, []), got)
    check("sleep launch: a recently active agent resumes",
          got["Fresh"] == (False, ["start"]), got)
    check("sleep launch: no recorded activity resumes as before",
          got["Unknown"] == (False, ["start"]), got)
    check("sleep launch: asleep at close stays asleep though the hours "
          "went up since", got["Slept"] == (True, []), got)
    card = win._pages[ws.id].card_for(cases["Old"][0].id)
    check("sleep launch: its card shows the sleep screen",
          not card.sleep_screen.isHidden() and card.overlay.isHidden())
    got = launch(True, False)
    resumed = {n: (False, ["start"]) for n in ("Old", "Fresh", "Unknown")}
    check("sleep launch: startup switch off resumes every running agent, "
          "never one asleep at close",
          got == {**resumed, "Slept": (True, [])}, got)
    for startup_on in (True, False):
        got = launch(False, startup_on)
        check(f"sleep launch: sleep switch off, startup {startup_on}: the "
              f"same", got == {**resumed, "Slept": (True, [])}, got)
    slept = cases["Slept"][0]
    rec = win.manager._agent_dict(slept)
    check("sleep launch: ...and it saves as asleep for the launch after",
          rec["asleep"] is True and rec["running"] is True, rec)
    slept.spec.to_dict = lambda: 1 / 0
    rec = win.manager._agent_dict_safe(slept)
    del slept.spec.to_dict
    check("sleep launch: ...also in the degraded record",
          rec["asleep"] is True and rec["running"] is True, rec)
    win.top_bar.sleep_idle_btn.click()
    win.top_bar.sleep_idle_btn.click()
    check("sleep launch: flipping the switch leaves it asleep",
          slept.is_asleep() and cases["Slept"][1] == [])
    slept.start()
    check("sleep launch: waking it by hand ends that for good",
          not slept.is_asleep()
          and win.manager._agent_dict(slept)["asleep"] is False)
    win._sleep_idle = False
    for a in list(ws.agents):
        win._close_agent(ws.id, a.id)
    win.close(); pump(120)
    shutil.rmtree(tmp, ignore_errors=True)


def _grok_fixture(sid: str, cwd: str, summary: dict | None = None,
                  signals: dict | None = None, events: list | None = None):
    """A Grok session the way grok 1.0.92 writes it, under the sandbox's
    ~/.grok: sessions/<quoted cwd>/<sid>/ with summary.json, signals.json
    and events.jsonl, plus the model catalog. Returns the session folder."""
    import json
    import urllib.parse
    from app import transcripts

    home = Path(transcripts.grok_home())
    folder = home / "sessions" / urllib.parse.quote(cwd, safe="") / sid
    folder.mkdir(parents=True, exist_ok=True)
    (home / "models_cache.json").write_text(json.dumps({"models": {
        "grok-4.7": {"info": {"id": "grok-4.7", "name": "Grok 4.7",
                              "reasoning_effort": "high"}},
        "grok-4.6": {"info": {"id": "grok-4.6", "name": "Grok 4.6",
                              "reasoning_effort": "medium"}}}}),
        encoding="utf-8")
    if summary is not None:
        (folder / "summary.json").write_text(
            json.dumps({"info": {"id": sid, "cwd": cwd}, **summary}),
            encoding="utf-8")
    if signals is not None:
        (folder / "signals.json").write_text(json.dumps(signals),
                                             encoding="utf-8")
    if events is not None:
        (folder / "events.jsonl").write_text(
            "".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    return folder


def _grok_forget_caches():
    """The readers cache by path and (mtime, size); a test that rewrites a
    file within one tick of the clock must not read the old parse."""
    from app import transcripts
    transcripts._GROK_DIRS.clear()
    transcripts._GROK_MISSES.clear()
    transcripts._GROK_JSON_CACHE.clear()
    transcripts._GROK_MODE_CACHE.clear()


def test_grok_cards_are_pinned():
    """A Grok card owns one conversation like a Claude card (grok 1.0.92):
    a fresh start mints an id and launches with --session-id, a restore
    reopens it with --resume <id>, and a pin grok never wrote starts fresh
    instead of failing. A card saved before pinning still resumes with
    --continue, but never while a folder-mate holds a pin of its own, whose
    conversation may be the folder's newest. Pinned cards may sleep."""
    from PySide6.QtWidgets import QApplication
    from app import transcripts
    from app.process_worker import AgentKind, build_spec
    from app.workspace_manager import WorkspaceManager

    QApplication.instance() or QApplication([])
    _grok_forget_caches()
    mgr = WorkspaceManager()
    ws = mgr.create_workspace("Grok pins", SCRATCH_CWD)
    seen, notices = {}, []
    a = mgr.add_terminal(ws.id, build_spec(AgentKind.GROK, "P1",
                                           cwd=SCRATCH_CWD, pty=True),
                         autostart=False)
    _recording(a, seen, notices)
    a.start()
    sid = a.spec.session_id
    check("grok-pin: a fresh start mints its own id",
          transcripts.is_grok_session_id(sid), sid)
    check("grok-pin: ...and launches grok with --session-id <id>",
          seen["P1"][seen["P1"].index("--session-id") + 1] == sid
          and "--continue" not in seen["P1"], seen["P1"])
    check("grok-pin: a pinned card may sleep", a.can_sleep())

    # restore of a conversation grok wrote: --resume <that id>
    _grok_fixture(sid, SCRATCH_CWD, summary={"session_summary": "x"})
    from app.process_worker import WorkerState
    a.worker._set_state(WorkerState.DEAD)
    a.spec.resume, a._verify_resume_target = True, True
    seen.clear()
    a.start()
    check("grok-pin: a restore reopens its own conversation by id",
          seen["P1"][seen["P1"].index("--resume") + 1] == sid
          and a.spec.session_id == sid, seen["P1"])

    # a pin grok never wrote (closed before its first frame) starts fresh
    b = mgr.add_terminal(ws.id, build_spec(AgentKind.GROK, "P2",
                                           cwd=SCRATCH_CWD, pty=True),
                         autostart=False)
    _recording(b, seen, notices)
    ghost = "deadbeef-0000-4000-8000-000000000000"
    b.spec.session_id = ghost
    b.spec.resume, b._verify_resume_target = True, True
    b.start()
    check("grok-pin: a pin with no saved conversation starts fresh",
          "--resume" not in seen["P2"] and b.spec.session_id != ghost
          and seen["P2"][seen["P2"].index("--session-id") + 1]
          == b.spec.session_id, seen["P2"])
    check("grok-pin: ...and says so on its card",
          any(n == "P2" and "no saved conversation" in t
              for n, t in notices), notices)

    # a card from before pinning, beside a pinned folder-mate that is not
    # running: --continue could open the mate's conversation
    a.worker._set_state(WorkerState.DEAD)
    b.worker._set_state(WorkerState.DEAD)
    old = mgr.add_terminal(ws.id, build_spec(AgentKind.GROK, "Legacy",
                                             cwd=SCRATCH_CWD, pty=True),
                           autostart=False)
    _recording(old, seen, notices)
    a._started_this_run = b._started_this_run = False
    old.spec.resume, old._verify_resume_target = True, True
    old.start()
    check("grok-pin: an unpinned card beside a pinned folder-mate starts "
          "fresh instead of --continue",
          "--continue" not in seen["Legacy"]
          and "--session-id" in seen["Legacy"], seen["Legacy"])

    # Restart is a new conversation with a new id, never the old one
    restarted = []
    a.worker.restart = lambda: restarted.append(a.spec.effective_args())
    before = a.spec.session_id
    a.restart()
    check("grok-pin: Restart mints a new id and declares it",
          restarted and a.spec.session_id != before
          and restarted[0][restarted[0].index("--session-id") + 1]
          == a.spec.session_id, restarted)
    _grok_forget_caches()


def test_grok_header_follows_the_session():
    """A Grok card's header shows what grok writes for its conversation:
    the title from summary.json, the model by its catalog name with the
    reasoning effort, auto-approve from events.jsonl, and the context in
    use from signals.json. A new card shows grok's own defaults before
    grok has written anything."""
    import json
    from PySide6.QtWidgets import QApplication
    from app import transcripts
    from app.process_worker import AgentKind, build_spec
    from app.workspace_manager import WorkspaceManager

    QApplication.instance() or QApplication([])
    _grok_forget_caches()
    home = Path(transcripts.grok_home())
    home.mkdir(parents=True, exist_ok=True)
    sid = "0a0a0a0a-1111-4222-8333-555555555555"
    folder = _grok_fixture(
        sid, SCRATCH_CWD,
        summary={"session_summary": "Add Grok usage pills",
                 "generated_title": "ignored", "current_model_id": "grok-4.7",
                 "reasoning_effort": "high", "context_window": 500000},
        signals={"contextTokensUsed": 246280, "contextWindowTokens": 500000},
        events=[{"type": "turn_started", "yolo_mode": False},
                {"type": "phase_changed", "phase": "streaming_text"},
                {"type": "yolo_toggled", "enabled": True}])
    (home / "settings_cache.json").write_text(json.dumps({"payload": json.dumps(
        {"settings": {"default_model": "grok-4.6"}})}), encoding="utf-8")
    (home / "config.toml").write_text('[ui]\npermission_mode = "default"\n',
                                      encoding="utf-8")

    mgr = WorkspaceManager()
    ws = mgr.create_workspace("Grok header", SCRATCH_CWD)
    fresh = mgr.add_terminal(ws.id, build_spec(AgentKind.GROK, "New",
                                               cwd=SCRATCH_CWD, pty=True),
                             autostart=False)
    check("grok-header: a new card shows grok's default model and effort",
          fresh.model_badge() == "Grok 4.6 · medium", fresh.model_badge())

    a = mgr.add_terminal(ws.id, build_spec(AgentKind.GROK, "G",
                                           cwd=SCRATCH_CWD, pty=True),
                         autostart=False)
    a.spec.session_id = sid
    a.is_running = lambda: True
    mgr.refresh_ai_titles()
    mgr.refresh_model_effort()
    check("grok-header: the title is grok's session summary",
          a.summary() == "Add Grok usage pills", a.summary())
    check("grok-header: model by its catalog name, effort and auto-approve",
          a.model_badge() == "Grok 4.7 · high · auto-approve",
          a.model_badge())
    check("grok-header: the context badge reads signals.json",
          a.token_badge() == "49% of 500K", a.token_badge())

    # auto-approve switched off, and a /model change
    (folder / "events.jsonl").write_text(
        json.dumps({"type": "yolo_toggled", "enabled": False}) + "\n"
        + json.dumps({"type": "turn_started", "yolo_mode": False}) + "\n",
        encoding="utf-8")
    summary = json.loads((folder / "summary.json").read_text("utf-8"))
    summary.update(current_model_id="grok-4.6-unlisted",
                   reasoning_effort="low")
    (folder / "summary.json").write_text(json.dumps(summary), "utf-8")
    _grok_forget_caches()
    mgr.refresh_model_effort()
    check("grok-header: follows /model and the toggle going off; a model "
          "the catalog doesn't know shows by its id",
          a.model_badge() == "grok-4.6-unlisted · low", a.model_badge())

    # a stopped card keeps its title but reads no live state
    b = mgr.add_terminal(ws.id, build_spec(AgentKind.GROK, "Stopped",
                                           cwd=SCRATCH_CWD, pty=True),
                         autostart=False)
    b.spec.session_id = sid
    mgr.refresh_ai_titles()
    check("grok-header: a stopped card shows its title, no context badge",
          b.summary() == "Add Grok usage pills" and b.token_badge() == "",
          (b.summary(), b.token_badge()))
    # a long turn: thousands of phase rows after the newest mode record,
    # read cold (a relaunch), then a toggle appended
    noise = json.dumps({"type": "phase_changed",
                        "phase": "streaming_reasoning"}) + "\n"
    (folder / "events.jsonl").write_text(
        json.dumps({"type": "yolo_toggled", "enabled": True}) + "\n"
        + noise * 6000, encoding="utf-8")
    _grok_forget_caches()
    mgr.refresh_model_effort()
    check("grok-header: auto-approve is found far above the end of a long "
          "turn", a.model_badge().endswith("auto-approve"), a.model_badge())
    with open(folder / "events.jsonl", "a", encoding="utf-8") as fh:
        fh.write(noise * 10 + json.dumps({"type": "yolo_toggled",
                                         "enabled": False}) + "\n")
    mgr.refresh_model_effort()
    check("grok-header: ...and a toggle appended later turns it off",
          not a.model_badge().endswith("auto-approve"), a.model_badge())
    # a poll that lands while grok is halfway through writing a toggle
    row = json.dumps({"type": "yolo_toggled", "enabled": True}) + "\n"
    with open(folder / "events.jsonl", "a", encoding="utf-8") as fh:
        fh.write(row[:20])
    mgr.refresh_model_effort()
    with open(folder / "events.jsonl", "a", encoding="utf-8") as fh:
        fh.write(row[20:])
    mgr.refresh_model_effort()
    check("grok-header: a toggle row read half-written counts once whole",
          a.model_badge().endswith("auto-approve"), a.model_badge())
    flagged = mgr.add_terminal(ws.id, build_spec(
        AgentKind.GROK, "Flagged", cwd=SCRATCH_CWD, pty=True,
        args=["--always-approve"]), autostart=False)
    check("grok-header: a card launched with --always-approve says so "
          "before grok writes anything",
          flagged.model_badge().endswith("auto-approve"),
          flagged.model_badge())
    check("grok-header: a session id that is a path finds no folder",
          transcripts.grok_session_dir("..") == ""
          and transcripts.latest_grok_state("../x") == ("", "", "", "", 0, 0))
    (home / "config.toml").unlink()
    (home / "settings_cache.json").unlink()
    shutil.rmtree(home / "sessions", ignore_errors=True)
    _grok_forget_caches()


def test_grok_pin_follows_the_live_session():
    """A running Grok card is repinned to the session its own grok process
    is on, as grok's active_sessions.json lists it by process id: a /new or
    /load in the TUI, or a card from before pinning. Never onto a
    folder-mate's pin, and not while a Restart's new child has yet to
    start (the outgoing grok still lists the old id)."""
    import json
    import time
    from PySide6.QtWidgets import QApplication
    from app import transcripts
    from app.process_worker import AgentKind, build_spec
    from app.workspace_manager import WorkspaceManager

    QApplication.instance() or QApplication([])
    _grok_forget_caches()
    home = Path(transcripts.grok_home())
    home.mkdir(parents=True, exist_ok=True)
    active = home / "active_sessions.json"
    mgr = WorkspaceManager()
    ws = mgr.create_workspace("Grok live", SCRATCH_CWD)
    a = mgr.add_terminal(ws.id, build_spec(AgentKind.GROK, "L1",
                                           cwd=SCRATCH_CWD, pty=True),
                         autostart=False)
    b = mgr.add_terminal(ws.id, build_spec(AgentKind.GROK, "L2",
                                           cwd=SCRATCH_CWD, pty=True),
                         autostart=False)
    first = "1a1a1a1a-1111-4222-8333-666666666666"
    moved = "2b2b2b2b-1111-4222-8333-777777777777"
    a.spec.session_id, b.spec.session_id = first, ""
    a.is_running = b.is_running = lambda: True
    a.worker.pid = lambda: 4242
    b.worker.pid = lambda: 4343
    a._session_started = a._run_started_at = time.time()
    b._session_started = b._run_started_at = time.time()
    replaced = []
    a.note_conversation_replaced = lambda: replaced.append("L1")
    a.set_ai_title("the old chat")
    a.set_token_usage(400000, 500000)

    def write(rows):
        active.write_text(json.dumps(rows), encoding="utf-8")
        _grok_forget_caches()

    write([{"session_id": moved, "pid": 4242, "cwd": SCRATCH_CWD},
           {"session_id": "3c3c3c3c-1111-4222-8333-888888888888",
            "pid": 9999, "cwd": SCRATCH_CWD}])
    changed = mgr.sync_live_sessions()
    check("grok-live: a /new in the TUI moves the card's pin",
          a.spec.session_id == moved and (a.id, first, moved) in changed
          and replaced == ["L1"], (a.spec.session_id, changed))
    check("grok-live: ...and the old chat's title and context leave the "
          "header", a.summary() == "" and a.token_badge() == "",
          (a.summary(), a.token_badge()))

    write([{"session_id": moved, "pid": 4343, "cwd": SCRATCH_CWD}])
    mgr.sync_live_sessions()
    check("grok-live: never onto a folder-mate's pin", b.spec.session_id == "",
          b.spec.session_id)
    far = mgr.add_terminal(ws.id, build_spec(AgentKind.GROK, "Far",
                                             cwd=str(Path(SCRATCH_CWD).parent),
                                             pty=True), autostart=False)
    far.spec.session_id = "5e5e5e5e-1111-4222-8333-aaaaaaaaaaaa"
    write([{"session_id": far.spec.session_id, "pid": 4343}])
    mgr.sync_live_sessions()
    check("grok-live: ...nor onto a Grok card's pin in another folder",
          b.spec.session_id == "", b.spec.session_id)

    legacy = "4d4d4d4d-1111-4222-8333-999999999999"
    write([{"session_id": legacy, "pid": 4343, "cwd": SCRATCH_CWD}])
    mgr.sync_live_sessions()
    check("grok-live: a card from before pinning gets its live id",
          b.spec.session_id == legacy, b.spec.session_id)

    a._session_started = a._run_started_at + 5    # Restart, new child pending
    write([{"session_id": first, "pid": 4242, "cwd": SCRATCH_CWD}])
    mgr.sync_live_sessions()
    check("grok-live: the outgoing child of a Restart can't take the pin "
          "back", a.spec.session_id == moved, a.spec.session_id)
    active.unlink()
    _grok_forget_caches()


def test_session_save_audit():
    """Every save writes a forensic line with its pid, a failed load is
    logged before the .bak rename, each save keeps the previous generation
    as session.json.1, and a save that fails says so in the log and leaves
    the file as it was. An instance once went silent (no saves, no errors)
    while the user kept working."""
    import json

    from app.session_store import SessionStore

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-save-audit-"))
    sp = tmp / "s.json"
    store = SessionStore(path=sp)
    store.save({"version": 3, "workspaces": [{"terminals": [1, 2]}]})
    log = sp.with_suffix(".log").read_text(encoding="utf-8")
    check("audit: save writes a forensic line with pid",
          "SAVE ws=1 terminals=[2]" in log and f"pid={os.getpid()}" in log, log)
    sp.write_text("{corrupt", encoding="utf-8")
    store.load()
    log = sp.with_suffix(".log").read_text(encoding="utf-8")
    check("audit: load failure is recorded before .bak rename",
          "LOAD-FAIL" in log, log)

    sp2 = tmp / "roll.json"
    store2 = SessionStore(path=sp2)
    store2.save({"version": 3, "gen": 1, "workspaces": []})
    store2.save({"version": 3, "gen": 2, "workspaces": []})
    prev = json.loads(sp2.with_suffix(".json.1").read_text(encoding="utf-8"))
    cur = json.loads(sp2.read_text(encoding="utf-8"))
    check("audit: rolling previous-generation session backup",
          prev.get("gen") == 1 and cur.get("gen") == 2, (prev, cur))
    ok = store2.save({"bad": object()})  # non-serializable -> save fails
    log2 = sp2.with_suffix(".log").read_text(encoding="utf-8")
    check("audit: failed save is recorded, not silent",
          ok is False and "SAVE-FAIL" in log2, log2[-200:])
    check("audit: failed save never corrupts the session file",
          json.loads(sp2.read_text(encoding="utf-8")).get("gen") == 2)
    shutil.rmtree(tmp, ignore_errors=True)
