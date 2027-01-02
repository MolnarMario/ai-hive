"""Hive Plans, the engine (app/plan_engine.py). Role D's module."""

import subprocess
import sys
from dataclasses import replace

from .harness import ROOT, check
from .plan_a import check_interfaces, reviewed_by

API = "search-api"
PANEL, FILTERS, CACHE = "search-panel", "filters", "index-cache"
TESTS, HELP = "integration-tests", "help-and-shortcuts"


def _plan(old="", new=""):
    from app import plan_contracts as pc
    from app import plans
    assert old in pc.EXAMPLE_PLAN, old
    return plans.parse(pc.EXAMPLE_PLAN.replace(old, new, 1)).plan


class Sim:
    """A runtime that does what plan_contracts asks of one: it claims an
    action, does it, reports it. `did` is every effect, in order."""

    def __init__(self, plan=None, start=True):
        from app import plan_contracts as pc
        from app import plan_engine
        self.pc, self.advance = pc, plan_engine.advance
        self.now = 1000.0
        self.state = plan_engine.initial(plan or pc.example_plan(), "run-1",
                                         self.now)
        self.did, self.log, self.commits = [], [], {}
        self.step = None
        if start:
            self.click(pc.START)

    def feed(self, *inputs):
        self.log.append((inputs, self.now))
        self.step = self.advance(self.state, inputs, self.now)
        self.state = self.step.state
        return self.step

    def click(self, kind, plan=None, **kw):
        if kind in self.pc.GATED:
            kw.setdefault("readiness", self.pc.Readiness(
                (plan or self.state.plan).revision))
        return self.feed(self.pc.UserIntent(kind, plan=plan, **kw)).refused

    def result(self, action, outcome, **kw):
        return self.feed(self.pc.ActionResult(
            getattr(action, "id", action), outcome, **kw))

    def agent(self, action):
        return self.pc.AgentRef(f"uid-{action.task}-{action.attempt}")

    def claim(self, action):
        self.result(action, self.pc.STARTED)
        return self.state.record(action.id).state == self.pc.STARTED

    def run(self):
        """Do all that may be done, until nothing is left."""
        self.feed()
        while self.step.actions:
            a = self.step.actions[0]
            assert self.claim(a), a.id
            self.did.append((a.kind, a.task or a.stage))
            self.result(a, self.pc.DONE, agent=self.agent(a)
                        if a.kind == self.pc.OPEN_AGENT else None)

    def lane(self, task, **kw):
        kw.setdefault("read_at", self.now)
        return self.feed(self.pc.LaneFact(task, **kw))

    def done(self, *tasks, commit=""):
        for t in tasks:
            sha = commit or self.commits.get(t) or f"sha-{t}"
            self.commits[t] = sha
            self.lane(t, head=sha, done=sha)

    def settle(self, *tasks):
        """The wait, then a fresh read of each lane, and what follows."""
        self.now += self.pc.SETTLE_S
        self.done(*tasks)
        self.run()

    def land(self, *tasks):
        for t in tasks:
            self.lane(t, head="next", landed=self.commits[t], landed_in="m")

    def finish(self, *tasks):
        self.done(*tasks)
        self.settle(*tasks)
        self.land(*tasks)
        self.run()

    def status(self, task):
        return self.state.task(task).status

    def ships(self):
        return [what for kind, what in self.did if kind == self.pc.SHIP_STAGE]

    def opened(self):
        return [what for kind, what in self.did if kind == self.pc.OPEN_AGENT]

    def may(self):
        return [(a.kind, a.task or a.stage) for a in self.feed().actions]


def test_plan_d_contract():
    from app import plan_contracts as pc
    from app import plan_engine
    check_interfaces("d")
    before, inputs, now, step = pc.example_advance()
    check("plan engine: initial() is the contract's ready run",
          plan_engine.initial(pc.example_plan(), pc.EXAMPLE_RUN_ID,
                              pc.EXAMPLE_NOW) == before)
    got = plan_engine.advance(before, inputs, now)
    check("plan engine: the contract's start gives its very step",
          got == step, got)
    got = subprocess.run(
        [sys.executable, "-c", "import sys, app.plan_engine;"
         "print(any(m.startswith('PySide6') for m in sys.modules))"],
        cwd=str(ROOT), capture_output=True, text=True, timeout=60)
    check("plan engine: Qt-free", got.stdout.strip() == "False",
          got.stdout + got.stderr)


