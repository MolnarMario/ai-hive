"""Hive Plans, the runtime (app/plan_dispatch.py,
app/widgets/plan_runtime.py). Role E's module.

The runs here use a real window, a real repository with an origin, and
agents whose child is a stub. The integrator is one of those: the test makes
the merge it would have made.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from .event_waits import BOX, _flag, _rig
from .harness import ROOT, check, outside_git, pump
from .lanes import _commit, _git, _make_repo, _stub_starts
from .plan_a import check_interfaces

PLAN = """\
# Search

## Plan
- format: 1
- state: final
- target: main
- parallel: 2
- shipping: per-stage
- on-blocker: pause

## Goal
Find text.

## Decisions
Plain substrings.

## Open questions
None

## Needs from the user
- [x] Accounts are signed in

## Profiles
- build: openai / gpt-6.2-sol / high
- lead: claude / claude-opus-5-6 / high

## Integrator
- agent: lead
- reviewers: build

## Stage 1 - Base
- pass: The search works.

### Task api
- agent: lead
- reviewers: build, lead
- owns: Search module
- accept: It finds text.
- verify: Run its tests.

Write search().

## Stage 2 - Tools
- pass: Both tools work.

### Task panel
- agent: lead
- reviewers: lead
- owns: The panel
- accept: It opens.
- verify: Run its tests.

Write the panel.

### Task filters
- agent: lead
- reviewers: build
- owns: The filters
- accept: They filter.
- verify: Run their tests.

Write the filters.
"""


CODEX, OPUS = "openai/gpt-6.2-sol/high", "claude/claude-opus-5-6/high"


def _reviewed(root, *ran):
    """aihive-review finished on the lane's head, by default with both."""
    from app import reviewers
    assert reviewers.write_receipt(str(root), "origin/main",
                                   ran=list(ran or (CODEX, OPUS)))


def _plan(old="", new=""):
    from app import plans
    assert old in PLAN, old
    got = plans.parse(PLAN.replace(old, new, 1))
    assert got.plan, [str(e) for e in got.errors]
    return got.plan


class Store:
    """plan_contracts.PlanStore in memory. `log` gets a line per save, so a
    test sees what was on disk when something happened."""

    def __init__(self, log=None, stored=None):
        self.log = [] if log is None else log
        self.stored, self.ok = stored, True

    def load(self, _ws_id):
        return self.stored

    def save_plan(self, _ws_id, source, approved):
        from app import plan_contracts as pc
        if self.ok:
            self.stored = replace(self.stored or pc.StoredPlan(),
                                  source=source, approved=approved)
        return self.ok

    def save_run(self, _ws_id, run):
        from app import plan_contracts as pc
        if self.ok:
            self.stored = replace(self.stored or pc.StoredPlan(), run=run)
            self.log.append(("saved", {r.action.id: r.state
                                       for r in run.actions}))
        return self.ok


def _reconcile(state, evidence):
    """What plan_contracts asks of plan_store.reconcile, in short."""
    from app import plan_contracts as pc
    outcome = {True: pc.DONE, False: pc.HELD, None: pc.UNSURE}
    return (*(pc.ActionResult(e.action_id, outcome[e.happened], e.detail,
                              e.agent) for e in evidence), pc.Reconciled())


class Fake:
    """A dispatcher that does nothing but remember."""

    def __init__(self, log):
        self.log, self.new, self.why, self.known = log, (), "", ()
        self.answer = None          # None: report later, by the test
        self.caps = {}
        self.reports = {}

    def capabilities(self, plan):
        from app import plan_contracts as pc
        self.log.append(("checked", plan.revision))
        return replace(pc.example_capabilities(plan), approved_revision="",
                       no_active_plan=pc.Check(), integrator=replace(
                           pc.example_capabilities(plan).integrator,
                           reviewers=tuple(plan.reviewer_list(
                               plan.integrator.reviewers))), **self.caps)

    def facts(self, _state):
        new, self.new = self.new, ()
        return new

    def hold(self, _action, _state):
        return self.why

    def perform(self, action, _state, report):
        self.log.append(("did", action.id))
        self.reports[action.id] = report
        if self.answer is not None:
            report(self.answer(action))

    def evidence(self, _state):
        return self.known

    def did(self):
        return [x[1] for x in self.log if x[0] == "did"]


def _fake(plan=None, stored=None):
    from PySide6.QtWidgets import QApplication
    from app.widgets.plan_runtime import PlanRuntime
    QApplication.instance() or QApplication([])
    log = []
    store, fake = Store(log, stored), Fake(log)
    now = SimpleNamespace(t=1000.0)
    rt = PlanRuntime(store, fake, clock=lambda: now.t, reconcile=_reconcile)
    rt.load("ws")
    if plan is not None:
        assert rt.approve(plan) == ""
    return SimpleNamespace(rt=rt, store=store, fake=fake, log=log, now=now)


