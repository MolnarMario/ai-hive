"""Hive Plans, the engine: what happens next in a run.

    initial(plan, run_id, now)      a run nobody has started yet
    advance(state, inputs, now)     the next state, and what may be done now

Pure: no clock, no I/O, no Qt. plan_contracts.py describes the records and
the order in which the runtime saves, acts and reports. What is decided here:

INPUTS ONE BY ONE. Each input is taken in and followed through before the
next, so a batch gives what the same inputs give one at a time.

STARTED IS A CLAIM. The engine takes STARTED only for an action that may run
at that moment. After a pause, a blocker or a changed flag the record stays
as it was, so the runtime acts only when `state.record(id).state` is STARTED
after it fed that. Any other result is about something that was done, so it
counts even without a claim: ignoring it would do the thing twice.

STAGES. Only the first unmerged stage ever has work. Its tasks take the free
slots (Plan.parallel) in document order, and a slot no task of this stage
needs stays empty. While the run is held nothing new is planned, but facts
still count: agents finish, and a stage can land.

FINISHED WORK is what event_wait.DONE and auto_ship.plan take for it: a
verified "Task done" that is the lane's head, nothing uncommitted, its agent
idle. A read that began before the assignment went in is about something
else and is ignored.

SETTLING. Once every task is done the stage waits SETTLE_S with the same
flags, and then for one read of each lane that began after that. The reads
may come in separate calls, so each task keeps its own answer: `note` says
what a task waits for, and a DONE task with an empty note waits for nothing
more. A replaced flag starts the wait again for the whole stage. So does a
restart, since nobody watched the lanes meanwhile.

THE SHIP names the commits it was planned with. If one of them changes
before it was claimed, that ship is dropped and the next has a new id, so an
old Action can't be claimed with old work. Once claimed, only the target
having the commits (LaneFact.landed) moves the stage on.

ADOPT swaps the plan and leaves the run paused: going on is the user's
RESUME. An agent gets its assignment once, so nothing in it may change until
its work is merged, the goal and the decisions included. Between two stages
they may.
"""

from __future__ import annotations

from dataclasses import replace

from . import plan_contracts as pc
from .plan_contracts import (
    Action, ActionRecord, ActionResult, Blocker, BlockerFact, Interrupted,
    LaneFact, PullFact, Reconciled, RunState, StageRun, Step, TaskRun,
    UserIntent, WorkFact)
from .plans import Plan

NOTE_SLOT = "Waiting for a free agent slot"
NOTE_REST = "Done, waiting for the rest of the stage"
NOTE_SETTLING = "Done, checking that it stays so"

_OPEN_RUN = (pc.RUNNING, pc.PAUSED)
_NOT_BEGUN = (pc.T_WAITING, pc.T_QUEUED)


def initial(plan: Plan, run_id: str, now: float) -> RunState:
    return RunState(
        run_id, plan, tasks=tuple(TaskRun(t.id, t.agent) for t in plan.tasks),
        stages=tuple(StageRun(s.number) for s in plan.stages),
        created_at=now)


def advance(state: RunState, inputs, now: float) -> Step:
    refused = ""
    for item in inputs:
        if isinstance(item, UserIntent):
            state, refused = _intent(state, item, now)
        else:
            take = _TAKES.get(type(item))
            if take is not None:
                state = take(state, item, now)
        state = _follow(state, now)
    if not inputs:
        state = _follow(state, now)
    return Step(state, _runnable(state), refused)


# ------------------------------------------------------ changing a state ---

def _set_task(s: RunState, task_id: str, **changes) -> RunState:
    return replace(s, tasks=tuple(
        replace(t, **changes) if t.id == task_id else t for t in s.tasks))


def _set_stage(s: RunState, number: int, **changes) -> RunState:
    return replace(s, stages=tuple(
        replace(g, **changes) if g.number == number else g
        for g in s.stages))


def _set_record(s: RunState, action_id: str, state: str, now: float,
                detail: str = "") -> RunState:
    return replace(s, actions=tuple(
        replace(r, state=state, detail=detail, at=now)
        if r.action.id == action_id else r for r in s.actions))