def test_plan_d_whole_run():
    """1 -> 3 -> 2 with two agents at once, with an unrelated lane and a
    replaced flag on the way, then the same inputs again."""
    s = Sim(_plan("- parallel: 3", "- parallel: 2"))
    pc = s.pc
    s.run()
    check("plan engine: an agent opens, then gets its assignment",
          s.did == [(pc.OPEN_AGENT, API), (pc.SEND_TASK, API)]
          and s.status(API) == pc.T_WORKING
          and s.state.task(API).agent.uid == f"uid-{API}-1")
    before = s.state
    s.lane("somebody-else", head="x", done="x", landed="x", landed_in="m")
    s.lane(API, landed="x", landed_in="m")
    check("plan engine: an unrelated lane or merge changes nothing",
          s.state == before)
    s.done(API)
    s.run()
    check("plan engine: a fresh flag does not ship yet", not s.ships()
          and s.state.stage(1).status == pc.S_SETTLING)
    s.settle(API)
    check("plan engine: a settled stage ships once", s.ships() == [1])
    s.now += 500
    s.done(API)
    s.run()
    check("plan engine: ...and nothing else starts before it lands",
          s.ships() == [1] and s.opened() == [API]
          and s.state.stage(1).status == pc.S_SHIPPING)
    s.land(API)
    s.run()
    check("plan engine: once landed, two of the next three start",
          s.opened() == [API, PANEL, FILTERS]
          and s.status(CACHE) == pc.T_QUEUED
          and s.status(TESTS) == pc.T_WAITING
          and s.state.task(API).landed_in == "m")
    s.done(FILTERS)
    s.run()
    check("plan engine: a finished task gives its slot to the queue",
          s.opened()[-1] == CACHE)
    s.done(PANEL)
    s.run()
    check("plan engine: a free slot never takes a later stage's task",
          s.opened() == [API, PANEL, FILTERS, CACHE]
          and s.status(TESTS) == pc.T_WAITING)
    s.done(CACHE)
    s.now += pc.SETTLE_S * 0.5
    s.done(FILTERS, commit="newer")
    s.now += pc.SETTLE_S * 0.7
    s.done(PANEL, FILTERS, CACHE)
    s.run()
    check("plan engine: a replaced flag starts the wait again",
          s.ships() == [1])
    s.settle(PANEL, FILTERS, CACHE)
    work = [r.action.work for r in s.state.actions
            if r.action.kind == pc.SHIP_STAGE][-1]
    check("plan engine: one ship names all three, with the newer commit",
          s.ships() == [1, 2] and work == (
              (PANEL, f"sha-{PANEL}"), (FILTERS, "newer"),
              (CACHE, f"sha-{CACHE}")))
    s.land(PANEL, CACHE)
    s.run()
    check("plan engine: a partly landed stage does not advance",
          s.opened()[-1] == CACHE
          and s.state.current().number == 2)
    s.land(FILTERS)
    s.run()
    s.finish(TESTS, HELP)
    check("plan engine: three ships, six agents, finished",
          s.ships() == [1, 2, 3] and s.state.status == pc.FINISHED
          and s.opened() == [API, PANEL, FILTERS, CACHE, TESTS, HELP]
          and s.state.finished_at == s.now)
    ids = [r.action.id for r in s.state.actions]
    check("plan engine: every action id is there once",
          len(ids) == len(set(ids)))

    end, log = s.state, list(s.log)     # feeding adds to s.log
    for inputs, _now in log:
        s.feed(*(i for i in inputs if not isinstance(i, pc.UserIntent)))
    check("plan engine: replaying every fact and result changes nothing",
          s.state == end and not s.step.actions)

    from app import plan_engine
    again = plan_engine.initial(end.plan, "run-1", 1000.0)
    for inputs, now in log:
        again = plan_engine.advance(again, inputs, now).state
    check("plan engine: the same inputs give the same run", again == end)