def test_plan_e_contract():
    from app import plan_contracts as pc
    check_interfaces("e")
    run = pc.example_run()
    ids = [r.action.id for r in run.actions]
    check("plan runtime: no two actions share an identity",
          len(ids) == len(set(ids))
          and all(r.action.kind in pc.ACTION_KINDS for r in run.actions))
    ship = next(r.action for r in run.actions
                if r.action.kind == pc.SHIP_STAGE)
    check("plan runtime: a ship names the finished commit of each task",
          dict(ship.work) == {t.id: run.task(t.id).commit
                              for t in run.plan.stages[0].tasks})
    got = subprocess.run(
        [sys.executable, "-c", "import sys, app.plan_dispatch;"
         "print(any(m.startswith('PySide6') for m in sys.modules))"],
        cwd=str(ROOT), capture_output=True, text=True, timeout=60)
    check("plan dispatch: Qt-free to import", got.stdout.strip() == "False",
          got.stdout + got.stderr)


def test_plan_e_clicks():
    """Nothing starts without the user: importing and ticking do nothing, a
    start needs the approved revision and a check made after the click, and
    the clicks that only show something never reach the engine."""
    from app import plan_contracts as pc
    plan = _plan()
    r = _fake()
    start = pc.UserIntent(pc.START)
    r.rt.tick()
    check("plan runtime: no approval, no start", r.rt.submit(start) != ""
          and r.rt.state is None and r.log == [])
    check("plan runtime: a draft can't be approved",
          r.rt.approve(_plan("state: final", "state: draft")) != "")
    r.store.ok = False
    check("plan runtime: an approval that was not saved does not count",
          r.rt.approve(plan) != "" and r.rt.submit(start) != "")
    r.store.ok = True
    check("plan runtime: approving starts nothing", r.rt.approve(plan) == ""
          and r.rt.state is None and r.log == [])
    check("plan runtime: another revision is not approved by it",
          not r.rt.readiness(_plan("Find text", "Find it")).ready)
    r.fake.caps = {"target": pc.Check(False, "No such branch.")}
    forged = replace(start, readiness=pc.Readiness(plan.revision))
    check("plan runtime: the check is made after the click, not brought "
          "along", r.rt.submit(forged) == "No such branch."
          and r.rt.state is None)
    r.fake.caps = {}
    r.store.ok = False
    check("plan runtime: a start that was not saved is no start",
          "could not save" in r.rt.submit(start) and r.rt.state is None)
    r.store.ok = True
    shown = []
    r.rt.changed.connect(shown.append)
    check("plan runtime: then it starts", r.rt.submit(start) == ""
          and r.rt.state.status == pc.RUNNING and shown == [r.rt.state]
          and r.store.stored.run == r.rt.state)
    before = r.rt.state
    check("plan runtime: a second Start is refused and changes nothing",
          r.rt.submit(start) != "" and r.rt.state is before)
    seen = []
    r.rt.view.connect(seen.append)
    for kind in pc.VIEW_INTENTS:
        r.rt.submit(pc.UserIntent(kind, task="api"))
    check("plan runtime: a click that shows something leaves by view",
          [i.kind for i in seen] == list(pc.VIEW_INTENTS)
          and r.rt.state is before)
    # a newer plan, approved while this one runs, neither starts nor blocks it
    new = _plan("Write the filters", "Write all filters")
    r.rt.approve(new)
    check("plan runtime: pause and resume keep the run's own plan",
          r.rt.submit(pc.UserIntent(pc.PAUSE)) == ""
          and r.rt.submit(pc.UserIntent(pc.RESUME)) == ""
          and r.rt.state.plan == plan)
    r.rt.submit(pc.UserIntent(pc.PAUSE))
    check("plan runtime: adopting takes the approved plan",
          r.rt.submit(pc.UserIntent(pc.ADOPT, plan=_plan("Find", "Look"))
                      ) != ""
          and r.rt.submit(pc.UserIntent(pc.ADOPT, plan=new)) == ""
          and r.rt.state.plan == new)


def test_plan_e_reassign():
    """The check after Reassign is about the profile the task moves to, one
    that only reviews in the plan included, and so is each one after it."""
    from app import plan_contracts as pc
    r = _fake(_plan())
    r.rt.submit(pc.UserIntent(pc.START))
    r.fake.answer = lambda a: pc.ActionResult(a.id, pc.FAILED, "no")
    r.rt.tick()
    good = pc.example_capabilities()
    codex = replace(good.provider("openai"),
                    unattended=pc.Check(False, "Codex asks."))
    r.fake.caps = {"providers": (codex, good.provider("claude"))}
    check("plan runtime: a reviewer that can't do tasks is no new agent",
          r.rt.submit(pc.UserIntent(pc.REASSIGN, task="api",
                                    profile="build")) == "Codex asks."
          and r.rt.state.task("api").profile == "lead")
    r.fake.caps = {}
    check("plan runtime: one that can takes the task over",
          r.rt.submit(pc.UserIntent(pc.REASSIGN, task="api",
                                    profile="build")) == ""
          and r.rt.state.task("api").profile == "build")
    r.rt.submit(pc.UserIntent(pc.PAUSE))
    r.fake.caps = {"providers": (codex, good.provider("claude"))}
    check("plan runtime: ...and is checked again on Resume",
          r.rt.submit(pc.UserIntent(pc.RESUME)) == "Codex asks.")