def _unblock(s: RunState, over) -> RunState:
    return replace(s, blockers=tuple(b for b in s.blockers if not over(b)))


def _block(s: RunState, new: Blocker) -> RunState:
    """Add a blocker, or reword the one that is there."""
    def same(b):
        return ((b.kind, b.task, b.action_id)
                == (new.kind, new.task, new.action_id))
    if any(same(b) for b in s.blockers):
        return replace(s, blockers=tuple(
            replace(b, message=new.message) if same(b) else b
            for b in s.blockers))
    return replace(s, blockers=(*s.blockers, new))


def _tasks_of(s: RunState, number: int) -> tuple:
    stage = next(g for g in s.plan.stages if g.number == number)
    return tuple(s.task(t.id) for t in stage.tasks)


def _task_record(s: RunState, kind: str, t: TaskRun) -> ActionRecord | None:
    return s.record(pc.action_id(s.run_id, kind, t.id, t.attempt))


def _ship_record(s: RunState, stage: StageRun) -> ActionRecord | None:
    return s.record(pc.action_id(s.run_id, pc.SHIP_STAGE, stage.number,
                                 stage.attempt))


def _is(record: ActionRecord | None, *states) -> bool:
    return record is not None and record.state in states


def _plan_action(s: RunState, kind: str, stage: int, now: float,
                 task: str = "", attempt: int = 1, work: tuple = ()
                 ) -> RunState:
    action = Action(pc.action_id(s.run_id, kind, task or stage, attempt),
                    kind, stage, task, attempt, work)
    return replace(s, actions=(*s.actions, ActionRecord(action, at=now)))


# --------------------------------------------------- what follows by itself ---

def _follow(s: RunState, now: float) -> RunState:
    s = _statuses(s)
    s = _merge_stage(s, now)
    s = _settle(s, now)
    if s.current() is None:
        if s.status in _OPEN_RUN:
            s = replace(s, status=pc.FINISHED, finished_at=now, blockers=(),
                        stop_after_stage=False)
        return s
    return s if s.holding else _plan_next(s, now)


def _statuses(s: RunState) -> RunState:
    """What the blockers and the finished actions make of the tasks at work."""
    messages = {}
    for b in s.blockers:
        messages.setdefault(b.task, b.message)
    for t in s.tasks:
        if t.status not in (*pc.T_ACTIVE, pc.T_DONE):
            continue
        if t.id in messages:
            s = _set_task(s, t.id, status=pc.T_BLOCKED, note=messages[t.id])
        elif t.status in (pc.T_BLOCKED, pc.T_STARTING):
            if t.commit:
                status, note = pc.T_DONE, NOTE_REST
            elif _is(_task_record(s, pc.SEND_TASK, t), pc.DONE):
                status, note = pc.T_WORKING, ""
            else:
                status, note = pc.T_STARTING, ""
            s = _set_task(s, t.id, status=status, note=note)
    return s


def _merge_stage(s: RunState, now: float) -> RunState:
    """The stage is over once the target has the work of all its tasks."""
    stage = s.current()
    if stage is None or any(t.status != pc.T_MERGED
                            for t in _tasks_of(s, stage.number)):
        return s
    ship = _ship_record(s, stage)
    if _is(ship, pc.STARTED, pc.UNSURE, pc.FAILED):
        s = _set_record(s, ship.action.id, pc.DONE, now)    # the proof
    elif _is(ship, pc.PLANNED):
        s = _set_record(s, ship.action.id, pc.DROPPED, now,
                        "The work was merged already.")
    ship_id = ship.action.id if ship else None
    s = _unblock(s, lambda b: b.kind == pc.B_SHIP
                 or (b.action_id and b.action_id == ship_id))
    s = _set_stage(s, stage.number, status=pc.S_MERGED, finished_at=now)
    if s.stop_after_stage:
        s = replace(s, stop_after_stage=False, status=(
            pc.PAUSED if s.status == pc.RUNNING else s.status))
    return s


def _done_notes(s: RunState, number: int, note: str) -> RunState:
    for t in _tasks_of(s, number):
        if t.status == pc.T_DONE:
            s = _set_task(s, t.id, note=note)
    return s


