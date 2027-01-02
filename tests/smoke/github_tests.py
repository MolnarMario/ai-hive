"""Test finished work on GitHub (app/github_tests.py): the run, what the
review makes of it, and the two switches. git is real, against a bare origin
in the sandbox. gh is a stand-in, so nothing here reaches GitHub."""

import json
import os
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

from .harness import ROOT, check, outside_git
from .lanes import (_commit, _entry, _git, _lane_for, _make_repo,
                    _push_to_base, _stub_starts)

FLOW = "on:\n  workflow_dispatch:\njobs: {}\n"
# the lane branches an origin holds
HEADS = ("for-each-ref", "--format=%(refname:short) %(objectname)",
         "refs/heads/hive/")


class _Gh:
    """gh as the runner calls it: the runs it lists, and how a started one
    ends. `down`: every call fails, as offline or signed out."""

    def __init__(self, ends="success", runs=(), down="", killed=False):
        self.ends, self.runs, self.down = ends, list(runs), down
        self.killed = killed
        self.calls, self.seen = [], []

    def __call__(self, run, args):
        self.calls.append(args)
        if self.down:
            return 1, "", self.down
        verb = args[:2]
        if verb == ("run", "list"):
            return 0, json.dumps(self.runs), ""
        if verb == ("workflow", "run"):
            # what the branch holds on GitHub while the tests run
            self.seen.append(_git(run.cwd, "ls-remote", "origin",
                                  f"refs/heads/{args[-1]}").split("\t")[0])
            self.runs.insert(0, {"databaseId": 7, "status": "queued",
                                 "conclusion": "", "url": "https://gh/7",
                                 "event": "workflow_dispatch"})
            return 0, "", ""
        if "--log-failed" in args:
            return 0, ("smoke\tTests\t2027-01-01T10:00:00.1Z \x1b[31m"
                       "[FAIL] cart: the total adds up\x1b[0m\n"
                       "smoke\tTests\t2027-01-01T10:00:00.2Z [PASS] no "
                       "error shown\n"
                       + "".join(f"smoke\tTests\t2027-01-01T10:00:01Z line "
                                 f"{n}\n" for n in range(40))), ""
        if self.killed:
            raise SystemExit
        return 0, json.dumps({"status": "completed",
                              "conclusion": self.ends}), ""

    def started(self):
        return [a for a in self.calls if a[:2] == ("workflow", "run")]


class _fake_gh:
    """github_tests with `gh` in gh's place, and no waiting."""

    def __init__(self, gh):
        self.gh = gh

    def __enter__(self):
        from app import github_tests as g
        self.old = (g.Run._call, g.repo_slug, g.POLL_S, g.PUSH_S)
        real, gh = g.Run._call, self.gh

        def call(run, tool, *args, **kw):
            return gh(run, args) if tool == "gh" \
                else real(run, tool, *args, **kw)
        g.Run._call = call
        g.repo_slug = lambda _url: "github.com/me/proj"
        g.POLL_S = g.PUSH_S = 0.01
        return self.gh

    def __exit__(self, *exc):
        from app import github_tests as g
        g.Run._call, g.repo_slug, g.POLL_S, g.PUSH_S = self.old
        return False


def _tested(root, gh, stopped=None):
    from app import github_tests, reviewers
    run = github_tests.Run(
        str(root), _git(root, "rev-parse", "HEAD"),
        lambda tool: reviewers._tool_exe(tool, str(root)),
        stopped or threading.Event())
    with _fake_gh(gh):
        run.start()
    return run


def _flow_lane(tmp, name="Agent A", uid="917e57" + "0" * 26):
    """(repo, lane entry, lane root): main has a test workflow."""
    work = _make_repo(tmp)
    _push_to_base(tmp, work, ".github/workflows/tests.yml", FLOW)
    _git(work, "pull", "-q", "--ff-only")
    lane = _lane_for(work, name, uid)
    _commit(lane["root"], "f.txt", "1\n", "feature")
    return work, lane