def test_plan_e_once():
    """Claimed, saved, done, recorded: in that order and once. A save that
    failed does nothing, a hold does nothing, and what was under way when AI
    Hive closed is looked up and never simply done again."""
    from app import plan_contracts as pc
    r = _fake(_plan())
    r.rt.submit(pc.UserIntent(pc.START))
    run = r.rt.state.run_id
    first = pc.action_id(run, pc.OPEN_AGENT, "api")
    r.fake.why = "Wait"
    r.rt.tick()
    check("plan runtime: a hold costs no claim", r.fake.did() == []
          and r.rt.state.record(first).state == pc.PLANNED
          and r.rt.state.record(first).detail == "Wait")
    r.fake.why = ""
    r.store.ok = False
    r.rt.tick()
    check("plan runtime: not saved, not done", r.fake.did() == []
          and r.rt.state.record(first).state == pc.PLANNED)
    r.store.ok = True
    r.rt.tick()
    check("plan runtime: ...and not tried again at once",
          r.fake.did() == [])
    r.now.t += 60
    r.rt.tick()
    at = r.log.index(("did", first))
    check("plan runtime: it is on disk as started before it is done",
          r.log[at - 1][0] == "saved"
          and r.log[at - 1][1][first] == pc.STARTED)
    for _ in range(3):
        r.now.t += 60
        r.rt.tick()
        r.rt.submit(pc.UserIntent(pc.START))
    check("plan runtime: nothing does it twice", r.fake.did() == [first])

    # closed right now: the next launch asks what happened
    for happened, again in ((True, False), (False, True), (None, False)):
        b = _fake(stored=r.store.stored)
        b.fake.known = (pc.ActionEvidence(
            first, happened, "git",
            agent=pc.AgentRef("u1") if happened else None),)
        check("plan runtime: loading acts on nothing", b.fake.did() == []
              and b.rt.state.recovering)
        b.rt.tick()
        did = b.fake.did()
        check(f"plan runtime: after a restart, happened={happened}",
              (first in did) == again
              and (did == [pc.action_id(run, pc.SEND_TASK, "api")])
              == bool(happened)
              and bool(b.rt.state.blockers) == (happened is None),
              (did, b.rt.state.blockers))

    done = pc.ActionResult(first, pc.DONE, agent=pc.AgentRef("u1"))
    report = r.fake.reports[first]
    check("plan runtime: an action under way may still go out",
          report.wanted())
    r.rt.submit(pc.UserIntent(pc.PAUSE))
    check("plan runtime: ...but not once the user paused",
          not report.wanted())
    report(done)
    report(pc.ActionResult(first, pc.FAILED))
    check("plan runtime: a result counts once",
          r.rt.state.record(first).state == pc.DONE)
    r.now.t += 60
    r.rt.tick()
    check("plan runtime: a paused run starts nothing",
          r.fake.did() == [first])

    def crash(*_a):
        raise OSError("disk")
    r.fake.perform = crash
    r.rt.submit(pc.UserIntent(pc.RESUME))
    r.rt.tick()
    send = pc.action_id(run, pc.SEND_TASK, "api")
    check("plan runtime: a crash halfway is unsure and stops the run",
          r.rt.state.record(send).state == pc.UNSURE
          and r.rt.state.holding)


@contextmanager
def _swap(*swaps):
    old = [(o, n, getattr(o, n)) for o, n, _v in swaps]
    for o, n, v in swaps:
        setattr(o, n, v)
    try:
        yield
    finally:
        for o, n, v in old:
            setattr(o, n, v)