def _restart_settling(s: RunState, number: int, now: float) -> RunState:
    s = _set_stage(s, number, status=pc.S_SETTLING, settling_since=now)
    return _done_notes(s, number, NOTE_SETTLING)


def _settle(s: RunState, now: float) -> RunState:
    stage = s.current()
    if stage is None or s.status == pc.CANCELLED:
        return s
    done = all(t.status in (pc.T_DONE, pc.T_MERGED)
               for t in _tasks_of(s, stage.number))
    if done and stage.status == pc.S_ACTIVE:
        return _restart_settling(s, stage.number, now)
    if not done and stage.status == pc.S_SETTLING:
        s = _set_stage(s, stage.number, status=pc.S_ACTIVE,
                       settling_since=0.0)
        return _done_notes(s, stage.number, NOTE_REST)
    return s


def _work(s: RunState, number: int) -> tuple:
    return tuple((t.id, t.commit) for t in _tasks_of(s, number))


def _settled(s: RunState, stage: StageRun) -> bool:
    return stage.status == pc.S_SETTLING and all(
        t.status == pc.T_MERGED or (t.status == pc.T_DONE and not t.note)
        for t in _tasks_of(s, stage.number))


def _plan_next(s: RunState, now: float) -> RunState:
    """New actions for the current stage. Only while nothing holds the run."""
    stage = s.current()
    n = stage.number
    if stage.status == pc.S_WAITING:
        s = _set_stage(s, n, status=pc.S_ACTIVE, started_at=now)
    active = sum(t.status in pc.T_ACTIVE for t in _tasks_of(s, n))
    for t in _tasks_of(s, n):
        if t.status in _NOT_BEGUN:
            if active < s.plan.parallel:
                active += 1
                s = _set_task(s, t.id, status=pc.T_STARTING, note="",
                              started_at=now)
                s = _plan_action(s, pc.OPEN_AGENT, n, now, t.id, t.attempt)
            else:
                s = _set_task(s, t.id, status=pc.T_QUEUED, note=NOTE_SLOT)
        elif (t.status == pc.T_STARTING
              and _is(_task_record(s, pc.OPEN_AGENT, t), pc.DONE)
              and _task_record(s, pc.SEND_TASK, t) is None):
            s = _plan_action(s, pc.SEND_TASK, n, now, t.id, t.attempt)
    stage = s.stage(n)
    if not _settled(s, stage):
        return s
    work, ship, attempt = _work(s, n), _ship_record(s, stage), stage.attempt
    if ship is not None:
        if ship.action.work == work:
            return s
        s = _set_record(s, ship.action.id, pc.DROPPED, now,
                        "The finished work changed before it was shipped.")
        attempt += 1
        s = _set_stage(s, n, attempt=attempt)
    return _plan_action(s, pc.SHIP_STAGE, n, now, attempt=attempt, work=work)


def _runnable(s: RunState) -> tuple:
    if s.holding:
        return ()
    stage = s.current()

    def may(a: Action) -> bool:
        return a.kind != pc.SHIP_STAGE or (
            _settled(s, stage) and a.work == _work(s, a.stage))
    return tuple(r.action for r in s.actions
                 if r.state == pc.PLANNED and may(r.action))


# ----------------------------------------------------------- the results ---

# record state -> the results that still say something new about it
_NEWS = {
    pc.PLANNED: (pc.STARTED, pc.HELD, pc.DONE, pc.FAILED, pc.UNSURE),
    pc.STARTED: (pc.HELD, pc.DONE, pc.FAILED, pc.UNSURE),
    pc.UNSURE: (pc.HELD, pc.DONE, pc.FAILED, pc.UNSURE),
}