def test_github_tests_reading():
    """Which workflow tests a project, whose repository it is, and what a
    failed run's log boils down to."""
    from app import github_tests as g, lanes
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-flow-"))
    flows = tmp / ".github" / "workflows"
    flows.mkdir(parents=True)
    check("github tests: no workflow, no name", g.workflow(str(tmp)) == "")
    (flows / "release.yml").write_text(FLOW)
    (flows / "tests.yml").write_text("on: push\n# workflow_dispatch\n")
    check("github tests: one that can't be started by hand, or is not a "
          "test workflow, doesn't count", g.workflow(str(tmp)) == "")
    (flows / "ci.yml").write_text("on: [push, workflow_dispatch]\n")
    check("github tests: one that can does", g.workflow(str(tmp)) == "ci.yml")
    check("github tests: AI Hive's own project has one",
          g.workflow(str(ROOT)) == "tests.yml")
    check("github tests: only lane branches are ever pushed",
          g.BRANCH_PREFIX == lanes.BRANCH_PREFIX)
    urls = {"https://github.com/Me/a-b.git": "github.com/Me/a-b",
            "git@github.com:Me/a.b.git": "github.com/Me/a.b",
            "https://me:tok@github.com/Me/a": "github.com/Me/a",
            "C:\\repos\\a.git": "", "C:/repos/a": "", "../a.git": ""}
    got = {u: g.repo_slug(u) for u in urls}
    check("github tests: the repository is read from origin, without a "
          "token in it", got == urls, got)
    log = "".join(f"j\ts\t2027-01-01T10:00:00Z [FAIL] no {n}\n"
                  for n in range(100))
    out = g.excerpt(log, tells=5, tail=1).splitlines()
    check("github tests: a long log is cut, and says so",
          out[0] == "[FAIL] no 0" and "95 more" in out[-1] and len(out) == 7,
          out)


