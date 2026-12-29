"""Hive Plans, the report: a run as Markdown, for the user to read or paste.

    report(state, now)

It tells what RunState holds and adds nothing: where no test or review was
recorded it says so, since a merge alone proves neither. The first thing in
it is what the user can act on, then what each stage brought, then what is
left.

FIRST BLOCKER. A usage limit ends by itself at its reset, so it comes first
only when nothing else blocks the run.

Agents and imported files wrote most of the text. It is put on one line and
escaped, so a finding can't start a heading or load an image. Code in
backticks stays as it is.

Qt-free.
"""

from __future__ import annotations

import re
import time

from . import plan_contracts as pc
from .event_log import format_duration
from .plan_contracts import RunState

# the words widgets/plan_board.py uses
TASK_STATUS = {
    pc.T_WAITING: "Waiting", pc.T_QUEUED: "Queued",
    pc.T_STARTING: "Starting", pc.T_WORKING: "Working",
    pc.T_REVIEWING: "Reviewing", pc.T_DONE: "Verified",
    pc.T_SHIPPING: "Shipping", pc.T_MERGED: "Merged",
    pc.T_BLOCKED: "Blocked"}
STAGE_STATUS = {
    pc.S_WAITING: "Waiting", pc.S_ACTIVE: "In progress",
    pc.S_SETTLING: "Verified, ships in a moment", pc.S_SHIPPING: "Shipping",
    pc.S_MERGED: "Merged"}


def report(state: RunState, now: float) -> str:
    plan = state.plan
    parts = [f"# {_text(plan.title)}", _summary(state, now)]
    if state.status in (pc.RUNNING, pc.PAUSED):
        parts += _blockers(state)
    parts += ["## Results"]
    begun = [s for s in plan.stages
             if state.stage(s.number).status != pc.S_WAITING]
    for stage in begun:
        parts += _stage(state, stage, now)
    if not begun:
        parts.append("Nothing yet.")
    parts += ["## Remaining work", _remaining(state)]
    return "\n\n".join(parts) + "\n"


# ------------------------------------------------------------- the parts ---

def _status(s: RunState) -> str:
    if s.status == pc.RUNNING:
        if s.recovering:
            return ("On hold. AI Hive is checking what happened before it "
                    "closed.")
        if s.blockers:
            return "On hold until its blockers are settled."
        if s.stop_after_stage and s.current():
            return f"Running, pauses after stage {s.current().number}."
        return "Running."
    return {pc.READY: "Not started.",
            pc.PAUSED: "Paused. Resume it to go on.",
            pc.FINISHED: "Finished.",
            pc.CANCELLED: "Cancelled. What was merged stays merged."}[s.status]


def _summary(s: RunState, now: float) -> str:
    merged = sum(g.status == pc.S_MERGED for g in s.stages)
    tasks = sum(t.status == pc.T_MERGED for t in s.tasks)
    out = [f"**{_status(s)}**", "",
           f"- Merged: {merged} of {_count(len(s.stages), 'stage')}, "
           f"{tasks} of {_count(len(s.tasks), 'task')}"]
    if s.started_at:
        out.append(f"- Elapsed: {_span(s.started_at, s.finished_at, now)}, "
                   f"started {_when(s.started_at)}"
                   + (f", ended {_when(s.finished_at)}" if s.finished_at
                      else ""))
    out.append(f"- Target: {_text(s.plan.target)}")
    out.append(f"- Approved revision: {s.plan.revision[:12]}")
    return "\n".join(out)


def _blockers(s: RunState) -> list:
    rows = sorted(s.blockers, key=lambda b: b.kind == pc.B_LIMIT)
    out = []
    if rows:
        out += ["## Settle this first", _blocker(rows[0])]
    if rows[1:]:
        out += ["## Other blockers",
                "\n".join(f"- {_blocker(b)}" for b in rows[1:])]
    held = [r for r in s.actions if r.state == pc.PLANNED and r.detail]
    if held:
        out += ["## On hold", "\n".join(
            f"- {r.action.task or f'Stage {r.action.stage}'}: "
            f"{_text(r.detail)}" for r in held)]
    return out


def _blocker(b) -> str:
    return (f"{b.task}: " if b.task else "") + _text(b.message)