def _result(s: RunState, got: ActionResult, now: float) -> RunState:
    record = s.record(got.action_id)
    if record is None:
        return s
    a, outcome, detail = record.action, got.outcome, got.detail
    if record.state == pc.DONE and outcome == pc.DONE:
        return _learn_session(s, a, got.agent)
    if outcome not in _NEWS.get(record.state, ()):
        return s
    if outcome == pc.STARTED and a not in _runnable(s):
        return s
    if outcome == pc.DONE and a.kind == pc.OPEN_AGENT:
        if got.agent is None:
            outcome = pc.UNSURE
            detail = "AI Hive does not know which agent it opened."
        else:
            s = _set_task(s, a.task, agent=got.agent)
    if outcome == pc.HELD:
        return _held(s, record, detail, now)
    if outcome == record.state:
        detail = detail or record.detail
    if (record.state, record.detail) != (outcome, detail):
        s = _set_record(s, a.id, outcome, now, detail)
    if a.kind == pc.SHIP_STAGE:
        s = _shipping(s, a)
    if outcome in (pc.FAILED, pc.UNSURE):
        return _block_action(s, a, outcome, detail, now)
    if outcome == pc.DONE:
        s = _learn_session(s, a, got.agent)
        s = _unblock(s, lambda b: b.action_id == a.id
                     and b.kind == pc.B_ACTION)
    return s


def _learn_session(s: RunState, a: Action, agent) -> RunState:
    """A conversation gets its id with the first turn, so it may come late."""
    t = s.task(a.task) if a.task else None
    if (a.kind == pc.SEND_TASK and agent is not None and t is not None
            and t.attempt == a.attempt and t.agent is not None
            and t.agent.uid == agent.uid and not t.agent.session):
        s = _set_task(s, t.id, agent=agent)
    return s


def _held(s: RunState, record: ActionRecord, detail: str, now: float
          ) -> RunState:
    """It certainly did not happen, so it is planned again."""
    a = record.action
    state = pc.DROPPED if s.status == pc.CANCELLED else pc.PLANNED
    if (record.state, record.detail) != (state, detail):
        s = _set_record(s, a.id, state, now, detail)
    if a.kind == pc.SHIP_STAGE and record.state != pc.PLANNED:
        # the lanes were not looked at while it was under way
        for t in _tasks_of(s, a.stage):
            if t.status == pc.T_SHIPPING:
                s = _set_task(s, t.id, status=pc.T_DONE, note=NOTE_SETTLING)
        s = _set_stage(s, a.stage, status=pc.S_SETTLING)
    return _unblock(s, lambda b: b.action_id == a.id
                    and b.kind == pc.B_ACTION)


def _shipping(s: RunState, a: Action) -> RunState:
    for task_id, commit in a.work:
        if s.task(task_id).status != pc.T_MERGED:
            s = _set_task(s, task_id, status=pc.T_SHIPPING, commit=commit,
                          note="")
    return _set_stage(s, a.stage, status=pc.S_SHIPPING)


def _block_action(s: RunState, a: Action, outcome: str, detail: str,
                  now: float) -> RunState:
    if s.status not in _OPEN_RUN:
        return s
    what = {pc.OPEN_AGENT: f"open the agent for {a.task}",
            pc.SEND_TASK: f"send {a.task} its assignment",
            pc.SHIP_STAGE: f"ask the integrator to ship stage {a.stage}",
            }[a.kind]
    if outcome == pc.FAILED:
        parts = (f"AI Hive could not {what}.", detail,
                 "Retry it once that is fixed.")
    elif a.kind == pc.OPEN_AGENT:
        parts = (f"AI Hive can't tell whether it did {what}.", detail,
                 "Look for that agent, then retry.")
    else:
        parts = (f"AI Hive can't tell whether it did {what}.", detail,
                 "Check the conversation, then confirm it or retry.")
    return _block(s, Blocker(pc.B_ACTION, " ".join(filter(None, parts)),
                             a.task, a.id, now))


# ------------------------------------------------------------- the facts ---

def _unfinished(f: LaneFact) -> str | None:
    """Why the lane's work is not finished, "" when there is no flag yet,
    None when it is finished."""
    if not f.done:
        return ""
    if f.head and f.head != f.done:
        return "Has commits after its \"Task done\""
    if f.done_issues:
        return f"\"Task done\" is not verified: {'; '.join(f.done_issues)}"
    if f.dirty:
        return "Done, but with uncommitted changes"
    if f.working:
        return "Done, still working"
    return None


