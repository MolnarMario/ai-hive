"""Hive Plans, storage and recovery: a workspace's plan and its run in the
session file, and what to make of a run AI Hive was closed in.

    SessionPlanStore    load, save_plan, save_run (plan_contracts.PlanStore)
    encode, decode      a RunState as JSON-safe records and back
    reconcile           evidence about interrupted actions, as engine inputs

WHERE IT LIVES. In the workspace's own record in session.json, under "plan"
(Workspace.plan holds the same JSON): the user's Markdown, the revision they
approved, and the run. So a plan is saved, backed up and recovered with its
agents. The key is optional and read with a default, so SESSION_VERSION
stays as it is. An older build drops it on its next save.

A SAVE IS TRUE ONLY ONCE IT REACHED THE DISK. The runtime saves STARTED
before it does anything, and does nothing after a False. `save` is therefore
MainWindow._save_now, never the debounced one. After a False the new record
stays in memory and `dirty` asks for another try: a STARTED that gets out
late can only make AI Hive check once too often, while an old record written
after the effect would do it twice. Only a run's FIRST save is taken back:
the user is told nothing started, so no later save may start it.

NOTHING IS GUESSED. decode() takes a record only as a whole: every field
there, none it doesn't know, each of its type, and the run matching its own
plan. A record that lost a blocker or an action must not go on as if there
had been none. So a new field in one of plan_contracts' state records needs
a FORMAT bump and a migration here. save_run() reads its record back before
it counts, so a run that could not be loaded again never replaces one that
can.

AN UNREADABLE RUN is reported (StoredPlan.problem) and its raw record stays.
A new run moves it to "kept" instead of writing over it.

Qt-free.
"""

from __future__ import annotations

import functools
import math
from dataclasses import fields, is_dataclass
from typing import get_args, get_type_hints

from . import plan_contracts as pc
from . import plans
from .plan_contracts import (
    Action, ActionRecord, ActionResult, Blocker, PullRequest, Reconciled,
    Review, RunState, StageRun, StoredPlan, TaskRun, TestRun)
from .plans import Plan

FORMAT = 1

_PAIR = "a pair of texts"
# what the records' tuples hold, which their annotations don't say
_ITEMS = {
    (RunState, "tasks"): TaskRun,
    (RunState, "stages"): StageRun,
    (RunState, "actions"): ActionRecord,
    (RunState, "blockers"): Blocker,
    (TaskRun, "reviews"): Review,
    (TaskRun, "tests"): TestRun,
    (TaskRun, "choices"): str,
    (PullRequest, "reviews"): Review,
    (PullRequest, "tests"): TestRun,
    (Action, "work"): _PAIR,
    (Review, "ignored"): _PAIR,
}
# the words these fields take
_WORDS = {
    (RunState, "status"): (pc.READY, pc.RUNNING, pc.PAUSED, pc.FINISHED,
                           pc.CANCELLED),
    (TaskRun, "status"): (pc.T_WAITING, pc.T_QUEUED, pc.T_STARTING,
                          pc.T_WORKING, pc.T_REVIEWING, pc.T_DONE,
                          pc.T_SHIPPING, pc.T_MERGED, pc.T_BLOCKED),
    (StageRun, "status"): (pc.S_WAITING, pc.S_ACTIVE, pc.S_SETTLING,
                           pc.S_SHIPPING, pc.S_MERGED),
    (Action, "kind"): pc.ACTION_KINDS,
    (ActionRecord, "state"): (pc.PLANNED, pc.STARTED, pc.DONE, pc.FAILED,
                              pc.UNSURE, pc.DROPPED),
    (Blocker, "kind"): pc.BLOCKER_KINDS,
}


# ------------------------------------------------------------- the record ---

def encode(state: RunState) -> dict:
    return {"format": FORMAT, **_out(state)}


def decode(data) -> RunState | None:
    try:
        return _decode(data)
    except _Unreadable:
        return None


class _Unreadable(ValueError):
    """Says which part of a record can't be read."""


