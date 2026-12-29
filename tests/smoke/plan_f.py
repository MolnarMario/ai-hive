"""Hive Plans, storage, recovery and the report (app/plan_store.py,
app/plan_report.py). Role F's module.
"""

import json
import shutil
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

from .harness import ROOT, check
from .plan_a import check_interfaces
from .plan_d import API, CACHE, FILTERS, PANEL, Sim


def _json(value):
    return json.loads(json.dumps(value))


class Disk:
    """A workspace manager on a session file, and what a restart makes of
    it. `fail` stands for a save that did not reach the disk."""

    def __init__(self):
        from app.session_store import SessionStore
        from app.workspace_manager import WorkspaceManager
        self.tmp = Path(tempfile.mkdtemp(prefix="ai-hive-plan-f-"))
        self.file = SessionStore(path=self.tmp / "session.json")
        self.fail = False
        self.log, self.dirty = [], 0
        self.manager = WorkspaceManager()
        self.ws_id = self.manager.create_workspace("P", str(self.tmp)).id
        self._wire()

    def _wire(self):
        from app.plan_store import SessionPlanStore
        self.manager.audit = self.log.append
        self.manager.flush_audit()
        self.manager.dirty.connect(self._on_dirty)
        self.store = SessionPlanStore(self.manager, self.save)

    def _on_dirty(self):
        self.dirty += 1

    def save(self):
        return not self.fail and self.file.save(
            self.manager.to_session_dict())

    def restart(self):
        """The process is gone: only what is on disk comes back."""
        from app.workspace_manager import WorkspaceManager
        self.manager = WorkspaceManager()
        self.manager.load_session_dict(self.file.load())
        self._wire()
        return self.store.load(self.ws_id)

    def raw(self):
        return self.manager.workspace(self.ws_id).plan

    def close(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


def test_plan_f_contract():
    from app import plan_contracts as pc
    from app import plan_store, plans
    check_interfaces("f")
    plan = pc.example_run().plan
    check("plan store: a plan comes back whole from its own text",
          plans.parse(plan.source).plan == plan)
    run, evidence, inputs = pc.example_reconcile()
    got = plan_store.reconcile(run, evidence)
    check("plan store: the contract's reconcile example", got == inputs, got)
    got = subprocess.run(
        [sys.executable, "-c", "import sys, app.plan_store, app.plan_report;"
         "print(any(m.startswith('PySide6') for m in sys.modules))"],
        cwd=str(ROOT), capture_output=True, text=True, timeout=60)
    check("plan store: Qt-free, the report too",
          got.stdout.strip() == "False", got.stdout + got.stderr)


def test_plan_f_records():
    from app import plan_contracts as pc
    from app.plan_store import decode, encode
    runs = [pc.example_ready_run(), pc.example_advance()[3].state,
            pc.example_run(), pc.example_reconcile()[0]]
    s = Sim()
    s.run()
    s.finish(API)
    s.done(PANEL, FILTERS, CACHE)
    s.feed(pc.WorkFact(PANEL, choices=("Kept the \u201cold\u201d name",)))
    runs.append(s.state)
    check("plan store: every kind of run comes back equal, through JSON",
          all(decode(_json(encode(r))) == r for r in runs))

    good = encode(pc.example_run())

    def broken(name, change):
        data = _json(good)
        change(data)
        check(f"plan store: not read: {name}", decode(data) is None)
    broken("a newer format", lambda d: d.update(format=2))
    broken("no blockers field", lambda d: d.pop("blockers"))
    broken("a field nobody knows", lambda d: d.update(mode="turbo"))
    broken("an unknown status", lambda d: d.update(status="flying"))
    broken("a time that is text", lambda d: d.update(started_at="now"))
    broken("a time that is no number",
           lambda d: d.update(started_at=float("nan")))
    broken("a yes that is a number", lambda d: d.update(recovering=1))
    broken("a plan that doesn't parse", lambda d: d.update(plan="# Hm"))
    broken("a task missing", lambda d: d["tasks"].pop())
    broken("a stage missing", lambda d: d["stages"].pop())
    broken("an action twice",
           lambda d: d["actions"].append(d["actions"][0]))
    broken("an action under another id",
           lambda d: d["actions"][0]["action"].update(attempt=2))
    broken("shipped work without its commit",
           lambda d: d["actions"][2]["action"].update(work=[[API]]))
    broken("an agent that is no record",
           lambda d: d["tasks"][0].update(agent="uid-1"))
    check("plan store: not read: anything but a record",
          all(decode(x) is None for x in (None, [], "x", 3, {})))


def test_plan_f_session():
    from app import plan_contracts as pc
    from app.workspace_manager import SESSION_VERSION
    d = Disk()
    try:
        check("plan store: no plan, no record",
              d.store.load(d.ws_id) is None
              and d.store.load("nowhere") is None)
        d.save()
        old = json.loads(d.file.path.read_text(encoding="utf-8"))
        for w in old["workspaces"]:
            del w["plan"]
        for version in (5, SESSION_VERSION):
            old["version"] = version
            d.file.path.write_text(json.dumps(old), encoding="utf-8")
            check(f"plan store: a v{version} session without plans loads",
                  d.restart() is None
                  and [w.name for w in d.manager.workspaces] == ["P"])

        run = pc.example_run()
        draft = pc.example_draft().source
        check("plan store: the plan and the run are saved",
              d.store.save_plan(d.ws_id, draft, run.plan.revision)
              and d.store.save_run(d.ws_id, run))
        got = d.restart()
        check("plan store: a running plan comes back beside its edited draft",
              got == pc.StoredPlan(draft, run.plan.revision, run))
        check("plan store: ...and again after a save by the app",
              d.save() and d.restart() == got)
        check("plan store: a new draft leaves the run alone",
              d.store.save_plan(d.ws_id, "# Half a", "")
              and d.restart() == pc.StoredPlan("# Half a", "", run))
        check("plan store: a workspace that is gone saves nothing",
              not d.store.save_run("nowhere", run)
              and not d.store.save_plan("nowhere", "x", ""))

        d.fail, d.dirty = True, 0
        later = replace(run, status=pc.PAUSED)
        check("plan store: a save that missed the disk says so",
              not d.store.save_run(d.ws_id, later) and d.dirty == 1)
        d.fail = False
        check("plan store: ...and the app's next save has it",
              d.save() and d.restart().run == later)

        # a run's first save: the user was told that nothing started
        new = replace(run, run_id="another", actions=())
        d.fail = True
        check("plan store: a start that missed the disk says so",
              not d.store.save_run(d.ws_id, new))
        d.fail = False
        check("plan store: ...and no later save starts it",
              d.save() and d.restart().run == later)
        d.manager.workspace(d.ws_id).plan["run"] = None
        d.fail = True
        d.store.save_run(d.ws_id, new)
        d.fail = False
        check("plan store: ...nor where there was no run before",
              d.save() and d.restart().run is None)
        check("plan store: a start that reached the disk is there",
              d.store.save_run(d.ws_id, new) and d.restart().run == new
              and d.store.save_run(d.ws_id, later))

        d.log.clear()
        bad = replace(run, tasks=run.tasks[1:])
        check("plan store: a run that can't be read back is not saved",
              not d.store.save_run(d.ws_id, bad)
              and d.store.load(d.ws_id).run == later
              and any(m.startswith("SAVE-FAIL plan") for m in d.log), d.log)
        bad = replace(run, blockers=(object(),))
        check("plan store: ...nor one that is no JSON, and nothing raises",
              not d.store.save_run(d.ws_id, bad) and d.save())
    finally:
        d.close()


def test_plan_f_unreadable():
    """A run a newer build wrote stays in the file, whatever is saved."""
    from app import plan_contracts as pc
    d = Disk()
    try:
        run = pc.example_run()
        d.store.save_plan(d.ws_id, run.plan.source, run.plan.revision)
        d.store.save_run(d.ws_id, run)
        future = {**d.raw()["run"], "format": 99}
        d.raw()["run"] = future
        d.save()
        got = d.restart()
        check("plan store: an unreadable run is reported, not run",
              got.run is None and "could not read" in got.problem
              and got.source == run.plan.source
              and any("PLAN-LOAD-FAIL" in m for m in d.log), got)
        d.store.save_plan(d.ws_id, "# Next", "")
        check("plan store: ...and stays when the plan is edited",
              d.restart().problem and d.raw()["run"] == future)
        d.store.save_run(d.ws_id, run)
        got = d.restart()
        check("plan store: ...and beside a new run",
              got.run == run and not got.problem
              and d.raw()["kept"] == [future])

        d.manager.workspace(d.ws_id).plan = ["what"]
        d.save()
        got = d.restart()
        check("plan store: a plan that is no record at all is kept too",
              got.run is None and got.problem
              and d.store.save_run(d.ws_id, run)
              and d.restart().run == run and d.raw()["kept"] == [["what"]])
    finally:
        d.close()


def test_plan_f_window():
    """The real window's save is the one a run waits for."""
    from PySide6.QtWidgets import QApplication
    from app import plan_contracts as pc
    from app.plan_store import SessionPlanStore
    from app.session_store import SessionStore
    from main import create_main_window
    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-plan-f-win-"))
    run = pc.example_run()
    win = create_main_window(SessionStore(path=tmp / "s.json"))
    try:
        ws_id = win.manager.workspaces[0].id
        store = SessionPlanStore(win.manager, win._save_now)
        check("plan store: the window saves a run at once",
              store.save_run(ws_id, run) and run.run_id in
              (tmp / "s.json").read_text(encoding="utf-8"))
        win.close()
        check("plan store: a closing window says it did not save",
              not store.save_run(ws_id, replace(run, status=pc.PAUSED)))
        win = create_main_window(SessionStore(path=tmp / "s.json"))
        store = SessionPlanStore(win.manager, win._save_now)
        check("plan store: the next launch has the run as it was saved",
              store.load(ws_id).run == run)
    finally:
        win.close()
        shutil.rmtree(tmp, ignore_errors=True)


class Crash(Exception):
    """AI Hive is gone, in the middle of a step."""


class Hive(Sim):
    """The runtime plan_contracts describes, on a real store: claim, save,
    act, report, save. It dies at `die` = (action kind, "claimed" before the
    effect or "acted" after it). `happened` is the world: what an agent or
    the integrator really got."""

    def __init__(self, disk):
        self.disk, self.happened, self.die = disk, [], None
        super().__init__()
        self.keep()

    def keep(self):
        return self.disk.store.save_run(self.disk.ws_id, self.state)

    def run(self):
        self.feed()
        while self.step.actions:
            a = self.step.actions[0]
            assert self.claim(a), a.id
            if not self.keep():
                self.result(a, self.pc.HELD, detail="The session file could "
                                                    "not be written.")
                return
            if self.die == (a.kind, "claimed"):
                raise Crash
            self.happened.append(a.id)
            if self.die == (a.kind, "acted"):
                raise Crash
            self.result(a, self.pc.DONE, agent=self.agent(a)
                        if a.kind == self.pc.OPEN_AGENT else None)
            self.keep()

    def crash(self, kind, when, act):
        """`act` dies there. The new process loads and looks, `evidence` is
        what it finds out about the action."""
        self.die = (kind, when)
        try:
            act()
        except Crash:
            self.die = None
        assert self.die is None, "it never got there"
        self.state = self.disk.restart().run
        self.now += 1000
        self.feed(self.pc.Interrupted())
        assert not self.step.actions

    def recover(self, happened, agent=None):
        from app.plan_store import reconcile
        open_ = [r.action.id for r in self.state.actions
                 if r.state == self.pc.UNSURE]
        self.feed(*reconcile(self.state, tuple(
            self.pc.ActionEvidence(i, happened, "session", agent=agent)
            for i in open_)))
        self.keep()
        return open_

    def times(self, action_id):
        return self.happened.count(action_id)


def _restart_case(kind, when, prepare, act):
    """One crash. The evidence is right, then missing: never twice."""
    from app import plan_contracts as pc
    acted = when == "acted"
    name = f"plan restart: {kind}, closed " + (
        "after it" if acted else "before it")
    for knows in (True, False):
        d = Disk()
        try:
            h = Hive(d)
            prepare(h)
            h.crash(kind, when, lambda: act(h))
            agent = (pc.AgentRef(f"uid-{API}-1") if kind == pc.OPEN_AGENT
                     and acted and knows else None)
            [aid] = h.recover(acted if knows else None, agent)
            before = h.times(aid)
            if knows:
                if kind == pc.SHIP_STAGE and not acted:
                    act(h)          # the lanes settle again first
                h.run()
                check(f"{name}: it happens once", before == int(acted)
                      and h.times(aid) == 1 and not h.state.blockers
                      and h.state.record(aid).state == pc.DONE,
                      (before, h.happened))
            else:
                h.run()
                h.run()
                check(f"{name}, no evidence: on hold, not again",
                      h.times(aid) == before and h.state.holding
                      and [b.action_id for b in h.state.blockers] == [aid])
                again = d.restart().run
                check(f"{name}, no evidence: still so after another restart",
                      again == h.state)
        finally:
            d.close()


def test_plan_f_restart_send():
    from app import plan_contracts as pc
    for kind in (pc.OPEN_AGENT, pc.SEND_TASK):
        for when in ("claimed", "acted"):
            _restart_case(kind, when, lambda h: None, lambda h: h.run())


def test_plan_f_restart_ship():
    from app import plan_contracts as pc

    def finished(h):
        h.run()
        h.done(API)
    for when in ("claimed", "acted"):
        _restart_case(pc.SHIP_STAGE, when, finished,
                      lambda h: h.settle(API))


def test_plan_f_failed_save():
    """No effect without a claim on disk, and one once the disk is back."""
    d = Disk()
    try:
        h = Hive(d)
        d.fail = True
        h.run()
        check("plan restart: nothing happens while the disk is full",
              h.happened == [] and not h.state.blockers)
        d.fail = False
        h.run()
        check("plan restart: ...and once each when it is not",
              len(h.happened) == 2 == len(set(h.happened)))
    finally:
        d.close()


def test_plan_f_reconcile():
    from app import plan_contracts as pc
    from app.plan_store import reconcile
    run, _evidence, _inputs = pc.example_reconcile()
    aid = pc.action_id(run.run_id, pc.SEND_TASK, PANEL)
    run = replace(run, actions=tuple(
        replace(r, state=pc.DONE if r.action.id != aid else pc.STARTED)
        for r in run.actions))
    one = pc.AgentRef("uid-2", "Agent 2")
    talk = replace(one, session="session-2")

    def got(*about):
        out = reconcile(run, tuple(
            pc.ActionEvidence(aid, *x) for x in about))
        assert out[-1] == pc.Reconciled() and len(out) == 2, out
        return out[0]
    check("plan reconcile: nothing found stays unsure",
          got() == pc.ActionResult(aid, pc.UNSURE))
    check("plan reconcile: a source that can't tell takes nothing away",
          got((None, "git"), (True, "session")).outcome == pc.DONE
          and got((False, "session"), (None, "git")).outcome == pc.HELD)
    r = got((True, "session", "It is there."), (False, "git", "It is not."))
    check("plan reconcile: sources that disagree stay unsure, and say why",
          r.outcome == pc.UNSURE and "It is there. It is not." in r.detail)
    check("plan reconcile: the agent with its conversation is kept",
          got((True, "git", "", one), (True, "session", "", talk)).agent
          == talk)
    r = got((True, "git", "", one), (True, "session", "",
                                     pc.AgentRef("uid-9")))
    check("plan reconcile: two agents for one action stay unsure",
          r.outcome == pc.UNSURE and r.agent is None)
    check("plan reconcile: evidence about nothing open is ignored",
          reconcile(pc.example_run(), (pc.ActionEvidence(
              aid, False, "git"),)) == (pc.Reconciled(),))


def test_plan_f_report():
    from app import plan_contracts as pc
    from app.plan_report import TASK_STATUS, report
    from app.widgets import plan_board
    check("plan report: the board's words for a task",
          TASK_STATUS == {k: v[0] for k, v in plan_board.TASK_STATUS.items()})
    run = pc.example_run()
    now = run.started_at + 3900
    ship = pc.Blocker(pc.B_SHIP, "The merge was refused. Ask the integrator.")
    held = replace(run, blockers=(*run.blockers, ship), tasks=(
        replace(run.tasks[0], choices=("Kept the old name",)),
        *run.tasks[1:]))
    text = report(held, now)

    def has(name, *parts):
        check(f"plan report: {name}", all(p in text for p in parts), text)
    has("progress and elapsed time", "1 of 3 stages, 1 of 6 tasks",
        "Elapsed: 1h 5m")
    first, other = text.split("## Other blockers")
    check("plan report: first what the user can settle, then the limit",
          ship.message in first.split("## Settle this first")[1]
          and "out of usage until 17:00" in other)
    has("the pull request", "[PR #7](https://example.com/pull/7), merged")
    has("tests", "Test passed: Run search contract tests (12 passed)")
    has("reviews", "Review round 1, Claude Opus 5.6 (high): found something")
    has("an ignored finding and why", "Ignored: The query is not trimmed. "
        "Reason: Decisions asks for plain substrings")
    has("recorded choices", "Choice made: Kept the old name")
    left = text.split("## Remaining work")[1]
    check("plan report: remaining work, without what is merged",
          "search-panel (working)" in left and "Stage 3, Finish" in left
          and API not in left)

    text = report(replace(run, blockers=(), actions=(
        *run.actions[:-1], replace(run.actions[-1], state=pc.PLANNED,
                                   detail="There is a draft in the box."))),
                  now)
    has("what an action waits for", "## On hold",
        f"- {CACHE}: There is a draft in the box.")

    s = Sim()
    text = report(pc.example_ready_run(), now)
    has("a run nobody started", "Not started.", "Nothing yet.")
    check("plan report: ...has no elapsed time", "Elapsed" not in text)
    s.run()
    s.finish(API)
    s.finish(PANEL, FILTERS, CACHE)
    s.finish("integration-tests", "help-and-shortcuts")
    end = s.now
    text = report(s.state, end)
    has("a finished run", "Finished.", "3 of 3 stages, 6 of 6 tasks",
        "Every task is merged.", "Tests: none recorded",
        "Reviews: none recorded")
    check("plan report: the clock stopped with the run",
          report(s.state, end + 9000) == text)
    s = Sim()
    s.run()
    s.now += 60
    s.click(pc.CANCEL)
    text = report(s.state, s.now + 9000)
    check("plan report: ...and with a cancelled one, its tasks too",
          text.count("1m") == 3 and "2h" not in text, text)

    nasty = replace(run, tasks=(replace(run.tasks[0], choices=(
        "# Big\n\n## Remaining work", "![x](file:///c:/x.png) <img src=x>",
        "Run `a_*` in __init__.py")), *run.tasks[1:]))
    text = report(nasty, now)
    has("somebody else's text stays text", "\\# Big ## Remaining work",
        "!\\[x\\](file:///c:/x.png) \\<img src=x\\>",
        "Run `a_*` in \\_\\_init\\_\\_.py")
    check("plan report: ...and adds no heading",
          text.count("\n## Remaining work") == 1)