def test_plan_d_replay_midway():
    s = Sim()
    pc = s.pc
    s.run()
    s.finish(API)
    s.done(PANEL)
    before, opened = s.state, s.opened()
    for inputs, _now in list(s.log):
        s.feed(*(i for i in inputs if not isinstance(i, pc.UserIntent)))
    s.run()
    check("plan engine: a replay midway opens, sends and ships nothing",
          s.opened() == opened and s.ships() == [1]
          and s.state.actions == before.actions)
    one = s.advance(before, (
        pc.LaneFact(FILTERS, s.now, head="f", done="f"),
        pc.LaneFact(CACHE, s.now, head="c", done="c")), s.now)
    two = s.advance(before, (pc.LaneFact(FILTERS, s.now, head="f",
                                         done="f"),), s.now)
    two = s.advance(two.state, (pc.LaneFact(CACHE, s.now, head="c",
                                            done="c"),), s.now)
    check("plan engine: a batch is the same as one by one", one == two)


def test_plan_d_finished_work():
    s = Sim()
    pc = s.pc
    s.run()
    good = {"head": "a", "done": "a"}
    for name, bad in (
            ("a failed or missing review",
             {"done_issues": ("no finished review of it",)}),
            ("uncommitted changes", {"dirty": True}),
            ("a busy agent", {"working": True}),
            ("commits after the flag", {"head": "b"}),
            ("no flag", {"done": ""}),
            ("an unreadable lane", {"ok": False})):
        s.lane(API, **{**good, **bad})
        s.now += 2 * pc.SETTLE_S
        s.lane(API, **{**good, **bad})
        s.run()
        check(f"plan engine: {name} is not finished work",
              s.status(API) == pc.T_WORKING and not s.ships()
              and s.opened() == [API])
    s.lane(API, working=True, reviewing=True)
    check("plan engine: a review shows", s.status(API) == pc.T_REVIEWING)
    s.lane(API, read_at=1.0, **good)
    check("plan engine: a read from before the assignment is ignored",
          s.status(API) == pc.T_REVIEWING)

    s.lane(API, **good)
    since = s.now
    s.now += pc.SETTLE_S + 5
    s.lane(API, read_at=since + pc.SETTLE_S - 1, **good)
    s.run()
    check("plan engine: a ship needs a read that began after the wait",
          not s.ships())
    s.now += 1
    s.lane(API, **{**good, "done_issues": ("no finished review of it",)})
    s.run()
    check("plan engine: a flag that no longer verifies stops the ship",
          not s.ships() and s.state.stage(1).status == pc.S_ACTIVE)
    s.lane(API, **good)
    s.now += pc.SETTLE_S
    s.run()
    check("plan engine: ...and the wait is a new one", not s.ships())
    s.lane(API, **good)
    s.run()
    check("plan engine: ...after which it ships", s.ships() == [1])


def test_plan_d_reads_one_lane_at_a_time():
    s = Sim()
    s.run()
    s.finish(API)
    s.done(PANEL, FILTERS, CACHE)
    s.now += s.pc.SETTLE_S
    for t in (PANEL, FILTERS):
        s.done(t)
        s.now += 5
    s.run()
    check("plan engine: a ship waits for the last lane's fresh read",
          s.ships() == [1])
    s.done(CACHE)
    s.run()
    check("plan engine: fresh reads may come in separate calls",
          s.ships() == [1, 2])