@contextmanager
def _hive(prefix):
    """A window with an integrator, a finished lane that is not the plan's,
    and a runtime on a real dispatcher. The CLIs count as installed and
    nothing of them starts."""
    from app import plan_contracts as pc
    from app import plan_dispatch, providers, reviewers
    from app.widgets.plan_runtime import PlanRuntime
    with _stub_starts() as starts, _swap(
            (providers, "detected", lambda _k: True), (pc, "SETTLE_S", 0.0)):
        r = _rig(prefix, ("Lead", "Other"))
        try:
            win, (lead, other) = r.win, r.agents
            win.manager.set_integrator(r.ws.id, lead.id)
            win.manager.set_workspace_reviewers(r.ws.id, "integrator", [
                {"provider": "openai", "model": "gpt-6.2-sol",
                 "effort": "high"}])
            _commit(other.spec.lane["root"], "other.txt", "x")
            _flag(other.spec.lane["root"])
            _reviewed(other.spec.lane["root"])
            d = plan_dispatch.HiveDispatcher(win, r.ws.id)
            d.capabilities = lambda p: replace(
                pc.example_capabilities(p), integrator=replace(
                    pc.example_capabilities(p).integrator,
                    reviewers=tuple(p.reviewer_list(
                        p.integrator.reviewers))))
            log = []
            store = Store(log)
            rt = PlanRuntime(store, d, reconcile=_reconcile)
            rt.load(r.ws.id)

            def tick(reads=1, times=3):
                """`times` seconds, with a lane poll in the first `reads`:
                a poll is some thirty git calls, so only where a lane moved.
                Finished work takes three: its reviews, settling, the fresh
                read."""
                for n in range(times):
                    if n < reads:
                        win.lane_service.poll()
                        win.lane_service.drain()
                    rt._held.clear()
                    rt.tick()
                    for _q in range(3):     # a fetch, then a create
                        win.lane_ops.drain()

            def agent(task):
                ref = rt.state.task(task).agent
                return d._agent(ref.uid) if ref else None

            def seat(a):
                """Its child is up, at an empty prompt."""
                w = a.worker
                w.writes = []
                w.is_running = lambda: True
                w.write = lambda data: (w.writes.append(data), True)[1]
                a._prompt_ready = True
                win._card_for_agent(a.id).terminal.feed(BOX)
                return a

            def enter(a):
                """Claude draws the text, so its Enter goes in, and the turn
                ends."""
                from app import terminal_agent as ta
                a._on_pty_output("", "[Pasted text #1 +20 lines]")
                pump(ta.TASK_SUBMIT_MS + 150)
                win._card_for_agent(a.id).terminal.feed(BOX)

            def rest(a):
                a._busy = False
                a._close_awaited_turn()
                win._card_for_agent(a.id).terminal.feed(BOX)

            def finish(a, name, *ran):
                root = a.spec.lane["root"]
                rest(a)
                _commit(root, name, name)
                _flag(root)
                _reviewed(root, *ran)

            def blocked():
                return [(b.kind, b.task) for b in rt.state.blockers]
            yield SimpleNamespace(
                r=r, win=win, ws=r.ws, lead=lead, other=other, d=d, rt=rt,
                store=store, log=log, tick=tick, agent=agent, seat=seat,
                enter=enter, rest=rest, finish=finish, blocked=blocked,
                starts=starts, typed=r.typed, pc=pc, reviewers=reviewers)
        finally:
            r.close()


def _land(h, *agents):
    """The integrator's merge on GitHub, of these lanes."""
    r = h.r
    other = r.tmp / f"ship-{len(list(r.tmp.iterdir()))}"
    _git(r.tmp, "clone", "-q", str(r.tmp / "proj-origin.git"), str(other))
    _git(other, "checkout", "-q", "-b", "integrate/x")
    for a in agents:
        _git(other, "fetch", "-q", str(r.work), a.spec.lane["branch"])
        _git(other, "merge", "-q", "--no-ff", "-m", "Merge a lane",
             "FETCH_HEAD")
    _git(other, "checkout", "-q", "main")
    _git(other, "merge", "-q", "--no-ff", "-m",
         "Merge pull request #7 from x/integrate", "integrate/x")
    _git(other, "push", "-q", "origin", "HEAD:main")
    _git(r.work, "fetch", "-q", "origin")