def _lane(s: RunState, f: LaneFact, now: float) -> RunState:
    t, stage = s.task(f.task), s.current()
    if (t is None or stage is None or t not in _tasks_of(s, stage.number)
            or t.status in (*_NOT_BEGUN, pc.T_MERGED)):
        return s
    sent = _task_record(s, pc.SEND_TASK, t)
    if not _is(sent, pc.DONE) or f.read_at < sent.at:
        return s
    if f.ok and t.commit and f.landed == t.commit:
        s = _unblock(s, lambda b: b.task == t.id)
        return _set_task(s, t.id, status=pc.T_MERGED, note="",
                         landed_in=f.landed_in, finished_at=now)
    if t.status == pc.T_SHIPPING or s.status not in _OPEN_RUN:
        return s
    settling = stage.status == pc.S_SETTLING
    if settling and f.read_at < stage.settling_since:
        return s
    if not f.ok:
        # says nothing, so it can't stand for the read a ship needs
        return (_set_task(s, t.id, note=NOTE_SETTLING)
                if settling and t.status == pc.T_DONE else s)
    why = _unfinished(f)
    blocked = t.status == pc.T_BLOCKED      # keeps its status and its note
    if why is not None:
        if blocked:
            return _set_task(s, t.id, commit="")
        return _set_task(
            s, t.id, commit="", note=why,
            status=pc.T_REVIEWING if f.reviewing else pc.T_WORKING)
    if blocked:
        return _set_task(s, t.id, commit=f.done)
    if t.status != pc.T_DONE:
        return _set_task(s, t.id, status=pc.T_DONE, commit=f.done,
                         note=NOTE_REST)
    if t.commit != f.done:
        s = _set_task(s, t.id, commit=f.done)
        return _restart_settling(s, stage.number, now) if settling else s
    if settling and f.read_at >= stage.settling_since + pc.SETTLE_S:
        return _set_task(s, t.id, note="")
    return s


def _blocker(s: RunState, fact: BlockerFact, now: float) -> RunState:
    b = fact.blocker
    record = s.record(b.action_id) if b.action_id else None
    if fact.cleared:
        if b.kind == pc.B_ACTION and _is(record, pc.FAILED, pc.UNSURE):
            return s            # only evidence or the user settles it
        return _unblock(s, lambda x: (x.kind, x.task, x.action_id)
                        == (b.kind, b.task, b.action_id))
    if s.status not in _OPEN_RUN:
        return s
    if b.action_id and (record is None or record.state == pc.DROPPED):
        return s
    if b.task:
        t = s.task(b.task)
        if t is None or t.status in (*_NOT_BEGUN, pc.T_MERGED):
            return s
    return _block(s, b if b.since else replace(b, since=now))


def _facts_of_work(s: RunState, f: WorkFact, now: float) -> RunState:
    t = s.task(f.task)
    if t is None or t.agent is None:
        return s
    return _set_task(s, t.id, reviews=f.reviews, tests=f.tests,
                     choices=f.choices)


def _pull(s: RunState, f: PullFact, now: float) -> RunState:
    return _set_stage(s, f.stage, pull=f.pull)


def _interrupted(s: RunState, _item, now: float) -> RunState:
    s = replace(s, recovering=True)
    for r in s.actions:
        if r.state == pc.STARTED:
            s = _result(s, ActionResult(
                r.action.id, pc.UNSURE,
                "AI Hive closed while it was under way."), now)
    stage = s.current()
    if stage is not None and stage.status == pc.S_SETTLING:
        s = _restart_settling(s, stage.number, now)
    elif stage is not None and stage.status == pc.S_SHIPPING:
        # for a ship that turns out not to have happened
        s = _set_stage(s, stage.number, settling_since=now)
    return s


def _reconciled(s: RunState, _item, now: float) -> RunState:
    for r in s.actions:
        if r.state == pc.UNSURE and not any(
                b.action_id == r.action.id for b in s.blockers):
            s = _block_action(s, r.action, pc.UNSURE, r.detail, now)
    return replace(s, recovering=False)


