"""Hive Plans, the runtime: keeps one workspace's plan and run, and is the
only caller of plan_engine.advance and of a dispatcher.

    load(ws_id)      what the workspace keeps. A run that was going is taken up
                     again, but nothing acts before the first tick
    approve(plan)    the user read this very revision and approved it
    readiness(plan)  the checks, made now
    submit(intent)   one click. "" when it was taken, else why not
    tick()           look at the lanes and agents, then do what may be done

One PlanRuntime per workspace, so a run in a hidden workspace goes on. The
owner calls tick() about once a second and after it has restored the agents:
the first tick after a restart asks the dispatcher what happened, and an agent
that is not back yet would read as one that was never opened.

WHAT IT DECIDES: nothing about the plan. The engine says what may happen, the
dispatcher does it, and this keeps the order plan_contracts asks for (NOTHING
HAPPENS TWICE): claim, save, act, record, save. A save that did not reach the
disk means nothing is done, and it is tried again after SAVE_RETRY_S.

A dispatcher may offer hold(action, state), asked before the claim: a wait
that passes by itself then costs no save. One that only turned up while the
action was under way comes back as HELD, and is left alone for HOLD_S.

THE GATED CLICKS (plan_contracts.GATED) get a check made after the click, never
the one the board shows. Only this adds the two facts no dispatcher can know:
the revision the user approved, and that no other run is active here.

THE OTHER CLICKS (VIEW_INTENTS) change no run. They leave through `view` for
the window: showing an assignment, a terminal or a diff, and the model
picker, whose new plan goes through approve() like any other. During a run an
ADOPT follows.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import replace

from PySide6.QtCore import QObject, Signal

from .. import plan_contracts as pc
from .. import plan_engine, plan_preflight, plans

SAVE_RETRY_S = 15.0
HOLD_S = 5.0
_GOING = (pc.RUNNING, pc.PAUSED)
NOT_SAVED = ("AI Hive could not save the plan, so nothing was started. Check "
             "the disk, then try again.")


def _reconcile(state, evidence) -> tuple:
    from .. import plan_store
    return plan_store.reconcile(state, evidence)


class _Report:
    """What perform() calls with its result. Counts once. wanted() says
    whether the action may still go out, for one that had to wait for the lane
    queue: the user may have pressed Pause meanwhile."""

    def __init__(self, runtime, action_id: str):
        self.runtime, self.action_id, self.said = runtime, action_id, False

    def __call__(self, result) -> None:
        if not self.said:
            self.said = True
            self.runtime._reported(self.action_id, result)

    def wanted(self) -> bool:
        s = self.runtime.state
        record = s.record(self.action_id) if s is not None else None
        return (record is not None and record.state == pc.STARTED
                and s.status == pc.RUNNING and not s.recovering)


class PlanRuntime(QObject):
    changed = Signal(object)        # the new RunState
    view = Signal(object)           # a UserIntent of VIEW_INTENTS

    def __init__(self, store, dispatcher, parent=None, *, clock=time.time,
                 reconcile=_reconcile):
        super().__init__(parent)
        self._store = store
        self._dispatcher = dispatcher
        self._clock = clock
        self._reconcile = reconcile
        self._ws_id = ""
        self._stored = None
        self._approved = ""         # the revision, "" = none
        self._plan = None           # ...and that plan, when it is known
        self._problem = ""          # a saved run that could not be read
        self.state = None           # RunState
        self.seen = None            # the Capabilities of the last check
        self._unsaved = False
        self._save_after = 0.0
        self._held: dict = {}       # action id -> not before
        self._ticking = False

    # ------------------------------------------------- load and approve ---

    def load(self, ws_id: str):
        if self._ws_id:
            if ws_id != self._ws_id:
                raise ValueError("one PlanRuntime per workspace")
            return self._stored and replace(self._stored, run=self.state)
        self._ws_id = ws_id
        got = self._stored = self._store.load(ws_id)
        if got is None:
            return None
        self._approved, self._problem = got.approved, got.problem
        plan = plans.parse(got.source).plan if got.source else None
        if plan is not None and plan.revision == got.approved:
            self._plan = plan
        self.state = got.run
        if self._going():
            self._feed(pc.Interrupted())
        return got

    def approve(self, plan) -> str:
        if not self._ws_id:
            return "Open a workspace first."
        if plan.state != plans.FINAL:
            return "The plan is still a draft. Set state to final first."
        if not self._store.save_plan(self._ws_id, plan.source, plan.revision):
            return "AI Hive could not save the plan. Check the disk, then " \
                   "confirm it again."
        self._approved, self._plan, self._problem = plan.revision, plan, ""
        self._stored = replace(self._stored or pc.StoredPlan(),
                               source=plan.source, approved=plan.revision,
                               run=self.state, problem="")
        return ""

    def readiness(self, plan) -> pc.Readiness:
        mine = (self._going() and plan.revision == self.state.plan.revision)
        self.seen = self._dispatcher.capabilities(plan)
        caps = replace(
            self.seen,
            # a run was approved when it started. A newer plan the user
            # approved since says nothing about it
            approved_revision=plan.revision if mine else self._approved,
            no_active_plan=pc.Check(not self._problem, self._problem))
        return plan_preflight.check(plan, caps)

    def _going(self) -> bool:
        return self.state is not None and self.state.status in _GOING

    # ----------------------------------------------------------- the user ---

    def submit(self, intent) -> str:
        if intent.kind in pc.VIEW_INTENTS:
            self.view.emit(intent)
            return ""
        if intent.kind == pc.START:
            return self._start(intent)
        if self.state is None:
            return "The plan was not started yet."
        if intent.kind in pc.GATED:
            plan = intent.plan if intent.kind == pc.ADOPT else self.state.plan
            intent = replace(intent, readiness=(
                self.readiness(self._as_run(plan, intent))
                if plan is not None else None))
        refused = self._feed(intent).refused
        if not refused:
            self._held.clear()      # the user may have cleared what held it
        return refused

    def _as_run(self, plan, intent):
        """`plan` with each task on the profile it really runs on, the one a
        REASSIGN picks included. The same revision: a reviewer's profile that
        was never meant to do a task gets checked as one."""
        picked = {t.id: t.profile for t in self.state.tasks}
        if intent.kind == pc.REASSIGN:
            picked[intent.task] = intent.profile
        old = self.state.plan

        def agent(task):
            was, now = old.task(task.id), picked.get(task.id, "")
            return now if (was is not None and was.agent == task.agent
                           and plan.profile(now)) else task.agent
        return replace(plan, stages=tuple(
            replace(g, tasks=tuple(replace(t, agent=agent(t))
                                   for t in g.tasks)) for g in plan.stages))

    def _start(self, intent) -> str:
        if self._going():
            return "The plan was started already."
        if self._plan is None:
            return "Read the plan and confirm it first."
        plan, now = self._plan, self._clock()
        before = self.state
        run = plan_engine.initial(plan, uuid.uuid4().hex, now)
        step = plan_engine.advance(run, (replace(
            intent, plan=None, readiness=self.readiness(plan)),), now)
        if step.refused:
            return step.refused
        self.state = step.state
        if not self._save():
            self.state, self._unsaved = before, False
            return NOT_SAVED
        self._held.clear()
        self.changed.emit(self.state)
        return ""

    # ----------------------------------------------------------- the run ---

    def tick(self) -> None:
        # a dispatcher may pump events, and one look at a time is enough
        if self._ticking or self.state is None:
            return
        self._ticking = True
        try:
            if self._unsaved and self._clock() >= self._save_after:
                self._save()
            if not self._going():
                return
            if self.state.recovering:
                self._recover()
            self._feed(*self._dispatcher.facts(self.state))
            self._act()
        finally:
            self._ticking = False

    def _recover(self) -> None:
        self._feed(*self._reconcile(self.state,
                                    self._dispatcher.evidence(self.state)))

    def _act(self) -> None:
        """Each action that may run now, once per tick. What one of them
        changes decides about the next."""
        asked: set = set()
        while self._going():
            step = self._feed()
            action = next((a for a in step.actions if a.id not in asked
                           and self._clock() >= self._held.get(a.id, 0.0)),
                          None)
            if action is None:
                return
            asked.add(action.id)
            self._do(action)

    def _do(self, action) -> None:
        hold = getattr(self._dispatcher, "hold", None)
        why = hold(action, self.state) if hold is not None else ""
        if why:
            self._feed(pc.ActionResult(action.id, pc.HELD, why))
            return
        claimed = plan_engine.advance(self.state, (pc.ActionResult(
            action.id, pc.STARTED),), self._clock()).state
        if claimed.record(action.id).state != pc.STARTED:
            return
        self.state = claimed
        if not self._save():
            self._reported(action.id, pc.ActionResult(
                action.id, pc.HELD, "AI Hive could not save the plan"),
                SAVE_RETRY_S)
            return
        self.changed.emit(self.state)
        report = _Report(self, action.id)
        try:
            self._dispatcher.perform(action, self.state, report)
        except Exception as exc:  # noqa: BLE001 - it may have half happened
            report(pc.ActionResult(action.id, pc.UNSURE,
                                   f"Something went wrong: {exc!r}."))

    def _reported(self, action_id: str, result, wait: float = HOLD_S) -> None:
        if result.outcome == pc.HELD:
            self._held[action_id] = self._clock() + wait
        self._feed(result)

    def _feed(self, *inputs) -> pc.Step:
        """Take the inputs in, and save when they changed anything. Without
        any, only the clock moved."""
        step = plan_engine.advance(self.state, inputs, self._clock())
        if step.state != self.state:
            self.state = step.state
            self._save()
            self.changed.emit(self.state)
        return step

    def _save(self) -> bool:
        ok = bool(self._store.save_run(self._ws_id, self.state))
        self._unsaved = not ok
        if not ok:
            self._save_after = self._clock() + SAVE_RETRY_S
        return ok