@outside_git()
def test_plan_e_whole_run():
    """The approved plan to its end: each request traced from the click to
    the recorded result, with a finished lane of the user's beside it that is
    never touched."""
    with _hive("ai-hive-plan-run-") as h:
        pc, rt, win = h.pc, h.rt, h.win
        plan = _plan()
        h.tick()
        check("plan run: nothing happens before Start",
              rt.approve(plan) == "" and len(h.ws.agents) == 2)
        check("plan run: Start", rt.submit(pc.UserIntent(pc.START)) == "")
        h.tick(0, 1)
        a = h.agent("api")
        check("plan run: one agent opens, in its own lane off the target",
              a is not None and len(h.ws.agents) == 3
              and a.spec.lane["base"] == "main"
              and Path(a.spec.lane["root"]).is_dir()
              and h.starts.cwds(a.spec.name) == [a.spec.lane["root"]],
              (h.starts.calls, rt.state.actions))
        if a is None:
            return
        want = plan.reviewer_list(("build", "lead"))
        check("plan run: ...with the profile's model and every reviewer",
              (a.spec.model, a.spec.effort) == ("claude-opus-5-6", "high")
              and win.manager.effective_reviewers(h.ws, a) == want)
        h.seat(a)
        saved = []
        real = a.worker.write
        a.worker.write = lambda data: (saved.append(h.log[-1][1]),
                                       real(data))[1]
        h.tick()
        send = pc.action_id(rt.state.run_id, pc.SEND_TASK, "api")
        text = h.typed(a)
        check("plan run: the agent gets the assignment the user approved",
              "Your assignment is the task api" in text
              and "Write search()." in text and text.count("## Goal") == 1,
              text)
        check("plan run: ...saved as started before a character went in",
              saved and saved[0][send] == pc.STARTED, saved[:1])
        h.enter(a)
        check("plan run: its Enter makes it done",
              rt.state.record(send).state == pc.DONE
              and rt.state.task("api").agent.session == a.spec.session_id)
        h.tick()
        check("plan run: ...and it is typed once",
              h.typed(a).count("## Goal") == 1)
        h.finish(a, "api.txt")
        h.tick(3, 4)
        ask = h.typed(h.lead)
        done = rt.state.task("api").commit
        check("plan run: the integrator is asked for exactly that commit",
              f"{a.spec.lane['branch']} at {done[:12]}" in ask
              and h.other.spec.lane["branch"] not in ask and done, ask)
        check("plan run: a review round is recorded, clean",
              [(x.round, x.clean) for x in rt.state.task("api").reviews]
              == [(1, True)] * 2,
              rt.state.task("api").reviews)
        h.enter(h.lead)
        h.tick(3, 4)
        check("plan run: asked once, and asking is not merging",
              h.typed(h.lead).count("Ship the finished lanes") == 1
              and rt.state.stage(1).status == pc.S_SHIPPING
              and len(h.ws.agents) == 3, rt.state.stage(1))
        h.rest(h.lead)
        _land(h, a)
        h.tick(3, 4)
        pull = rt.state.stage(1).pull
        check("plan run: the target having it ends the stage",
              rt.state.stage(1).status == pc.S_MERGED
              and pull is not None and pull.number == 7
              and pull.merge_commit == rt.state.task("api").landed_in,
              rt.state.stage(1))
        two = [h.agent("panel"), h.agent("filters")]
        check("plan run: ...and opens the next one's agents, on that work",
              all(two) and all((Path(x.spec.lane["root"]) / "api.txt")
                               .exists() for x in two), rt.state.actions)
        if not all(two):
            return
        for x in two:
            h.seat(x)
        h.tick()
        for x in two:
            h.enter(x)
        check("plan run: each gets its own task",
              "the task panel" in h.typed(two[0])
              and "the task filters" in h.typed(two[1]))
        h.finish(two[0], "panel.txt")
        h.tick(3, 4)
        check("plan run: one of two done ships nothing",
              h.typed(h.lead).count("Ship the finished lanes") == 1)
        h.finish(two[1], "filters.txt")
        # the new cards made the integrator's narrower, and Claude redraws
        h.rest(h.lead)
        h.tick(3, 4)
        ask = h.typed(h.lead).split("Ship the finished lanes")[-1]
        check("plan run: both go in one request",
              all(x.spec.lane["branch"] in ask for x in two)
              and h.other.spec.lane["branch"] not in ask,
              (ask, rt.state.actions[-1]))
        check("plan run: ...that says what each of the two must still do",
              "In the merged result" in ask
              and all(" ".join(rt.state.plan.task(t).accept.split())
                      .rstrip(".") in ask for t in ("panel", "filters")), ask)
        h.enter(h.lead)
        h.rest(h.lead)
        _land(h, *two)
        h.tick(3, 4)
        kinds = [(x.action.kind, x.state) for x in rt.state.actions]
        check("plan run: finished, every action done once",
              rt.state.status == pc.FINISHED and len(kinds) == 8
              and {s for _k, s in kinds} == {pc.DONE}, kinds)
        check("plan run: ...and every review still reads clean",
              [[x.clean for x in t.reviews] for t in rt.state.tasks]
              == [[True, True]] * 3, [t.reviews for t in rt.state.tasks])
        check("plan run: the user's own lane is as it was",
              h.other.lane_view.done and not h.typed(h.other))


