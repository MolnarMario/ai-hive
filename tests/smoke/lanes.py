"""Agent lanes: a private git worktree per agent (app/lanes.py).

Lane tests build real temp git repos in the sandbox profile and never touch
the real repo. Every agent is a stubbed worker (`_stub_starts`), per the
real-AI-launch guard: a laned Claude agent is started by the lane callback,
and that start must record, not launch.
"""

import contextlib
import dataclasses
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from .harness import check, outside_git, pump, resume_list_loaded

_NO_WINDOW = 0x08000000


def _git(cwd, *args) -> str:
    r = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t",
                        *args], cwd=str(cwd), capture_output=True, text=True,
                       creationflags=_NO_WINDOW)
    if r.returncode != 0:
        raise RuntimeError(f"git {args}: {r.stderr.strip()}")
    return r.stdout.strip()


# (name, remote) -> the folder holding one finished _make_repo build
_REPO_TEMPLATES: dict = {}


def _make_repo(tmp: Path, name: str = "proj", remote: bool = True) -> Path:
    """A repo with an ignored `.venv` (holding a marker file), an ignored
    `build/`, a `sub/` folder and, with `remote`, an origin whose HEAD is
    main, the way a real clone looks.

    Build once per worker. Copy just the checkout and its bare origin,
    without the seed or Git's sample hooks. Give each copy its own absolute
    remote URL so pushes from a linked worktree reach the same origin."""
    key = (name, remote)
    template = _REPO_TEMPLATES.get(key)
    if template is None or not template.is_dir():
        template = Path(tempfile.mkdtemp(prefix="ai-hive-repo-template-"))
        _build_repo(template, name, remote)
        _REPO_TEMPLATES[key] = template
    work = shutil.copytree(template / name, tmp / name, symlinks=True)
    if remote:
        origin = f"{name}-origin.git"
        shutil.copytree(template / origin, tmp / origin, symlinks=True)
        _git(work, "remote", "set-url", "origin", str(tmp / origin))
    return work


def _build_repo(tmp: Path, name: str, remote: bool) -> Path:
    seed = tmp / f"{name}-seed"
    seed.mkdir()
    _git(seed, "init", "-q", "--template=", "-b", "main")
    (seed / ".gitignore").write_text(".venv/\nnode_modules/\nbuild/\n")
    (seed / "a.txt").write_text("a\n")
    (seed / "sub").mkdir()
    (seed / "sub" / "b.txt").write_text("b\n")
    _git(seed, "add", ".")
    _git(seed, "commit", "-q", "-m", "init")
    if remote:
        origin = tmp / f"{name}-origin.git"
        _git(tmp, "clone", "-q", "--template=", "--bare", str(seed), str(origin))
        work = tmp / name
        _git(tmp, "clone", "-q", "--template=", str(origin), str(work))
    else:
        work = tmp / name
        seed.rename(work)
    (work / ".venv").mkdir()
    (work / ".venv" / "marker.txt").write_text("real venv")
    return work


def _drop_lane_folder(root, lock=None) -> None:
    """Delete a lane folder the way a user might, but junction-safe.

    A closed window's lane poll runs on a daemon thread that close() does
    not wait for, and Windows refuses to delete a folder that is some
    process's cwd. Under a loaded machine its git was still inside the lane
    (WinError 32). `lock` is the repo's lane lock, which the poller holds
    around each lane it reads, and a refusal that outlasts it (an indexer,
    a virus scan) gets retried for a few seconds."""
    import contextlib

    from app import lanes
    lanes.unlink_junctions(str(root))
    with lock if lock is not None else contextlib.nullcontext():
        deadline = time.monotonic() + 10
        while True:
            try:
                shutil.rmtree(root)
                return
            except PermissionError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.1)


class _stub_starts:
    """Replace PtyWorker.start with a recorder of (name, cwd, args)."""

    def __enter__(self):
        from app import pty_worker
        self.calls = []
        self._orig = pty_worker.PtyWorker.start
        calls = self.calls

        def start(worker):
            calls.append((worker.spec.name, worker.spec.cwd,
                          list(worker.spec.effective_args())))
        pty_worker.PtyWorker.start = start
        return self

    def __exit__(self, *exc):
        from app import pty_worker
        pty_worker.PtyWorker.start = self._orig
        return False

    def cwds(self, name):
        return [c[1] for c in self.calls if c[0] == name]


class _record_git:
    """Wrap lanes.RUNNER so a test can see every git command lane code ran."""

    def __enter__(self):
        from app import lanes
        self.calls = []
        self.threads = []   # the thread each call ran on, same order
        self._orig = lanes.RUNNER
        orig, calls, threads = self._orig, self.calls, self.threads

        def runner(args, cwd, timeout):
            calls.append(list(args))
            threads.append(threading.current_thread().name)
            return orig(args, cwd, timeout)
        lanes.RUNNER = runner
        return self

    def unpolled(self):
        """The calls minus the lane service's read-only polls, whose timer
        can fire in any window a test records under a loaded runner."""
        return [c for c, t in zip(self.calls, self.threads)
                if t != "aihive-lane-poll"]

    def __exit__(self, *exc):
        from app import lanes
        lanes.RUNNER = self._orig
        return False


def _write_transcript(cwd: str, sid: str, branch: str, text: str) -> None:
    """A minimal Claude transcript that started in `cwd`, in the sandbox
    profile's ~/.claude/projects."""
    from app import transcripts
    path = Path(transcripts.transcript_path(cwd, sid))
    path.parent.mkdir(parents=True, exist_ok=True)
    rec = {"type": "user", "cwd": cwd, "gitBranch": branch, "sessionId": sid,
           "message": {"role": "user", "content": text}}
    path.write_text(json.dumps(rec) + "\n", encoding="utf-8")


def _log(store) -> str:
    try:
        return store.path.with_suffix(".log").read_text(encoding="utf-8")
    except OSError:
        return ""


def test_agent_lanes_switch():
    """The Options switch "Lanes in every workspace".

    OFF by default, because armed it ticks Own lane for every new Claude
    agent in every git workspace. It is an ordinary UI preference (an
    additive key under "ui", no SESSION_VERSION bump), and it only feeds
    `MainWindow.lane_default(ws)`, the dialog's starting tick. The real
    close/reopen at the end is the check that matters: a default assigned
    after `_restore_ui_state` would silently switch it back off at every
    launch (the taskbar badge once had exactly that bug).
    """
    from PySide6.QtWidgets import QApplication
    from app.session_store import SessionStore
    from app.widgets.main_window import TopBar
    from main import create_main_window

    app = QApplication.instance() or QApplication([])

    # --- the switch on the bar -------------------------------------------
    bar = TopBar()
    check("lanes switch: defaults to OFF", not bar.agent_lanes_btn.isChecked())
    check("lanes switch: it lives in the Options panel, not on the bar",
          bar.options_panel.isAncestorOf(bar.agent_lanes_btn)
          and bar.options_panel.isAncestorOf(bar.agent_lanes_label))
    check("lanes switch: the label says it covers every workspace",
          "Lanes in every workspace" in bar.agent_lanes_label.text(),
          bar.agent_lanes_label.text())
    check("lanes switch: OFF tooltip hands over to each workspace and "
          "promises existing lanes are never touched",
          "OFF" in bar.agent_lanes_btn.toolTip()
          and "workspace's" in bar.agent_lanes_btn.toolTip()
          and "never touched" in bar.agent_lanes_btn.toolTip(),
          bar.agent_lanes_btn.toolTip())
    emitted = []
    bar.agentLanesToggled.connect(emitted.append)
    bar.agent_lanes_btn.click()
    check("lanes switch: a click turns it on and emits True",
          emitted == [True] and bar.agent_lanes_btn.isChecked(), emitted)
    check("lanes switch: the tooltip follows the state",
          "ON" in bar.agent_lanes_btn.toolTip(), bar.agent_lanes_btn.toolTip())
    bar.agent_lanes_btn.click()
    check("lanes switch: a second click turns it off and emits False",
          emitted == [True, False] and not bar.agent_lanes_btn.isChecked(),
          emitted)
    bar.set_agent_lanes(True)   # restore path: reflect without re-emitting
    check("lanes switch: set_agent_lanes reflects without emitting",
          bar.agent_lanes_btn.isChecked() and emitted == [True, False],
          emitted)
    bar.deleteLater()

    # --- the window: default, save, restore --------------------------------
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-lanes-"))
    store = SessionStore(path=tmp / "session.json")
    win = create_main_window(store)
    app.processEvents()
    ws = win.manager.create_workspace("Plain", str(tmp))
    check("lanes switch: a fresh install starts every new agent without a "
          "lane", win.lane_default(ws) is False
          and not win.top_bar.agent_lanes_btn.isChecked())
    check("lanes switch: the saved payload records OFF",
          win._session_payload()["ui"]["agent_lanes"] is False)

    win._save_timer.stop()
    win.top_bar.agent_lanes_btn.click()   # the real signal path, end to end
    check("lanes switch: clicking it sets the default at once (no restart)",
          win.lane_default(ws) is True)
    check("lanes switch: ...without touching the workspace's own toggle",
          ws.lanes is False)
    check("lanes switch: flipping it marks the session dirty",
          win._save_timer.isActive())
    check("lanes switch: the preference is persisted under ui",
          win._session_payload()["ui"]["agent_lanes"] is True,
          win._session_payload()["ui"])
    check("lanes switch: ...and starts no lane machinery (no lane exists)",
          not win.lane_service.is_running())

    win._restore_ui_state({"ui": {"agent_lanes": False}})
    check("lanes switch: restore reflects OFF onto the window and the switch",
          not win.lane_default(ws)
          and not win.top_bar.agent_lanes_btn.isChecked())
    win._restore_ui_state({"ui": {}})
    check("lanes switch: a session that predates the switch loads it OFF",
          not win.lane_default(ws))

    # ON must survive a real close and reopen
    win._agent_lanes = True
    win.top_bar.set_agent_lanes(True)
    win._save_session()
    win._save_timer.stop()
    win.close()
    app.processEvents()
    again = create_main_window(SessionStore(path=tmp / "session.json"))
    app.processEvents()
    ws2 = next(w for w in again.manager.workspaces if w.name == "Plain")
    check("lanes switch: ON survives a close and reopen",
          again.lane_default(ws2) and again.top_bar.agent_lanes_btn.isChecked())
    again._save_timer.stop()
    again.close()
    app.processEvents()


@outside_git()
def test_new_workspace_lanes_box():
    """New Workspace's Lanes box starts the workspace with its Lanes toggle
    on, so its first Claude agent opens with Own lane ticked and can be made
    the integrator. Before it, an integrator in a new workspace meant adding
    an agent, giving it a lane, closing it and adding another. An existing
    folder needs a git repository for the box, a clone never does, and under
    the Options switch the box shows locked on and sets nothing."""
    import app.widgets.main_window as mw
    from PySide6.QtWidgets import QApplication, QDialog
    from app import lanes
    from app.session_store import SessionStore
    from app.widgets.main_window import NewWorkspaceDialog
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-new-ws-lanes-"))
    repo = tmp / "repo"
    (repo / ".git").mkdir(parents=True)   # all lanes.find_repo_root reads
    plain = tmp / "plain"
    plain.mkdir()

    # --- the dialog on its own ---------------------------------------------
    dlg = NewWorkspaceDialog(str(repo))
    cb = dlg.lanes_check
    check("new ws lanes: a git folder offers the box, unticked",
          cb.isEnabled() and not cb.isChecked()
          and dlg.result_data()["lanes"] is False)
    cb.click()
    check("new ws lanes: ticking it asks for lanes",
          dlg.result_data()["lanes"] is True)
    walks = []
    real_find = lanes.find_repo_root
    lanes.find_repo_root = lambda path: walks.append(path) or real_find(path)
    try:
        for i in range(1, 6):
            dlg.folder_edit.setText(str(plain)[:len(str(plain)) - 5 + i])
        typed = len(walks)
        dlg._settle_lanes()
    finally:
        lanes.find_repo_root = real_find
    check("new ws lanes: typing a folder walks it once per pause, not per "
          "key (a network path stalls each walk)",
          typed == 0 and len(walks) == 1, walks)
    check("new ws lanes: a folder outside git greys the box out and says why",
          not cb.isEnabled() and not cb.isChecked()
          and "git repository" in cb.text()
          and dlg.result_data()["lanes"] is False, cb.text())
    dlg.folder_edit.setText("")
    dlg._settle_lanes()
    check("new ws lanes: an empty folder field is no repository",
          not cb.isEnabled())
    dlg.folder_edit.setText(".")
    dlg._settle_lanes()
    check("new ws lanes: a relative folder is no repository (it would "
          "resolve against AI Hive's own folder)", not cb.isEnabled())
    dlg.folder_edit.setText(str(repo))
    check("new ws lanes: OK reads the folder typed last, even inside the "
          "pause", dlg.result_data()["lanes"] is True)
    check("new ws lanes: back in the repository the user's tick returns",
          cb.isEnabled() and cb.isChecked())
    folder_h = dlg.sizeHint().height()
    dlg.folder_edit.setText(str(plain))
    dlg.source_combo.setCurrentIndex(1)
    check("new ws lanes: a clone is always a repository, so the tick holds",
          cb.isEnabled() and cb.isChecked()
          and dlg.result_data()["lanes"] is True)
    clone_h = dlg.sizeHint().height()
    check("new ws lanes: the folder page is not padded to the GitHub page's "
          "height, which left a gap above the Lanes row",
          folder_h < clone_h, (folder_h, clone_h))
    dlg.show()
    app.processEvents()
    shown_clone_h = dlg.height()
    dlg.source_combo.setCurrentIndex(0)
    app.processEvents()
    check("new ws lanes: switching back to a folder shrinks the open dialog",
          dlg.height() < shown_clone_h, (dlg.height(), shown_clone_h))
    dlg.close()
    dlg.deleteLater()

    forced = NewWorkspaceDialog(str(repo), lanes_forced=True)
    check("new ws lanes: under the Options switch the box shows on, locked, "
          "and sets nothing", forced.lanes_check.isChecked()
          and not forced.lanes_check.isEnabled()
          and forced.result_data()["lanes"] is False)
    forced.folder_edit.setText(str(plain))
    forced._settle_lanes()
    check("new ws lanes: ...but never claims lanes for a folder outside git",
          not forced.lanes_check.isChecked()
          and "git repository" in forced.lanes_check.text(),
          forced.lanes_check.text())
    forced.deleteLater()

    # --- through the window -------------------------------------------------
    win = create_main_window(SessionStore(path=tmp / "session.json"))
    win._save_timer.stop()
    seen = []

    def create(setup):
        """Drive _on_add_workspace_clicked with the dialog's exec stubbed."""
        orig = NewWorkspaceDialog.exec

        def fake_exec(d):
            seen.append(d)
            setup(d)
            return QDialog.DialogCode.Accepted
        NewWorkspaceDialog.exec = fake_exec
        try:
            before = {w.id for w in win.manager.workspaces}
            win._on_add_workspace_clicked()
        finally:
            NewWorkspaceDialog.exec = orig
        app.processEvents()
        return [w for w in win.manager.workspaces if w.id not in before]

    def in_repo(d):
        d.folder_edit.setText(str(repo))
        d._settle_lanes()

    def ticked(d):
        in_repo(d)
        d.lanes_check.click()

    try:
        new = create(ticked)
        ws = new[0] if new else None
        check("new ws lanes: a ticked box makes the workspace with its "
              "toggle on", ws is not None and ws.lanes is True
              and win.lane_default(ws))
        page = win._pages.get(ws.id) if ws else None
        check("new ws lanes: ...its header shows the toggle on from the start",
              page is not None and page.lanes_switch.isChecked())
        saved = [w for w in win._session_payload()["workspaces"]
                 if ws and w["id"] == ws.id]
        check("new ws lanes: ...and the toggle is saved",
              saved and saved[0]["lanes"] is True, saved)

        new = create(in_repo)
        check("new ws lanes: left unticked the workspace starts with lanes off",
              len(new) == 1 and new[0].lanes is False)

        win._agent_lanes = True
        new = create(in_repo)
        check("new ws lanes: the window passes the Options switch to the "
              "dialog", seen[-1].lanes_check.isChecked()
              and not seen[-1].lanes_check.isEnabled())
        check("new ws lanes: ...and the workspace's own toggle stays off",
              len(new) == 1 and new[0].lanes is False)
        win._agent_lanes = False

        # a GitHub clone carries the tick across the clone thread
        orig_clone = mw.clone_default_branch
        cloned_once = threading.Event()

        def fake_clone(_remote, destination):
            os.makedirs(os.path.join(destination, ".git"))
            cloned_once.set()
            return ""

        def clone_ticked(d):
            d.source_combo.setCurrentIndex(1)
            d.repo_edit.setText("https://github.com/owner/cloned.git")
            d.parent_edit.setText(str(tmp))
            d.lanes_check.click()

        mw.clone_default_branch = fake_clone
        try:
            create(clone_ticked)
            deadline = time.monotonic() + 10
            while (time.monotonic() < deadline and not any(
                    w.name == "cloned" for w in win.manager.workspaces)):
                app.processEvents()
                time.sleep(0.01)
        finally:
            # the clone thread looks the function up when it runs: put the
            # real one back only once the fake ran, or it clones for real
            cloned_once.wait(30)
            mw.clone_default_branch = orig_clone
        cloned = [w for w in win.manager.workspaces if w.name == "cloned"]
        check("new ws lanes: a clone made with the box ticked starts with its "
              "toggle on", len(cloned) == 1 and cloned[0].lanes is True,
              [w.name for w in win.manager.workspaces])
    finally:
        win._agent_lanes = False
        for d in seen:
            d.deleteLater()
        win._save_timer.stop()
        win.close()
        app.processEvents()
        shutil.rmtree(tmp, ignore_errors=True)


@outside_git()
def test_lanes_core():
    """app/lanes.py on real temp repos: identity, creation, collisions,
    junctions, status, safe removal, repair at the same path."""
    from app import lanes

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-lanes-core-"))
    work = _make_repo(tmp)
    local = _make_repo(tmp, "solo", remote=False)
    origin_sha = _git(work, "rev-parse", "origin/main")

    # --- discovery ---------------------------------------------------------
    check("lanes: the repo root is found from a subfolder, without git",
          lanes.same_path(lanes.find_repo_root(str(work / "sub")), str(work)))
    plain = tmp / "plain"
    plain.mkdir()
    check("lanes: a folder outside any repo has no root",
          lanes.find_repo_root(str(plain)) == "")
    # GIT_CEILING_DIRECTORIES: find_repo_root finds a repo exactly when git
    # does, for each way git reads the variable
    old_ceiling = os.environ.get("GIT_CEILING_DIRECTORIES")
    real_work = os.path.realpath(str(work))
    sub = str(work / "sub")
    cases = [("a ceiling stops the walk below it",
              os.pathsep.join(["relative", str(work)]), sub, False),
             ("a ceiling still finds the repo it holds", str(work),
              str(work), True),
             ("an entry after an empty one is compared in git's own "
              "forward-slash form", os.pathsep + real_work.replace("\\", "/"),
              sub, False),
             ("...and only in that form", os.pathsep + real_work, sub, True),
             ("...give or take one trailing forward slash",
              os.pathsep + real_work.replace("\\", "/") + "/", sub, False)]
    if sys.platform == "win32":
        import _winapi
        link = tmp / "work-link"
        _winapi.CreateJunction(str(work), str(link))
        # a junction inside another checkout that targets a subfolder, as a
        # lane's .venv targets the main checkout's
        inner = local / "inner-link"
        _winapi.CreateJunction(str(work / "sub"), str(inner))
        cases += [("a ceiling named through a junction is resolved",
                   str(link), sub, False),
                  ("...unless an empty entry comes before it",
                   os.pathsep + str(link), sub, True),
                  ("a folder opened through a junction walks its target",
                   str(work), str(link / "sub"), False),
                  ("a junction into a subfolder follows its target's "
                   "ancestry, not the checkout it sits in", str(work),
                   str(inner), False),
                  ("an extended-length ceiling names the same folder",
                   "\\\\?\\" + real_work, sub, False),
                  ("a ceiling that starts with one slash is on the drive "
                   "being searched", os.path.splitdrive(real_work)[1], sub,
                   False)]
    try:
        for what, ceiling, start, found in cases:
            os.environ["GIT_CEILING_DIRECTORIES"] = ceiling
            git_found = subprocess.run(
                ["git", "-C", start, "rev-parse", "--show-toplevel"],
                capture_output=True, text=True).returncode == 0
            ours = lanes.find_repo_root(start)
            check(f"lanes ceiling: {what}, as git says",
                  bool(ours) == found == git_found
                  and (not found or lanes.same_path(ours, str(work))),
                  (ceiling, start, ours, git_found))
        if sys.platform == "win32":
            # a ceiling elsewhere leaves the walk as it always was: the
            # root comes back in the caller's (junction) form, which the
            # lane cwd mapping compares with the workspace folder
            os.environ["GIT_CEILING_DIRECTORIES"] = str(plain)
            ours = lanes.find_repo_root(str(link / "sub"))
            check("lanes ceiling: a root found through a junction keeps the "
                  "junction's form",
                  os.path.normcase(ours) == os.path.normcase(str(link)), ours)
    finally:
        if sys.platform == "win32":
            os.rmdir(link)   # the junctions only, never their targets
            os.rmdir(inner)
        if old_ceiling is None:
            os.environ.pop("GIT_CEILING_DIRECTORIES", None)
        else:
            os.environ["GIT_CEILING_DIRECTORIES"] = old_ceiling
    check("lanes: the base is what origin/HEAD names",
          lanes.default_base(str(work)) == "main")
    check("lanes: a lane starts from origin/<base> when the remote has it",
          lanes.start_ref(str(work), "main") == "origin/main")
    check("lanes: ...and from the local base in a repo with no remote",
          lanes.default_base(str(local)) == "main"
          and lanes.start_ref(str(local), "main") == "main")

    # --- identity ----------------------------------------------------------
    plan = lanes.plan_lane(str(work), str(work), "Agent 5", "3fa9c1" + "0" * 26)
    check("lanes: the folder is <parent>\\<repo>.lanes\\<slug>-<uid6>",
          lanes.same_path(plan.root,
                          str(tmp / "proj.lanes" / "agent-5-3fa9c1")),
          plan.root)
    check("lanes: the branch is hive/<slug>-<uid6>",
          plan.branch == "hive/agent-5-3fa9c1", plan.branch)
    check("lanes: a workspace at the repo root starts the agent at the lane "
          "root", plan.cwd == plan.root)
    sub_plan = lanes.plan_lane(str(work), str(work / "sub"), "Agent 5",
                               "3fa9c1" + "0" * 26)
    check("lanes: a subfolder workspace starts the agent in the same "
          "subfolder of its lane",
          lanes.same_path(sub_plan.cwd, os.path.join(plan.root, "sub")),
          sub_plan.cwd)
    twin = lanes.plan_lane(str(work), str(work), "Agent 5", "77aa00" + "0" * 26)
    check("lanes: two agents with one name get different folders and branches",
          twin.root != plan.root and twin.branch != plan.branch)
    check("lanes: every planned path is absolute",
          all(os.path.isabs(p) for p in (plan.root, plan.cwd, plan.repo)))

    # --- create ------------------------------------------------------------
    lane = lanes.create_lane(plan.lane_dict())
    root = Path(lane["root"])
    check("lanes: create makes the worktree on its own branch",
          root.is_dir() and _git(root, "rev-parse", "--abbrev-ref", "HEAD")
          == plan.branch)
    check("lanes: the new branch starts at origin/main",
          _git(root, "rev-parse", "HEAD") == origin_sha)
    check("lanes: create records the base", lane["base"] == "main", lane)
    check("lanes: the ignored .venv is linked in as a junction",
          lanes.is_junction(str(root / ".venv"))
          and (root / ".venv" / "marker.txt").read_text() == "real venv")
    check("lanes: a folder the repo doesn't have is not linked",
          not os.path.lexists(root / "node_modules"))
    exclude = Path(_git(work, "rev-parse", "--path-format=absolute",
                        "--git-common-dir")) / "info" / "exclude"
    check("lanes: .aihive/ is added to the shared info/exclude",
          ".aihive/" in exclude.read_text().splitlines())
    lanes.ensure_exclude(str(work))
    check("lanes: ...once",
          exclude.read_text().splitlines().count(".aihive/") == 1)
    check("lanes: the lane's status is clean",
          _git(root, "status", "--porcelain") == "")

    # --- collisions fail and never reuse -----------------------------------
    _git(work, "branch", "hive/taken-111111", "main")
    branches_before = _git(work, "branch", "--list", "hive/*")
    try:
        lanes.create_lane(plan.lane_dict())
        clash = None
    except lanes.LaneError as exc:
        clash = exc
    check("lanes: an existing folder fails with code 'exists'",
          clash is not None and clash.code == "exists", clash)
    taken = lanes.LanePlan(root=str(tmp / "proj.lanes" / "taken-111111"),
                           branch="hive/taken-111111", repo=str(work),
                           cwd=str(tmp / "proj.lanes" / "taken-111111"))
    try:
        lanes.create_lane(taken.lane_dict())
        clash = None
    except lanes.LaneError as exc:
        clash = exc
    check("lanes: an existing branch fails with code 'exists'",
          clash is not None and clash.code == "exists", clash)
    check("lanes: ...and creates no folder",
          not os.path.lexists(taken.root))
    check("lanes: failed creates leave the branches as they were",
          _git(work, "branch", "--list", "hive/*") == branches_before)

    # --- status ------------------------------------------------------------
    st = lanes.lane_status(lane)
    check("lanes: a fresh lane is clean, 0 ahead and already in the base",
          st.exists and not st.dirty and st.ahead == 0 and st.merged, st)
    (root / "a.txt").write_text("changed\n")
    st = lanes.lane_status(lane)
    check("lanes: an edit shows as dirty", len(st.dirty) == 1, st.dirty)
    try:
        lanes.remove_lane(lane)
        refused = None
    except lanes.LaneError as exc:
        refused = exc
    check("lanes: remove refuses a dirty lane",
          refused is not None and refused.code == "dirty" and root.is_dir(),
          refused)
    _git(root, "commit", "-q", "-am", "work")
    st = lanes.lane_status(lane)
    check("lanes: a commit shows as 1 ahead and not merged",
          st.ahead == 1 and not st.merged and not st.dirty, st)
    check("lanes: the close prompt wording",
          st.describe() == "1 unmerged commit", st.describe())
    try:
        lanes.remove_lane(lane)
        refused = None
    except lanes.LaneError as exc:
        refused = exc
    check("lanes: remove refuses an unmerged lane",
          refused is not None and refused.code == "unmerged" and root.is_dir(),
          refused)
    res = lanes.retire_lane(lane)
    check("lanes: retiring an unmerged lane keeps it",
          not res.removed and res.status.ahead == 1 and root.is_dir(), res)

    # --- removal never follows a link ---------------------------------------
    clean = lanes.create_lane(twin.lane_dict())
    croot = Path(clean["root"])
    precious = tmp / "precious"
    precious.mkdir()
    (precious / "keep.txt").write_text("keep")
    (croot / "build").mkdir()
    lanes._make_junction(str(precious), str(croot / "build" / "cache"))
    try:
        lanes.remove_lane(clean)
        refused = None
    except lanes.LaneError as exc:
        refused = exc
    check("lanes: remove refuses while an unknown directory link is left",
          refused is not None and refused.code == "links", refused)
    check("lanes: ...and that link's target is intact",
          (precious / "keep.txt").read_text() == "keep")
    os.rmdir(croot / "build" / "cache")
    result = lanes.remove_lane(clean)
    check("lanes: a clean, merged lane is removed (worktree and branch)",
          not croot.exists() and result.branch_deleted
          and twin.branch not in _git(work, "branch", "--list", "hive/*"),
          result)
    check("lanes: removing a lane leaves the real .venv intact (git follows "
          "junctions)",
          (work / ".venv" / "marker.txt").read_text() == "real venv")

    # --- repair at the same path -------------------------------------------
    head = _git(root, "rev-parse", "HEAD")
    _drop_lane_folder(root)
    fixed, recreated = lanes.repair_lane(lane)
    check("lanes: repair re-adds a deleted lane folder at the same path",
          root.is_dir() and lanes.same_path(fixed["root"], str(root))
          and not recreated)
    check("lanes: ...from its recorded branch, commits intact",
          _git(root, "rev-parse", "HEAD") == head)
    check("lanes: ...with its junction back",
          lanes.is_junction(str(root / ".venv")))
    again, recreated = lanes.repair_lane(lane)
    check("lanes: repairing an intact lane changes nothing",
          not recreated and _git(root, "rev-parse", "HEAD") == head)

    gone = lanes.create_lane(lanes.plan_lane(str(work), str(work), "Gone",
                                             "9b9b9b" + "0" * 26).lane_dict())
    lanes.remove_lane(gone)
    back, recreated = lanes.repair_lane(gone)
    check("lanes: repair recreates a deleted (merged) branch from the base",
          recreated and os.path.isdir(gone["root"])
          and _git(gone["root"], "rev-parse", "HEAD") == origin_sha)
    os.makedirs(os.path.join(tmp, "proj.lanes", "squatter-000000"))
    Path(tmp, "proj.lanes", "squatter-000000", "f.txt").write_text("x")
    try:
        lanes.repair_lane({"root": str(tmp / "proj.lanes" / "squatter-000000"),
                           "branch": "hive/squatter-000000", "base": "",
                           "repo": str(work)})
        refused = None
    except lanes.LaneError as exc:
        refused = exc
    check("lanes: repair never takes over a folder that is not its worktree",
          refused is not None and refused.code == "exists"
          and Path(tmp, "proj.lanes", "squatter-000000", "f.txt").exists(),
          refused)

    # --- records -----------------------------------------------------------
    check("lanes: a malformed lane record is no lane",
          lanes.clean_lane({"root": "x"}) == {} and lanes.clean_lane("x") == {}
          and lanes.clean_lane(None) == {})
    check("lanes: a good record survives clean_lane",
          lanes.clean_lane(lane) == lane)
    shutil.rmtree(tmp, ignore_errors=True)


def test_lane_ops_serial():
    """LaneOps runs one operation at a time per repository (keyed by the git
    common dir, so a subfolder workspace shares its repo's queue) and repos
    in parallel. Callbacks arrive on the GUI thread, in submit order. A
    base fetch runs outside that FIFO, so a hung fetch never makes a lane
    create wait."""
    from PySide6.QtWidgets import QApplication
    from app.lane_ops import LaneOps

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-laneops-"))
    repo_a = _make_repo(tmp, "a", remote=False)
    repo_b = _make_repo(tmp, "b", remote=False)
    ops = LaneOps()
    check("laneops: a subfolder of a repo shares the repo's queue",
          ops.key_for(str(repo_a / "sub")) == ops.key_for(str(repo_a)))
    check("laneops: two repos get two queues",
          ops.key_for(str(repo_a)) != ops.key_for(str(repo_b)))

    spans = []
    lock = threading.Lock()

    def op(tag):
        t0 = time.monotonic()
        time.sleep(0.06)
        with lock:
            spans.append((tag, t0, time.monotonic()))
        return tag

    delivered, threads = [], []

    def done(res, err):
        delivered.append(res)
        threads.append(threading.current_thread() is threading.main_thread())

    # "workspace 1" at the repo root, "workspace 2" in its subfolder
    for i in range(3):
        ops.submit(str(repo_a), op, f"A{i}", callback=done)
        ops.submit(str(repo_a / "sub"), op, f"A{i}s", callback=done)
    for i in range(2):
        ops.submit(str(repo_b), op, f"B{i}", callback=done)
    check("laneops: everything submitted is delivered", ops.drain(30))
    a = sorted((s for s in spans if s[0].startswith("A")), key=lambda s: s[1])
    b = [s for s in spans if s[0].startswith("B")]
    check("laneops: operations on one repo never overlap",
          all(a[i][2] <= a[i + 1][1] for i in range(len(a) - 1)),
          [(s[0], round(s[1], 3), round(s[2], 3)) for s in a])
    check("laneops: two repos run in parallel",
          any(x[1] < y[2] and y[1] < x[2] for x in a for y in b))
    check("laneops: one repo's results come back in submit order",
          [d for d in delivered if d.startswith("A")]
          == ["A0", "A0s", "A1", "A1s", "A2", "A2s"], delivered)
    check("laneops: callbacks run on the GUI thread", all(threads))

    def boom():
        raise RuntimeError("nope")
    errors = []
    ops.submit(str(repo_a), boom, callback=lambda r, e: errors.append(e))
    ops.submit(str(repo_a), op, "after", callback=done)
    ops.drain(10)
    check("laneops: a failing operation reports its error and the queue "
          "goes on", isinstance(errors[0], RuntimeError)
          and delivered[-1] == "after")

    # a base fetch runs beside the repo's create/remove FIFO, so a fetch
    # hanging on the network never holds up a new agent's lane: the fetch
    # here holds until the create's callback lets it go
    started, release = threading.Event(), threading.Event()
    order = []

    def hanging_fetch():
        started.set()
        release.wait(10)
        return "fetch"

    def created(res, err):
        order.append(res)
        release.set()
    ops.submit(str(repo_b), hanging_fetch, label="fetch", exclusive=False,
               callback=lambda r, e: order.append(r))
    started.wait(10)
    ops.submit(str(repo_b), lambda: "create", label="create",
               callback=created)
    ops.drain(30)
    check("laneops: a create submitted while a fetch hangs finishes first",
          order == ["create", "fetch"], order)
    ops.deleteLater()
    app.processEvents()
    shutil.rmtree(tmp, ignore_errors=True)


def test_lanes_persistence():
    """The three-part persisted-field rule for AgentSpec.lane: it saves,
    load_session_dict restores it (repairing a missing folder in place, never
    falling back to the workspace folder), the saved version is one that
    carries lanes, and a v4 file loads with no lanes. The degraded save
    record keeps it: a silent save failure is how agents vanished."""
    from PySide6.QtWidgets import QApplication
    from app.process_worker import AgentKind, AgentSpec, build_spec
    from app.workspace_manager import SESSION_VERSION, WorkspaceManager

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-lanes-persist-"))
    # a real lane: the restore checks that the folder at the lane path is a
    # checkout of the lane's repository (lanes.lane_folder_matches)
    proj = _make_repo(tmp, "proj", remote=False)
    lane_root = tmp / "proj.lanes" / "agent-1-abcdef"
    lane_root.parent.mkdir()
    _git(proj, "worktree", "add", "-q", "-b", "hive/agent-1-abcdef",
         str(lane_root))
    lane = {"root": str(lane_root), "branch": "hive/agent-1-abcdef",
            "base": "main", "repo": str(proj)}

    spec = build_spec(AgentKind.CLAUDE, "Agent 1", cwd=str(lane_root))
    spec.lane = dict(lane)
    d = spec.to_dict()
    check("persist: AgentSpec.to_dict carries the lane", d["lane"] == lane)
    check("persist: from_dict restores it", AgentSpec.from_dict(d).lane == lane)
    check("persist: an agent without a lane saves an empty record",
          build_spec(AgentKind.CLAUDE, "x").to_dict()["lane"] == {})
    check("persist: a malformed record loads as no lane",
          AgentSpec.from_dict({**d, "lane": {"root": 5}}).lane == {})

    mgr = WorkspaceManager()
    ws = mgr.create_workspace("Repo", str(proj))
    agent = mgr.add_terminal(ws.id, spec, autostart=False)
    data = mgr.to_session_dict()
    check("persist: the session file says SESSION_VERSION, which carries "
          "lanes", SESSION_VERSION >= 5 and data["version"] == SESSION_VERSION)
    saved = data["workspaces"][0]["terminals"][-1]
    check("persist: the session file carries the lane", saved["lane"] == lane)

    # degraded record: a kind that is a plain str makes to_dict raise
    agent.spec.kind = "claude"
    audits = []
    mgr.audit = audits.append
    degraded = mgr.to_session_dict()["workspaces"][0]["terminals"][-1]
    check("persist: the degraded save record keeps the lane",
          degraded.get("lane") == lane and any("SAVE-DEGRADE" in a
                                               for a in audits), degraded)
    agent.spec.kind = AgentKind.CLAUDE

    again = WorkspaceManager()
    again.load_session_dict(data)
    a2 = again.workspaces[0].agents[-1]
    check("persist: the lane round-trips a load", a2.spec.lane == lane
          and lanes_same(a2.spec.cwd, str(lane_root)))
    check("persist: an intact lane needs no repair",
          again.take_lane_repairs() == [] and not a2.start_hold())

    # the lane folder is gone: repair, never the project_path fallback
    shutil.rmtree(lane_root)
    third = WorkspaceManager()
    third.load_session_dict(data)
    a3 = third.workspaces[0].agents[-1]
    check("persist: a missing lane folder keeps the lane path as cwd",
          lanes_same(a3.spec.cwd, str(lane_root)), a3.spec.cwd)
    repairs = third.take_lane_repairs()
    check("persist: ...and queues a repair for that agent",
          repairs == [(third.workspaces[0].id, a3.id)], repairs)
    check("persist: ...taken once", third.take_lane_repairs() == [])
    check("persist: ...and the agent holds its start until then",
          bool(a3.start_hold()))
    started = []
    a3.worker.start = lambda: started.append(a3.spec.cwd)
    a3.start()
    a3.restart()
    check("persist: a start (or restart) while held launches nothing",
          started == [])
    a3.release_start()
    check("persist: releasing runs the start that was asked for",
          started == [a3.spec.cwd])

    # a laned record with no cwd defaults to its lane, never the checkout
    nocwd = json.loads(json.dumps(data))
    nocwd["workspaces"][0]["terminals"][-1]["cwd"] = ""
    fifth = WorkspaceManager()
    fifth.load_session_dict(nocwd)
    a5 = fifth.workspaces[0].agents[-1]
    check("persist: a laned agent with no cwd defaults to its lane root",
          lanes_same(a5.spec.cwd, str(lane_root)), a5.spec.cwd)

    old = json.loads(json.dumps(data))
    old["version"] = 4
    fourth = WorkspaceManager()
    fourth.load_session_dict(old)
    a4 = fourth.workspaces[0].agents[-1]
    # its folder is gone, and a folder is never swapped for another one:
    # the agent keeps it and holds its start (test_restore_missing_folders)
    check("persist: a v4 session loads with no lanes",
          a4.spec.lane == {} and fourth.take_lane_repairs() == []
          and lanes_same(a4.spec.cwd, str(lane_root)) and a4.folder_missing(),
          (a4.spec.lane, a4.spec.cwd))
    for m in (mgr, again, third, fourth, fifth):
        for w in list(m.workspaces):
            m.remove_workspace(w.id)
    app.processEvents()
    shutil.rmtree(tmp, ignore_errors=True)


def test_lane_notices_wait_while_the_board_is_away():
    """A workspace whose board folder failed this poll's index write gets
    no notice writes in that poll: each one would look at the dead share
    again on the GUI thread. They stay pending and go out once a poll can
    write."""
    from types import SimpleNamespace

    from app import lane_service as ls
    from app.lane_ops import LaneOps
    from app.process_worker import AgentKind, build_spec
    from app.workspace_manager import WorkspaceManager

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-lanes-notice-away-"))
    mgr = WorkspaceManager()
    ws = mgr.create_workspace("Away", str(tmp))
    spec = build_spec(AgentKind.CLAUDE, "N", cwd=str(tmp))
    spec.uid = "n" * 32
    mgr.add_terminal(ws.id, spec, autostart=False)
    svc = ls.LaneService(mgr, LaneOps())
    svc._workspaces_of = lambda snap: [ws]
    snap = SimpleNamespace(
        lanes=[SimpleNamespace(uid=spec.uid, ws_id=ws.id)],
        overlaps={spec.uid: [SimpleNamespace(key=f"f{i}|p|overlap")
                             for i in range(3)]})
    writes = []
    real_append, real_describe = (ls.session_hook.append_notice,
                                  ls.lanes.describe_overlap)
    ls.session_hook.append_notice = lambda path, key, text: writes.append(key)
    ls.lanes.describe_overlap = lambda o: "overlap"
    try:
        svc._index_failing.add(ls.index_path(ws))
        svc._write_notices(snap, False)
        check("lane-notice-away: a workspace whose index write failed this "
              "poll writes no notices", writes == [], writes)
        svc._index_failing.discard(ls.index_path(ws))
        svc._write_notices(snap, False)
        check("lane-notice-away: ...and they all go out on a poll that can "
              "write", sorted(writes) == [f"f{i}|p|overlap" for i in range(3)],
              writes)
        # the first poll after a start: the seen file waits for the board
        # too, and what it lists is still skipped once it is read
        svc._noticed.clear()
        writes.clear()
        reads = []
        real_seen = ls.session_hook.read_seen
        ls.session_hook.read_seen = lambda path: (
            reads.append(path) or {"keys": ["f0|p|overlap"]})
        try:
            svc._index_failing.add(ls.index_path(ws))
            svc._write_notices(snap, True)
            check("lane-notice-away: a first poll with the board away reads "
                  "no seen file", reads == [] and writes == [], reads)
            svc._index_failing.discard(ls.index_path(ws))
            svc._write_notices(snap, False)
            check("lane-notice-away: ...the next poll that can write reads it "
                  "once and skips what it lists",
                  len(reads) == 1 and sorted(writes) == ["f1|p|overlap",
                                                         "f2|p|overlap"],
                  (reads, writes))
        finally:
            ls.session_hook.read_seen = real_seen
    finally:
        ls.session_hook.append_notice = real_append
        ls.lanes.describe_overlap = real_describe
        mgr.remove_workspace(ws.id)
        shutil.rmtree(tmp, ignore_errors=True)


def test_lane_foreign_repo_at_lane_path():
    """A folder at a lane's path that is a checkout of ANOTHER repository
    (the main repo was re-cloned and the kept lane folder made a standalone
    repo) is not the lane: the identity check rejects it, the restore holds
    the agent and queues a repair, the repair refuses without touching the
    folder, and status reads it as no lane. A real lane passes, reached
    through a junction too."""
    from PySide6.QtWidgets import QApplication
    from app import lanes
    from app.process_worker import AgentKind, build_spec
    from app.workspace_manager import WorkspaceManager

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-lanes-foreign-"))
    proj = _make_repo(tmp, "proj", remote=False)
    branch = "hive/agent-1-f00f00"
    lane_root = tmp / "proj.lanes" / "agent-1-f00f00"
    lane_root.parent.mkdir()
    _git(proj, "worktree", "add", "-q", "-b", branch, str(lane_root))
    lane = {"root": str(lane_root), "branch": branch, "base": "main",
            "repo": str(proj)}
    check("foreign lane: a real lane passes the identity check",
          lanes._is_worktree(str(lane_root), str(proj))
          and lanes.lane_folder_matches(lane))
    real_probe = lanes._is_worktree
    lanes._is_worktree = lambda root, repo: False   # git timed out, say
    try:
        try:
            lanes.lane_status(lane)
            perr = None
        except lanes.LaneError as exc:
            perr = exc
    finally:
        lanes._is_worktree = real_probe
    check("foreign lane: a lane git could not read is unknown, never "
          "missing", perr is not None and perr.code == "git", perr)
    link = tmp / "via-junction"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(proj)],
                   capture_output=True, creationflags=_NO_WINDOW)
    if link.is_dir():
        check("foreign lane: ...and so does its repo named through a "
              "junction", lanes._is_worktree(str(lane_root), str(link))
              and lanes.lane_folder_matches({**lane, "repo": str(link)}))
        os.rmdir(link)

    # the lane's worktree goes, and a standalone repo takes its exact path
    _git(proj, "worktree", "remove", str(lane_root))
    lane_root.mkdir()
    _git(lane_root, "init", "-q", "-b", "main")
    (lane_root / "salvaged.txt").write_text("keep me")
    before = sorted(os.listdir(lane_root))
    check("foreign lane: a standalone repo at the lane path fails the "
          "identity check", not lanes._is_worktree(str(lane_root), str(proj))
          and not lanes.lane_folder_matches(lane))
    check("foreign lane: ...though its shape passes the old one",
          lanes_same(_git(lane_root, "rev-parse", "--show-toplevel"),
                     str(lane_root)))

    spec = build_spec(AgentKind.CLAUDE, "Agent 1", cwd=str(lane_root))
    spec.lane = dict(lane)
    mgr = WorkspaceManager()
    ws = mgr.create_workspace("Repo", str(proj))
    mgr.add_terminal(ws.id, spec, autostart=False)
    data = mgr.to_session_dict()
    data["workspaces"][0]["terminals"][-1]["running"] = True
    again = WorkspaceManager()
    audits = []
    again.audit = audits.append
    again.load_session_dict(data)
    agent = again.workspaces[0].agents[-1]
    check("foreign lane: restore keeps the lane path and holds the start",
          lanes_same(agent.spec.cwd, str(lane_root))
          and bool(agent.start_hold()), agent.start_hold())
    check("foreign lane: ...queues it for repair, audited",
          again.take_lane_repairs() == [(again.workspaces[0].id, agent.id)]
          and any("RESTORE-HOLD lane-foreign" in a for a in audits), audits)
    started = []
    agent.worker.start = lambda: started.append(agent.spec.cwd)
    agent.start()
    check("foreign lane: a start while held launches nothing", started == [])
    check("foreign lane: ...and a save keeps it running",
          again.to_session_dict()["workspaces"][0]["terminals"][-1]["running"]
          is True)

    try:
        lanes.repair_lane(lane)
        err = None
    except lanes.LaneError as exc:
        err = exc
    check("foreign lane: repair refuses with LaneError exists",
          err is not None and err.code == "exists", err)
    check("foreign lane: ...saying the folder belongs to another repository",
          err is not None and "another repository" in str(err), err)
    check("foreign lane: ...and leaves the folder exactly as it was",
          sorted(os.listdir(lane_root)) == before
          and (lane_root / ".git").is_dir()
          and not (lane_root / ".venv").exists())
    try:
        lanes.lane_status(lane)
        serr = None
    except lanes.LaneError as exc:
        serr = exc
    check("foreign lane: status refuses it rather than call the lane "
          "missing (it may only have moved)",
          serr is not None and serr.code == "exists", serr)
    res = lanes.retire_lane(lane, wait_s=0)
    check("foreign lane: ...so closing the card retires nothing",
          not res.removed and sorted(os.listdir(lane_root)) == before
          and _git(proj, "rev-parse", "--verify", branch), res)
    for m in (mgr, again):
        for w in list(m.workspaces):
            m.remove_workspace(w.id)
    app.processEvents()
    shutil.rmtree(tmp, ignore_errors=True)


def lanes_same(a, b) -> bool:
    from app import lanes
    return lanes.same_path(a, b)


def test_lanes_window():
    """Lanes through the real window: with every toggle off a git workspace
    offers the box unticked and runs no git at all, Count 3 makes 3 lanes,
    a lane failure still starts the agent in the workspace folder, closing
    removes an empty lane and keeps one with work, the picker revives a
    retired lane's conversation at its identical path, a failed revive never
    runs in the workspace folder, and with the switch off an existing lane
    still repairs and retires."""
    from PySide6.QtWidgets import QApplication, QDialog
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from app.widgets.main_window import AddTerminalDialog
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-lanes-win-"))
    work = _make_repo(tmp)
    lanes_dir = tmp / "proj.lanes"
    store = SessionStore(path=tmp / "session.json")
    win = create_main_window(store)
    win._save_timer.stop()
    ws = win.manager.create_workspace("Repo", str(work))
    seen = []

    def run_dialog(setup=None):
        """Drive _on_add_terminal_clicked with the dialog's exec stubbed."""
        orig = AddTerminalDialog.exec

        def fake_exec(dlg):
            resume_list_loaded(dlg)
            seen.append(dlg)
            if setup is not None:
                setup(dlg)
            return QDialog.DialogCode.Accepted
        AddTerminalDialog.exec = fake_exec
        try:
            before = list(ws.agents)
            win._on_add_terminal_clicked(ws.id)
        finally:
            AddTerminalDialog.exec = orig
        return [a for a in ws.agents if a not in before]

    with _stub_starts() as starts:
        # --- every toggle OFF: the box is offered, unticked, no git --------
        with _record_git() as gitlog:
            new = run_dialog()
            app.processEvents()
        agent = new[0]
        check("lanes window: OFF still offers the lane box in a git workspace, "
              "unticked", seen[-1].lane_check is not None
              and seen[-1].lane_check.isEnabled()
              and not seen[-1].lane_check.isChecked())
        check("lanes window: OFF runs no git command at all",
              gitlog.calls == [], gitlog.calls)
        check("lanes window: OFF starts a Claude agent in the workspace folder",
              agent.spec.lane == {}
              and starts.cwds(agent.spec.name) == [str(work)],
              starts.calls)
        check("lanes window: OFF leaves no lanes folder", not lanes_dir.exists())
        check("lanes window: ...and no lane machinery runs",
              not win.lane_service.is_running())

        # --- the dialog with the switch ON ---------------------------------
        win.top_bar.agent_lanes_btn.click()
        check("lanes window: the switch ticks lanes without a restart",
              win.lane_default(ws))

        # --- Count 3: three lanes, created serially, started after ---------
        starts.calls.clear()

        def three(d):
            d.count_plus.click()
            d.count_plus.click()
        trio = run_dialog(three)
        check("lanes window: Count 3 opens 3 agents", len(trio) == 3, len(trio))
        roots = [a.spec.lane.get("root") for a in trio]
        check("lanes window: each gets its own lane folder and branch",
              len(set(roots)) == 3 and all(roots)
              and len({a.spec.lane["branch"] for a in trio}) == 3, roots)
        check("lanes window: the lane is recorded before the save the add makes",
              all(t.get("lane", {}).get("root") in roots for t in
                  win.manager.to_session_dict()["workspaces"][-1]["terminals"]
                  if t.get("lane")))
        check("lanes window: nobody starts before their lane exists",
              starts.calls == [] and all(a.start_hold() for a in trio))
        win.lane_ops.drain(60)
        check("lanes window: all three lanes exist as worktrees",
              all(_git(r, "rev-parse", "--abbrev-ref", "HEAD").startswith(
                  "hive/") for r in roots))
        check("lanes window: each agent then starts once, in its own lane",
              [starts.cwds(a.spec.name) for a in trio]
              == [[a.spec.lane["root"]] for a in trio], starts.calls)
        check("lanes window: the base is recorded once the lane exists",
              all(a.spec.lane["base"] == "main" for a in trio))
        check("lanes window: LANE-CREATE is audited for each",
              _log(store).count("LANE-CREATE") == 3)
        laned = trio[0]
        prompt = laned.spec.system_prompt
        check("lanes window: the system prompt names the lane and branch",
              laned.spec.lane["root"] in prompt
              and laned.spec.lane["branch"] in prompt
              and "integrated" in prompt)
        check("lanes window: the board stays the workspace's own, by absolute "
              "path", ws.board.path in prompt and os.path.isabs(ws.board.path)
              and laned.spec.extra_dirs == [ws.board.dir])
        check("lanes window: no relative .aihive path is handed to an agent",
              all(os.path.isabs(d) for d in laned.spec.extra_dirs)
              and ".aihive" not in prompt.replace(ws.board.path, "")
              .replace(ws.board.roster_path, "")
              and os.path.isabs(ws.board.roster_path)
              and not os.path.exists(os.path.join(laned.spec.lane["root"],
                                                  ".aihive")))
        check("lanes window: an agent with no lane keeps the plain prompt",
              "worktree" not in agent.spec.system_prompt)

        # --- a lane failure still starts the agent, in the workspace folder -
        clash_uid = "c1a5c1" + "0" * 26
        squat = lanes_dir / "clash-c1a5c1"
        squat.mkdir(parents=True)
        (squat / "mine.txt").write_text("not yours")

        def clash_spec(dlg, cwd=""):
            spec = build_spec(AgentKind.CLAUDE, "Clash", cwd=cwd)
            spec.uid = clash_uid
            return spec
        orig_rs = AddTerminalDialog.result_spec
        AddTerminalDialog.result_spec = clash_spec
        try:
            clash = run_dialog()[0]
        finally:
            AddTerminalDialog.result_spec = orig_rs
        win.lane_ops.drain(30)
        check("lanes window: a failed lane leaves the agent with no lane",
              clash.spec.lane == {} and lanes_same(clash.spec.cwd, str(work)))
        check("lanes window: ...and still starts it, in the workspace folder",
              starts.cwds("Clash") == [str(work)], starts.calls)
        check("lanes window: ...audited as LANE-FAIL",
              "LANE-FAIL exists create agent='Clash'" in _log(store))
        check("lanes window: ...without touching the folder in the way",
              (squat / "mine.txt").read_text() == "not yours"
              and "hive/clash-c1a5c1" not in _git(work, "branch", "--list"))

        # --- close: an empty lane goes, a lane with work stays -------------
        empty, busy, live = trio
        (Path(busy.spec.lane["root"]) / "a.txt").write_text("work\n")
        _git(busy.spec.lane["root"], "commit", "-q", "-am", "busy work")
        busy_lane = dict(busy.spec.lane)
        win._close_agent(ws.id, empty.id)
        win._close_agent(ws.id, busy.id)
        win.lane_ops.drain(30)
        check("lanes window: closing a clean, merged lane removes it",
              not os.path.exists(empty.spec.lane["root"])
              and "LANE-REMOVE" in _log(store))
        check("lanes window: closing a lane with commits keeps it",
              os.path.isdir(busy_lane["root"]) and "LANE-KEEP" in _log(store))
        box = win._lane_boxes[-1] if win._lane_boxes else None
        check("lanes window: ...and says so, with no delete button",
              box is not None and "1 unmerged commit" in box.text()
              and "kept" in box.text()
              and [b.text() for b in box.buttons()] == ["Keep", "Open folder"],
              box.text() if box else None)
        if box is not None:
            box.close()
        check("lanes window: closing the cards removed the agents",
              empty not in ws.agents and busy not in ws.agents)

        # --- revive a retired lane's conversation --------------------------
        sid_kept = "bbbbbbbb-0000-4000-8000-000000000002"
        sid_live = "cccccccc-0000-4000-8000-000000000003"
        _write_transcript(busy_lane["root"], sid_kept, busy_lane["branch"],
                          "finish the parser")
        _write_transcript(live.spec.lane["root"], sid_live,
                          live.spec.lane["branch"], "a live agent's chat")
        pick = {}

        def choose(dlg):
            i = dlg.resume_combo.findData(sid_kept)
            pick["label"] = dlg.resume_combo.itemText(i) if i >= 0 else ""
            pick["live"] = dlg.resume_combo.findData(sid_live)
            dlg.resume_combo.setCurrentIndex(i)
            pick["text"] = dlg.lane_check.text()
            pick["count"] = dlg.count()
        _drop_lane_folder(busy_lane["root"])     # make the revive repair it
        starts.calls.clear()
        revived = run_dialog(choose)[0]
        check("lanes picker: a retired lane's conversation is listed",
              "lane " + os.path.basename(busy_lane["root"]) in pick["label"],
              pick)
        check("lanes picker: a live agent's lane conversation is hidden",
              pick["live"] == -1, pick)
        check("lanes picker: picking it says it resumes in its own lane, "
              "Count 1", pick["text"] == "Resumes in its own lane"
              and pick["count"] == 1, pick)
        check("lanes picker: the revived agent records the same lane",
              revived.spec.lane["root"] == busy_lane["root"]
              and revived.spec.lane["branch"] == busy_lane["branch"])
        check("lanes picker: nothing starts before the lane is back",
              starts.calls == [])
        win.lane_ops.drain(30)
        check("lanes picker: the lane is repaired at the identical path, "
              "commits intact", os.path.isdir(busy_lane["root"])
              and _git(busy_lane["root"], "log", "-1", "--format=%s")
              == "busy work")
        args = starts.calls[0][2] if starts.calls else []
        check("lanes picker: then it resumes that conversation, in the lane",
              starts.cwds(revived.spec.name) == [busy_lane["root"]]
              and "--resume" in args and sid_kept in args, starts.calls)
        check("lanes picker: LANE-REVIVE is audited",
              "LANE-REVIVE" in _log(store))

        # --- a revive that fails never runs in the workspace folder --------
        ghost = lanes_dir / "ghost-123456"
        ghost.mkdir()
        (ghost / "stray.txt").write_text("someone else's")
        sid_ghost = "dddddddd-0000-4000-8000-000000000004"
        _write_transcript(str(ghost), sid_ghost, "hive/ghost-123456",
                          "an orphan")
        starts.calls.clear()
        boxes_before = len(win._lane_boxes)
        gone = run_dialog(lambda d: d.resume_combo.setCurrentIndex(
            d.resume_combo.findData(sid_ghost)))
        win.lane_ops.drain(30)
        check("lanes picker: a failed revive starts nothing",
              starts.calls == [], starts.calls)
        check("lanes picker: ...and drops the card instead of using the "
              "workspace folder", all(a not in ws.agents for a in gone))
        check("lanes picker: ...and tells the user",
              len(win._lane_boxes) > boxes_before
              and "not resumed" in win._lane_boxes[-1].text())
        check("lanes picker: ...leaving the folder in the way untouched",
              (ghost / "stray.txt").exists())
        for b in list(win._lane_boxes):
            b.close()

        # --- switch OFF: an existing lane still loads, repairs, retires ----
        win.top_bar.agent_lanes_btn.click()
        # its laned agents turned the workspace's own toggle on as well
        win.manager.set_workspace_lanes(ws.id, False)
        check("lanes window: the switch is off again", not win.lane_default(ws))
        live_lane = dict(live.spec.lane)
        win._save_session()
        win._save_timer.stop()
        win.close()
        app.processEvents()
        _drop_lane_folder(live_lane["root"],
                          win.lane_ops.lock_for(live_lane["repo"]))
        again = create_main_window(SessionStore(path=tmp / "session.json"))
        again._save_timer.stop()
        ws2 = next(w for w in again.manager.workspaces if w.name == "Repo")
        back = next((a for a in ws2.agents
                     if a.spec.lane.get("root") == live_lane["root"]), None)
        check("lanes window: with the switch off a laned agent still loads with "
              "its lane", back is not None and not again.lane_default(ws2))
        check("lanes window: ...and the restored lane runs the lane service",
              again.lane_service.is_running())
        check("lanes window: ...in its lane folder, not the workspace folder",
              back is not None and lanes_same(back.spec.cwd, live_lane["root"]))
        again.lane_ops.drain(30)
        check("lanes window: ...its missing folder is repaired in place",
              os.path.isdir(live_lane["root"]) and "LANE-REPAIR" in _log(store))
        check("lanes window: ...and it may start again",
              back is not None and not back.start_hold())
        again._close_agent(ws2.id, back.id)
        again.lane_ops.drain(30)
        check("lanes window: ...and closing it retires the lane",
              not os.path.exists(live_lane["root"]))
        others = [a for a in again.manager.all_agents() if a.spec.lane]
        check("lanes window: the service keeps running while another lane "
              "exists", bool(others) and again.lane_service.is_running(),
              [a.spec.name for a in others])
        for other in others:
            again._close_agent(again.manager.workspace_of(other.id).id,
                               other.id)
        again.lane_ops.drain(30)
        check("lanes window: ...and closing the last laned card stops it",
              not again.lane_service.is_running())
        for b in list(again._lane_boxes):
            b.close()
        again._save_timer.stop()
        again.close()
        app.processEvents()
    check("lanes window: the real .venv survived every removal",
          (work / ".venv" / "marker.txt").read_text() == "real venv")
    shutil.rmtree(tmp, ignore_errors=True)


def test_lane_dialog_tick_by_kind():
    """The New Agent dialog's Own lane box with the lane default on: ticked
    for every AI kind that can have a lane, off for a shell, the user's
    untick kept across a Type change, absent outside git, and unticked and
    off once the pick resumes a conversation of the workspace folder."""
    from PySide6.QtWidgets import QApplication
    from app.process_worker import AgentKind
    from app.widgets.main_window import AddTerminalDialog

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-lanes-dialog-"))
    work = _make_repo(tmp)
    dlg = AddTerminalDialog("Agent 9", cwd=str(work), lane_default=True,
                            repo_root=str(work))
    cb = dlg.lane_check
    check("lanes dialog: ON shows the checkbox, ticked for Claude in a git "
          "workspace", cb is not None and cb.isChecked() and cb.isEnabled()
          and dlg.wants_lane())
    ps = dlg.kind_combo.findData(AgentKind.POWERSHELL)
    dlg.kind_combo.setCurrentIndex(ps)
    check("lanes dialog: a shell gets no lane",
          not cb.isChecked() and not cb.isEnabled() and not dlg.wants_lane())
    codex = dlg.kind_combo.findData(AgentKind.OPENAI)
    if codex >= 0:
        dlg.kind_combo.setCurrentIndex(codex)
        check("lanes dialog: a Codex agent gets a lane too, ticked by the "
              "same default", cb.isChecked() and cb.isEnabled()
              and dlg.wants_lane())
    gemini = dlg.kind_combo.findData(AgentKind.GEMINI)
    if gemini >= 0:
        dlg.kind_combo.setCurrentIndex(gemini)
        check("lanes dialog: a Gemini agent gets a lane too, ticked by "
              "the same default", cb.isChecked() and cb.isEnabled()
              and dlg.wants_lane())
    grok = dlg.kind_combo.findData(AgentKind.GROK)
    if grok >= 0:
        dlg.kind_combo.setCurrentIndex(grok)
        check("lanes dialog: a Grok agent gets a lane too, ticked by "
              "the same default", cb.isChecked() and cb.isEnabled()
              and dlg.wants_lane())
    muse = dlg.kind_combo.findData(AgentKind.MUSE)
    if muse >= 0:
        dlg.kind_combo.setCurrentIndex(muse)
        check("lanes dialog: a Muse agent gets a lane too, ticked by "
              "the same default", cb.isChecked() and cb.isEnabled()
              and dlg.wants_lane())
    dlg.kind_combo.setCurrentIndex(dlg.kind_combo.findData(AgentKind.CLAUDE))
    check("lanes dialog: back on Claude it is ticked again",
          cb.isChecked() and cb.isEnabled())
    cb.click()
    dlg.kind_combo.setCurrentIndex(ps)
    dlg.kind_combo.setCurrentIndex(dlg.kind_combo.findData(AgentKind.CLAUDE))
    check("lanes dialog: the user's untick survives a Type change",
          not cb.isChecked() and cb.isEnabled() and not dlg.wants_lane())
    dlg.deleteLater()
    nogit = AddTerminalDialog("Agent 9", cwd=str(tmp), lane_default=True,
                              repo_root="")
    check("lanes dialog: a folder outside git has no lane box at all",
          nogit.lane_check is None and not nogit.wants_lane())
    nogit.deleteLater()
    sid_ws = "aaaaaaaa-0000-4000-8000-000000000001"
    _write_transcript(str(work), sid_ws, "main", "an old main chat")
    dlg = AddTerminalDialog("Agent 9", cwd=str(work), lane_default=True,
                            repo_root=str(work))
    resume_list_loaded(dlg)
    dlg.resume_combo.setCurrentIndex(dlg.resume_combo.findData(sid_ws))
    check("lanes dialog: resuming a workspace-folder conversation unticks "
          "and disables the lane", not dlg.lane_check.isChecked()
          and not dlg.lane_check.isEnabled() and not dlg.wants_lane())
    dlg.deleteLater()
    shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------- awareness ---

def _lane_for(work: Path, name: str, uid: str) -> dict:
    """A real lane created the way the app does it (create_lane)."""
    from app import lanes
    plan = lanes.plan_lane(str(work), str(work), name, uid)
    return lanes.create_lane(plan.lane_dict())


def test_reviews_are_pragmatic_and_remember():
    """Reviews went up to 13 rounds on one task: Codex had no brief from AI
    Hive, and each run started from zero, raising ignored findings again.
    Every reviewer now gets the bar for what matters and the commit
    messages that say what was ignored, and one that finished a review of
    this work is pointed at what changed since. The prompt goes to stdin,
    and a finished review prints how to act on it."""
    import contextlib
    import io
    import subprocess as sp
    from unittest.mock import patch
    from app import reviewers
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-pragmatic-"))
    work = _make_repo(tmp)
    lane = _lane_for(work, "Agent A", "d0e7a2" + "0" * 26)
    root = lane["root"]
    base = "origin/main"
    codex = {"provider": "openai", "model": "gpt-6.2-sol", "effort": "high"}
    claude = {"provider": "claude", "model": "claude-opus-5-6",
              "effort": "high"}
    asked, prompts = [], {}

    class FakeProc:
        pid = 0

        def __init__(self, argv, stdin=None, stdout=None, **_kw):
            asked.append(argv)
            prompts[argv[0]] = stdin.read().decode("utf-8")
            # as Codex does, print the prompt back first
            stdout.write(prompts[argv[0]].encode("utf-8") + b"\nNO FINDINGS")

        def wait(self):
            return 0

        def poll(self):
            return 0

    def review(rs):
        """One aihive-review in the lane, its CLIs faked."""
        path = tmp / "r.json"
        path.write_text(json.dumps({"version": reviewers.FILE_VERSION,
                                    "reviewers": rs}))
        prompts.clear()
        out, here = io.StringIO(), os.getcwd()
        real = sp.Popen

        def popen(argv, *a, **kw):
            if str(argv[0]).startswith("fake-"):
                return FakeProc(argv, *a, **kw)
            return real(argv, *a, **kw)
        env = {reviewers.REVIEWERS_ENV: str(path),
               "NoDefaultCurrentDirectoryInExePath": "1"}
        os.chdir(root)
        try:
            with (patch.dict(os.environ, env),
                  patch.object(reviewers.subprocess, "Popen", popen),
                  patch.object(reviewers, "_program",
                               lambda p, programs: "fake-" + p),
                  contextlib.redirect_stdout(out)):
                code = reviewers.main(["--base", base])
        finally:
            os.chdir(here)
        return code, out.getvalue()

    _commit(root, "f.txt", "1\n", "feature 100% {done}")
    first = _git(root, "rev-parse", "HEAD")
    code, text = review([codex, claude])
    check("pragmatic review: every reviewer is told the bar and that no "
          "findings is a good result, on stdin and never in its command",
          code == 0 and len(prompts) == 2
          and all(reviewers.REVIEW_BAR in p and "NO FINDINGS" in p
                  and "feature 100% {done}" in p
                  and "already reviewed" not in p for p in prompts.values())
          and not any(reviewers.REVIEW_BAR in a for v in asked for a in v)
          and asked and all("--base" not in v for v in asked),
          (code, prompts, asked, text))
    check("pragmatic review: a finished review prints how to act on it",
          reviewers.REVIEW_RULES in text, text)

    _commit(root, "f.txt", "2\n", "fix\n\nIgnored: rename x, only style")
    _code, _text = review([codex, claude])
    check("pragmatic review: the next one looks at what changed since and "
          "gets what was ignored",
          all(f"up to commit {first}" in p and "only style" in p
              for p in prompts.values()) and len(prompts) == 2, prompts)
    review([codex, claude])
    check("pragmatic review: one run again on the same files reads "
          "everything", len(prompts) == 2 and not any(
              "already reviewed" in p for p in prompts.values()), prompts)

    _commit(root, "f.txt", "3\n", "fix 2\n\nYou've hit your usage limit.")
    asks = reviewers.review_prompt(codex, base, root)
    check("pragmatic review: a commit message that quotes a limit error "
          "never reads as one, and the prompt Codex prints back is left out",
          "hit your usage limit" in asks and not reviewers.hit_limit(asks)
          and "Be pragmatic" not in text
          and "[the review brief]" in text, text)
    other = {**codex, "model": "gpt-6.2-astra"}
    check("pragmatic review: a reviewer new to this work reads everything",
          "already reviewed" not in reviewers.review_prompt(
              other, base, root)
          and "already reviewed" in reviewers.review_prompt(
              codex, base, root))
    _git(root, "commit", "-q", "--amend", "-m", "rewritten")
    _git(root, "reset", "-q", "--soft", base)
    _git(root, "commit", "-q", "-m", "squashed")
    check("pragmatic review: history rewritten past the reviewed commit "
          "gets a full review", "already reviewed" not in
          reviewers.review_prompt(codex, base, root))
    _drop_lane_folder(root)
    shutil.rmtree(tmp, ignore_errors=True)


def _commit(cwd, path: str, text: str, msg: str = "change") -> None:
    p = Path(cwd) / path
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    _git(cwd, "add", "-A")
    _git(cwd, "commit", "-q", "-m", msg)


def _reviewed(root, base: str = "origin/main") -> None:
    """Record a finished aihive-review of the lane's HEAD, as the review
    runner does when every reviewer finishes (reviewers.write_receipt)."""
    from app import reviewers
    assert reviewers.write_receipt(str(root), base)


def _entry(uid: str, name: str, lane: dict, ws_id: str = "ws") -> dict:
    return {"uid": uid, "agent": name, "ws_id": ws_id, "lane": lane}


def _push_to_base(tmp: Path, work: Path, path: str, text: str) -> None:
    """Someone else lands a commit on origin/main (from a separate clone)."""
    other = tmp / f"other-{len(list(tmp.iterdir()))}"
    _git(tmp, "clone", "-q", str(tmp / "proj-origin.git"), str(other))
    _commit(other, path, text, "landed on main")
    _git(other, "push", "-q", "origin", "main")


def test_lane_awareness_core():
    """app/lanes.py Phase 2, on real temp repos: what a lane holds
    (committed, uncommitted, what the base changed since the fork), overlap
    and real-merge conflict detection between lanes and with the base, the
    old-git fallback, the merge cache, the fast-forward refresh, the repo
    path mapping for the File Map, and .worktreeinclude copies."""
    from app import lanes

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-lanes-aware-"))
    work = _make_repo(tmp)
    a = _lane_for(work, "Agent A", "aaaaaa" + "0" * 26)
    b = _lane_for(work, "Agent B", "bbbbbb" + "0" * 26)
    c = _lane_for(work, "Agent C", "cccccc" + "0" * 26)
    ea, eb, ec = (_entry("A", "Agent A", a), _entry("B", "Agent B", b),
                  _entry("C", "Agent C", c))

    # --- status parsing: modified, untracked with a space, a rename --------
    (Path(a["root"]) / "a.txt").write_text("a edited\n")
    (Path(a["root"]) / "new file.txt").write_text("n\n")
    _git(a["root"], "mv", "sub/b.txt", "sub/renamed.txt")
    paths = lanes.status_paths(a["root"])
    check("lanes aware: status lists a modified file", "a.txt" in paths, paths)
    check("lanes aware: ...an untracked file, spaces intact",
          "new file.txt" in paths, paths)
    check("lanes aware: ...and the new name of a rename",
          "sub/renamed.txt" in paths and "sub/b.txt" not in paths, paths)
    _git(a["root"], "mv", "sub/renamed.txt", "sub/b.txt")
    os.remove(Path(a["root"]) / "new file.txt")
    _git(a["root"], "checkout", "--", "a.txt")
    check("lanes aware: a clean lane lists nothing",
          lanes.status_paths(a["root"]) == [])

    snap = lanes.snapshot_repo(str(work), [ea, eb, ec])
    check("lanes aware: fresh lanes overlap nowhere",
          snap.overlaps == {} and all(s.exists and s.head for s in snap.lanes),
          snap.overlaps)
    check("lanes aware: git here supports the in-memory merge",
          snap.merge_tree)

    # --- A commits a.txt, B has it uncommitted: an overlap, not a conflict --
    _commit(a["root"], "a.txt", "A's version\n")
    (Path(b["root"]) / "a.txt").write_text("B's draft\n")
    snap = lanes.snapshot_repo(str(work), [ea, eb, ec])
    sa, sb = snap.lane("A"), snap.lane("B")
    check("lanes aware: committed files and ahead count",
          sa.committed == ["a.txt"] and sa.ahead == 1, (sa.committed, sa.ahead))
    check("lanes aware: uncommitted files", sb.dirty == ["a.txt"], sb.dirty)
    ova = snap.overlaps.get("A", [])
    check("lanes aware: A sees B's uncommitted change to a.txt",
          [(o.path, o.peer_uid, o.state) for o in ova]
          == [("a.txt", "B", "dirty")], ova)
    check("lanes aware: B sees A's committed change",
          [(o.path, o.peer_uid, o.state) for o in snap.overlaps.get("B", [])]
          == [("a.txt", "A", "committed")])
    check("lanes aware: C, which touched nothing, sees nothing",
          "C" not in snap.overlaps)
    idx = snap.index()
    check("lanes aware: lanes.json index has both owners of a.txt",
          sorted(o["uid"] for o in idx.get("a.txt", [])) == ["A", "B"], idx)
    view = snap.view("A")
    check("lanes aware: the view reads as an overlap",
          view.state == "overlap" and view.touching() == ["a.txt"])

    # --- B commits a clashing version: a real conflict ---------------------
    _git(b["root"], "add", "a.txt")
    _git(b["root"], "commit", "-q", "-m", "B")
    cache = {}
    with _record_git() as g:
        snap = lanes.snapshot_repo(str(work), [ea, eb, ec], cache)
    check("lanes aware: two committed clashing changes CONFLICT",
          [o.state for o in snap.overlaps["A"]] == ["conflicts"]
          and snap.view("B").state == "conflict", snap.overlaps)
    check("lanes aware: the index marks both sides conflicts",
          {o["state"] for o in snap.index()["a.txt"]} == {"conflicts"})
    check("lanes aware: the conflict came from a real merge-tree run",
          any(c[:1] == ["merge-tree"] for c in g.calls))
    with _record_git() as g:
        lanes.snapshot_repo(str(work), [ea, eb, ec], cache)
    check("lanes aware: unchanged heads reuse the cached merge result",
          not any(c[:1] == ["merge-tree"] for c in g.calls))

    # --- old git: file overlap only, never a made-up conflict --------------
    saved = list(lanes._git_version)
    lanes._git_version[:] = [(2, 30)]
    try:
        old = lanes.snapshot_repo(str(work), [ea, eb, ec])
    finally:
        lanes._git_version[:] = saved
    check("lanes aware: git < 2.38 still reports the overlap, as committed",
          not old.merge_tree
          and [o.state for o in old.overlaps["A"]] == ["committed"])

    # --- the base moves under C and A ---------------------------------------
    _commit(c["root"], "sub/b.txt", "C's b\n")
    _push_to_base(tmp, work, "sub/b.txt", "main's b\n")
    check("lanes aware: fetch_base fetches origin's base",
          lanes.fetch_base(str(work), "main"))
    snap = lanes.snapshot_repo(str(work), [ea, eb, ec])
    scc = snap.lane("C")
    check("lanes aware: the base's changes since the fork are seen",
          scc.behind == 1 and scc.base_changed == ["sub/b.txt"],
          (scc.behind, scc.base_changed))
    ovc = snap.overlaps.get("C", [])
    check("lanes aware: C conflicts with origin/main on sub/b.txt",
          [(o.path, o.peer_uid, o.peer, o.state) for o in ovc]
          == [("sub/b.txt", "", "origin/main", "conflicts")], ovc)
    check("lanes aware: A, which never touched sub/b.txt, is not told",
          all(o.peer_uid for o in snap.overlaps.get("A", [])))
    text = lanes.describe_overlap(ovc[0])
    check("lanes aware: the base notice names the file and says merge",
          "sub/b.txt" in text and "Merge origin/main" in text
          and "—" not in text, text)
    peer_text = lanes.describe_overlap(snap.overlaps["A"][0])
    check("lanes aware: a peer notice names the agent, branch and file",
          "Agent B" in peer_text and b["branch"] in peer_text
          and "a.txt" in peer_text and "—" not in peer_text, peer_text)

    # --- a missing lane is reported, never raised ---------------------------
    gone = _entry("G", "Gone", {**c, "root": str(tmp / "proj.lanes" / "x")})
    snap = lanes.snapshot_repo(str(work), [ea, gone])
    check("lanes aware: a lane whose folder is gone reads as missing",
          not snap.lane("G").exists and snap.view("G").state == "clean")

    # --- the fast-forward refresh -------------------------------------------
    d = _lane_for(work, "Agent D", "dddddd" + "0" * 26)
    _push_to_base(tmp, work, "a.txt", "main moved\n")
    lanes.fetch_base(str(work), "main")
    st = lanes.lane_status(d)
    check("lanes aware: an empty lane falls behind when the base moves",
          st.behind == 1 and st.ahead == 0, (st.behind, st.ahead))
    moved = lanes.refresh_lane(d)
    check("lanes aware: refresh fast-forwards an empty lane to its base",
          moved == "origin/main"
          and _git(d["root"], "rev-parse", "HEAD")
          == _git(work, "rev-parse", "origin/main"))
    check("lanes aware: refreshing again is a no-op", lanes.refresh_lane(d) == "")
    (Path(d["root"]) / "a.txt").write_text("wip\n")
    try:
        lanes.refresh_lane(d)
        refused = ""
    except lanes.LaneError as exc:
        refused = exc.code
    check("lanes aware: refresh refuses a dirty lane", refused == "dirty")
    try:
        lanes.refresh_lane(a)
        refused = ""
    except lanes.LaneError as exc:
        refused = exc.code
    check("lanes aware: refresh refuses a lane with commits of its own",
          refused == "unmerged")

    # --- File Map path mapping ----------------------------------------------
    roots = {a["root"]: str(work)}
    check("lanes aware: a lane file maps to the repo's own path",
          lanes.to_repo_path(os.path.join(a["root"], "sub", "b.txt"), roots)
          == os.path.join(str(work), "sub", "b.txt"))
    near = a["root"] + "x"
    check("lanes aware: a sibling folder with a longer name is not the lane",
          lanes.to_repo_path(os.path.join(near, "f.txt"), roots)
          == os.path.join(near, "f.txt"))
    check("lanes aware: a path outside every lane is left alone",
          lanes.to_repo_path(str(tmp / "f.txt"), roots) == str(tmp / "f.txt"))

    # --- .worktreeinclude ---------------------------------------------------
    _push_to_base(tmp, work, ".gitignore",
                  ".venv/\nnode_modules/\nbuild/\n.env\nsecrets/\n")
    _git(work, "pull", "-q", "--ff-only")
    (work / ".env").write_text("TOKEN=1\n")
    (work / "secrets").mkdir()
    (work / "secrets" / "key.txt").write_text("k\n")
    (work / "build").mkdir(exist_ok=True)
    (work / "build" / "out.bin").write_text("big\n")
    (work / ".venv" / "lib.txt").write_text("venv file\n")
    (work / ".worktreeinclude").write_text(".env\nsecrets/\n.venv/\na.txt\n")
    e = _lane_for(work, "Agent E", "eeeeee" + "0" * 26)
    er = Path(e["root"])
    check("lanes aware: .worktreeinclude copies an ignored .env",
          (er / ".env").read_text() == "TOKEN=1\n")
    check("lanes aware: ...and an ignored folder's files",
          (er / "secrets" / "key.txt").is_file())
    check("lanes aware: ...but not an ignored file it does not name",
          not (er / "build").exists())
    check("lanes aware: ...nor anything under a junction (the lane's .venv "
          "is still the link, not a copied folder)",
          lanes.is_junction(str(er / ".venv")))
    check("lanes aware: ...and a tracked file stays git's",
          (er / "a.txt").read_text() == "main moved\n")
    check("lanes aware: the copies do not show as lane changes",
          lanes.status_paths(e["root"]) == [], lanes.status_paths(e["root"]))


def _run_hook(payload, env_extra: dict, stdin_raw: str | None = None,
              events: str = ""):
    """app/session_hook.py exactly as Claude runs it: a subprocess, JSON on
    stdin. Returns (exit code, stdout)."""
    from app import session_hook
    env = {k: v for k, v in os.environ.items()
           if k not in session_hook.LANE_ENV_KEYS}
    env.update(env_extra)
    raw = stdin_raw if stdin_raw is not None else json.dumps(payload)
    r = subprocess.run([sys.executable, session_hook.__file__, "", events],
                       input=raw, capture_output=True, text=True, env=env,
                       timeout=30, creationflags=_NO_WINDOW)
    return r.returncode, r.stdout.strip()


def _context(out: str) -> str:
    if not out:
        return ""
    try:
        return json.loads(out)["hookSpecificOutput"]["additionalContext"]
    except (ValueError, KeyError, TypeError):
        return f"<unparsable: {out!r}>"


def test_lane_hooks():
    """The overlap hook and lane notices (app/session_hook.py), run as the
    subprocess Claude runs: additionalContext only on a real overlap, once
    per (file, peer, level), a base warning, an outside-the-lane warning,
    silence without the env vars, with the switch off and on garbage, and
    the notices injected once, skipping stale ones and ones already told.
    Plus the lane settings file: the SessionStart matcher never gains
    `startup`, and the lane hooks exist only in the lane file."""
    from app import session_hook

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-lanes-hook-"))
    repo, root, peer_root = tmp / "proj", tmp / "proj.lanes" / "me-aaaaaa", \
        tmp / "proj.lanes" / "peer-bbbbbb"
    for d in (repo, root, peer_root):
        d.mkdir(parents=True)
    aihive = repo / ".aihive"
    index = aihive / "lanes.json"
    notices = aihive / "notices" / "me.jsonl"
    seen = aihive / "seen" / "me.json"
    def write_index(d):
        # stamped like LaneService does: a lanes.json older than
        # LANES_STALE_S counts as switched off
        session_hook.write_lanes_index(str(index), {**d, "ts": time.time()})

    env = {session_hook.LANE_UID_ENV: "me",
           session_hook.LANE_ROOT_ENV: str(root),
           session_hook.LANE_REPO_ENV: str(repo),
           session_hook.LANES_INDEX_ENV: str(index),
           session_hook.LANE_NOTICES_ENV: str(notices),
           session_hook.LANE_SEEN_ENV: str(seen)}
    data = {"version": 1, "enabled": True,
            "lanes": {"me": {"base_ref": "origin/main",
                             "base_changed": ["app/base.py"]}},
            "files": {"app/x.py": [
                {"uid": "me", "agent": "Me", "branch": "hive/me-aaaaaa",
                 "state": "dirty"},
                {"uid": "peer", "agent": "Agent 6",
                 "branch": "hive/agent-6-bbbbbb", "state": "dirty"}],
                "app/mine.py": [{"uid": "me", "agent": "Me",
                                 "branch": "hive/me-aaaaaa",
                                 "state": "committed"}]}}
    write_index(data)

    def edit(path, tool="Edit"):
        return {"hook_event_name": "PostToolUse", "tool_name": tool,
                "cwd": str(root), "tool_input": {"file_path": str(path)}}

    rc, out = _run_hook(edit(root / "app" / "x.py"), env)
    ctx = _context(out)
    check("lane hook: an edit of a file another lane changed warns",
          rc == 0 and "Agent 6" in ctx and "app/x.py" in ctx
          and "uncommitted" in ctx, (rc, out))
    check("lane hook: ...as PostToolUse additionalContext",
          json.loads(out)["hookSpecificOutput"]["hookEventName"]
          == "PostToolUse" if out else False)
    rc, out = _run_hook(edit(root / "app" / "x.py", "Write"), env)
    check("lane hook: the same overlap is not repeated", rc == 0 and out == "",
          out)
    data["files"]["app/x.py"][1]["state"] = "conflicts"
    write_index(data)
    rc, out = _run_hook(edit(root / "app" / "x.py", "MultiEdit"), env)
    check("lane hook: the overlap turning into a conflict warns again",
          "CONFLICT" in _context(out), out)
    rc, out = _run_hook(edit(root / "app" / "mine.py"), env)
    check("lane hook: a file only this lane changed is silent", out == "", out)
    rc, out = _run_hook({"hook_event_name": "PostToolUse",
                         "tool_name": "Edit", "cwd": str(root),
                         "tool_input": {"file_path": "app/base.py"}}, env)
    ctx = _context(out)
    check("lane hook: a relative path to a file the base changed warns to "
          "merge the base", "origin/main" in ctx and "app/base.py" in ctx,
          out)
    rc, out = _run_hook(edit(repo / "app" / "x.py"), env)
    check("lane hook: editing the main checkout warns it is outside the lane",
          "OUTSIDE your lane" in _context(out), out)
    rc, out = _run_hook(edit(peer_root / "app" / "x.py"), env)
    check("lane hook: ...and so does editing another agent's lane",
          "OUTSIDE your lane" in _context(out), out)
    rc, out = _run_hook(edit(tmp / "notes.txt"), env)
    check("lane hook: a file outside the repo and its lanes is silent",
          out == "", out)
    rc, out = _run_hook({"hook_event_name": "PostToolUse",
                         "tool_name": "NotebookEdit", "cwd": str(root),
                         "tool_input": {"notebook_path": str(
                             peer_root / "n.ipynb")}}, env)
    check("lane hook: a notebook edit is checked too",
          "OUTSIDE" in _context(out), out)

    fresh = {**data, "files": {"app/y.py": [
        {"uid": "peer", "agent": "Agent 6", "branch": "b", "state": "dirty"}]}}
    write_index(fresh)
    rc, out = _run_hook(edit(root / "app" / "y.py"), {})
    check("lane hook: silent without the lane env vars", rc == 0 and out == "")
    write_index({**fresh, "enabled": False})
    rc, out = _run_hook(edit(root / "app" / "y.py"), env)
    check("lane hook: silent when lanes.json says the switch is off",
          rc == 0 and out == "")
    write_index(fresh)
    rc, out = _run_hook(None, env, stdin_raw="{not json")
    check("lane hook: garbage on stdin exits 0, silently", rc == 0 and out == "")
    rc, out = _run_hook(None, env, stdin_raw="[1, 2]")
    check("lane hook: a non-object payload exits 0, silently",
          rc == 0 and out == "")
    os.remove(index)
    rc, out = _run_hook(edit(root / "app" / "y.py"), env)
    check("lane hook: silent when there is no lanes.json yet",
          rc == 0 and out == "")
    write_index(fresh)

    # --- UserPromptSubmit: unread notices, once -----------------------------
    prompt = {"hook_event_name": "UserPromptSubmit", "prompt": "go",
              "cwd": str(root)}
    rc, out = _run_hook(prompt, env)
    check("lane notices: no notices file is silent", rc == 0 and out == "")
    session_hook.append_notice(str(notices), session_hook.overlap_key(
                               "app/x.py", "peer", "overlap"),
                               "ALREADY TOLD by the overlap hook")
    session_hook.append_notice(str(notices), "old|base|overlap", "STALE one",
                               ts=time.time() - 7 * 3600)
    session_hook.append_notice(str(notices), "app/z.py|base|overlap",
                               "origin/main changed app/z.py")
    rc, out = _run_hook(prompt, env)
    ctx = _context(out)
    check("lane notices: an unread notice is injected on the next prompt",
          rc == 0 and "origin/main changed app/z.py" in ctx, out)
    check("lane notices: ...as UserPromptSubmit additionalContext",
          json.loads(out)["hookSpecificOutput"]["hookEventName"]
          == "UserPromptSubmit" if out else False)
    check("lane notices: what the overlap hook already said is skipped",
          "ALREADY TOLD" not in ctx)
    check("lane notices: a stale notice is dropped", "STALE" not in ctx)
    rc, out = _run_hook(prompt, env)
    check("lane notices: a notice is injected once", out == "", out)
    session_hook.append_notice(str(notices), "app/w.py|peer|conflicts",
                               "a new one")
    rc, out = _run_hook(prompt, env)
    check("lane notices: a later notice is injected on the prompt after",
          "a new one" in _context(out) and "app/z.py" not in _context(out),
          out)
    for i in range(12):
        session_hook.append_notice(str(notices), f"bulk{i}|p|overlap",
                                   f"bulk {i}")
    ctx = _context(_run_hook(prompt, env)[1])
    check("lane notices: a burst is capped, with a count of the rest",
          "bulk 0" in ctx and "bulk 11" not in ctx and "4 more" in ctx, ctx)
    s = session_hook.read_seen(str(seen))
    check("lane notices: the seen file records keys and the read offset",
          "app/w.py|peer|conflicts" in s["keys"]
          and s["offset"] == os.path.getsize(notices))

    # --- the settings files ---------------------------------------------------
    base_p, lane_p = tmp / "base.json", tmp / "lane.json"
    session_hook.write_settings_file(str(base_p), "m", "e")
    session_hook.write_settings_file(str(lane_p), "m", "e", lanes=True)
    bh = json.loads(base_p.read_text())["hooks"]
    lh = json.loads(lane_p.read_text())["hooks"]
    check("lane settings: the shared file has no lane hooks",
          "UserPromptSubmit" not in bh
          and [m["matcher"] for m in bh["PostToolUse"]]
          == [session_hook.WAITING_TOOLS])
    check("lane settings: the lane file adds the edit matcher and "
          "UserPromptSubmit", [m["matcher"] for m in lh["PostToolUse"]]
          == [session_hook.WAITING_TOOLS, session_hook.EDIT_TOOLS]
          and len(lh["UserPromptSubmit"]) == 1)
    check("lane settings: SessionStart still never matches startup",
          lh["SessionStart"][0]["matcher"] == "resume|clear|compact"
          and bh["SessionStart"][0]["matcher"] == "resume|clear|compact")
    # Regression: in a new workspace with Lanes on, auto mode refused the
    # required review (then `codex review`) as "Unsanctioned Communication"
    # because only the appended system prompt asked for it. The lane file
    # allows it: today one fixed command, whoever the reviewers are.
    from app import reviewers
    lane_doc = json.loads(lane_p.read_text())
    allow = lane_doc.get("permissions", {}).get("allow") or []
    check("lane settings: the lane file pre-approves aihive-review in both "
          "shells", "Bash(aihive-review --base origin/main)" in allow
          and "PowerShell(aihive-review --base main)" in allow,
          lane_doc.get("permissions"))
    # A `codex review:*` prefix once also matched `-c sandbox_mode=
    # danger-full-access`, so auto mode's check was skipped for whatever
    # Codex was then told to run. Only the exact text is allowed.
    from app import test_command
    tests = [f"{shell}({test_command.COMMAND} {kind})"
             for kind in test_command.KINDS
             for shell in ("Bash", "PowerShell")]
    check("lane settings: only the exact review command and the two test PC "
          "ones are pre-approved",
          len(allow) == 16 and set(tests) <= set(allow) and all(
              ("(" + reviewers.REVIEW_COMMAND + " --base ") in r
              and "*" not in r for r in allow
              if r not in (*session_hook.PLANNER_ALLOW_RULES, *tests)), allow)
    check("lane settings: the hook script's command name is the runner's",
          session_hook.REVIEW_COMMAND == reviewers.REVIEW_COMMAND
          and all(c == reviewers.prompt_command(c.split()[-1])
                  for c in session_hook.LANE_REVIEW_COMMANDS))
    from app import consult
    check("lane settings: the shared file pre-approves only the Planner's "
          "two commands, which can be handed nothing",
          json.loads(base_p.read_text())["permissions"] == {"allow": [
              f"{shell}({c})" for c in (consult.NEW_COMMAND, consult.COMMAND)
              for shell in ("Bash", "PowerShell")]})
    shutil.rmtree(tmp, ignore_errors=True)


def test_lane_file_map():
    """The Agent/File Map maps every lane's copy of a file back onto the
    repo's own path: one row per repo file, one connector per agent, and
    opening it opens the editing agent's own copy."""
    from PySide6.QtWidgets import QApplication
    from app import file_activity
    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import TerminalAgent
    from app.widgets.agent_file_map import AgentFileMapWindow

    app = QApplication.instance() or QApplication([])
    repo = os.path.normpath(os.path.join(tempfile.gettempdir(), "proj"))
    la = repo + ".lanes\\a-aaaaaa"
    lb = repo + ".lanes\\b-bbbbbb"
    agents = []
    for name, root in (("A", la), ("B", lb), ("Main", "")):
        spec = build_spec(AgentKind.CLAUDE, name, cwd=root or repo)
        spec.session_id = "s"
        if root:
            spec.lane = {"root": root, "branch": f"hive/{name}", "base": "main",
                         "repo": repo}
        agents.append(TerminalAgent(spec))
    acts = {"A": [(la + "\\app\\x.py", True)],
            "B": [(lb + "\\app\\x.py", False), (lb + "\\app\\only_b.py", True)],
            "Main": [(repo + "\\app\\x.py", False),
                     (repo + "\\README.md", False)]}

    def fake(agent):
        act = file_activity.AgentActivity()
        for path, edited in acts[agent.spec.name]:
            file_activity._note_file(act, path, edited)
        return act

    class _Ws:
        id, name = "ws", "Repo"
    _Ws.agents = agents
    orig = file_activity.activity_for_agent
    file_activity.activity_for_agent = fake
    try:
        win = AgentFileMapWindow()
        win.set_workspace(_Ws())
        files = {os.path.normcase(f.path): f for f in win.canvas._files_all}
    finally:
        file_activity.activity_for_agent = orig
    x = files.get(os.path.normcase(repo + "\\app\\x.py"))
    check("lane map: three copies of one file are ONE row at the repo path",
          x is not None and len(files) == 3, list(files))
    check("lane map: ...with a connector from each agent",
          x is not None and sorted(i for i, _e in x.owners) == [0, 1, 2])
    check("lane map: opening it opens the editing agent's own copy",
          x is not None and os.path.normcase(x.open_path())
          == os.path.normcase(la + "\\app\\x.py"))
    only_b = files.get(os.path.normcase(repo + "\\app\\only_b.py"))
    check("lane map: a file one lane touched opens that lane's copy",
          only_b is not None and os.path.normcase(only_b.open_path())
          == os.path.normcase(lb + "\\app\\only_b.py"))
    rows = [r.name for r in win.canvas._tree_rows]
    check("lane map: the tree is rooted at the repo, not the lanes' parent",
          rows[:1] == ["proj"], rows)
    win.close()
    win.deleteLater()
    for a in agents:
        a.deleteLater()


def test_lane_service_window():
    """Lane awareness through the real window, on real lanes: per-run hook
    arming only for laned agents, the "skim the roster" prompt, the poller
    (started by the first lane, not by a switch), its chips, lanes.json,
    notices, event-log rows, roster columns and Activity panel, the
    fast-forward action, the folder lock the poller shares with LaneOps, the
    switch going off changing nothing for lanes that exist, and the last
    laned card's close silencing all of it at once."""
    from PySide6.QtWidgets import QApplication, QDialog
    from app import event_log as el
    from app import lanes, session_hook
    from app import lane_service as svc
    from app.session_store import SessionStore
    from app.widgets.main_window import AddTerminalDialog
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-lanes-svc-"))
    work = _make_repo(tmp)
    store = SessionStore(path=tmp / "session.json")
    win = create_main_window(store)
    win._save_timer.stop()
    ws = win.manager.create_workspace("Repo", str(work))
    win.manager.set_active(ws.id)

    def run_dialog(setup=None):
        orig = AddTerminalDialog.exec

        def fake_exec(dlg):
            resume_list_loaded(dlg)
            if setup is not None:
                setup(dlg)
            return QDialog.DialogCode.Accepted
        AddTerminalDialog.exec = fake_exec
        try:
            before = list(ws.agents)
            win._on_add_terminal_clicked(ws.id)
        finally:
            AddTerminalDialog.exec = orig
        return [a for a in ws.agents if a not in before]

    def poll():
        win.lane_service.poll()
        win.lane_service.drain(30)
        win.lane_service.poll()     # a poll asked for meanwhile runs after
        win.lane_service.drain(30)

    with _stub_starts():
        with _record_git() as g:
            win.lane_service.poll()
        check("lane service: with no lane anywhere it polls nothing",
              not win.lane_service.is_running() and g.calls == [])
        plain = run_dialog()[0]
        app.processEvents()
        check("lane service: no lane, no lane hooks for anyone",
              not any(k in plain.spec.env for k in session_hook.LANE_ENV_KEYS)
              and plain.spec.settings_path == win._hook_settings_path)

        win.top_bar.agent_lanes_btn.click()
        check("lane service: the switch alone starts nothing",
              not win.lane_service.is_running())
        duo = run_dialog(lambda d: d.count_plus.click())
        solo = run_dialog(lambda d: d.lane_check.click())[0]
        win.lane_ops.drain(60)
        app.processEvents()
        check("lane service: the first lane starts the poller",
              win.lane_service.is_running())
        a, b = duo
        check("lane service: two laned agents and one opted out",
              a.spec.lane and b.spec.lane and not solo.spec.lane)
        env = a.spec.env
        check("lane service: a laned agent gets the lane settings file",
              a.spec.settings_path == win._lane_settings_path
              and os.path.isfile(win._lane_settings_path))
        board_dir = os.path.normcase(ws.board.dir)
        lane_paths = [env.get(k, "") for k in (
            session_hook.LANES_INDEX_ENV, session_hook.LANE_NOTICES_ENV,
            session_hook.LANE_SEEN_ENV)]
        check("lane service: ...and its hook env vars, every shared path "
              "absolute and in the workspace's own .aihive",
              all(os.path.isabs(p) and os.path.normcase(p).startswith(board_dir)
                  for p in lane_paths)
              and env.get(session_hook.LANE_ROOT_ENV) == a.spec.lane["root"]
              and env.get(session_hook.LANE_UID_ENV) == a.spec.uid, env)
        check("lane service: the opted-out agent keeps the shared settings and "
              "no lane env", solo.spec.settings_path == win._hook_settings_path
              and not any(k in solo.spec.env
                          for k in session_hook.LANE_ENV_KEYS))
        check("lane service: a laned agent is told to read roster.md",
              ws.board.roster_path in a.spec.system_prompt
              and "lane notice" in a.spec.system_prompt)
        check("lane service: an agent without a lane still reads the board",
              "BEFORE starting substantial work" in solo.spec.system_prompt
              and "roster.md" not in solo.spec.system_prompt)

        poll()
        index_file = Path(svc.index_path(ws))
        idx = json.loads(index_file.read_text(encoding="utf-8"))
        check("lane service: lanes.json is written in the workspace's .aihive",
              idx.get("enabled") is True
              and set(idx["lanes"]) == {a.spec.uid, b.spec.uid})
        card_a = win._pages[ws.id].card_for(a.id)
        card_b = win._pages[ws.id].card_for(b.id)
        check("lane service: a quiet lane's chip is neutral",
              card_a.lane_mark.isVisibleTo(card_a)
              and card_a.lane_mark.property("lane") == "clean"
              and a.spec.lane["branch"] in card_a.lane_mark.toolTip())
        check("lane service: an agent without a lane has no chip",
              not win._pages[ws.id].card_for(solo.id).lane_mark.isVisibleTo(
                  win._pages[ws.id].card_for(solo.id)))

        # --- an overlap appears: A commits a.txt, B edits it ----------------
        _commit(a.spec.lane["root"], "a.txt", "A's\n")
        (Path(b.spec.lane["root"]) / "a.txt").write_text("B's draft\n")
        poll()
        check("lane service: both chips go amber on the overlap",
              card_a.lane_mark.property("lane") == "overlap"
              and card_b.lane_mark.property("lane") == "overlap",
              (card_a.lane_mark.property("lane"),
               card_b.lane_mark.property("lane")))
        check("lane service: the chip counts commits and uncommitted files",
              "↑1" in card_a.lane_mark.text()
              and "±1" in card_b.lane_mark.text(),
              (card_a.lane_mark.text(), card_b.lane_mark.text()))
        check("lane service: the tooltip names the file and the peer",
              "a.txt" in card_a.lane_mark.toolTip()
              and b.spec.name in card_a.lane_mark.toolTip())
        idx = json.loads(index_file.read_text(encoding="utf-8"))
        check("lane service: lanes.json lists both owners of a.txt",
              sorted(o["uid"] for o in idx["files"].get("a.txt", []))
              == sorted([a.spec.uid, b.spec.uid]), idx.get("files"))
        na = Path(svc.notices_path(ws, a.spec.uid))
        check("lane service: each agent gets a notice for the new overlap",
              na.is_file() and "a.txt" in na.read_text(encoding="utf-8")
              and Path(svc.notices_path(ws, b.spec.uid)).is_file())
        before = na.read_text(encoding="utf-8")
        poll()
        check("lane service: the same overlap is not noticed twice",
              na.read_text(encoding="utf-8") == before)
        rows = [r for r in win.event_hub.records if r["kind"] == el.LANE]
        check("lane service: lane creation is in the event log",
              sum("got its own lane" in r["text"] for r in rows) == 2, rows)
        overlap_rows = [r for r in rows if "same files" in r["text"]]
        check("lane service: the overlap is ONE event-log row for the pair",
              len(overlap_rows) == 1 and "a.txt" in overlap_rows[0]["text"],
              rows)
        board = Path(ws.board.path).read_text(encoding="utf-8")
        check("lane service: the board roster gains the lane columns",
              "| Lane | Ahead/Dirty | Touching |" in board
              and a.spec.lane["branch"] in board and "a.txt" in board)

        # --- it becomes a conflict ------------------------------------------
        _git(b.spec.lane["root"], "add", "a.txt")
        _git(b.spec.lane["root"], "commit", "-q", "-m", "B's")
        poll()
        check("lane service: a real conflict turns the chips red",
              card_a.lane_mark.property("lane") == "conflict"
              and card_b.lane_mark.property("lane") == "conflict")
        rows = [r for r in win.event_hub.records if r["kind"] == el.LANE]
        check("lane service: the conflict gets its own event-log row",
              sum("would conflict" in r["text"] for r in rows) == 1, rows)
        check("lane service: event-log lane rows show by default",
              "lanes" in el.DEFAULT_GROUPS
              and el.describe(rows[-1]) == rows[-1]["text"])

        # --- the Activity panel ---------------------------------------------
        win._toggle_activity(ws.id)
        panel = win.activity_panel
        check("lane service: the Activity panel lists the lanes",
              panel.lanes_label.isVisibleTo(panel)
              and a.spec.lane["branch"] in panel.lanes_label.text()
              and "conflicts with" in panel.lanes_label.text())
        check("lane service: changed files are listed per lane",
              f"{b.spec.name}'s lane:" in panel.files_label.text()
              and "Workspace folder:" in panel.files_label.text())
        win._toggle_activity(ws.id)

        # --- the folder lock --------------------------------------------------
        lock = win.lane_ops.lock_for(str(work))
        done = threading.Event()
        lock.acquire()
        try:
            t = threading.Thread(target=lambda: (lanes.snapshot_repo(
                str(work), [_entry("A", "A", a.spec.lane)], lock=lock),
                done.set()), daemon=True)
            t.start()
            waited = not done.wait(0.4)
        finally:
            lock.release()
        t.join(30)
        check("lane service: a poll waits while a lane job holds the folder "
              "lock (so no git runs inside a lane being removed)",
              waited and done.is_set())

        # --- the fast-forward action ------------------------------------------
        # A WORKING agent's lane is never moved under it (Phase 3 keeps idle
        # lanes fresh by itself), so c is busy while its base moves: that
        # leaves the lane behind for the manual action to update.
        c = run_dialog()[0]
        win.lane_ops.drain(60)
        c.is_busy = lambda: True
        _push_to_base(tmp, work, "sub/b.txt", "landed\n")
        win.lane_service.fetch()
        win.lane_ops.drain(60)
        poll()
        win.lane_ops.drain(30)
        view_c = win.lane_service.view(c.spec.uid)
        check("lane service: the periodic fetch sees the base move",
              view_c is not None and view_c.behind == 1 and view_c.can_refresh(),
              view_c)
        check("lane service: a busy agent's empty lane is not fast-forwarded "
              "under it", _git(c.spec.lane["root"], "rev-parse", "HEAD")
              != _git(work, "rev-parse", "origin/main"))
        # its turn ends: the user's Update lane now runs (it refuses a
        # working agent), before any poll could refresh it automatically
        del c.is_busy
        win._on_lane_action(ws.id, c.id, "refresh")
        win.lane_ops.drain(30)
        check("lane service: Update lane fast-forwards an empty lane",
              _git(c.spec.lane["root"], "rev-parse", "HEAD")
              == _git(work, "rev-parse", "origin/main"))
        check("lane service: ...audited, and the agent is told on its next "
              "prompt", "LANE-REFRESH" in _log(store)
              and "fast-forwarded" in Path(svc.notices_path(
                  ws, c.spec.uid)).read_text(encoding="utf-8"))
        # ...and once it is idle, the next base move needs nobody
        _push_to_base(tmp, work, "sub/b.txt", "landed again\n")
        win.lane_service.fetch()
        win.lane_ops.drain(60)
        poll()
        win.lane_ops.drain(30)
        check("lane service: an idle agent's empty lane catches up with the "
              "base by itself", _git(c.spec.lane["root"], "rev-parse", "HEAD")
              == _git(work, "rev-parse", "origin/main"))
        check("lane service: ...audited as automatic, and the agent is told",
              "LANE-REFRESH auto" in _log(store)
              and "because it had no work of its own" in Path(
                  svc.notices_path(ws, c.spec.uid)).read_text(
                      encoding="utf-8"))
        win._on_lane_action(ws.id, a.id, "refresh")
        win.lane_ops.drain(30)
        check("lane service: ...and refuses a lane with its own commits",
              "LANE-FAIL unmerged refresh" in _log(store))
        check("lane service: nothing was written inside a lane's .aihive",
              not any(os.path.exists(os.path.join(x.spec.lane["root"],
                                                  ".aihive"))
                      for x in (a, b, c)))

        # --- the switch goes off: lanes that exist carry on ------------------
        win.top_bar.agent_lanes_btn.click()
        win.manager.set_workspace_lanes(ws.id, False)
        check("lane service: switching off leaves the poller running",
              win.lane_service.is_running() and not win.lane_default(ws))
        poll()
        idx = json.loads(index_file.read_text(encoding="utf-8"))
        check("lane service: ...lanes.json stays live for the running hooks",
              idx.get("enabled") is True)
        check("lane service: ...the chips keep their warnings",
              card_a.lane_mark.property("lane") == "conflict"
              and card_a.lane_mark.isVisibleTo(card_a))
        check("lane service: ...a laned agent keeps its lane env and settings",
              a.spec.env.get(session_hook.LANE_UID_ENV) == a.spec.uid
              and a.spec.settings_path == win._lane_settings_path)
        check("lane service: ...and keeps skimming the roster",
              "roster.md" in a.spec.system_prompt)

        # --- closing the laned cards is what quiets them -----------------------
        for agent in (a, b, c):
            win._close_agent(ws.id, agent.id)
        win.lane_ops.drain(60)
        idx = json.loads(index_file.read_text(encoding="utf-8"))
        check("lane service: the last laned card's close stops the poller",
              not win.lane_service.is_running())
        check("lane service: ...and writes lanes.json disabled, at once",
              idx.get("enabled") is False, idx)
        check("lane service: ...nothing on the board says lanes are moving",
              all(x.lane_view is None for x in ws.agents))
        for agent in list(ws.agents):
            win._close_agent(ws.id, agent.id)
        win.lane_ops.drain(60)
    for box in list(win._lane_boxes):
        box.close()
    win.close()
    win.deleteLater()
    check("lane service: the real .venv survived",
          (work / ".venv" / "marker.txt").read_text() == "real venv")


def test_lane_poll_folded_reads():
    """The poll folds its fixed git reads (_worktree_head, _base_ref_sha)
    and must answer exactly what the separate reads did: _is_worktree
    plus `rev-parse HEAD`, and start_ref plus `rev-parse` of it. Including
    a ref nested below the base's name, which for-each-ref's pattern
    matches, an unborn HEAD, a foreign repo at the lane path, and a git
    call that fails."""
    from app import lanes

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-lanes-fold-"))
    work = _make_repo(tmp)
    branch = "hive/agent-1-f01d00"
    lane_root = tmp / "proj.lanes" / "agent-1-f01d00"
    lane_root.parent.mkdir()
    _git(work, "worktree", "add", "-q", "--no-track", "-b", branch,
         str(lane_root), "origin/main")

    def old_pair(root, repo):
        ok = lanes._is_worktree(root, repo)
        r = lanes.git(["rev-parse", "HEAD"], root)
        return ok, (r.out if r.ok else None)

    def old_base(repo, base):
        ref = lanes.start_ref(repo, base)
        if not ref:
            return "", ""
        r = lanes.git(["rev-parse", ref], repo)
        return ref, (r.out if r.ok else "")

    ok, head = lanes._worktree_head(str(lane_root), str(work))
    check("poll fold: a lane reads as a checkout with its HEAD, as before",
          (ok, head) == old_pair(str(lane_root), str(work)) and ok and head,
          (ok, head))
    check("poll fold: a plain folder is no checkout",
          lanes._worktree_head(str(tmp), str(work)) == (False, None))
    foreign = tmp / "foreign"
    foreign.mkdir()
    _git(foreign, "init", "-q", "-b", "main")
    check("poll fold: an unborn HEAD falls back to the separate reads "
          "(no HEAD to fold, so the caller reads it and reports it)",
          lanes._worktree_head(str(foreign), str(foreign))
          == (lanes._is_worktree(str(foreign), str(foreign)), None))
    (foreign / "f.txt").write_text("x")
    _git(foreign, "add", ".")
    _git(foreign, "commit", "-q", "-m", "x")
    check("poll fold: a foreign repo at a lane path is no checkout of ours",
          lanes._worktree_head(str(foreign), str(work))[0] is False)

    check("poll fold: the remote base, as start_ref and rev-parse said",
          lanes._base_ref_sha(str(work), "main")
          == (*old_base(str(work), "main"), _git(work, "rev-parse", "main"))
          and lanes._base_ref_sha(str(work), "main")[0] == "origin/main")
    # no origin/solo, a local solo, and refs NESTED below both names
    _git(work, "branch", "solo")
    sha = _git(work, "rev-parse", "HEAD")
    _git(work, "update-ref", "refs/remotes/origin/solo/x", sha)
    check("poll fold: a ref nested below the remote name is not the "
          "remote base, the local branch is",
          lanes._base_ref_sha(str(work), "solo") == ("solo", sha, sha)
          and old_base(str(work), "solo") == ("solo", sha),
          lanes._base_ref_sha(str(work), "solo"))
    _git(work, "update-ref", "refs/heads/gone/x", sha)
    check("poll fold: a base with neither ref has none, as before",
          lanes._base_ref_sha(str(work), "gone") == ("", "", "")
          and old_base(str(work), "gone") == ("", ""))
    check("poll fold: no base, no ref", lanes._base_ref_sha(str(work), "")
          == ("", "", ""))

    orig = lanes.RUNNER

    def no_for_each_ref(args, cwd, timeout):
        if args[:1] == ["for-each-ref"]:
            return lanes.GitResult(128, "", "fatal: simulated")
        return orig(args, cwd, timeout)
    lanes.RUNNER = no_for_each_ref
    try:
        failed = lanes._base_ref_sha(str(work), "main")
    finally:
        lanes.RUNNER = orig
    check("poll fold: a failed for-each-ref falls back to the old reads",
          failed == (*old_base(str(work), "main"), None), failed)

    # and the poll itself: a flagged lane reads the same sha everywhere
    (lane_root / "a.txt").write_text("changed\n")
    _git(lane_root, "commit", "-qam", "work\n\nTask done")
    snap = lanes.lane_snap({"uid": "u1", "agent": "A", "lane": {
        "root": str(lane_root), "branch": branch, "base": "main",
        "repo": str(work)}})
    check("poll fold: the poll's snap has the lane's HEAD and the base's sha",
          not snap.error and snap.exists
          and snap.head == _git(lane_root, "rev-parse", "HEAD")
          and snap.base_ref == "origin/main"
          and snap.base_head == _git(work, "rev-parse", "origin/main")
          and snap.ahead == 1 and snap.done == snap.head,
          (snap.error, snap.head, snap.base_ref, snap.base_head, snap.ahead,
           snap.done))


def test_lane_poll_reuses_answers():
    """A lane where nothing moved costs three git calls per poll (HEAD, the
    base's commit, `status`), and everything that can move still shows on
    the next poll: a commit, an uncommitted edit, either base tip, a commit
    dropped by a reset. An answer git failed to give is never kept."""
    from app import lanes

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-lanes-reuse-"))
    work = _make_repo(tmp)
    a = _lane_for(work, "Agent A", "5eeded" + "0" * 26)
    root, entry, cache = a["root"], _entry("A", "Agent A", a), {}

    def read(kept=None):
        with _record_git() as g:
            snap = lanes.lane_snap(entry, cache if kept is None else kept)
        return snap, [next(x for x in c if not x.startswith("-"))
                      for c in g.calls]

    def failing(verb, kept):
        orig = lanes.RUNNER

        def runner(args, cwd, timeout):
            if verb in args[:2]:
                return lanes.GitResult(-1, "", "TimeoutExpired: simulated")
            return orig(args, cwd, timeout)
        lanes.RUNNER = runner
        try:
            return lanes.lane_snap(entry, kept)
        finally:
            lanes.RUNNER = orig

    live = ["rev-parse", "for-each-ref", "status"]
    read()
    check("poll reuse: an idle lane costs three live reads",
          read()[1] == live, read()[1])

    _commit(root, "mine.txt", "1\n")
    _push_to_base(tmp, work, "theirs.txt", "1\n")
    lanes.fetch_base(str(work), "main")
    s, _ = read()
    check("poll reuse: a new commit and a moved base show on the next poll",
          (s.ahead, s.behind, s.committed, s.base_changed)
          == (1, 1, ["mine.txt"], ["theirs.txt"]), s)
    s.committed.append("not the cache's")
    s, calls = read()
    check("poll reuse: a lane ahead and behind costs the same three",
          calls == live and s.committed == ["mine.txt"], (calls, s.committed))
    (Path(root) / "draft.txt").write_text("x")
    s, calls = read()
    check("poll reuse: an uncommitted file shows with nothing else moving",
          calls == live and s.dirty == ["draft.txt"], (calls, s.dirty))
    (Path(root) / "draft.txt").unlink()

    # a git call that failed is asked again, not remembered as "nothing"
    kept: dict = {}
    s = failing("diff", kept)
    check("poll reuse: a failed diff reads as no files",
          s.committed == [] and s.base_changed == [])
    s, _ = read(kept)
    check("poll reuse: ...and is read again on the next poll",
          s.committed == ["mine.txt"] and s.base_changed == ["theirs.txt"], s)
    kept = {}
    failing("rev-list", kept)
    s, _ = read(kept)
    check("poll reuse: failed counts are read again",
          (s.ahead, s.behind) == (1, 1), (s.ahead, s.behind))
    _commit(root, "mine.txt", "2\n", "more\n\nTask done")
    head = _git(root, "rev-parse", "HEAD")
    kept = {}
    check("poll reuse: a flag git could not look for reads as none",
          failing("log", kept).done == "")
    check("poll reuse: ...and shows on the next poll, with no new commit",
          read(kept)[0].done == head)
    kept = {}
    failing("merge-base", kept)
    check("poll reuse: a failed fork is read again",
          read(kept)[0].fork == _git(root, "merge-base", "HEAD",
                                     "origin/main"))

    # landed: the LOCAL base can take the work while origin/main stays put
    _git(root, "reset", "-q", "--hard", "origin/main")
    _commit(root, "kept.txt", "kept\n")
    own = _git(root, "rev-parse", "HEAD")
    _git(root, "reset", "-q", "--hard", "origin/main")
    read()
    s, calls = read()
    check("poll reuse: work in neither base is not landed, three reads",
          s.landed == "" and calls == live, (s.landed, calls))
    _git(work, "merge", "-q", "--ff-only", own)
    s, _ = read()
    check("poll reuse: a local base that takes the work shows it landed",
          s.landed == own, s.landed)
    s, calls = read()
    check("poll reuse: ...kept after that", s.landed == own and calls == live,
          calls)
    # HEAD ends where it was, only the reflog says a commit came and went
    _commit(root, "dropped.txt", "dropped\n")
    _git(root, "reset", "-q", "--hard", "origin/main")
    s, _ = read()
    check("poll reuse: a commit dropped by a reset changes the answer though "
          "HEAD is back where it was", s.landed == "", s.landed)

    small = {("x", i): i for i in range(lanes.CACHE_MAX)}
    lanes._remember(small, ("new",), lambda: 1)
    check("poll reuse: the cache is bounded, with one lane too",
          small == {("new",): 1}, len(small))
    _drop_lane_folder(root)
    shutil.rmtree(tmp, ignore_errors=True)


def test_lane_direct_git():
    """The poll's local reads run the git.exe behind Git for Windows'
    launcher; everything else, and any layout we don't know, runs `git`."""
    from app import lanes
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-direct-git-"))
    launcher = tmp / "Git" / "cmd" / "git.exe"
    real = tmp / "Git" / "mingw64" / "bin" / "git.exe"
    for p in (launcher, real):
        p.parent.mkdir(parents=True)
        p.write_text("")
    orig_which, orig_found = lanes.shutil.which, list(lanes._direct_git)
    where = [str(launcher)]
    lanes.shutil.which = lambda _name: where[0]
    lanes._direct_git.clear()
    try:
        status = ["--no-optional-locks", "status"]
        check("direct git: a local read skips the launcher",
              lanes._git_exe(status) == str(real), lanes._git_exe(status))
        check("direct git: fetches and writes keep it",
              [lanes._git_exe(a) for a in (
                  ["fetch", "origin"], ["-c", "core.longpaths=true",
                                        "worktree", "remove"],
                  ["merge", "--ff-only"], ["update-ref", "-d"])]
              == ["git"] * 4)
        real.unlink()
        check("direct git: gone after a Git update, back to the launcher",
              lanes._git_exe(status) == "git")
        real.write_text("")
        where[0] = str(real)
        lanes._direct_git.clear()
        check("direct git: a real git on PATH is left alone",
              lanes._git_exe(status) == "git")
        where[0] = None
        lanes._direct_git.clear()
        check("direct git: no git at all is not an error here",
              lanes._git_exe(status) == "git")
    finally:
        lanes.shutil.which = orig_which
        lanes._direct_git[:] = orig_found
    direct = lanes._find_direct_git()
    if direct:
        def out(exe, *args):
            return subprocess.run([exe, *args], capture_output=True,
                                  creationflags=_NO_WINDOW).stdout
        check("direct git: the installed one reads the same config",
              out(direct, "config", "--list", "--show-origin")
              == out("git", "config", "--list", "--show-origin"))
    shutil.rmtree(tmp, ignore_errors=True)


def test_lane_poll_scope():
    """A turn's end polls the repo it can have changed, not every repo, and
    a poll asked for while a repo is being read repeats for that repo alone:
    three repos in flight used to re-poll each other without end."""
    import contextlib
    from collections import Counter
    from types import SimpleNamespace

    from PySide6.QtCore import QObject, Signal
    from PySide6.QtWidgets import QApplication

    from app import lane_service, lanes
    app = QApplication.instance() or QApplication([])

    class Agent(QObject):
        reply_finished = Signal()

        def __init__(self, repo, cwd="", lane=True):
            super().__init__()
            self.spec = SimpleNamespace(
                uid=repo + cwd, name=repo, cwd=cwd or repo, lane={
                    "repo": repo, "root": repo + ".lanes", "branch": "b",
                    "base": "main"} if lane else None)

    class Manager(QObject):
        terminalAdded = Signal(str, object)

        def __init__(self, agents):
            super().__init__()
            self.workspaces = [SimpleNamespace(id="ws", agents=agents,
                                               board=None)]

        def is_integrator(self, _agent):
            return False

        def is_planner(self, _agent):
            return False

    top = os.path.join(tempfile.gettempdir(), "scope")
    repos = [os.path.join(top, n) for n in ("one", "two", "three")]
    laned = [Agent(r) for r in repos]
    plain = Agent(repos[1], os.path.join(repos[1], "sub"), lane=False)
    # "one-more" only shares the first characters of "one"
    outside = Agent(repos[0], repos[0] + "-more", lane=False)
    reads, gate = Counter(), threading.Event()
    gate.set()

    def snapshot(repo, _entries, _cache, lock=None):
        gate.wait(30)
        reads[os.path.basename(repo)] += 1
        return lanes.RepoSnapshot(repo=repo)

    fetched = []
    ops = SimpleNamespace(
        lock_for=lambda _r: contextlib.nullcontext(),
        submit=lambda repo, *a, callback=None, **k: fetched.append(
            (repo, callback)))
    orig = lanes.snapshot_repo
    lanes.snapshot_repo = snapshot
    svc = lane_service.LaneService(Manager(laned + [plain, outside]), ops)

    def after(*agents):
        reads.clear()
        for x in agents:
            x.reply_finished.emit()
        if svc._poke_timer.isActive():
            svc._poke_timer.stop()
            svc._poll_poked()
        svc.drain(30)
        return dict(reads)
    try:
        svc.start()
        svc._poll_timer.stop()
        svc.drain(30)
        check("poll scope: the service's own poll reads every repo",
              dict(reads) == {"one": 1, "two": 1, "three": 1}, dict(reads))
        check("poll scope: a turn's end reads its agent's repo only",
              after(laned[0]) == {"one": 1}, dict(reads))
        check("poll scope: ...and the others keep their snapshot",
              all(svc.snapshot(r) is not None for r in repos))
        check("poll scope: two turns ending together read both repos",
              after(laned[0], laned[2]) == {"one": 1, "three": 1},
              dict(reads))
        check("poll scope: an agent in a main checkout reads that repo",
              after(plain) == {"two": 1}, dict(reads))
        check("poll scope: an agent in no laned repo reads none",
              after(outside) == {}, dict(reads))
        reads.clear()
        svc.poke()
        svc._poke_timer.stop()
        laned[0].reply_finished.emit()
        svc._poke_timer.stop()
        svc._poll_poked()
        svc.drain(30)
        check("poll scope: a full poke is not narrowed by a turn's end",
              len(reads) == 3, dict(reads))

        svc.fetch()
        reads.clear()
        fetched[1][1](True, None)
        svc._poke_timer.stop()
        svc._poll_poked()
        svc.drain(30)
        check("poll scope: a fetch reads the repo it fetched",
              len(fetched) == 3 and dict(reads) == {"two": 1}, dict(reads))

        reads.clear()
        gate.clear()
        svc.poll()
        svc.poll()              # asked for while all three are in flight
        gate.set()
        svc.drain(30)
        app.processEvents()
        check("poll scope: a poll asked for in flight repeats once per repo, "
              "then stops", dict(reads) == {"one": 2, "two": 2, "three": 2}
              and not svc.busy(), dict(reads))

        reads.clear()
        gate.clear()
        svc.poll()
        svc.poll({lane_service._repo_key(repos[0])})
        gate.set()
        svc.drain(30)
        check("poll scope: ...and only for the repo it was asked for",
              dict(reads) == {"one": 2, "two": 1, "three": 1}, dict(reads))
    finally:
        gate.set()
        svc.shutdown()
        svc.drain(30)
        lanes.snapshot_repo = orig


def _commit_on(repo, parent: str, message: str) -> str:
    """A new commit object on top of `parent`, without touching any
    checkout: what a stray last commit landing on a branch looks like."""
    tree = _git(repo, "rev-parse", f"{parent}^{{tree}}")
    return _git(repo, "commit-tree", tree, "-p", parent, "-m", message)


def test_lanes_no_upstream():
    """A lane branch has no upstream, so git never tells a laned agent to
    `push origin HEAD:main`. Leaving out --track is not enough: git sets the
    upstream itself for a remote-tracking start point. With no upstream,
    `branch -d` can't judge "merged", so the branch goes by compare-and-
    delete with the verified head, and a branch that moved is kept."""
    import re as _re
    from app import lanes

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-lanes-track-"))
    work = _make_repo(tmp)
    plan = lanes.plan_lane(str(work), str(work), "Agent 5", "5a5a5a" + "0" * 26)
    lane = lanes.create_lane(plan.lane_dict())
    root = Path(lane["root"])
    upstream = subprocess.run(
        ["git", "config", "--get", f"branch.{plan.branch}.merge"], cwd=root,
        capture_output=True, text=True, creationflags=_NO_WINDOW)
    check("lanes-track: a new lane branch has no upstream",
          upstream.returncode != 0 and not upstream.stdout.strip(),
          upstream.stdout)
    status = _git(root, "status")
    check("lanes-track: git status in a lane never mentions origin/",
          "origin/" not in status, status)
    (root / "a.txt").write_text("lane work\n")
    _git(root, "commit", "-q", "-am", "lane work")
    push = subprocess.run(["git", "push", "--dry-run"], cwd=root,
                          capture_output=True, text=True,
                          creationflags=_NO_WINDOW)
    hint = push.stdout + push.stderr
    check("lanes-track: a bare git push never suggests pushing to main",
          push.returncode != 0 and "HEAD:main" not in hint
          and f"origin {plan.branch}" in hint, hint)

    # merged into origin/main while the main checkout sits on an older
    # branch: `branch -d` would call it "not fully merged"
    _git(root, "push", "-q", "origin", "HEAD:main")
    _git(work, "fetch", "-q", "origin")
    _git(work, "switch", "-q", "-c", "older", "main")
    result = lanes.remove_lane(lane)
    check("lanes-track: a lane merged into the base is removed with the "
          "main checkout on another branch",
          not root.exists() and result.branch_deleted
          and plan.branch not in _git(work, "branch", "--list", "hive/*"),
          result)
    _git(work, "switch", "-q", "main")

    # the recreated branch of a repair has no upstream either
    back, recreated = lanes.repair_lane(lane)
    up = subprocess.run(["git", "config", "--get",
                         f"branch.{plan.branch}.merge"], cwd=str(work),
                        capture_output=True, text=True,
                        creationflags=_NO_WINDOW)
    check("lanes-track: a branch a repair recreates has no upstream",
          recreated and up.returncode != 0, up.stdout)
    lanes.remove_lane(back)

    # a lane made by an older build, tracking origin/main
    old = lanes.plan_lane(str(work), str(work), "Old", "01d01d" + "0" * 26)
    _git(work, "worktree", "add", "-q", "--track", "-b", old.branch, old.root,
         "origin/main")
    lanes.repair_lane(old.lane_dict())
    up = subprocess.run(["git", "config", "--get", f"branch.{old.branch}.merge"],
                        cwd=str(work), capture_output=True, text=True,
                        creationflags=_NO_WINDOW)
    check("lanes-track: repair drops the base upstream an older build set",
          up.returncode != 0, up.stdout)

    # the branch moves between the status read and the delete
    moved_plan = lanes.plan_lane(str(work), str(work), "Moved",
                                 "30ed30" + "0" * 26)
    moved = lanes.create_lane(moved_plan.lane_dict())
    ref = f"refs/heads/{moved_plan.branch}"
    stray = {}
    orig = lanes.RUNNER

    def mover(args, cwd, timeout):
        deleting = (args[:2] == ["update-ref", "-d"]
                    or (args[:1] == ["branch"] and "-d" in args))
        if deleting and not stray:
            head = _git(work, "rev-parse", ref)
            stray["sha"] = _commit_on(work, head, "a last commit")
            _git(work, "update-ref", ref, stray["sha"])
        return orig(args, cwd, timeout)
    lanes.RUNNER = mover
    try:
        lanes.remove_lane(moved)
        refused = None
    except lanes.LaneError as exc:
        refused = exc
    finally:
        lanes.RUNNER = orig
    check("lanes-track: a branch that moved during removal raises LaneError",
          refused is not None and refused.code == "moved", refused)
    check("lanes-track: ...and the branch is kept, at its new commit",
          bool(stray) and _git(work, "rev-parse", ref) == stray["sha"])

    src = Path(lanes.__file__).read_text(encoding="utf-8")
    bad = _re.findall(r'"(--track|-D|--force)"', src)
    check("lanes-track: app/lanes.py passes no --track, -D or --force to git",
          bad == [], bad)
    shutil.rmtree(tmp, ignore_errors=True)


def test_lanes_retire_busy():
    """Retire never removes a lane while a program still runs in it. Windows
    can delete the files but not the folder a process sits in, which leaves
    a half-deleted worktree. The lane is kept as "busy", and MainWindow tries
    again later."""
    from PySide6.QtWidgets import QApplication
    from app import lanes
    from app.session_store import SessionStore
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-lanes-busy-"))
    work = _make_repo(tmp)

    def sleeper(cwd):
        return subprocess.Popen([sys.executable, "-c",
                                 "import time; time.sleep(60)"], cwd=str(cwd),
                                creationflags=_NO_WINDOW)

    lane = lanes.create_lane(lanes.plan_lane(
        str(work), str(work), "Busy", "b05b05" + "0" * 26).lane_dict())
    root = Path(lane["root"])
    proc = sleeper(root)
    try:
        res = lanes.retire_lane(lane, [proc.pid], wait_s=0.3)
        check("lanes-busy: a lane a program still runs in is kept",
              not res.removed and root.is_dir() and (root / "a.txt").exists()
              and lane["branch"] in _git(work, "branch", "--list", "hive/*"),
              res)
        check("lanes-busy: ...and the reason is busy",
              getattr(res, "code", "") == "busy", res)
    finally:
        proc.kill()
        proc.wait(10)
    res = lanes.retire_lane(lane, [proc.pid], wait_s=0.3)
    check("lanes-busy: once it exits, the retire removes the lane",
          res.removed and not root.exists(), res)

    # through the window: kept as busy, retried, then removed
    store = SessionStore(path=tmp / "session.json")
    win = create_main_window(store)
    win._save_timer.stop()
    lane = lanes.create_lane(lanes.plan_lane(
        str(work), str(work), "Retry", "4e7a4e" + "0" * 26).lane_dict())
    root = Path(lane["root"])
    saved_wait = lanes.EXIT_WAIT_S
    lanes.EXIT_WAIT_S = 0.3
    win.LANE_RETIRE_RETRY_MS = 300
    proc = sleeper(root)
    try:
        win._retire_lane(lane, [proc.pid], "Retry")
        win.lane_ops.drain(30)
        check("lanes-busy: the window keeps a busy lane and audits it",
              root.is_dir() and "reason=busy attempt=1" in _log(store),
              _log(store)[-400:])
        check("lanes-busy: ...and says nothing yet (it will try again)",
              not win._lane_boxes)
    finally:
        proc.kill()
        proc.wait(10)
    # a loaded full run took 5 s for the first retire alone, and the retry
    # missed a 15 s wait. It waits for the audit line, not the folder: the
    # folder goes first, and under load the callback that logs it came later
    # than the drain below waits
    deadline = time.monotonic() + 60
    while ("LANE-REMOVE" not in _log(store)
           and time.monotonic() < deadline):
        pump(100)
        win.lane_ops.drain(5)
    check("lanes-busy: the retry removes the lane once the program exits",
          not root.exists() and "LANE-REMOVE" in _log(store),
          _log(store)[-400:])
    lanes.EXIT_WAIT_S = saved_wait
    win._save_timer.stop()
    win.close()
    app.processEvents()
    shutil.rmtree(tmp, ignore_errors=True)


def test_lane_tick_edges_in_the_window():
    """Lane edges that need the real window: a workspace folder the
    lane would not contain gets no lane (not a missing cwd), a nested
    workspace starts with the box unticked, the prompt names the push rule
    and the shared links, and a removal lists the ignored files it took."""
    from PySide6.QtWidgets import QApplication, QDialog
    from app.session_store import SessionStore
    from app.widgets.main_window import AddTerminalDialog
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-lanes-fix-"))
    work = _make_repo(tmp)
    lanes_dir = tmp / "proj.lanes"
    ignored_ws = work / "build" / "ws"
    ignored_ws.mkdir(parents=True)
    store = SessionStore(path=tmp / "session.json")
    win = create_main_window(store)
    win._save_timer.stop()
    win.top_bar.agent_lanes_btn.click()

    def run_dialog(ws, setup=None):
        orig = AddTerminalDialog.exec

        def fake_exec(dlg):
            resume_list_loaded(dlg)
            if setup is not None:
                setup(dlg)
            return QDialog.DialogCode.Accepted
        AddTerminalDialog.exec = fake_exec
        try:
            before = list(ws.agents)
            win._on_add_terminal_clicked(ws.id)
        finally:
            AddTerminalDialog.exec = orig
        return [a for a in ws.agents if a not in before]

    def tick(dlg):
        dlg.lane_check.setChecked(True)

    def lane_folders():
        return sorted(p.name for p in lanes_dir.iterdir()) \
            if lanes_dir.exists() else []

    with _stub_starts() as starts:
        # --- an ignored subfolder: the lane would not contain it -----------
        ws_ign = win.manager.create_workspace("Ignored", str(ignored_ws))
        agent = run_dialog(ws_ign, tick)[0]
        win.lane_ops.drain(60)
        check("lane edges: a workspace in an ignored folder starts in that "
              "folder", starts.cwds(agent.spec.name) == [str(ignored_ws)],
              starts.calls)
        check("lane edges: ...with LANE-FAIL location audited",
              "LANE-FAIL location create" in _log(store), _log(store)[-500:])
        check("lane edges: ...and no lane folder or branch left behind",
              lane_folders() == []
              and _git(work, "branch", "--list", "hive/*") == "",
              (lane_folders(), _git(work, "branch", "--list", "hive/*")))

        # --- a tracked subfolder: the lane holds it ------------------------
        ws_sub = win.manager.create_workspace("Sub", str(work / "sub"))
        starts.calls.clear()     # both workspaces number from "Agent 1"
        sub_agent = run_dialog(ws_sub, tick)[0]
        win.lane_ops.drain(60)
        sub_cwd = os.path.join(sub_agent.spec.lane.get("root", "?"), "sub")
        check("lane edges: a tracked subfolder gets a lane, started in its "
              "own copy of the folder",
              os.path.isdir(sub_cwd)
              and starts.cwds(sub_agent.spec.name) == [sub_cwd], starts.calls)

        # --- the prompt: no push to the base, shared links -----------------
        prompt = sub_agent.spec.system_prompt
        check("lane edges: the lane prompt forbids pushing to the base",
              "push your lane branch to main" in prompt, prompt[-700:])
        check("lane edges: the lane prompt says .venv and node_modules are "
              "shared links", "link to the main checkout" in prompt
              and "node_modules" in prompt, prompt[-700:])

        # --- removal lists the ignored files it deletes --------------------
        lane_root = Path(sub_agent.spec.lane["root"])
        (lane_root / "build").mkdir()
        (lane_root / "build" / "secret.env").write_text("SECRET")
        win._close_agent(ws_sub.id, sub_agent.id)
        win.lane_ops.drain(30)
        removed = [ln for ln in _log(store).splitlines()
                   if "LANE-REMOVE" in ln and str(lane_root) in ln]
        check("lane edges: the removal audit names the ignored files it took",
              not lane_root.exists() and bool(removed)
              and "build/" in removed[-1], removed)

        # --- a workspace inside a larger repository ------------------------
        dlg = AddTerminalDialog("Agent 9", cwd=str(work / "sub"),
                                lane_default=True, repo_root=str(work))
        cb = dlg.lane_check
        check("lane edges: a nested workspace offers a lane, unticked",
              cb.isEnabled() and not cb.isChecked() and not dlg.wants_lane())
        check("lane edges: ...and says the lane copies the whole repository",
              "inside the repository" in cb.toolTip(), cb.toolTip())
        cb.setChecked(True)
        check("lane edges: ...which the user can still tick", dlg.wants_lane())
        from app.process_worker import AgentKind
        muse = dlg.kind_combo.findData(AgentKind.MUSE)
        if muse >= 0:
            dlg.kind_combo.setCurrentIndex(muse)
            check("lane edges: a nested workspace gives a Muse agent no "
                  "lane, and says why (muse reads its rules at its "
                  "workspace's top folder)", not cb.isEnabled()
                  and not dlg.wants_lane() and "top folder" in cb.toolTip(),
                  cb.toolTip())
        dlg.deleteLater()
        top = AddTerminalDialog("Agent 9", cwd=str(work), lane_default=True,
                                repo_root=str(work))
        check("lane edges: at the repo root the box stays ticked",
              top.lane_check.isChecked()
              and "inside the repository" not in top.lane_check.toolTip())
        top.deleteLater()

    win._save_timer.stop()
    win.close()
    app.processEvents()
    check("lane edges: the real .venv survived",
          (work / ".venv" / "marker.txt").read_text() == "real venv")
    shutil.rmtree(tmp, ignore_errors=True)


def test_lanes_gui_thread_git():
    """No git on the GUI thread: LaneOps keys its queues by the git common
    dir read from the .git entries, and the key matches what git says, for
    the main checkout and for a lane of it. The git environment never lets
    a credential prompt or Git Credential Manager window appear."""
    from PySide6.QtWidgets import QApplication
    from app import lanes
    from app.lane_ops import LaneOps

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-lanes-key-"))
    work = _make_repo(tmp)
    lane = lanes.create_lane(lanes.plan_lane(
        str(work), str(work), "Key", "6e6e6e" + "0" * 26).lane_dict())
    ops = LaneOps()
    with _record_git() as gitlog:
        k_main = ops.key_for(str(work))
        k_sub = ops.key_for(str(work / "sub"))
        k_lane = ops.key_for(lane["root"])
    check("laneops: key_for runs no git command", gitlog.calls == [],
          gitlog.calls)
    truth = os.path.normcase(os.path.normpath(_git(
        work, "rev-parse", "--path-format=absolute", "--git-common-dir")))
    check("laneops: the key is git's common dir, for the main checkout, a "
          "subfolder and a lane", k_main == k_sub == k_lane == truth,
          (k_main, k_sub, k_lane, truth))
    ops.deleteLater()

    seen = {}
    real_run = lanes.subprocess.run

    def spy(*args, **kwargs):
        seen.update(kwargs.get("env") or {})
        return real_run(*args, **kwargs)
    lanes.subprocess.run = spy
    try:
        lanes._subprocess_git(["--version"], str(work), 15)
    finally:
        lanes.subprocess.run = real_run
    check("lanes: git runs with GCM_INTERACTIVE=never and no terminal prompt",
          seen.get("GCM_INTERACTIVE") == "never"
          and seen.get("GIT_TERMINAL_PROMPT") == "0",
          {k: seen.get(k) for k in ("GCM_INTERACTIVE", "GIT_TERMINAL_PROMPT")})
    lanes.remove_lane(lane)
    app.processEvents()
    shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------ a lane service rig ---

def _service_rig(tmp: Path, names=("Agent A", "Agent B")):
    """A WorkspaceManager on a real repo with laned (stubbed) agents and a
    running LaneService, without a window: (work, mgr, ws, ops, svc,
    agents)."""
    from app.lane_ops import LaneOps
    from app.lane_service import LaneService
    from app.process_worker import AgentKind, build_spec
    from app.workspace_manager import WorkspaceManager

    work = _make_repo(tmp)
    mgr = WorkspaceManager()
    ws = mgr.create_workspace("Repo", str(work))
    agents = []
    for i, name in enumerate(names):
        uid = f"{i + 1:x}" * 6 + "0" * 26
        lane = _lane_for(work, name, uid)
        spec = build_spec(AgentKind.CLAUDE, name, cwd=lane["root"])
        spec.uid = uid
        spec.lane = lane
        agents.append(mgr.add_terminal(ws.id, spec, autostart=False))
    ops = LaneOps()
    svc = LaneService(mgr, ops)
    svc.start()
    return work, mgr, ws, ops, svc, agents


@outside_git()
def test_lane_stop_nudge():
    """A laned agent that ends a turn with
    uncommitted lane changes is kept going once (the Stop hook's
    `decision: block`) and told to commit finished work. Never when the
    lane is clean, on the turn's second stop, on a question, for the
    integrator, without the lane env or a live lanes.json, or when git
    can't answer. A real temp repo and lane, never a project folder."""
    from app import session_hook

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-lanes-stop-"))
    work = _make_repo(tmp)
    lane = _lane_for(work, "Agent S", "5709" + "0" * 28)
    root = Path(lane["root"])
    try:
        index = work / ".aihive" / "lanes.json"
        env = {session_hook.LANE_UID_ENV: "s",
               session_hook.LANE_ROOT_ENV: str(root),
               session_hook.LANE_REPO_ENV: str(work),
               session_hook.LANES_INDEX_ENV: str(index),
               session_hook.LANE_NOTICES_ENV: str(work / ".aihive" / "n.jsonl"),
               session_hook.LANE_SEEN_ENV: str(work / ".aihive" / "seen.json")}

        def write_index(role="", enabled=True, age=0.0, lanes_part=None):
            session_hook.write_lanes_index(str(index), {
                "version": 1, "enabled": enabled, "ts": time.time() - age,
                "lanes": ({"s": {"role": role}} if lanes_part is None
                          else lanes_part), "files": {}})

        stop = {"hook_event_name": "Stop", "stop_hook_active": False,
                "last_assistant_message": "Done, the parser is fixed."}

        def decide(payload=None, e=None):
            return session_hook.lane_stop_decision(
                stop if payload is None else payload, env if e is None else e)

        write_index()
        check("lane-stop: a clean lane is let stop", decide() == "")
        (root / "a.txt").write_text("changed\n")
        (root / "new.py").write_text("x = 1\n")
        reason = decide()
        check("lane-stop: a dirty lane is kept going, with the count and the "
              "names", "2 uncommitted files" in reason and "a.txt" in reason
              and "new.py" in reason, reason)
        check("lane-stop: ...told to commit finished work, or to stop "
              "without committing when it isn't finished or the user said "
              "not to", "commit them on your lane branch now" in reason
              and "end your turn without committing" in reason, reason)
        check("lane-stop: ...and to merge the base and get a clean "
              "review from its reviewers before the Task done line",
              "merge the newest base" in reason
              and "clean review from your reviewers" in reason
              and reason.find("commit them") < reason.find("reviewers"),
              reason)
        check("lane-stop: the reason has no em dash", "—" not in reason)
        check("lane-stop: the turn's second stop is let through",
              decide({**stop, "stop_hook_active": True}) == "")
        check("lane-stop: ...and so is a stop without the field (a Claude "
              "that can't say it already blocked once)",
              decide({k: v for k, v in stop.items()
                      if k != "stop_hook_active"}) == "")
        check("lane-stop: a turn that ends on a question is left waiting",
              decide({**stop, "last_assistant_message":
                       "Should I commit these?"}) == "")
        check("lane-stop: no lane env, no nudge", decide(e={}) == "")
        write_index(role="integrator")
        check("lane-stop: the integrator is never held up", decide() == "")
        write_index(lanes_part={})
        check("lane-stop: ...nor a lane the index doesn't list", decide() == "")
        write_index(lanes_part={"s": {}})
        check("lane-stop: ...nor one without a role (can't rule out the "
              "integrator)", decide() == "")
        write_index(enabled=False)
        check("lane-stop: lanes switched off, no nudge", decide() == "")
        write_index(age=session_hook.LANES_STALE_S + 30)
        check("lane-stop: a stale lanes.json (AI Hive gone), no nudge",
              decide() == "")
        write_index()
        nogit = tmp / "not-a-repo"
        nogit.mkdir()
        check("lane-stop: git failing in the lane folder means no nudge",
              decide(e={**env, session_hook.LANE_ROOT_ENV: str(nogit)}) == "")
        check("lane-stop: ...and so does a missing lane folder",
              decide(e={**env, session_hook.LANE_ROOT_ENV:
                        str(tmp / "gone")}) == "")

        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", "S: work")
        _git(root, "mv", "sub/b.txt", "sub/c.txt")
        reason = decide()
        check("lane-stop: a rename counts once, by its new name",
              "1 uncommitted file (sub/c.txt)" in reason, reason)
        _git(root, "commit", "-q", "-m", "S: rename")
        for n in range(5):
            (root / f"f{n}.txt").write_text(f"{n}\n")
        reason = decide()
        check("lane-stop: past three names the rest are counted",
              "5 uncommitted files" in reason and "+2 more" in reason, reason)
        check("lane-stop: control characters are stripped from names",
              session_hook.printable("a\x1b[31m\nb\x9b") == "a[31mb")

        events = tmp / "events.jsonl"
        events.write_text("")
        rc, out = _run_hook(stop, env, events=str(events))
        try:
            shape = json.loads(out)
        except ValueError:
            shape = {}
        check("lane-stop: the hook prints the Stop hook's decision shape",
              rc == 0 and shape.get("decision") == "block"
              and "5 uncommitted files" in shape.get("reason", "")
              and "hookSpecificOutput" not in shape, (rc, out))
        kinds = [json.loads(ln)["kind"] for ln in
                 events.read_text().splitlines() if ln.strip()]
        check("lane-stop: ...after writing the stop's prompt events as "
              "before", kinds == [session_hook.EV_TOOL_CLEAR,
                                  session_hook.EV_TURN_CLEAR], kinds)
        rc, out = _run_hook({**stop, "stop_hook_active": True}, env,
                            events=str(events))
        check("lane-stop: an unblocked stop prints nothing", rc == 0
              and out == "", (rc, out))
        rc, out = _run_hook(None, env, stdin_raw="{not json")
        check("lane-stop: malformed input still exits 0, silently",
              rc == 0 and out == "", (rc, out))
        rc, out = _run_hook(None, env, stdin_raw='["Stop"]')
        check("lane-stop: ...and so does a payload that isn't an object",
              rc == 0 and out == "", (rc, out))
    finally:
        _drop_lane_folder(lane["root"])
        shutil.rmtree(tmp, ignore_errors=True)


def _lane_hook_env(ws, agent) -> dict:
    from app import lane_service as svc_mod
    from app import session_hook
    lane = agent.spec.lane
    return {session_hook.LANE_UID_ENV: agent.spec.uid,
            session_hook.LANE_ROOT_ENV: lane["root"],
            session_hook.LANE_REPO_ENV: lane["repo"],
            session_hook.LANES_INDEX_ENV: svc_mod.index_path(ws),
            session_hook.LANE_NOTICES_ENV: svc_mod.notices_path(ws,
                                                                agent.spec.uid),
            session_hook.LANE_SEEN_ENV: svc_mod.seen_path(ws, agent.spec.uid)}


def _notice_keys(path) -> list:
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    return [json.loads(ln).get("key", "") for ln in lines if ln.strip()]


def test_lane_overlap_rounds():
    """An overlap is news once per ROUND of work, not once per lane
    lifetime: the same two lanes overlapping on the same file again after
    the peer landed its work and moved on is a new notice and a new hook
    warning. Within a round it is never repeated, and a restarted service
    that finds the agent already told stays quiet."""
    from PySide6.QtWidgets import QApplication
    from app import lane_service as svc_mod
    from app.lane_service import LaneService

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-lanes-rounds-"))
    work, mgr, ws, ops, svc, (a, b) = _service_rig(tmp)
    ra, rb = Path(a.spec.lane["root"]), Path(b.spec.lane["root"])
    notices_a = svc_mod.notices_path(ws, a.spec.uid)
    env_a = _lane_hook_env(ws, a)

    def poll(service=svc):
        service.poll()
        service.drain(30)

    def about_b():
        return [k for k in _notice_keys(notices_a) if f"|{b.spec.uid}|" in k]

    def edit_a():
        return _context(_run_hook({
            "hook_event_name": "PostToolUse", "tool_name": "Edit",
            "cwd": str(ra), "tool_input": {"file_path": str(ra / "a.txt")}},
            env_a)[1])

    try:
        _commit(ra, "a.txt", "A's\n", "A's change")
        (rb / "a.txt").write_text("B's draft\n")
        poll()
        check("lanes-rounds: an overlap gives one notice", len(about_b()) == 1,
              _notice_keys(notices_a))
        poll()
        check("lanes-rounds: the same overlap on the next poll gives none",
              len(about_b()) == 1, _notice_keys(notices_a))
        check("lanes-rounds: the overlap hook warns A once",
              b.spec.name in edit_a() and edit_a() == "")

        # B lands its work on the base and moves on to the new base
        _git(rb, "commit", "-q", "-am", "B's change")
        _git(rb, "push", "-q", "origin", "HEAD:main")
        _git(work, "fetch", "-q", "origin")
        poll()
        (rb / "a.txt").write_text("B's second round\n")
        poll()
        check("lanes-rounds: the peer's next round on the same file is a "
              "new notice", len(about_b()) == 2, _notice_keys(notices_a))
        check("lanes-rounds: ...and the overlap hook warns A again",
              b.spec.name in edit_a())

        # the agent reads its notices; a fresh service finds it told
        _run_hook({"hook_event_name": "UserPromptSubmit", "prompt": "go",
                   "cwd": str(ra)}, env_a)
        svc.stop()
        before = _notice_keys(notices_a)
        again = LaneService(mgr, ops)
        again.start()
        poll(again)
        check("lanes-rounds: a restarted service repeats nothing the agent "
              "was told", _notice_keys(notices_a) == before,
              _notice_keys(notices_a)[len(before):])
        again.stop()
        again.deleteLater()
    finally:
        svc.stop()
        for agent in mgr.all_agents():
            agent.dispose()
        svc.deleteLater()
        ops.deleteLater()
    shutil.rmtree(tmp, ignore_errors=True)


def test_lane_switch_off_sticks():
    """Turning the switch off reaches running agents' hooks even when a hook
    has lanes.json open at that moment (Windows refuses the replace then):
    the write is retried until it lands. And a lanes.json nobody refreshed
    for LANES_STALE_S counts as off, so a lost write or a closed AI Hive can
    never leave hooks warning from a frozen snapshot."""
    from PySide6.QtWidgets import QApplication
    from app import lane_service as svc_mod
    from app import session_hook

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-lanes-off-"))
    work, mgr, ws, ops, svc, (a, b) = _service_rig(tmp)
    index = Path(svc_mod.index_path(ws))
    try:
        svc.poll()
        svc.drain(30)
        check("lanes-off: the running service wrote lanes.json",
              json.loads(index.read_text(encoding="utf-8")).get("enabled"))
        holder = open(index, encoding="utf-8")     # a hook reading it
        try:
            svc.stop()
            held = json.loads(index.read_text(encoding="utf-8"))
            check("lanes-off: while a hook holds lanes.json the disable "
                  "can't land yet", held.get("enabled") is True, held)
            check("lanes-off: a failed replace leaves no .tmp file behind",
                  not [p for p in index.parent.iterdir()
                       if p.name.endswith(".tmp")],
                  [p.name for p in index.parent.iterdir()])
        finally:
            holder.close()
        deadline = time.monotonic() + 10
        after = {}
        while time.monotonic() < deadline:
            pump(50)
            after = json.loads(index.read_text(encoding="utf-8"))
            if after.get("enabled") is False:
                break
        check("lanes-off: once the hook lets go, lanes.json says disabled",
              after.get("enabled") is False, after)

        # a lanes.json nobody refreshed is off, whatever it says
        ra = Path(a.spec.lane["root"])
        stale = {"version": 1, "enabled": True, "ts": time.time() - 120,
                 "lanes": {}, "files": {"a.txt": [
                     {"uid": b.spec.uid, "agent": b.spec.name,
                      "branch": b.spec.lane["branch"], "state": "dirty"}]}}
        session_hook.write_lanes_index(str(index), stale)
        rc, out = _run_hook({"hook_event_name": "PostToolUse",
                             "tool_name": "Edit", "cwd": str(ra),
                             "tool_input": {"file_path": str(ra / "a.txt")}},
                            _lane_hook_env(ws, a))
        check("lanes-off: a lanes.json older than LANES_STALE_S silences the "
              "hook on a real overlap", rc == 0 and out == "", out)
        session_hook.write_lanes_index(str(index),
                                       {**stale, "ts": time.time()})
        rc, out = _run_hook({"hook_event_name": "PostToolUse",
                             "tool_name": "Edit", "cwd": str(ra),
                             "tool_input": {"file_path": str(ra / "a.txt")}},
                            _lane_hook_env(ws, a))
        check("lanes-off: ...and the same overlap in a fresh one warns",
              b.spec.name in _context(out), out)
    finally:
        svc.stop()
        for agent in mgr.all_agents():
            agent.dispose()
        svc.deleteLater()
        ops.deleteLater()
    shutil.rmtree(tmp, ignore_errors=True)


def test_lane_roster_file():
    """A laned agent reads roster.md, the roster alone, instead of being
    told to skim board.md (the Read tool returns the whole board either
    way). roster.md follows the roster and stays small. The roster gains
    Lane, Ahead/Dirty and Touching columns only in a workspace with laned
    agents; any other board keeps its table shape."""
    from PySide6.QtWidgets import QApplication
    from app import coordination, lanes
    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import TerminalAgent

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-lanes-roster-"))
    (tmp / "ws").mkdir()        # ensure() never creates the project folder
    board = coordination.WorkspaceBoard(str(tmp / "ws"))
    lane = {"root": str(tmp / "ws.lanes" / "a-1"), "branch": "hive/a-1",
            "base": "main", "repo": str(tmp / "ws")}
    prompt = coordination.system_prompt_text("WS", "Agent 1", board.path,
                                             lane=lane, aware=True)
    roster = os.path.join(board.dir, "roster.md")
    check("lanes-roster: a laned agent's prompt names the absolute roster.md",
          roster in prompt and os.path.isabs(roster), prompt[:400])
    check("lanes-roster: ...and does not tell it to read board.md",
          "read it to see what the other agents" not in prompt
          and "skim" not in prompt, prompt[:400])
    plain = coordination.system_prompt_text("WS", "Agent 2", board.path)
    check("lanes-roster: an agent without a lane still reads the board",
          "read it to see what the other agents" in plain
          and "roster.md" not in plain)

    def row(i, task):
        return {"name": f"Agent {i}", "role": "", "provider": "claude",
                "model": "claude-opus-5-5", "status": "running", "task": task,
                "lane": f"hive/agent-{i}-{i:06d}", "ahead_dirty": "+3 2 dirty",
                "touching": "app/widgets/main_window.py, app/lanes.py, "
                            "tests/smoke/lanes.py (+4)"}
    board.update_roster([row(1, "Fix the parser")])
    path = Path(roster)
    check("lanes-roster: update_roster writes roster.md next to the board",
          path.is_file() and "Fix the parser" in path.read_text("utf-8"))
    board.update_roster([row(1, "Recolor the badge")])
    check("lanes-roster: roster.md follows roster changes",
          "Recolor the badge" in path.read_text("utf-8")
          and "Fix the parser" not in path.read_text("utf-8"))
    long_task = "step " * 120
    board.update_roster([row(i, long_task) for i in range(1, 11)])
    size = len(path.read_bytes())
    check("lanes-roster: with 10 laned agents roster.md stays under 3 KB",
          size < 3 * 1024, size)

    # --- the lane columns -----------------------------------------------
    plain = [{"name": "A", "role": "", "model": "m", "status": "running",
              "task": "t"}]
    board.update_roster(plain)
    out = path.read_text("utf-8").splitlines()
    check("lane roster: no lanes, no new columns",
          "| Lane |" not in "\n".join(out)
          and out[2] == "| Agent | Role | Model | Status | Current task |",
          out)
    board.update_roster(plain + [{
        "name": "B", "role": "", "model": "m", "status": "running",
        "task": "", "lane": "hive/b-bbbbbb", "ahead_dirty": "+2 1 dirty",
        "touching": "app/x.py, app/y|z.py"}])
    out = path.read_text("utf-8").splitlines()
    check("lane roster: a laned workspace gets the lane columns",
          out[2].endswith("| Lane | Ahead/Dirty | Touching |")
          and out[3] == "|---|---|---|---|---|---|---|---|", out[2:4])
    check("lane roster: an agent without a lane shows dashes there",
          out[4].endswith("| - | - | - |"), out[4])
    check("lane roster: a laned agent's cells, pipes escaped",
          out[5].endswith("| hive/b-bbbbbb | +2 1 dirty | app/x.py, app/y/z.py |")
          and out[5].count("|") == 9, out[5])
    check("lane roster: board.md carries the same table",
          "| hive/b-bbbbbb | +2 1 dirty |" in Path(board.path).read_text(
              "utf-8"))

    spec = build_spec(AgentKind.CLAUDE, "C")
    spec.lane = {"root": "r", "branch": "hive/c-cccccc", "base": "main",
                 "repo": "p"}
    agent = TerminalAgent(spec)
    row = agent.roster_row()
    check("lane roster: a laned agent's row names its branch before any poll",
          row["lane"] == "hive/c-cccccc" and "touching" not in row)
    agent.lane_view = lanes.LaneView(
        uid=spec.uid, branch="hive/c-cccccc", root="r", ahead=3,
        dirty=["b.py"], committed=["a.py", "c.py", "d.py"])
    row = agent.roster_row()
    check("lane roster: ...and its counts and files after one",
          row["ahead_dirty"] == "+3 1 dirty"
          and row["touching"] == "a.py, b.py, c.py (+1)", row)
    agent.deleteLater()
    shutil.rmtree(tmp, ignore_errors=True)


def test_lane_include_local_changes():
    """A lane's `.worktreeinclude` copies (an ignored `.env`) are the lane's
    own work on close. `git status` hides ignored files, so closing a card
    once deleted an edited `.env` with its lane, and later a deleted copy
    the same way. An unedited copy goes with the lane, listed. An edited or
    deleted copy, a copy the main checkout no longer has, or a listing git
    could not finish keeps the lane. The lane records what it was given, so
    a file the main checkout gained later is no deletion."""
    from app import lanes

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-lanes-incdel-"))
    work = _make_repo(tmp)
    with open(work / ".gitignore", "a") as fh:
        fh.write(".env\n.env.local\ncache/\n")
    (work / ".worktreeinclude").write_text(".env\n.env.local\ncache/\n")
    _git(work, "add", ".gitignore", ".worktreeinclude")
    _git(work, "commit", "-q", "-m", "ignore local files")
    _git(work, "push", "-q", "origin", "main")
    (work / ".env").write_text("SECRET=1\n")

    def removed(lane):
        res = lanes.retire_lane(lane)
        return res.removed and not Path(lane["root"]).exists(), res

    # an unedited copy goes with the lane, an edited one keeps it
    clean = _lane_for(work, "Clean", "c1ea11" + "0" * 26)
    check("lanes-local: the lane got its .env copy",
          (Path(clean["root"]) / ".env").read_text() == "SECRET=1\n")
    res = lanes.retire_lane(clean)
    check("lanes-local: an unedited copy goes with the lane",
          res.removed and not Path(clean["root"]).exists(), res)
    check("lanes-local: ...and the removal lists it",
          ".env" in (getattr(res, "ignored", None) or []), res)
    edited = _lane_for(work, "Edited", "ed17ed" + "0" * 26)
    (Path(edited["root"]) / ".env").write_text("SECRET=mine\n")
    res = lanes.retire_lane(edited)
    check("lanes-local: an edited .env keeps the lane",
          not res.removed
          and (Path(edited["root"]) / ".env").read_text() == "SECRET=mine\n",
          res)
    check("lanes-local: ...and says which local file changed",
          res.status is not None
          and "local files changed: .env" in res.status.describe(),
          res.status.describe() if res.status is not None else None)
    extra = _lane_for(work, "Extra", "e47e47" + "0" * 26)
    os.remove(work / ".env")
    res = lanes.retire_lane(extra)
    check("lanes-local: a copy the main checkout no longer has keeps the "
          "lane", not res.removed and (Path(extra["root"]) / ".env")
          .exists(), res)
    (work / ".env").write_text("SECRET=1\n")

    # deleted in the lane, still in the main checkout
    gone = _lane_for(work, "Gone", "90e90e" + "0" * 26)
    groot = Path(gone["root"])
    os.remove(groot / ".env")
    res = lanes.retire_lane(gone)
    check("lanes-incdel: a deleted .env copy keeps the lane on close",
          not res.removed and groot.is_dir(), res)
    check("lanes-incdel: ...and the notice says it was deleted",
          res.status is not None and "local files changed: .env (deleted)"
          in res.status.describe(),
          res.status.describe() if res.status is not None else None)
    try:
        lanes.remove_lane(gone)
        code = ""
    except lanes.LaneError as exc:
        code = exc.code
    check("lanes-incdel: ...and remove_lane refuses it", code == "dirty", code)
    (groot / ".env").write_text("SECRET=1\n")
    ok, res = removed(gone)
    check("lanes-incdel: with the copy back the lane goes", ok, res)

    # the record: in the lane's git folder, out of every commit's reach
    rec = _lane_for(work, "Record", "4ec04d" + "0" * 26)
    path = Path(lanes._include_manifest_path(rec["root"]))
    admin = (work / ".git" / "worktrees").resolve()
    check("lanes-incdel: the lane records the copy it got",
          path.is_file() and json.loads(path.read_text("utf-8"))
          == {"copied": [".env"]}, path)
    check("lanes-incdel: ...in its own git folder, not the lane's files",
          path.resolve().is_relative_to(admin)
          and lanes.status_paths(rec["root"]) == [], path)
    check("lanes-incdel: the main checkout gets no record",
          lanes._include_manifest_path(str(work)) == "")
    ok, res = removed(rec)
    check("lanes-incdel: the record goes with the lane",
          ok and not path.exists(), res)

    # a file the main checkout gained after the lane was made
    late = _lane_for(work, "Late", "1a7e1a" + "0" * 26)
    (work / ".env.local").write_text("LOCAL=1\n")
    ok, res = removed(late)
    check("lanes-incdel: a file the main checkout gained later is no "
          "deletion", ok, res)
    os.remove(work / ".env.local")

    # deleted on both sides: nothing differs, nothing to keep
    both = _lane_for(work, "Both", "b07b07" + "0" * 26)
    os.remove(Path(both["root"]) / ".env")
    os.rename(work / ".env", work / ".env.away")
    ok, res = removed(both)
    check("lanes-incdel: a copy deleted in both checkouts lets the lane go",
          ok, res)
    os.rename(work / ".env.away", work / ".env")

    # a lane made before the record existed: the main checkout's files count
    old = _lane_for(work, "Old", "01d01d" + "0" * 26)
    oroot = Path(old["root"])
    os.remove(lanes._include_manifest_path(old["root"]))
    os.remove(oroot / ".env")
    st = lanes.lane_status(old)
    check("lanes-incdel: without a record a deleted copy still counts",
          st.local == [".env (deleted)"], st.local)
    (oroot / ".env").write_text("SECRET=1\n")
    st = lanes.lane_status(old)
    check("lanes-incdel: ...and an intact lane without one has nothing",
          st.local == [], st.local)

    # a listing that fails or can't finish keeps the lane
    orig = lanes.RUNNER

    def failing(when):
        def runner(args, cwd, timeout):
            if when(args, cwd):
                return lanes.GitResult(128, "", "fatal: simulated")
            return orig(args, cwd, timeout)
        return runner

    def lane_listing(args, cwd):
        return args[:1] == ["ls-files"] and any(
            a.startswith("--exclude-from=") for a in args)
    cases = [
        ("the lane's listing fails", lane_listing),
        ("check-ignore fails", lambda a, c: "check-ignore" in a),
        ("the main checkout's listing fails for a lane without a record",
         lambda a, c: lane_listing(a, c) and lanes.same_path(c, str(work))),
    ]
    for label, when in cases:
        lanes.RUNNER = failing(when)
        try:
            res = lanes.retire_lane(old)
        finally:
            lanes.RUNNER = orig
        check(f"lanes-incdel: {label}: the lane is kept",
              not res.removed and oroot.is_dir()
              and res.status is not None
              and res.status.local == [lanes.LOCAL_UNCHECKED], res)
        check(f"lanes-incdel: {label}: ...and the notice says so",
              res.status is not None and res.status.describe()
              == "local files that could not be checked",
              res.status.describe() if res.status is not None else None)

    ok, res = removed(old)
    check("lanes-incdel: the lane without a record goes once git answers",
          ok, res)

    # more files than the walk checks, every one identical to the main copy
    cache = work / "cache"
    cache.mkdir()
    for i in range(6):
        (cache / f"f{i}.txt").write_text(f"{i}\n")
    cap = lanes.INCLUDE_MAX_FILES
    lanes.INCLUDE_MAX_FILES = 2         # the walk checks 2 * 2 candidates
    try:
        many = _lane_for(work, "Many", "3a4e3a" + "0" * 26)
        mroot = Path(many["root"])
        for i in range(6):
            shutil.copy2(cache / f"f{i}.txt", mroot / "cache" / f"f{i}.txt")
        st = lanes.lane_status(many)
    finally:
        lanes.INCLUDE_MAX_FILES = cap
    check("lanes-incdel: more files than the walk checks keeps the lane",
          st.local == [lanes.LOCAL_UNCHECKED], st.local)
    ok, res = removed(many)
    check("lanes-incdel: ...and at the normal cap the same lane goes",
          ok, res)
    shutil.rmtree(tmp, ignore_errors=True)


def test_lane_refresh_keeps_local_files():
    """A lane refresh never fast-forwards over the lane's own ignored
    files. It once did: Git's default merge silently replaces an ignored file
    the base starts tracking, and a changed `.worktreeinclude` copy (which
    removal refuses on) was not looked at. Both now refuse with "local",
    which the auto-refresh takes quietly. A changed copy the incoming
    commits leave alone does not hold the lane: it differs as soon as the
    main checkout's source changes, untouched in the lane."""
    from app import lanes

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-lanes-refresh-local-"))
    work = _make_repo(tmp)
    with open(work / ".gitignore", "a") as fh:
        fh.write(".env\n")
    (work / ".worktreeinclude").write_text(".env\n")
    _git(work, "add", ".gitignore", ".worktreeinclude")
    _git(work, "commit", "-q", "-m", "ignore .env")
    _git(work, "push", "-q", "origin", "main")
    (work / ".env").write_text("SECRET=1\n")
    lane = _lane_for(work, "Fresh", "f4e54f" + "0" * 26)
    root = Path(lane["root"])
    other = tmp / "other-force"
    _git(tmp, "clone", "-q", str(tmp / "proj-origin.git"), str(other))

    def refused(ln):
        try:
            lanes.refresh_lane(ln)
            return None
        except lanes.LaneError as exc:
            return exc

    def force_push(path, text, msg):
        _git(other, "pull", "-q", "--ff-only")
        (other / path).parent.mkdir(parents=True, exist_ok=True)
        (other / path).write_text(text)
        _git(other, "add", "-f", path)
        _git(other, "commit", "-q", "-m", msg)
        _git(other, "push", "-q", "origin", "main")
        lanes.fetch_base(str(work), "main")

    _push_to_base(tmp, work, "a.txt", "main moved\n")
    lanes.fetch_base(str(work), "main")
    (root / ".env").write_text("SECRET=mine\n")
    check("lanes-refresh-local: a changed .worktreeinclude copy the base "
          "leaves alone does not hold the lane, and is kept",
          refused(lane) is None and _git(root, "rev-parse", "HEAD")
          == _git(work, "rev-parse", "origin/main")
          and (root / ".env").read_text() == "SECRET=mine\n")

    # a diff git can't give still holds the lane, but says the check was
    # incomplete instead of claiming the base changes the file
    _push_to_base(tmp, work, "a.txt", "main moved again\n")
    lanes.fetch_base(str(work), "main")
    real_runner = lanes.RUNNER

    def no_diff(args, cwd, timeout):
        if args[:1] == ["diff"]:
            return lanes.GitResult(128, "", "fatal: simulated")
        return real_runner(args, cwd, timeout)

    start = _git(root, "rev-parse", "HEAD")
    lanes.RUNNER = no_diff
    try:
        err = refused(lane)
    finally:
        lanes.RUNNER = real_runner
    check("lanes-refresh-local: an unchecked overlap holds the lane and "
          "says it could not check, naming the file",
          err is not None and err.code == "local"
          and "could not check" in str(err) and ".env" in str(err)
          and "local files changed" not in str(err)
          and _git(root, "rev-parse", "HEAD") == start,
          (err.code if err else None, str(err)))

    # the base starts tracking a file the lane holds, ignored (build/)
    (root / "build").mkdir()
    (root / "build" / "out.txt").write_text("lane's own build\n")
    force_push("build/out.txt", "committed build\n", "track a build file")
    start = _git(root, "rev-parse", "HEAD")
    err = refused(lane)
    check("lanes-refresh-local: a base commit tracking a file the lane "
          "ignores refuses the refresh, naming the file",
          err is not None and err.code == "local"
          and "build/out.txt" in str(err)
          and _git(root, "rev-parse", "HEAD") == start
          and (root / "build" / "out.txt").read_text()
          == "lane's own build\n", (err.code if err else None, str(err)))
    os.remove(root / "build" / "out.txt")

    # the base changes the very .worktreeinclude file the lane changed
    force_push(".env", "SECRET=committed\n", "track .env")
    start = _git(root, "rev-parse", "HEAD")
    err = refused(lane)
    check("lanes-refresh-local: a changed .worktreeinclude copy the base "
          "changes refuses the refresh, naming it",
          err is not None and err.code == "local" and ".env" in str(err)
          and "local files changed" in str(err)
          and _git(root, "rev-parse", "HEAD") == start
          and (root / ".env").read_text() == "SECRET=mine\n",
          (err.code if err else None, str(err)))
    os.rename(root / ".env", tmp / "env-backup")
    check("lanes-refresh-local: moving the lane's copy aside clears it, "
          "with the main checkout's copy still there",
          refused(lane) is None and (root / ".env").read_text()
          == "SECRET=committed\n" and (work / ".env").exists())
    force_push(".env", "SECRET=v2\n", "edit the tracked .env")
    err = refused(lane)
    check("lanes-refresh-local: once the lane tracks the former include "
          "file, a clean copy follows the base's next edit",
          err is None and (root / ".env").read_text() == "SECRET=v2\n",
          (err.code if err else None, str(err)))
    shutil.rmtree(tmp, ignore_errors=True)


def _long_file(root: Path) -> str:
    """An ignored file over 260 characters inside `root`, as an Android
    build leaves. Its folder stays short enough to list, so the check does
    not depend on Windows' own long path switch. Returns its \\\\?\\ path."""
    folder = Path(root) / "build"
    folder.mkdir(exist_ok=True)
    path = "\\\\?\\" + str(folder / ("x" * 240 + ".dex"))
    with open(path, "w") as fh:
        fh.write("dex")
    return path


def test_lane_removal_long_paths():
    """A lane with a path over 260 characters is removed whole. Git for
    Windows can't delete one with core.longpaths off, its default: closing
    an agent that had run an Android build left half a folder git no longer
    knew. A removal that still stops halfway says so, and the notice does
    not offer to resume the agent in a folder that is no checkout."""
    from PySide6.QtWidgets import QApplication
    from app import lanes
    from app.session_store import SessionStore
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-lanes-long-"))
    work = _make_repo(tmp)
    # off for this repo, whatever the machine's own git config says
    _git(work, "config", "core.longpaths", "false")
    lane = _lane_for(work, "Long", "10c9a7" + "0" * 26)
    root = Path(lane["root"])
    long_file = _long_file(root)
    check("lanes-long: the test path is over the limit",
          len(long_file) - 4 > 260, len(long_file))
    res = lanes.retire_lane(lane)
    check("lanes-long: a lane with an over-long path is removed whole",
          res.removed and not root.exists()
          and lane["branch"] not in _git(work, "branch", "--list", "hive/*"),
          res)

    fresh = _lane_for(work, "Fresh", "f4e540" + "0" * 26)
    _long_file(Path(fresh["root"]))
    why = lanes._discard_fresh_lane(fresh["root"], fresh["branch"],
                                    fresh["repo"])
    check("lanes-long: undoing a fresh lane removes one too",
          why == "" and not os.path.exists(fresh["root"]), why)

    # git refusing before it deletes anything (a locked worktree) is no
    # half-removed lane
    held = _lane_for(work, "Held", "4e1d00" + "0" * 26)
    _git(work, "worktree", "lock", held["root"])
    res = lanes.retire_lane(held)
    check("lanes-long: a removal git refused outright is not 'partial'",
          not res.removed and res.code == "git"
          and os.path.exists(os.path.join(held["root"], ".git")), res)
    _git(work, "worktree", "unlock", held["root"])

    # a removal that stops halfway, through the window: the setting is
    # taken off again, so the real git fails the way it did for the user
    store = SessionStore(path=tmp / "session.json")
    win = create_main_window(store)
    win._save_timer.stop()
    half = _lane_for(work, "Half", "4a1f00" + "0" * 26)
    left = _long_file(Path(half["root"]))
    orig = lanes.RUNNER

    def runner(args, cwd, timeout):
        if "remove" in args and args[:1] == ["-c"]:
            args = args[2:]
        return orig(args, cwd, timeout)

    lanes.RUNNER = runner
    try:
        win._retire_lane(half, (), "Half")
        win.lane_ops.drain(60)
        app.processEvents()
    finally:
        lanes.RUNNER = orig
    check("lanes-long: a removal that stops halfway leaves no checkout",
          os.path.exists(left)
          and not os.path.exists(os.path.join(half["root"], ".git")))
    box = win._lane_boxes[-1] if win._lane_boxes else None
    said = f"{box.text()} {box.informativeText()}" if box else ""
    check("lanes-long: ...the notice says it was partly removed and merged",
          box is not None and box.windowTitle() == "Lane partly removed"
          and "only partly removed (git worktree remove: " in said
          and "commits are all on main" in said, said)
    check("lanes-long: ...names the folder and branch, and offers no resume",
          half["root"] in said and half["branch"] in said
          and "New Agent dialog" not in said and "--resume" not in said, said)
    check("lanes-long: ...the branch is kept and the failure is audited",
          half["branch"] in _git(work, "branch", "--list", "hive/*")
          and "LANE-FAIL retire agent='Half'" in _log(store),
          _log(store)[-400:])
    for b in list(win._lane_boxes):
        b.close()
    win._save_timer.stop()
    win.close()
    app.processEvents()
    os.remove(left)
    shutil.rmtree(tmp, ignore_errors=True)


def test_lane_link_scan_fails_closed():
    """A lane whose link scan could not finish is kept, naming the path.
    `directory_links` once swallowed an unreadable folder and reported "no
    links", and both lane removals took that as clearance to run `git
    worktree remove`, which follows a junction and empties its target."""
    from app import lanes

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-lanes-linkscan-"))
    work = _make_repo(tmp)
    lane = _lane_for(work, "Scan", "5ca115" + "0" * 26)
    root = Path(lane["root"])
    target = tmp / "precious"
    target.mkdir()
    (target / "keep.txt").write_text("keep me\n")
    hidden = root / "build" / "inner"           # build/ is ignored: clean
    hidden.mkdir(parents=True)
    link = hidden / "link"
    lanes._make_junction(str(target), str(link))

    orig_scandir, orig_runner = os.scandir, lanes.RUNNER
    removes = []

    def scandir(path="."):
        if lanes.same_path(os.fspath(path), str(hidden)):
            raise PermissionError(13, "Access is denied", os.fspath(path))
        return orig_scandir(path)

    def runner(args, cwd, timeout):
        if "worktree" in args and "remove" in args:     # after its -c
            removes.append(args)
        return orig_runner(args, cwd, timeout)

    os.scandir, lanes.RUNNER = scandir, runner
    try:
        try:
            lanes.directory_links(str(root))
            scan_err = None
        except lanes.LaneError as exc:
            scan_err = exc
        try:
            lanes.remove_lane(lane)
            remove_err = None
        except lanes.LaneError as exc:
            remove_err = exc
        kept = lanes._discard_fresh_lane(str(root), lane["branch"],
                                         lane["repo"])
    finally:
        os.scandir, lanes.RUNNER = orig_scandir, orig_runner
    check("lanes-linkscan: a folder the scan can't read raises, naming it",
          scan_err is not None and scan_err.code == "links"
          and str(hidden) in str(scan_err), str(scan_err))
    check("lanes-linkscan: remove_lane keeps the lane and names the path",
          remove_err is not None and remove_err.code == "links"
          and "could not inspect" in str(remove_err)
          and str(hidden) in str(remove_err), str(remove_err))
    check("lanes-linkscan: _discard_fresh_lane keeps the lane and says why",
          "could not inspect" in kept and str(hidden) in kept, kept)
    check("lanes-linkscan: ...and git worktree remove never ran",
          removes == [], removes)
    check("lanes-linkscan: the lane folder and the junction target are "
          "intact", root.is_dir() and (root / "a.txt").is_file()
          and lanes.is_junction(str(link))
          and (target / "keep.txt").read_text() == "keep me\n")
    os.rmdir(link)
    shutil.rmtree(tmp, ignore_errors=True)

def test_lane_include_walk():
    """The .worktreeinclude walk prunes the junction folders with pathspec
    exclusion: `--exclude=node_modules/` would list every file in it."""
    from app import lanes

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-lanes-walk-"))
    work = _make_repo(tmp)
    with open(work / ".gitignore", "a") as fh:
        fh.write(".env\n")              # only files git ignores are copied
    (work / ".worktreeinclude").write_text(".env\n")
    (work / ".env").write_text("SECRET=1\n")
    nm = work / "node_modules" / "pkg"
    nm.mkdir(parents=True)
    for i in range(2000):
        (nm / f"f{i}.js").write_text("x")
    root = tmp / "dest"
    root.mkdir()
    with _record_git() as g:
        copied = lanes.copy_worktree_includes(str(work), str(root))
    check("lanes-walk: exactly .env is copied", copied == [".env"], copied)
    walk = [c for c in g.calls if c[:1] == ["ls-files"]]
    check("lanes-walk: the walk excludes the junction folders by pathspec",
          bool(walk) and all(f":(exclude){n}" in walk[0]
                             for n in lanes.JUNCTION_NAMES), walk)
    shutil.rmtree(tmp, ignore_errors=True)


def test_lane_update_refused_while_working():
    """Through the real window: "Update lane" is refused while the agent is
    working (the menu item disabled, and the action itself re-checks); a
    revive that had to recreate the branch tells the AGENT on its next
    prompt, not just the card log."""
    from PySide6.QtWidgets import QApplication, QDialog, QMenu
    from app import lane_service as svc_mod
    from app.session_store import SessionStore
    from app.widgets.main_window import AddTerminalDialog
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-lanes-update-"))
    work = _make_repo(tmp)
    store = SessionStore(path=tmp / "session.json")
    win = create_main_window(store)
    win._save_timer.stop()
    ws = win.manager.create_workspace("Repo", str(work))
    win.manager.set_active(ws.id)
    win.top_bar.agent_lanes_btn.click()

    def run_dialog(setup=None):
        orig = AddTerminalDialog.exec

        def fake_exec(dlg):
            resume_list_loaded(dlg)
            if setup is not None:
                setup(dlg)
            return QDialog.DialogCode.Accepted
        AddTerminalDialog.exec = fake_exec
        try:
            before = list(ws.agents)
            win._on_add_terminal_clicked(ws.id)
        finally:
            AddTerminalDialog.exec = orig
        return [a for a in ws.agents if a not in before]

    with _stub_starts():
        # --- Update lane while the agent works -------------------------------
        agent = run_dialog()[0]
        win.lane_ops.drain(60)
        # working BEFORE the base moves, so no automatic refresh (Phase 3
        # keeps idle lanes fresh by itself) moves the lane first
        agent.is_busy = lambda: True
        _push_to_base(tmp, work, "sub/b.txt", "landed\n")
        _git(work, "fetch", "-q", "origin")
        win.lane_service.poll()
        win.lane_service.drain(30)
        win.lane_ops.drain(30)
        card = win._pages[ws.id].card_for(agent.id)
        shown = []

        class RecordingMenu(QMenu):
            """Records the chip menu's actions instead of showing it."""
            def exec(self, *a, **k):
                shown.append([(act.text(), act.isEnabled())
                              for act in self.actions()])

        from app.widgets import terminal_card as tc_mod
        orig_menu = tc_mod.QMenu
        tc_mod.QMenu = RecordingMenu
        try:
            card._show_lane_menu()
        finally:
            tc_mod.QMenu = orig_menu
        update = [e for t, e in (shown[0] if shown else []) if "Update" in t]
        check("lane update: Update lane is disabled while the agent works",
              update == [False], shown)
        told = []
        real_notice = agent.notice
        agent.notice = lambda text: (told.append(text), real_notice(text))
        head = _git(agent.spec.lane["root"], "rev-parse", "HEAD")
        with _record_git() as g:
            win._on_lane_action(ws.id, agent.id, "refresh")
            win.lane_ops.drain(30)
        check("lane update: ...and the action refuses a working agent itself",
              g.unpolled() == [] and _git(agent.spec.lane["root"],
                                          "rev-parse", "HEAD") == head,
              g.calls)
        check("lane update: ...with a notice saying why",
              any("working" in t for t in told), told)
        agent.is_busy = lambda: False

        # --- a revive that recreates the branch tells the agent --------------
        sid = "eeeeeeee-0000-4000-8000-000000000005"
        lane = dict(agent.spec.lane)
        _write_transcript(lane["root"], sid, lane["branch"], "my old task")
        win._close_agent(ws.id, agent.id)
        win.lane_ops.drain(30)
        check("lane update: the clean lane and its branch are gone",
              not os.path.exists(lane["root"])
              and lane["branch"] not in _git(work, "branch", "--list"))
        revived = run_dialog(lambda d: d.resume_combo.setCurrentIndex(
            d.resume_combo.findData(sid)))[0]
        win.lane_ops.drain(60)
        win.lane_service.poll()
        win.lane_service.drain(30)
        notices = svc_mod.notices_path(ws, revived.spec.uid)
        keys = [k for k in _notice_keys(notices) if k.startswith("revive|")]
        check("lane update: a recreated branch puts one notice in the agent's "
              "notices", len(keys) == 1, _notice_keys(notices))
        rc, out = _run_hook({"hook_event_name": "UserPromptSubmit",
                             "prompt": "go", "cwd": lane["root"]},
                            _lane_hook_env(ws, revived))
        check("lane update: ...which the prompt hook hands the model",
              lane["branch"] in _context(out)
              and "recreated" in _context(out), out)
        for a in list(ws.agents):
            win._close_agent(ws.id, a.id)
        win.lane_ops.drain(60)
    for box in list(win._lane_boxes):
        box.close()
    win.close()
    win.deleteLater()
    app.processEvents()
    shutil.rmtree(tmp, ignore_errors=True)


def test_integrator_lane_not_a_peer():
    """The integrator's lane holds the submitted lanes' commits by design,
    so it is nobody's overlap peer: the lane it integrates gets no notice
    and no event-log row about it. Two ordinary lanes still do."""
    from PySide6.QtWidgets import QApplication
    from app import lane_service as svc_mod
    from app.lane_ops import LaneOps
    from app.lane_service import LaneService
    from app.process_worker import AgentKind, build_spec
    from app.workspace_manager import WorkspaceManager

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-integpeer-"))
    work = _make_repo(tmp)
    mgr = WorkspaceManager()
    ws = mgr.create_workspace("Repo", str(work))

    def laned(name, uid):
        lane = _lane_for(work, name, uid)
        spec = build_spec(AgentKind.CLAUDE, name, cwd=lane["root"], pty=True)
        spec.uid = uid
        spec.lane = lane
        return mgr.add_terminal(ws.id, spec, autostart=False)
    a = laned("Agent A", "aa" * 16)
    b = laned("Agent B", "bb" * 16)
    c = laned("Agent C", "cc" * 16)
    i = laned("Integrator", "ee" * 16)
    mgr.set_integrator(ws.id, i.id)
    ops = LaneOps()
    svc = LaneService(mgr, ops)
    events = []
    svc.overlapFound.connect(lambda *e: events.append(e))
    notices_a = svc_mod.notices_path(ws, a.spec.uid)

    def poll():
        svc.poll()
        svc.drain(30)

    try:
        svc.start()
        poll()                          # the first poll only seeds
        _commit(a.spec.lane["root"], "a.txt", "A's\n", "A's change")
        sha_a = _git(a.spec.lane["root"], "rev-parse", "HEAD")
        ri = i.spec.lane["root"]
        _git(ri, "switch", "-q", "-c", "integrate/agent-a-x", sha_a)
        _commit(ri, "VERSION", "1.1\n", "bump the version")
        # C took A's commit as it is (a merge of A's branch): the same work
        _git(c.spec.lane["root"], "merge", "-q", "--ff-only", sha_a)
        poll()
        check("integ-peer: a lane that holds another lane's commits as they "
              "are is not its overlap peer", not [
                  k for k in _notice_keys(notices_a) if c.spec.uid in k],
              _notice_keys(notices_a))
        # A goes on working after its submit: no longer related to the
        # integrator's branch by ancestry, so only the role keeps it quiet
        _commit(a.spec.lane["root"], "a.txt", "A's next\n", "A goes on")
        poll()
        check("integ-peer: the lane being integrated gets no notice about "
              "the integrator", not [k for k in _notice_keys(notices_a)
                                     if i.spec.uid in k],
              _notice_keys(notices_a))
        check("integ-peer: ...and no event-log row",
              not [e for e in events if i.spec.uid in (e[1],
                                                       e[2].get("peer_uid"))],
              events)
        idx = json.loads(Path(svc_mod.index_path(ws)).read_text("utf-8"))
        check("integ-peer: lanes.json does not list the integrator as an "
              "owner", all(o.get("uid") != i.spec.uid
                           for owners in idx.get("files", {}).values()
                           for o in owners), idx.get("files"))
        check("integ-peer: lanes.json gives each lane its role, for the "
              "Stop hook's nudge to commit",
              idx["lanes"][i.spec.uid].get("role") == "integrator"
              and idx["lanes"][a.spec.uid].get("role") == "",
              idx.get("lanes"))
        (Path(b.spec.lane["root"]) / "a.txt").write_text("B's draft\n")
        (Path(ri) / "NOTES").write_text("integrator's scratch\n")
        poll()
        from app import session_hook
        stop = {"hook_event_name": "Stop", "stop_hook_active": False,
                "last_assistant_message": "Done."}
        check("integ-peer: a dirty ordinary lane is nudged to commit at its "
              "turn end, off the index LaneService wrote",
              "1 uncommitted file (a.txt)" in session_hook.lane_stop_decision(
                  stop, _lane_hook_env(ws, b)))
        check("integ-peer: ...but a dirty integrator lane never is",
              session_hook.lane_stop_decision(stop, _lane_hook_env(ws, i))
              == "")
        check("integ-peer: two ordinary lanes on one file are still "
              "reported", [k for k in _notice_keys(notices_a)
                           if f"|{b.spec.uid}|" in k]
              and [e for e in events if b.spec.uid in (e[1],
                                                       e[2].get("peer_uid"))],
              (_notice_keys(notices_a), events))
    finally:
        svc.stop()
        for agent in mgr.all_agents():
            agent.dispose()
        svc.deleteLater()
        ops.deleteLater()
    shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------- lane scopes ---

def _hook_line(map_path: str, agent_id: str, sid: str, cwd: str,
               ts: float) -> None:
    """One SessionStart record, the way session_hook appends it."""
    with open(map_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"agent_id": agent_id, "session_id": sid,
                             "cwd": cwd, "source": "resume", "ts": ts})
                 + "\n")


def test_lane_scopes_model():
    """Lane scopes in the model, without a window: the workspace's lanes
    toggle (persisted as an additive key, OFF by default), awareness that
    follows the agent's own lane on every path that changes it, and the
    live-map guard that keeps an old SessionStart record from pinning its
    id back onto a new run (a plain restart had that gap too)."""
    from PySide6.QtWidgets import QApplication
    from app import session_hook
    from app.process_worker import AgentKind, build_spec
    from app.workspace_manager import WorkspaceManager

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-scopes-model-"))
    work = _make_repo(tmp)
    mgr = WorkspaceManager()
    ws = mgr.create_workspace("Repo", str(work))

    # --- the workspace toggle ---------------------------------------------
    check("scopes: a new workspace starts with its lanes toggle OFF",
          ws.lanes is False)
    dirty, toggled = [], []
    mgr.dirty.connect(lambda: dirty.append(1))
    mgr.workspaceLanesChanged.connect(lambda w, on: toggled.append((w, on)))
    mgr.set_workspace_lanes(ws.id, True)
    check("scopes: turning it on marks the session dirty and says so",
          ws.lanes is True and bool(dirty) and toggled == [(ws.id, True)],
          (dirty, toggled))
    dirty.clear()
    toggled.clear()
    mgr.set_workspace_lanes(ws.id, True)
    check("scopes: setting the same value again is no change",
          not dirty and not toggled)
    data = mgr.to_session_dict()
    check("scopes: the toggle is saved on the workspace record",
          data["workspaces"][0].get("lanes") is True, data["workspaces"][0])
    again = WorkspaceManager()
    again.load_session_dict(json.loads(json.dumps(data)))
    check("scopes: ...and survives a save and load",
          again.workspaces[0].lanes is True)
    old = json.loads(json.dumps(data))
    del old["workspaces"][0]["lanes"]
    older = WorkspaceManager()
    older.load_session_dict(old)
    check("scopes: a record without the key (an older build) loads OFF",
          older.workspaces[0].lanes is False)
    odd = json.loads(json.dumps(data))
    odd["workspaces"][0]["lanes"] = "yes"
    oddm = WorkspaceManager()
    oddm.load_session_dict(odd)
    check("scopes: only a real true turns it on",
          oddm.workspaces[0].lanes is False)

    # --- awareness follows the agent's own lane ---------------------------
    def skims(agent):
        p = agent.spec.system_prompt
        return ws.board.roster_path in p and "lane notice" in p

    def reads_board(agent):
        p = agent.spec.system_prompt
        return "BEFORE starting substantial work" in p and "roster.md" not in p

    plain = mgr.add_terminal(ws.id, build_spec(
        AgentKind.CLAUDE, "Plain", cwd=str(work), pty=True), autostart=False)
    check("scopes: an agent without a lane reads the board",
          reads_board(plain))
    lane = _lane_for(work, "Plain", plain.spec.uid)
    mgr.set_agent_lane(ws.id, plain.id, lane, lane["root"])
    check("scopes: set_agent_lane makes it skim the roster, with no switch "
          "anywhere", skims(plain))
    mgr.set_integrator(ws.id, plain.id)
    check("scopes: set_integrator gives it the integrator prompt, still "
          "skimming", "INTEGRATOR" in plain.spec.system_prompt
          and skims(plain))
    mgr.set_integrator(ws.id, "")
    check("scopes: ...and stepping down takes that back",
          "INTEGRATOR" not in plain.spec.system_prompt and skims(plain))
    saved = json.loads(json.dumps(mgr.to_session_dict()))
    mgr.clear_agent_lane(ws.id, plain.id)
    check("scopes: clear_agent_lane sends it back to the board",
          reads_board(plain))
    laned_load = WorkspaceManager()
    laned_load.load_session_dict(saved)
    back = laned_load.workspaces[0].agents[0]
    check("scopes: a load with a laned agent skims the roster",
          bool(back.spec.lane) and skims(back))
    plain_load = WorkspaceManager()
    plain_load.load_session_dict(json.loads(json.dumps(
        mgr.to_session_dict())))
    unlaned = plain_load.workspaces[0].agents[0]
    check("scopes: a load without one reads the board",
          not unlaned.spec.lane and reads_board(unlaned))

    # --- the live-map guard -----------------------------------------------
    map_path = str(tmp / "live_sessions.jsonl")
    mgr.session_map_path = map_path
    session_hook.reset_map(map_path)
    live = mgr.add_terminal(ws.id, build_spec(
        AgentKind.CLAUDE, "Live", cwd=str(work), pty=True), autostart=False)
    real_worker = live.worker
    live.worker = type("W", (), {"is_running": lambda s: True,
                                 "dispose": lambda s: None})()
    first = "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa"
    second = "bbbbbbbb-2222-4222-8222-bbbbbbbbbbbb"
    third = "cccccccc-3333-4333-8333-cccccccccccc"
    fourth = "dddddddd-4444-4444-8444-dddddddddddd"
    try:
        live.spec.session_id = first
        live._session_started = 1000.0
        _hook_line(map_path, live.id, first, str(work), 1001.0)
        # a plain restart: a new id and a new start, the old record remains
        live.spec.session_id = second
        live._session_started = 2000.0
        changed = mgr.sync_live_sessions()
        check("scopes: a record written before this run started never "
              "re-pins its id (a plain restart had this gap)",
              live.spec.session_id == second
              and not [c for c in changed if c[0] == live.id], changed)
        _hook_line(map_path, live.id, first, str(tmp / "elsewhere"), 3000.0)
        changed = mgr.sync_live_sessions()
        check("scopes: a record from another folder never re-pins either",
              live.spec.session_id == second, changed)
        _hook_line(map_path, live.id, third, str(work), 3001.0)
        mgr.sync_live_sessions()
        check("scopes: this run's record in this folder still pins (an "
              "in-TUI /resume)", live.spec.session_id == third)
        _hook_line(map_path, live.id, fourth,
                   str(work).replace("\\", "/").upper(), 3002.0)
        mgr.sync_live_sessions()
        check("scopes: ...the folder match ignores case and slash style",
              live.spec.session_id == fourth)
    finally:
        live.worker = real_worker
    for m in (mgr, again, older, oddm, laned_load, plain_load):
        for w in list(m.workspaces):
            m.remove_workspace(w.id)
    app.processEvents()
    _drop_lane_folder(lane["root"])
    shutil.rmtree(tmp, ignore_errors=True)


@outside_git()
def test_lane_scopes_window():
    """Lane scopes through the real window, stubbed workers: the header
    toggle (hidden outside git, persisted, forced on and locked by the
    Options switch), the dialog's starting tick from it, one agent opting in
    alone in an OFF workspace and getting the whole lane machinery, and the
    lane service's lifetime following the lanes, with no git at all for a
    workspace that has none. The "What are lanes?" explainer opens from the
    header and the dialog, and a second lane gets a one-time hint."""
    from PySide6.QtWidgets import QApplication, QDialog, QMessageBox
    from app import lanes, session_hook
    from app import lane_service as svc_mod
    from app.session_store import SessionStore
    from app.widgets.main_window import AddTerminalDialog
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-scopes-win-"))
    work = _make_repo(tmp)
    other = _make_repo(tmp, "other")
    plain_dir = tmp / "plain"
    plain_dir.mkdir()
    store = SessionStore(path=tmp / "session.json")
    win = create_main_window(store)
    win._save_timer.stop()
    check("scopes window: no lane service at startup without a lane",
          not win.lane_service.is_running())
    ws_a = win.manager.create_workspace("A", str(work))
    ws_b = win.manager.create_workspace("B", str(other))
    ws_p = win.manager.create_workspace("Plain", str(plain_dir))
    ws_n = win.manager.create_workspace("Nested", str(work / "sub"))
    page_a, page_b, page_p = (win._pages[w.id] for w in (ws_a, ws_b, ws_p))
    seen = []

    def run_dialog(ws, setup=None, accept=True):
        orig = AddTerminalDialog.exec

        def fake_exec(dlg):
            resume_list_loaded(dlg)
            seen.append(dlg)
            if setup is not None:
                setup(dlg)
            return (QDialog.DialogCode.Accepted if accept
                    else QDialog.DialogCode.Rejected)
        AddTerminalDialog.exec = fake_exec
        try:
            before = list(ws.agents)
            win._on_add_terminal_clicked(ws.id)
        finally:
            AddTerminalDialog.exec = orig
        app.processEvents()
        return [a for a in ws.agents if a not in before]

    # --- the header toggle -------------------------------------------------
    check("scopes window: a folder outside git shows no lanes toggle",
          page_p.lanes_box.isHidden())
    check("scopes window: a git workspace shows it, OFF and enabled",
          not page_a.lanes_box.isHidden()
          and not page_a.lanes_switch.isChecked()
          and page_a.lanes_switch.isEnabled())
    page_a.lanes_switch.click()
    check("scopes window: clicking it turns the workspace's lanes on",
          ws_a.lanes is True and win.lane_default(ws_a)
          and not win.lane_default(ws_b))
    saved = {w["id"]: w for w in win.manager.to_session_dict()["workspaces"]}
    check("scopes window: ...persisted on that workspace only",
          saved[ws_a.id]["lanes"] is True and saved[ws_b.id]["lanes"] is False)
    check("scopes window: ...and it starts nothing",
          not win.lane_service.is_running() and not ws_a.agents)
    win.top_bar.agent_lanes_btn.click()
    check("scopes window: Options ON turns every workspace's default on",
          all(win.lane_default(w) for w in (ws_a, ws_b, ws_p, ws_n)))
    check("scopes window: ...and shows every header toggle on and locked",
          all(p.lanes_switch.isChecked() and not p.lanes_switch.isEnabled()
              for p in (page_a, page_b)))
    page_b.lanes_switch.click()           # a click that slips through
    check("scopes window: a locked toggle changes nothing",
          ws_b.lanes is False and page_b.lanes_switch.isChecked())
    win.top_bar.agent_lanes_btn.click()
    check("scopes window: Options OFF gives each workspace its own value "
          "back", page_a.lanes_switch.isChecked()
          and not page_b.lanes_switch.isChecked()
          and page_b.lanes_switch.isEnabled()
          and win.lane_default(ws_a) and not win.lane_default(ws_b))
    win.manager.set_workspace_path(ws_p.id, str(other / "sub"))
    check("scopes window: moving a workspace into git shows its toggle",
          not page_p.lanes_box.isHidden())

    # --- "What are lanes?" -------------------------------------------------
    def explainers(owner):
        return [b for b in owner.findChildren(QMessageBox, "LanesExplainer")
                if b.isVisible()]
    page_a.lanes_help_btn.click()
    shown = explainers(win)
    check("scopes window: the header's ? opens the lanes explainer",
          len(shown) == 1 and shown[0].text().strip()
          and "\u2014" not in shown[0].text() + shown[0].windowTitle(),
          [b.windowTitle() for b in shown])
    for b in shown:
        b.close()
    app.processEvents()

    # --- the dialog's starting tick ------------------------------------------
    run_dialog(ws_b, accept=False)
    check("scopes window: an OFF workspace offers the box, unticked",
          seen[-1].lane_check is not None
          and not seen[-1].lane_check.isChecked())
    dlg = seen[-1]
    dlg.lanes_help.linkActivated.emit("lanes")
    shown = explainers(dlg)
    check("scopes window: the dialog's What are lanes? opens it too",
          dlg.lanes_help is not None and len(shown) == 1)
    for b in shown:
        b.close()
    app.processEvents()
    run_dialog(ws_a, accept=False)
    check("scopes window: an ON workspace starts it ticked",
          seen[-1].lane_check.isChecked() and seen[-1].wants_lane())
    win.manager.set_workspace_lanes(ws_n.id, True)
    run_dialog(ws_n, accept=False)
    check("scopes window: a workspace nested in a bigger repo stays "
          "unticked even when ON", not seen[-1].lane_check.isChecked())

    with _stub_starts():
        with _record_git() as g:
            plain_b = run_dialog(ws_b)[0]
        check("scopes window: an unticked agent gets no lane and no git runs",
              not plain_b.spec.lane and g.calls == []
              and not win.lane_service.is_running(), g.calls)

        # --- ws_a ON: its new agent gets a lane, the service starts ---------
        laned_a = run_dialog(ws_a)[0]
        win.lane_ops.drain(60)
        app.processEvents()
        check("scopes window: the ON workspace's new agent gets a lane",
              bool(laned_a.spec.lane))
        check("scopes window: the first lane starts the lane service",
              win.lane_service.is_running())

        # --- ws_b OFF: one agent opts in alone ---------------------------------
        def tick(d):
            d.lane_check.setChecked(True)
        solo = run_dialog(ws_b, tick)[0]
        win.lane_ops.drain(60)
        app.processEvents()
        check("scopes window: one agent opts in alone in an OFF workspace",
              bool(solo.spec.lane))
        check("scopes window: ...and that turns the workspace's toggle on",
              ws_b.lanes and page_b.lanes_switch.isChecked())
        check("scopes window: ...its lane hooks are armed",
              solo.spec.env.get(session_hook.LANE_UID_ENV) == solo.spec.uid
              and solo.spec.settings_path == win._lane_settings_path)
        check("scopes window: ...it skims the roster",
              "roster.md" in solo.spec.system_prompt)
        win.lane_service.poll()
        win.lane_service.drain(30)
        card = page_b.card_for(solo.id)
        check("scopes window: ...its card shows the lane chip",
              card.lane_mark.isVisibleTo(card)
              and solo.spec.lane["branch"] in card.lane_mark.toolTip())
        info = win._integration_info(solo)
        check("scopes window: ...and offers Make integrator",
              info.get("role", ("",))[0] == "Make integrator"
              and info["role"][1], info)
        check("scopes window: ...lanes.json is live for its workspace",
              json.loads(Path(svc_mod.index_path(ws_b)).read_text(
                  encoding="utf-8")).get("enabled") is True)
        info_p = win._integration_info(plain_b)
        check("scopes window: an unlaned agent next to it is offered Make "
              "integrator through its own lane", bool(info_p.get("role"))
              and info_p["role"][1]
              and "own lane" in info_p["role"][2], info_p)
        # once the workspace has an integrator, another agent is offered to
        # take over from it, by name
        win.manager.set_integrator(ws_b.id, solo.id)
        app.processEvents()
        check("scopes window: the integrator is offered Remove role",
              win._integration_info(solo).get("role", ("",))[0]
              == "Remove role (integrator)")
        info_p = win._integration_info(plain_b)
        check("scopes window: ...and another agent only to replace it",
              info_p["role"][0] == "Replace integrator…"
              and solo.spec.name in info_p["role"][2], info_p)
        win.manager.set_integrator(ws_b.id, "")
        app.processEvents()

        # --- a second lane without an integrator: one hint, once -------------
        from app.terminal_agent import TerminalAgent
        told = []
        real_notice = TerminalAgent.notice

        def recording_notice(agent, text):
            told.append((agent.spec.name, text))
            real_notice(agent, text)
        TerminalAgent.notice = recording_notice
        try:
            duo = run_dialog(ws_b, lambda d: (tick(d), d.count_plus.click()))
            win.lane_ops.drain(60)
            app.processEvents()
        finally:
            TerminalAgent.notice = real_notice
        hints = [n for n, t in told if "Two lanes in this workspace" in t]
        check("scopes window: a workspace's second lane with no integrator "
              "gets a one-line hint, once", len(duo) == 2
              and all(a.spec.lane for a in duo) and len(hints) == 1, told)
        for a in duo:
            win._close_agent(ws_b.id, a.id)
        win.lane_ops.drain(60)
        app.processEvents()

        # --- A's last lane closes, B keeps one: the service runs on --------
        win._close_agent(ws_a.id, laned_a.id)
        win.lane_ops.drain(60)
        app.processEvents()
        check("scopes window: the service keeps running while another "
              "workspace has a lane", win.lane_service.is_running())
        calls = []
        orig_runner = lanes.RUNNER

        def runner(args, cwd, timeout):
            calls.append(str(cwd))
            return orig_runner(args, cwd, timeout)
        lanes.RUNNER = runner
        try:
            win.lane_service.poll()
            win.lane_service.drain(30)
            win.lane_service.fetch()
            win.lane_ops.drain(60)
        finally:
            lanes.RUNNER = orig_runner
        mine = os.path.normcase(str(work))
        check("scopes window: a workspace with no laned agent runs no lane "
              "git", bool(calls) and not [c for c in calls
                                          if os.path.normcase(c)
                                          .startswith(mine)], calls)

        # --- the last laned card closes: the service stops ---------------------
        win._close_agent(ws_b.id, solo.id)
        win.lane_ops.drain(60)
        app.processEvents()
        check("scopes window: the last laned card's close stops the service",
              not win.lane_service.is_running())
        check("scopes window: ...and lanes.json says disabled",
              json.loads(Path(svc_mod.index_path(ws_b)).read_text(
                  encoding="utf-8")).get("enabled") is False)
        for w in (ws_a, ws_b, ws_p, ws_n):
            for agent in list(w.agents):
                win._close_agent(w.id, agent.id)
        win.lane_ops.drain(60)
    for box in list(win._lane_boxes):
        box.close()
    win._save_timer.stop()
    win.close()
    win.deleteLater()
    app.processEvents()
    check("scopes window: the real .venv survived",
          (work / ".venv" / "marker.txt").read_text() == "real venv"
          and (other / ".venv" / "marker.txt").read_text() == "real venv")
    shutil.rmtree(tmp, ignore_errors=True)


def test_restart_in_own_lane():
    """Restart in own lane, through the real window with a stubbed worker:
    offered only where the lane default is on, refused while the agent
    works, waits for the user or is already moving; holds the start before
    it stops the agent; changes nothing until the worker has ended; the
    save written once the lane is recorded has no session id and the
    lane's folder; the agent keeps its name, uid and card and starts a
    fresh conversation in its new lane; New Agent offers the old
    conversation again; a failed create leaves it in the workspace
    folder."""
    from PySide6.QtWidgets import QApplication, QDialog
    from app import event_log as el
    from app import lanes
    from app.process_worker import WorkerState
    from app.session_store import SessionStore
    from app.terminal_agent import AgentStatus
    from app.widgets.main_window import AddTerminalDialog
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-adopt-"))
    work = _make_repo(tmp)
    lanes_dir = tmp / "proj.lanes"
    store = SessionStore(path=tmp / "session.json")
    win = create_main_window(store)
    win._save_timer.stop()
    ws = win.manager.create_workspace("Repo", str(work))
    win.manager.set_active(ws.id)
    page = win._pages[ws.id]

    def run_dialog(setup=None, accept=True):
        orig = AddTerminalDialog.exec

        def fake_exec(dlg):
            resume_list_loaded(dlg)
            if setup is not None:
                setup(dlg)
            return (QDialog.DialogCode.Accepted if accept
                    else QDialog.DialogCode.Rejected)
        AddTerminalDialog.exec = fake_exec
        try:
            before = list(ws.agents)
            win._on_add_terminal_clicked(ws.id)
        finally:
            AddTerminalDialog.exec = orig
        app.processEvents()
        return [a for a in ws.agents if a not in before]

    def menu_labels(card):
        # the card's actions live in the header's hover tray: open it the way
        # a hover does and read what it offers, by each glyph's tooltip
        tools = card.header_tools
        tools._set_open(True)
        try:
            return [(b.toolTip().split("\n")[0], b.isEnabled())
                    for b in tools._buttons if not b.isHidden()]
        finally:
            tools._set_open(False)

    win._confirm_adopt = lambda _agent: True
    with _stub_starts() as starts:
        agent = run_dialog()[0]
        name, uid = agent.spec.name, agent.spec.uid
        card = page.card_for(agent.id)
        check("adopt: an unlaned agent", not agent.spec.lane)
        check("adopt: not offered while the workspace's lane default is off",
              "adopt" not in win._integration_info(agent)
              and not [t for t, _ in menu_labels(card)
                       if t.startswith("Restart in own lane")])
        win.manager.set_workspace_lanes(ws.id, True)
        offered = [(t, e) for t, e in menu_labels(card)
                   if t.startswith("Restart in own lane")]
        check("adopt: the workspace toggle ON offers it in the card tray",
              offered == [("Restart in own lane (new conversation)", True)],
              offered)
        tip = win._integration_info(agent)["adopt"][2]
        check("adopt: its tooltip says the old conversation stays and names "
              "the main-folder blind spot",
              "New Agent can resume it" in tip and "invisible" in tip, tip)
        for what, attr in (("works", "is_busy"),
                           ("waits for the user", "is_waiting")):
            setattr(agent, attr, lambda: True)
            state = win._integration_info(agent)["adopt"]
            boxes = len(win._lane_boxes)
            win._on_lane_action(ws.id, agent.id, "adopt")
            check(f"adopt: refused while the agent {what}",
                  state[1] is False and not agent.spec.lane
                  and not agent.start_hold()
                  and len(win._lane_boxes) == boxes + 1, state)
            delattr(agent, attr)
        win._lane_pending.add(uid)
        state = win._integration_info(agent)["adopt"]
        check("adopt: refused while a lane operation is pending",
              state[1] is False and "already" in state[2], state)
        win._lane_pending.discard(uid)
        for box in list(win._lane_boxes):
            box.close()

        # --- a running agent on a main-folder conversation ---------------------
        old_sid = "eeeeeeee-5555-4555-8555-eeeeeeeeeeee"
        agent.spec.session_id = old_sid
        _write_transcript(str(work), old_sid, "main", "the main-folder chat")
        worker = agent.worker
        worker._set_state(WorkerState.RUNNING)
        check("adopt: the agent runs", agent.is_running()
              and agent.status is AgentStatus.RUNNING)
        pick = {}
        run_dialog(lambda d: pick.update(before=d.resume_combo.findData(
            old_sid)), accept=False)
        check("adopt: while it runs, New Agent does not offer its "
              "conversation", pick.get("before") == -1, pick)

        stops = []

        def fake_stop(grace_ms=1200):
            stops.append(agent.start_hold())
            worker._set_state(WorkerState.STOPPING)
        worker.stop = fake_stop
        snaps = []
        orig_set = win.manager.set_agent_lane

        def spy(ws_id, agent_id, lane, cwd=""):
            ok = orig_set(ws_id, agent_id, lane, cwd)
            for w in win.manager.to_session_dict()["workspaces"]:
                snaps.extend(t for t in w["terminals"] if t.get("uid") == uid)
            return ok
        win.manager.set_agent_lane = spy
        starts.calls.clear()
        try:
            win._on_lane_action(ws.id, agent.id, "adopt")
            check("adopt: the start is held before the agent is stopped",
                  len(stops) == 1 and bool(stops[0]), stops)
            app.processEvents()
            win.lane_ops.drain(5)
            check("adopt: nothing changes while the worker is still "
                  "stopping", not agent.spec.lane
                  and agent.spec.session_id == old_sid and not snaps
                  and "LANE-ADOPT" not in _log(store)
                  and not lanes_dir.exists() and starts.calls == [])
            state = win._integration_info(agent)["adopt"]
            check("adopt: ...and it can't be asked for twice meanwhile",
                  state[1] is False, state)
            # the worker ends
            worker._set_state(WorkerState.DEAD)
            worker.finished.emit(0, False)
        finally:
            win.manager.set_agent_lane = orig_set
        check("adopt: once the worker has ended the lane is recorded",
              bool(agent.spec.lane) and len(snaps) == 1, snaps)
        rec = snaps[0] if snaps else {}
        check("adopt: the save written as the lane is recorded has no "
              "session id and the lane's folder",
              rec.get("session_id") == ""
              and lanes_same(rec.get("cwd", ""), agent.spec.lane["root"])
              and rec.get("lane", {}).get("root") == agent.spec.lane["root"],
              rec)
        check("adopt: LANE-ADOPT is audited with the conversation it left",
              f"LANE-ADOPT agent={name!r}" in _log(store)
              and old_sid in _log(store))
        check("adopt: nothing starts before the lane exists",
              starts.calls == [] and bool(agent.start_hold()))
        win.lane_ops.drain(60)
        app.processEvents()
        root = agent.spec.lane["root"]
        args = starts.calls[0][2] if starts.calls else []
        check("adopt: the lane exists and the agent starts once, in it",
              os.path.isdir(root) and starts.cwds(name) == [root],
              starts.calls)
        check("adopt: ...as a fresh conversation, never a resume",
              "--resume" not in args and "--continue" not in args
              and agent.spec.session_id not in ("", old_sid), args)
        check("adopt: it keeps its name, uid and card",
              agent.spec.name == name and agent.spec.uid == uid
              and page.card_for(agent.id) is card and agent in ws.agents)
        check("adopt: the lane create is audited as an adopt",
              "LANE-CREATE" in _log(store) and "adopt=1" in _log(store))
        rows = [r for r in win.event_hub.records if r["kind"] == el.LANE]
        check("adopt: the event log says it restarted in its own lane",
              any("restarted in its own lane" in r["text"] for r in rows),
              rows)
        check("adopt: the lane machinery runs for it",
              win.lane_service.is_running()
              and agent.spec.settings_path == win._lane_settings_path)
        check("adopt: the menu no longer offers it",
              "adopt" not in win._integration_info(agent))
        worker._set_state(WorkerState.RUNNING)     # the new child runs
        pick = {}
        run_dialog(lambda d: pick.update(after=d.resume_combo.findData(
            old_sid)), accept=False)
        check("adopt: New Agent now offers the old conversation, to resume "
              "in the workspace folder", pick.get("after", -1) >= 0, pick)
        worker._set_state(WorkerState.DEAD)

        # --- a failed create leaves it in the workspace folder ----------------
        other = run_dialog(lambda d: d.lane_check.setChecked(False))[0]
        check("adopt: a second, unlaned agent", not other.spec.lane)
        plan = lanes.plan_lane(str(work), str(work), other.spec.name,
                               other.spec.uid)
        Path(plan.root).mkdir(parents=True)
        (Path(plan.root) / "mine.txt").write_text("not yours")
        told = []
        real_notice = other.notice
        other.notice = lambda text: (told.append(text), real_notice(text))
        starts.calls.clear()
        win._on_lane_action(ws.id, other.id, "adopt")
        win.lane_ops.drain(30)
        app.processEvents()
        check("adopt: a failed create leaves the agent in the workspace "
              "folder", not other.spec.lane
              and lanes_same(other.spec.cwd, str(work)))
        o_args = starts.calls[0][2] if starts.calls else []
        check("adopt: ...and starts it there, fresh",
              starts.cwds(other.spec.name) == [str(work)]
              and "--resume" not in o_args, starts.calls)
        check("adopt: ...with a notice saying why",
              any("no lane" in t for t in told), told)
        check("adopt: ...audited as a failed adopt",
              "LANE-FAIL exists adopt" in _log(store), _log(store)[-400:])
        check("adopt: ...leaving the folder in the way untouched",
              (Path(plan.root) / "mine.txt").read_text() == "not yours")
        for a in list(ws.agents):
            win._close_agent(ws.id, a.id)
        win.lane_ops.drain(60)
    for box in list(win._lane_boxes):
        box.close()
    win._save_timer.stop()
    win.close()
    win.deleteLater()
    app.processEvents()
    check("adopt: the real .venv survived",
          (work / ".venv" / "marker.txt").read_text() == "real venv")
    shutil.rmtree(tmp, ignore_errors=True)


def test_make_integrator_without_lane():
    """A laned agent added in a workspace whose Lanes toggle is off turns
    the toggle on. Make integrator on an agent without a lane, once the
    workspace has a lane (even with the toggle switched off again), asks,
    restarts it in its own lane and gives it the role before the lane's
    first start; Cancel, a busy agent or a role taken meanwhile leave the
    role where it was."""
    from PySide6.QtWidgets import QApplication, QDialog
    from app import lanes
    from app.process_worker import WorkerState
    from app.session_store import SessionStore
    from app.widgets.main_window import AddTerminalDialog
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-adopt-int-"))
    work = _make_repo(tmp)
    store = SessionStore(path=tmp / "session.json")
    win = create_main_window(store)
    win._save_timer.stop()
    ws = win.manager.create_workspace("Repo", str(work))
    win.manager.set_active(ws.id)
    page = win._pages[ws.id]

    def run_dialog(setup=None):
        orig = AddTerminalDialog.exec

        def fake_exec(dlg):
            resume_list_loaded(dlg)
            if setup is not None:
                setup(dlg)
            return QDialog.DialogCode.Accepted
        AddTerminalDialog.exec = fake_exec
        try:
            before = list(ws.agents)
            win._on_add_terminal_clicked(ws.id)
        finally:
            AddTerminalDialog.exec = orig
        app.processEvents()
        return [a for a in ws.agents if a not in before]

    asked = []

    def confirm(answer):
        win._confirm_integrator_adopt = (
            lambda agent: (asked.append(agent.spec.name), answer)[1])

    with _stub_starts() as starts:
        plain = run_dialog()[0]
        check("integrator adopt: lanes off, an unlaned agent",
              not plain.spec.lane and not ws.lanes)
        check("integrator adopt: no lane in the workspace, no role offered",
              "role" not in win._integration_info(plain))
        laned = run_dialog(lambda d: d.lane_check.setChecked(True))[0]
        win.lane_ops.drain(60)
        app.processEvents()
        check("integrator adopt: a laned agent added with the toggle off "
              "turns it on", bool(laned.spec.lane) and ws.lanes
              and page.lanes_switch.isChecked())
        saved = {w["id"]: w for w in
                 win.manager.to_session_dict()["workspaces"]}[ws.id]
        check("integrator adopt: ...and the save carries it",
              saved.get("lanes") is True, saved.get("lanes"))
        win.manager.set_workspace_lanes(ws.id, False)
        info = win._integration_info(plain)
        check("integrator adopt: with a lane in the workspace (toggle off "
              "again) the unlaned agent is offered Make integrator",
              info.get("role", ("",))[0] == "Make integrator"
              and info["role"][1] and "own lane" in info["role"][2], info)

        # Cancel: nothing changes
        confirm(False)
        win._on_lane_action(ws.id, plain.id, "integrator")
        check("integrator adopt: it asks first, and Cancel changes nothing",
              asked == [plain.spec.name] and not plain.spec.lane
              and win.manager.integrator(ws.id) is None
              and not plain.start_hold()
              and not win._integrator_after_adopt)

        # busy: refused, nothing pending
        plain.is_busy = lambda: True
        info = win._integration_info(plain)
        boxes = len(win._lane_boxes)
        confirm(True)
        win._on_lane_action(ws.id, plain.id, "integrator")
        check("integrator adopt: refused while the agent works",
              not info["role"][1] and not plain.spec.lane
              and len(win._lane_boxes) == boxes + 1
              and not win._integrator_after_adopt, info)
        del plain.is_busy
        for box in list(win._lane_boxes):
            box.close()

        # a running agent: the role waits for the lane, then lands before
        # the lane's first start
        worker = plain.worker
        worker._set_state(WorkerState.RUNNING)
        worker.stop = lambda grace_ms=1200: worker._set_state(
            WorkerState.STOPPING)
        starts.calls.clear()
        asked.clear()
        win._on_lane_action(ws.id, plain.id, "integrator")
        check("integrator adopt: OK holds the start and waits for the "
              "worker", asked == [plain.spec.name] and not plain.spec.lane
              and bool(plain.start_hold())
              and plain.spec.uid in win._integrator_after_adopt)
        check("integrator adopt: ...and not the integrator yet",
              win.manager.integrator(ws.id) is None)
        worker._set_state(WorkerState.DEAD)
        worker.finished.emit(0, False)
        check("integrator adopt: once it stops, it has a lane and the role "
              "before anything starts", bool(plain.spec.lane)
              and win.manager.is_integrator(plain) and starts.calls == []
              and not win._integrator_after_adopt)
        check("integrator adopt: ...its prompt says integrator",
              "INTEGRATOR" in plain.spec.system_prompt)
        check("integrator adopt: ...audited",
              f"INTEGRATOR ws={ws.id} agent={plain.spec.name!r}"
              in _log(store))
        check("integrator adopt: the toggle waits for the worktree",
              not ws.lanes)
        win.lane_ops.drain(60)
        app.processEvents()
        check("integrator adopt: ...and is on once the lane exists",
              ws.lanes)
        root = plain.spec.lane["root"]
        check("integrator adopt: the lane exists and the integrator starts "
              "once, in it", os.path.isdir(root)
              and starts.cwds(plain.spec.name) == [root], starts.calls)
        check("integrator adopt: the tray now offers Remove role",
              win._integration_info(plain).get("role", ("",))[0]
              == "Remove role (integrator)")

        # someone else became integrator while this one stopped
        third = run_dialog(lambda d: d.lane_check.setChecked(False))[0]
        win.manager.set_integrator(ws.id, "")
        w3 = third.worker
        w3._set_state(WorkerState.RUNNING)
        w3.stop = lambda grace_ms=1200: w3._set_state(WorkerState.STOPPING)
        win._on_lane_action(ws.id, third.id, "integrator")
        win.manager.set_integrator(ws.id, laned.id)
        w3._set_state(WorkerState.DEAD)
        w3.finished.emit(0, False)
        check("integrator adopt: a role taken meanwhile is not moved",
              bool(third.spec.lane) and win.manager.is_integrator(laned)
              and not win.manager.is_integrator(third))
        win.lane_ops.drain(60)
        app.processEvents()

        # the role went to another agent while the confirm box was open:
        # this one is not stopped or moved for a role it can't get
        fourth = run_dialog(lambda d: d.lane_check.setChecked(False))[0]
        win.manager.set_integrator(ws.id, "")
        w4 = fourth.worker
        w4._set_state(WorkerState.RUNNING)
        stopped = []
        w4.stop = lambda grace_ms=1200: stopped.append(1)
        boxes = len(win._lane_boxes)
        win._confirm_integrator_adopt = lambda agent: (
            win.manager.set_integrator(ws.id, laned.id), True)[1]
        win._on_lane_action(ws.id, fourth.id, "integrator")
        check("integrator adopt: a role taken while the box was open stops "
              "nothing", not stopped and not fourth.spec.lane
              and not fourth.start_hold()
              and not win._integrator_after_adopt
              and win.manager.is_integrator(laned)
              and len(win._lane_boxes) == boxes + 1)
        for box in list(win._lane_boxes):
            box.close()

        # the worktree can't be made: the role and the toggle go back
        win.manager.set_integrator(ws.id, "")
        win.manager.set_workspace_lanes(ws.id, False)
        w4.stop = lambda grace_ms=1200: w4._set_state(WorkerState.STOPPING)
        told = []
        real_notice = fourth.notice
        fourth.notice = lambda text: (told.append(text), real_notice(text))
        confirm(True)
        real_create = lanes.create_lane

        def failing_create(*_a, **_k):
            raise lanes.LaneError("git", "worktree add failed")
        lanes.create_lane = failing_create
        try:
            win._on_lane_action(ws.id, fourth.id, "integrator")
            w4._set_state(WorkerState.DEAD)
            w4.finished.emit(0, False)
            check("integrator adopt: the role lands before the create",
                  win.manager.is_integrator(fourth))
            win.lane_ops.drain(60)
            app.processEvents()
        finally:
            lanes.create_lane = real_create
        check("integrator adopt: a failed create takes the role away",
              not fourth.spec.lane and win.manager.integrator(ws.id) is None
              and not win.manager.is_integrator(fourth))
        check("integrator adopt: ...the card says so",
              any("not the integrator" in t for t in told), told)
        check("integrator adopt: ...audited",
              f"INTEGRATOR ws={ws.id} none (was {fourth.spec.name!r}, its "
              f"lane failed)" in _log(store))
        check("integrator adopt: ...and the toggle stays off",
              not ws.lanes and not page.lanes_switch.isChecked())
        for a in list(ws.agents):
            win._close_agent(ws.id, a.id)
        win.lane_ops.drain(60)
    for box in list(win._lane_boxes):
        box.close()
    win._save_timer.stop()
    win.close()
    win.deleteLater()
    app.processEvents()
    check("integrator adopt: the real .venv survived",
          (work / ".venv" / "marker.txt").read_text() == "real venv")
    shutil.rmtree(tmp, ignore_errors=True)


def test_restored_laned_agent_without_pin_starts_fresh():
    """A laned agent saved with no session id (moved into its lane and
    closed before its first start there) comes back as a fresh start, not
    `--continue`. A laned agent with a pin still resumes it by id."""
    from PySide6.QtWidgets import QApplication
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from app.workspace_manager import WorkspaceManager
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-adopt-restore-"))
    work = _make_repo(tmp)
    mgr = WorkspaceManager()
    ws = mgr.create_workspace("Repo", str(work))
    made = []
    for name, uid, sid in (
            ("Moved", "7a" * 16, ""),
            ("Pinned", "7b" * 16, "ffffffff-6666-4666-8666-ffffffffffff")):
        lane = _lane_for(work, name, uid)
        spec = build_spec(AgentKind.CLAUDE, name, cwd=lane["root"], pty=True)
        spec.uid, spec.lane, spec.session_id = uid, lane, sid
        mgr.add_terminal(ws.id, spec, autostart=False)
        made.append(lane)
    data = mgr.to_session_dict()
    for w in list(mgr.workspaces):
        mgr.remove_workspace(w.id)
    path = tmp / "session.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    with _stub_starts():
        win = create_main_window(SessionStore(path=path))
        win._save_timer.stop()
        got = {a.spec.name: a for a in win.manager.all_agents()}
        moved, pinned = got.get("Moved"), got.get("Pinned")
        check("adopt-restore: a laned agent without a pin does not resume",
              moved is not None and not moved.spec.resume
              and "--continue" not in moved.spec.effective_args(),
              moved.spec.effective_args() if moved else None)
        check("adopt-restore: a laned agent with a pin still resumes it by id",
              pinned is not None and pinned.spec.resume
              and "--resume" in pinned.spec.effective_args())
        # the restored lanes started the lane service: let its git finish
        # before the folders go
        win.lane_service.drain(30)
        win.lane_ops.drain(30)
        win.close()
        win.deleteLater()
        app.processEvents()
    for lane in made:
        _drop_lane_folder(lane["root"])
    shutil.rmtree(tmp, ignore_errors=True)


def test_lanes_landed_as_other_commits():
    """A lane whose work reached the base as OTHER commits (the integrator
    cherry-picked it into a batch, or a rebase or squash merge) is removed
    on close. Ancestry alone kept such a lane with "1 unmerged commit"
    forever. A lane holding any change the base lacks is still kept, a
    merge commit's own content included."""
    from app import lanes
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-lanes-landed-"))
    work = _make_repo(tmp)
    other = tmp / "integrator"
    _git(tmp, "clone", "-q", str(tmp / "proj-origin.git"), str(other))

    def land(lane, *args):
        """The integrator's clone takes the lane's work as new commits. Main
        moves first: a pick onto the lane's own parent in the same second
        would rebuild the lane's exact commit, sha and all."""
        _git(other, "pull", "-q")
        _commit(other, f"main-{lane['branch'][-6:]}.txt", "x\n", "unrelated")
        _git(other, "fetch", "-q", str(work), lane["branch"])
        _git(other, *args)
        if args[0] == "merge":
            _git(other, "commit", "-q", "-m", "squashed")
        _git(other, "push", "-q", "origin", "main")
        _git(work, "fetch", "-q")

    def gone(lane, res):
        return (res.removed and not os.path.exists(lane["root"])
                and lane["branch"] not in _git(work, "branch", "--list"))

    picked = _lane_for(work, "Picked", "1a0001" + "0" * 26)
    _commit(picked["root"], "a.txt", "picked\n", "fix a")
    res = lanes.retire_lane(picked, wait_s=0)
    check("lanes-landed: a lane whose commit is not in the base is kept",
          not res.removed and os.path.isdir(picked["root"]), res)
    land(picked, "cherry-pick", "FETCH_HEAD")
    _commit(other, "a.txt", "edited again\n", "main edits those lines")
    _git(other, "push", "-q", "origin", "main")
    _git(work, "fetch", "-q")
    res = lanes.retire_lane(picked, wait_s=0)
    check("lanes-landed: a cherry-picked lane is removed, even after the "
          "base edited the same lines again", gone(picked, res), res)

    squashed = _lane_for(work, "Squashed", "1a0002" + "0" * 26)
    _commit(squashed["root"], "sub/b.txt", "s1\n", "first")
    _commit(squashed["root"], "new.txt", "s2\n", "second")
    land(squashed, "merge", "--squash", "FETCH_HEAD")
    res = lanes.retire_lane(squashed, wait_s=0)
    check("lanes-landed: a squash-merged lane is removed",
          gone(squashed, res), res)

    partial = _lane_for(work, "Partial", "1a0003" + "0" * 26)
    _commit(partial["root"], "p1.txt", "1\n", "landed")
    _commit(partial["root"], "p2.txt", "2\n", "not landed")
    land(partial, "cherry-pick", "FETCH_HEAD~1")
    res = lanes.retire_lane(partial, wait_s=0)
    check("lanes-landed: a lane with one commit the base lacks is kept",
          not res.removed and os.path.isdir(partial["root"])
          and res.status is not None
          and "unmerged" in res.status.describe(), res)

    merged = _lane_for(work, "Merged", "1a0004" + "0" * 26)
    _commit(merged["root"], "m.txt", "m\n", "landed")
    land(merged, "cherry-pick", "FETCH_HEAD")
    _git(merged["root"], "merge", "-q", "--no-ff", "--no-commit",
         "origin/main")
    (Path(merged["root"]) / "only-in-merge.txt").write_text("x\n")
    _git(merged["root"], "add", "-A")
    _git(merged["root"], "commit", "-q", "-m", "merge main")
    res = lanes.retire_lane(merged, wait_s=0)
    check("lanes-landed: a merge commit with a change of its own keeps "
          "the lane", not res.removed and os.path.isdir(merged["root"]),
          res)
    _git(merged["root"], "rm", "-q", "only-in-merge.txt")
    _git(merged["root"], "commit", "-q", "-m", "drop it")
    res = lanes.retire_lane(merged, wait_s=0)
    check("lanes-landed: ...and once that change is gone too, it is removed",
          gone(merged, res), res)


# ------------------------------------- "Task done": the integrator's flag ---

def test_task_done_flag_core():
    """lanes.lane_snap finds a lane's newest "Task done" commit that the base
    lacks. A line holding only the mark counts (any case, a full stop is
    fine), a subject that mentions it doesn't, later unflagged commits leave
    the flag on the finished one, the integrator's own lane never reports
    one, and the flag clears once the base has the work, as the same commit
    or as a cherry-pick."""
    from app import lanes
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-task-done-"))
    work = _make_repo(tmp)
    a = _lane_for(work, "Agent A", "d0e0a1" + "0" * 26)
    b = _lane_for(work, "Agent B", "d0e0b2" + "0" * 26)
    ea, eb = _entry("A", "Agent A", a), _entry("B", "Agent B", b)

    def done(entry):
        return lanes.lane_snap(entry, {}).done

    check("task-done: a fresh lane has no flag", done(ea) == "")
    _commit(a["root"], "a1.txt", "1\n", "half way, task done soon")
    check("task-done: a subject that only mentions it is no flag",
          done(ea) == "")
    _commit(a["root"], "a2.txt", "2\n", "finish the feature\n\nTask done")
    flagged = _git(a["root"], "rev-parse", "HEAD")
    check("task-done: a line saying just Task done flags the commit",
          done(ea) == flagged)
    _commit(a["root"], "a3.txt", "3\n", "start the next thing")
    check("task-done: a later unflagged commit leaves the flag where it was",
          done(ea) == flagged)
    check("task-done: the integrator's own lane never reports one",
          done({**ea, "role": lanes.INTEGRATOR_ROLE}) == "")
    snap = lanes.RepoSnapshot(repo=str(work), lanes=[lanes.lane_snap(ea, {})])
    check("task-done: the lane view carries it",
          snap.view("A").done == flagged)
    _commit(b["root"], "b.txt", "b\n", "b's work\n\ntask done.")
    b_sha = _git(b["root"], "rev-parse", "HEAD")
    check("task-done: any case, with a full stop", done(eb) == b_sha)

    # the integrator merges A's flagged commit, and picks B's as a new one
    _git(work, "merge", "-q", "--no-ff", "-m", "integrate A", flagged)
    _git(work, "push", "-q", "origin", "main")
    _git(work, "fetch", "-q")
    check("task-done: merged into the base, the flag clears",
          done(ea) == "")
    _git(work, "cherry-pick", b_sha)
    _git(work, "push", "-q", "origin", "main")
    _git(work, "fetch", "-q")
    check("task-done: picked into the base as another commit, it clears too",
          done(eb) == "" and _git(work, "rev-parse", "HEAD") != b_sha)

    # the lane prompt's flow: commit, merge the newest base in, then flag on
    # an empty commit once the review is clean
    _commit(a["root"], "a4.txt", "4\n", "the next feature")
    _git(a["root"], "fetch", "-q", "origin")
    _git(a["root"], "merge", "-q", "--no-edit", "origin/main")
    _git(a["root"], "commit", "-q", "--allow-empty", "-m",
         "review clean\n\nTask done")
    empty = _git(a["root"], "rev-parse", "HEAD")
    check("task-done: an empty commit after merging the base in flags the "
          "lane", done(ea) == empty)
    _git(work, "merge", "-q", "--no-ff", "-m", "integrate A again", empty)
    _git(work, "push", "-q", "origin", "main")
    _git(work, "fetch", "-q")
    check("task-done: ...and clears once the base has merged it",
          done(ea) == "")
    for lane in (a, b):
        _drop_lane_folder(lane["root"])
    shutil.rmtree(tmp, ignore_errors=True)


def test_task_done_is_verified():
    """A "Task done" flag is the agent's word: AI Hive checks it against
    the reviews aihive-review recorded (reviewers.write_receipt). A flag
    with no finished review of its exact files, one reviewed against a
    base it never merged, or one with work left uncommitted shows its
    failed checks (`done_issues`), turns the chip "done-unverified", and
    holds auto-ship. A review followed by an empty flag commit, the lane
    prompt's flow, passes."""
    from app import auto_ship, lanes, reviewers
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-done-verify-"))
    work = _make_repo(tmp)
    a = _lane_for(work, "Agent A", "d0e7a1" + "0" * 26)
    ea = _entry("A", "Agent A", a)
    root = a["root"]

    def snap():
        return lanes.lane_snap(ea, {})

    _commit(root, "f.txt", "1\n", "feature\n\nTask done")
    s = snap()
    check("verify: a flag with no review at all is unreviewed",
          s.done and s.done_issues == ["unreviewed"], s.done_issues)
    view = lanes.RepoSnapshot(repo=str(work), lanes=[s]).view("A")
    check("verify: ...its view is not verified and its chip says so",
          not view.verified and view.state == "done-unverified"
          and "aihive-review" in view.issues_text(), view.issues_text())

    _git(root, "reset", "-q", "--soft", "HEAD~1")
    _git(root, "commit", "-q", "-m", "feature")
    _reviewed(root)
    _git(root, "commit", "-q", "--allow-empty", "-m", "clean\n\nTask done")
    s = snap()
    check("verify: a finished review, then an empty flag, passes",
          s.done and s.done_issues == [], s.done_issues)
    view = lanes.RepoSnapshot(repo=str(work), lanes=[s]).view("A")
    check("verify: ...and its chip is the plain green done",
          view.verified and view.state == "done", view.state)

    (Path(root) / "left.txt").write_text("forgot\n")
    check("verify: an uncommitted file under the flag fails it",
          snap().done_issues == ["dirty"], snap().done_issues)
    (Path(root) / "left.txt").unlink()

    _commit(root, "f.txt", "2\n", "a fix after the review\n\nTask done")
    check("verify: a fix committed after the last review is unreviewed",
          snap().done_issues == ["unreviewed"], snap().done_issues)

    # main moves on; the agent reviews against it without merging it in
    _push_to_base(tmp, work, "main.txt", "m\n")
    _git(root, "fetch", "-q", "origin")
    _reviewed(root)
    _git(root, "commit", "-q", "--allow-empty", "-m", "clean\n\nTask done")
    check("verify: a review against a base the lane never merged fails",
          snap().done_issues == ["base"], snap().done_issues)
    _git(root, "merge", "-q", "--no-edit", "origin/main")
    _reviewed(root)
    _git(root, "commit", "-q", "--allow-empty", "-m", "clean\n\nTask done")
    check("verify: merge the base, review again, flag: it passes",
          snap().done_issues == [], snap().done_issues)

    _commit(root, "g.txt", "1\n", "more work")
    reviewers.write_receipt(root, "HEAD")
    reviewers.write_receipt(root, "main")
    _git(root, "commit", "-q", "--allow-empty", "-m", "again\n\nTask done")
    check("verify: a review against the lane's own HEAD (an empty diff), "
          "or a local main while origin/main is the base, never counts",
          snap().done_issues == ["unreviewed"], snap().done_issues)
    _reviewed(root)
    _git(root, "commit", "-q", "--allow-empty", "-m", "again\n\nTask done")
    before = reviewers.reviewed_state(root, "origin/main")
    _commit(root, "late.txt", "1\n", "a lane mate's commit mid-review")
    check("verify: a commit that landed while the reviewers ran gets no "
          "receipt", not reviewers.write_receipt(root, "origin/main",
                                                 state=before))
    _git(root, "reset", "-q", "--hard", "HEAD~1")

    check("verify: a lane's git folder takes a receipt, a folder outside "
          "git does not", reviewers.receipt_writable(root)
          and not reviewers.receipt_writable(str(tmp)))
    git_dir = _git(root, "rev-parse", "--absolute-git-dir")
    check("verify: the receipt lives in the lane's own git folder, never "
          "in its files", os.path.isfile(reviewers.receipt_path(git_dir))
          and not (Path(root) / reviewers.RECEIPT_FILE).exists()
          and _git(root, "status", "--porcelain") == "")
    for _ in range(reviewers.RECEIPT_KEEP + 3):
        reviewers.write_receipt(root, "origin/main")
    check("verify: the receipt keeps only the newest reviews",
          len(reviewers.read_receipts(git_dir)) == reviewers.RECEIPT_KEEP)

    unchecked = lanes.LaneView(uid="a", branch="hive/a", root="C:/l/a",
                               ahead=1, done="1" * 40, head="1" * 40,
                               done_issues=["unreviewed"])
    p = auto_ship.plan([auto_ship.Lane(uids=("a",), name="A", root="C:/l/a",
                                       view=unchecked)],
                       auto_ship.clean({"on": True}))
    check("verify: auto-ship waits for an unverified flag, and says why",
          not p.ready and len(p.waiting) == 1
          and "not verified" in p.waiting[0], p.waiting)
    _drop_lane_folder(root)
    shutil.rmtree(tmp, ignore_errors=True)


def test_task_done_empty_flag_beside_other_empty_flags():
    """A lane's empty "Task done" commit stands for the work before it. Git
    gives every empty commit the same patch id, so once another lane's empty
    flag landed in the base, `--cherry-pick` took this lane's flag for
    landed too, and Ship finished lanes left the lane out with its work
    unshipped. The flag holds while the base lacks the lane's work, a
    merge commit's own change included, and clears once the base has it:
    merged, picked as another commit or squashed. A lane whose only commit
    is an empty flag has nothing to ship."""
    from app import lanes
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-empty-flag-"))
    work = _make_repo(tmp)
    a = _lane_for(work, "Agent A", "e3f1a0" + "0" * 26)
    b = _lane_for(work, "Agent B", "e3f1b0" + "0" * 26)
    c = _lane_for(work, "Agent C", "e3f1c0" + "0" * 26)
    d = _lane_for(work, "Agent D", "e3f1d0" + "0" * 26)
    s = _lane_for(work, "Agent S", "e3f1e0" + "0" * 26)
    ea, eb, ec = (_entry("A", "Agent A", a), _entry("B", "Agent B", b),
                  _entry("C", "Agent C", c))
    ed, es = _entry("D", "Agent D", d), _entry("S", "Agent S", s)

    def done(entry):
        return lanes.lane_snap(entry, {}).done

    def flag(root):
        _git(root, "commit", "-q", "--allow-empty", "-m",
             "review clean\n\nTask done")
        return _git(root, "rev-parse", "HEAD")

    def publish():
        _git(work, "push", "-q", "origin", "main")
        _git(work, "fetch", "-q")

    _commit(a["root"], "fa.txt", "a\n", "a's work")
    a_work = _git(a["root"], "rev-parse", "HEAD")
    a_flag = flag(a["root"])
    _commit(b["root"], "fb.txt", "b\n", "b's work")
    b_flag = flag(b["root"])
    check("task-done-empty: an empty flag after real work flags the lane",
          done(ea) == a_flag and done(eb) == b_flag)

    # the integrator ships B alone: B's empty flag is in the base now, and
    # A forked before it
    _git(work, "merge", "-q", "--no-ff", "-m", "integrate B", b_flag)
    publish()
    check("task-done-empty: another lane's empty flag in the base leaves "
          "this lane's flag up", done(ea) == a_flag, done(ea))
    check("task-done-empty: the shipped lane's flag clears", done(eb) == "")

    flag(c["root"])
    check("task-done-empty: a lane whose only commit is an empty flag has "
          "nothing to ship", done(ec) == "")

    # A's work reaches the base as another commit; its empty flag doesn't
    _git(work, "cherry-pick", a_work)
    publish()
    check("task-done-empty: the flag clears once the base picked the work "
          "as another commit", done(ea) == ""
          and _git(work, "rev-parse", "HEAD") != a_work)

    # D merges the base in with a change of its own in the merge (a
    # conflict resolution) and flags. Then its one commit reaches the base
    # as a pick: every non-merge commit of D's now matches the base
    _commit(d["root"], "fd.txt", "d\n", "d's work")
    d_work = _git(d["root"], "rev-parse", "HEAD")
    _git(d["root"], "merge", "-q", "--no-ff", "--no-commit", "origin/main")
    (Path(d["root"]) / "resolved.txt").write_text("only in the merge\n")
    _git(d["root"], "add", "-A")
    _git(d["root"], "commit", "-q", "-m", "merge main")
    d_flag = flag(d["root"])
    _git(work, "cherry-pick", d_work)
    publish()
    check("task-done-empty: a merge's own change keeps the flag up after "
          "the lane's commits landed", done(ed) == d_flag, done(ed))

    # S lands as one squashed commit: none of its commits match by patch
    _commit(s["root"], "fs1.txt", "1\n", "s first")
    _commit(s["root"], "fs2.txt", "2\n", "s second")
    s_flag = flag(s["root"])
    check("task-done-empty: a two-commit lane is flagged", done(es) == s_flag)
    _git(work, "merge", "-q", "--squash", s_flag)
    _git(work, "commit", "-q", "-m", "squashed S")
    publish()
    check("task-done-empty: a squash merge of the lane clears the flag",
          done(es) == "", done(es))
    for lane in (a, b, c, d, s):
        _drop_lane_folder(lane["root"])
    shutil.rmtree(tmp, ignore_errors=True)


def test_task_done_merged_from_another_lane():
    """A lane that merges another lane's branch takes in that lane's "Task
    done" commit. Agent 3 fast-forwarded to Agent 2's finished lane and its
    chip and the Activity panel showed it done while it was still working,
    so Ship finished lanes would have offered it. Only a flag the lane made
    itself counts (the branch's reflog says which): a fast-forward, a merge
    commit and a merge concluded by `git commit` all bring in a foreign
    flag. The lane's own flag still counts, after it merged the base too,
    and with no reflog to tell a flag counts as it always did."""
    from app import lanes
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-foreign-flag-"))
    work = _make_repo(tmp)
    a = _lane_for(work, "Agent A", "f0e1a0" + "0" * 26)
    b = _lane_for(work, "Agent B", "f0e1b0" + "0" * 26)
    c = _lane_for(work, "Agent C", "f0e1c0" + "0" * 26)
    d = _lane_for(work, "Agent D", "f0e1d0" + "0" * 26)
    ea, eb = _entry("A", "Agent A", a), _entry("B", "Agent B", b)
    ec, ed = _entry("C", "Agent C", c), _entry("D", "Agent D", d)

    def done(entry):
        return lanes.lane_snap(entry, {}).done

    _commit(a["root"], "fa.txt", "a\n", "a's work")
    _git(a["root"], "commit", "-q", "--allow-empty", "-m",
         "review clean\n\nTask done")
    a_flag = _git(a["root"], "rev-parse", "HEAD")
    check("foreign-flag: the lane that made the flag is done",
          done(ea) == a_flag)

    # B fast-forwards to A's branch, as Agent 3 did
    _git(b["root"], "merge", "-q", a["branch"])
    check("foreign-flag: a fast-forward to another lane's flag is not done",
          done(eb) == "" and _git(b["root"], "rev-parse", "HEAD") == a_flag,
          done(eb))
    check("foreign-flag: ...and the lane that made it still is",
          done(ea) == a_flag)
    _commit(b["root"], "fb.txt", "b\n", "b's work in progress")
    check("foreign-flag: its own unflagged work after it is not done either",
          done(eb) == "", done(eb))
    _git(b["root"], "commit", "-q", "--allow-empty", "-m",
         "b reviewed\n\nTask done")
    b_flag = _git(b["root"], "rev-parse", "HEAD")
    check("foreign-flag: the lane's own flag counts", done(eb) == b_flag)

    # C has work of its own, then merges A's branch with a merge commit
    _commit(c["root"], "fc.txt", "c\n", "c's work")
    _git(c["root"], "merge", "-q", "--no-ff", "--no-edit", a["branch"])
    check("foreign-flag: a merge commit taking another lane's flag in is not "
          "done", done(ec) == "", done(ec))

    # D concludes the merge with `git commit` (the reflog's "commit (merge)")
    _commit(d["root"], "fd.txt", "d\n", "d's work")
    _git(d["root"], "merge", "-q", "--no-ff", "--no-commit", a["branch"])
    _git(d["root"], "commit", "-q", "-m", "merge a by hand")
    check("foreign-flag: a merge concluded by git commit is not done either",
          done(ed) == "", done(ed))

    # B's own flag holds after B merges the newest base in
    _push_to_base(tmp, work, "elsewhere.txt", "x\n")
    _git(b["root"], "fetch", "-q", "origin")
    _git(b["root"], "merge", "-q", "--no-edit", "origin/main")
    check("foreign-flag: an own flag holds after merging the base in",
          done(eb) == b_flag, done(eb))

    # E points its branch at A's with `switch -C` (reflog "branch: Reset
    # to"), the same move as a reset
    e = _lane_for(work, "Agent E", "f0e1e0" + "0" * 26)
    ee = _entry("E", "Agent E", e)
    _commit(e["root"], "fe.txt", "e\n", "e's work")
    _git(e["root"], "switch", "-q", "-C", e["branch"], a["branch"])
    check("foreign-flag: a branch reset to another lane's flag is not done",
          done(ee) == "" and _git(e["root"], "rev-parse", "HEAD") == a_flag,
          done(ee))

    # the oldest reflog row read is a merge: what the branch held before it
    # is unknown, so it is no evidence and the flag counts
    base = _git(work, "rev-parse", "origin/main")
    check("foreign-flag: a move with no row before it claims no flag",
          lanes._own_flag(a["root"], [a_flag], (set(), [(a_flag, "")]),
                          base) == a_flag)

    # no reflog to tell: the foreign flag counts, as before the fix
    _git(c["root"], "reflog", "expire", "--expire=all",
         f"refs/heads/{c['branch']}")
    check("foreign-flag: without a reflog the flag counts as before",
          done(ec) == a_flag, done(ec))
    for lane in (a, b, c, d, e):
        _drop_lane_folder(lane["root"])
    shutil.rmtree(tmp, ignore_errors=True)


def test_done_chip_follows_the_flagged_commit():
    """The integrator merges a lane's "Task done" commit, not its head, so a
    done lane's chip takes its conflicts from that commit: work after the
    flag that clashes leaves it green with a border, and a flagged commit
    that clashes with the base stays red even after the lane merged the base
    in a later commit. The agent's own overlaps (notices, lanes.json) keep
    following its head, where it works."""
    from app import lanes
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-done-ship-"))
    work = _make_repo(tmp)
    a = _lane_for(work, "Agent A", "5d1a00" + "0" * 26)
    b = _lane_for(work, "Agent B", "5d1b00" + "0" * 26)
    c = _lane_for(work, "Agent C", "5d1c00" + "0" * 26)
    ea, eb, ec = (_entry("A", "Agent A", a), _entry("B", "Agent B", b),
                  _entry("C", "Agent C", c))

    # A flags work on x.txt, then starts on a.txt, which B changes too
    _commit(a["root"], "x.txt", "x\n", "x feature\n\nTask done")
    _reviewed(a["root"])
    _commit(a["root"], "a.txt", "A's next thing\n", "wip")
    _commit(b["root"], "a.txt", "B's version\n", "b")
    snap = lanes.snapshot_repo(str(work), [ea, eb])
    check("done ship: the head still conflicts, so A's agent hears of it",
          [o.level for o in snap.overlaps["A"]] == ["conflicts"],
          snap.overlaps)
    check("done ship: what ships merges clean, so A's chip is green with "
          "a border", snap.view("A").state == "done-overlap",
          snap.view("A").overlaps)
    check("done ship: B, not done, stays red against A's head",
          snap.view("B").state == "conflict")

    # C flags a.txt, main changes it too, then C merges main to fix it
    _commit(c["root"], "a.txt", "C's version\n", "c feature\n\nTask done")
    _push_to_base(tmp, work, "a.txt", "main's version\n")
    _git(work, "fetch", "-q")
    snap = lanes.snapshot_repo(str(work), [ec])
    check("done ship: a flagged commit that clashes with the base is red",
          snap.view("C").state == "conflict", snap.view("C").overlaps)
    try:
        _git(c["root"], "merge", "-q", "origin/main")
    except RuntimeError:
        pass                                # the conflict, resolved below
    (Path(c["root"]) / "a.txt").write_text("C and main\n")
    _git(c["root"], "add", "a.txt")
    _git(c["root"], "commit", "-q", "-m", "merge main")
    snap = lanes.snapshot_repo(str(work), [ec])
    view = snap.view("C")
    check("done ship: the head merged main, so the agent hears nothing",
          not any(o.level == "conflicts"
                  for o in snap.overlaps.get("C", [])), snap.overlaps)
    check("done ship: the flagged commit still clashes, so the chip stays red",
          view.state == "conflict" and view.done
          and [(o.path, o.peer_uid) for o in view.overlaps]
          == [("a.txt", "")], view.overlaps)
    for lane in (a, b, c):
        _drop_lane_folder(lane["root"])
    shutil.rmtree(tmp, ignore_errors=True)


def test_landed_commit_core():
    """lanes.lane_snap reports a lane's newest own commit once the base has
    it (LaneSnap.landed), read from the branch's reflog. A fresh lane, a
    lane fast-forwarded to the base without a commit of its own, a lane
    still ahead and the integrator's lane report none. A merged lane keeps
    reporting it after its idle fast-forward. A lane picked into the base
    as other commits is still ahead by ancestry and reports none (the
    integrator merges, it never squashes or picks). A newer commit the
    agent dropped again makes the lane report none."""
    from app import lanes
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-landed-"))
    work = _make_repo(tmp)
    a = _lane_for(work, "Agent A", "1a0de1" + "0" * 26)
    b = _lane_for(work, "Agent B", "1a0de2" + "0" * 26)
    c = _lane_for(work, "Agent C", "1a0de3" + "0" * 26)
    d = _lane_for(work, "Agent D", "1a0de4" + "0" * 26)
    ea, eb = _entry("A", "Agent A", a), _entry("B", "Agent B", b)
    ec, ed = _entry("C", "Agent C", c), _entry("D", "Agent D", d)

    def landed(entry):
        return lanes.lane_snap(entry, {}).landed

    check("landed: a fresh lane reports none", landed(ea) == "")
    _commit(a["root"], "a.txt", "a2\n", "a's work\n\nTask done")
    a_sha = _git(a["root"], "rev-parse", "HEAD")
    check("landed: a lane still ahead reports none", landed(ea) == "")
    _commit(c["root"], "c.txt", "c\n", "c's work")
    c_sha = _git(c["root"], "rev-parse", "HEAD")
    _commit(d["root"], "d.txt", "d\n", "d's work")
    d_sha = _git(d["root"], "rev-parse", "HEAD")

    # the integrator merges A (a merge commit), picks C as a new commit
    # and merges D
    _git(work, "merge", "-q", "--no-ff", "-m", "integrate A", a_sha)
    _git(work, "cherry-pick", c_sha)
    _git(work, "merge", "-q", "--no-ff", "-m", "integrate D", d_sha)
    _git(work, "push", "-q", "origin", "main")
    _git(work, "fetch", "-q")
    check("landed: merged into the base, the lane reports its commit",
          landed(ea) == a_sha, landed(ea))
    check("landed: the lane view carries it",
          lanes.RepoSnapshot(repo=str(work), lanes=[
              lanes.lane_snap(ea, {})]).view("A").landed == a_sha)
    t0 = time.time()
    read_at = lanes.RepoSnapshot(repo=str(work), lanes=[
        lanes.lane_snap(ea, {})]).view("A").read_at
    check("landed: the view says when the lane read began",
          t0 <= read_at <= time.time(), (t0, read_at))
    check("landed: the integrator's lane never reports one",
          landed({**ea, "role": lanes.INTEGRATOR_ROLE}) == "")
    snap_c = lanes.lane_snap(ec, {})
    check("landed: a lane picked into the base is still ahead, none",
          snap_c.ahead == 1 and snap_c.landed == "",
          (snap_c.ahead, snap_c.landed))
    lanes.refresh_lane(a)
    check("landed: the idle fast-forward keeps it",
          landed(ea) == a_sha and _git(a["root"], "rev-parse", "HEAD")
          != a_sha, landed(ea))
    lanes.refresh_lane(b)
    check("landed: a lane fast-forwarded without a commit reports none",
          landed(eb) == "" and _git(b["root"], "rev-parse", "HEAD")
          == _git(work, "rev-parse", "origin/main"))
    check("landed: D's merged commit counts", landed(ed) == d_sha)
    _commit(d["root"], "d2.txt", "d2\n", "more of d's work")
    _git(d["root"], "reset", "-q", "--hard", d_sha)
    check("landed: a newer commit dropped again makes it none",
          landed(ed) == "", landed(ed))
    for lane in (a, b, c, d):
        _drop_lane_folder(lane["root"])
    shutil.rmtree(tmp, ignore_errors=True)


def test_merged_lane_new_round_ships_again():
    """A merged lane's agent given new work goes through the usual steps
    again, on a real repo: its first uncommitted file drops "merged", a
    commit keeps it off, and its next "Task done" is a fresh flag the
    integrator sees (LaneView.done, verified once reviewed). Work that
    leaves the lane untouched (a deploy, a browser task) keeps "merged":
    there is nothing in it to ship."""
    from app import lanes
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-round2-"))
    work = _make_repo(tmp)
    a = _lane_for(work, "Agent A", "20a0d1" + "0" * 26)
    ea = _entry("A", "Agent A", a)

    def view():
        return lanes.RepoSnapshot(repo=str(work), lanes=[
            lanes.lane_snap(ea, {})]).view("A")

    _commit(a["root"], "a.txt", "a2\n", "a's work\n\nTask done")
    first = _git(a["root"], "rev-parse", "HEAD")
    _reviewed(a["root"])
    check("round2: the first flag is up", view().done == first)
    _git(work, "merge", "-q", "--no-ff", "-m", "integrate A", first)
    _git(work, "push", "-q", "origin", "main")
    _git(work, "fetch", "-q")
    lanes.refresh_lane(a)
    v = view()
    check("round2: shipped and fast-forwarded, the lane says merged",
          v.merged == first and not v.done, (v.merged, v.done))

    (Path(a["root"]) / "b.txt").write_text("new work\n")
    v = view()
    check("round2: an uncommitted file of new work drops merged",
          v.merged == "" and v.dirty == ["b.txt"], (v.merged, v.dirty))
    _git(a["root"], "add", "-A")
    _git(a["root"], "commit", "-q", "-m", "new work")
    v = view()
    check("round2: a new commit keeps merged off, nothing flagged yet",
          v.merged == "" and v.ahead == 1 and not v.done,
          (v.merged, v.ahead, v.done))
    _git(a["root"], "commit", "-q", "--allow-empty", "-m",
         "new work reviewed\n\nTask done")
    second = _git(a["root"], "rev-parse", "HEAD")
    v = view()
    check("round2: the new Task done is a fresh flag, not merged",
          v.done == second and v.merged == "" and v.state.startswith("done"),
          (v.done, v.merged, v.state))
    _reviewed(a["root"])
    check("round2: reviewed, the new flag verifies", view().verified,
          view().done_issues)
    _drop_lane_folder(a["root"])
    shutil.rmtree(tmp, ignore_errors=True)


def test_close_merged_agents_from_integrator_chip():
    """The integrator's lane chip offers Close merged agents. It closes,
    after the user confirms, each laned agent whose lane committed work the
    base now has and holds nothing else, through the card's close path.
    Never the integrator, an agent with uncommitted files, commits ahead or
    a flag waiting to ship, a busy agent, one that never committed, or an
    agent without a lane."""
    from PySide6.QtWidgets import QApplication
    from app import lanes
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-close-merged-"))
    work = _make_repo(tmp)
    win = create_main_window(SessionStore(path=tmp / "session.json"))
    win._save_timer.stop()
    ws = win.manager.create_workspace("Repo", str(work))
    made = []

    def laned(name, uid):
        lane = _lane_for(work, name, uid)
        made.append(lane)
        spec = build_spec(AgentKind.CLAUDE, name, cwd=lane["root"], pty=True)
        spec.uid = uid
        spec.lane = lane
        return win.manager.add_terminal(ws.id, spec, autostart=False)

    def close_action(agent):
        menu = win._pages[ws.id].card_for(agent.id)._lane_menu()
        return next((act for act in menu.actions()
                     if act.text().startswith("Close merged agents")), None)

    def view(agent, **kw):
        return lanes.LaneView(uid=agent.spec.uid,
                              branch=agent.spec.lane["branch"],
                              root=agent.spec.lane["root"], **kw)

    with _stub_starts():
        a = laned("Agent A", "c105e1" + "0" * 26)
        b = laned("Agent B", "c105e2" + "0" * 26)
        c = laned("Agent C", "c105e3" + "0" * 26)
        d = laned("Agent D", "c105e4" + "0" * 26)
        e = laned("Agent E", "c105e5" + "0" * 26)
        f = laned("Agent F", "c105e6" + "0" * 26)
        i = laned("Integrator", "c105ee" + "0" * 26)
        win.manager.add_terminal(
            ws.id, build_spec(AgentKind.CLAUDE, "Plain", cwd=str(work),
                              pty=True), autostart=False)
        app.processEvents()
        audit, asked, told = [], [], []
        win._store_audit = audit.append
        win._lane_message = lambda title, text: told.append(text)
        answer = [False]
        win._confirm_close_merged = lambda merged: (
            asked.append([x.spec.name for x, _v in merged]), answer[0])[1]
        c.is_busy = lambda: True
        views = {a.spec.uid: view(a, landed="a" * 40, behind=2),
                 b.spec.uid: view(b, landed="b" * 40, dirty=["x.txt"]),
                 c.spec.uid: view(c, landed="c" * 40),
                 d.spec.uid: view(d, landed="d" * 40, ahead=1,
                                  done="e" * 40),
                 e.spec.uid: view(e),
                 f.spec.uid: view(f, landed="f" * 40),
                 i.spec.uid: view(i, landed="9" * 40)}

        check("close-merged: no integrator, no item",
              close_action(a) is None and close_action(i) is None)
        win._toggle_integrator(ws.id, i)
        swaps = []
        win._confirm_replace_integrator = lambda new, old: swaps.append(
            (new, old))
        win._toggle_integrator(ws.id, a)
        check("integrator: Make integrator from a stale tray while another "
              "agent has the role changes nothing without a yes to both "
              "names", win.manager.integrator(ws.id) is i
              and swaps in ([], [(a, i)]), (swaps, told[-1:]))
        check("close-merged: a lane agent's chip has no item",
              close_action(a) is None)
        act = close_action(i)
        check("close-merged: nothing merged, the item is disabled",
              act is not None and not act.isEnabled(), act and act.toolTip())
        win._on_lanes_changed(ws.id, dict(views))
        act = close_action(i)
        check("close-merged: merged lanes enable it and count them",
              act.isEnabled() and act.text() == "Close merged agents (2)"
              and "Agent A" in act.toolTip() and "Agent F" in act.toolTip()
              and "Agent B" not in act.toolTip(), (act.text(), act.toolTip()))

        # Regression: after a ship the idle lane fast-forwards to the base,
        # and its chip went blank, like a lane whose agent never committed
        def chip(agent):
            return win._pages[ws.id].card_for(agent.id).lane_mark
        check("merged chip: a shipped lane holding nothing newer says merged",
              chip(a).text() == "merged" and chip(f).text() == "merged"
              and "Merged: this agent's work up to aaaaaaa" in chip(a).toolTip()
              and chip(a).property("lane") == "merged",
              (chip(a).text(), chip(a).toolTip(), chip(a).property("lane")))
        from app import ui_theme
        check("merged chip: its own colour, never done's green, and only "
              "on a merged chip",
              chip(d).property("lane") == "done"
              and chip(b).property("lane") == "clean"
              and chip(i).property("lane") == "clean"
              and '#CardLane[lane="merged"]' in ui_theme.build_qss(),
              (chip(d).property("lane"), chip(b).property("lane"),
               chip(i).property("lane")))
        check("merged chip: new uncommitted work, a flag waiting, or no own "
              "commit never says merged",
              "merged" not in chip(b).text() and chip(d).text() == "↑1 ✓"
              and chip(e).text() == "",
              (chip(b).text(), chip(d).text(), chip(e).text()))
        check("merged chip: the integrator's chip stays its role",
              chip(i).text() == "integrator", chip(i).text())
        check("merged chip: an errored or missing lane is not merged",
              not view(a, landed="a" * 40, error="boom").merged
              and not view(a, landed="a" * 40, exists=False).merged)
        from app.widgets.activity_panel import ActivityPanel
        panel = ActivityPanel()
        panel._lane_views = dict(views)
        check("merged chip: the Activity panel says merged too",
              "merged at aaaaaaa" in panel._lane_lines(a)
              and "merged" not in panel._lane_lines(b),
              (panel._lane_lines(a), panel._lane_lines(b)))
        panel.deleteLater()

        # F was sent a line after its lane was read: the view can't show
        # what that turn wrote, so F waits for the next poll
        f._last_submit_ts = 2000.0
        win._on_lanes_changed(ws.id, {
            k: dataclasses.replace(v, read_at=1000.0)
            for k, v in views.items()})
        act = close_action(i)
        check("close-merged: an agent sent a line after the lane read waits",
              act.text() == "Close merged agents (1)"
              and "Agent F" not in act.toolTip(), (act.text(), act.toolTip()))
        f._last_submit_ts = 0.0
        win._on_lanes_changed(ws.id, dict(views))

        got = []
        card = win._pages[ws.id].card_for(i.id)
        card.laneActionRequested.connect(lambda aid, what: got.append(what))
        close_action(i).trigger()
        check("close-merged: the item asks for its action",
              got == ["close_merged"], got)
        check("close-merged: Cancel closes nothing",
              asked == [["Agent A", "Agent F"]] and len(ws.agents) == 8,
              (asked, len(ws.agents)))

        # after the OK each lane is read again; `fresh` is what that read
        # finds beyond the poll's view
        fresh = {}

        def fake_snap(entry):
            v = views[entry["uid"]]
            snap = lanes.LaneSnap(uid=v.uid, agent=entry["agent"],
                                  ws_id=entry["ws_id"], branch=v.branch,
                                  root=v.root, ahead=v.ahead,
                                  dirty=list(v.dirty), landed=v.landed,
                                  read_at=time.time())
            return dataclasses.replace(snap, **fresh.get(v.uid, {}))
        win._lane_snap_for_close = fake_snap

        # the user edited a file in A's lane and F's lane after the poll:
        # the fresh read sees it, so neither closes
        fresh = {a.spec.uid: {"dirty": ["new.txt"]},
                 f.spec.uid: {"ahead": 1}}
        answer[0] = True
        told.clear()
        close_action(i).trigger()
        win.lane_ops.drain(60)
        check("close-merged: a lane changed since the poll is read again "
              "and stays open",
              len(ws.agents) == 8 and told and "Agent A" in told[-1]
              and "Agent F" in told[-1], (len(ws.agents), told))
        check("close-merged: the kept agents are audited",
              sum(ln.startswith("CLOSE-MERGED-KEEP") for ln in audit) == 2,
              audit)
        fresh = {}
        # the drain pumped events, so a real lane poll may have replaced
        # the views this test made up
        win._on_lanes_changed(ws.id, dict(views))

        # F starts a turn while the dialog is open: it stays open
        def f_busy_meanwhile(merged):
            f.is_busy = lambda: True
            return True
        win._confirm_close_merged = f_busy_meanwhile
        close_action(i).trigger()
        win.lane_ops.drain(60)
        left = {x.spec.name for x in ws.agents}
        check("close-merged: OK closes only the merged agents",
              left == {"Agent B", "Agent C", "Agent D", "Agent E",
                       "Agent F", "Integrator", "Plain"}, left)
        check("close-merged: an agent busy behind the dialog stays, and "
              "the user hears why", told and "Agent F" in told[-1], told)
        check("close-merged: the close is audited",
              any(ln.startswith("CLOSE-MERGED") and "Agent A" in ln
                  and "aaaaaaa" in ln for ln in audit), audit)
        win.lane_ops.drain(60)
        check("close-merged: the closed agent's lane is retired",
              not os.path.isdir(made[0]["root"]))
        n = len(ws.agents)
        win._close_merged_agents(ws.id, b)
        check("close-merged: a non-integrator closes nothing",
              len(ws.agents) == n)
        for agent in list(ws.agents):
            win._close_agent(ws.id, agent.id)
        win.lane_ops.drain(60)
    win.close()
    app.processEvents()
    for lane in made:
        if os.path.isdir(lane["root"]):
            _drop_lane_folder(lane["root"])
    shutil.rmtree(tmp, ignore_errors=True)


def test_close_merged_agents_closes_the_whole_batch():
    """Close merged agents with several merged lanes closes all of them in
    one click. A close reflows the grid and the other cards' TUIs redraw,
    which reads as busy for a couple of seconds; judged one read at a time,
    every agent after the first was kept as "changed since the lanes were
    read" (live: Agent 14 closed, 15 and 16 kept, one per click)."""
    from PySide6.QtWidgets import QApplication
    from app import lanes
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-close-batch-"))
    work = _make_repo(tmp)
    win = create_main_window(SessionStore(path=tmp / "session.json"))
    win._save_timer.stop()
    ws = win.manager.create_workspace("Repo", str(work))
    made = []

    def laned(name, uid):
        lane = _lane_for(work, name, uid)
        made.append(lane)
        spec = build_spec(AgentKind.CLAUDE, name, cwd=lane["root"], pty=True)
        spec.uid = uid
        spec.lane = lane
        return win.manager.add_terminal(ws.id, spec, autostart=False)

    with _stub_starts():
        a = laned("Agent A", "ba7c01" + "0" * 26)
        b = laned("Agent B", "ba7c02" + "0" * 26)
        c = laned("Agent C", "ba7c03" + "0" * 26)
        i = laned("Integrator", "ba7cee" + "0" * 26)
        app.processEvents()
        win._toggle_integrator(ws.id, i)
        audit, told = [], []
        win._store_audit = audit.append
        win._lane_message = lambda title, text: told.append(text)
        win._confirm_close_merged = lambda merged: True
        views = {x.spec.uid: lanes.LaneView(
                     uid=x.spec.uid, branch=x.spec.lane["branch"],
                     root=x.spec.lane["root"], landed=x.spec.uid[:6] * 6)
                 for x in (a, b, c)}

        def fake_snap(entry):
            v = views[entry["uid"]]
            return lanes.LaneSnap(uid=v.uid, agent=entry["agent"],
                                  ws_id=entry["ws_id"], branch=v.branch,
                                  root=v.root, landed=v.landed,
                                  read_at=time.time())
        win._lane_snap_for_close = fake_snap

        # a close resizes the cards left, and their redraw reads as busy
        real_close = win._close_agent

        def close_and_redraw(ws_id, agent_id):
            real_close(ws_id, agent_id)
            for x in ws.agents:
                x.is_busy = lambda: True
        win._close_agent = close_and_redraw

        win._on_lanes_changed(ws.id, dict(views))
        win._close_merged_agents(ws.id, i)
        win.lane_ops.drain(60)
        left = {x.spec.name for x in ws.agents}
        check("close-merged batch: one click closes every merged agent",
              left == {"Integrator"}, (left, told))
        check("close-merged batch: nobody is reported kept", not told, told)
        check("close-merged batch: each close is audited",
              sum(ln.startswith("CLOSE-MERGED agent=") for ln in audit) == 3
              and not any("KEEP" in ln for ln in audit), audit)
        win._close_agent = real_close
        for agent in list(ws.agents):
            win._close_agent(ws.id, agent.id)
        win.lane_ops.drain(60)
    win.close()
    app.processEvents()
    for lane in made:
        if os.path.isdir(lane["root"]):
            _drop_lane_folder(lane["root"])
    shutil.rmtree(tmp, ignore_errors=True)


def test_task_done_waits_for_the_user():
    """Through the real window, stubbed workers: a lane agent is told to end
    finished work with "Task done", and the integrator's prompt has it start
    only when the user asks. A flag shows on the lane chip (a check mark,
    green, outranked by an overlap) and is logged once per commit. AI Hive
    never types into the integrator about it, idle or not, newly made or
    not, and puts no notice on the flagged card: the user decides when
    there is enough to ship."""
    from PySide6.QtWidgets import QApplication
    from app import lanes, session_hook
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-task-done-win-"))
    work = _make_repo(tmp)
    win = create_main_window(SessionStore(path=tmp / "session.json"))
    win._save_timer.stop()
    ws = win.manager.create_workspace("Repo", str(work))
    made = []

    def laned(name, uid):
        lane = _lane_for(work, name, uid)
        made.append(lane)
        spec = build_spec(AgentKind.CLAUDE, name, cwd=lane["root"], pty=True)
        spec.uid = uid
        spec.lane = lane
        return win.manager.add_terminal(ws.id, spec, autostart=False)

    with _stub_starts():
        a = laned("Agent A", "d1e1a1" + "0" * 26)
        i = laned("Integrator", "d1e1ee" + "0" * 26)
        app.processEvents()
        check("task done: a lane agent is told to end finished work with "
              "Task done", lanes.DONE_MARK in a.spec.system_prompt
              and "INTEGRATOR" not in a.spec.system_prompt)
        prompt = a.spec.system_prompt
        merge = prompt.find("merge origin/main into your lane")
        review = prompt.find("`aihive-review --base origin/main`")
        flag = prompt.find(f'line of just "{lanes.DONE_MARK}"')
        check("task done: a lane agent merges the newest base, then gets a "
              "review of its whole lane from its reviewers, then flags "
              "Task done", 0 < merge < review < flag
              and "git fetch origin" in prompt
              and "never one side whole" in prompt
              and "Never rebase" in prompt
              # the default reviewer, named as the one it started with
              and "(when you started: Codex GPT-6.2-Sol (high))" in prompt
              # the lane settings pre-approve exactly this wording
              and "aihive-review --base origin/main"
              in session_hook.LANE_REVIEW_COMMANDS
              and "codex review" not in prompt
              and "review again" in prompt
              and "--allow-empty" in prompt
              and "docs/agents/integration.md" in prompt, prompt)
        # Regression: lane agents ran `git commit ... && codex review ...`;
        # the exact allow rule covers only the review alone, so auto mode
        # refused every chained review as "Unsanctioned Communication".
        check("task done: a lane agent runs the review as a command of its "
              "own, never chained after a commit or tests",
              "as a command of its own" in prompt
              and "never chained after a commit or a test run" in prompt,
              prompt)
        check("task done: a lane agent whose reviewer fails leaves the "
              "flag off and tells the user, who can pick other reviewers",
              "leave the line off" in prompt
              and "not reviewed" in prompt
              and "pick other reviewers" in prompt, prompt)
        views = {}
        told, delivered, audit = [], [], []
        a.notice = lambda text: told.append(text)
        i.nudge = lambda text: (delivered.append(text), True)[1]
        win._store_audit = audit.append

        def flag(agent, sha):
            views[agent.spec.uid] = lanes.LaneView(
                uid=agent.spec.uid, branch=agent.spec.lane["branch"],
                root=agent.spec.lane["root"], ahead=1, done=sha)

        def done_lines():
            return [ln for ln in audit if ln.startswith("LANE-DONE")]

        sha1, sha2 = "1" * 40, "2" * 40
        flag(a, sha1)
        card = win._pages[ws.id].card_for(a.id)
        card.set_lane_view(views[a.spec.uid])
        check("task done: the lane chip shows a check mark",
              "\u2713" in card.lane_mark.text(), card.lane_mark.text())
        check("task done: a done lane's chip turns green",
              card.lane_mark.property("lane") == "done",
              card.lane_mark.property("lane"))
        clash = lanes.Overlap(path="a.txt", peer_uid="", peer="main",
                              peer_branch="main", state="committed")
        check("task done: a file another lane changed keeps done, with a "
              "border", dataclasses.replace(
                  views[a.spec.uid], overlaps=[clash]).state == "done-overlap")
        fight = dataclasses.replace(clash, state="conflicts")
        check("task done: a real conflict outranks done",
              dataclasses.replace(views[a.spec.uid],
                                  overlaps=[clash, fight]).state == "conflict")
        card.set_lane_view(dataclasses.replace(views[a.spec.uid],
                                               overlaps=[clash]))
        check("task done: a done lane sharing a file shows green with a "
              "yellow border", card.lane_mark.property("lane") == "done-overlap"
              and "✓" in card.lane_mark.text(),
              card.lane_mark.property("lane"))
        from app import ui_theme
        qss = ui_theme.build_qss()
        rule = qss.split('#CardLane[lane="done-overlap"]', 1)[-1].split("}", 1)[0]
        check("task done: the done-overlap chip is green with a yellow border",
              "rgba(70,170,90" in rule
              and f"border-color: {ui_theme.Palette.YELLOW}" in rule, rule)
        tip = card.lane_mark.toolTip()
        check("task done: a done lane that merges clean says nothing about "
              "conflicts", "conflicts with another lane" not in tip, tip)
        check("task done: a verified flag's tooltip raises no doubt",
              "could not verify" not in tip, tip)
        card.set_lane_view(dataclasses.replace(
            views[a.spec.uid], overlaps=[clash],
            done_issues=["unreviewed", "dirty"]))
        tip = card.lane_mark.toolTip()
        check("task done: an unverified flag shows its own chip and a "
              "question mark", card.lane_mark.property("lane")
              == "done-unverified" and "✓?" in card.lane_mark.text(),
              (card.lane_mark.property("lane"), card.lane_mark.text()))
        check("task done: ...its tooltip names each failed check",
              "could not verify" in tip and "aihive-review" in tip
              and "uncommitted" in tip, tip)
        rule = qss.split('#CardLane[lane="done-unverified"]',
                         1)[-1].split("}", 1)[0]
        check("task done: the unverified chip has a dashed border",
              "dashed" in rule, rule)
        card.set_lane_view(dataclasses.replace(views[a.spec.uid],
                                               overlaps=[clash]))
        # a red done lane read as "fix me first": the conflict is the
        # integrator's to resolve when it ships the lane
        card.set_lane_view(dataclasses.replace(views[a.spec.uid],
                                               overlaps=[fight]))
        tip = card.lane_mark.toolTip()
        check("task done: a red done lane still ships and the integrator "
              "resolves its conflict",
              card.lane_mark.property("lane") == "conflict"
              and "It ships when you ask the integrator" in tip
              and "The integrator resolves that when it merges" in tip
              and "—" not in tip, tip)
        card.set_lane_view(views[a.spec.uid])
        win._on_lanes_changed(ws.id, dict(views))
        win._on_lanes_changed(ws.id, dict(views))
        check("task done: a lane read logs the flag once",
              len(done_lines()) == 1 and "Agent A" in done_lines()[0]
              and sha1[:7] in done_lines()[0], audit)
        check("task done: the flagged card gets no notice", told == [], told)

        win._toggle_integrator(ws.id, i)
        icard = win._pages[ws.id].card_for(i.id)
        icard.refresh_lane()
        check("lane chip: the integrator's chip paints the merge icon and "
              "an implementer's the lanes icon",
              icard.lane_mark._icon_name == "merge"
              and card.lane_mark._icon_name == "lanes",
              (icard.lane_mark._icon_name, card.lane_mark._icon_name))
        check("lane chip: the integrator's text is its role, with no glyph "
              "in front", icard.lane_mark.text() == "integrator",
              icard.lane_mark.text())
        from app import ui_theme
        from app.widgets.header_icons import LaneChip
        bare = LaneChip(card)
        check("lane chip: a chip with no text is the icon plus its padding",
              bare.sizeHint().width() == 2 * (1 + ui_theme.LANE_PAD_PX)
              + ui_theme.LANE_ICON_PX, bare.sizeHint().width())
        bare_h = bare.sizeHint().height()
        bare.setText("↑1")
        check("lane chip: gaining text keeps the chip's height",
              bare.sizeHint().height() == bare_h,
              (bare_h, bare.sizeHint().height()))
        # a crowded header squeezes the chip below its hint, and QToolButton
        # elided "integrator" to "int...tor": whole words drop instead
        bare.setText("integrator ↑1")
        full_w = bare.sizeHint().width()
        shown = []
        for w in (full_w, full_w - 1, 2 * (1 + ui_theme.LANE_PAD_PX)
                  + ui_theme.LANE_ICON_PX):
            bare.resize(w, bare_h)
            shown.append(bare.shown_text())
        check("lane chip: a squeezed chip drops the role word, then the "
              "counts, never eliding a word",
              shown == ["integrator ↑1", "↑1", ""]
              and bare.text() == "integrator ↑1", shown)
        bare.deleteLater()
        prompt = i.spec.system_prompt
        check("task done: the integrator's prompt has it merge only after a "
              "clean review", "GPT-6.2-Sol" in prompt
              and lanes.DONE_MARK in prompt)
        check("task done: the integrator's prompt has it start only when the "
              "user asks", "Start only when the user asks you to" in prompt
              and "never because a lane was flagged" in prompt)
        for attr, value in (("is_running", True), ("prompt_ready", True),
                            ("is_busy", False), ("is_waiting", False),
                            ("is_limit_blocked", False)):
            setattr(i, attr, lambda v=value: v)
        flag(a, sha2)
        flag(i, "e" * 40)
        win._on_lanes_changed(ws.id, dict(views))
        check("task done: a newer Task done commit is logged again",
              len(done_lines()) == 2 and sha2[:7] in done_lines()[1], audit)
        check("task done: the integrator's own merged flags are not logged",
              not any("Integrator" in ln for ln in done_lines()), audit)
        win._toggle_integrator(ws.id, i)
        win._toggle_integrator(ws.id, i)
        win._on_lanes_changed(ws.id, dict(views))
        check("task done: AI Hive never types into the integrator, idle or "
              "newly made", delivered == [], delivered)
        check("task done: no NUDGE line is written",
              not any(ln.startswith("NUDGE") for ln in audit), audit)
        for agent in list(ws.agents):
            win._close_agent(ws.id, agent.id)
        win.lane_ops.drain(60)
    win.close()
    app.processEvents()
    for lane in made:
        if os.path.isdir(lane["root"]):
            _drop_lane_folder(lane["root"])
    shutil.rmtree(tmp, ignore_errors=True)


def test_ship_lanes_from_integrator_chip():
    """The integrator's lane chip offers Ship finished lanes. It is the
    user's own ask: offered only on the integrator's chip, enabled only
    with a flagged lane and an idle integrator, confirmed by the user, and
    typed in once naming the flagged lanes. Cancel types nothing."""
    from PySide6.QtWidgets import QApplication
    from app import lanes
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-ship-win-"))
    work = _make_repo(tmp)
    win = create_main_window(SessionStore(path=tmp / "session.json"))
    win._save_timer.stop()
    ws = win.manager.create_workspace("Repo", str(work))
    made = []

    def laned(name, uid):
        lane = _lane_for(work, name, uid)
        made.append(lane)
        spec = build_spec(AgentKind.CLAUDE, name, cwd=lane["root"], pty=True)
        spec.uid = uid
        spec.lane = lane
        return win.manager.add_terminal(ws.id, spec, autostart=False)

    def ship_action(agent):
        menu = win._pages[ws.id].card_for(agent.id)._lane_menu()
        return next((act for act in menu.actions()
                     if act.text().startswith("Ship finished lanes")), None)

    with _stub_starts():
        a = laned("Agent A", "5a1e01" + "0" * 26)
        b = laned("Agent B", "5a1e02" + "0" * 26)
        i = laned("Integrator", "5a1eee" + "0" * 26)
        app.processEvents()
        delivered, audit, asked = [], [], []
        i.nudge = lambda text: (delivered.append(text), True)[1]
        win._store_audit = audit.append
        answer = [False]
        win._confirm_ship = lambda agent, done: (
            asked.append([v.branch for _a, v in done]), answer[0])[1]
        state = {"is_running": True, "prompt_ready": True,
                 "is_busy": False, "is_waiting": False}
        for attr in state:
            setattr(i, attr, lambda k=attr: state[k])
        views = {a.spec.uid: lanes.LaneView(
            uid=a.spec.uid, branch=a.spec.lane["branch"],
            root=a.spec.lane["root"], ahead=1, done="a" * 40),
            b.spec.uid: lanes.LaneView(
            uid=b.spec.uid, branch=b.spec.lane["branch"],
            root=b.spec.lane["root"], ahead=1)}

        check("ship: no integrator, no Ship item",
              ship_action(a) is None and ship_action(i) is None)
        win._toggle_integrator(ws.id, i)
        check("ship: a lane agent's chip has no Ship item",
              ship_action(a) is None)
        act = ship_action(i)
        check("ship: no flagged lane, the item is disabled",
              act is not None and not act.isEnabled(),
              act and act.toolTip())
        win._on_lanes_changed(ws.id, dict(views))
        act = ship_action(i)
        check("ship: a flagged lane enables it and counts it",
              act.isEnabled() and act.text() == "Ship finished lanes (1)"
              and "Agent A" in act.toolTip() and "Agent B" not in
              act.toolTip(), (act.text(), act.toolTip()))
        state["is_busy"] = True
        act = ship_action(i)
        check("ship: a busy integrator disables it, with the reason",
              not act.isEnabled() and "finished its turn" in act.toolTip(),
              act.toolTip())
        state["is_busy"] = False
        state["is_running"] = False
        check("ship: a stopped integrator disables it",
              not ship_action(i).isEnabled())
        state["is_running"] = True

        got = []
        card = win._pages[ws.id].card_for(i.id)
        card.laneActionRequested.connect(lambda aid, what: got.append(what))
        ship_action(i).trigger()
        check("ship: the item asks for the ship action", got == ["ship"], got)
        check("ship: Cancel types nothing",
              asked == [[a.spec.lane["branch"]]] and delivered == [],
              (asked, delivered))
        answer[0] = True
        ship_action(i).trigger()
        check("ship: OK types one request naming the flagged lane",
              len(delivered) == 1
              and a.spec.lane["branch"] in delivered[0]
              and b.spec.lane["branch"] not in delivered[0]
              and lanes.DONE_MARK in delivered[0]
              and "\n" not in delivered[0], delivered)
        check("ship: the request pins the confirmed Task done commit",
              ("a" * 12) in delivered[0], delivered)
        check("ship: the request is audited",
              any(ln.startswith("LANE-SHIP") and a.spec.lane["branch"] in ln
                  for ln in audit), audit)
        check("ship: an empty input box is not cleared first",
              not any(ln.startswith("LANE-SHIP-CLEAR") for ln in audit),
              audit)
        delivered.clear()

        # the confirm dialog runs its own event loop: what changed while it
        # was open decides, not what the menu saw
        told = []
        win._lane_message = lambda title, text: told.append(text)

        def busy_meanwhile(agent, done):
            state["is_busy"] = True
            return True
        win._confirm_ship = busy_meanwhile
        win._ship_lanes(ws.id, i)
        state["is_busy"] = False
        check("ship: an integrator that got busy behind the dialog gets "
              "nothing", delivered == [] and told
              and "finished its turn" in told[-1], (delivered, told))

        def flagged_meanwhile(agent, done):
            views[b.spec.uid] = dataclasses.replace(
                views[b.spec.uid], done="b" * 40)
            win._on_lanes_changed(ws.id, dict(views))
            return True
        win._confirm_ship = flagged_meanwhile
        win._ship_lanes(ws.id, i)
        check("ship: a lane flagged behind the dialog stops the send",
              delivered == [] and "changed while the dialog" in told[-1],
              (delivered, told))
        delivered.clear()
        win._ship_lanes(ws.id, a)
        check("ship: a non-integrator cannot ship", delivered == [])

        # text left in the integrator's input box is replaced, not typed
        # beside: the card Backspaces it away, and the request goes in once
        # Claude has drawn the box empty
        from app.widgets import terminal_view as tv

        settle = tv.EMPTY_SETTLE_MS + 150
        # the lane service's own polls would put the real, unflagged lanes
        # back while this part runs the event loop
        win.lane_service.blockSignals(True)
        win._on_lanes_changed(ws.id, dict(views))
        win._confirm_ship = lambda agent, done: True
        term = card.terminal
        keyed = []
        term.keyInput.connect(keyed.append)
        term.feed("\x1b[2J\x1b[H❯\xa0half a thought")
        win._ship_lanes(ws.id, i)
        check("ship: a leftover draft is Backspaced away first",
              keyed == ["\x7f" * len("half a thought")], keyed)
        check("ship: ...and the request waits for the box to be drawn empty",
              delivered == [] and audit
              and audit[-1].startswith("LANE-SHIP-CLEAR"),
              (delivered, audit[-1:]))
        act = ship_action(i)
        check("ship: a second ship waits while the box is being cleared",
              not act.isEnabled() and "being cleared" in act.toolTip(),
              act.toolTip())
        pump(settle)
        check("ship: ...the box not redrawn yet, nothing more goes out",
              delivered == [] and len(keyed) == 1, (delivered, keyed))
        term.feed("\r\x1b[2K❯\xa0")         # Claude draws the emptied box
        pump(settle)
        check("ship: the box drawn empty, the request goes in once",
              len(delivered) == 1 and len(keyed) == 1
              and audit[-1].startswith("LANE-SHIP "), (delivered, audit[-1:]))

        # Claude windows a tall draft: Backspacing what is painted brings
        # the rows above it into view, and they get a round of their own
        delivered.clear()
        keyed.clear()
        term.feed("\x1b[2J\x1b[H❯\xa0the painted tail")
        win._ship_lanes(ws.id, i)
        term.feed("\x1b[2J\x1b[H❯\xa0the start")     # the rows above it
        pump(settle)
        check("ship: a windowed draft gets a round per window",
              keyed == ["\x7f" * len("the painted tail"),
                        "\x7f" * len("the start")] and delivered == [],
              (keyed, delivered))
        term.feed("\r\x1b[2K❯\xa0")
        pump(settle)
        check("ship: ...then the request", len(delivered) == 1, delivered)

        # a caret parked at the box start walks right before Backspacing
        delivered.clear()
        keyed.clear()
        term.feed("\x1b[2J\x1b[H❯\xa0half a thought\x1b[1;3H")
        win._ship_lanes(ws.id, i)
        check("ship: a caret at the box start walks right, then Backspaces",
              keyed == ["\x1b[C" * 14, "\x7f" * 14], keyed)
        term.reset()                    # the child restarts meanwhile
        check("ship: a restart mid-clear drops the request and says why",
              delivered == [] and "restarted while" in told[-1]
              and not term.is_emptying(), (delivered, told[-1:]))
        # a scheduled message coming due mid-clear is typed straight to the
        # pty (_write_task_to_pty): the next round must not Backspace it
        keyed.clear()
        term.feed("\x1b[2J\x1b[H❯\xa0half a thought")
        win._ship_lanes(ws.id, i)
        i._write_task_to_pty("due now")
        term.feed("\x1b[2J\x1b[H❯\xa0due now")     # Claude draws it
        pump(settle)
        check("ship: a message typed in mid-clear keeps its text, and says "
              "why nothing shipped",
              delivered == [] and len(keyed) == 1
              and "got another message" in told[-1]
              and not term.is_emptying(), (delivered, keyed, told[-1:]))
        # ...and one typed after the box was drawn empty, not drawn yet:
        # the request would go in after it as one message
        keyed.clear()
        term.feed("\x1b[2J\x1b[H❯\xa0half a thought")
        win._ship_lanes(ws.id, i)
        term.feed("\r\x1b[2K❯\xa0")
        i._write_task_to_pty("due now")
        pump(settle)
        check("ship: ...a message typed as the box empties holds it too",
              delivered == [] and "got another message" in told[-1]
              and not term.is_emptying(), (delivered, told[-1:]))
        term.feed("\x1b[2J\x1b[H❯\xa0half a thought")
        win._ship_lanes(ws.id, i)
        term._send("y")                 # the user types meanwhile
        term.feed("\x1b[2J\x1b[H❯\xa0y")
        pump(settle)
        check("ship: typing into the box mid-clear keeps what was typed, "
              "and says why nothing shipped",
              delivered == [] and keyed[-1] == "y"
              and "You typed into" in told[-1], (delivered, told[-1:]))

        keyed.clear()
        told.clear()
        term.feed("❯\xa0half a thought")
        term._held_keys = []            # a clear of the user's still landing
        win._ship_lanes(ws.id, i)
        term._held_keys = None
        check("ship: a box that can't be emptied gets nothing, and says why",
              delivered == [] and keyed == [] and told
              and "could not clear" in told[-1], (delivered, told))
        saved = tv.EMPTY_TIMEOUT_MS
        tv.EMPTY_TIMEOUT_MS = 300
        try:
            told.clear()
            win._ship_lanes(ws.id, i)
            pump(600)                   # Claude never redraws the box
        finally:
            tv.EMPTY_TIMEOUT_MS = saved
        check("ship: a box that never empties gives up, unsent",
              delivered == [] and told and "could not clear" in told[-1]
              and not term.is_emptying(), (delivered, told))
        # the real dialog says the draft goes, caret at the box start too,
        # and its Cancel keeps it
        from PySide6.QtWidgets import QMessageBox
        shown = []
        real_exec = QMessageBox.exec
        QMessageBox.exec = lambda box: (shown.append(box.text()),
                                        QMessageBox.StandardButton.Cancel)[1]
        del win._confirm_ship           # back to the real one
        keyed.clear()
        try:
            term.feed("\x1b[2J\x1b[H❯\xa0kept draft\x1b[1;3H")
            win._ship_lanes(ws.id, i)
            term.feed("\x1b[2J\x1b[H❯\xa0")
            win._ship_lanes(ws.id, i)
        finally:
            QMessageBox.exec = real_exec
            win._confirm_ship = lambda agent, done: True
        check("ship: the dialog warns about text behind a caret at the box "
              "start", len(shown) == 2
              and "replaces the unsent text" in shown[0], shown)
        check("ship: ...but not for an empty box",
              "replaces the unsent text" not in shown[1], shown[1:])
        check("ship: ...and Cancel keeps the draft",
              keyed == [] and delivered == [], (keyed, delivered))
        keyed.clear()
        term.feed("\x1b[2J\x1b[H❯\xa0Try \"edit <filepath> to...\"\x1b[1;3H")
        win._ship_lanes(ws.id, i)
        check("ship: Claude's hint in an empty box is not cleared",
              len(delivered) == 1 and keyed == [], (delivered, keyed))
        win.lane_service.blockSignals(False)
        for agent in list(ws.agents):
            win._close_agent(ws.id, agent.id)
        win.lane_ops.drain(60)
    win.close()
    app.processEvents()
    for lane in made:
        if os.path.isdir(lane["root"]):
            _drop_lane_folder(lane["root"])
    shutil.rmtree(tmp, ignore_errors=True)


def test_auto_ship_plan():
    """auto_ship.plan, the pure half of auto-ship: what it waits for in
    each mode, what it leaves out, and that a flagged commit it already
    asked about holds the next ship until it lands."""
    from app import auto_ship, lanes

    def lane(uid, done="", ahead=0, dirty=(), working=False, view=True,
             exists=True, head="", error=""):
        root = f"C:/lanes/{uid}"
        v = (lanes.LaneView(uid=uid, branch=f"hive/{uid}", root=root,
                            ahead=ahead, dirty=list(dirty), done=done,
                            exists=exists, head=head or done, error=error)
             if view else None)
        return auto_ship.Lane(uids=(uid,), name=uid.upper(), root=root,
                              view=v, working=working)

    every = auto_ship.clean({"on": True})
    check("auto-ship: off by default, and off plans nothing",
          not auto_ship.is_on(auto_ship.clean(None))
          and not auto_ship.plan([lane("a", done="1" * 40)],
                                 auto_ship.clean(None)).ready)
    check("auto-ship: a pick with nobody in it is off",
          not auto_ship.is_on(auto_ship.clean(
              {"on": True, "all": False, "uids": []})))
    check("auto-ship: junk in a saved setting is dropped",
          auto_ship.clean({"on": "yes", "uids": [3, "", "u1", "u1"],
                           "sent": [["k"], ["k", "s"], 5]})
          == {"on": False, "all": True, "uids": ["u1"],
              "sent": [["k", "s"]]})
    check("auto-ship: a scope that is not a bool loads off",
          not auto_ship.is_on(auto_ship.clean(
              {"on": True, "all": "false", "uids": ["u1"]})))
    check("auto-ship: a saved setting of the wrong shape loads off, never "
          "raises", auto_ship.clean({"on": True, "uids": 1, "sent": True})
          == {"on": True, "all": True, "uids": [], "sent": []})
    a, b, idle = (lane("a", done="1" * 40, ahead=2),
                  lane("b", ahead=1), lane("c"))
    p = auto_ship.plan([a, b, idle], every)
    check("auto-ship: every lane waits for a lane with work that is not "
          "done", not p.ready and p.waiting == ["B is not done yet"],
          p.waiting)
    b = lane("b", done="2" * 40, ahead=1)
    p = auto_ship.plan([a, b, idle], every)
    check("auto-ship: ...and leaves out a lane with no work, no commits "
          "and an idle agent", p.ready
          and [ln.name for ln in p.ship] == ["A", "B"], p.waiting)
    p = auto_ship.plan([a, b, lane("c", working=True)], every)
    check("auto-ship: an agent at work without a commit yet still holds "
          "it", not p.ready and "C is not done yet" in p.waiting, p.waiting)
    p = auto_ship.plan([a, lane("b", done="2" * 40, working=True)], every)
    check("auto-ship: a done lane whose agent is still working holds it",
          not p.ready and p.waiting == ["B is still working"], p.waiting)
    p = auto_ship.plan([a, lane("b", view=False)], every)
    check("auto-ship: a lane not read yet holds it", not p.ready, p.waiting)
    p = auto_ship.plan([a, lane("b", done="2" * 40, exists=False)], every)
    check("auto-ship: a missing lane folder holds it", not p.ready,
          p.waiting)
    p = auto_ship.plan([a, lane("b", exists=False)], every)
    check("auto-ship: ...even one that reads as empty", not p.ready,
          p.waiting)
    p = auto_ship.plan([a, lane("b", error="git failed")], every)
    check("auto-ship: a lane git could not read holds it", not p.ready,
          p.waiting)
    p = auto_ship.plan([a, lane("b", done="2" * 40, ahead=2,
                                head="3" * 40)], every)
    check("auto-ship: commits after a lane's Task done hold it",
          not p.ready and any("after its" in w for w in p.waiting),
          p.waiting)
    check("auto-ship: nothing at all to ship is not ready",
          not auto_ship.plan([idle], every).ready)

    picked = auto_ship.clean({"on": True, "all": False, "uids": ["b"]})
    p = auto_ship.plan([lane("a", ahead=3), b], picked)
    check("auto-ship: picked lanes ship without waiting for the others",
          p.ready and [ln.name for ln in p.ship] == ["B"], p.waiting)
    p = auto_ship.plan([lane("a", done="1" * 40), lane("b", ahead=1)],
                       picked)
    check("auto-ship: ...and a done lane that was not picked ships nothing",
          not p.ready and p.waiting == ["B is not done yet"], p.waiting)

    sent = dict(every, sent=[[a.key, a.view.done]])
    p = auto_ship.plan([a, b], sent)
    check("auto-ship: a flagged commit already sent holds the ship until "
          "it lands", not p.ready and any("not in the base yet" in w
                                          for w in p.waiting), p.waiting)
    check("auto-ship: a sent flag the lane still shows is kept",
          auto_ship.prune_sent(sent, [a, b]) == sent["sent"])
    check("auto-ship: a lane not read yet keeps its sent flag",
          auto_ship.prune_sent(sent, [lane("a", view=False)])
          == sent["sent"])
    check("auto-ship: a missing folder or failed read keeps it too",
          auto_ship.prune_sent(sent, [lane("a", exists=False)])
          == sent["sent"]
          and auto_ship.prune_sent(sent, [lane("a", error="x")])
          == sent["sent"])
    check("auto-ship: a landed or replaced flag, or a closed lane, is "
          "forgotten",
          auto_ship.prune_sent(sent, [lane("a", ahead=0)]) == []
          and auto_ship.prune_sent(sent, [lane("a", done="9" * 40)]) == []
          and auto_ship.prune_sent(sent, [b]) == [])
    names = {"a": "Agent 3", "b": "Agent 4"}
    check("auto-ship: the menu says what it waits for",
          auto_ship.describe(None, names) == "off"
          and auto_ship.describe(every, names) == "every lane"
          and auto_ship.describe(auto_ship.clean(
              {"on": True, "all": False, "uids": ["a", "b"]}), names)
          == "Agent 3, Agent 4")


def test_auto_ship_from_integrator_chip():
    """The integrator chip's Auto-ship: the user's Ship finished lanes,
    given ahead of time. It waits SETTLE_S after the last flag, then for a
    lane read that began after the wait, never clears a draft, asks once
    per flagged commit, ships only the picked lanes when the user picked,
    and goes off with the integrator role."""
    from PySide6.QtWidgets import QApplication
    from app import auto_ship, lanes
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from app.workspace_manager import WorkspaceManager
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-autoship-"))
    work = _make_repo(tmp)
    win = create_main_window(SessionStore(path=tmp / "session.json"))
    win._save_timer.stop()
    ws = win.manager.create_workspace("Repo", str(work))
    made = []

    def laned(name, uid):
        lane = _lane_for(work, name, uid)
        made.append(lane)
        spec = build_spec(AgentKind.CLAUDE, name, cwd=lane["root"], pty=True)
        spec.uid = uid
        spec.lane = lane
        return win.manager.add_terminal(ws.id, spec, autostart=False)

    def menu_item(agent, prefix):
        menu = win._pages[ws.id].card_for(agent.id)._lane_menu()
        return next((act for act in menu.actions()
                     if act.text().startswith(prefix)), None)

    with _stub_starts():
        a = laned("Agent A", "a0700a" + "0" * 26)
        b = laned("Agent B", "a0700b" + "0" * 26)
        i = laned("Integrator", "a070ee" + "0" * 26)
        app.processEvents()
        # the lane service's own polls would put the real, unflagged lanes
        # back between the steps below
        win.lane_service.blockSignals(True)
        delivered, audit, told = [], [], []
        i.nudge = lambda text: (delivered.append(text), True)[1]
        win._store_audit = audit.append
        win._lane_message = lambda title, text: told.append(text)
        state = {"is_running": True, "prompt_ready": True,
                 "is_busy": False, "is_waiting": False}
        for attr in state:
            setattr(i, attr, lambda k=attr: state[k])
        a_busy = [False]
        a.is_busy = lambda: a_busy[0]
        answer = [None]
        asked = []
        win._ask_auto_ship = lambda name, cfg, rows, _ws="": (
            asked.append([(n, st) for _u, n, st in rows]), answer[0])[1]

        def views(da="", db="", read=None):
            read = time.time() if read is None else read
            return {a.spec.uid: lanes.LaneView(
                uid=a.spec.uid, branch=a.spec.lane["branch"],
                root=a.spec.lane["root"], ahead=1, done=da, read_at=read),
                b.spec.uid: lanes.LaneView(
                uid=b.spec.uid, branch=b.spec.lane["branch"],
                root=b.spec.lane["root"], ahead=1, done=db, read_at=read)}

        def wait_out():
            # the settle wait, passed without sleeping a minute
            entry = win._auto_ship_pending[ws.id]
            entry["since"] -= auto_ship.SETTLE_S
            entry["wall"] -= auto_ship.SETTLE_S

        check("auto-ship: no integrator, no Auto-ship item",
              menu_item(i, "Auto-ship") is None)
        win._toggle_integrator(ws.id, i)
        check("auto-ship: a lane agent's chip has no Auto-ship item",
              menu_item(a, "Auto-ship") is None)
        act = menu_item(i, "Auto-ship")
        check("auto-ship: the integrator's chip offers it, off",
              act is not None and act.isEnabled()
              and act.text() == "Auto-ship (off)…", act and act.text())
        win._on_lanes_changed(ws.id, views(da="1" * 40))
        answer[0] = None
        act.trigger()
        check("auto-ship: the dialog lists the other lanes with their state",
              asked == [[("Agent A", "done"), ("Agent B", "not done")]],
              asked)
        check("auto-ship: Cancel changes nothing",
              not auto_ship.is_on(ws.auto_ship))
        answer[0] = {"on": True, "all": True, "uids": []}
        menu_item(i, "Auto-ship").trigger()
        icard = win._pages[ws.id].card_for(i.id)
        check("auto-ship: turned on for every lane, the chip says auto",
              auto_ship.is_on(ws.auto_ship) and ws.auto_ship["all"]
              and icard.lane_mark.text().startswith("integrator auto")
              and menu_item(i, "Auto-ship").text()
              == "Auto-ship (every lane)…"
              and "Auto-ship is on" in icard.lane_mark.toolTip(),
              (ws.auto_ship, icard.lane_mark.text()))
        check("auto-ship: setting it is audited",
              any(ln.startswith("AUTOSHIP-SET") for ln in audit), audit)
        check("auto-ship: its timer runs while it is on",
              win._auto_ship_timer.isActive())

        win._on_lanes_changed(ws.id, views(da="1" * 40))
        check("auto-ship: one lane still working ships nothing",
              delivered == [] and ws.id not in win._auto_ship_pending)
        win._on_lanes_changed(ws.id, views(da="1" * 40, db="2" * 40))
        check("auto-ship: every lane done starts the wait, nothing typed",
              delivered == [] and ws.id in win._auto_ship_pending
              and any(ln.startswith("AUTOSHIP-SETTLE") for ln in audit),
              audit[-2:])
        win._check_auto_ship(ws.id)
        check("auto-ship: ...and nothing goes in before the wait is over",
              delivered == [])
        wait_out()
        poked = []
        real_poke = win.lane_service.poke
        win.lane_service.poke = lambda: poked.append(1)
        win._check_auto_ship(ws.id)
        check("auto-ship: after the wait it reads the lanes again first",
              delivered == [] and poked == [1], (delivered, poked))
        a_busy[0] = True
        win._on_lanes_changed(ws.id, views(da="1" * 40, db="2" * 40))
        check("auto-ship: a done agent that went back to work resets it",
              delivered == [] and ws.id not in win._auto_ship_pending,
              delivered)
        a_busy[0] = False
        a.turn_pending = lambda: True
        win._on_lanes_changed(ws.id, views(da="1" * 40, db="2" * 40))
        check("auto-ship: a quiet turn still open counts as working",
              ws.id not in win._auto_ship_pending)
        del a.turn_pending
        win._on_lanes_changed(ws.id, views(da="1" * 40, db="2" * 40))
        wait_out()
        state["is_busy"] = True
        win._on_lanes_changed(ws.id, views(da="1" * 40, db="2" * 40))
        check("auto-ship: a busy integrator is waited for",
              delivered == [] and any(ln.startswith("AUTOSHIP-WAIT")
                                      for ln in audit), audit[-1:])
        state["is_busy"] = False
        i.turn_pending = lambda: True
        win._check_auto_ship(ws.id)
        check("auto-ship: an integrator turn still open is waited for",
              delivered == [])
        del i.turn_pending
        term = icard.terminal
        keyed = []
        term.keyInput.connect(keyed.append)
        term.feed("\x1b[2J\x1b[H❯\xa0half a thought")
        win._check_auto_ship(ws.id)
        check("auto-ship: text in the integrator's box is waited out, "
              "never Backspaced", delivered == [] and keyed == [],
              (delivered, keyed))
        term.feed("\r\x1b[2K❯\xa0")
        win._check_auto_ship(ws.id)
        check("auto-ship: the wait over, a fresh read and a free integrator: "
              "one request naming both lanes",
              len(delivered) == 1 and a.spec.lane["branch"] in delivered[0]
              and b.spec.lane["branch"] in delivered[0]
              and "auto-ship" in delivered[0] and "\n" not in delivered[0]
              and keyed == [], delivered)
        check("auto-ship: the ask is audited",
              any(ln.startswith("AUTOSHIP-ASK") for ln in audit)
              and any(ln.startswith("LANE-SHIP ") and "auto=1" in ln
                      for ln in audit), audit[-3:])
        check("auto-ship: every lane stays on after a ship",
              auto_ship.is_on(ws.auto_ship) and len(ws.auto_ship["sent"]) == 2,
              ws.auto_ship)
        delivered.clear()
        win._on_lanes_changed(ws.id, views(da="1" * 40, db="2" * 40))
        wait_out() if ws.id in win._auto_ship_pending else None
        win._check_auto_ship(ws.id)
        check("auto-ship: the same flagged commits are never asked about "
              "twice", delivered == [], delivered)
        win.lane_service.poke = real_poke

        # picked lanes: B only, A's newer flag waits for the user
        answer[0] = {"on": True, "all": False, "uids": [b.spec.uid]}
        menu_item(i, "Auto-ship").trigger()
        check("auto-ship: picked lanes show by name",
              menu_item(i, "Auto-ship").text() == "Auto-ship (Agent B)…",
              menu_item(i, "Auto-ship").text())
        check("auto-ship: changing the setting keeps what was sent",
              len(ws.auto_ship["sent"]) == 2, ws.auto_ship)
        win._on_lanes_changed(ws.id, views(da="3" * 40, db="4" * 40))
        wait_out()
        win._on_lanes_changed(ws.id, views(da="3" * 40, db="4" * 40))
        check("auto-ship: a picked lane ships alone",
              len(delivered) == 1 and b.spec.lane["branch"] in delivered[0]
              and a.spec.lane["branch"] not in delivered[0], delivered)
        check("auto-ship: ...leaves the pick, and an empty pick is off",
              not auto_ship.is_on(ws.auto_ship)
              and "auto" not in icard.lane_mark.text().split(),
              (ws.auto_ship, icard.lane_mark.text()))
        check("auto-ship: nothing armed, the timer stops",
              not win._auto_ship_timer.isActive())

        # a click on Ship finished lanes counts as asked, too, and takes a
        # picked lane out of the pick
        answer[0] = {"on": True, "all": False,
                     "uids": [a.spec.uid, b.spec.uid]}
        menu_item(i, "Auto-ship").trigger()
        win._on_lanes_changed(ws.id, views(da="3" * 40))
        delivered.clear()
        win._confirm_ship = lambda agent, done: True
        win._ship_lanes(ws.id, i)
        check("auto-ship: a ship by click is remembered as sent",
              len(delivered) == 1
              and [auto_ship.lane_key(a.spec.lane["root"]), "3" * 40]
              in ws.auto_ship["sent"], ws.auto_ship)
        check("auto-ship: ...and a picked lane it shipped leaves the pick",
              ws.auto_ship["uids"] == [b.spec.uid] and ws.auto_ship["on"],
              ws.auto_ship)

        # an auto-ship waiting for a woken integrator goes unsent once the
        # user changes the setting
        from PySide6.QtCore import QTimer as _QTimer
        win._ship_waking[i.spec.uid] = {
            "ws_id": ws.id, "agent": i, "sid": i.spec.session_id,
            "done": [], "only": frozenset({b.spec.uid}),
            "woke_at": time.time(), "deadline": time.monotonic() + 60,
            "timer": _QTimer(win),
            "auto_gen": win._auto_ship_gen.get(ws.id, 0)}
        answer[0] = {"on": False, "all": True, "uids": []}
        menu_item(i, "Auto-ship").trigger()
        win._ship_wake_tick(i.spec.uid)
        check("auto-ship: turning it off cancels a request waiting for the "
              "integrator to wake", i.spec.uid not in win._ship_waking
              and told and "changed auto-ship" in told[-1], told[-1:])
        told.clear()
        # ...and one whose lanes stopped being ready while it woke goes
        # unsent, quietly: the next look starts the wait again
        a_busy[0] = True
        sent_before = len(delivered)
        win._ship_waking[i.spec.uid] = {
            "ws_id": ws.id, "agent": i, "sid": i.spec.session_id,
            "done": [], "only": frozenset({a.spec.uid}),
            "woke_at": time.time(), "deadline": time.monotonic() + 60,
            "timer": _QTimer(win),
            "auto_gen": win._auto_ship_gen.get(ws.id, 0),
            "auto_sig": ((auto_ship.lane_key(a.spec.lane["root"]),
                          "3" * 40),),
            "auto_sent": [], "auto_all": False, "auto_uids": [a.spec.uid]}
        win._ship_wake_tick(i.spec.uid)
        a_busy[0] = False
        check("auto-ship: a lane back at work while the integrator woke "
              "drops the request", i.spec.uid not in win._ship_waking
              and len(delivered) == sent_before and told == []
              and any(ln.startswith("AUTOSHIP-DROP") for ln in audit),
              audit[-1:])
        check("auto-ship: ...and puts the setting back, unsent",
              ws.auto_ship["on"] and ws.auto_ship["uids"] == [a.spec.uid]
              and ws.auto_ship["sent"] == [], ws.auto_ship)
        # the integrator role toggled while it woke (which disarms auto-ship
        # without the dialog): the wake never puts the old setting back
        win._ship_waking[i.spec.uid] = {
            "ws_id": ws.id, "agent": i, "sid": i.spec.session_id,
            "done": [], "only": frozenset({a.spec.uid}),
            "woke_at": time.time(), "deadline": time.monotonic() + 60,
            "timer": _QTimer(win),
            "auto_gen": win._auto_ship_gen.get(ws.id, 0),
            "auto_sig": ((auto_ship.lane_key(a.spec.lane["root"]),
                          "3" * 40),),
            "auto_sent": [], "auto_all": False, "auto_uids": [a.spec.uid],
            "auto_cfg": auto_ship.scope_of(ws.auto_ship)}
        win.manager.set_integrator(ws.id, "")
        win.manager.set_integrator(ws.id, i.id)
        a_busy[0] = True
        win._ship_wake_tick(i.spec.uid)
        a_busy[0] = False
        check("auto-ship: a role change while the integrator woke drops the "
              "request and leaves auto-ship off",
              i.spec.uid not in win._ship_waking
              and not auto_ship.is_on(ws.auto_ship)
              and told and "turned off" in told[-1], (ws.auto_ship, told[-1:]))
        told.clear()
        # an asleep integrator whose child is still stopping can't be woken
        # yet: auto-ship waits, rather than record an ask it can't make
        answer[0] = {"on": True, "all": True, "uids": []}
        menu_item(i, "Auto-ship").trigger()
        sent_now = list(ws.auto_ship["sent"])
        sent_count = len(delivered)
        i.is_asleep = lambda: True
        win.lane_service.poke = lambda: None
        win._on_lanes_changed(ws.id, views(da="5" * 40, db="6" * 40))
        wait_out()
        win._on_lanes_changed(ws.id, views(da="5" * 40, db="6" * 40))
        check("auto-ship: an integrator still going to sleep is waited for",
              len(delivered) == sent_count and told == []
              and ws.auto_ship["sent"] == sent_now
              and any("going to sleep" in ln for ln in audit), audit[-1:])
        del i.is_asleep
        win.lane_service.poke = real_poke
        win._auto_ship_pending.pop(ws.id, None)

        # persisted with the workspace, restored only with its integrator
        answer[0] = {"on": True, "all": False, "uids": [a.spec.uid]}
        menu_item(i, "Auto-ship").trigger()
        saved = win.manager.to_session_dict()
        wd = next(w for w in saved["workspaces"] if w["id"] == ws.id)
        check("auto-ship: saved with the workspace",
              wd["auto_ship"]["on"] and wd["auto_ship"]["uids"]
              == [a.spec.uid], wd.get("auto_ship"))
        mgr = WorkspaceManager()
        ws2 = type(ws)(id="w2", name="x", project_path=str(work))
        mgr._restore_auto_ship(ws2, wd)
        check("auto-ship: a workspace restored without its integrator "
              "loads it off", not auto_ship.is_on(ws2.auto_ship))
        saved_lane = dict(b.spec.lane)
        answer[0] = {"on": True, "all": False, "uids": [b.spec.uid]}
        menu_item(i, "Auto-ship").trigger()
        win.manager.clear_agent_lane(ws.id, b.id)
        check("auto-ship: a picked lane that failed to be created turns it "
              "off", not auto_ship.is_on(ws.auto_ship), ws.auto_ship)
        b.spec.lane = saved_lane
        # every lane, with a box still ticked from before: no stale pick is
        # kept, so a lane that fails to be created leaves it on
        answer[0] = {"on": True, "all": True, "uids": [b.spec.uid]}
        menu_item(i, "Auto-ship").trigger()
        check("auto-ship: every-lane mode keeps no picks",
              ws.auto_ship["all"] and ws.auto_ship["uids"] == [],
              ws.auto_ship)
        win.manager.clear_agent_lane(ws.id, b.id)
        check("auto-ship: ...so a lane that fails to be created leaves "
              "every-lane mode on", auto_ship.is_on(ws.auto_ship),
              ws.auto_ship)
        b.spec.lane = saved_lane
        answer[0] = {"on": True, "all": False, "uids": [a.spec.uid]}
        menu_item(i, "Auto-ship").trigger()
        win._close_agent(ws.id, a.id)
        check("auto-ship: a closed agent leaves the pick, and an empty pick "
              "is off", not auto_ship.is_on(ws.auto_ship)
              and ws.auto_ship["uids"] == [], ws.auto_ship)
        answer[0] = {"on": True, "all": True, "uids": []}
        menu_item(i, "Auto-ship").trigger()
        win.manager.set_auto_ship(ws.id, {**ws.auto_ship,
                                          "sent": [["k", "s"]]})
        win._toggle_integrator(ws.id, i)
        check("auto-ship: stopping the integrator role turns it off",
              not auto_ship.is_on(ws.auto_ship), ws.auto_ship)
        check("auto-ship: ...but keeps what was already asked for",
              ws.auto_ship["sent"] == [["k", "s"]], ws.auto_ship)
        check("auto-ship: no message box was raised", told == [], told)
        win.lane_service.blockSignals(False)
        for agent in list(ws.agents):
            win._close_agent(ws.id, agent.id)
        win.lane_ops.drain(60)
    win.close()
    app.processEvents()
    for lane in made:
        if os.path.isdir(lane["root"]):
            _drop_lane_folder(lane["root"])
    shutil.rmtree(tmp, ignore_errors=True)


@contextlib.contextmanager
def _new_claude():
    """A Claude Code that takes new instructions on a resume. The app looks
    for that in claude.exe, which a PC without Claude Code doesn't have."""
    from app import providers
    real = providers.claude_takes_fresh_prompt
    providers.claude_takes_fresh_prompt = lambda _program: True
    try:
        yield
    finally:
        providers.claude_takes_fresh_prompt = real


def test_ship_fresh_conversation():
    """Before a ship, an integrator whose big conversation fell out of the
    prompt cache starts a new one. Never while it is cached (right after a
    merge), small, drafted in, or still owes a ship."""
    from PySide6.QtWidgets import QApplication
    from app import auto_ship, lanes
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from app.widgets import main_window as mw
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-ship-fresh-"))
    work = _make_repo(tmp)
    win = create_main_window(SessionStore(path=tmp / "session.json"))
    win._save_timer.stop()
    ws = win.manager.create_workspace("Repo", str(work))
    made = []

    def laned(name, uid, sid):
        lane = _lane_for(work, name, uid)
        made.append(lane)
        spec = build_spec(AgentKind.CLAUDE, name, cwd=lane["root"], pty=True)
        spec.uid, spec.lane = uid, lane
        agent = win.manager.add_terminal(ws.id, spec, autostart=False)
        agent.spec.session_id = sid
        return agent

    with _stub_starts() as starts, _new_claude():
        a = laned("Agent A", "5d1e01" + "0" * 26,
                  "5d1e0a00-0000-4000-8000-000000000001")
        i = laned("Integrator", "5d1eee" + "0" * 26,
                  "5d1e0a00-0000-4000-8000-0000000000ee")
        app.processEvents()
        win._toggle_integrator(ws.id, i)
        old = i.spec.session_id
        now = {"cache": "cached", "size": mw.FRESH_SHIP_TOKENS + 1,
               "draft": False, "run": True}
        i.cache_state = lambda: now["cache"]
        i.context_tokens = lambda: now["size"]
        i.stop_would_lose = lambda *_a: ""
        i.is_running = lambda: now["run"]
        i.prompt_ready = lambda: now["run"]
        i.is_busy = i.is_waiting = lambda: False
        win._maybe_draft = lambda _a: now["draft"]
        audit, delivered, told = [], [], []
        i.nudge = lambda text: (delivered.append(text), True)[1]
        win._store_audit = audit.append
        win._lane_message = lambda title, text: told.append(text)
        win._confirm_ship = lambda agent, done: True
        root = a.spec.lane["root"]
        win._on_lanes_changed(ws.id, {a.spec.uid: lanes.LaneView(
            uid=a.spec.uid, branch=a.spec.lane["branch"], root=root,
            ahead=1, done="a" * 40)})
        stale = lambda: win._stale_for_ship(ws, i)     # noqa: E731
        check("ship fresh: a cached conversation stays, however big",
              not stale())
        now["cache"] = "uncached"
        check("ship fresh: a big one out of the cache goes", stale())
        now["size"] = mw.FRESH_SHIP_TOKENS - 1
        check("ship fresh: a small one stays", not stale())
        now.update(size=mw.FRESH_SHIP_TOKENS + 1, draft=True)
        check("ship fresh: so does one with text in its box", not stale())
        now["draft"] = False
        win.manager.set_auto_ship(ws.id, {
            **ws.auto_ship, "sent": [[auto_ship.lane_key(root),
                                         "a" * 40]]})
        check("ship fresh: and one that was asked to ship what has not "
              "landed", not stale())
        win.manager.set_auto_ship(ws.id, {**ws.auto_ship, "sent": []})
        i.event_waits = lambda: [object()]
        check("ship fresh: and one a message waits for lanes in, which no "
              "other conversation gets", not stale())
        del i.event_waits

        i.set_live_model("Opus 4.8", "high")
        i.spec.model = "claude-opus-5-6"
        check("ship fresh: nor one on another model than it would come back "
              "on", i.restart_moves_model() and not stale())
        i.set_live_model(i._seed_model(), "max")
        check("ship fresh: nor one on /effort max, which no new one starts "
              "on", i.restart_moves_model() and not stale())
        i.set_live_model(i._seed_model(), "high")
        i.spec.effort = "high"
        # shifted into auto by the user, as the manager keeps it
        i.spec.set_permission_mode("auto")
        i.spec.launch_permission_mode = ""
        real = i.restart

        def restart(**kw):
            now["run"] = False
            real(**kw)
        i.restart = restart
        win._ship_lanes(ws.id, i)
        uid = i.spec.uid
        check("ship fresh: Ship restarts it in a new conversation, and waits "
              "for its prompt", i.spec.session_id not in ("", old)
              and not delivered and uid in win._ship_waking and not told
              and any(f"was={old}" in x for x in audit), (audit, told))
        check("ship fresh: it comes back in the permission mode it was in",
              i.spec.permission_mode == "auto"
              and i.permission_mode() == "auto")
        check("ship fresh: a new one is never left again at once",
              not stale())
        now["run"] = True
        win._ship_wake_tick(uid)
        check("ship fresh: the request goes into the new one, once",
              len(delivered) == 1 and uid not in win._ship_waking and not told,
              (delivered, told))
        check("ship fresh: after that ship the rule holds for it too",
              win._stale_for_ship(ws, i, []))
        check("ship fresh: the lane's own agent was not touched",
              starts.cwds("Agent A") == [])
        for agent in list(ws.agents):
            win._close_agent(ws.id, agent.id)
        win.lane_ops.drain(60)
    win.close()
    app.processEvents()
    for lane in made:
        if os.path.isdir(lane["root"]):
            _drop_lane_folder(lane["root"])
    shutil.rmtree(tmp, ignore_errors=True)


def test_ship_wakes_only_the_asleep_integrator():
    """Shipping needs one agent awake, the integrator. Ship finished lanes
    on an asleep integrator resumes its conversation and types the request
    once its prompt is free, never sooner. A resume that fell back to a new
    conversation, a line the user sent meanwhile, a draft in its box or a
    prompt that never frees up sends nothing. The lane agent whose work
    ships stays asleep: its flag counts, its idle lane fast-forwards, and
    Close merged agents takes it asleep."""
    import types

    from PySide6.QtWidgets import QApplication
    from app import lanes
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-ship-wake-"))
    work = _make_repo(tmp)
    win = create_main_window(SessionStore(path=tmp / "session.json"))
    win._save_timer.stop()
    ws = win.manager.create_workspace("Repo", str(work))
    made = []

    def laned(name, uid, sid):
        lane = _lane_for(work, name, uid)
        made.append(lane)
        spec = build_spec(AgentKind.CLAUDE, name, cwd=lane["root"], pty=True)
        spec.uid = uid
        spec.lane = lane
        agent = win.manager.add_terminal(ws.id, spec, autostart=False)
        agent.spec.session_id = sid
        return agent

    with _stub_starts() as starts, _new_claude():
        a = laned("Agent A", "5c1e01" + "0" * 26,
                  "5c1e0a00-0000-4000-8000-000000000001")
        i = laned("Integrator", "5c1eee" + "0" * 26,
                  "5c1e0a00-0000-4000-8000-0000000000ee")
        app.processEvents()
        win._toggle_integrator(ws.id, i)
        state = {"is_running": False, "prompt_ready": False,
                 "is_busy": False, "is_waiting": False}
        for attr in state:
            setattr(i, attr, lambda k=attr: state[k])
        sid = i.spec.session_id

        def asleep(agent, verify=False):
            # put_to_sleep's arming, on an agent whose child has exited.
            # verify=True has the start check the pinned transcript first.
            if agent is i:
                state.update(is_running=False, prompt_ready=False)
                i.spec.session_id = sid
            agent.spec.resume = True
            agent._verify_resume_target = verify
            agent.mark_asleep()

        def boot():
            state.update(is_running=True, prompt_ready=True)

        asleep(a)
        asleep(i)
        delivered, audit, told, asked = [], [], [], []
        i.nudge = lambda text: (delivered.append(text), True)[1]
        win._store_audit = audit.append
        win._lane_message = lambda title, text: told.append(text)
        win._confirm_ship = lambda agent, done: (
            asked.append(agent.is_asleep()), True)[1]
        views = {a.spec.uid: lanes.LaneView(
            uid=a.spec.uid, branch=a.spec.lane["branch"],
            root=a.spec.lane["root"], ahead=1, done="a" * 40)}
        win._on_lanes_changed(ws.id, dict(views))
        uid = i.spec.uid

        label, enabled, tip = win._ship_offer(ws, i)
        check("ship wake: an asleep integrator keeps Ship enabled and says "
              "it resumes it", enabled and "Resumes Integrator's" in tip
              and "Agent A" in tip, (enabled, tip))
        win._ship_lanes(ws.id, i)
        check("ship wake: the user confirmed while it slept",
              asked == [True], asked)
        check("ship wake: OK starts the integrator, and only it",
              starts.cwds("Integrator") == [i.spec.lane["root"]]
              and starts.cwds("Agent A") == [] and not i.is_asleep()
              and a.is_asleep(), starts.calls)
        check("ship wake: the start resumes the slept-in conversation",
              i.spec.session_id == sid
              and "--resume" in starts.calls[-1][2], starts.calls[-1])
        check("ship wake: nothing is typed while it boots",
              delivered == [] and uid in win._ship_waking
              and any(ln.startswith("LANE-SHIP-WAKE") for ln in audit),
              (delivered, audit))
        _l, enabled, tip = win._ship_offer(ws, i)
        check("ship wake: a second Ship waits for the first",
              not enabled and "waking up" in tip, tip)
        state["is_running"] = True
        win._ship_wake_tick(uid)
        check("ship wake: a child without its prompt yet gets nothing",
              delivered == [] and uid in win._ship_waking)
        boot()
        state["is_busy"] = True
        win._ship_wake_tick(uid)
        check("ship wake: a resume still drawing its replay gets nothing",
              delivered == [] and uid in win._ship_waking)
        state["is_busy"] = False
        term = win._pages[ws.id].card_for(i.id).terminal
        term.feed("\x1b[2J\x1b[H> half a prompt")
        win._ship_wake_tick(uid)
        check("ship wake: a draft in its box holds the request",
              delivered == [] and uid in win._ship_waking)
        term.feed("\x1b[2J\x1b[H> half a prompt\x1b[1;3H")
        win._ship_wake_tick(uid)
        check("ship wake: ...a draft behind a caret at the box start too, "
              "which has_draft misses",
              delivered == [] and uid in win._ship_waking
              and not term.has_draft())
        term.feed("\x1b[2J\x1b[H> ")
        win._ship_wake_tick(uid)
        check("ship wake: a free prompt gets the request, once",
              len(delivered) == 1 and a.spec.lane["branch"] in delivered[0]
              and ("a" * 12) in delivered[0] and uid not in win._ship_waking
              and told == [], (delivered, told))
        win._ship_wake_tick(uid)
        check("ship wake: the lane agent slept through it",
              len(delivered) == 1 and a.is_asleep()
              and starts.cwds("Agent A") == [])

        # a start that falls back to a new conversation gets nothing. The
        # sandbox has no Claude projects folder, which proves nothing, so
        # the pinned transcript is made provably gone here.
        from app import session_sync
        delivered.clear()
        asleep(i, verify=True)
        real_nowhere = session_sync.written_nowhere
        session_sync.written_nowhere = lambda _sid: True
        try:
            win._ship_lanes(ws.id, i)
        finally:
            session_sync.written_nowhere = real_nowhere
        check("ship wake: a resume that started a new conversation is not "
              "asked to ship", delivered == [] and i.spec.session_id != sid
              and uid not in win._ship_waking
              and "started a new one" in told[-1], (delivered, told))

        # the user's own line goes first
        asleep(i)
        win._ship_lanes(ws.id, i)
        boot()
        i._last_submit_ts = time.time() + 5
        win._ship_wake_tick(uid)
        i._last_submit_ts = 0.0
        check("ship wake: a line the user sent while it woke cancels it",
              delivered == [] and uid not in win._ship_waking
              and "Integrator got another message" in told[-1], told[-1:])

        # a woken child that dies ends the wait at once, with that reason
        from app.terminal_agent import AgentStatus
        asleep(i)
        win._ship_lanes(ws.id, i)
        state["is_running"] = True
        win._ship_wake_tick(uid)
        state["is_running"] = False
        i.status = AgentStatus.CRASHED
        win._ship_wake_tick(uid)
        i.status = AgentStatus.IDLE
        check("ship wake: an integrator that dies while it wakes says so",
              delivered == [] and uid not in win._ship_waking
              and "stopped while it woke up" in told[-1], told[-1:])

        # a prompt that never frees up gives up, saying so
        asleep(i)
        win._ship_lanes(ws.id, i)
        boot()
        state["is_waiting"] = True
        win._ship_wake_tick(uid)
        check("ship wake: a prompt that is not free yet waits",
              delivered == [] and uid in win._ship_waking)
        win._ship_waking[uid]["deadline"] = 0.0
        win._ship_wake_tick(uid)
        state["is_waiting"] = False
        check("ship wake: ...until the timeout, which tells the user",
              delivered == [] and uid not in win._ship_waking
              and "did not reach a free prompt" in told[-1], told[-1:])
        check("ship wake: every drop is audited",
              sum(ln.startswith("LANE-SHIP-DROP") for ln in audit) == 4,
              audit)

        # the asleep lane agent needs nothing awake after the merge either
        submitted = []
        real_submit = win.lane_ops.submit
        win.lane_ops.submit = lambda repo, fn, *args, **kw: submitted.append(
            kw.get("label"))
        try:
            win._refresh_idle_lanes(ws.id, {a.spec.uid: lanes.LaneView(
                uid=a.spec.uid, branch=a.spec.lane["branch"],
                root=a.spec.lane["root"], behind=1, base_ref="origin/main")})
        finally:
            win.lane_ops.submit = real_submit
            win._auto_refreshing.discard(a.spec.uid)
        check("ship wake: an asleep lane agent's idle lane still "
              "fast-forwards", submitted == ["auto-refresh"] and a.is_asleep(),
              submitted)

        # a "local" refusal (changed .worktreeinclude files) is quiet, and
        # not retried every poll until the lane or base moves
        fails = sum(ln.startswith("LANE-FAIL") for ln in audit)
        win._on_lane_auto_refreshed(
            ws.id, a.spec.uid, a.spec.name, dict(a.spec.lane), None,
            lanes.LaneError("local", "local files changed: .env"),
            ("", "b1" * 20))

        def idle_poll(base_head):
            got = []
            win.lane_ops.submit = lambda repo, fn, *args, **kw: got.append(
                kw.get("label"))
            try:
                win._refresh_idle_lanes(ws.id, {a.spec.uid: lanes.LaneView(
                    uid=a.spec.uid, branch=a.spec.lane["branch"],
                    root=a.spec.lane["root"], behind=1,
                    base_ref="origin/main", base_head=base_head)})
            finally:
                win.lane_ops.submit = real_submit
                win._auto_refreshing.discard(a.spec.uid)
            return got
        check("auto-refresh: a local-files refusal is not audited, and the "
              "same lane is not tried again on the next poll",
              sum(ln.startswith("LANE-FAIL") for ln in audit) == fails
              and idle_poll("b1" * 20) == [], audit[-2:])
        check("auto-refresh: ...until its base names another commit, even "
              "at the same distance (a force-push)",
              idle_poll("b2" * 20) == ["auto-refresh"])
        win._auto_refresh_held[a.spec.uid] = (("", "b1" * 20), 0.0)
        check("auto-refresh: ...or the hold's time runs out (the blocking "
              "file may have been moved aside)",
              idle_poll("b1" * 20) == ["auto-refresh"])
        # the user's own Update lane names the blocking file where they can
        # see it: a PTY card never shows a notice
        told_now = []
        real_message = win._lane_message
        win._lane_message = lambda title, text: told_now.append(text)
        try:
            win._on_lane_refreshed(
                ws.id, a.id, a.spec.uid, a.spec.name, dict(a.spec.lane), None,
                lanes.LaneError("local", "origin/main would replace files in "
                                         "the lane: .vscode/settings.json"))
        finally:
            win._lane_message = real_message
        check("update lane: a local-files refusal opens a message naming "
              "the file", len(told_now) == 1
              and ".vscode/settings.json" in told_now[0], told_now)
        snap = types.SimpleNamespace(error="", exists=True, ahead=0,
                                     dirty=[], landed="a" * 40,
                                     read_at=time.time())
        check("ship wake: Close merged agents takes an asleep lane agent",
              win._close_merged_qualifies(ws.id, a, snap, None)
              and a.is_asleep())

        for agent in list(ws.agents):
            win._close_agent(ws.id, agent.id)
        win.lane_ops.drain(60)
    win.close()
    app.processEvents()
    for lane in made:
        if os.path.isdir(lane["root"]):
            _drop_lane_folder(lane["root"])
    shutil.rmtree(tmp, ignore_errors=True)

def test_ship_right_after_clear():
    """A /clear on the integrator redraws Claude, which reads as busy for a
    few seconds. Ship finished lanes takes the click anyway and sends the
    request once the prompt is free, into the new conversation. A real turn
    still refuses it, and the open chip menu follows the integrator instead
    of staying grey until it is reopened."""
    from PySide6.QtWidgets import QApplication
    from app import lanes
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from app import terminal_agent as ta
    from app.widgets import terminal_card as tc
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-ship-clear-"))
    work = _make_repo(tmp)
    win = create_main_window(SessionStore(path=tmp / "session.json"))
    win._save_timer.stop()
    ws = win.manager.create_workspace("Repo", str(work))
    made = []

    def laned(name, uid):
        lane = _lane_for(work, name, uid)
        made.append(lane)
        spec = build_spec(AgentKind.CLAUDE, name, cwd=lane["root"], pty=True)
        spec.uid = uid
        spec.lane = lane
        return win.manager.add_terminal(ws.id, spec, autostart=False)

    with _stub_starts():
        a = laned("Agent A", "5d1e01" + "0" * 26)
        i = laned("Integrator", "5d1eee" + "0" * 26)
        app.processEvents()
        win.lane_service.blockSignals(True)
        uid = i.spec.uid
        delivered, told, audit = [], [], []
        i.nudge = lambda text: (delivered.append(text), True)[1]
        i.worker.is_running = lambda: True
        i.worker.write = lambda data: True
        i._prompt_ready = True
        win._store_audit = audit.append
        win._lane_message = lambda title, text: told.append(text)
        win._confirm_ship = lambda agent, done: True
        win._toggle_integrator(ws.id, i)

        def flag(done):
            win._on_lanes_changed(ws.id, {a.spec.uid: lanes.LaneView(
                uid=a.spec.uid, branch=a.spec.lane["branch"],
                root=a.spec.lane["root"], ahead=1, done=done)})
        flag("a" * 40)
        card = win._pages[ws.id].card_for(i.id)

        def submit(line):
            """The user types `line` and Enter, and Claude starts drawing."""
            i.write("\r")
            card._on_prompt_submitted(line, 0)
            i._busy = True

        def settle(stop=False):
            """2 s of quiet, after the Stop hook of a real turn."""
            if stop:
                i._close_awaited_turn()
            i._on_idle_timeout()

        submit("fix the parser")
        _l, enabled, tip = win._ship_offer(ws, i)
        check("ship clear: a real turn still refuses it",
              not enabled and "finished its turn" in tip, tip)
        submit("/clear")
        check("ship clear: a /clear queued behind an open turn is no clear "
              "yet", not i.is_clearing()
              and not win._ship_offer(ws, i)[1])
        settle(stop=True)

        i.set_turn_waiting(True)        # its last reply ended on a question
        submit("/clear")
        i.set_turn_waiting(False)       # the redraw's first output
        check("ship clear: Ship is offered while Claude redraws",
              i.is_busy() and win._ship_offer(ws, i)[1],
              win._ship_offer(ws, i))
        win._ship_lanes(ws.id, i)
        check("ship clear: the click is held, not refused",
              delivered == [] and told == [] and uid in win._ship_waking
              and any(ln.startswith("LANE-SHIP-WAIT") for ln in audit),
              (delivered, told, audit))
        _l, enabled, tip = win._ship_offer(ws, i)
        check("ship clear: a second click waits for the first",
              not enabled and "clearing its conversation" in tip, tip)
        i.spec.session_id = "5d1e0a00-0000-4000-8000-0000000000ff"
        win._ship_wake_tick(uid)
        check("ship clear: nothing is typed while it still draws",
              delivered == [] and uid in win._ship_waking)
        settle()
        win._ship_wake_tick(uid)
        check("ship clear: the free prompt gets the request once, in the new "
              "conversation", len(delivered) == 1 and "a" * 12 in delivered[0]
              and uid not in win._ship_waking and told == [],
              (delivered, told))
        delivered.clear()

        submit("/clear")
        win._ship_lanes(ws.id, i)
        settle()
        i._last_submit_ts = time.time() + 5
        win._ship_wake_tick(uid)
        i._last_submit_ts = 0.0
        check("ship clear: a line the user sent meanwhile cancels it",
              delivered == [] and uid not in win._ship_waking and told
              and "while it cleared its conversation" in told[-1], told)

        # Claude's Stop hook never fires for a /clear: the settle ends it
        told.clear()
        submit("/clear")
        submit("/clear")
        check("ship clear: a second /clear while the first one draws counts",
              i.is_clearing())
        settle()
        check("ship clear: the drawn /clear leaves no turn open",
              not i.turn_pending())
        i._busy = True      # a background task finished: Claude replies
        check("ship clear: a reply Claude starts on its own later is a turn",
              not i.is_clearing() and not win._ship_offer(ws, i)[1])
        settle()
        submit("/clear")
        check("ship clear: a second /clear soon after counts too",
              i.is_clearing() and win._ship_offer(ws, i)[1])
        i._last_submit_ts -= ta.CLEAR_REDRAW_S
        check("ship clear: ...but not for good, if it never settled",
              not i.is_clearing())
        i._last_submit_ts = time.time()
        win._ship_lanes(ws.id, i)
        i.worker.restart = lambda: None
        i.restart()
        i._busy, i._prompt_ready = False, True
        win._ship_wake_tick(uid)
        check("ship clear: a restart meanwhile cancels it",
              delivered == [] and uid not in win._ship_waking and told
              and "restarted while" in told[-1], (delivered, told))

        # the menu, opened mid-turn, comes alive by itself
        submit("another task")
        menu = card._lane_menu()
        act = next(x for x in menu.actions()
                   if x.text().startswith("Ship finished lanes"))
        opened = act.isEnabled()
        menu.popup(card.mapToGlobal(card.rect().topLeft()))
        settle(stop=True)
        pump(tc.LANE_MENU_REFRESH_MS + 200)
        check("ship clear: an open menu enables Ship once the turn ends",
              not opened and act.isEnabled(), (opened, act.toolTip()))
        flag("")
        pump(tc.LANE_MENU_REFRESH_MS + 200)
        check("ship clear: ...and disables it once nothing is left to ship",
              not act.isEnabled() and act.text() == "Ship finished lanes",
              act.text())
        menu.close()
        flag("a" * 40)
        pump(tc.LANE_MENU_REFRESH_MS + 200)
        check("ship clear: a closed menu stops looking", not act.isEnabled())

        win.lane_service.blockSignals(False)
        for agent in list(ws.agents):
            win._close_agent(ws.id, agent.id)
        win.lane_ops.drain(60)
    win.close()
    app.processEvents()
    for lane in made:
        if os.path.isdir(lane["root"]):
            _drop_lane_folder(lane["root"])
    shutil.rmtree(tmp, ignore_errors=True)


def test_ship_confirm_dont_ask_again():
    """Ticking "Don't ask again" on the Ship finished lanes dialog and
    pressing OK skips that dialog from then on, and the choice survives a
    restart. Cancel with the box ticked changes nothing."""
    from PySide6.QtWidgets import QApplication, QMessageBox
    from app import lanes
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-ship-skip-"))
    work = _make_repo(tmp)
    win = create_main_window(SessionStore(path=tmp / "session.json"))
    win._save_timer.stop()
    ws = win.manager.create_workspace("Repo", str(work))
    made = []

    def laned(name, uid):
        lane = _lane_for(work, name, uid)
        made.append(lane)
        spec = build_spec(AgentKind.CLAUDE, name, cwd=lane["root"], pty=True)
        spec.uid = uid
        spec.lane = lane
        return win.manager.add_terminal(ws.id, spec, autostart=False)

    real_exec = QMessageBox.exec
    with _stub_starts():
        a = laned("Agent A", "5b1e01" + "0" * 26)
        i = laned("Integrator", "5b1eee" + "0" * 26)
        app.processEvents()
        delivered = []
        i.nudge = lambda text: (delivered.append(text), True)[1]
        win._store_audit = lambda line: None
        state = {"is_running": True, "prompt_ready": True,
                 "is_busy": False, "is_waiting": False}
        for attr in state:
            setattr(i, attr, lambda k=attr: state[k])
        win._toggle_integrator(ws.id, i)
        win._on_lanes_changed(ws.id, {a.spec.uid: lanes.LaneView(
            uid=a.spec.uid, branch=a.spec.lane["branch"],
            root=a.spec.lane["root"], ahead=1, done="a" * 40)})

        outcome = {"button": QMessageBox.StandardButton.Cancel,
                   "tick": True, "shown": 0, "has_box": False}

        def fake_exec(box):
            outcome["shown"] += 1
            from PySide6.QtWidgets import QCheckBox
            check_box = box.findChild(QCheckBox)
            outcome["has_box"] = (check_box is not None
                                  and "ask again" in check_box.text())
            if check_box is not None:
                check_box.setChecked(outcome["tick"])
            return outcome["button"]
        QMessageBox.exec = fake_exec
        try:
            check("ship skip: off by default",
                  win._ship_skip_confirm is False
                  and win._session_payload()["ui"]["ship_skip_confirm"]
                  is False)
            win._ship_lanes(ws.id, i)
            check("ship skip: the dialog carries a Don't ask again box",
                  outcome["shown"] == 1 and outcome["has_box"], outcome)
            check("ship skip: Cancel with the box ticked changes nothing",
                  not win._ship_skip_confirm and delivered == [])
            outcome["button"] = QMessageBox.StandardButton.Ok
            outcome["tick"] = False
            win._ship_lanes(ws.id, i)
            check("ship skip: OK without the box still asks next time",
                  not win._ship_skip_confirm and len(delivered) == 1)
            delivered.clear()
            outcome["tick"] = True
            win._ship_lanes(ws.id, i)
            check("ship skip: OK with the box ticked ships and remembers",
                  win._ship_skip_confirm and len(delivered) == 1
                  and win._session_payload()["ui"]["ship_skip_confirm"]
                  is True)
            delivered.clear()
            shown = outcome["shown"]
            win._ship_lanes(ws.id, i)
            check("ship skip: once remembered, no dialog and it ships",
                  outcome["shown"] == shown and len(delivered) == 1,
                  (outcome, delivered))
            # the Options switch is the way back from "Don't ask again"
            tb = win.top_bar
            check("ship skip: the Options switch shows the dialog is off",
                  not tb.ship_confirm_btn.isChecked())
            tb.ship_confirm_btn.click()
            check("ship skip: the switch turns asking back on and saves it",
                  tb.ship_confirm_btn.isChecked()
                  and win._ship_skip_confirm is False
                  and win._session_payload()["ui"]["ship_skip_confirm"]
                  is False)
            delivered.clear()
            outcome["button"] = QMessageBox.StandardButton.Cancel
            win._ship_lanes(ws.id, i)
            check("ship skip: switched back on, the dialog asks again",
                  outcome["shown"] == shown + 1 and delivered == [],
                  (outcome, delivered))
        finally:
            QMessageBox.exec = real_exec

        win._restore_ui_state({"ui": {}})
        check("ship skip: a session without the key loads it off",
              win._ship_skip_confirm is False)
        win._restore_ui_state({"ui": {"ship_skip_confirm": True}})
        check("ship skip: restore reads the saved choice",
              win._ship_skip_confirm is True
              and not win.top_bar.ship_confirm_btn.isChecked())
        for agent in list(ws.agents):
            win._close_agent(ws.id, agent.id)
        win.lane_ops.drain(60)
    win.close()
    app.processEvents()
    for lane in made:
        if os.path.isdir(lane["root"]):
            _drop_lane_folder(lane["root"])
    shutil.rmtree(tmp, ignore_errors=True)


def test_close_merged_dont_ask_again():
    """Ticking "Don't ask again" on the Close merged agents dialog and
    pressing OK skips that dialog from then on, survives a restart, and has
    its own Options switch apart from Ship finished lanes' one."""
    from PySide6.QtWidgets import QApplication, QCheckBox, QMessageBox
    from app import lanes
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-close-skip-"))
    work = _make_repo(tmp)
    win = create_main_window(SessionStore(path=tmp / "session.json"))
    win._save_timer.stop()
    ws = win.manager.create_workspace("Repo", str(work))
    made = []

    def laned(name, uid):
        lane = _lane_for(work, name, uid)
        made.append(lane)
        spec = build_spec(AgentKind.CLAUDE, name, cwd=lane["root"], pty=True)
        spec.uid = uid
        spec.lane = lane
        return win.manager.add_terminal(ws.id, spec, autostart=False)

    real_exec = QMessageBox.exec
    with _stub_starts():
        a = laned("Agent A", "c10a01" + "0" * 26)
        b = laned("Agent B", "c10a02" + "0" * 26)
        i = laned("Integrator", "c10aee" + "0" * 26)
        app.processEvents()
        win._store_audit = lambda line: None
        win._lane_message = lambda title, text: None
        win._toggle_integrator(ws.id, i)
        views = {x.spec.uid: lanes.LaneView(
                     uid=x.spec.uid, branch=x.spec.lane["branch"],
                     root=x.spec.lane["root"], landed=x.spec.uid[:6] * 6)
                 for x in (a, b)}

        def fake_snap(entry):
            v = views[entry["uid"]]
            return lanes.LaneSnap(uid=v.uid, agent=entry["agent"],
                                  ws_id=entry["ws_id"], branch=v.branch,
                                  root=v.root, landed=v.landed,
                                  read_at=time.time())
        win._lane_snap_for_close = fake_snap
        win._on_lanes_changed(ws.id, dict(views))

        outcome = {"button": QMessageBox.StandardButton.Cancel,
                   "tick": True, "shown": 0, "has_box": False}

        def fake_exec(box):
            outcome["shown"] += 1
            check_box = box.findChild(QCheckBox)
            outcome["has_box"] = (check_box is not None
                                  and "ask again" in check_box.text())
            if check_box is not None:
                check_box.setChecked(outcome["tick"])
            return outcome["button"]
        QMessageBox.exec = fake_exec
        try:
            check("close skip: off by default",
                  win._close_merged_skip_confirm is False
                  and win._session_payload()["ui"]["close_merged_skip_confirm"]
                  is False)
            win._close_merged_agents(ws.id, i)
            win.lane_ops.drain(60)
            check("close skip: the dialog carries a Don't ask again box",
                  outcome["shown"] == 1 and outcome["has_box"], outcome)
            check("close skip: Cancel with the box ticked closes nothing "
                  "and remembers nothing",
                  not win._close_merged_skip_confirm
                  and {x.spec.name for x in ws.agents}
                  == {"Agent A", "Agent B", "Integrator"})
            outcome["button"] = QMessageBox.StandardButton.Ok
            outcome["tick"] = True
            win._close_merged_agents(ws.id, i)
            win.lane_ops.drain(60)
            check("close skip: OK with the box ticked closes and remembers",
                  win._close_merged_skip_confirm
                  and {x.spec.name for x in ws.agents} == {"Integrator"}
                  and win._session_payload()["ui"]["close_merged_skip_confirm"]
                  is True)
            check("close skip: the ship dialog is a separate choice",
                  win._ship_skip_confirm is False
                  and win.top_bar.ship_confirm_btn.isChecked())
            # once remembered, a merged agent closes with no dialog
            c = laned("Agent C", "c10a03" + "0" * 26)
            views[c.spec.uid] = lanes.LaneView(
                uid=c.spec.uid, branch=c.spec.lane["branch"],
                root=c.spec.lane["root"], landed="c" * 40)
            win._on_lanes_changed(ws.id, dict(views))
            shown = outcome["shown"]
            win._close_merged_agents(ws.id, i)
            win.lane_ops.drain(60)
            check("close skip: once remembered, no dialog and it closes",
                  outcome["shown"] == shown
                  and {x.spec.name for x in ws.agents} == {"Integrator"},
                  outcome)
            tb = win.top_bar
            check("close skip: the Options switch shows the dialog is off",
                  not tb.close_merged_confirm_btn.isChecked())
            tb.close_merged_confirm_btn.click()
            check("close skip: the switch turns asking back on and saves it",
                  tb.close_merged_confirm_btn.isChecked()
                  and win._close_merged_skip_confirm is False
                  and win._session_payload()["ui"]["close_merged_skip_confirm"]
                  is False)
        finally:
            QMessageBox.exec = real_exec
        win._restore_ui_state({"ui": {}})
        check("close skip: a session without the key loads it off",
              win._close_merged_skip_confirm is False)
        win._restore_ui_state({"ui": {"close_merged_skip_confirm": True}})
        check("close skip: restore reads the saved choice",
              win._close_merged_skip_confirm is True
              and not win.top_bar.close_merged_confirm_btn.isChecked())
        for agent in list(ws.agents):
            win._close_agent(ws.id, agent.id)
        win.lane_ops.drain(60)
    win.close()
    app.processEvents()
    for lane in made:
        if os.path.isdir(lane["root"]):
            _drop_lane_folder(lane["root"])
    shutil.rmtree(tmp, ignore_errors=True)


def test_closing_many_cards_is_one_reflow():
    """Closing several cards together retiles once, not once per card (each
    retile resizes every TUI left, and ten in a row flickered), and a
    visible page dissolves the closing cards first, then closes them."""
    from PySide6.QtWidgets import QApplication
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-close-reflow-"))
    win = create_main_window(SessionStore(path=tmp / "session.json"))
    win._save_timer.stop()
    ws = win.manager.create_workspace("Plain", str(tmp))
    with _stub_starts():
        agents = [win.manager.add_terminal(
            ws.id, build_spec(AgentKind.CLAUDE, f"Agent {n}", cwd=str(tmp),
                              pty=True), autostart=False)
            for n in range(6)]
        app.processEvents()
        page = win._pages[ws.id]
        tiles = []
        real_retile = page._retile
        page._retile = lambda: (tiles.append(1), real_retile())[1]

        # a page nobody sees closes at once
        fired = []
        page.fade_out_cards({agents[0].id}, lambda: fired.append(1))
        check("close reflow: a hidden page skips the fade", fired == [1])

        with page.removals_batched():
            for x in agents[:4]:
                win._close_agent(ws.id, x.id)
        check("close reflow: four closes, one retile", len(tiles) == 1, tiles)
        check("close reflow: the cards left are the two not closed",
              [c.agent.id for c in page.cards]
              == [agents[4].id, agents[5].id])
        tiles.clear()
        win._close_agent(ws.id, agents[4].id)
        check("close reflow: a lone close still retiles at once",
              len(tiles) == 1, tiles)

        # a shown window fades first, and the close waits for the fade
        win.manager.set_active(ws.id)
        win.resize(1200, 800)
        win.show()
        for _ in range(10):
            app.processEvents()
        fired.clear()
        survivor = page.cards[0]
        check("close reflow: the shown card is visible", survivor.isVisible())
        page.fade_out_cards({survivor.agent.id}, lambda: fired.append(1))
        check("close reflow: a shown page fades before it calls back",
              fired == [] and survivor.graphicsEffect() is not None)
        deadline = time.time() + 3
        while not fired and time.time() < deadline:
            app.processEvents()
        check("close reflow: the fade ends and calls back", fired == [1])
        with page.removals_batched():
            pass
        deadline = time.time() + 3
        while survivor.graphicsEffect() is not None \
                and time.time() < deadline:
            app.processEvents()
        check("close reflow: the card is back to full opacity, no effect "
              "left behind", survivor.graphicsEffect() is None)
        for agent in list(ws.agents):
            win._close_agent(ws.id, agent.id)
    win.close()
    app.processEvents()
    shutil.rmtree(tmp, ignore_errors=True)


def test_close_merged_fades_then_closes_in_one_reflow():
    """On a visible workspace Close merged agents dissolves the merged
    cards first, then closes them all with one retile (ten closes with ten
    reflows read as a flicker, and nothing said what was going on)."""
    from PySide6.QtWidgets import QApplication
    from app import lanes
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-close-fade-"))
    work = _make_repo(tmp)
    win = create_main_window(SessionStore(path=tmp / "session.json"))
    win._save_timer.stop()
    ws = win.manager.create_workspace("Repo", str(work))
    made = []

    def laned(name, uid):
        lane = _lane_for(work, name, uid)
        made.append(lane)
        spec = build_spec(AgentKind.CLAUDE, name, cwd=lane["root"], pty=True)
        spec.uid = uid
        spec.lane = lane
        return win.manager.add_terminal(ws.id, spec, autostart=False)

    with _stub_starts():
        merged = [laned(f"Agent {n}", f"fade{n:02d}" + "0" * 26)
                  for n in range(4)]
        i = laned("Integrator", "fadeee" + "0" * 26)
        win.manager.set_active(ws.id)
        win.resize(1300, 800)
        win.show()
        for _ in range(10):
            app.processEvents()
        win._toggle_integrator(ws.id, i)
        win._store_audit = lambda line: None
        told = []
        win._lane_message = lambda title, text: told.append(text)
        win._close_merged_skip_confirm = True
        views = {x.spec.uid: lanes.LaneView(
                     uid=x.spec.uid, branch=x.spec.lane["branch"],
                     root=x.spec.lane["root"], landed=x.spec.uid[:6] * 6)
                 for x in merged}

        reads = []

        def fake_snap(entry):
            reads.append(entry["uid"])
            v = views[entry["uid"]]
            return lanes.LaneSnap(uid=v.uid, agent=entry["agent"],
                                  ws_id=entry["ws_id"], branch=v.branch,
                                  root=v.root, landed=v.landed,
                                  read_at=time.time())
        win._lane_snap_for_close = fake_snap
        win._on_lanes_changed(ws.id, dict(views))
        page = win._pages[ws.id]
        tiles = []
        real_retile = page._retile
        page._retile = lambda: (tiles.append(1), real_retile())[1]
        # a long fade, so a slow drain under parallel workers can't outrun
        # it before the mid-fade checks
        import app.widgets.workspace_page as workspace_page
        fade_ms, workspace_page.FADE_OUT_MS = workspace_page.FADE_OUT_MS, 3000
        try:
            win._close_merged_agents(ws.id, i)
            win.lane_ops.drain(60)
            seen = len(ws.agents)
            check("close fade: the cards are still there while they dissolve",
                  seen == 5 and any(c.graphicsEffect() is not None
                                    for c in page.cards), (seen, tiles))
            # a second click mid-fade (no dialog with Don't ask again); the
            # lane poller re-read the real repo meanwhile, so the views that
            # offer the agents again go back first
            win._on_lanes_changed(ws.id, dict(views))
            win._close_merged_agents(ws.id, i)
            win.lane_ops.drain(60)
            check("close fade: a second click during the fade reads no lane "
                  "again", len(reads) == 4, reads)
            deadline = time.time() + 10
            while len(ws.agents) > 1 and time.time() < deadline:
                app.processEvents()
        finally:
            workspace_page.FADE_OUT_MS = fade_ms
        check("close fade: every merged agent closed after the fade",
              {x.spec.name for x in ws.agents} == {"Integrator"}
              and not told, ([x.spec.name for x in ws.agents], told))
        check("close fade: the four closes shared one retile",
              len(tiles) == 1, tiles)
        deadline = time.time() + 3
        while (any(c.graphicsEffect() is not None for c in page.cards)
               and time.time() < deadline):
            app.processEvents()
        with page.removals_batched():
            pass
        check("close fade: a batch that removed nothing dims no card",
              all(c.graphicsEffect() is None for c in page.cards))
        for agent in list(ws.agents):
            win._close_agent(ws.id, agent.id)
        win.lane_ops.drain(60)
    win.close()
    app.processEvents()
    for lane in made:
        if os.path.isdir(lane["root"]):
            _drop_lane_folder(lane["root"])
    shutil.rmtree(tmp, ignore_errors=True)


def test_session_v7_drops_the_queue():
    """A session keeps a workspace's integrator and nothing of the old
    integration queue (removed in version 7): a v6 file with queue items
    loads with its integrator, and the next save has neither
    integration_queue nor base_branch."""
    from PySide6.QtWidgets import QApplication
    from app.process_worker import AgentKind, build_spec
    from app.workspace_manager import SESSION_VERSION, WorkspaceManager

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-session-v7-"))
    proj = tmp / "proj"
    root = tmp / "proj.lanes" / "integrator-abcdef"
    proj.mkdir()
    root.mkdir(parents=True)
    mgr = WorkspaceManager()
    ws = mgr.create_workspace("Repo", str(proj))
    spec = build_spec(AgentKind.CLAUDE, "Integrator", cwd=str(root), pty=True)
    spec.lane = {"root": str(root), "branch": "hive/integrator-abcdef",
                 "base": "main", "repo": str(proj)}
    agent = mgr.add_terminal(ws.id, spec, autostart=False)
    mgr.set_integrator(ws.id, agent.id)
    data = json.loads(json.dumps(mgr.to_session_dict()))
    check("session queue: the save carries the current version and the "
          "integrator", SESSION_VERSION >= 7
          and data["version"] == SESSION_VERSION
          and data["workspaces"][0]["integrator"] == spec.uid)
    old = json.loads(json.dumps(data))
    old["version"] = 6
    old["workspaces"][0]["integration_queue"] = [
        {"id": "x", "lane_uid": "y", "state": "awaiting-approval"}]
    old["workspaces"][0]["base_branch"] = "main"
    back = WorkspaceManager()
    back.load_session_dict(old)
    ws2 = back.workspaces[0]
    check("session queue: a v6 file with a queue loads with its integrator",
          back.integrator(ws2.id) is not None
          and back.integrator(ws2.id).spec.uid == spec.uid)
    saved = back.to_session_dict()["workspaces"][0]
    check("session queue: ...and its next save drops the queue",
          "integration_queue" not in saved and "base_branch" not in saved,
          list(saved))
    for m in (mgr, back):
        for x in m.all_agents():
            x.dispose()
    shutil.rmtree(tmp, ignore_errors=True)


def test_lane_uncommitted_notices():
    """A lane kept on close only for uncommitted files names them (up to
    three) and says its commits are in the base, with no delete button.
    The same holds once the lane's own commits have reached the base."""
    from PySide6.QtWidgets import QApplication
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-lane-dirty-"))
    work = _make_repo(tmp)
    win = create_main_window(SessionStore(path=tmp / "session.json"))
    win._save_timer.stop()
    ws = win.manager.create_workspace("Repo", str(work))
    made = []

    def laned(name, uid):
        lane = _lane_for(work, name, uid)
        made.append(lane)
        spec = build_spec(AgentKind.CLAUDE, name, cwd=lane["root"], pty=True)
        spec.uid = uid
        spec.lane = lane
        return win.manager.add_terminal(ws.id, spec, autostart=False)

    def settle():
        for _ in range(3):
            win.lane_ops.drain(60)
            app.processEvents()

    def close_and_read(agent):
        before = len(win._lane_boxes)
        win._close_agent(ws.id, agent.id)
        settle()
        return win._lane_boxes[-1] if len(win._lane_boxes) > before else None

    with _stub_starts():
        a = laned("Agent A", "d2a1a1" + "0" * 26)
        b = laned("Agent B", "d2b2b2" + "0" * 26)
        settle()
        # B never committed anything: its uncommitted files are all it has
        rb = b.spec.lane["root"]
        (Path(rb) / "a.txt").write_text("B's edit\n")
        (Path(rb) / "sub" / "new.txt").write_text("new\n")
        (Path(rb) / "caf\u00e9.txt").write_text("x\n")
        box = close_and_read(b)
        check("lane-dirty: a lane kept only for uncommitted files names them "
              "(a non-ASCII name as itself) and says its commits are in the "
              "base", box is not None and os.path.isdir(rb)
              and "3 uncommitted files (a.txt, caf\u00e9.txt, sub/new.txt)"
              in box.text()
              and "Its commits are all on" in box.text()
              and "—" not in box.text(),
              box.text() if box else None)
        check("lane-dirty: ...and offers no delete button",
              box is not None
              and [x.text() for x in box.buttons()] == ["Keep",
                                                        "Open folder"],
              [x.text() for x in box.buttons()] if box else None)
        if box is not None:
            box.close()

        # A's commit reaches the base; a leftover edit keeps the lane
        ra = a.spec.lane["root"]
        _commit(ra, "a2.txt", "a2\n", "A's work\n\nTask done")
        (Path(ra) / "draft.txt").write_text("draft\n")
        _git(ra, "push", "-q", "origin", "HEAD:main")
        _git(work, "fetch", "-q", "origin")
        box = close_and_read(a)
        check("lane-dirty: ...the same once the lane's commits are merged",
              box is not None
              and "1 uncommitted file (draft.txt)" in box.text()
              and "Its commits are all on" in box.text()
              and "unmerged" not in box.text(),
              box.text() if box else None)
        if box is not None:
            box.close()
    win.close()
    app.processEvents()
    for lane in made:
        if os.path.isdir(lane["root"]):
            _drop_lane_folder(lane["root"])
    shutil.rmtree(tmp, ignore_errors=True)


def test_repeat_last_agent():
    """Ctrl+Shift+T opens one agent set up like the last one opened through
    the New Agent dialog, in whichever workspace is active, without the
    dialog: same kind, model, effort, mode and extra arguments, the next
    free name, a fresh conversation. The Own lane tick carries into a
    repository's top folder only. Before the first agent it opens the
    dialog, and the setup survives a restart."""
    from PySide6.QtGui import QShortcut
    from PySide6.QtWidgets import QApplication, QDialog
    from app.process_worker import (AgentKind, build_spec, setup_template,
                                    spec_from_template)
    from app.session_store import SessionStore
    from app.widgets.main_window import AddTerminalDialog
    from main import create_main_window

    # --- the template itself ----------------------------------------------
    src = build_spec(AgentKind.CLAUDE, "X", cwd="c:/a", model="opus",
                     effort="high", permission_mode="plan",
                     args=["--verbose"])
    src.session_id, src.resume = "s-1", True
    src.set_permission_mode("acceptEdits")     # a live Shift+Tab change
    copy = spec_from_template(setup_template(src, lane=True), "Agent 7",
                              "c:/b")
    check("repeat: the copy keeps kind, model, effort and extra args",
          copy.kind == AgentKind.CLAUDE and copy.model == "opus"
          and copy.effort == "high" and copy.user_args == ["--verbose"],
          copy)
    check("repeat: the copy starts in the dialog's mode, not the live one",
          copy.launch_permission_mode == "plan"
          and copy.permission_mode == "plan"
          and "acceptEdits" not in copy.args, copy.args)
    check("repeat: the copy has its own name, folder, uid and no "
          "conversation", copy.name == "Agent 7" and copy.cwd == "c:/b"
          and copy.uid != src.uid and copy.session_id == ""
          and not copy.resume and copy.lane == {})
    check("repeat: a broken template builds nothing",
          all(spec_from_template(bad, "A", "") is None for bad in (
              None, {}, [], {"kind": "nope"}, {"kind": ["claude"]},
              {"kind": {}}, {"kind": "claude", "model": 3},
              {"kind": "claude", "args": "x"}, {"kind": "custom"},
              {"kind": "claude", "lane": "false"},
              {"kind": "claude", "pty": 0})))

    # --- through the window -----------------------------------------------
    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-repeat-"))
    work = _make_repo(tmp)
    plain_dir = tmp / "plain"
    plain_dir.mkdir()
    store = SessionStore(path=tmp / "session.json")
    win = create_main_window(store)
    win._save_timer.stop()
    win.show()
    mgr = win.manager
    ws_repo = mgr.create_workspace("Repo", str(work))
    ws_plain = mgr.create_workspace("Plain", str(plain_dir))
    ws_sub = mgr.create_workspace("Sub", str(work / "sub"))
    shortcut = {s.key().toString(): s for s in win.findChildren(QShortcut)}
    opened = []
    orig_exec = AddTerminalDialog.exec

    def fake_exec(dlg):
        resume_list_loaded(dlg)
        opened.append(dlg)
        if dlg.lane_check is not None and not dlg.lane_check.isChecked():
            dlg.lane_check.click()
        dlg.model_combo.setCurrentIndex(dlg.model_combo.findData("opus"))
        dlg.effort_combo.setCurrentIndex(dlg.effort_combo.findData("high"))
        dlg.mode_combo.setCurrentIndex(dlg.mode_combo.count() - 1)
        # the first opening is cancelled, the second accepted
        return (QDialog.DialogCode.Accepted if len(opened) > 1
                else QDialog.DialogCode.Rejected)

    def press(ws):
        mgr.set_active(ws.id)
        before = list(ws.agents)
        shortcut["Ctrl+Shift+T"].activated.emit()
        app.processEvents()
        return [a for a in ws.agents if a not in before]

    # Claude counts as installed unless a check says otherwise: an
    # undetected CLI sends Ctrl+Shift+T to the dialog
    from app import providers as _providers
    orig_detected = _providers.detected
    _providers.detected = lambda key: True
    AddTerminalDialog.exec = fake_exec
    try:
        with _stub_starts() as starts:
            check("repeat: Ctrl+Shift+T is a window shortcut",
                  "Ctrl+Shift+T" in shortcut, sorted(shortcut))
            check("repeat: holding Ctrl+Shift+T does not auto-repeat",
                  not shortcut["Ctrl+Shift+T"].autoRepeat())
            new = press(ws_repo)
            check("repeat: before any agent it opens the dialog",
                  len(opened) == 1 and new == []
                  and win._last_agent_setup == {},
                  (len(opened), win._last_agent_setup))
            first = press(ws_repo)       # the dialog again, accepted
            win.lane_ops.drain(60)
            check("repeat: the dialog opened one agent in its own lane",
                  len(opened) == 2 and len(first) == 1
                  and bool(first[0].spec.lane.get("root")), first)
            a = first[0]
            check("repeat: the dialog's choices are remembered",
                  win._last_agent_setup == setup_template(a.spec, lane=True)
                  and (a.spec.model, a.spec.effort) == ("opus", "high")
                  and a.spec.launch_permission_mode,
                  win._last_agent_setup)

            plain = press(ws_plain)
            check("repeat: in another workspace, no dialog and one agent",
                  len(opened) == 2 and len(plain) == 1, (len(opened), plain))
            b = plain[0]
            check("repeat: same kind, model, effort and mode",
                  (b.spec.kind, b.spec.model, b.spec.effort,
                   b.spec.launch_permission_mode, b.spec.user_args,
                   b.spec.args)
                  == (a.spec.kind, a.spec.model, a.spec.effort,
                      a.spec.launch_permission_mode, a.spec.user_args,
                      a.spec.args), (b.spec, a.spec))
            check("repeat: it works in its own workspace's folder, named "
                  "there, with a fresh conversation",
                  b.spec.cwd == str(plain_dir) and b.spec.lane == {}
                  and b.spec.name == "Agent 1" and not b.spec.resume
                  and b.spec.session_id != a.spec.session_id
                  and starts.calls[-1][:2] == (b.spec.name, str(plain_dir)),
                  (b.spec.cwd, b.spec.name, starts.calls))
            check("repeat: the new card is revealed",
                  mgr.active_id == ws_plain.id
                  and win._focused_card is not None
                  and win._focused_card.agent is b)

            again = press(ws_repo)
            win.lane_ops.drain(60)
            c = again[0] if again else None
            check("repeat: in a repository it gets a lane of its own",
                  c is not None and bool(c.spec.lane.get("root"))
                  and c.spec.lane["root"] != a.spec.lane["root"]
                  and starts.calls[-1][:2] == (c.spec.name, c.spec.cwd),
                  c and (c.spec.lane, starts.calls))
            sub = press(ws_sub)
            check("repeat: a folder inside a repository gets no lane",
                  len(sub) == 1 and sub[0].spec.lane == {}
                  and sub[0].spec.cwd == str(work / "sub"), sub)

            saved = win._session_payload()["ui"]["last_agent_setup"]
            check("repeat: the setup is saved",
                  saved == win._last_agent_setup and saved.get("lane"))
            win._restore_ui_state({"ui": {"last_agent_setup": saved}})
            check("repeat: restore reads it back",
                  win._last_agent_setup == saved)
            _providers.detected = lambda key: False
            gone = press(ws_plain)
            _providers.detected = lambda key: True
            check("repeat: a CLI no longer installed opens the dialog "
                  "instead", len(opened) == 3 and len(gone) == 1,
                  (len(opened), gone))
            win._restore_ui_state({"ui": {"last_agent_setup": {"kind": 1}}})
            check("repeat: restore drops a broken one",
                  win._last_agent_setup == {})
            win._restore_ui_state({"ui": {}})
            check("repeat: a session without the key has none",
                  win._last_agent_setup == {})

            for ws in (ws_repo, ws_plain, ws_sub):
                for agent in list(ws.agents):
                    win._close_agent(ws.id, agent.id)
            win.lane_ops.drain(60)
    finally:
        AddTerminalDialog.exec = orig_exec
        _providers.detected = orig_detected
    win.close()
    app.processEvents()
    lanes_dir = tmp / "proj.lanes"
    if lanes_dir.is_dir():
        for lane in lanes_dir.iterdir():
            _drop_lane_folder(str(lane))
    shutil.rmtree(tmp, ignore_errors=True)


def test_repeat_after_resume_starts_on_opus_high():
    """A resumed Claude conversation starts on Default so claude keeps the
    model it was saved with, but Ctrl+Shift+T after it opens a NEW
    conversation, so it repeats the fresh Opus/High start. Starting the
    agent clears spec.resume, so the window asks the dialog instead."""
    import uuid
    from PySide6.QtWidgets import QApplication, QDialog
    from app import session_sync
    from app.session_store import SessionStore
    from app.widgets.main_window import AddTerminalDialog
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-repeat-resume-"))
    work = tmp / "plain"
    work.mkdir()
    proj = (Path(os.path.expanduser("~")) / ".claude" / "projects"
            / session_sync.transcripts.encode_project_dir(str(work)))
    proj.mkdir(parents=True, exist_ok=True)
    sid = str(uuid.uuid4())
    (proj / f"{sid}.jsonl").write_text(json.dumps(
        {"type": "user", "message": {"role": "user",
         "content": "pick me up"}}) + "\n", encoding="utf-8")
    store = SessionStore(path=tmp / "session.json")
    win = create_main_window(store)
    win._save_timer.stop()
    mgr = win.manager
    ws = mgr.create_workspace("Plain", str(work))
    orig_exec = AddTerminalDialog.exec

    def fake_exec(dlg):
        resume_list_loaded(dlg)
        dlg.resume_combo.setCurrentIndex(dlg.resume_combo.findData(sid))
        return QDialog.DialogCode.Accepted

    from app import providers as _providers
    orig_detected = _providers.detected
    _providers.detected = lambda key: True
    AddTerminalDialog.exec = fake_exec
    try:
        with _stub_starts() as starts:
            mgr.set_active(ws.id)
            win._on_add_terminal_clicked(ws.id)
            app.processEvents()
            args = starts.calls[0][2] if starts.calls else []
            check("repeat-resume: the resume launched without --model",
                  "--resume" in args and "--model" not in args
                  and "--effort" not in args, args)
            setup = win._last_agent_setup
            check("repeat-resume: Ctrl+Shift+T repeats Opus/High",
                  (setup.get("model"), setup.get("effort"))
                  == ("opus", "high"), setup)
            for agent in list(ws.agents):
                win._close_agent(ws.id, agent.id)
    finally:
        AddTerminalDialog.exec = orig_exec
        _providers.detected = orig_detected
    win.close()
    app.processEvents()
    shutil.rmtree(proj, ignore_errors=True)
    shutil.rmtree(tmp, ignore_errors=True)


def test_new_agent_default_saved():
    """New Agent's "Make this the default for new agents": OK with the box
    ticked saves the setup in the session, the next dialog opens on it, and
    it survives a restart. OK without the tick keeps the default."""
    from PySide6.QtWidgets import QApplication, QDialog
    from app.session_store import SessionStore
    from app.widgets.main_window import AddTerminalDialog
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-agent-default-"))
    work = tmp / "plain"
    work.mkdir()
    store = SessionStore(path=tmp / "session.json")
    win = create_main_window(store)
    win._save_timer.stop()
    mgr = win.manager
    ws = mgr.create_workspace("Plain", str(work))
    orig_exec = AddTerminalDialog.exec
    opened = []

    def fake_exec(dlg):
        resume_list_loaded(dlg)
        opened.append((dlg.model_combo.currentData(),
                       dlg.effort_combo.currentData()))
        if len(opened) == 1:
            for combo, value in ((dlg.model_combo, "sonnet"),
                                 (dlg.effort_combo, "max")):
                combo.setCurrentIndex(combo.findData(value))
                combo.activated.emit(combo.currentIndex())
            dlg.default_check.setChecked(True)
        return QDialog.DialogCode.Accepted

    from app import providers as _providers
    orig_detected = _providers.detected
    _providers.detected = lambda key: True
    AddTerminalDialog.exec = fake_exec
    try:
        with _stub_starts():
            mgr.set_active(ws.id)
            win._on_add_terminal_clicked(ws.id)
            app.processEvents()
            check("agent default: the ticked dialog's setup is saved",
                  win._agent_default.get("model") == "sonnet"
                  and win._agent_default.get("effort") == "max",
                  win._agent_default)
            saved = win._session_payload()["ui"]["agent_default"]
            check("agent default: it goes into the session file",
                  saved == win._agent_default, saved)
            win._on_add_terminal_clicked(ws.id)
            app.processEvents()
            check("agent default: the next New Agent opens on it",
                  opened[-1] == ("sonnet", "max"), opened)
            check("agent default: OK without the tick keeps it",
                  win._agent_default == saved, win._agent_default)
            win._agent_default = {}
            win._restore_ui_state({"ui": {"agent_default": saved}})
            check("agent default: restore reads it back",
                  win._agent_default == saved, win._agent_default)
            win._restore_ui_state({"ui": {"agent_default": {"kind": 1}}})
            check("agent default: restore drops a broken one",
                  win._agent_default == {}, win._agent_default)
            for agent in list(ws.agents):
                win._close_agent(ws.id, agent.id)
    finally:
        AddTerminalDialog.exec = orig_exec
        _providers.detected = orig_detected
    win.close()
    app.processEvents()
    shutil.rmtree(tmp, ignore_errors=True)


def test_lane_prompt():
    """What a laned agent is told. It commits finished work without asking
    (Claude Code commits only when asked, and lanes were left dirty), runs
    only the tests for what it changed, and reviews with the exact
    `aihive-review` line session_hook pre-approves: called pre-approved only
    on the bases the hook allows (a lane on `develop` was told its review
    would pass and read the refusal as Codex failing), with nothing before
    or after it (a cd or a pipe sent four of seven lanes to the auto-mode
    check). How it acts on the findings is coordination.REVIEW_RULES, one
    source that the integrator prompt and integration.md share: agents went
    round after round treating every finding as an order."""
    from app import coordination, reviewers, session_hook

    board = "C:/p/.aihive/board.md"

    def lane(base):
        return {"root": "C:/p.lanes/a-1", "branch": "hive/a-1",
                "base": base, "repo": "C:/p"}

    prompt = coordination.system_prompt_text("WS", "Agent 1", board,
                                             lane=lane("main"), aware=True)
    check("lane-prompt: commits each finished task without asking, never "
          "leaves one uncommitted unless told",
          "Commit each finished task on your lane branch yourself, "
          "without asking first" in prompt
          and "Don't finish a task with uncommitted changes, unless the "
          "user asked you not to commit" in prompt, prompt)
    check("lane-prompt: runs the tests for what it changed, never commits "
          "to the base or bumps the version",
          "Run the tests that cover what you changed" in prompt
          and "the full test suite runs once" in prompt
          and "never commit to main" in prompt
          and "Do not bump the version" in prompt, prompt)
    check("lane-prompt: leaves release bookkeeping to projects that keep it",
          "in projects that keep them" in prompt, prompt)
    check("lane-prompt: the review is the exact pre-approved line, with "
          "nothing before or after it",
          "`aihive-review --base origin/main`" in prompt
          and "Put nothing before or after it: no cd" in prompt
          and "no 2>&1 and no pipe" in prompt
          and "cd back in a command of its own first" in prompt
          and "&&, ;, || or a second line" in prompt
          and "codex review" not in prompt, prompt)

    rules = coordination.REVIEW_RULES
    check("lane-prompt: REVIEW_RULES has the agent judge by the reviewers' "
          "bar and stop when nothing is worth fixing, on one short line "
          "with no round cap",
          "The reviewer suggests, you decide" in rules
          and reviewers.REVIEW_BAR in rules
          and "When nothing is worth fixing, the review is clean: change "
          "nothing, do not review again" in rules
          and "you ignored and why" in rules
          and len(rules) < 1000 and "round" not in rules
          and not set(rules) & set(coordination.CMD_UNSAFE + "\u2014"),
          rules)
    for base in ("main", "master", "develop"):
        text = coordination.system_prompt_text(
            "WS", "Agent 1", board, lane=lane(base), aware=True)
        allowed = (f"aihive-review --base origin/{base}"
                   in session_hook.LANE_REVIEW_COMMANDS)
        check(f"lane-prompt: on {base} the review is called pre-approved "
              f"only when the lane settings allow it, and carries "
              f"REVIEW_RULES",
              ("is pre-approved" in text) == allowed
              and ("anything added to it" in text) == allowed
              and f"with plain {base} in a repo with no origin" in text
              and rules in text and "Once the review is clean" in text
              and "not the reviewer or the rules above" in text
              and "whatever reviewer it names" in text, text)

    doc = " ".join((Path(__file__).resolve().parents[2] / "docs" / "agents"
                    / "integration.md").read_text(encoding="utf-8").split())
    check("lane-prompt: integration.md points at REVIEW_RULES and names the "
          "review command the code builds",
          doc.count("REVIEW_RULES") >= 3
          and "aihive-review --base" in doc, doc[-400:])


def test_integrator_prompt():
    """What the integrator is told, in any project. It got AI Hive's own
    release steps (bump the version and CHANGELOG, pull main into the main
    checkout) in every workspace, where that checkout is the user's working
    copy. Now the base branch's integration doc leads, the main checkout is
    left alone without one, and the merge gate holds either way."""
    from app import coordination

    lane = {"root": "C:/p.lanes/i-1", "branch": "hive/i-1", "base": "dev",
            "repo": "C:/p"}
    board = "C:/p/.aihive/board.md"
    prompt = coordination.system_prompt_text(
        "WS", "Agent 3", board, lane=lane, aware=True, integrator=True)
    check("integrator prompt: the project's integration doc on the base "
          "leads",
          "checklist for shipping lanes at docs/agents/integration.md, "
          "read it from dev and follow it" in prompt
          and "starts from origin/dev; its pull request targets dev"
          in prompt, prompt)
    check("integrator prompt: lanes merge oldest flag first, a conflict "
          "keeps both lanes' intent",
          "Merge the flagged commits oldest first" in prompt
          and "keep what each lane meant to do, never one side whole"
          in prompt
          and "leave that lane out of the pull request and tell the user"
          in prompt, prompt)
    check("integrator prompt: version, CHANGELOG and the main checkout only "
          "when the doc says so",
          "Bump a version or edit a CHANGELOG only when that doc asks"
          in prompt
          and "update the main checkout at C:/p only when it says to"
          in prompt
          and "Otherwise leave it alone and tell the user dev moved"
          in prompt
          and "never edit files in the main checkout beyond the "
          "fast-forward a checklist asks for" in prompt, prompt)
    check("integrator prompt: a clean review, passing tests on the merged "
          "head and --match-head-commit gate every merge, doc or no doc",
          "Whatever the doc says, merge only your own pull request, only "
          "after a clean review from every one of your reviewers" in prompt
          and "and passing tests on the head you merge or the commit your "
          "checklist counts as tested" in prompt
          and "--match-head-commit" in prompt
          and "If dev moved since you tested" in prompt, prompt)
    check("integrator prompt: reviews through aihive-review, with REVIEW_RULES "
          "once and who it runs named",
          "`aihive-review --base origin/dev`" in prompt
          and "codex review" not in prompt
          and "whatever reviewer it names" in prompt
          and prompt.count(coordination.REVIEW_RULES) == 1
          and "until the review is clean" in prompt
          and "not the reviewer or how you act on its findings" in prompt
          and "the user picked for the integrator (when you started: Codex "
          "GPT-6.2-Sol (high))" in prompt, prompt)
    check("integrator prompt: no lane commit rule and no AI Hive file",
          "INTEGRATOR" in prompt and "without asking first" not in prompt
          and "Run the tests that cover" not in prompt
          and "app/__init__" not in prompt, prompt)
    picked = coordination.system_prompt_text(
        "WS", "Agent 3", board, lane=lane, aware=True, integrator=True,
        reviewer_list=[{"provider": "claude", "model": "claude-opus-5-5",
                        "effort": "max"}])
    check("integrator prompt: the integrator's own reviewers are named",
          "(when you started: Claude Opus 5.5 (max))" in picked, picked)


def test_provider_lanes_share_the_flow():
    """Every lane kind beside Claude (Codex, Gemini, Grok, Muse) gets the
    same lane flow, whatever carries it to its CLI: merge the newest base,
    run `aihive-review` (the reviewers the user picked, named as the ones it
    started with), act on the findings by REVIEW_RULES, then the Task done
    line. It names its lane and branch, never a reviewer CLI of its own,
    an agent of that kind without a lane gets no text, and the New Agent
    dialog and Ctrl+Shift+T may give each of them a lane. Only Codex is
    told its sandbox keeps .git read-only."""
    from app import coordination, lanes, reviewers
    from app.process_worker import AgentKind
    from app.widgets import main_window as mw

    board = "C:/p/.aihive/board.md"
    lane = {"root": "C:/p.lanes/x-12", "branch": "hive/x-12", "base": "main",
            "repo": "C:/p"}
    cmd = reviewers.prompt_command("origin/main")
    sandboxed = []
    for provider, kind in (("openai", AgentKind.OPENAI),
                           ("gemini", AgentKind.GEMINI),
                           ("grok", AgentKind.GROK),
                           ("muse", AgentKind.MUSE)):
        text = coordination.system_prompt_text(
            "WS", "Agent 12", board, lane=lane, aware=True, provider=provider)
        merge = text.find("merge origin/main into your")
        review = text.find(cmd)
        flag = text.find(f"line of just {lanes.DONE_MARK}")
        check(f"{provider} lane: merge the newest base, then the review, "
              f"then the Task done line", 0 < merge < review < flag,
              (merge, review, flag))
        check(f"{provider} lane: the review is aihive-review, its reviewers "
              f"named, acted on by REVIEW_RULES",
              f"`{cmd}`" in text
              and "(when you started: Codex GPT-6.2-Sol (high))" in text
              and coordination.REVIEW_RULES in text
              and "keep the command above as your review" in text, text)
        check(f"{provider} lane: never a reviewer CLI of its own",
              "codex review" not in text and "claude -p" not in text, text)
        check(f"{provider} lane: it names its lane and branch",
              lane["root"] in text and lane["branch"] in text, text[:300])
        check(f"{provider} lane: without a lane, no text",
              coordination.system_prompt_text(
                  "WS", "Agent 12", board, lane={}, provider=provider) == "")
        check(f"{provider} lane: the New Agent dialog and Ctrl+Shift+T may "
              f"give it a lane", kind in mw.LANE_KINDS)
        if "sandbox keeps .git" in text:
            sandboxed.append(provider)
        lead = coordination.system_prompt_text(
            "WS", "Agent 12", board, lane=lane, aware=True, provider=provider,
            integrator=True)
        check(f"{provider} integrator: Claude's instructions, and none of a "
              f"lane's", all(t in lead for t in (
                  "INTEGRATOR", "integrate/ branch", f"`{cmd}`",
                  coordination.REVIEW_RULES, "--match-head-commit",
                  "Start only when the user asks you to"))
              and "line of just" not in lead and "never open a pull" not in
              lead, lead)
        check(f"{provider} integrator: no character cmd.exe acts on",
              provider not in ("openai", "grok")
              or not set(lead) & set(coordination.CMD_UNSAFE))
    check("provider lanes: only Codex is told its sandbox keeps .git "
          "read-only", sandboxed == ["openai"], sandboxed)


def test_codex_lanes_get_the_review():
    """A Codex lane's instructions (the shared flow is
    test_provider_lanes_share_the_flow) reach Codex as one -c
    developer_instructions argument, so they stay one line with nothing
    cmd.exe acts on (a codex.cmd shim), user text included. The ship
    request names the lane at its flagged commit and the integrator's
    review command."""
    from PySide6.QtWidgets import QApplication
    from app import coordination, lanes, reviewers
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from main import create_main_window

    lane = {"root": "C:/p.lanes/a-10", "branch": "hive/a-10", "base": "main",
            "repo": "C:/p"}
    hostile = coordination.system_prompt_text(
        'W&S "x" 50%', 'Agent <10> | ^', "C:/p/.aihive/board.md", lane=lane,
        aware=True, provider="openai")
    cmd = reviewers.prompt_command("origin/main")
    check("codex lane: names and paths reach a codex.exe unchanged, on one "
          "line", 'W&S "x" 50%' in hostile and "Agent <10> | ^" in hostile
          and "\n" not in hostile, hostile[:200])
    shim = build_spec(AgentKind.OPENAI, "Agent 10", cwd="C:/p", pty=True)
    shim.program = r"C:\npm\codex.cmd"
    shim.system_prompt = hostile
    sent = next((a for a in shim.effective_args()
                 if a.startswith("developer_instructions=")), "")
    check("codex lane: through a codex.cmd shim no character cmd.exe acts "
          "on is left", sent and not any(
              ch in sent for ch in coordination.CMD_UNSAFE)
          and "Task done" in sent, sent[:200])
    prompt = coordination.system_prompt_text(
        "WS", "Agent 10", "C:/p/.aihive/board.md", lane=lane, aware=True,
        provider="openai")
    doc = (Path(__file__).resolve().parents[2] / "docs" / "agents"
           / "integration.md").read_text(encoding="utf-8")
    check("codex lane: the checklist's review is the exact command the "
          "code builds", cmd in doc)

    spec = build_spec(AgentKind.OPENAI, "Agent 10", cwd="C:/p", pty=True)
    spec.system_prompt = prompt
    spec.resume, spec.session_id = True, "01a2-test"
    args = spec.effective_args()
    at = args.index("-c") if "-c" in args else -1
    check("codex lane: the instructions go in as one developer_instructions "
          "argument, before resume",
          at >= 0 and args[at + 1] == "developer_instructions=" + prompt
          and at < args.index("resume"), args[-6:])
    spec.custom_command = "my-codex --profile x"
    custom = next((a for a in spec.effective_args()
                   if a.startswith("developer_instructions=")), "")
    check("codex lane: a custom command still gets the lane instructions, "
          "made safe for cmd.exe", custom and "Task done" in custom
          and not any(ch in custom for ch in coordination.CMD_UNSAFE))
    spec.custom_command = ""
    spec.system_prompt = ""
    check("codex lane: no instructions, no -c argument",
          "-c" not in spec.effective_args())

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-codex-lane-"))
    work = _make_repo(tmp)
    win = create_main_window(SessionStore(path=tmp / "session.json"))
    win._save_timer.stop()
    ws = win.manager.create_workspace("Repo", str(work))
    made = []
    try:
        with _stub_starts():
            lane_c = _lane_for(work, "Codex A", "c0de01" + "0" * 26)
            made.append(lane_c)
            cs = build_spec(AgentKind.OPENAI, "Codex A", cwd=lane_c["root"],
                            pty=True)
            cs.uid, cs.lane = "c0de01" + "0" * 26, lane_c
            c = win.manager.add_terminal(ws.id, cs, autostart=False)
            plain = win.manager.add_terminal(
                ws.id, build_spec(AgentKind.OPENAI, "Codex B", cwd=str(work),
                                  pty=True), autostart=False)
            app.processEvents()
            check("codex lane: the manager gives a laned Codex agent the "
                  "lane instructions",
                  reviewers.prompt_command("origin/main")
                  in c.spec.system_prompt
                  and lane_c["root"] in c.spec.system_prompt)
            check("codex lane: a Codex agent in the workspace folder gets none",
                  plain.spec.system_prompt == "")
            delivered = []

            class _Integrator:
                spec = type("S", (), {"name": "Integrator", "uid": "i" * 32})()

                @staticmethod
                def nudge(text):
                    delivered.append(text)
                    return True
            view = lanes.LaneView(uid=c.spec.uid, branch=lane_c["branch"],
                                  root=lane_c["root"], ahead=1, done="c" * 40)
            win._store_audit = lambda line: None
            win._type_ship(_Integrator, [(c, view)])
            check("codex lane: the ship request names the lane at its "
                  "flagged commit", delivered
                  and f"{lane_c['branch']} at {'c' * 12}" in delivered[0],
                  delivered)
            check("codex lane: the ship request itself names the review "
                  "command and who it runs, on one line",
                  "`aihive-review --base origin/main`" in delivered[0]
                  and "Codex GPT-6.2-Sol (high)" in delivered[0]
                  and "\n" not in delivered[0], delivered)
    finally:
        win.close()
        app.processEvents()


def test_gemini_lanes_get_the_review():
    """A Gemini lane's rules (the shared flow is
    test_provider_lanes_share_the_flow) reach agy, which has no
    system-prompt flag, as the AGENTS.md of a folder of the agent's own that
    it launches with --add-dir; an agent that leaves its lane loses the
    file. Restart in own lane is offered on a Gemini card (not on a Codex
    one)."""
    from PySide6.QtWidgets import QApplication
    from app import coordination, lanes, reviewers
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from main import create_main_window

    lane = {"root": "C:/p.lanes/g-10", "branch": "hive/g-10", "base": "main",
            "repo": "C:/p"}
    cmd = reviewers.prompt_command("origin/main")
    prompt = coordination.system_prompt_text(
        "WS", "Agent 10", "C:/p/.aihive/board.md", lane=lane, aware=True,
        provider="gemini")
    check("gemini lane: the rules file says it is AI Hive's, not the "
          "project's", prompt.startswith("# AI Hive lane rules")
          and "never edit or commit it" in prompt, prompt[:120])
    codex = coordination.system_prompt_text(
        "WS", "Agent 10", "C:/p/.aihive/board.md", lane=lane, aware=True,
        provider="openai")
    check("gemini lane: the Codex lane text is unchanged by the shared flow",
          "\n" not in codex and codex.endswith("never work around it.")
          and cmd in codex, codex[-120:])

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-gemini-lane-"))
    board = tmp / "board"
    folder = coordination.write_gemini_rules(str(board), "u1", "rules A\n")
    path = Path(folder) / coordination.GEMINI_RULES_FILENAME
    check("gemini rules: written to the agent's own folder",
          folder == coordination.gemini_rules_dir(str(board), "u1")
          and path.read_text(encoding="utf-8") == "rules A\n", folder)
    check("gemini rules: an unchanged text keeps the file as it is",
          coordination.write_gemini_rules(str(board), "u1", "rules A\n")
          == folder)
    path.write_bytes(b"\xff\xfe#\x00")      # UTF-16, not valid UTF-8
    check("gemini rules: a file in another encoding is rewritten, never "
          "raised", coordination.write_gemini_rules(
              str(board), "u1", "rules A\n") == folder
          and path.read_text(encoding="utf-8") == "rules A\n")
    coordination.write_gemini_rules(str(board), "u1", "")
    check("gemini rules: an empty text removes the file",
          not path.exists())
    outside = tmp / "AGENTS.md"
    outside.write_text("theirs", encoding="utf-8")
    check("gemini rules: a uid that is a path reaches no file outside "
          "gemini-rules", all(
              coordination.write_gemini_rules(str(board), bad, "") == ""
              and coordination.write_gemini_rules(str(board), bad, "x") == ""
              for bad in ("../..", "..", str(tmp), "", "a/../../.."))
          and outside.read_text(encoding="utf-8") == "theirs")

    spec = build_spec(AgentKind.GEMINI, "Agent 10", cwd="C:/p", pty=True)
    spec.extra_dirs = ["C:/p/.aihive", "C:/p/.aihive/gemini-rules/u1"]
    args = spec.effective_args()
    check("gemini lane: every folder goes to agy as --add-dir",
          args.count("--add-dir") == 2
          and "C:/p/.aihive/gemini-rules/u1" in args, args)

    app = QApplication.instance() or QApplication([])
    work = _make_repo(tmp)
    win = create_main_window(SessionStore(path=tmp / "session.json"))
    win._save_timer.stop()
    ws = win.manager.create_workspace("Repo", str(work))
    try:
        with _stub_starts():
            uid = "9e3101" + "0" * 26
            lane_g = _lane_for(work, "Gemini A", uid)
            gs = build_spec(AgentKind.GEMINI, "Gemini A", cwd=lane_g["root"],
                            pty=True)
            gs.uid, gs.lane = uid, lane_g
            g = win.manager.add_terminal(ws.id, gs, autostart=False)
            plain = win.manager.add_terminal(
                ws.id, build_spec(AgentKind.GEMINI, "Gemini B", cwd=str(work),
                                  pty=True), autostart=False)
            cx = win.manager.add_terminal(
                ws.id, build_spec(AgentKind.OPENAI, "Codex B", cwd=str(work),
                                  pty=True), autostart=False)
            app.processEvents()
            rules = coordination.gemini_rules_dir(ws.board.dir, uid)
            agents_md = Path(rules) / coordination.GEMINI_RULES_FILENAME
            check("gemini lane: the manager adds the board and the agent's "
                  "rules folder", g.spec.extra_dirs == [ws.board.dir, rules],
                  g.spec.extra_dirs)
            text = (agents_md.read_text(encoding="utf-8")
                    if agents_md.is_file() else "")
            check("gemini lane: its AGENTS.md holds the lane rules",
                  reviewers.prompt_command("origin/main") in text
                  and lane_g["root"] in text, text[:200])
            check("gemini lane: a Gemini agent in the workspace folder gets "
                  "only the board", plain.spec.extra_dirs == [ws.board.dir]
                  and not (Path(coordination.gemini_rules_dir(
                      ws.board.dir, plain.spec.uid))
                      / coordination.GEMINI_RULES_FILENAME).exists(),
                  plain.spec.extra_dirs)

            win.manager.set_workspace_lanes(ws.id, True)
            adopt = win._adopt_state(ws, plain)
            check("gemini lane: Restart in own lane is offered on a Gemini "
                  "card, and its tip doesn't promise New Agent resumes it",
                  adopt is not None and adopt[0] is True
                  and "New Agent can resume it" not in adopt[1], adopt)
            check("gemini lane: Restart in own lane is not offered on a "
                  "Codex card", win._adopt_state(ws, cx) is None)
            role = win._integration_info(plain)["role"]
            check("gemini lane: a Gemini card offers Make integrator, and "
                  "says it ships only on a click", role[:2]
                  == ("Make integrator", True) and "own lane" in role[2]
                  and "only when you click" in role[2], role)
            asked = []
            win._confirm_integrator_adopt = (
                lambda agent: (asked.append(agent.spec.name), False)[1])
            win._on_lane_action(ws.id, plain.id, "integrator")
            check("gemini lane: Make integrator on a laneless Gemini card "
                  "asks first, and Cancel restarts nothing",
                  asked == ["Gemini B"] and not plain.spec.lane
                  and not plain.start_hold()
                  and win.manager.integrator(ws.id) is None)
            for box in list(win._lane_boxes):
                box.close()

            delivered = []

            class _Integrator:
                spec = type("S", (), {"name": "Integrator", "uid": "i" * 32})()

                @staticmethod
                def nudge(text):
                    delivered.append(text)
                    return True
            view = lanes.LaneView(uid=uid, branch=lane_g["branch"],
                                  root=lane_g["root"], ahead=1, done="9" * 40)
            win._store_audit = lambda line: None
            cview = lanes.LaneView(uid=cx.spec.uid, branch="hive/c",
                                   root="C:/c", ahead=1, done="c" * 40)
            win._type_ship(_Integrator, [(g, view), (cx, cview)])
            check("gemini lane: a batch with a Codex and a Gemini lane asks "
                  "for one review run naming both lanes, on one line",
                  f"{lane_g['branch']} at {'9' * 12}" in delivered[-1]
                  and "\n" not in delivered[-1]
                  and "hive/c at " in delivered[-1]
                  and delivered[-1].count("aihive-review") == 1
                  and "claude -p" not in delivered[-1], delivered[-1])

            real_write = coordination.write_gemini_rules
            coordination.write_gemini_rules = lambda *a: ""
            try:
                win.manager._apply_coordination(ws, g)
                failed = g.id in win.manager._coordination_pending
            finally:
                coordination.write_gemini_rules = real_write
            win.manager._apply_coordination(ws, g)
            check("gemini lane: rules that could not be written are tried "
                  "again before the next start, and then attached",
                  failed and g.id not in win.manager._coordination_pending
                  and rules in g.spec.extra_dirs, g.spec.extra_dirs)

            win.manager.clear_agent_lane(ws.id, g.id)
            check("gemini lane: an agent that leaves its lane loses its "
                  "rules", not agents_md.exists()
                  and g.spec.extra_dirs == [ws.board.dir],
                  g.spec.extra_dirs)
    finally:
        win.close()
        app.processEvents()


def test_muse_lanes_get_their_rules_file():
    """A Muse agent can have a lane of its own (the shared flow is
    test_provider_lanes_share_the_flow). muse takes no per-run
    instructions, so its lane rules are the AGENTS.md at the lane's root,
    which git ignores in that lane only (a per-worktree excludes file),
    and the card launches with --trust-workspace so muse loads it. Never
    over a tracked or foreign AGENTS.md, and a Muse lane is never
    shared."""
    from PySide6.QtWidgets import QApplication
    from app import coordination, lanes, reviewers
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from app.widgets import main_window as mw
    from main import create_main_window

    lane = {"root": "C:/p.lanes/x-12", "branch": "hive/x-12", "base": "main",
            "repo": "C:/p"}
    text = coordination.system_prompt_text(
        "WS", "Agent 12", "C:/p/.aihive/board.md", lane=lane, aware=True,
        provider="muse")
    cmd = reviewers.prompt_command("origin/main")
    check("muse lane: the rules file says it is AI Hive's",
          text.startswith(coordination.MUSE_RULES_MARK)
          and "never edit, add or commit" in text, text[:300])

    spec = build_spec(AgentKind.MUSE, "Agent 12", cwd=lane["root"],
                      model="muse-spark-1.3")
    check("muse lane: no rules, no trust flag",
          "--trust-workspace" not in spec.effective_args())
    spec.system_prompt = text
    spec.session_id = "01a239ba-72e1-7bd3-940c-6963ca325271"
    spec.resume = True
    args = spec.effective_args()
    check("muse lane: a laned card launches trusted, a root option ahead "
          "of resume, and the text itself never goes on the command line",
          "--trust-workspace" in args
          and args.index("--trust-workspace") < args.index("resume")
          and text not in args, args)
    custom = build_spec(AgentKind.MUSE, "Agent 12", cwd=lane["root"],
                        args=["--workspace", "C:/p", "--workspace=C:/p",
                              "--model", "muse-spark-1.3"])
    custom.system_prompt, custom.lane = text, dict(lane)
    check("muse lane: a --workspace of the card's own is dropped, so muse "
          "trusts and works in the lane", not any(
              a.startswith("--workspace") or a == "C:/p"
              for a in custom.effective_args())
          and "muse-spark-1.3" in custom.effective_args(),
          custom.effective_args())

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-muse-lane-"))
    work = _make_repo(tmp)
    a = _lane_for(work, "Muse A", "a05e01" + "0" * 26)
    root = Path(a["root"])
    rules = root / coordination.MUSE_RULES_FILENAME
    check("muse lane: the rules are written at the lane's root",
          coordination.write_muse_rules(a["root"], text) == ""
          and rules.read_text(encoding="utf-8") == text)
    check("muse lane: git ignores them in the lane",
          _git(root, "status", "--porcelain") == ""
          and lanes.lane_snap(_entry("A", "Muse A", a), {}).dirty == [])
    (work / "AGENTS.md").write_text("main's own\n")
    check("muse lane: ...and only there: an AGENTS.md in the main checkout "
          "still shows", "AGENTS.md" in _git(work, "status", "--porcelain"))
    (work / "AGENTS.md").unlink()
    check("muse lane: a second write changes nothing",
          coordination.write_muse_rules(a["root"], text) == "")
    check("muse lane: empty text removes the file AI Hive wrote",
          coordination.write_muse_rules(a["root"], "") == ""
          and not rules.exists())
    rules.write_text("somebody's notes\n", encoding="utf-8")
    why = coordination.write_muse_rules(a["root"], text)
    check("muse lane: an AGENTS.md AI Hive did not write is left alone",
          "did not write" in why
          and rules.read_text(encoding="utf-8") == "somebody's notes\n", why)
    check("muse lane: ...even by an empty write",
          coordination.write_muse_rules(a["root"], "") == ""
          and rules.exists())
    rules.unlink()

    b = _lane_for(work, "Muse B", "a05e02" + "0" * 26)
    _commit(b["root"], "AGENTS.md", "the project's rules\n", "rules")
    why = coordination.write_muse_rules(b["root"], text)
    check("muse lane: never over a tracked AGENTS.md",
          "tracks its own" in why
          and (Path(b["root"]) / "AGENTS.md").read_text()
          == "the project's rules\n", why)
    c = _lane_for(work, "Muse C", "a05e03" + "0" * 26)
    _commit(c["root"], ".gitignore", ".venv/\nnode_modules/\nbuild/\n"
            "!/AGENTS.md\n", "unignore")
    (Path(c["root"]) / "AGENTS.md").write_text(text, encoding="utf-8")
    why = coordination.write_muse_rules(c["root"], text)
    check("muse lane: a .gitignore that un-ignores AGENTS.md gets no rules "
          "file, and the one AI Hive wrote before goes", ".gitignore" in why
          and not (Path(c["root"]) / "AGENTS.md").exists(), why)
    _drop_lane_folder(c["root"])
    # an excludesFile set in an included config file (dotfiles): the lane's
    # copy must still carry it, or a .env it lists shows up untracked
    (tmp / "dotfiles-ignore").write_text(".env\n", encoding="utf-8")
    (tmp / "dotfiles.gitconfig").write_text(
        "[core]\n\texcludesFile = "
        + str(tmp / "dotfiles-ignore").replace("\\", "/") + "\n",
        encoding="utf-8")
    _git(work, "config", "include.path",
         str(tmp / "dotfiles.gitconfig").replace("\\", "/"))
    d = _lane_for(work, "Muse D", "a05e04" + "0" * 26)
    (Path(d["root"]) / ".env").write_text("SECRET=1\n")
    check("muse lane: an excludesFile from an included config still "
          "ignores its files in the lane",
          coordination.write_muse_rules(d["root"], text) == ""
          and ".env" not in _git(d["root"], "status", "--porcelain"),
          _git(d["root"], "status", "--porcelain"))
    _git(work, "config", "--unset", "include.path")
    _drop_lane_folder(d["root"])
    check("muse lane: the dialog check sees a tracked AGENTS.md",
          mw._muse_lane_blocked(b["root"])
          and not mw._muse_lane_blocked(str(work)))

    app = QApplication.instance() or QApplication([])
    win = create_main_window(SessionStore(path=tmp / "session.json"))
    win._save_timer.stop()
    ws = win.manager.create_workspace("Repo", str(work))
    try:
        with _stub_starts():
            xs = build_spec(AgentKind.MUSE, "Muse A", cwd=a["root"])
            xs.uid, xs.lane = "a05e01" + "0" * 26, a
            x = win.manager.add_terminal(ws.id, xs, autostart=False)
            app.processEvents()
            check("muse lane: the manager writes a laned Muse agent's rules "
                  "and launches it trusted",
                  rules.is_file() and cmd in rules.read_text(encoding="utf-8")
                  and "--trust-workspace" in x.spec.effective_args(),
                  x.spec.effective_args())
            audited = []
            win.manager.audit = audited.append
            ys = build_spec(AgentKind.MUSE, "Muse B", cwd=b["root"])
            ys.uid, ys.lane = "a05e02" + "0" * 26, b
            y = win.manager.add_terminal(ws.id, ys, autostart=False)
            check("muse lane: a lane whose repo tracks AGENTS.md gets no "
                  "rules and no trust, audited once",
                  y.spec.system_prompt == ""
                  and "--trust-workspace" not in y.spec.effective_args()
                  and sum("MUSE-RULES-FAIL" in ln for ln in audited) == 1,
                  audited)
            told = []
            y.notice = told.append
            win.manager._apply_coordination(ws, y)
            check("muse lane: the same failure again is not told twice",
                  told == [] and sum("MUSE-RULES-FAIL" in ln
                                     for ln in audited) == 1, told)
            win.manager._muse_rules_failed.pop(y.id, None)
            win.manager._apply_coordination(ws, y)
            check("muse lane: ...and the card says why", any(
                "tracks its own" in t and "Task done" in t for t in told),
                told)
            win.manager._board_missed.pop(ws.id, None)
            win.manager._coordinate_before_start(ws.id, y)
            check("muse lane: a Muse rules failure on start does not "
                  "throttle the workspace's board retry",
                  y.id in win.manager._coordination_pending
                  and ws.id not in win.manager._board_missed,
                  win.manager._board_missed)
            check("muse lane: a Muse agent's lane is never offered to share",
                  not any(lanes.same_path(lane_["root"], a["root"])
                          or lanes.same_path(lane_["root"], b["root"])
                          for _l, lane_ in win._joinable_lanes(ws)),
                  win._joinable_lanes(ws))
            rules.write_text("merged in from the base\n", encoding="utf-8")
            _git(a["root"], "add", "-f", "AGENTS.md")
            _git(a["root"], "commit", "-q", "-m", "the base tracks it")
            win.manager._coordinate_before_start(ws.id, x)
            check("muse lane: every start checks the file again, so a "
                  "tracked one that replaced it is never trusted",
                  x.spec.system_prompt == ""
                  and "--trust-workspace" not in x.spec.effective_args(),
                  x.spec.effective_args())
            _git(a["root"], "reset", "-q", "--hard", "HEAD~1")
            win.manager._coordinate_before_start(ws.id, x)
            check("muse lane: ...and once it is gone, the rules come back",
                  rules.is_file() and x.spec.system_prompt != "")
            fails = sum("MUSE-RULES-FAIL" in ln for ln in audited)
            coming = dict(a, root=str(tmp / "lane-being-created"))
            ns = build_spec(AgentKind.MUSE, "Muse N", cwd=str(work))
            ns.uid, ns.lane = "a05e08" + "0" * 26, coming
            n = win.manager.add_terminal(ws.id, ns, autostart=False)
            check("muse lane: a lane still being created waits quietly, "
                  "with no failure audited or told",
                  n.spec.system_prompt == ""
                  and n.id in win.manager._coordination_pending
                  and sum("MUSE-RULES-FAIL" in ln for ln in audited)
                  == fails, audited)
            plain = build_spec(AgentKind.MUSE, "Muse P", cwd=a["root"],
                               args=["--workspace", "C:/elsewhere"])
            plain.lane = dict(a)
            check("muse lane: a laned card drops its own --workspace even "
                  "with no rules", "--workspace" not in plain.effective_args()
                  and "--trust-workspace" not in plain.effective_args(),
                  plain.effective_args())
            foreign = dict(a, root=str(tmp / "not-a-lane"))
            os.makedirs(foreign["root"])
            zs = build_spec(AgentKind.MUSE, "Muse Z", cwd=foreign["root"])
            zs.uid, zs.lane = "a05e09" + "0" * 26, foreign
            z = win.manager.add_terminal(ws.id, zs, autostart=False)
            check("muse lane: a folder that is not the lane's worktree gets "
                  "no rules file and no trust",
                  z.spec.system_prompt == ""
                  and not (Path(foreign["root"]) / "AGENTS.md").exists())
            win.manager.clear_agent_lane(ws.id, x.id)
            check("muse lane: an agent that leaves its lane is no longer "
                  "trusted", x.spec.system_prompt == ""
                  and "--trust-workspace" not in x.spec.effective_args())
    finally:
        win.close()
        app.processEvents()
    for lane_ in (a, b):
        _drop_lane_folder(lane_["root"])
    shutil.rmtree(tmp, ignore_errors=True)


def test_muse_lanes_carry_the_project_claude_md():
    """muse ignores a lane's CLAUDE.md when an AGENTS.md is beside it
    (its startup warning), so the AGENTS.md AI Hive writes for a Muse
    lane must carry the project's CLAUDE.md below the lane rules, read
    fresh on every write. Otherwise a Muse lane in a CLAUDE.md repo
    silently loses every project rule that file holds."""
    from app import coordination

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-muse-claude-"))
    try:
        work = _make_repo(tmp)
        _commit(work, "CLAUDE.md",
                "# Project rules\n\n- Never delete the session file.\n",
                "project rules")
        _git(work, "push", "-q", "origin", "main")
        lane = _lane_for(work, "Muse A", "a05e11" + "0" * 26)
        root = Path(lane["root"])
        rules = root / coordination.MUSE_RULES_FILENAME
        project = root / "CLAUDE.md"
        text = coordination.system_prompt_text(
            "WS", "Muse A", "C:/p/.aihive/board.md", lane=lane, aware=True,
            provider="muse")
        check("muse lane: the rules file carries the lane's CLAUDE.md",
              coordination.write_muse_rules(lane["root"], text) == ""
              and rules.read_text(encoding="utf-8").startswith(
                  coordination.MUSE_RULES_MARK)
              and "Never delete the session file."
              in rules.read_text(encoding="utf-8")
              and rules.read_text(encoding="utf-8").find("AI Hive lane rules")
              < rules.read_text(encoding="utf-8").find(
                  "Never delete the session file.")
              and "Never delete the session file." in project.read_text(
                  encoding="utf-8"),
              rules.read_text(encoding="utf-8")[:400])
        check("muse lane: a carried CLAUDE.md leaves git status clean",
              _git(root, "status", "--porcelain") == "",
              _git(root, "status", "--porcelain"))
        project.write_text("# Project rules\n\n- Always keep a backup.\n",
                           encoding="utf-8")
        check("muse lane: a changed CLAUDE.md is carried fresh",
              coordination.write_muse_rules(lane["root"], text) == ""
              and "Always keep a backup."
              in rules.read_text(encoding="utf-8")
              and "Never delete the session file."
              not in rules.read_text(encoding="utf-8"),
              rules.read_text(encoding="utf-8")[:400])
        rule = "- Keep \u201cbackups\u201d always.\n"
        for label, data in (
                ("a UTF-8 BOM", b"\xef\xbb\xbf" + rule.encode("utf-8")),
                ("UTF-16", rule.encode("utf-16")),
                ("a cp1252 byte", rule.encode("cp1252"))):
            project.write_bytes(data)
            got = (coordination.write_muse_rules(lane["root"], text),
                   rules.read_text(encoding="utf-8"))
            check(f"muse lane: a CLAUDE.md with {label} is carried, not a "
                  f"lane without rules",
                  got[0] == "" and "\ufeff" not in got[1]
                  and "backups" in got[1] and "Keep" in got[1], got)
        before = rules.read_text(encoding="utf-8")
        project.unlink()
        project.mkdir()                 # can't be read at all
        why = coordination.write_muse_rules(lane["root"], text)
        check("muse lane: an unreadable CLAUDE.md fails closed, never "
              "lane rules alone", "CLAUDE.md" in why
              and rules.read_text(encoding="utf-8") == before, why)
        project.rmdir()
        check("muse lane: with no CLAUDE.md the file is the lane text",
              coordination.write_muse_rules(lane["root"], text) == ""
              and rules.read_text(encoding="utf-8") == text)
        project.write_text("# Project rules\n", encoding="utf-8")
        check("muse lane: empty text still removes only AI Hive's file",
              coordination.write_muse_rules(lane["root"], "") == ""
              and not rules.exists() and project.exists())
        _drop_lane_folder(lane["root"])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_grok_lanes_get_the_review():
    """A Grok lane's rules (the shared flow is
    test_provider_lanes_share_the_flow) reach grok as one --rules argument
    (grok appends it to its own system prompt): one line, cmd.exe-safe
    through a shim. Restart in own lane is offered on a Grok card."""
    from PySide6.QtWidgets import QApplication
    from app import coordination, reviewers
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from main import create_main_window

    lane = {"root": "C:/p.lanes/x-11", "branch": "hive/x-11", "base": "main",
            "repo": "C:/p"}
    prompt = coordination.system_prompt_text(
        "WS", "Agent 11", "C:/p/.aihive/board.md", lane=lane, aware=True,
        provider="grok")
    check("grok lane: the text is one line, for a single --rules argument",
          "\n" not in prompt and "\r" not in prompt)

    spec = build_spec(AgentKind.GROK, "Agent 11", cwd="C:/p", pty=True)
    spec.extra_dirs = ["C:/p/.aihive"]
    spec.system_prompt = 'say "Task done" & stop'
    args = spec.effective_args()
    check("grok lane: the rules go to grok as one --rules argument, and no "
          "--add-dir, which grok refuses",
          "--add-dir" not in args
          and args[args.index("--rules") + 1] == spec.system_prompt, args)
    laned = build_spec(AgentKind.GROK, "Agent 11", cwd=lane["root"],
                       pty=True, args=["--cwd", "C:/p", "--cwd=C:/p", "-m",
                                       "grok-4.7"])
    check("grok lane: a --cwd of the card's own is kept off a lane",
          laned.effective_args().count("--cwd") == 1, laned.effective_args())
    laned.lane = dict(lane)
    check("grok lane: ...and dropped in one, so grok works in the lane",
          not any(a.startswith("--cwd") or a == "C:/p"
                  for a in laned.effective_args())
          and "grok-4.7" in laned.effective_args(), laned.effective_args())
    spec.program = "C:/tools/grok.cmd"
    args = spec.effective_args()
    check("grok lane: through a .cmd shim the rules lose what cmd.exe acts "
          "on", args[args.index("--rules") + 1] == "say Task done  stop",
          args)

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-grok-lane-"))
    work = _make_repo(tmp)
    win = create_main_window(SessionStore(path=tmp / "session.json"))
    win._save_timer.stop()
    ws = win.manager.create_workspace("Repo", str(work))
    try:
        with _stub_starts():
            uid = "9e3111" + "0" * 26
            lane_x = _lane_for(work, "Grok A", uid)
            xs = build_spec(AgentKind.GROK, "Grok A", cwd=lane_x["root"],
                            pty=True)
            xs.uid, xs.lane = uid, lane_x
            x = win.manager.add_terminal(ws.id, xs, autostart=False)
            plain = win.manager.add_terminal(
                ws.id, build_spec(AgentKind.GROK, "Grok B", cwd=str(work),
                                  pty=True), autostart=False)
            app.processEvents()
            check("grok lane: the manager gives a laned Grok agent its "
                  "lane rules and no folder to add",
                  x.spec.extra_dirs == []
                  and reviewers.prompt_command("origin/main")
                  in x.spec.system_prompt
                  and lane_x["root"] in x.spec.system_prompt,
                  (x.spec.extra_dirs, x.spec.system_prompt[:120]))
            check("grok lane: a Grok agent in the workspace folder gets no "
                  "rules", plain.spec.extra_dirs == []
                  and plain.spec.system_prompt == "",
                  (plain.spec.extra_dirs, plain.spec.system_prompt))

            win.manager.set_workspace_lanes(ws.id, True)
            adopt = win._adopt_state(ws, plain)
            check("grok lane: Restart in own lane is offered on a Grok card, "
                  "and its tip doesn't promise New Agent resumes it",
                  adopt is not None and adopt[0] is True
                  and "New Agent can resume it" not in adopt[1], adopt)
            role = win._integration_info(plain)["role"]
            check("grok lane: a Grok card offers Make integrator",
                  role[:2] == ("Make integrator", True), role)

            win.manager.clear_agent_lane(ws.id, x.id)
            check("grok lane: an agent that leaves its lane loses its rules",
                  x.spec.system_prompt == "" and x.spec.extra_dirs == [],
                  x.spec.system_prompt[:80])
    finally:
        win.close()
        app.processEvents()


def test_lane_menu_copies_branch_name():
    """The lane chip's menu offers Copy branch name, which puts the lane's
    branch on the clipboard. A laneless agent has no lane menu at all."""
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtWidgets import QApplication
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-copy-branch-"))
    work = _make_repo(tmp)
    win = create_main_window(SessionStore(path=tmp / "session.json"))
    win._save_timer.stop()
    ws = win.manager.create_workspace("Repo", str(work))
    lane = _lane_for(work, "Agent A", "c0b7a1" + "0" * 26)
    try:
        with _stub_starts():
            spec = build_spec(AgentKind.CLAUDE, "Agent A", cwd=lane["root"],
                              pty=True)
            spec.uid = "c0b7a1" + "0" * 26
            spec.lane = lane
            a = win.manager.add_terminal(ws.id, spec, autostart=False)
            plain = win.manager.add_terminal(
                ws.id, build_spec(AgentKind.CLAUDE, "Plain", cwd=str(work),
                                  pty=True), autostart=False)
            app.processEvents()
            page = win._pages[ws.id]
            check("copy branch: a laneless agent has no lane menu",
                  page.card_for(plain.id)._lane_menu() is None)
            menu = page.card_for(a.id)._lane_menu()
            act = next((x for x in menu.actions()
                        if x.text() == "Copy branch name"), None)
            check("copy branch: the lane menu offers Copy branch name",
                  act is not None, [x.text() for x in menu.actions()])
            QGuiApplication.clipboard().setText("before")
            if act is not None:
                act.trigger()
            check("copy branch: it copies the lane's branch",
                  QGuiApplication.clipboard().text() == lane["branch"],
                  (QGuiApplication.clipboard().text(), lane["branch"]))
            for agent in list(ws.agents):
                win._close_agent(ws.id, agent.id)
            win.lane_ops.drain(60)
    finally:
        win.close()
        app.processEvents()
        if os.path.isdir(lane["root"]):
            _drop_lane_folder(lane["root"])
        shutil.rmtree(tmp, ignore_errors=True)


def test_reviewers_dialog_choice_grays_and_keeps_values():
    """The Reviewers dialog (app/widgets/reviewers_dialog.py): a card left
    on the workspace's list shows its own list disabled (it used to look
    editable while it could not be touched), picking its own enables it,
    a lone row has no remove button, and Reset goes back to the
    workspace's list."""
    from PySide6.QtWidgets import QApplication
    from app.widgets.main_window import MainWindow
    from app.widgets.reviewers_dialog import ReviewersDialog
    QApplication.instance() or QApplication([])
    inh = [{"provider": "openai", "model": "", "effort": "high"}]
    dlg = ReviewersDialog("Reviewers: A", "intro",
                          [("agent", "A", [], inh, "Only A uses them.")])
    editor, same = dlg.editors["agent"], dlg.inherit["agent"]
    check("reviewers dialog: the workspace's list is picked, own is grayed",
          same.isChecked() and not editor.isEnabled()
          and dlg.values() == {"agent": None})
    own = next(b for b in same.group().buttons() if b is not same)
    own.setChecked(True)
    row = editor.rows[0]
    check("reviewers dialog: its own enables the rows, a lone row can't go",
          editor.isEnabled() and row.remove.isHidden()
          and dlg.values()["agent"][0]["provider"] == "openai")
    editor._add_default()
    check("reviewers dialog: a second row adds the other CLI, both removable",
          [r.value()["provider"] for r in editor.rows] == ["openai", "claude"]
          and not any(r.remove.isHidden() for r in editor.rows))
    dlg.reset()
    check("reviewers dialog: Reset goes back to the workspace's list",
          same.isChecked() and dlg.values() == {"agent": None}
          and len(editor.rows) == 1 and not editor.isEnabled())
    ws = ReviewersDialog("Reviewers: W", MainWindow.REVIEWERS_INTRO,
                         MainWindow.reviewer_sections({"lane": inh}))
    check("reviewers dialog: a workspace has both roles and no choice",
          set(ws.editors) == {"lane", "integrator"} and not ws.inherit
          and ws.values()["lane"][0]["effort"] == "high")
    # the real theme, whatever an earlier test in this process left: its
    # padding is what makes full lists tall
    from app import ui_theme
    app = QApplication.instance()
    old_qss = app.styleSheet()
    app.setStyleSheet(ui_theme.build_qss())
    try:
        big = ReviewersDialog("Reviewers: W", MainWindow.REVIEWERS_INTRO,
                              MainWindow.reviewer_sections({}))
        big.show()
        QApplication.processEvents()
        for _ in range(3):      # the user fills both lists, dialog open
            for ed in big.editors.values():
                ed._add_default()
                QApplication.processEvents()
        QApplication.processEvents()
        avail = big.screen().availableGeometry()
        lane = big.editors["lane"]
        check("reviewers dialog: four reviewers in both lists keep Save on "
              "the screen",
              len(lane.rows) == 4 and not lane.add_btn.isEnabled()
              and big.frameGeometry().bottom() <= avail.bottom()
              and big._scroll.minimumHeight() <= big._room(),
              (big.frameGeometry(), avail))
        from PySide6.QtCore import QPoint, QPointF, Qt
        from PySide6.QtGui import QWheelEvent
        cli = lane.rows[0].provider
        before = cli.currentData()
        QApplication.sendEvent(cli, QWheelEvent(
            QPointF(5, 5), QPointF(cli.mapToGlobal(QPoint(5, 5))),
            QPoint(0, 0), QPoint(0, -120), Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase,
            False))
        check("reviewers dialog: the wheel over a picker scrolls, it never "
              "changes the reviewer",
              cli.currentData() == before, (before, cli.currentData()))
        lane._remove(lane.rows[-1])
        QApplication.processEvents()
        QApplication.processEvents()
        want = min(big._body.sizeHint().height(), big._room())
        check("reviewers dialog: a removed row frees its space and the add "
              "button comes back",
              lane.add_btn.isEnabled()
              and big._scroll.minimumHeight() == want,
              (big._scroll.minimumHeight(), want))
        big.close()
    finally:
        app.setStyleSheet(old_qss)
    for d in (dlg, ws, big):
        d.deleteLater()


def test_reviewers_header_and_cards_are_linked():
    """The integrator has one list: its card's Reviewers and the workspace
    header's Integrator section edit the same one (a card's own list used
    to win, so the header showed one model while the integrator ran
    another). A new Implementers list in the header goes to every
    implementer. Only an implementer's card can unlink it from that list,
    and the header then names it."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    from app import reviewers
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from app.widgets.reviewers_dialog import ReviewersDialog
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-reviewers-own-"))
    work = _make_repo(tmp)
    store = SessionStore(path=tmp / "session.json")
    win = create_main_window(store)
    win._save_timer.stop()
    ws = win.manager.create_workspace("Repo", str(work))
    asked, answer = [], []

    def ask(title, intro, sections):
        """The dialog, saved with `answer`'s changes on top of what it
        shows, or cancelled without one."""
        asked.append(sections)
        if not answer:
            return None
        dlg = ReviewersDialog(title, intro, sections)
        got = {**dlg.values(), **answer.pop()}
        dlg.deleteLater()
        return got

    def pick(model):
        return [{"provider": "openai", "model": model, "effort": "high"}]

    def runs(agent):
        path = agent.spec.env.get(reviewers.REVIEWERS_ENV, "")
        return reviewers.read_file(path)[0]

    win._ask_reviewers = ask
    astra, luna = pick("gpt-6.3-astra"), pick("gpt-6-luna")
    default = list(reviewers.DEFAULT_REVIEWERS)
    try:
        with _stub_starts():
            made = []
            for n, name in enumerate(("Agent I", "Agent L", "Agent M")):
                uid = f"7e7702{n}" + "0" * 25
                lane = _lane_for(work, name, uid)
                spec = build_spec(AgentKind.CLAUDE, name, cwd=lane["root"],
                                  pty=True)
                spec.uid, spec.lane = uid, lane
                made.append(win.manager.add_terminal(ws.id, spec,
                                                     autostart=False))
            app.processEvents()
            integ, lane_a, lane_b = made
            win.manager.set_agent_reviewers(ws.id, integ.id, astra)
            check("reviewers linked: the integrator role is given",
                  win.manager.set_integrator(ws.id, integ.id))
            check("reviewers linked: a new integrator runs the workspace's "
                  "Integrator list, not its pick as an implementer",
                  runs(integ) == default and integ.spec.reviewers == [])

            # the integrator's card and the header, one list both ways
            answer.append({"agent": luna})
            win._edit_agent_reviewers(ws.id, integ)
            check("reviewers linked: the integrator's card has one list, "
                  "with no choice of its own",
                  len(asked[-1]) == 1 and asked[-1][0][3] is None, asked[-1])
            check("reviewers linked: a pick on the integrator's card is the "
                  "workspace's Integrator list",
                  ws.reviewers == {"integrator": luna}
                  and runs(integ) == luna and integ.spec.reviewers == []
                  and runs(lane_a) == default, ws.reviewers)
            win._edit_workspace_reviewers(ws.id)
            shown = {sec[0]: sec for sec in asked[-1]}
            check("reviewers linked: the header shows that list and names "
                  "no override",
                  shown["integrator"][2] == luna
                  and not shown["integrator"][5] and not shown["lane"][5],
                  shown)
            answer.append({"integrator": astra})
            win._edit_workspace_reviewers(ws.id)
            win._edit_agent_reviewers(ws.id, integ)
            check("reviewers linked: a pick in the header reaches the "
                  "integrator and its card",
                  runs(integ) == astra and asked[-1][0][2] == astra,
                  asked[-1])
            check("reviewers linked: the integrator can't get a list of "
                  "its own",
                  not win.manager.set_agent_reviewers(ws.id, integ.id, luna)
                  and runs(integ) == astra)

            # implementers: unlinked from the card, relinked by the header
            answer.append({"agent": luna})
            win._edit_agent_reviewers(ws.id, lane_a)
            check("reviewers linked: an implementer's card unlinks only "
                  "that agent",
                  asked[-1][0][3] == default and runs(lane_a) == luna
                  and runs(lane_b) == default
                  and "lane" not in ws.reviewers)
            tip = win._pages[ws.id].reviewers_btn.toolTip()
            check("reviewers linked: the header tip names the unlinked "
                  "implementer", "Agent L uses its own" in tip, tip)
            lane_a.set_name("Agent R")
            app.processEvents()
            tip = win._pages[ws.id].reviewers_btn.toolTip()
            check("reviewers linked: a rename redraws the header tip",
                  "Agent R uses its own" in tip, tip)
            answer.append({"integrator": luna})
            win._edit_workspace_reviewers(ws.id)
            lines = {sec[0]: sec[5] for sec in asked[-1]}
            check("reviewers linked: the dialog names the unlinked "
                  "implementer under Implementers only",
                  "Agent R" in lines["lane"]
                  and "Agent M" not in lines["lane"]
                  and not lines["integrator"], lines)
            check("reviewers linked: saving a new Integrator list keeps an "
                  "implementer's own",
                  runs(integ) == luna and runs(lane_a) == luna
                  and lane_a.spec.reviewers == luna
                  and runs(lane_b) == default)
            win.manager.set_agent_reviewers(ws.id, lane_b.id, astra)
            win._edit_workspace_reviewers(ws.id)
            two = {sec[0]: sec[5] for sec in asked[-1]}["lane"]
            check("reviewers linked: two unlinked implementers are both "
                  "named",
                  "Agent R" in two and "Agent M" in two
                  and "their own" in two, two)
            answer.append({"lane": astra})
            win._edit_workspace_reviewers(ws.id)
            check("reviewers linked: a new Implementers list goes to every "
                  "implementer, not the integrator",
                  runs(lane_a) == astra and runs(lane_b) == astra
                  and not lane_a.spec.reviewers
                  and not lane_b.spec.reviewers
                  and runs(integ) == luna)
            tip = win._pages[ws.id].reviewers_btn.toolTip()
            check("reviewers linked: the header tip drops them",
                  "own" not in tip, tip)
            win.manager.set_agent_reviewers(ws.id, lane_a.id, luna)
            check("reviewers linked: a card can unlink again after that",
                  runs(lane_a) == luna and runs(lane_b) == astra)
            win.manager.remove_terminal(ws.id, lane_a.id)
            app.processEvents()
            tip = win._pages[ws.id].reviewers_btn.toolTip()
            check("reviewers linked: closing an unlinked agent drops it "
                  "from the header tip", "Agent R" not in tip, tip)
            win.manager.set_integrator(ws.id, "")
            check("reviewers linked: a former integrator follows the "
                  "implementers' list", runs(integ) == astra)
            win.manager.set_integrator(ws.id, integ.id)

            marked = ReviewersDialog(
                "Reviewers: Repo", win.REVIEWERS_INTRO,
                [("lane", "Implementers", None, None, "",
                  "<b>Agent X</b> uses its own")])
            label = marked.overridden["lane"]
            check("reviewers linked: a name with markup stays literal in "
                  "the override line and its tooltip",
                  label.textFormat() == Qt.TextFormat.PlainText
                  and label.text().startswith("<b>Agent X</b>")
                  and "&lt;b&gt;Agent X&lt;/b&gt;" in label.toolTip(),
                  label.toolTip())
            marked.deleteLater()

            # a session from when the integrator's card had its own list
            data = win.manager.to_session_dict()
            wd = next(w for w in data["workspaces"] if w["name"] == "Repo")
            old = next(t for t in wd["terminals"]
                       if t["uid"] == integ.spec.uid)
            old["reviewers"] = pick("gpt-6.2-astra")
            win2 = create_main_window(
                SessionStore(path=tmp / "session2.json"), session=data)
            win2._save_timer.stop()
            try:
                ws2 = next(w for w in win2.manager.workspaces
                           if w.name == "Repo")
                back = win2.manager.integrator(ws2.id)
                check("reviewers linked: an old session's integrator keeps "
                      "its reviewers, now as the workspace's list",
                      ws2.reviewers == {"lane": astra,
                                        "integrator": pick("gpt-6.2-astra")}
                      and back.spec.reviewers == []
                      and runs(back) == pick("gpt-6.2-astra"),
                      ws2.reviewers)
            finally:
                win2.close()
                app.processEvents()
    finally:
        win.close()
        app.processEvents()


def test_reviewers_pick_persist_and_reach_the_runner():
    """The user's reviewers (app/reviewers.py): bad entries are dropped, a
    card's own list wins over its workspace's role list, both survive a
    save and load, and a change rewrites the reviewers file the running
    agent's `aihive-review` reads, with no new prompt needed."""
    from PySide6.QtWidgets import QApplication
    from app import reviewers
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from main import create_main_window

    def lanes_same_or_under(path, folder):
        return os.path.normcase(os.path.abspath(path)).startswith(
            os.path.normcase(os.path.abspath(folder)))

    check("reviewers: junk is dropped, a flag-like model never passes",
          reviewers.clean([{"provider": "grok"}, {"provider": "openai",
                            "model": "-c x"}, "x"]) is None
          and reviewers.resolve(None) == list(reviewers.DEFAULT_REVIEWERS))
    argv = reviewers.argv({"provider": "openai", "model": "gpt-6.2-sol",
                           "effort": "high"}, "codex")
    check("reviewers: the default Codex review is read-only Sol at high",
          "sandbox_mode=read-only" in argv and "review_model=gpt-6.2-sol"
          in argv and "model_reasoning_effort=high" in argv, argv)
    check("reviewers: the runner refuses a base that is not a branch",
          reviewers.main(["--base", "origin/main;rm"]) == 2
          and reviewers.main(["--base", "-x"]) == 2)
    # a file that is set but unreadable once silently ran the default
    # reviewer, which then passed for the review the user picked
    gone = str(Path(tempfile.gettempdir()) / "no-such-reviewers.json")
    old_env = os.environ.get(reviewers.REVIEWERS_ENV)
    os.environ[reviewers.REVIEWERS_ENV] = gone
    try:
        check("reviewers: a set but missing file fails the run, never "
              "substitutes the default",
              reviewers.read_file(gone)[0] == []
              and reviewers.main(["--base", "origin/main"]) == 1)
    finally:
        if old_env is None:
            os.environ.pop(reviewers.REVIEWERS_ENV, None)
        else:
            os.environ[reviewers.REVIEWERS_ENV] = old_env
    check("reviewers: a branch with + or @ is a valid base",
          reviewers._BASE.fullmatch("release/v1+patch") is not None)
    planted = Path(tempfile.mkdtemp(prefix="ai-hive-planted-"))
    (planted / "codex.exe").write_text("x")
    (planted / "codex.cmd").write_text("x")
    here = os.getcwd()
    old_path = os.environ.get("PATH", "")
    os.chdir(planted)
    os.environ["PATH"] = str(planted) + os.pathsep + old_path
    try:
        got = reviewers._program("openai", {})
    finally:
        os.chdir(here)
        os.environ["PATH"] = old_path
    check("reviewers: a CLI in the lane folder never runs under the "
          "pre-approved command", not got
          or not os.path.normcase(got).startswith(
              os.path.normcase(str(planted))), got)
    check("reviewers: a non-ASCII branch is a valid base",
          reviewers._BASE.fullmatch("origin/produção") is not None)
    fake = Path(tempfile.mkdtemp(prefix="ai-hive-fake-cli-")) / "evil.exe"
    fake.write_text("x")
    check("reviewers: a CLI path is used only when it is that provider's "
          "CLI", reviewers._program("openai", {"openai": str(fake)})
          != str(fake))

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-reviewers-"))
    work = _make_repo(tmp)
    store = SessionStore(path=tmp / "session.json")
    win = create_main_window(store)
    win._save_timer.stop()
    ws = win.manager.create_workspace("Repo", str(work))
    claude = [{"provider": "claude", "model": "claude-opus-5-5",
               "effort": "max"}]
    try:
        with _stub_starts():
            uid = "7e7701" + "0" * 26
            lane = _lane_for(work, "Agent R", uid)
            spec = build_spec(AgentKind.CLAUDE, "Agent R", cwd=lane["root"],
                              pty=True)
            spec.uid, spec.lane = uid, lane
            a = win.manager.add_terminal(ws.id, spec, autostart=False)
            app.processEvents()
            path = a.spec.env.get(reviewers.REVIEWERS_ENV, "")
            first = reviewers.read_file(path)[0]
            check("reviewers: a laned agent gets its file, default inside, "
                  "in AI Hive's folder, never the project",
                  path and first == list(reviewers.DEFAULT_REVIEWERS)
                  and not lanes_same_or_under(path, str(work))
                  and reviewers.PROGRAMS_ENV in a.spec.env, path)
            win.manager.set_workspace_reviewers(ws.id, "lane", claude)
            check("reviewers: a workspace change reaches the file at once",
                  reviewers.read_file(path)[0] == claude)
            own = [{"provider": "openai", "model": "gpt-6.2-astra",
                    "effort": "low"}]
            win.manager.set_agent_reviewers(ws.id, a.id, own)
            check("reviewers: a card's own list wins over the workspace's",
                  reviewers.read_file(path)[0] == own
                  and "Reviewers: Codex" in
                  win._integration_info(a)["reviewers"][0])
            data = win.manager.to_session_dict()
            wd = data["workspaces"][-1]
            check("reviewers: both lists are saved",
                  wd["reviewers"] == {"lane": claude}
                  and wd["terminals"][-1]["reviewers"] == own, wd)
            win.manager.set_agent_reviewers(ws.id, a.id, None)
            check("reviewers: clearing a card's list goes back to the "
                  "workspace's", reviewers.read_file(path)[0] == claude)
    finally:
        win.close()
        app.processEvents()
    from app.workspace_manager import WorkspaceManager
    m = WorkspaceManager()
    m.load_session_dict(data)
    back = m._workspaces[-1]
    check("reviewers: a load restores them",
          back.reviewers == {"lane": claude}
          and back.agents[-1].spec.reviewers == own)


def test_shared_lane_core():
    """Two agents sharing one lane are one worktree, never each other's
    overlap peer: the snapshot pairs them with nobody but other lanes, and
    the overlap hook stays silent on a file its lane mate changed while it
    still warns about a file another lane changed."""
    from app import lanes, session_hook

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-lanes-shared-"))
    work = _make_repo(tmp)
    a = _lane_for(work, "Agent A", "aaaaaa" + "0" * 26)
    b = _lane_for(work, "Agent B", "bbbbbb" + "0" * 26)
    ea, ea2, eb = (_entry("A", "Agent A", a), _entry("A2", "Agent A2", a),
                   _entry("B", "Agent B", b))
    check("shared lane: same_lane matches one root, not another",
          lanes.same_lane(a, dict(a)) and not lanes.same_lane(a, b)
          and not lanes.same_lane({}, a))
    check("shared lane: lane_cwd is the lane root for a top-level workspace",
          lanes_same(lanes.lane_cwd(a, str(work)), a["root"]))
    _commit(a["root"], "a.txt", "A's version\n")
    (Path(a["root"]) / "sub" / "b.txt").write_text("A2 draft\n")
    snap = lanes.snapshot_repo(str(work), [ea, ea2, eb])
    check("shared lane: the two agents of one lane are not each other's "
          "overlap", snap.overlaps == {}, snap.overlaps)
    _commit(b["root"], "a.txt", "B's version\n")
    snap = lanes.snapshot_repo(str(work), [ea, ea2, eb])
    peers = {uid: sorted(o.peer_uid for o in snap.overlaps.get(uid, []))
             for uid in ("A", "A2", "B")}
    check("shared lane: both lane mates see the other lane's change, and "
          "only that", peers["A"] == ["B"] and peers["A2"] == ["B"], peers)
    check("shared lane: the other lane hears of the shared lane's change "
          "once", len(peers["B"]) == 1, peers)
    owners = snap.index().get("a.txt", [])
    check("shared lane: lanes.json lists a shared lane's file once",
          sorted(o["uid"] for o in owners) == ["A", "B"], owners)

    # the Stop hook's commit nudge never fires in a shared lane
    sidx = tmp / "stop-lanes.json"
    stop_env = {session_hook.LANE_UID_ENV: "A",
                session_hook.LANE_ROOT_ENV: a["root"],
                session_hook.LANE_REPO_ENV: str(work),
                session_hook.LANES_INDEX_ENV: str(sidx),
                session_hook.LANE_NOTICES_ENV: str(tmp / "n.jsonl"),
                session_hook.LANE_SEEN_ENV: str(tmp / "seen.json")}
    stop = {"hook_event_name": "Stop", "stop_hook_active": False,
            "last_assistant_message": "Done."}
    alone = {"A": {"root": a["root"], "role": ""}}
    session_hook.write_lanes_index(str(sidx), {
        "version": 1, "enabled": True, "ts": time.time(), "lanes": alone})
    check("shared lane stop: a lane of its own is nudged to commit",
          "uncommitted" in session_hook.lane_stop_decision(stop, stop_env))
    session_hook.write_lanes_index(str(sidx), {
        "version": 1, "enabled": True, "ts": time.time(),
        "lanes": {**alone, "A2": {"root": a["root"], "role": ""}}})
    check("shared lane stop: a shared lane is not (it can't tell whose "
          "change is whose)",
          session_hook.lane_stop_decision(stop, stop_env) == "")

    # the overlap hook, as Claude runs it
    repo, root = tmp / "hook-proj", tmp / "hook-proj.lanes" / "a-aaaaaa"
    other_root = tmp / "hook-proj.lanes" / "b-bbbbbb"
    for d in (repo, root, other_root):
        d.mkdir(parents=True)
    index = repo / ".aihive" / "lanes.json"
    env = {session_hook.LANE_UID_ENV: "me",
           session_hook.LANE_ROOT_ENV: str(root),
           session_hook.LANE_REPO_ENV: str(repo),
           session_hook.LANES_INDEX_ENV: str(index),
           session_hook.LANE_NOTICES_ENV: str(repo / ".aihive" / "n.jsonl"),
           session_hook.LANE_SEEN_ENV: str(repo / ".aihive" / "seen.json")}
    session_hook.write_lanes_index(str(index), {
        "version": 1, "enabled": True, "ts": time.time(),
        "lanes": {"me": {"root": str(root)}, "mate": {"root": str(root)},
                  "peer": {"root": str(other_root)}},
        "files": {
            "x.py": [{"uid": "mate", "agent": "Mate", "branch": "hive/a",
                      "state": "dirty"}],
            "y.py": [{"uid": "peer", "agent": "Peer", "branch": "hive/b",
                      "state": "dirty"}]}})

    def edit(name):
        return {"hook_event_name": "PostToolUse", "tool_name": "Edit",
                "cwd": str(root), "tool_input": {"file_path": str(root / name)}}
    rc, out = _run_hook(edit("x.py"), env)
    check("shared lane hook: a file the lane mate changed is silent",
          rc == 0 and out == "", out)
    rc, out = _run_hook(edit("y.py"), env)
    check("shared lane hook: a file another lane changed still warns",
          "Peer" in _context(out), out)
    _drop_lane_folder(a["root"])
    _drop_lane_folder(b["root"])
    shutil.rmtree(tmp, ignore_errors=True)


def test_shared_lane_window():
    """Sharing a lane through the real window, workers stubbed: New Agent's
    Share lane puts a new agent in an existing lane (no new worktree, a
    fresh start in the lane folder), a laneless card's Restart in another
    agent's lane moves it there with a fresh conversation, the integrator's
    lane is never offered and a shared lane can't take the role, Ship lists
    a shared lane once, and only the last agent's close retires it."""
    from PySide6.QtWidgets import QApplication, QDialog
    from app import lanes
    from app.process_worker import AgentKind
    from app.session_store import SessionStore
    from app.widgets.main_window import AddTerminalDialog
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-shared-lane-"))
    work = _make_repo(tmp)
    lanes_dir = tmp / "proj.lanes"
    store = SessionStore(path=tmp / "session.json")
    win = create_main_window(store)
    win._save_timer.stop()
    ws = win.manager.create_workspace("Repo", str(work))
    win.manager.set_active(ws.id)
    win.manager.set_workspace_lanes(ws.id, True)
    seen = {}

    def run_dialog(setup=None):
        orig = AddTerminalDialog.exec

        def fake_exec(dlg):
            resume_list_loaded(dlg)
            if setup is not None:
                setup(dlg)
            return QDialog.DialogCode.Accepted
        AddTerminalDialog.exec = fake_exec
        try:
            before = list(ws.agents)
            win._on_add_terminal_clicked(ws.id)
        finally:
            AddTerminalDialog.exec = orig
        app.processEvents()
        return [a for a in ws.agents if a not in before]

    with _stub_starts() as starts:
        run_dialog(lambda d: seen.update(none=d.join_combo))
        check("shared lane: no Share lane row before any lane exists",
              seen["none"] is None)
        first = ws.agents[-1]
        win.lane_ops.drain(60)
        app.processEvents()
        lane = dict(first.spec.lane)
        check("shared lane: the first agent got its own lane",
              bool(lane) and os.path.isdir(lane["root"]))

        def pick(d):
            jc = d.join_combo
            seen["labels"] = [jc.itemText(i) for i in range(jc.count())]
            jc.setCurrentIndex(1)
            seen["wants"] = d.wants_lane()
            seen["check_on"] = d.lane_check.isEnabled()
            seen["join"] = d.join_lane()
        starts.calls.clear()
        mate = run_dialog(pick)[0]
        check("shared lane: Share lane offers No and the existing lane by "
              "agent and branch",
              seen["labels"][0] == "No" and len(seen["labels"]) == 2
              and first.spec.name in seen["labels"][1]
              and lane["branch"] in seen["labels"][1], seen["labels"])
        check("shared lane: picking it turns Own lane off",
              seen["wants"] is False and seen["check_on"] is False
              and lanes.same_lane(seen["join"], lane), seen)
        check("shared lane: the new agent records the same lane",
              lanes.same_lane(mate.spec.lane, lane)
              and lanes_same(mate.spec.cwd, lane["root"]))
        check("shared lane: no second worktree was made",
              len(list(lanes_dir.iterdir())) == 1,
              list(lanes_dir.iterdir()))
        check("shared lane: it starts at once, in the lane folder",
              starts.cwds(mate.spec.name) == [mate.spec.cwd], starts.calls)
        check("shared lane: LANE-JOIN is audited",
              f"LANE-JOIN agent={mate.spec.name!r}" in _log(store))
        check("shared lane: Ctrl+Shift+T after a share repeats a lane of "
              "its own, never none",
              win._last_agent_setup.get("lane") is True,
              win._last_agent_setup)
        check("shared lane: its prompt says how to share a lane",
              "share this worktree" in mate.spec.system_prompt)
        check("shared lane: a shared lane can't take the integrator role",
              "share this one" in win.manager.can_integrate(first))

        # a terminal kind turns Share lane off
        def shell(d):
            d.kind_combo.setCurrentIndex(
                d.kind_combo.findData(AgentKind.POWERSHELL))
            d.join_combo.setCurrentIndex(1)
            seen["shell"] = (d.join_combo.isEnabled(), d.join_lane())
        shell_agent = run_dialog(shell)[0]
        check("shared lane: Share lane is off for a non-AI agent",
              seen["shell"] == (False, None) and not shell_agent.spec.lane,
              seen["shell"])
        win._close_agent(ws.id, shell_agent.id)

        # Muse's rules are its lane's AGENTS.md: it never shares one
        def muse(d):
            d.kind_combo.setCurrentIndex(
                d.kind_combo.findData(AgentKind.MUSE))
            d.join_combo.setCurrentIndex(1)
            seen["muse"] = (d.join_combo.isEnabled(), d.join_lane(),
                            d.join_combo.toolTip())
            if d.lane_check is not None:
                d.lane_check.setChecked(False)
        for extra in run_dialog(muse):
            win._close_agent(ws.id, extra.id)
        check("shared lane: Share lane is off for a Muse agent, and says why",
              seen["muse"][:2] == (False, None)
              and "AGENTS.md" in seen["muse"][2], seen["muse"])

        # Ship lists a lane once, whoever of its agents flagged it
        for a in (first, mate):
            a.lane_view = lanes.LaneView(uid=a.spec.uid, branch=lane["branch"],
                                         root=lane["root"], done="f" * 40)
        found = win._finished_lanes(ws, None)
        check("shared lane: Ship finished lanes lists a shared lane once",
              len(found) == 1, found)
        for a in (first, mate):
            a.lane_view = None

        # --- Restart in another agent's lane from a laneless card ----------
        loner = run_dialog(lambda d: d.lane_check.setChecked(False))[0]
        check("shared lane: a laneless agent", not loner.spec.lane)
        offer = win._integration_info(loner).get("join")
        check("shared lane: its card offers Restart in another agent's lane",
              offer is not None and offer[1] is True
              and offer[0].startswith("Restart in another agent's lane"),
              offer)
        card = win._pages[ws.id].card_for(loner.id)
        card.header_tools._set_open(True)
        shown = [b.toolTip().split("\n")[0] for b in card.header_tools._buttons
                 if not b.isHidden()]
        card.header_tools._set_open(False)
        check("shared lane: ...as a button in the card's tray",
              any(t.startswith("Restart in another agent's lane")
                  for t in shown), shown)
        loner.spec.session_id = "dddddddd-4444-4444-8444-dddddddddddd"
        win._pick_join_lane = lambda _ws, _a: dict(lane)
        win._confirm_join = lambda _a, _l: True
        # the lane stops being shareable while the agent stops: it stays,
        # and goes on with its own conversation
        real_joinable, asked = win._joinable_lanes, []

        def gone_later(w):
            asked.append(1)
            # the tray offer and the move's own check see it, the move
            # after the stop does not
            return real_joinable(w) if len(asked) <= 2 else []
        win._joinable_lanes = gone_later
        starts.calls.clear()
        win._on_lane_action(ws.id, loner.id, "join")
        app.processEvents()
        del win._joinable_lanes
        args = starts.calls[0][2] if starts.calls else []
        check("shared lane: a move whose lane went away meanwhile leaves the "
              "agent where it was, resuming its own conversation",
              not loner.spec.lane and "--resume" in args
              and "dddddddd-4444-4444-8444-dddddddddddd" in args,
              starts.calls)
        loner.spec.session_id = "dddddddd-4444-4444-8444-dddddddddddd"
        starts.calls.clear()
        win._on_lane_action(ws.id, loner.id, "join")
        app.processEvents()
        check("shared lane: Restart in another agent's lane records that "
              "lane", lanes.same_lane(loner.spec.lane, lane)
              and lanes_same(loner.spec.cwd, lane["root"]))
        args = starts.calls[0][2] if starts.calls else []
        check("shared lane: ...and starts fresh there, never a resume",
              starts.cwds(loner.spec.name) == [loner.spec.cwd]
              and "--resume" not in args
              and loner.spec.session_id != "dddddddd-4444-4444-8444-"
                                           "dddddddddddd", starts.calls)
        check("shared lane: ...audited as a shared adopt",
              "shared=1" in _log(store))
        check("shared lane: a laned card no longer offers it",
              "join" not in win._integration_info(loner))

        # the integrator's lane is never offered
        integ = run_dialog()[0]
        win.lane_ops.drain(60)
        app.processEvents()
        check("shared lane: the integrator candidate has its own lane",
              bool(integ.spec.lane)
              and win.manager.set_integrator(ws.id, integ.id))
        roots = [l["root"] for _t, l in win._joinable_lanes(ws)]
        check("shared lane: the integrator's lane is not shareable",
              not any(lanes_same(r, integ.spec.lane["root"]) for r in roots)
              and any(lanes_same(r, lane["root"]) for r in roots), roots)

        # --- only the last agent's close retires the lane -------------------
        win._lane_retire_args = (lambda a, real=win._lane_retire_args:
                                 (real(a)[0], [4242] if a is first else [],
                                  a.spec.name))
        win._close_agent(ws.id, first.id)
        win.lane_ops.drain(60)
        check("shared lane: closing one of its agents keeps the lane",
              os.path.isdir(lane["root"])
              and "reason=shared" in _log(store))
        key = os.path.normcase(os.path.normpath(lane["root"]))
        check("shared lane: ...and keeps its processes for the last retire "
              "to wait for",
              [p for p, _t in win._lane_left_pids.get(key, [])] == [4242],
              win._lane_left_pids)
        win._close_agent(ws.id, mate.id)
        win.lane_ops.drain(60)
        check("shared lane: ...and the next",
              os.path.isdir(lane["root"]))
        waited = []
        real_retire = lanes.retire_lane

        def spy_retire(ln, pids=(), wait_s=None):
            waited.append(list(pids))
            return real_retire(ln, (), wait_s)
        lanes.retire_lane = spy_retire
        try:
            win._close_agent(ws.id, loner.id)
            win.lane_ops.drain(60)
        finally:
            lanes.retire_lane = real_retire
        app.processEvents()
        check("shared lane: the last retire waits for the earlier agents' "
              "processes too", waited == [[4242]] and key
              not in win._lane_left_pids, waited)
        check("shared lane: the last agent's close retires it",
              not os.path.exists(lane["root"])
              and f"LANE-REMOVE agent={loner.spec.name!r}" in _log(store),
              _log(store)[-600:])
        for a in list(ws.agents):
            win._close_agent(ws.id, a.id)
        win.lane_ops.drain(60)
    for box in list(win._lane_boxes):
        box.close()
    win._save_timer.stop()
    win.close()
    win.deleteLater()
    app.processEvents()
    check("shared lane: the real .venv survived",
          (work / ".venv" / "marker.txt").read_text() == "real venv")
    shutil.rmtree(tmp, ignore_errors=True)


def test_lane_diff_reads_what_the_lane_adds():
    """View changes reads `<base>...HEAD` (what the review read and what
    would ship), so a base change the agent merged into its lane is left
    out. Then the uncommitted diff, the untracked files by name, renames
    and binary files counted, and a diff past the cap cut at a file
    boundary."""
    from app import diff_model, lanes
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-lane-diff-"))
    work = _make_repo(tmp)
    lane = _lane_for(work, "Differ", "d1ff00" + "0" * 26)
    root = lane["root"]
    try:
        d = lanes.lane_diff(lane)
        check("lane-diff: a fresh lane is empty", d.empty and not d.truncated)
        _commit(root, "a.txt", "a\nmore\n", "lane change")
        _commit(root, "new.txt", "one\ntwo\n", "lane add")
        _git(root, "mv", "sub/b.txt", "sub/c.txt")
        _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit",
             "-q", "-m", "rename")
        Path(root, "img.bin").write_bytes(b"\0\1\2\3" * 10)
        _git(root, "add", "img.bin")
        _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit",
             "-q", "-m", "binary")
        # the base moves on and the lane merges it in, as a lane agent does
        _commit(work, "base.txt", "from main\n", "base change")
        _git(work, "push", "-q", "origin", "main")
        _git(root, "fetch", "-q", "origin")
        _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "merge",
             "-q", "--no-edit", "origin/main")
        Path(root, "a.txt").write_text("a\nmore\nuncommitted\n")
        Path(root, "loose.txt").write_text("untracked\n")
        d = lanes.lane_diff(lane)
        by = {f.path: f for f in d.committed}
        check("lane-diff: the lane's commits, not the merged base change",
              set(by) == {"a.txt", "new.txt", "sub/c.txt", "img.bin"}, by)
        check("lane-diff: line counts",
              (by["a.txt"].added, by["a.txt"].removed) == (1, 0)
              and (by["new.txt"].added, by["new.txt"].removed) == (2, 0))
        check("lane-diff: a rename keeps its old name",
              by["sub/c.txt"].old_path == "sub/b.txt", by["sub/c.txt"])
        check("lane-diff: a binary file has no line counts",
              by["img.bin"].added is None)
        check("lane-diff: the committed text is a unified diff",
              "+more" in d.committed_text
              and "base.txt" not in d.committed_text
              and d.committed_text.count("\ndiff --git ") == 3)
        check("lane-diff: uncommitted against HEAD",
              [f.path for f in d.uncommitted] == ["a.txt"]
              and "+uncommitted" in d.uncommitted_text
              and "+more" not in d.uncommitted_text)
        check("lane-diff: untracked files by name",
              d.untracked == ["loose.txt"], d.untracked)
        check("lane-diff: each file carries its own patch",
              all(f.patch.startswith("diff --git ")
                  and f.path in f.patch.split("\n")[0]
                  for f in d.committed + d.uncommitted)
              and "".join(f.patch for f in d.committed) == d.committed_text)
        check("lane-diff: an untracked file reads as a new file",
              [f.path for f in d.new_files] == ["loose.txt"]
              and d.new_files[0].added == 1
              and "+untracked" in d.new_files[0].patch,
              d.new_files)
        check("lane-diff: base_ref is the review's base",
              d.base_ref == "origin/main", d.base_ref)
        check("lane-diff: the patch keeps its final newline",
              d.committed_text.endswith("\n")
              and d.uncommitted_text.endswith("\n"))
        gone = lanes.lane_diff(dict(lane, base="no-such-branch"))
        check("lane-diff: a base that is gone says so, never empty",
              gone.base_missing and not gone.committed
              and [f.path for f in gone.uncommitted] == ["a.txt"])
        cap = lanes.DIFF_MAX_CHARS
        lanes.DIFF_MAX_CHARS = d.committed_text.index("\ndiff --git ") + 5
        try:
            small = lanes.lane_diff(lane)
        finally:
            lanes.DIFF_MAX_CHARS = cap
        check("lane-diff: past the cap, cut at a file boundary",
              small.truncated and small.committed_text.startswith("diff --git ")
              and small.committed_text.count("diff --git ") == 1
              and len(small.committed) == 4 and small.uncommitted_text == "",
              small.committed_text[-200:])
        check("lane-diff: a file past the cap has no patch, the rest do",
              [bool(f.patch) for f in small.committed]
              == [True, False, False, False])
        # the runner strips the output, and with it a hunk's blank last
        # context lines: a copied patch must still be one git applies
        _commit(root, "blank.txt", "one\ntwo\n\n\n", "blank tail")
        Path(root, "blank.txt").write_text("ONE\ntwo\n\n\n")
        d = lanes.lane_diff(lane)
        _git(root, "checkout", "-q", "--", "blank.txt")
        patch = tmp / "copied.patch"
        patch.write_bytes(d.uncommitted_text.encode("utf-8"))
        r = subprocess.run(["git", "apply", "--check", str(patch)], cwd=root,
                           capture_output=True, text=True)
        check("lane-diff: a patch ending in blank lines still applies",
              r.returncode == 0, r.stderr)
        # a carriage return inside a line is part of it, not a line break
        _git(root, "config", "core.autocrlf", "false")
        Path(root, "cr.txt").write_bytes(b"a\rb\rc\nlast\n")
        _git(root, "add", "cr.txt")
        _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit",
             "-q", "-m", "cr")
        Path(root, "cr.txt").write_bytes(b"a\rB\rc\nlast\n")
        d = lanes.lane_diff(lane)
        got = [(x.kind, x.raw) for x in diff_model.parse_patch(
            next(f.patch for f in d.uncommitted if f.path == "cr.txt")
            ).hunks[0].lines]
        check("lane-diff: a change behind a carriage return is shown",
              got == [("-", "a\rb\rc"), ("+", "a\rB\rc"), (" ", "last")], got)
    finally:
        _drop_lane_folder(root)
        shutil.rmtree(tmp, ignore_errors=True)


def test_diff_model_parses_a_patch():
    """The viewer's parser: line numbers, paired lines, the words that
    changed, a removed line that looks like a header, a tail the git runner
    stripped, and the raw text behind a selection."""
    from app import code_lexer, diff_model
    patch = ("diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n"
             "@@ -3,5 +3,5 @@ def f():\n keep\n--- old header\n"
             "-\tvalue = 1\n+++ new header\n+\tvalue = 22\n last\n")
    d = diff_model.parse_patch(patch)
    h = d.hunks[0]
    check("diff-model: numbers and kinds",
          [(x.kind, x.old, x.new) for x in h.lines] == [
              (" ", 3, 3), ("-", 4, None), ("-", 5, None), ("+", None, 4),
              ("+", None, 5), (" ", 6, 6), (" ", 7, 7)],
          [(x.kind, x.old, x.new, x.raw) for x in h.lines])
    check("diff-model: a removed line that starts with dashes is a line",
          h.lines[1].raw == "-- old header")
    check("diff-model: changed words only",
          [h.lines[4].text[a:b] for a, b in h.words(4)] == ["22"]
          and [h.lines[2].text[a:b] for a, b in h.words(2)] == ["1"])
    check("diff-model: side by side rows",
          h.split_rows() == [(0, 0), (1, 3), (2, 4), (5, 5), (6, 6)],
          h.split_rows())
    check("diff-model: a copy has the tab back",
          diff_model.raw_slice(h.lines[4].raw, 0, None) == "\tvalue = 22"
          and diff_model.raw_slice(h.lines[4].raw, 4, 9) == "value")
    long = diff_model.shown_text("x" * 900_000)
    check("diff-model: a huge line is cut for display",
          len(long) < 2100 and "more characters" in long)
    raw = "\t" + "x" * 5000 + "end"
    shown = len(diff_model.shown_text(raw))
    check("diff-model: a huge line selected to its end is copied whole",
          diff_model.raw_slice(raw, 0, shown) == raw
          and diff_model.raw_slice(raw[1:], 5, shown) == raw[6:]
          and diff_model.raw_slice(raw, 4, 9) == "xxxxx")
    for head, note in (("Binary files a/x and b/x differ", "Binary"),
                       ("similarity index 100%", "renamed")):
        got = diff_model.parse_patch(
            f"diff --git a/x b/y\n{head}\n", "x" if "sim" in head else "")
        check(f"diff-model: no lines, a note ({note})",
              not got.hunks and note in got.note, got.note)
    py, html = code_lexer.language("a.py"), code_lexer.language("i.html")
    check("diff-model: a hunk that starts inside a docstring",
          py.start_state(["prose", 'ends."""', "x = 1"]) == 0
          and py.start_state(['x = """', "prose"]) is None)
    check("diff-model: a hunk that starts inside a script",
          html.start_state(["go();", "</script>"]) == ("script", None)
          and html.start_state(["<p>a</p>", "<b>b</b>"]) is None)


def test_diff_canvas():
    """The painted diff: only the monospace grid decides where text is, one
    huge file never hides the others, a selection copies the code without
    signs, find goes to a match in a collapsed file, and a header stays on
    top of its lines."""
    from PySide6.QtCore import QPoint
    from PySide6.QtGui import QFontInfo
    from PySide6.QtWidgets import QApplication
    from app import lanes, ui_theme
    from app.widgets import diff_view
    app = QApplication.instance() or QApplication([])

    def new(path, lines):
        return lanes.DiffFile(path, len(lines), 0, patch=(
            f"diff --git a/{path} b/{path}\nnew file mode 100644\n"
            f"--- /dev/null\n+++ b/{path}\n@@ -0,0 +1,{len(lines)} @@\n"
            + "".join(f"+{x}\n" for x in lines)))
    wide = "\u65e5\u672c\u8a9e \u26a0\ufe0f end"
    d = lanes.LaneDiff(base="main", base_ref="origin/main", head="a" * 40)
    d.committed = [
        new("src/a.py", ["def f():", "\treturn 1", wide, "w " * 400]
            + [f"line {i}" for i in range(200)]),
        new("data.js", ["x" * (diff_view.AUTO_LOAD_CHARS + 10)]),
        new("src/z.py", ["needle = 1"])]
    d.committed_text = "".join(f.patch for f in d.committed)
    seen = {}
    old_sheet = app.styleSheet()
    app.setStyleSheet(ui_theme.build_qss("Segoe UI"))
    win = diff_view.DiffWindow("T", viewed=seen)
    try:
        win.show()
        win.set_diff(d)
        app.processEvents()
        v = win.view
        a, big, z = v.sections
        check("diff-view: code is in a fixed-width font under the app's "
              "stylesheet", QFontInfo(v.code_font).fixedPitch())
        check("diff-view: a huge file waits, the ones after it show",
              big.diff is None and "Click to show" in big.note
              and z.diff is not None)
        check("diff-view: a long line wraps inside its card",
              a.tops[5] - a.tops[4] > 3 * v.lh)
        v.load(1)
        check("diff-view: a click loads the huge file",
              big.diff is not None and not big.note)
        for split in (False, True):
            v.set_split(split)
            v.jump(0)
            side = v._columns(a)[1]
            y = HEAD = diff_view.HEAD_H
            y += a.tops[1] + v.lh // 2
            v.anchor = v._hit(QPoint(int(side[1]), y))
            v.caret = v._hit(QPoint(int(side[1] + 6 * v.cw),
                                    y + 2 * v.lh), 1)
            check(f"diff-view: a selection copies the code (split={split})",
                  v.selected_text() == "def f():\n\treturn 1\n"
                  + wide[:3], repr(v.selected_text()))
            v.verticalScrollBar().setValue(a.top + 900)
            check(f"diff-view: the header stays on top (split={split})",
                  v._head_y(0, v.verticalScrollBar().value()) == 0
                  and v._target(QPoint(200, HEAD // 2)) == ("head", 0))
            check(f"diff-view: it paints (split={split})",
                  not v.viewport().grab().isNull())
        v.set_viewed(2, True)
        check("diff-view: Viewed collapses and is counted",
              z.collapsed and "1 / 3" in win.progress.text() and len(seen) == 1)
        win.find_edit.setText("NEEDLE")
        win._find()
        check("diff-view: find opens the file it finds",
              win.find_count.text() == "1 of 1" and not z.collapsed,
              win.find_count.text())
        win.find_edit.setText("")
        d.committed[2] = new("src/z.py", ["needle = 2"])
        win.set_loading()
        win.set_diff(d)
        check("diff-view: a file that changed is not Viewed any more",
              not v.sections[2].viewed)
        whole = win.summary.text()
        d.truncated = True
        win.set_diff(d)
        check("diff-view: a diff cut at the cap says so",
              "too large" not in whole and "too large" in win.summary.text(),
              win.summary.text())
        win.filter_edit.setText("src z")
        check("diff-view: the filter keeps matching files",
              [i.isHidden() for i in win.files.items] == [True, True, False])
    finally:
        win.close()
        win.deleteLater()
        app.setStyleSheet(old_sheet)
        app.processEvents()


def test_view_changes_from_lane_chip():
    """The lane chip's View changes opens one window per agent, filled by
    the diff read on the lane queue; a file click scrolls to its diff, and
    a second click reuses the window."""
    from PySide6.QtWidgets import QApplication
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from app.widgets.diff_view import DiffWindow
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-view-changes-"))
    work = _make_repo(tmp)
    win = create_main_window(SessionStore(path=tmp / "session.json"))
    win._save_timer.stop()
    ws = win.manager.create_workspace("Repo", str(work))
    lane = _lane_for(work, "Viewer", "f1e100" + "0" * 26)
    # an emoji before the second file's header: Qt counts it as two
    Path(lane["root"], "a.txt").write_text(
        "a\n" + "\U0001F7E2 x\n" * 300, encoding="utf-8")
    _git(lane["root"], "add", "-A")
    _git(lane["root"], "commit", "-q", "-m", "long change")
    _commit(lane["root"], "z.txt", "zed\n", "second file")
    with _stub_starts():
        spec = build_spec(AgentKind.CLAUDE, "Viewer", cwd=lane["root"],
                          pty=True)
        spec.uid = "f1e100" + "0" * 26
        spec.lane = lane
        agent = win.manager.add_terminal(ws.id, spec, autostart=False)
        app.processEvents()
        menu = win._pages[ws.id].card_for(agent.id)._lane_menu()
        act = next((a for a in menu.actions()
                    if a.text().startswith("View changes")), None)
        check("view-changes: the lane chip offers it", act is not None)
        act.trigger()
        dw = win._diff_windows.get(agent.spec.uid)
        check("view-changes: a window opens at once",
              isinstance(dw, DiffWindow) and dw.isVisible()
              and "Reading" in dw.summary.text())
        win.lane_ops.drain(60)
        view = dw.view
        check("view-changes: the files listed in the tree",
              [i.text(0) for i in dw.files.items] == ["a.txt", "z.txt"])
        check("view-changes: the totals beside the summary",
              "+301" in dw.progress.text() and "0 / 2" in dw.progress.text(),
              dw.progress.text())
        check("view-changes: the summary counts them",
              "2 files committed since origin/main" in dw.summary.text(),
              dw.summary.text())
        bar = view.verticalScrollBar()
        dw.files.setCurrentItem(dw.files.items[1])
        check("view-changes: a file click scrolls to its diff",
              0 < bar.value() == min(view.sections[1].top, bar.maximum()))
        dw.mode._pick(True)
        check("view-changes: the layout is a saved preference",
              view.split and win._session_payload()["ui"]["diff_split"])
        view.set_viewed(0, True)
        check("view-changes: Copy diff copies a patch git can apply",
              dw._text.endswith("\n") and dw.copy_btn.isEnabled())
        act.trigger()
        check("view-changes: a second click reuses the window",
              win._diff_windows.get(agent.spec.uid) is dw)
        stale = dw.read_token - 1
        win._on_lane_diff(agent.spec.uid, stale, None, RuntimeError("old"))
        check("view-changes: an older read never fills the window",
              "Reading" in dw.summary.text(), dw.summary.text())
        win.lane_ops.drain(60)
        check("view-changes: a file ticked Viewed stays so on a new read",
              [(s.viewed, s.collapsed) for s in view.sections]
              == [(True, True), (False, False)])
        dw.close()
        app.processEvents()
        from PySide6.QtCore import QCoreApplication, QEvent
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        check("view-changes: a closed window is forgotten",
              agent.spec.uid not in win._diff_windows)
        for a in list(ws.agents):
            win._close_agent(ws.id, a.id)
        win.lane_ops.drain(60)
    win.close()
    app.processEvents()
    if os.path.isdir(lane["root"]):
        _drop_lane_folder(lane["root"])
    shutil.rmtree(tmp, ignore_errors=True)


def _team_providers(found, codex=()):
    """Patch what the team panel asks of the machine: which CLIs are there,
    and no CLI run for its model list."""
    from unittest.mock import patch
    from app import providers
    stack = patch.multiple(
        providers, detected=lambda key: key in found,
        fetch_codex_models=lambda home: codex,
        fetch_gemini_models=lambda: ())
    return stack


def _pick(combo, value):
    combo.setCurrentIndex(combo.findData(value))
    combo.activated.emit(combo.currentIndex())


@outside_git()
def test_new_workspace_team_panel():
    """New Workspace with Lanes ticked: the panel picks an integrator, a
    count per installed CLI with model and effort, and who reviews them,
    one list for all or one each. Setting a workspace with lanes up meant
    a New Agent dialog per agent and a Reviewers dialog per card."""
    from PySide6.QtWidgets import QApplication, QPushButton
    from app import lane_team
    from app.widgets import main_window as mw

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-team-"))
    repo = tmp / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "sub").mkdir()
    dialogs = []

    def open_dialog(folder=repo, **kw):
        dialogs.append(mw.NewWorkspaceDialog(str(folder), **kw))
        return dialogs[-1]

    try:
        with _team_providers(("claude", "openai", "gemini", "muse")):
            dlg = open_dialog()
            check("team: no panel and no default box while Lanes is off",
                  dlg.team_panel is None and dlg.default_check.isHidden()
                  and dlg.result_data()["team"] == {})
            dlg.lanes_check.click()
            panel = dlg.team_panel
            check("team: ticking Lanes shows it, a row per installed CLI, "
                  "with no agents yet",
                  not panel.isHidden() and not dlg.default_check.isHidden()
                  and [r.provider for r in panel.rows]
                  == ["claude", "openai", "gemini", "muse"]
                  and lane_team.agent_count(dlg.team()) == 0)
            claude, codex, gemini, muse = panel.rows
            check("team: Claude starts on New Agent's own pick",
                  (claude.value()["model"], claude.value()["effort"])
                  == ("opus", "high"), claude.value())
            check("team: Codex has an effort, Gemini's is in its models",
                  codex.effort.findData("xhigh") >= 0
                  and not gemini.effort.isEnabled())
            check("team: the integrator's setup hides until it is ticked",
                  panel._integrator_body.isHidden())
            panel.integrator_check.click()
            claude.plus.click()
            claude.plus.click()
            codex.plus.click()
            _pick(codex.effort, "high")
            check("team: the summary counts the integrator too",
                  "Opens 4 agents" in panel.summary.text(),
                  panel.summary.text())
            check("team: one reviewer list for all is the start",
                  not panel._shared_body.isHidden()
                  and codex.reviews.isHidden())
            panel.own_radio.click()
            check("team: separate reviewers show under each row that opens "
                  "an agent", panel._shared_body.isHidden()
                  and not codex.reviews.isHidden()
                  and not claude.reviews.isHidden()
                  and gemini.reviews.isHidden())
            rows = dlg.team()["rows"]
            check("team: a Codex row starts with a Claude reviewer, a Claude "
                  "row with the default Codex one",
                  [r["provider"] for r in rows[1]["reviewers"]] == ["claude"]
                  and [r["provider"] for r in rows[0]["reviewers"]]
                  == ["openai"], rows)
            extra = panel.add_setup("claude")
            _pick(extra.model, "sonnet")
            check("team: a second setup of the same CLI sits under the first",
                  panel.rows[1] is extra
                  and [r["model"] for r in dlg.team()["rows"][:2]]
                  == ["opus", "sonnet"])
            for _ in range(20):
                claude.plus.click()
            check("team: the counts stop at the workspace's agent limit",
                  lane_team.agent_count(dlg.team())
                  == mw.MAX_AGENTS_PER_WORKSPACE
                  and not codex.plus.isEnabled(),
                  lane_team.agent_count(dlg.team()))
            check("team: no button in the panel takes Enter from Create",
                  not any(b.autoDefault() for b in
                          panel.findChildren(QPushButton)))
            dlg.lanes_check.click()
            check("team: unticking Lanes drops the team",
                  dlg.result_data()["team"] == {} and panel.isHidden())
            dlg.lanes_check.click()
            check("team: ...and ticking it again brings the picks back",
                  lane_team.agent_count(dlg.team())
                  == mw.MAX_AGENTS_PER_WORKSPACE)

            # --- the default -------------------------------------------
            check("team default: unticked saves nothing",
                  dlg.default_setup() is None)
            dlg.default_check.setChecked(True)
            saved = dlg.default_setup()
            again = open_dialog(default=saved)
            check("team default: the next dialog opens with Lanes ticked and "
                  "the same team", again.lanes_check.isChecked()
                  and again.team() == saved
                  and not again.default_check.isChecked(), again.team())
            again.lanes_check.click()
            again.default_check.setChecked(True)
            check("team default: saved with Lanes unticked it clears the "
                  "default", not again.default_check.isHidden()
                  and again.default_setup() == {})
            nested = open_dialog(repo / "sub", default=saved)
            check("team default: a folder inside a larger repository starts "
                  "unticked, its lanes copy the whole repository",
                  nested.lanes_check.isEnabled()
                  and not nested.lanes_check.isChecked()
                  and nested.team() == {})
            nested.lanes_check.click()
            check("team: ...ticked by hand it says so",
                  "whole repository" in nested.team_panel.note.text(),
                  nested.team_panel.note.text())
            check("team default: ...and opens no agents until some are "
                  "picked there", lane_team.agent_count(nested.team()) == 0)
            nested.folder_edit.setText(str(repo))
            check("team default: ...back at the repository's top folder the "
                  "team returns", nested.team() == saved, nested.team())
            nested.folder_edit.setText(str(repo / "sub"))
            nested._settle_lanes()
            nested.team_panel.rows[0].plus.click()
            nested.folder_edit.setText(str(repo))
            nested._settle_lanes()
            nested.folder_edit.setText(str(repo / "sub"))
            check("team: ...but agents picked there by hand stay",
                  lane_team.agent_count(nested.team()) == 1, nested.team())
            row = next(r for r in nested.team_panel.rows
                       if r.provider == "muse")
            check("team: ...and Muse, which can't have a lane there, is off",
                  row.blocked and not row.plus.isEnabled())
            forced = open_dialog(lanes_forced=True, default=saved)
            check("team: under Lanes in every workspace the panel is there "
                  "too", forced.result_data()["lanes"] is False
                  and forced.result_data()["team"] == saved)
            forced.folder_edit.setText(str(repo / "sub"))
            check("team default: ...and in a nested folder it opens no "
                  "agents on its own, though Lanes is locked on",
                  forced.result_data()["lanes"] is False
                  and forced.lanes_check.isChecked()
                  and lane_team.agent_count(forced.team()) == 0,
                  forced.team())

        # a saved model waits for the CLI's answer, never silently swapped
        gone = {**saved, "rows": [{"provider": "openai", "model": "gpt-gone",
                                   "effort": "low", "count": 1,
                                   "reviewers": []}]}
        with _team_providers(("claude", "openai")):
            dlg = open_dialog(default=gone)
            pump(200)
            check("team default: with no answer from Codex a saved model "
                  "stays picked",
                  dlg.team()["rows"][1]["model"] == "gpt-gone",
                  dlg.team()["rows"])
        with _team_providers(("claude", "openai"),
                             (("Default", ""), ("Luna", "gpt-6-luna"))):
            dlg = open_dialog(default=gone)
            deadline = time.monotonic() + 10
            while (dlg.team_panel._pending
                   and time.monotonic() < deadline):
                pump(20)
            check("team default: a model the login turns out to lack falls "
                  "back to the start pick",
                  dlg.team()["rows"][1]["model"] == "",
                  dlg.team()["rows"])
        with _team_providers(("openai",)):
            dlg = open_dialog(default=saved)
            check("team: without Claude Code there is no integrator",
                  not dlg.team_panel.integrator_check.isEnabled()
                  and dlg.team()["integrator"] is False)
    finally:
        for d in dialogs:
            d.deleteLater()
        shutil.rmtree(tmp, ignore_errors=True)

    check("team: a broken saved default is dropped",
          all(lane_team.clean_team(bad) == {} for bad in
              (None, [], {}, {"rows": 3}))
          and lane_team.clean_team({"rows": [
              {"provider": "nope", "count": 2}, 7,
              {"provider": "claude", "count": True, "model": 3}]})["rows"]
          == [{"provider": "claude", "model": "", "effort": "", "count": 0,
               "reviewers": []}])


def test_new_workspace_team_starts():
    """OK opens the team: the integrator first, with its role before it
    launches, then the implementers, each in its own lane with the model,
    effort and reviewers picked. The default is saved in the session."""
    from PySide6.QtWidgets import QApplication, QDialog
    from app import lane_team, reviewers
    from app.session_store import SessionStore
    from app.widgets.main_window import NewWorkspaceDialog
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-team-win-"))
    work = _make_repo(tmp)
    win = create_main_window(SessionStore(path=tmp / "session.json"))
    win._save_timer.stop()
    seen = []
    opus = [{"provider": "claude", "model": "claude-opus-5-6",
             "effort": "xhigh"}]

    def create(setup):
        orig = NewWorkspaceDialog.exec

        def fake_exec(d):
            seen.append(d)
            d.folder_edit.setText(str(work))
            d._settle_lanes()
            setup(d)
            return QDialog.DialogCode.Accepted
        NewWorkspaceDialog.exec = fake_exec
        try:
            before = {w.id for w in win.manager.workspaces}
            win._on_add_workspace_clicked()
        finally:
            NewWorkspaceDialog.exec = orig
        return [w for w in win.manager.workspaces if w.id not in before][0]

    def four(d):
        d.lanes_check.click()
        panel = d.team_panel
        panel.integrator_check.click()
        _pick(panel.integrator_row.model, "sonnet")
        _pick(panel.integrator_row.effort, "max")
        panel.integrator_reviewers.set_value(opus)
        claude, codex = panel.rows
        claude.plus.click()
        claude.plus.click()
        codex.plus.click()
        _pick(codex.effort, "high")
        panel.own_radio.click()
        codex.editor.set_value(opus)
        d.default_check.setChecked(True)

    try:
        with _team_providers(("claude", "openai")), _stub_starts() as starts:
            ws = create(four)
            check("team start: the integrator and three implementers, in "
                  "order", [(a.spec.provider, a.spec.model, a.spec.effort)
                            for a in ws.agents]
                  == [("claude", "sonnet", "max"), ("claude", "opus", "high"),
                      ("claude", "opus", "high"), ("openai", "", "high")],
                  [(a.spec.name, a.spec.model) for a in ws.agents])
            check("team start: nobody starts before their lane exists",
                  starts.calls == [])
            win.lane_ops.drain(60)
            roots = {a.spec.lane.get("root") for a in ws.agents}
            check("team start: each has its own lane and starts in it once",
                  len(roots) == 4 and all(roots)
                  and all(starts.cwds(a.spec.name) == [a.spec.lane["root"]]
                          for a in ws.agents), starts.calls)
            boss, one, two, codex = ws.agents
            check("team start: the first one is the integrator, and its "
                  "first launch already knows",
                  win.manager.integrator(ws.id) is boss
                  and any("integrator" in str(arg).lower()
                          for c in starts.calls if c[0] == boss.spec.name
                          for arg in c[2]))
            runs = win.manager.effective_reviewers
            check("team start: each runs the reviewers picked for it",
                  runs(ws, boss) == opus and runs(ws, codex) == opus
                  and runs(ws, one) == runs(ws, two)
                  == list(reviewers.DEFAULT_REVIEWERS)
                  and one.spec.reviewers == [], ws.reviewers)
            check("team start: Codex gets its effort on the command line",
                  "model_reasoning_effort=high" in next(
                      c[2] for c in starts.calls if c[0] == codex.spec.name))
            saved = win._session_payload()["ui"]["workspace_default"]
            check("team default: saved in the session",
                  lane_team.agent_count(saved) == 4
                  and saved == win._workspace_default, saved)
            win._workspace_default = {}
            win._restore_ui_state({"ui": {"workspace_default": saved}})
            check("team default: restore reads it back",
                  win._workspace_default == saved)

            ws2 = create(lambda d: d.team_panel.shared_radio.click()
                         or d.team_panel.shared_reviewers.set_value(opus))
            win.lane_ops.drain(60)
            check("team start: the next workspace gets the default team, "
                  "with one list for its implementers",
                  len(ws2.agents) == 4 and ws2.lanes
                  and ws2.reviewers.get("lane") == opus
                  and all(a.spec.reviewers == [] for a in ws2.agents),
                  ws2.reviewers)
            check("team default: OK without the tick keeps it",
                  win._workspace_default == saved)

            def clear(d):
                d.lanes_check.click()
                d.default_check.setChecked(True)
            ws3 = create(clear)
            check("team default: cleared, with no agents opened",
                  ws3.agents == [] and win._workspace_default == {})
            # a clone that turns out to track AGENTS.md: only known now
            (work / "AGENTS.md").write_text("rules")
            _git(work, "add", "AGENTS.md")
            ws4 = win.manager.create_workspace("Clone", str(work), lanes=True)
            told = []
            win._lane_message = lambda title, text: told.append(title)
            win._start_team(ws4, {"rows": [
                {"provider": "muse", "count": 2},
                {"provider": "claude", "count": 1}]})
            win.lane_ops.drain(60)
            check("team start: Muse agents that can't have a lane are left "
                  "out, never put in the main folder, and the user is told",
                  [a.spec.provider for a in ws4.agents] == ["claude"]
                  and told == ["Muse agents not opened"], told)
            # `git init` and nothing else: no lane can start
            bare = tmp / "new project"
            bare.mkdir()
            _git(bare, "init")
            ws5 = win.manager.create_workspace("New", str(bare), lanes=True)
            ran = len(starts.calls)
            win._start_team(ws5, {"integrator": True, "rows": [
                {"provider": "claude", "count": 2}]})
            win.lane_ops.drain(60)
            check("team start: a repository with no commits opens nobody in "
                  "its shared folder, and the user is told",
                  ws5.agents == [] and len(starts.calls) == ran
                  and told[1:] == ["Team not opened"], told)
            for w in (ws, ws2, ws4):
                for a in list(w.agents):
                    win._close_agent(w.id, a.id)
            win.lane_ops.drain(60)
    finally:
        for d in seen:
            d.deleteLater()
        win._save_timer.stop()
        win.close()
        app.processEvents()
        shutil.rmtree(tmp, ignore_errors=True)


def test_codex_and_grok_effort_flags():
    """Codex and Grok agents take an effort level, in New Agent and in New
    Workspace's team. Grok lists the efforts each model takes."""
    from app import providers
    from app.process_worker import AgentKind, build_spec

    spec = build_spec(AgentKind.OPENAI, "C", model="gpt-6.2-sol",
                      effort="high")
    check("effort: Codex gets it as a config override",
          spec.args == ["--model", "gpt-6.2-sol",
                        "-c", "model_reasoning_effort=high"], spec.args)
    spec = build_spec(AgentKind.GROK, "G", model="grok-4.7", effort="xhigh")
    check("effort: Grok gets its flag",
          spec.args == ["-m", "grok-4.7", "--reasoning-effort", "xhigh"],
          spec.args)
    check("effort: none and an unknown one add nothing",
          build_spec(AgentKind.OPENAI, "C").args == []
          and build_spec(AgentKind.GROK, "G", effort="turbo").args == [])
    with tempfile.TemporaryDirectory(prefix="ai-hive-grok-eff-") as home:
        Path(home, "models_cache.json").write_text(json.dumps({"models": {
            "grok-4.5": {"info": {"id": "grok-4.5", "reasoning_efforts": [
                {"value": "high"}, {"value": "medium"}, {"value": "low"}]}},
            "plain": {"info": {"id": "plain"}}}}), encoding="utf-8")
        got = providers.provider_efforts
        check("effort: a Grok model offers what its catalog lists",
              got("grok", "grok-4.5", home) == ("", "low", "medium", "high")
              and got("grok", "plain", home) == providers.GROK_EFFORTS
              and got("grok", "", home) == providers.GROK_EFFORTS
              and got("gemini", "x") == ())