def test_plan_d_results():
    s = Sim()
    pc = s.pc
    a = s.feed().actions[0]
    check("plan engine: an unclaimed action comes back under its id",
          s.feed().actions == (a,))
    s.claim(a)
    check("plan engine: a claimed one does not", not s.feed().actions)
    s.result(a, pc.HELD, detail="The lane queue is busy")
    check("plan engine: a held one is planned again under the same id",
          s.step.actions == (a,)
          and s.state.record(a.id).detail == "The lane queue is busy")
    s.claim(a)
    s.result(a, pc.FAILED, detail="No disk space.")
    check("plan engine: a failure blocks its task and the run",
          s.status(API) == pc.T_BLOCKED and s.state.holding
          and "No disk space." in s.state.blockers[0].message
          and not s.step.actions)
    s.feed(pc.BlockerFact(s.state.blockers[0], cleared=True))
    check("plan engine: a fact can't clear it", len(s.state.blockers) == 1)
    check("plan engine: a retry is a new attempt",
          s.click(pc.RETRY, task=API) == "" and not s.state.blockers
          and [x.id for x in s.step.actions]
          == [pc.action_id("run-1", pc.OPEN_AGENT, API, 2)]
          and s.state.record(a.id).state == pc.DROPPED)
    s.result(a, pc.DONE, agent=pc.AgentRef("late"))
    check("plan engine: a late result of the old one is ignored",
          s.state.task(API).agent is None)

    b = s.step.actions[0]
    s.claim(b)
    check("plan engine: no retry while it is being started",
          s.click(pc.RETRY, task=API) != "")
    s.result(b, pc.DONE)
    check("plan engine: an agent nobody can name is unsure",
          s.state.record(b.id).state == pc.UNSURE
          and s.click(pc.CONFIRM, action_id=b.id) != "")
    s.result(b, pc.DONE, agent=pc.AgentRef("u"))
    send = s.step.actions[0]
    check("plan engine: naming it goes on with the send",
          not s.state.blockers and send.kind == pc.SEND_TASK
          and send.attempt == 2)
    s.claim(send)
    s.result(send, pc.UNSURE)
    check("plan engine: an unsure send is never offered again",
          not s.feed().actions and s.status(API) == pc.T_BLOCKED)
    check("plan engine: the user confirms it",
          s.click(pc.CONFIRM, action_id=send.id) == ""
          and s.status(API) == pc.T_WORKING and not s.state.holding)
    s.result(send, pc.DONE, agent=pc.AgentRef("u", session="conv"))
    check("plan engine: a conversation may become known late",
          s.state.task(API).agent.session == "conv")
    before = s.state
    s.result("run-1/send-task/nope/1", pc.DONE)
    check("plan engine: an unknown action changes nothing",
          s.state == before)


def test_plan_d_claims():
    s = Sim()
    pc = s.pc
    a = s.step.actions[0]
    s.click(pc.PAUSE)
    check("plan engine: a paused run gives no claim", not s.claim(a)
          and s.state.record(a.id).state == pc.PLANNED)
    s.result(a, pc.DONE, agent=pc.AgentRef("u"))
    check("plan engine: what was done all the same is not done twice",
          s.click(pc.RESUME) == ""
          and [x.kind for x in s.step.actions] == [pc.SEND_TASK])

    s = Sim()
    s.run()
    s.done(API)
    s.now += pc.SETTLE_S
    s.done(API)
    ship = s.step.actions[0]
    s.lane(API, head="b", done="b")
    check("plan engine: a ship with old work can't be claimed",
          ship.work == ((API, f"sha-{API}"),) and not s.claim(ship))
    s.commits[API] = "b"
    s.settle(API)
    records = [r for r in s.state.actions
               if r.action.kind == pc.SHIP_STAGE]
    check("plan engine: the new work ships under a new id",
          s.ships() == [1]
          and [(r.state, r.action.work, r.action.attempt) for r in records]
          == [(pc.DROPPED, ship.work, 1), (pc.DONE, ((API, "b"),), 2)])


def test_plan_d_held_ship():
    """A draft in the integrator's box: the same id, after a fresh look."""
    s = Sim()
    pc = s.pc
    s.run()
    s.done(API)
    s.now += pc.SETTLE_S
    s.done(API)
    ship = s.step.actions[0]
    s.claim(ship)
    s.result(ship, pc.HELD, detail="There is a draft")
    check("plan engine: a held ship waits for a fresh read",
          not s.feed().actions and not s.state.blockers
          and s.status(API) == pc.T_DONE)
    s.now += 5
    s.done(API)
    check("plan engine: ...and is offered again under the same id",
          s.step.actions == (ship,))