@outside_git()
def test_plan_e_holds():
    """What holds a delivery, each named and over by itself: a draft, a
    limit, a lane that can't be updated, another conversation. And a changed
    reviewer list never goes unnoticed."""
    from app import lanes, plan_dispatch
    from app.widgets import event_waits
    with _hive("ai-hive-plan-hold-") as h:
        pc, rt, win = h.pc, h.rt, h.win
        rt.approve(_plan())
        rt.submit(pc.UserIntent(pc.START))
        h.tick(0, 1)
        a = h.seat(h.agent("api"))
        term = win._card_for_agent(a.id).terminal
        term.feed("half a thought")
        h.tick(0, 2)
        check("plan hold: a draft is left alone and named",
              h.typed(a) == "" and h.blocked() == [(pc.B_AGENT, "api")]
              and "draft" in rt.state.blockers[0].message,
              rt.state.blockers)
        term.feed("\x1b[2J\x1b[H")
        h.tick(0, 2)
        check("plan hold: a box that can't be read waits without a fuss",
              h.typed(a) == "" and h.blocked() == [], rt.state.blockers)
        with _swap((plan_dispatch, "IDLE_S", 0.0)):
            h.tick(0, 1)
            check("plan hold: ...but not for ever",
                  h.typed(a) == "" and h.blocked() == [(pc.B_AGENT, "api")],
                  rt.state.blockers)
        term.feed(BOX)
        a.is_limit_blocked = lambda: True
        h.tick(0, 2)
        check("plan hold: ...so is a limit", h.typed(a) == ""
              and h.blocked() == [(pc.B_LIMIT, "api")], rt.state.blockers)
        del a.is_limit_blocked
        with _swap((event_waits, "_never_written", lambda *_a: False)):
            sid, a.spec.session_id = a.spec.session_id, "another"
            h.tick(0, 2)
            check("plan hold: ...and another conversation",
                  h.typed(a) == "" and h.blocked() == [(pc.B_AGENT, "api")]
                  and "another conversation" in rt.state.blockers[0].message,
                  rt.state.blockers)
            a.spec.session_id = sid
        real = lanes.bring_in

        def refuse(*_a):
            raise lanes.LaneError("dirty", "uncommitted changes")
        lanes.bring_in = refuse
        try:
            h.tick(0, 2)
        finally:
            lanes.bring_in = real
        check("plan hold: ...and a lane that could not be updated",
              h.typed(a) == "" and "could not be updated"
              in rt.state.blockers[0].message, rt.state.blockers)
        # the user changed the workspace's list: the agent's own is dropped
        a.spec.reviewers = []
        h.d._refused.clear()
        h.tick(0)
        check("plan hold: once clear it goes, with the plan's reviewers",
              h.typed(a).count("## Goal") == 1 and h.blocked() == []
              and win.manager.effective_reviewers(h.ws, a)
              == rt.state.plan.reviewer_list(("build", "lead")),
              rt.state.blockers)
        h.enter(a)
        h.rest(a)
        a.spec.reviewers = []
        h.tick(0, 1)
        check("plan hold: a reviewer dropped later stops the run",
              h.blocked() == [(pc.B_REVIEW, "api")], rt.state.blockers)
        a.spec.reviewers = rt.state.plan.reviewer_list(("build", "lead"))
        h.tick(0, 1)
        a.is_waiting = lambda: True
        h.tick(0, 1)
        check("plan hold: an agent that asks is a question for the user",
              h.blocked() == [(pc.B_QUESTION, "api")], rt.state.blockers)
        del a.is_waiting

        # the ship: a draft in the integrator's box, then its reviewers
        lead = win._card_for_agent(h.lead.id).terminal
        lead.feed("my own words")
        h.finish(a, "api.txt", CODEX)
        h.tick(1, 4)
        with _swap((plan_dispatch, "IDLE_S", 0.0)):
            a._last_submit_ts = a._last_work_ts = 0.0
            h.tick(0, 1)
        check("plan hold: done without one of its reviewers is not done",
              not rt.state.task("api").commit
              and h.blocked() == [(pc.B_REVIEW, "api")]
              and "not reviewed by Claude" in rt.state.blockers[0].message,
              (rt.state.blockers, rt.state.task("api")))
        done = _git(a.spec.lane["root"], "rev-parse", "HEAD")
        _reviewed(a.spec.lane["root"])      # run again, nothing to fix
        h.tick(3, 4)
        check("plan hold: ...until that one saw it, with no new commit",
              rt.state.task("api").commit == done, rt.state.task("api"))
        check("plan hold: a draft holds the ship too, untouched",
              h.typed(h.lead) == "" and h.blocked() == [(pc.B_SHIP, "")],
              rt.state.blockers)
        lead.feed(BOX)
        win.manager.set_workspace_reviewers(h.ws.id, "integrator", [
            {"provider": "claude", "model": "claude-opus-5-6",
             "effort": "low"}])
        h.tick(0, 2)
        check("plan hold: ...so do other integrator reviewers",
              h.typed(h.lead) == "" and "reviewers"
              in rt.state.blockers[0].message, rt.state.blockers)
        win.manager.set_workspace_reviewers(
            h.ws.id, "integrator", rt.state.plan.reviewer_list(("build",)))
        rt.submit(pc.UserIntent(pc.PAUSE))
        h.tick(0)
        check("plan hold: a paused plan ships nothing",
              h.typed(h.lead) == "", h.typed(h.lead))
        rt.submit(pc.UserIntent(pc.RESUME))
        h.tick(3, 4)
        check("plan hold: then it ships, once",
              h.typed(h.lead).count("Ship the finished lanes") == 1)
        h.enter(h.lead)
        ship = pc.action_id(rt.state.run_id, pc.SHIP_STAGE, 1)
        h.tick(0, 1)
        check("plan hold: ...and that is recorded",
              rt.state.record(ship).state == pc.DONE)
        h.lead._last_submit_ts = h.lead._last_work_ts = 0.0
        h.rest(h.lead)
        with _swap((plan_dispatch, "IDLE_S", 0.0)):
            h.tick(0, 1)
            check("plan hold: an integrator that stopped short is said",
                  h.blocked() == [(pc.B_SHIP, "")], rt.state.blockers)