def _stage(s: RunState, stage, now: float) -> list:
    run = s.stage(stage.number)
    head = [f"- Status: {STAGE_STATUS[run.status]}",
            f"- Passes when: {_text(stage.passes)}"]
    if run.pull:
        head.append(f"- Pull request: {_pull(run.pull)}")
    if run.started_at:
        head.append(f"- Time: {_span(run.started_at, _end(s, run), now)}")
    if run.pull:
        head += _tests(run.pull.tests, True)
        head += _reviews(run.pull.reviews, True)
    out = [f"### Stage {stage.number}: {_text(stage.name)}", "\n".join(head)]
    for task in stage.tasks:
        out += _task(s, task, s.task(task.id), now)
    return out


def _task(s: RunState, task, t, now: float) -> list:
    rows = [f"- Status: {TASK_STATUS[t.status]}"
            + (f". {_text(t.note)}" if t.note else ""),
            f"- Accepted when: {_text(task.accept)}"]
    if t.agent:
        rows.append(f"- Agent: {_text(t.agent.name or t.agent.uid)} "
                    f"({t.profile})"
                    + (f", attempt {t.attempt}" if t.attempt > 1 else ""))
    if t.commit:
        rows.append(f"- Commit: {t.commit[:12]}" + (
            f", in {_text(s.plan.target)} with {t.landed_in[:12]}"
            if t.landed_in else ""))
    if t.started_at:
        rows.append(f"- Time: {_span(t.started_at, _end(s, t), now)}")
    rows += _tests(t.tests, bool(t.commit))
    rows += _reviews(t.reviews, bool(t.commit))
    rows += [f"- Choice made: {_text(c)}" for c in t.choices]
    return [f"#### {t.id}", "\n".join(rows)]


def _end(s: RunState, part) -> float:
    """When the stage or task ended. Work a cancelled run left ended with
    the run."""
    return part.finished_at or s.finished_at


def _tests(tests, expected: bool) -> list:
    """`expected`: the work is finished, so having none is worth saying."""
    out = [f"- Test {'passed' if t.passed else 'FAILED'}: {_text(t.command)}"
           + (f" ({_text(t.summary)})" if t.summary else "") for t in tests]
    return out or (["- Tests: none recorded"] if expected else [])


def _reviews(reviews, expected: bool) -> list:
    out = []
    for r in reviews:
        out.append(f"- Review round {r.round}, {_text(r.reviewer)}: "
                   + ("clean" if r.clean else "found something to fix"))
        out += [f"  - Ignored: {_text(what).rstrip('.')}. Reason: "
                f"{_text(why) or 'none given'}" for what, why in r.ignored]
    return out or (["- Reviews: none recorded"] if expected else [])


def _pull(p) -> str:
    name = f"PR #{p.number}"
    link = (f"[{name}]({p.url})"
            if re.fullmatch(r"https?://[^\s<>()\[\]\\]+", p.url) else name)
    return f"{link}, {_text(p.state)}" + (
        f" as {p.merge_commit[:12]}" if p.merge_commit else "")


def _remaining(s: RunState) -> str:
    rows = []
    for stage in s.plan.stages:
        left = [s.task(t.id) for t in stage.tasks
                if s.task(t.id).status != pc.T_MERGED]
        if left:
            rows.append(f"- Stage {stage.number}, {_text(stage.name)}: "
                        + ", ".join(f"{t.id} ({TASK_STATUS[t.status].lower()})"
                                    for t in left))
    return "\n".join(rows) or "None. Every task is merged."


# ------------------------------------------------------------- the words ---

def _count(n: int, one: str) -> str:
    return f"{n} {one}" if n == 1 else f"{n} {one}s"


def _span(start: float, end: float, now: float) -> str:
    return format_duration((end or now) - start)


def _when(at: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(at))


_CODE = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)")
_MARKS = re.compile(r"[\\`*\[\]<>&~]|(?<![^\W_])_|_(?![^\W_])")
_BLOCK = re.compile(r"^(?:([#+=-])|(\d+)([.)]))")


def _text(text: str) -> str:
    """Somebody else's text as one line of plain Markdown."""
    text = " ".join(text.split())
    out, at = [], 0
    for m in _CODE.finditer(text):
        out += [_MARKS.sub(r"\\\g<0>", text[at:m.start()]), m[0]]
        at = m.end()
    out.append(_MARKS.sub(r"\\\g<0>", text[at:]))
    return _BLOCK.sub(lambda m: f"\\{m[1]}" if m[1] else f"{m[2]}\\{m[3]}",
                      "".join(out))