def test_plan_d_blockers():
    s = Sim()
    pc = s.pc
    s.run()
    s.finish(API)
    limit = pc.Blocker(pc.B_LIMIT, "Out of usage until 17:00.", CACHE)
    s.feed(pc.BlockerFact(limit))
    check("plan engine: a blocker shows on its task",
          s.status(CACHE) == pc.T_BLOCKED
          and s.state.task(CACHE).note == limit.message
          and s.state.blockers[0].since == s.now)
    s.done(PANEL, FILTERS)
    s.settle(PANEL, FILTERS)
    check("plan engine: peers finish meanwhile, nothing ships",
          s.status(PANEL) == s.status(FILTERS) == pc.T_DONE
          and s.ships() == [1])
    s.feed(pc.BlockerFact(replace(limit, message="Until 19:00.")))
    check("plan engine: the same blocker is only reworded",
          [b.message for b in s.state.blockers] == ["Until 19:00."])
    s.done(CACHE)
    s.settle(PANEL, FILTERS, CACHE)
    check("plan engine: a blocked task holds the stage even when flagged",
          s.ships() == [1] and s.status(CACHE) == pc.T_BLOCKED)
    s.feed(pc.BlockerFact(limit, cleared=True))
    check("plan engine: cleared, the finished task counts",
          s.status(CACHE) == pc.T_DONE and not s.state.holding)
    s.settle(PANEL, FILTERS, CACHE)
    check("plan engine: ...and the stage ships after a new wait",
          s.ships() == [1, 2])
    s.feed(pc.BlockerFact(pc.Blocker(pc.B_SHIP, "The suite fails.")))
    s.land(PANEL)
    s.run()
    check("plan engine: a ship that failed does not advance",
          s.state.current().number == 2 and s.status(TESTS) == pc.T_WAITING)
    check("plan engine: the stage's ship can be retried",
          s.click(pc.RETRY, stage=2) == "" and not s.state.blockers)
    s.settle(FILTERS, CACHE)
    check("plan engine: ...once more, after the wait",
          s.ships() == [1, 2, 2])
    check("plan engine: no second retry while the integrator is at it",
          s.click(pc.RETRY, stage=2) != "")
    s.feed(pc.BlockerFact(pc.Blocker(pc.B_SHIP, "The suite fails.")))
    s.land(FILTERS, CACHE)
    s.run()
    check("plan engine: landing is the proof, and settles the ship",
          not s.state.blockers and s.opened()[-2:] == [TESTS, HELP])

    s = Sim()
    s.run()
    s.feed(pc.BlockerFact(pc.Blocker(pc.B_REVIEW, "A reviewer failed.",
                                     API)))
    s.done(API)
    s.settle(API)
    check("plan engine: a review that can't finish stops the stage",
          not s.ships() and s.opened() == [API]
          and s.state.current().number == 1)