def _out(value):
    if isinstance(value, Plan):
        return value.source         # its Markdown says it all (plans.parse)
    if is_dataclass(value):
        return {f.name: _out(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, tuple):
        return [_out(v) for v in value]
    return value


def _decode(data) -> RunState:
    if not isinstance(data, dict):
        raise _Unreadable("it is not a record")
    if data.get("format") != FORMAT:
        raise _Unreadable(f"it has format {data.get('format')!r}")
    run = _record(RunState, {k: v for k, v in data.items() if k != "format"},
                  "run")
    if [t.id for t in run.tasks] != [t.id for t in run.plan.tasks]:
        raise _Unreadable("its tasks are not the plan's")
    if [s.number for s in run.stages] != [s.number for s in run.plan.stages]:
        raise _Unreadable("its stages are not the plan's")
    actions = [r.action for r in run.actions]
    if (len({a.id for a in actions}) != len(actions)
            or any(a.id != pc.action_id(run.run_id, a.kind, a.task or a.stage,
                                        a.attempt) for a in actions)):
        raise _Unreadable("its action ids don't fit")
    return run


@functools.cache
def _hints(cls) -> dict:
    return get_type_hints(cls)


# a run keeps one text for hours and is read back on every save
@functools.lru_cache(maxsize=8)
def _plan(source: str) -> Plan | None:
    return plans.parse(source).plan


def _record(cls, data, where: str):
    names = [f.name for f in fields(cls)]
    if not isinstance(data, dict) or set(data) != set(names):
        raise _Unreadable(f"{where} has other fields")
    out = {}
    for name in names:
        value, at = data[name], f"{where}.{name}"
        kind = _hints(cls)[name]
        if kind is tuple:
            if not isinstance(value, list):
                raise _Unreadable(f"{at} is not a list")
            item = _ITEMS[cls, name]
            value = tuple(_value(item, v, at) for v in value)
        else:
            value = _value(kind, value, at)
        if value not in _WORDS.get((cls, name), (value,)):
            raise _Unreadable(f"{at} is {value!r}")
        out[name] = value
    return cls(**out)


def _value(kind, value, where: str):
    if type(None) in get_args(kind):
        if value is None:
            return None
        kind = next(k for k in get_args(kind) if k is not type(None))
    if kind is _PAIR:
        if (isinstance(value, list) and len(value) == 2
                and all(isinstance(v, str) for v in value)):
            return tuple(value)
    elif kind is Plan:
        plan = _plan(value) if isinstance(value, str) else None
        if plan is not None:
            return plan
    elif is_dataclass(kind):
        return _record(kind, value, where)
    elif kind is float:
        if (isinstance(value, (int, float)) and not isinstance(value, bool)
                and math.isfinite(value)):
            return value
    elif type(value) is kind:
        return value
    raise _Unreadable(f"{where} can't be read")


# -------------------------------------------------------------- the store ---

class SessionPlanStore:
    """The plans of `manager`'s workspaces. `save()` writes the session now
    and says whether it reached the disk (MainWindow._save_now)."""

    def __init__(self, manager, save):
        self._manager = manager
        self._save = save

    def load(self, ws_id: str) -> StoredPlan | None:
        ws = self._manager.workspace(ws_id)
        if ws is None or not ws.plan:
            return None
        kept = _parts(ws.plan)
        run, why = None, ""
        if kept["run"] is not None:
            try:
                run = _decode(kept["run"])
            except _Unreadable as e:
                why = str(e)
        elif not isinstance(ws.plan, dict):
            why = "the plan is not a record"
        if why:
            self._manager._audit(f"PLAN-LOAD-FAIL ws={ws_id} {why}")
        return StoredPlan(kept["source"], kept["approved"], run, why and (
            "AI Hive could not read the saved progress of this plan, so it "
            "will not go on with it. The record is kept in the session file. "
            "Look at the agents it opened and at its last pull request "
            "before you start the plan again."))

    def save_plan(self, ws_id: str, source: str, approved: str) -> bool:
        return self._put(ws_id, source=source, approved=approved)

    def save_run(self, ws_id: str, run: RunState) -> bool:
        try:
            record = encode(run)
            if _decode(record) != run:
                raise _Unreadable("it reads back as another run")
        except Exception as e:  # noqa: BLE001 - never silent, never half
            self._manager._audit(
                f"SAVE-FAIL plan run ws={ws_id} {type(e).__name__}: {e}")
            return False
        return self._put(ws_id, run=record)

    def _put(self, ws_id: str, **changes) -> bool:
        ws = self._manager.workspace(ws_id)
        if ws is None:
            return False
        parts = _parts(ws.plan)
        old = parts["run"]
        if "run" in changes and old is not None and decode(old) is None:
            parts["kept"] = [*parts["kept"], old]
        before, ws.plan = ws.plan, {**parts, **changes}
        if self._save():
            return True
        if "run" in changes and changes["run"]["run_id"] != (
                old.get("run_id") if isinstance(old, dict) else None):
            ws.plan = before
        self._manager.dirty.emit()
        return False


def _parts(raw) -> dict:
    """The workspace's record with every part there. What has no place in it
    goes to "kept"."""
    known = raw if isinstance(raw, dict) else {}
    source, approved = known.get("source"), known.get("approved")
    kept = known.get("kept")
    out = {**known,
           "source": source if isinstance(source, str) else "",
           "approved": approved if isinstance(approved, str) else "",
           "run": known.get("run"),
           "kept": kept if isinstance(kept, list) else []}
    if raw and not isinstance(raw, dict):
        out["kept"] = [raw]
    return out


# --------------------------------------------------------------- recovery ---

def reconcile(state: RunState, evidence) -> tuple:
    """What the evidence says about each action that was under way, then
    Reconciled(). One source that can't tell takes nothing from another that
    can. Two that disagree, about whether it happened or about which agent
    it was, leave it UNSURE: a wrong guess does it twice or never."""
    out = []
    for record in state.actions:
        if record.state not in (pc.STARTED, pc.UNSURE):
            continue
        about = [e for e in evidence if e.action_id == record.action.id]
        said = {e.happened for e in about if e.happened is not None}
        agents = [e.agent for e in about if e.happened and e.agent]
        if len(said) > 1 or len({a.uid for a in agents}) > 1:
            outcome, detail = pc.UNSURE, "What AI Hive found disagrees."
            detail = _details(about, detail)
        else:
            outcome = (pc.UNSURE if not said else
                       pc.DONE if said.pop() else pc.HELD)
            detail = _details(about)
        # the one that knows the conversation says more
        agent = next((a for a in agents if a.session),
                     agents[0] if agents else None)
        out.append(ActionResult(record.action.id, outcome, detail,
                                agent if outcome == pc.DONE else None))
    return (*out, Reconciled())


def _details(about, *first) -> str:
    return " ".join(dict.fromkeys(
        filter(None, (*first, *(e.detail for e in about)))))