_TAKES = {ActionResult: _result, LaneFact: _lane, BlockerFact: _blocker,
          WorkFact: _facts_of_work, PullFact: _pull,
          Interrupted: _interrupted, Reconciled: _reconciled}


# ----------------------------------------------------------- the intents ---

def _intent(s: RunState, i: UserIntent, now: float) -> tuple:
    """(state, why it was refused). A refused intent changes nothing."""
    act = _INTENTS.get(i.kind)
    if act is None:
        return s, "That does not change the run."
    if s.status == pc.FINISHED:
        return s, "The plan is finished."
    if s.status == pc.CANCELLED:
        return s, "The plan was cancelled."
    if i.kind in pc.GATED:
        plan = i.plan if i.kind == pc.ADOPT else s.plan
        if plan is None:
            return s, "There is no plan to go on with."
        if i.readiness is None or i.readiness.revision != plan.revision:
            return s, "The plan was not checked yet. Run the checks again."
        if not i.readiness.ready:
            return s, i.readiness.blockers[0].message
    got = act(s, i, now)
    return (s, got) if isinstance(got, str) else (got, "")


# Each returns the new state, or why not.

def _start(s, i, now):
    if s.status != pc.READY:
        return "The plan was started already."
    return replace(s, status=pc.RUNNING, started_at=now)


def _pause(s, i, now):
    if s.status != pc.RUNNING:
        return "The plan is not running."
    return replace(s, status=pc.PAUSED)


def _resume(s, i, now):
    if s.status == pc.READY:
        return "The plan was not started yet."
    if s.status == pc.PAUSED:       # a stop after this stage still stands
        return replace(s, status=pc.RUNNING)
    if s.stop_after_stage:
        return replace(s, stop_after_stage=False)
    return "The plan is running already."


def _stop_after_stage(s, i, now):
    if s.status != pc.RUNNING:
        return "The plan is not running."
    if s.stop_after_stage:
        return "The plan stops after this stage already."
    return replace(s, stop_after_stage=True)


def _cancel(s, i, now):
    for r in s.actions:
        if r.state == pc.PLANNED:
            s = _set_record(s, r.action.id, pc.DROPPED, now,
                            "The plan was cancelled.")
    return replace(s, status=pc.CANCELLED, finished_at=now,
                   stop_after_stage=False)


def _confirm(s, i, now):
    record = s.record(i.action_id)
    if not _is(record, pc.UNSURE):
        return "There is nothing to confirm."
    if record.action.kind == pc.OPEN_AGENT:
        return ("AI Hive does not know which agent it opened. Retry it to "
                "open a new one.")
    return _result(s, ActionResult(i.action_id, pc.DONE), now)


def _retry(s, i, now):
    if s.recovering:
        return "AI Hive is still checking what happened before it closed."
    if i.task:
        return _retry_task(s, i, now)
    return _retry_ship(s, i, now)


def _reassign(s, i, now):
    if s.plan.profile(i.profile) is None:
        return "Pick one of the plan's profiles."
    if not i.task:
        return "Pick the task to reassign."
    return _retry(s, i, now)


def _drop_attempt(s, records, now):
    for r in records:
        if _is(r, pc.PLANNED, pc.FAILED, pc.UNSURE):
            s = _set_record(s, r.action.id, pc.DROPPED, now,
                            "Replaced by a new attempt.")
    return s


def _retry_task(s, i, now):
    t = s.task(i.task)
    if t is None:
        return "The plan has no such task."
    if t.status in _NOT_BEGUN:
        return f"{t.id} has not started yet."
    if t.status not in pc.T_ACTIVE:
        return f"{t.id} is done already."
    records = [_task_record(s, kind, t)
               for kind in (pc.OPEN_AGENT, pc.SEND_TASK)]
    if any(_is(r, pc.STARTED) for r in records):
        return f"{t.id} is being started right now. Try again in a moment."
    s = _drop_attempt(s, records, now)
    s = _unblock(s, lambda b: b.task == t.id)
    profile = i.profile if i.kind == pc.REASSIGN else t.profile
    return replace(s, tasks=tuple(
        TaskRun(t.id, profile, pc.T_QUEUED, t.attempt + 1)
        if x.id == t.id else x for x in s.tasks))