def test_plan_d_restart():
    s = Sim()
    pc = s.pc
    s.run()
    s.finish(API)
    s.done(PANEL, FILTERS, CACHE)
    s.now += pc.SETTLE_S
    s.done(PANEL, FILTERS, CACHE)
    ship = s.step.actions[0]
    s.claim(ship)
    claimed = s.state

    def restarted():
        s.state = claimed
        s.now += 1000
        s.feed(pc.Interrupted())
        return not s.step.actions and s.state.recovering \
            and s.state.record(ship.id).state == pc.UNSURE
    check("plan engine: a restart makes a claimed action unsure",
          restarted())
    s.feed(pc.ActionResult(ship.id, pc.DONE), pc.Reconciled())
    check("plan engine: evidence that it happened: not asked again",
          not s.step.actions and not s.state.holding
          and s.state.stage(2).status == pc.S_SHIPPING)
    restarted()
    s.feed(pc.ActionResult(ship.id, pc.UNSURE), pc.Reconciled())
    check("plan engine: no evidence: it stays a blocker",
          not s.step.actions and not s.state.recovering
          and [b.action_id for b in s.state.blockers] == [ship.id])
    s.land(PANEL, FILTERS, CACHE)
    check("plan engine: ...until the target has the work",
          not s.state.blockers and s.state.stage(2).status == pc.S_MERGED
          and s.state.record(ship.id).state == pc.DONE)
    restarted()
    s.feed(pc.ActionResult(ship.id, pc.HELD), pc.Reconciled())
    s.done(PANEL, FILTERS, CACHE)
    check("plan engine: it did not happen: the lanes settle anew first",
          not s.step.actions and not s.state.blockers)
    s.now += pc.SETTLE_S
    s.done(PANEL, FILTERS, CACHE)
    check("plan engine: ...then the same ship is offered",
          s.step.actions == (ship,))
    s.state = claimed
    s.feed(pc.Interrupted())
    s.feed(pc.Reconciled())
    check("plan engine: an action nobody looked at stays a blocker",
          len(s.state.blockers) == 1 and not s.step.actions)

    state, evidence, inputs = pc.example_reconcile()
    step = s.advance(state, inputs, s.now)
    check("plan engine: the contract's reconcile example",
          [a.id for a in step.actions] == [] and step.state.holding
          and [b.task for b in step.state.blockers] == [CACHE]
          and step.state.task(PANEL).status == pc.T_WORKING
          and step.state.record(inputs[1].action_id).state == pc.PLANNED)


def test_plan_d_intents():
    s = Sim(start=False)
    pc = s.pc
    blocked = pc.Readiness(s.state.plan.revision, (
        pc.Finding(pc.BLOCKER, pc.SETUP, "Codex is signed out."),))
    check("plan engine: no start without a check of this revision",
          s.click(pc.START, readiness=None) != ""
          and s.click(pc.START, readiness=pc.Readiness("other")) != ""
          and s.click(pc.START, readiness=blocked) == "Codex is signed out."
          and s.state.status == pc.READY and not s.state.actions)
    check("plan engine: a view click never changes a run",
          s.click(pc.PREVIEW, task=API) != ""
          and s.state.status == pc.READY)
    s.click(pc.START)
    check("plan engine: a second start is refused", s.click(pc.START) != "")
    s.run()
    s.click(pc.STOP_AFTER_STAGE)
    s.click(pc.PAUSE)
    s.done(API)
    s.settle(API)
    check("plan engine: a paused run takes facts and ships nothing",
          s.status(API) == pc.T_DONE and not s.ships())
    s.click(pc.RESUME)
    s.run()
    s.land(API)
    s.run()
    check("plan engine: stop after stage outlives a pause, then pauses",
          s.ships() == [1] and s.state.status == pc.PAUSED
          and s.opened() == [API] and not s.state.stop_after_stage)
    s.click(pc.RESUME)
    s.run()
    check("plan engine: resume goes on with the next stage",
          s.opened() == [API, PANEL, FILTERS, CACHE])
    check("plan engine: a task that waits can't be retried",
          s.click(pc.RETRY, task=TESTS) != "")
    check("plan engine: reassign needs one of the plan's profiles",
          s.click(pc.REASSIGN, task=CACHE, profile="boss") != "")
    s.click(pc.REASSIGN, task=CACHE, profile="build")
    t = s.state.task(CACHE)
    check("plan engine: reassign is a new attempt with that profile",
          (t.profile, t.attempt, t.agent, t.status)
          == ("build", 2, None, pc.T_STARTING))
    a = s.step.actions[0]
    s.click(pc.CANCEL)
    check("plan engine: cancel drops what was planned, keeps the rest",
          s.state.record(a.id).state == pc.DROPPED and not s.claim(a)
          and s.status(API) == pc.T_MERGED
          and s.status(PANEL) == pc.T_WORKING)
    check("plan engine: ...for good", s.click(pc.RESUME) != ""
          and s.click(pc.RETRY, task=CACHE) != "" and not s.may())

    s = Sim()
    a = s.step.actions[0]
    s.claim(a)
    s.click(pc.CANCEL)
    s.result(a, pc.HELD)
    check("plan engine: a send held after the cancel never goes",
          not s.may() and s.state.record(a.id).state == pc.DROPPED)