@outside_git()
def test_github_tests_run():
    """A lane's commit is pushed to its own branch, tested, and the branch
    removed again. What keeps the tests from running is never a failure."""
    from app import github_tests as g, reviewers
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-ghrun-"))
    work, lane = _flow_lane(tmp)
    root, branch = lane["root"], lane["branch"]
    origin = tmp / "proj-origin.git"
    head = _git(root, "rev-parse", "HEAD")
    main = _git(origin, "rev-parse", "main")

    gh = _Gh()
    run = _tested(root, gh)
    check("github run: a lane that passes", run.state == g.PASSED
          and run.url == "https://gh/7", (run.state, run.text))
    check("github run: the reviewed commit was on GitHub, on the lane's own "
          "branch", gh.seen == [head] and gh.started()[0][-1] == branch,
          (gh.seen, gh.started()))
    check("github run: ...which is gone again, and main never moved",
          _git(origin, *HEADS) == ""
          and _git(origin, "rev-parse", "main") == main)
    check("github run: the lane still has no upstream",
          f"branch.{branch}." not in _git(root, "config", "--list"))

    partly = _Gh(runs=[{**gh.runs[0], "databaseId": 3, "status": "completed",
                        "conclusion": "success"}])
    run = _tested(root, partly)
    check("github run: a run someone else started may be a partial one, so "
          "it never counts", len(partly.started()) == 1, partly.calls)
    again = _Gh(runs=gh.runs)
    again.runs[0].update(status="completed", conclusion="success")
    run = _tested(root, again)
    check("github run: a commit that passed is not run again",
          run.state == g.PASSED and not again.started(), again.calls)
    going = _Gh(runs=[{**gh.runs[0], "status": "in_progress",
                       "conclusion": ""}])
    run = _tested(root, going)
    check("github run: one still going is waited for",
          run.state == g.PASSED and not going.started(), going.calls)

    pushed = _Gh(runs=[{**gh.runs[0], "databaseId": 5, "event": "push",
                        "status": "in_progress", "conclusion": ""}])
    run = _tested(root, pushed)
    check("github run: a project that tests every push isn't tested twice",
          run.state == g.PASSED and not pushed.started(), pushed.calls)

    gh = _Gh(ends="failure")
    run = _tested(root, gh)
    check("github run: a failure comes with the lines that say why",
          run.state == g.FAILED
          and run.text.startswith("[FAIL] cart: the total adds up\n")
          and "no error shown" not in run.text
          and run.text.endswith("line 39"), run.text)

    _git(root, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
    _tested(root, _Gh())
    check("github run: a branch that was there before stays",
          _git(origin, *HEADS) == f"{branch} {head}", _git(origin, *HEADS))
    _git(root, "push", "-q", "origin", "--delete", branch)

    gone = _Gh(ends="cancelled")
    run = _tested(root, gone)
    check("github run: a cancelled run says nothing about the work",
          run.state == g.NOT_RUN and "cancelled" in run.text
          and _git(origin, *HEADS) == "", (run.state, run.text))
    off = _Gh(down="gh auth login")
    run = _tested(root, off)
    check("github run: nor does a gh that can't answer, and nothing is "
          "pushed", run.state == g.NOT_RUN and "gh auth login" in run.text
          and _git(origin, *HEADS) == "", (run.state, run.text))
    out = _Gh()
    run = _tested(work, out)
    check("github run: a folder that is no lane is never pushed",
          run.state == g.NOT_RUN and not out.calls
          and _git(origin, "rev-parse", "main") == main, run.text)
    stopped = threading.Event()
    stopped.set()
    run = _tested(root, _Gh(), stopped)
    check("github run: an interrupted review ends the wait and takes its "
          "branch along", run.state == g.NOT_RUN
          and _git(origin, *HEADS) == "", run.state)
    try:
        _tested(root, _Gh(killed=True))
    except SystemExit:
        pass
    left = _git(origin, *HEADS)
    _tested(root, _Gh(down="no network"))
    check("github run: a killed one leaves it to the next, which does",
          left == f"{branch} {head}" and _git(origin, *HEADS) == "", left)
    out = _Gh()
    sub = Path(root) / "sub"
    with _fake_gh(out):
        run = g.Run(str(sub), head, lambda t: reviewers._tool_exe(
            t, str(sub)), threading.Event())
        run.start()
    check("github run: an agent in a subfolder of its lane is tested too",
          run.state == g.PASSED, run.text)


@outside_git()
def test_github_tests_in_the_review():
    """`aihive-review` with the switch on: failed tests fail the review and
    its "Task done" shows why, passed ones verify it, and ones that could
    not run leave the review as it was. Off, GitHub is never asked."""
    import contextlib
    import io
    from unittest.mock import patch
    from app import lanes, reviewers
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-ghreview-"))
    _work, lane = _flow_lane(tmp)
    root, base = lane["root"], "origin/main"
    path = str(tmp / "r.json")

    def review(gh, on=True, code=0):
        reviewers.write_file(path, None, github_tests=on)
        out, here = io.StringIO(), os.getcwd()

        def fake(r, _base, _program, got, _procs, env=None):
            got.update(code=code, text="NO FINDINGS")
        os.chdir(root)
        try:
            with (patch.dict(os.environ, {
                    reviewers.REVIEWERS_ENV: path,
                    "NoDefaultCurrentDirectoryInExePath": "1"}),
                  patch.object(reviewers, "_run_one", fake),
                  patch.object(reviewers, "_program",
                               lambda p, programs: "fake-" + p),
                  _fake_gh(gh), contextlib.redirect_stdout(out)):
                got = reviewers.main(["--base", base])
        finally:
            os.chdir(here)
        return got, out.getvalue()

    def flag():
        _git(root, "commit", "-q", "--allow-empty", "-m", "x\n\nTask done")
        return lanes.lane_snap(_entry("A", "Agent A", lane), {}).done_issues

    gh = _Gh()
    code, text = review(gh, on=False)
    check("github review: off, GitHub is never asked",
          code == 0 and not gh.calls and "GitHub" not in text, text)
    seen = reviewers.read_receipts(
        _git(root, "rev-parse", "--absolute-git-dir"))
    code, text = review(_Gh(), code=1)
    check("github review: one whose reviewer failed doesn't count, tests or "
          "not", code == 1 and "were stopped too" in text
          and reviewers.read_receipts(_git(
              root, "rev-parse", "--absolute-git-dir")) == seen, text)
    code, text = review(gh, on=False)
    check("github review: turned off while an agent works, it is told to "
          "test here again", code == 0 and not gh.calls
          and "turned GitHub tests off" in text, text)

    _commit(root, "f.txt", "2\n", "more")
    code, text = review(_Gh(ends="failure"))
    check("github review: failed tests fail it and show what failed",
          code == 1 and "[FAIL] cart: the total adds up" in text
          and "not ready for \"Task done\"" in text
          and reviewers.REVIEW_RULES in text, text)
    check("github review: ...and a flag on that work shows why",
          flag() == ["tests"] and "GitHub" in lanes.DONE_ISSUES["tests"])
    _commit(root, "f.txt", "3\n", "the fix")
    first = {"provider": "openai", "model": "gpt-6.2-sol", "effort": "high"}
    check("github review: the next round still looks only at the fix",
          reviewers.earlier_review(first, base, root) != "")
    code, text = review(_Gh())
    check("github review: passed tests let it through",
          code == 0 and "Tests on GitHub: passed" in text
          and flag() == [], text)

    _commit(root, "f.txt", "4\n", "once more")
    code, text = review(_Gh(down="no network"))
    check("github review: tests that could not run are left to this PC, and "
          "the review counts", code == 0 and "no network" in text
          and "on this PC instead" in text and flag() == [], text)


@outside_git()
def test_github_tests_switches():
    """The Options switch and each workspace's own: both off at first, a yes
    asked before either goes on, kept over a restart, and read by a lane's
    next review without one. The integrator's review never gets it."""
    from PySide6.QtWidgets import QApplication
    from app import reviewers
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from app.widgets.test_pc import TestsDialog
    from main import create_main_window
    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-ghswitch-"))
    work, _lane = _flow_lane(tmp)
    bare = _make_repo(tmp, "bare")
    store = SessionStore(path=tmp / "session.json")
    win = create_main_window(store)
    win._save_timer.stop()
    a = win.manager.create_workspace("A", str(work))
    b = win.manager.create_workspace("B", str(bare))
    page_a = win._pages[a.id]

    def row(ws, what="github"):
        """(enabled, checked, its note) of a place in the Tests dialog."""
        dlg = win.test_pc.dialog(ws)
        win.test_pc._open = None
        dlg.deleteLater()
        button = dlg.places[what]
        return button.isEnabled(), button.isChecked(), dlg.notes[what].text()

    def pick(ws, what):
        """Pick a place in the Tests dialog and Save."""
        def answer_it(dlg):
            dlg.places[what].click()
            dlg.accept()
            closed.append(bool(dlg.result()))
            return dlg.result()
        with patch.object(TestsDialog, "exec", answer_it):
            win._pages[ws.id].tests_btn.click()
    everywhere = win.top_bar.github_tests_btn
    asked, answer, closed = [], [False], []
    saved_while_asked, flows = [], []

    def confirm(where, flow):
        asked.append(where)
        flows.append(flow)
        saved_while_asked.append(win._session_payload()["ui"]["github_tests"])
        return answer[0]
    win._confirm_github_tests = confirm
    check("github switch: both are off at first",
          not everywhere.isChecked() and row(a)[:2] == (True, False)
          and row(a, "")[1] and "this PC" in page_a.tests_btn.toolTip()
          and win.top_bar.options_panel.isAncestorOf(everywhere))
    check("github switch: a project without a test workflow can't turn it "
          "on, and is told what it needs",
          not row(b)[0] and "workflow_dispatch" in row(b)[2])
    with _stub_starts():
        agents = []
        for n, name in enumerate(("Worker", "Boss")):
            uid = f"917e5{n}" + "1" * 26
            spec = build_spec(AgentKind.CLAUDE, name, pty=True)
            spec.uid, spec.lane = uid, _lane_for(work, name, uid)
            spec.cwd = spec.lane["root"]
            agents.append(win.manager.add_terminal(a.id, spec,
                                                   autostart=False))
        worker, boss = agents
        win._toggle_integrator(a.id, boss)

        def reads(agent):
            return reviewers.read_file(agent.spec.env[
                reviewers.REVIEWERS_ENV])[1]["github_tests"]
        pick(a, "github")
        check("github switch: the question names the workflow it starts",
              flows == ["tests.yml"], flows)
        check("github switch: a No leaves it off", asked == ["A"]
              and not row(a)[1]
              and not a.tests_on and not reads(worker), asked)
        check("github switch: ...and the dialog open, to pick another place",
              closed == [False], closed)
        answer[0] = True
        pick(a, "github")
        check("github switch: a Yes turns that workspace on",
              a.tests_on == "github" and row(a)[1]
              and page_a.tests_btn.property("away")
              and not b.tests_on and not everywhere.isChecked())
        check("github switch: the lane's next review reads it, the "
              "integrator's never does", reads(worker) and not reads(boss))
        told = "tests on it while the reviewers read"
        check("github switch: the lane's next start is told, the "
              "integrator's is not", told in worker.spec.system_prompt
              and told not in boss.spec.system_prompt)
        pick(a, "")
        check("github switch: off again asks nothing", len(asked) == 2
              and not a.tests_on and not reads(worker)
              and told not in worker.spec.system_prompt, asked)

        everywhere.click()
        check("github switch: Options turns every workspace on and locks "
              "its switch", asked[-1] == "every workspace" and reads(worker)
              and row(a)[1] and not row(a, "")[0], asked)
        check("github switch: a save while the question is open keeps it "
              "off", saved_while_asked[-1] is False, saved_while_asked)
        win.manager.set_workspace_tests(b.id, "github")
        win._save_session()
        kept = SessionStore(path=tmp / "session.json").load()
        check("github switch: both are saved, each on its own",
              kept["ui"]["github_tests"] is True
              and {w["name"]: w["github_tests"] for w in kept["workspaces"]}
              == {"Workspace 1": False, "A": False, "B": True}, [kept["ui"].get("github_tests")]
              + [(w["name"], w.get("github_tests"))
                 for w in kept["workspaces"]])
        everywhere.click()
        check("github switch: off again gives each workspace its own back",
              not reads(worker) and not row(a)[1]
              and row(a, "")[0] and b.tests_on == "github")
        check("github switch: one that is on can be turned off without a "
              "workflow in the folder", row(b)[1] and row(b, "")[0])
        from app.workspace_manager import WorkspaceManager
        loaded = WorkspaceManager()
        loaded.load_session_dict(kept)
        check("github switch: a restart knows it while it builds the agents",
              loaded.github_tests_on(None))
        loaded.deleteLater()
        win._restore_ui_state({"ui": {"github_tests": True}})
        check("github switch: a restart brings the Options switch back, and "
              "the lanes' reviews with it",
              everywhere.isChecked() and reads(worker))
        win._restore_ui_state({"ui": {}})
        check("github switch: a session from before it loads off",
              not everywhere.isChecked() and not reads(worker))
    win._save_timer.stop()
    win.close()
    app.processEvents()