def _retry_ship(s, i, now):
    stage = s.current()
    if (stage is None or stage.number != i.stage
            or stage.status != pc.S_SHIPPING):
        return "That stage is not being shipped."
    ship = _ship_record(s, stage)
    if _is(ship, pc.STARTED):
        return "The integrator is being asked right now. Try again in a " \
               "moment."
    if _is(ship, pc.DONE) and not any(not b.task for b in s.blockers):
        return "The integrator is still shipping this stage."
    s = _drop_attempt(s, [ship], now)
    s = _unblock(s, lambda b: b.kind == pc.B_SHIP
                 or b.action_id == ship.action.id)
    for t in _tasks_of(s, stage.number):
        if t.status == pc.T_SHIPPING:
            s = _set_task(s, t.id, status=pc.T_DONE)
    s = _set_stage(s, stage.number, attempt=stage.attempt + 1)
    return _restart_settling(s, stage.number, now)


def _adopt(s, i, now):
    if s.status != pc.PAUSED:
        return "Pause the plan before you change it."
    new = i.plan
    if new.revision == s.plan.revision:
        return "This is the plan that is running."
    problem = _adopt_problem(s, new)
    if problem:
        return problem
    tasks = []
    for task in new.tasks:
        old, run = s.plan.task(task.id), s.task(task.id)
        if run is None:
            # its ids must be new, even if a task of this name ran before
            run = TaskRun(task.id, task.agent, attempt=1 + max(
                (r.action.attempt for r in s.actions
                 if r.action.task == task.id), default=0))
        elif run.status in _NOT_BEGUN:
            keep = task.agent == old.agent and new.profile(run.profile)
            run = replace(run, status=pc.T_WAITING, note="",
                          profile=run.profile if keep else task.agent)
        tasks.append(run)
    return replace(s, plan=new, tasks=tuple(tasks), stages=tuple(
        s.stage(g.number) or StageRun(g.number) for g in new.stages))


def _adopt_problem(s: RunState, new: Plan) -> str:
    """Why `new` can't take over: it changes what was already done or given
    to an agent."""
    old = s.plan
    if new.target != old.target:
        return "A running plan can't change its target branch."
    after = {g.number: g for g in new.stages}
    begun = {t.id for t in s.tasks if t.status not in _NOT_BEGUN}
    for g in old.stages:
        status = s.stage(g.number).status
        if (status in (pc.S_SHIPPING, pc.S_MERGED)
                and after.get(g.number) != g):
            return (f"Stage {g.number} is merged or being shipped, so it "
                    "can't change.")
        there = after[g.number].tasks if g.number in after else ()
        if ([t.id for t in there if t.id in begun]
                != [t.id for t in g.tasks if t.id in begun]):
            return (f"Tasks of stage {g.number} already started, so they "
                    "can't be moved or removed.")
    for t in s.tasks:
        if t.id not in begun:
            continue
        task = old.task(t.id)
        if new.task(t.id) != task or any(
                new.profile(n) != old.profile(n)
                for n in (t.profile, task.agent, *task.reviewers)):
            return f"{t.id} already started, so it can't change."
        if (t.status != pc.T_MERGED
                and _shared_text(old, t.id) != _shared_text(new, t.id)):
            return (f"{t.id} is at work with the goal, decisions and stage "
                    "text it was given. Change those once its stage is "
                    "merged: resume, then pick Stop after stage.")
    return ""


def _shared_text(plan: Plan, task_id: str) -> tuple:
    """What a task's assignment says besides the task itself. The agent got
    it once, so another text would never reach it."""
    g = plan.stage_of(task_id)
    return plan.goal, plan.decisions, g.name, g.passes, g.text


_INTENTS = {pc.START: _start, pc.PAUSE: _pause, pc.RESUME: _resume,
            pc.STOP_AFTER_STAGE: _stop_after_stage, pc.CANCEL: _cancel,
            pc.RETRY: _retry, pc.REASSIGN: _reassign,
            pc.CONFIRM: _confirm, pc.ADOPT: _adopt}