def test_plan_d_adopt():
    from app import plans
    s = Sim(_plan("- parallel: 3", "- parallel: 2"))
    pc = s.pc
    s.run()
    s.finish(API)
    old = s.state.plan

    def text(a, b):
        assert a in old.source, a
        return plans.parse(old.source.replace(a, b, 1)).plan
    later = text("Add the agent", "Add an agent")
    check("plan engine: a plan changes only while paused",
          s.click(pc.ADOPT, plan=later) != "")
    s.click(pc.PAUSE)
    for name, plan in (
            ("the target", text("target: main", "target: next")),
            ("a merged stage", text("Expose search(", "Offer search(")),
            ("a started task", text("Connect the menu", "Join the menu")),
            ("a started task's reviewers",
             reviewed_by(old, PANEL, ["lead"]).plan),
            ("a started task's model",
             text("claude-opus-5-6 / high", "claude-opus-5-6 / low")),
            ("the decisions an agent works by",
             text("Show newest first.", "Show oldest first.")),
            ("the goal an agent works by", text("Find text", "Find words")),
            ("the pass line an agent works by",
             text("Open a result and filter", "Open one and filter")),
            ("a started task's place", plans.parse(old.source.replace(
                "### Task search-panel", "### Task other").replace(
                "### Task integration-tests", "### Task search-panel"
            )).plan)):
        before = s.state
        check(f"plan engine: a running plan can't change {name}",
              plan is not None and s.click(pc.ADOPT, plan=plan) != ""
              and s.state == before)
    check("plan engine: a new plan needs its own check",
          s.click(pc.ADOPT, plan=later, readiness=pc.Readiness(
              old.revision)) != "")
    new = reviewed_by(old, CACHE, ["lead"]).plan
    new = plans.parse(new.source.replace("- parallel: 2", "- parallel: 3")
                      .replace("### Task help-and-shortcuts",
                               "### Task help")).plan
    check("plan engine: tasks that did not start may change",
          s.click(pc.ADOPT, plan=new) == "" and s.state.plan == new
          and [t.id for t in s.state.tasks] == [t.id for t in new.tasks]
          and s.state.status == pc.PAUSED and not s.may())
    s.click(pc.RESUME)
    s.run()
    check("plan engine: ...and the run goes on by the new plan",
          s.opened() == [API, PANEL, FILTERS, CACHE])
    s.finish(PANEL, FILTERS, CACHE)
    s.finish(TESTS, "help")
    check("plan engine: ...to its end", s.state.status == pc.FINISHED
          and s.ships() == [1, 2, 3])

    s = Sim()
    s.run()
    s.click(pc.STOP_AFTER_STAGE)
    s.finish(API)
    check("plan engine: between two stages the decisions may change",
          s.state.status == pc.PAUSED and s.click(pc.ADOPT, plan=text(
              "Show newest first.", "Show oldest first.")) == "")


def test_plan_d_evidence():
    """What the report reads, and that a pull request is no proof."""
    s = Sim()
    pc = s.pc
    s.run()
    review = pc.Review("Claude", "a", 2, True)
    s.feed(pc.WorkFact(API, (review,), (pc.TestRun("t", True),), ("blue",)))
    t = s.state.task(API)
    check("plan engine: reviews, tests and choices are kept",
          t.rounds == 2 and t.tests[0].passed and t.choices == ("blue",))
    s.done(API)
    s.settle(API)
    pull = pc.PullRequest(7, "u", "merged", "a", "m")
    s.feed(pc.PullFact(1, pull), pc.PullFact(9, pull))
    s.run()
    check("plan engine: a merged pull request alone does not advance",
          s.state.stage(1).pull == pull and s.opened() == [API]
          and s.state.current().number == 1)