@outside_git()
def test_plan_e_open_and_evidence():
    """One agent per action, whatever is asked again. A lane that can't be
    made leaves no agent in the main folder. After a restart the agent, the
    transcript and the integrator's conversation say what happened."""
    from app import lanes, plans, transcripts
    from app.plan_dispatch import HiveDispatcher, agent_uid
    with _hive("ai-hive-plan-open-") as h:
        pc, rt, win = h.pc, h.rt, h.win
        rt.approve(_plan())
        rt.submit(pc.UserIntent(pc.START))
        real = lanes.create_lane

        def fail(*_a):
            raise lanes.LaneError("git", "no space left")
        lanes.create_lane = fail
        try:
            h.tick(0, 1)
        finally:
            lanes.create_lane = real
        first = rt.state.actions[0].action
        check("plan open: no lane, no agent and nothing started",
              len(h.ws.agents) == 2 and h.starts.calls == []
              and rt.state.record(first.id).state == pc.FAILED
              and "no space left" in rt.state.blockers[0].message,
              (h.starts.calls, rt.state.blockers))
        check("plan open: Retry", rt.submit(pc.UserIntent(
            pc.RETRY, task="api")) == "")
        before = replace(rt.state)
        second = next(x.action for x in rt.state.actions
                      if x.action.attempt == 2)
        check("plan open: evidence before it opened",
              [(e.action_id, e.happened) for e in h.d.evidence(_as(
                  before, second.id, pc.UNSURE))] == [(second.id, False)])
        h.tick(0, 1)
        a = h.agent("api")
        check("plan open: a new attempt opens one agent",
              a is not None and a.spec.uid == agent_uid(second.id)
              and len(h.ws.agents) == 3)
        said = []
        again = HiveDispatcher(win, h.ws.id)
        again.perform(second, rt.state, said.append)
        win.lane_ops.drain()
        check("plan open: the same action finds that agent",
              len(h.ws.agents) == 3 and said[0].outcome == pc.DONE
              and said[0].agent == rt.state.task("api").agent, said)
        check("plan open: evidence once it opened",
              [e.happened for e in again.evidence(_as(
                  rt.state, second.id, pc.UNSURE))] == [True])

        h.seat(a)
        h.tick(0, 1)
        send = pc.action_id(rt.state.run_id, pc.SEND_TASK, "api", 2)
        state = _as(rt.state, send, pc.UNSURE)

        path = Path(transcripts.transcript_path(a.spec.cwd,
                                                a.spec.session_id))
        path.parent.mkdir(parents=True, exist_ok=True)

        def sent():
            return [e.happened for e in again.evidence(state)]
        check("plan open: a conversation nobody wrote in: not sent",
              sent() == [False])

        def line(text):
            return json.dumps({"type": "user", "message": {
                "role": "user", "content": text}}) + "\n"
        path.write_text(line("hello"), encoding="utf-8")
        check("plan open: other words: not sent", sent() == [False])
        path.write_text(line("hello") + line(plans.assignment(
            rt.state.plan, "api")), encoding="utf-8")
        check("plan open: the assignment is in it: sent", sent() == [True])
        a.spec.provider, provider = "muse", a.spec.provider
        check("plan open: a CLI that can't tell: unsure", sent() == [None])
        a.spec.provider = provider

        ship = pc.Action(pc.action_id(rt.state.run_id, pc.SHIP_STAGE, 1),
                         pc.SHIP_STAGE, 1, work=(("api", "c" * 40),))
        state = replace(rt.state, actions=(pc.ActionRecord(
            ship, pc.UNSURE),))
        check("plan open: a ship nobody typed did not happen",
              [e.happened for e in again.evidence(state)] == [False])
        path = Path(transcripts.transcript_path(h.lead.spec.cwd,
                                                h.lead.spec.session_id))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(line(f"Ship the finished lanes now: "
                             f"{a.spec.lane['branch']} at {'c' * 12}."),
                        encoding="utf-8")
        check("plan open: ...and one in its conversation did",
              [e.happened for e in again.evidence(state)] == [True])


def _as(state, action_id, to):
    return replace(state, actions=tuple(
        replace(r, state=to) if r.action.id == action_id else r
        for r in state.actions))


@outside_git()
def test_plan_e_capabilities():
    """The facts Start is judged by come from this PC: the repo, the target,
    the files, logins, models, permissions and trust. A no names its way
    out, and nothing is changed by looking."""
    from app import accounts, plan_dispatch, plan_preflight, providers
    from app.widgets import plan_runtime
    text = "Plain substrings. See [the notes](a.txt) and [more](gone.md)."
    with _hive("ai-hive-plan-caps-") as h:
        pc, win = h.pc, h.win
        plan = _plan("Plain substrings.", text)
        d = plan_dispatch.HiveDispatcher(win, h.ws.id)
        home = Path(os.path.expanduser("~"))
        claude, codex = home / ".claude", home / ".codex"
        asked = []

        def access(repo):
            asked.append(repo)
            return pc.Check(True)
        old = win._agent_default, win._keep_awake, win._keep_awake_held
        with _swap((plan_dispatch, "github_access", access),
                   (accounts, "login_known", lambda _a: False),
                   (providers, "codex_listed_models", lambda _h: None)):
            caps = d.capabilities(plan)
            check("plan facts: the repository and its target",
                  caps.repository.ok and caps.target.ok)
            check("plan facts: a linked file is looked up on the target",
                  [(p, c.ok) for p, c in caps.assets]
                  == [("a.txt", True), ("gone.md", False)])
            other = d.capabilities(_plan("target: main", "target: next"))
            check("plan facts: another target than new lanes have is a no",
                  other.target.ok is False and "main" in other.target.detail)
            check("plan facts: signed out, unknown models",
                  caps.provider("openai").signed_in.ok is False
                  and caps.provider("openai").models is None)
            check("plan facts: Codex asks for approval by default",
                  caps.provider("openai").unattended.ok is False)
            check("plan facts: a PC that may sleep is a no",
                  caps.stays_awake.ok is False)
            check("plan facts: no unknown passes for a yes",
                  not plan_preflight.check(plan, caps).ready)
        claude.mkdir(exist_ok=True)
        codex.mkdir(exist_ok=True)
        state = home / ".claude.json"
        kept = state.read_bytes() if state.exists() else None
        config = codex / "config.toml"
        try:
            state.write_text(json.dumps({"projects": {
                str(h.r.work).replace("\\", "/"):
                    {"hasTrustDialogAccepted": True}}}), encoding="utf-8")
            config.write_text(
                'approvals_reviewer = "auto_review"\n[projects.'
                + json.dumps(str(h.r.work)) + ']\ntrust_level = "trusted"\n',
                encoding="utf-8")
            win._agent_default = {"kind": "claude",
                                  "permission_mode": "auto"}
            win._keep_awake = win._keep_awake_held = True
            h.lead._live_mode = "auto"
            # launched on another model, then moved with /model and /effort
            h.lead.spec.model, h.lead.spec.effort = "sonnet", "low"
            h.lead.set_live_model("Opus 5.6", "high")
            with _swap((plan_dispatch, "github_access", access),
                       (accounts, "login_known", lambda _a: True),
                       (providers, "codex_listed_models",
                        lambda _h: (("GPT-6.2-Sol", "gpt-6.2-sol"),))):
                good = _plan("Plain substrings.",
                             "Plain substrings. See [the notes](a.txt).")
                rt = plan_runtime.PlanRuntime(Store(), d)
                rt.load(h.ws.id)
                rt.approve(good)
                ready = rt.readiness(good)
                check("plan facts: a PC that is ready may start",
                      ready.allows(good), [f.message for f in ready.blockers])
                check("plan facts: GitHub is asked once, not per look",
                      rt.readiness(good).ready and len(asked) == 1, asked)
                win.manager.set_auto_ship(h.ws.id, {
                    "on": True, "all": True, "uids": [], "sent": []})
                check("plan facts: Auto-ship beside a plan is a no",
                      any("Auto-ship" in f.message
                          for f in rt.readiness(good).blockers))
                h.lead.set_live_model("Sonnet 5.6", "high")
                check("plan facts: the integrator is judged as it runs now",
                      any("claude-sonnet-5-6" in f.message
                          for f in rt.readiness(good).blockers))
                h.lead._live_mode = "default"
                check("plan facts: an integrator that asks can't ship",
                      any("permission prompts" in f.message
                          for f in rt.readiness(good).blockers))
        finally:
            win._agent_default, win._keep_awake, win._keep_awake_held = old
            config.unlink(missing_ok=True)
            state.unlink() if kept is None else state.write_bytes(kept)


@outside_git()
def test_plan_e_repo_reads():
    """What a lane and the target show: review rounds with the ignored
    findings, and the merge that brought a commit in, a squash included."""
    from app import plan_dispatch as pd
    from app import reviewers
    from .lanes import _lane_for
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-plan-read-"))
    try:
        work = _make_repo(tmp)
        lane = _lane_for(work, "Search", "f" * 32)
        root = lane["root"]
        _commit(root, "s.txt", "one")
        _reviewed(root, CODEX)
        _commit(root, "s.txt", "two")
        _reviewed(root, CODEX)
        _git(root, "commit", "-q", "--allow-empty", "-m",
             "Ready\n\nIgnored: \"trim the query\", since Decisions asks\n"
             "for plain text.\n\nTask done")
        done = _git(root, "rev-parse", "HEAD")
        got = pd.read_reviews(lane, done)
        check("plan reads: a round that led to a fix, then a clean one",
              [(x.round, x.clean) for x in got]
              == [(1, False), (2, True)], got)
        check("plan reads: what was ignored and why",
              got[-1].ignored and "plain text" in got[-1].ignored[0][0], got)
        real = reviewers.read_receipts
        reviewers.read_receipts = lambda d: [
            {**r, "tests": "failed"} for r in real(d)]
        try:
            check("plan reads: a round whose tests failed on GitHub is not "
                  "clean", not any(x.clean for x in pd.read_reviews(lane,
                                                                    done)))
        finally:
            reviewers.read_receipts = real
        key = {"provider": "openai", "model": "gpt-6.2-sol", "effort": "high"}
        check("plan reads: a reviewer goes by its label",
              pd._key_label(reviewers.reviewer_key(key))
              == reviewers.label(key))
        check("plan reads: not merged", pd.read_landing(lane, done)
              == ("", None))
        h = SimpleNamespace(r=SimpleNamespace(tmp=tmp, work=work))
        _land(h, SimpleNamespace(spec=SimpleNamespace(lane=lane)))
        merge = _git(work, "rev-parse", "origin/main")
        landed, pull = pd.read_landing(lane, done)
        check("plan reads: the merge and its pull request",
              landed == merge and pull.number == 7
              and pull.state == "merged", (landed, pull))
        shutil.rmtree(root)
        check("plan reads: ...with the lane folder gone too",
              pd.read_landing(lane, done)[0] == merge)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
