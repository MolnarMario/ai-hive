"""Staged Auto-ship: the user approves an order of shipments once, and the
integrator is asked for one group of lanes at a time, each only after the
group before it is on the target branch.

The third way of auto_ship.py, beside every lane and picked lanes. The
record lives in the same workspace setting, under "stages", and is its own
state: the picked list (`uids`) plays no part in it, and a record that can't
be read is BROKEN and off. It never falls back to shipping every lane.

A STAGE IS A COMMITMENT to wait for every lane in it. A lane that is empty,
asleep, unverified or gone holds its stage, with the reason. No group is ever
made smaller, and a lane in no stage neither ships nor holds anything.

ONE TASK PER LANE. A Member is an event_wait.Source: the lane and which work
of it was approved.

* THIS: work already flagged when the user approved, that very commit. Any
  newer work on top holds the lane until the user picks again.
* NOW: the task under way in the lane.
* NEXT: a task the user starts by hand later. Nothing from before counts.
* SCHEDULED: the message that waits for other lanes (event_wait.EventWait),
  by its id and `mark`. Nothing counts until it was delivered
  (`Member.deliver`). One that was edited, cancelled or replaced holds the
  lane, since nobody approved the new one.

Until a stage is asked for, the lane's flag may move while its agent is still
on that task (a fix on top): that starts the wait over, as in auto_ship.py.
Once anybody sent the flagged lane something new, the approval is for that
very commit (`_seal`), verified or not, and work on top of it holds the
lane: nobody can tell a fix from the next task. A review that verifies the
same commit later still counts. The same goes for the commits
of a request that is taken back to be asked again. The request then names exact
commits, and only the target having every one of them moves the sequence on.
A pull request that closed, a reply or another lane's merge never does.

ASKED ONCE. A Request is ASKING on disk before a character is typed. One that
comes back ASKING after a restart is settled by evidence, and is UNSURE when
there is none: only the user asks again.

`infer` proposes the stages from the messages that wait for merges. It
changes nothing, and what it can't place it says.

Qt-free. widgets/staged_ships.py feeds it the lanes and does the asking.
"""

from __future__ import annotations

import hashlib
import time
import uuid
from dataclasses import dataclass, field

from . import auto_ship
from . import event_wait as ew

ON = "on"
PAUSED = "paused"
DONE = "done"
BROKEN = "broken"           # the saved record could not be read

ASKING = "asking"
ASKED = "asked"
UNSURE = "unsure"

THIS = ew.THIS
NEXT = ew.NEXT
NOW = "now"
SCHEDULED = "scheduled"
KEEP = "keep"               # while editing: the task as it was approved

FORMAT = 1
MAX_NAME = 60


class _Unreadable(ValueError):
    pass


def _need(ok) -> None:
    if not ok:
        raise _Unreadable()


def _fields(data, *names) -> list:
    _need(isinstance(data, dict) and set(data) == set(names))
    return [data[n] for n in names]


def _texts(*values) -> None:
    _need(all(isinstance(v, str) for v in values))


def _stamp(value) -> float:
    _need(isinstance(value, (int, float)) and not isinstance(value, bool))
    return float(value)


# ------------------------------------------------------------- records ---

def mark(wait) -> str:
    """What the user approved about a scheduled message. What it recorded
    while waiting is not part of it."""
    parts = [wait.text, wait.trigger, wait.mode, str(wait.update)]
    parts += sorted(f"{s.key}|{s.task}" for s in wait.sources)
    return hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()[:20]


@dataclass
class Member:
    """One lane of a stage, and the task of it that was approved."""
    source: ew.Source
    kind: str
    about: str = ""             # the task in words, as it was approved
    wait: str = ""              # SCHEDULED: that message's id and mark
    mark: str = ""
    started: bool = False       # ...and it was delivered
    # worked out on every look, never saved
    note: str = field(default="", compare=False)
    blocked: str = field(default="", compare=False)     # needs the user
    gone: bool = field(default=False, compare=False)
    looked: bool = field(default=False, compare=False)

    @property
    def key(self) -> str:
        return self.source.key

    @property
    def name(self) -> str:
        return self.source.name

    @property
    def merged(self) -> bool:
        return bool(self.source.met)

    def pending(self) -> bool:
        """Its scheduled message did not go out yet."""
        return self.kind == SCHEDULED and not self.started

    def deliver(self, head: str, now: float) -> None:
        """Its scheduled message went in: the task begins here."""
        src = self.source
        self.started = True
        src.start, src.since = head or src.start, now
        src.pinned = src.seen = ""

    def seal(self, sha: str) -> None:
        """From here on only this very commit has the approval."""
        self.source.pinned = sha
        self.kind, self.wait, self.mark = THIS, "", ""

    def to_dict(self) -> dict:
        return {"source": self.source.to_dict(), "kind": self.kind,
                "about": self.about, "wait": self.wait, "mark": self.mark,
                "started": self.started}

    @classmethod
    def from_dict(cls, data) -> "Member":
        raw, kind, about, wait, seal, started = _fields(
            data, "source", "kind", "about", "wait", "mark", "started")
        src = ew.Source.from_dict(raw)
        _need(src is not None and src.to_dict() == raw)
        _texts(about, wait, seal)
        _need(kind in (THIS, NOW, NEXT, SCHEDULED)
              and isinstance(started, bool)
              and bool(wait and seal) == (kind == SCHEDULED)
              and (kind != THIS or src.pinned or src.met))
        return cls(src, kind, about, wait, seal, started)


@dataclass
class Request:
    """What the integrator was asked to ship: [lane key, branch, commit]."""
    id: str
    at: float
    work: list
    state: str = ASKING
    session: str = ""           # the integrator's conversation then
    why: str = ""               # with UNSURE

    def commit(self, key: str) -> str:
        return next((sha for k, _b, sha in self.work if k == key), "")

    def to_dict(self) -> dict:
        return {"id": self.id, "at": self.at,
                "work": [list(w) for w in self.work], "state": self.state,
                "session": self.session, "why": self.why}

    @classmethod
    def from_dict(cls, data) -> "Request":
        rid, at, work, state, session, why = _fields(
            data, "id", "at", "work", "state", "session", "why")
        _texts(rid, session, why)
        _need(rid and state in (ASKING, ASKED, UNSURE)
              and isinstance(work, list) and work)
        for row in work:
            _need(isinstance(row, list) and len(row) == 3)
            _texts(*row)
            _need(all(row))
        return cls(rid, _stamp(at), [list(w) for w in work], state, session,
                   why)


@dataclass
class Stage:
    members: list
    name: str = ""
    request: Request | None = None
    merged_at: float = 0.0
    pulls: list = field(default_factory=list)       # [number, url]

    def unmerged(self) -> list:
        return [m for m in self.members if not m.merged]

    def asked(self, member) -> str:
        """The commit of `member` the integrator was asked to ship."""
        return self.request.commit(member.key) if self.request else ""

    def to_dict(self) -> dict:
        return {"members": [m.to_dict() for m in self.members],
                "name": self.name,
                "request": self.request.to_dict() if self.request else None,
                "merged_at": self.merged_at,
                "pulls": [list(p) for p in self.pulls]}

    @classmethod
    def from_dict(cls, data) -> "Stage":
        members, name, request, merged_at, pulls = _fields(
            data, "members", "name", "request", "merged_at", "pulls")
        _texts(name)
        _need(isinstance(members, list) and members
              and isinstance(pulls, list))
        for p in pulls:
            _need(isinstance(p, list) and len(p) == 2
                  and isinstance(p[0], int) and isinstance(p[1], str))
        out = cls([Member.from_dict(m) for m in members], name,
                  Request.from_dict(request) if request is not None else None,
                  _stamp(merged_at), [list(p) for p in pulls])
        _need(not out.merged_at or not out.unmerged())
        if out.request:
            _need({w[0] for w in out.request.work}
                  <= {m.key for m in out.members})
        return out


@dataclass
class Sequence:
    integrator: str             # its spec.uid
    target: str
    stages: list
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    status: str = ON
    why: str = ""               # with PAUSED
    approved_at: float = field(default_factory=time.time)

    def current(self) -> Stage | None:
        return next((s for s in self.stages if not s.merged_at), None)

    def number(self, stage) -> int:
        return next(i for i, s in enumerate(self.stages, 1) if s is stage)

    def locked(self) -> int:
        """How many stages can't change any more: merged, or asked for."""
        n = 0
        for s in self.stages:
            if not (s.merged_at or s.request):
                break
            n += 1
        return n

    def members(self) -> list:
        return [m for s in self.stages for m in s.members]

    def to_dict(self) -> dict:
        return {"format": FORMAT, "id": self.id, "status": self.status,
                "why": self.why, "integrator": self.integrator,
                "target": self.target, "approved_at": self.approved_at,
                "stages": [s.to_dict() for s in self.stages]}

    @classmethod
    def from_dict(cls, data) -> "Sequence":
        """The record as a whole, or ValueError: a sequence that lost a lane
        or a request must not go on as if there had been none."""
        fmt, sid, status, why, lead, target, at, rows = _fields(
            data, "format", "id", "status", "why", "integrator", "target",
            "approved_at", "stages")
        _texts(sid, why, lead, target)
        _need(fmt == FORMAT and sid and lead and target
              and status in (ON, PAUSED, DONE)
              and isinstance(rows, list) and rows)
        seq = cls(lead, target, [Stage.from_dict(s) for s in rows], sid,
                  status, why, _stamp(at))
        keys = [m.key for m in seq.members()]
        _need(len(set(keys)) == len(keys))
        # merged stages come first, and only the one after them may be asked
        first = seq.current()
        after = seq.stages[seq.number(first):] if first else []
        _need(not any(s.merged_at or s.request for s in after))
        _need((first is None) == (status == DONE))
        return seq


# ------------------------------------------- the setting's own record ---

def clean(raw) -> dict | None:
    """The saved record made safe: None for none, and BROKEN, with what was
    there, for one that can't be read as a whole."""
    if raw is None:
        return None
    if (isinstance(raw, dict) and raw.get("status") == BROKEN
            and set(raw) == {"status", "raw"}):
        return raw
    try:
        return Sequence.from_dict(raw).to_dict()
    except (ValueError, TypeError, KeyError, AttributeError):
        return {"status": BROKEN, "raw": raw}


def load(record) -> Sequence | None:
    """The Sequence in a cleaned record, None without a readable one."""
    if not isinstance(record, dict) or record.get("status") == BROKEN:
        return None
    try:
        return Sequence.from_dict(record)
    except (ValueError, TypeError, KeyError, AttributeError):
        return None


def paused(record: dict, why: str) -> dict:
    """`record` on hold until the user resumes it. A pause that is there
    keeps its reason."""
    if record.get("status") != ON:
        return record
    return {**record, "status": PAUSED, "why": why}


# ------------------------------------------------------------- looking ---

@dataclass
class Seen:
    """What one member's lane holds right now."""
    look: ew.Look
    lane: object = None         # auto_ship.Lane, None once no agent has it
    wait: object = None         # its scheduled message while it is held
    submitted: float = 0.0      # when its agents were last sent anything


def observe(m: Member, seen: Seen, asked: str = "", sent=()) -> None:
    """Take in one look at a lane. `asked`: the commit the integrator was
    asked for, which nothing in the lane can change any more. `sent`: the
    commits it was asked for by a click."""
    src, look, f = m.source, seen.look, seen.look.facts
    m.note = m.blocked = ""
    m.gone = False
    m.looked = f is not None
    if m.merged:
        return
    if asked:
        src.pinned = asked
        if f is not None and f.pin_landed:
            _land(src, look)
        else:
            m.note = f"{m.name} is not merged yet"
        return
    if m.pending():
        _pending(m, seen)
        return
    if f is None:
        if look.gone:
            m.note = f"{m.name}'s lane is gone. Checking whether its work " \
                     "was merged"
        return
    if m.kind != THIS and src.pinned and src.pinned not in sent:
        # before a newer flag is taken in: it may be the next task's
        _seal(m, f, seen.submitted)
    if m.kind == THIS:
        if f.pin_landed:
            _land(src, look)
        elif f.exists and not f.pin_kept:
            m.blocked = (f"The work of {m.name} you approved was rewritten. "
                         "Pick its task again")
        elif f.exists and f.head != src.pinned:
            m.blocked = (f"{m.name} has newer work than the "
                         f"{src.pinned[:7]} you approved. Pick its task "
                         "again")
    else:
        was = src.pinned
        held = was if was in sent else ""
        ew.observe(src, ew.MERGED, look)
        v = look.view
        if (not src.met and not held and src.pinned and v is not None
                and v.done in f.flags):
            src.pinned = v.done     # a fix on top is part of the same task
            _seal(m, f, seen.submitted)
        # git was not asked about this very commit yet
        m.looked = src.pinned == was
    if not src.met and look.gone:
        m.gone = True
        m.blocked = f"{m.name}'s lane is gone and its work is not merged"
    elif not src.met and look.integrator:
        m.blocked = f"{m.name} became the integrator"


def _seal(m: Member, facts, submitted: float) -> None:
    """The approved task is flagged and its lane was sent something since:
    from here on only this very commit has the approval."""
    at = facts.flag_times.get(m.source.pinned, 0)
    if at and submitted >= at + 1:      # reflog times are whole seconds
        m.seal(m.source.pinned)


def _land(src: ew.Source, look: ew.Look) -> None:
    src.met, src.met_in, src.met_at = (src.pinned, look.facts.base_head,
                                       look.now)


def _pending(m: Member, seen: Seen) -> None:
    w = seen.wait
    if seen.look.gone:
        m.gone = True
        m.blocked = f"{m.name}'s lane is gone before its task started"
    elif w is None:
        m.blocked = (f"The scheduled message of {m.name} was cancelled or "
                     "replaced. Pick its task again")
    elif mark(w) != m.mark:
        m.blocked = (f"The scheduled message of {m.name} was edited after "
                     "you approved it. Pick its task again")
    elif w.state == ew.UNSURE or w.level == ew.ATTENTION:
        m.blocked = (f"The scheduled message of {m.name} needs you: "
                     f"{w.status or 'check whether it was sent'}")
    else:
        m.note = (f"{m.name} waits for its scheduled message "
                  f"({w.status or w.waiting_line()})")


def unready(m: Member, lane, sent) -> str:
    """Why this lane can't ship yet, "" when it can. The rules are
    auto_ship.plan's."""
    if m.blocked or m.note:
        return m.blocked or m.note
    if lane is None:
        return f"{m.name}'s lane has not been read yet"
    got = auto_ship.plan([lane], {"on": True, "all": False,
                                  "uids": list(lane.uids), "sent": sent})
    v = lane.view
    if got.waiting:
        if (v is not None and v.exists and not v.error and not v.done
                and not lane.working and not v.ahead and not v.dirty):
            return f"{m.name} has not started yet"
        return got.waiting[0]
    if [m.key, m.source.pinned] in sent:
        return (f"{m.name}: the work already sent to the integrator is not "
                "in the base yet")
    if not m.looked or v.done != m.source.pinned:
        return f"{m.name}: checking its finished work"
    return ""


@dataclass
class Weighed:
    """The current stage as it stands."""
    number: int = 0
    total: int = 0
    count: int = 0              # its lanes
    ready: list = field(default_factory=list)       # Members to ship
    waiting: list = field(default_factory=list)
    blocked: list = field(default_factory=list)     # needs the user
    merged: int = 0

    def can_ship(self) -> bool:
        return bool(self.ready) and not self.waiting and not self.blocked

    def signature(self) -> tuple:
        return tuple(sorted((m.key, m.source.pinned) for m in self.ready))


def weigh(seq: Sequence, seen: dict, sent) -> Weighed:
    """`seen`: lane key -> Seen, after `observe`."""
    stage = seq.current()
    if stage is None:
        return Weighed(total=len(seq.stages))
    out = Weighed(seq.number(stage), len(seq.stages), len(stage.members))
    for m in stage.members:
        if m.merged:
            out.merged += 1
            continue
        why = m.note if stage.request else unready(m, seen[m.key].lane, sent)
        if m.blocked:
            out.blocked.append(m.blocked)
        elif why:
            out.waiting.append(why)
        else:
            out.ready.append(m)
    return out


def advance(seq: Sequence, now: float) -> list:
    """Close every stage whose lanes are all on the target. Returns them."""
    over = []
    while (stage := seq.current()) is not None and not stage.unmerged():
        stage.merged_at = now
        over.append(stage)
    if over and seq.current() is None:
        seq.status, seq.why = DONE, ""
    return over


# ------------------------------------------------------------ choosing ---

@dataclass
class Choice:
    """One task of a lane the user can approve."""
    key: str                    # names the very work: a commit, a message
    kind: str
    label: str
    wait: object = None
    member: Member | None = None    # with KEEP


@dataclass
class LaneOption:
    """One lane as the dialog offers it. `opt` is event_wait's, `reason` in
    it says why it can't be picked."""
    opt: ew.Option
    choices: list = field(default_factory=list)
    reviewers: str = ""
    timed: bool = False         # a message goes to it at a set time
    issues: str = ""            # what is not verified about its flag
    sent: bool = False          # its flag was sent to the integrator

    @property
    def key(self) -> str:
        return self.opt.key

    @property
    def name(self) -> str:
        return self.opt.name

    def choice(self, key: str) -> Choice | None:
        return next((c for c in self.choices if c.key == key), None)

    def default(self) -> str:
        """The task to preselect, "" when the user has to say which: a lane
        with finished or running work and a message coming holds two."""
        if self.choices and self.choices[0].kind == KEEP:
            return KEEP
        waits = [c for c in self.choices if c.kind == SCHEDULED]
        if len(waits) > 1 or (waits and len(self.choices) > 1):
            return ""
        return self.choices[0].key if self.choices else ""


def _short(text: str, room: int = 60) -> str:
    line = " ".join(text.split())
    return line if len(line) <= room else line[:room - 3].rstrip() + "..."


def choices(opt: ew.Option, waits: list, working: bool,
            kept: Member | None = None) -> list:
    out = []
    if kept is not None:
        same = next((w for w in waits if kept.pending() and w.id == kept.wait
                     and mark(w) == kept.mark), None)
        if same is not None or not kept.pending():
            out.append(Choice(KEEP, KEEP, f"As approved: {kept.about}", same,
                              kept))
            waits = [w for w in waits if w is not same]
        if kept.merged:
            return out
    if opt.reason:
        return out
    if opt.ready == ew.DONE:
        out.append(Choice(f"{THIS}:{opt.work}", THIS,
                          f"This task (done at {opt.work[:7]})"))
    elif opt.ahead or working or opt.status == "Not done yet":
        out.append(Choice(NOW, NOW, "The task under way"))
    out += [Choice(f"{SCHEDULED}:{w.id}:{mark(w)}", SCHEDULED,
                   f"Scheduled: {_short(w.text)}", w) for w in waits]
    if not waits and not any(c.kind == NOW for c in out):
        out.append(Choice(NEXT, NEXT, "Next task (you start it)"))
    return out


def capture(option: LaneOption, choice: Choice,
            now: float | None = None) -> Member:
    """The record for a lane the user just approved."""
    now = time.time() if now is None else now
    if choice.kind == KEEP:
        return choice.member
    opt = option.opt
    src = ew.arm(opt, ew.MERGED, THIS if choice.kind == THIS else NEXT, now)
    if choice.kind in (NEXT, SCHEDULED):
        src.task, src.since = NEXT, now
        src.seen = ""
    m = Member(src, choice.kind, choice.label)
    if choice.kind == SCHEDULED:
        m.wait, m.mark = choice.wait.id, mark(choice.wait)
    return m


# --------------------------------------------------------------- order ---

@dataclass
class Pick:
    """A lane in a drafted stage."""
    option: LaneOption
    choice: Choice

    @property
    def key(self) -> str:
        return self.option.key

    @property
    def name(self) -> str:
        return self.option.name

    @property
    def merged(self) -> bool:
        return self.choice.member is not None and self.choice.member.merged

    @property
    def wait(self):
        """The message that starts it, None when nothing has to."""
        m = self.choice.member
        if m is not None:
            return self.choice.wait if m.pending() else None
        return self.choice.wait


def _wrong_task(src: ew.Source, pick: Pick) -> bool:
    """`src` waits for the lane's next task, and an older one ships."""
    return (src.task == NEXT and not src.pinned
            and pick.choice.kind == THIS)


def order_problem(stages: list, base: str) -> str:
    """Why these stages (lists of Pick) could never all ship, "" when they
    can: every scheduled start must come true from what ships before it."""
    picks = {p.key: p for s in stages for p in s}
    started: set = set()
    merged = {k for k, p in picks.items() if p.merged}

    def comes(wait, src) -> bool:
        if src.met:
            return True
        p = picks.get(src.key)
        if p is None:
            # outside the stages: nothing here can merge it
            return wait.trigger != ew.MERGED
        return (src.key in merged and not _wrong_task(src, p)
                if wait.trigger == ew.MERGED else src.key in started)

    def starts(p) -> bool:
        w = p.wait
        if w is None or p.merged:
            return True
        return (any if w.mode == ew.ANY else all)(comes(w, s)
                                                  for s in w.sources)
    left = list(stages)
    while left:
        more = {k for k, p in picks.items() if k not in started and starts(p)}
        started |= more
        if all(p.key in started for p in left[0]):
            merged |= {p.key for p in left.pop(0)}
        elif not more:
            break
    if not left:
        return ""
    p = next(p for p in left[0] if p.key not in started)
    w = p.wait
    held = {k: [(q.wait.mode, [s.key for s in q.wait.sources if not s.met])]
            for k, q in picks.items() if q.wait is not None and k != p.key
            and q.wait.trigger == ew.MERGED}
    if w.trigger == ew.MERGED:
        path = ew.find_cycle(p.key, w.mode, [s.key for s in w.sources
                                             if not s.met], held)
        if path:
            chain = ", which waits for ".join(
                picks[k].name if k in picks else "another lane" for k in path)
            return (f"This is a loop: {p.name} waits for {chain}. None of "
                    "them would ever start.")
    bad = [s for s in w.sources if not comes(w, s)]
    outside = [s.name for s in bad if s.key not in picks]
    if outside and len(outside) == len(bad):
        return (f"{p.name} starts once {_and(outside)} merged into {base}, "
                f"but no stage ships {'it' if len(outside) == 1 else 'them'}."
                " Add the lane, or change that message.")
    wrong = next((s for s in bad if s.key in merged), None)
    if wrong is not None:
        return (f"{p.name} waits for the next task of {wrong.name}, not for "
                "the finished one you picked.")
    names = [s.name for s in bad if s.key in picks]
    return (f"{p.name} starts once {_and(names)} "
            f"{VERB[w.trigger]}, so put "
            f"{'it' if len(names) == 1 else 'them'} in an earlier stage.")


VERB = {ew.MERGED: "merged", ew.DONE: "done", ew.COMMIT: "committed"}


def early(wait) -> bool:
    """This message can go out before all of its lanes are merged."""
    return wait.trigger != ew.MERGED or (wait.mode == ew.ANY
                                         and len(wait.sources) > 1)


def _and(names: list) -> str:
    """"A is", "A and B are"."""
    if len(names) == 1:
        return f"{names[0]} is"
    return f"{', '.join(names[:-1])} and {names[-1]} are"


def warnings(stages: list) -> list:
    """What the user should know about these stages before approving."""
    out = []
    keys = {p.key for s in stages for p in s}
    for p in (p for s in stages for p in s):
        o, c, w = p.option, p.choice, p.wait
        if p.merged:
            continue
        if c.kind == NEXT and not o.timed:
            out.append(f"{p.name} has no scheduled start. Its stage waits "
                       "until you give it a task.")
        if c.kind in (NEXT, SCHEDULED) and (o.opt.ready == ew.DONE
                                            or o.opt.ahead):
            out.append(f"{p.name}'s lane holds earlier work that is not "
                       "merged. It ships along with the new task.")
        if c.kind == THIS and o.issues:
            out.append(f"{p.name}'s \"Task done\" is not verified: "
                       f"{o.issues}. Its stage waits for that.")
        if c.kind == THIS and o.sent:
            out.append(f"{p.name}'s work was sent to the integrator already. "
                       "It is not asked for again, only waited for.")
        if w is None:
            continue
        if w.state == ew.UNSURE or w.level == ew.ATTENTION:
            out.append(f"{p.name}'s scheduled message needs you first: "
                       f"{w.status or 'check whether it was sent'}.")
        if early(w):
            out.append(f"{p.name} may start before everything it waits for "
                       "is merged.")
        if (w.trigger == ew.MERGED and w.update
                and (o.opt.ready == ew.DONE or o.opt.ahead)):
            # refresh_lane only fast-forwards a lane without own commits
            out.append(f"{p.name}'s message can't go out while its lane holds "
                       "that earlier work: the lane can't be updated. Ship "
                       "the work first, or turn off Update its lane in the "
                       "message.")
        if w.trigger == ew.MERGED and not w.update:
            out.append(f"{p.name}'s lane is not updated before it starts, so "
                       "the merged code may be missing there.")
        far = [s.name for s in w.sources if not s.met and s.key not in keys
               and w.trigger != ew.MERGED]
        if far:
            out.append(f"{p.name} waits for {', '.join(far)}, which no stage "
                       "ships.")
    return out


# ----------------------------------------------------------- inference ---

@dataclass
class Chain:
    """One proposal: the lane keys of each stage, and the waits behind it."""
    stages: list = field(default_factory=list)
    why: list = field(default_factory=list)
    problem: str = ""


def _condition(wait, name: str, base: str) -> str:
    left = [s.name for s in wait.sources if not s.met]
    return ew.condition_line(wait.trigger, wait.mode,
                             left or [s.name for s in wait.sources], base,
                             name)


def infer(held: list, names: dict, base: str) -> tuple:
    """(chains, notes) from the scheduled messages. `held`: (recipient's lane
    key, EventWait) pairs. `names`: lane key -> name of the lanes that can
    ship, in card order.

    A message for merges of all its lanes (or of one) puts its recipient a
    stage after the last of them. Any other can go out before a merge, so
    its recipient is left for the user to place."""
    before: dict = {}           # lane key -> the lanes that merge first
    why: dict = {}
    notes: list = []
    seen: set = set()
    for key, w in sorted(held, key=lambda kw: kw[1].created_ts):
        name = names.get(key)
        if name is None:
            continue
        if early(w):
            notes.append(f"Place {name} yourself, it may start before a "
                         f"merge: {_condition(w, name, base)}")
            continue
        if key in seen:
            notes.append(f"{name} has more than one scheduled message. Pick "
                         "the one that ships.")
            continue
        seen.add(key)
        before.setdefault(key, set())
        why[key] = _condition(w, name, base)
        for s in w.sources:
            if s.met:
                continue
            if s.key not in names:
                notes.append(f"{name} waits for {s.name}, whose lane can't "
                             "ship here.")
                continue
            before[key].add(s.key)
            before.setdefault(s.key, set())
    order = [k for k in names if k in before]
    chains, left = [], set(order)
    for first in order:
        if first not in left:
            continue
        group, todo = set(), [first]
        while todo:
            k = todo.pop()
            if k in group:
                continue
            group.add(k)
            todo += before[k]
            todo += [o for o in order if k in before[o]]
        left -= group
        chains.append(_chain([k for k in order if k in group], before, why,
                             names))
    return chains, notes


def _chain(group: list, before: dict, why: dict, names: dict) -> Chain:
    reasons = [why[k] for k in group if k in why]
    level: dict = {}
    while len(level) < len(group):
        more = {k: 1 + max((level[s] for s in before[k]), default=-1)
                for k in group if k not in level
                and all(s in level for s in before[k])}
        if not more:
            stuck = [names[k] for k in group if k not in level]
            return Chain([], reasons, f"{', '.join(stuck)} wait for each "
                         "other in a loop, so none of them would start.")
        level.update(more)
    return Chain([[k for k in group if level[k] == n]
                  for n in range(max(level.values()) + 1)], reasons)


# --------------------------------------------------------------- words ---

def chip(seq: Sequence | None, w: Weighed | None) -> str:
    """The integrator chip: "Stage 2/4 · 2/3 ready"."""
    if seq is None or (stage := seq.current()) is None:
        return ""
    at = f"Stage {seq.number(stage)}/{len(seq.stages)}"
    if seq.status == PAUSED:
        return f"{at} · paused"
    if stage.request is not None and stage.request.state == UNSURE:
        return f"{at} · needs you"
    if w is None:
        return at
    if w.blocked:
        return f"{at} · needs you"
    if stage.request is not None:
        return f"{at} · shipping"
    return f"{at} · {len(w.ready) + w.merged}/{w.count} ready"


def progress(seq: Sequence, stage: Stage, w: Weighed | None) -> str:
    """One stage's line in the dialog."""
    n = seq.number(stage)
    if stage.merged_at:
        return "Merged ✓"
    if stage is not seq.current():
        done = sum(m.merged for m in stage.members)
        early = f" · {done} merged already" if done else ""
        return f"Waiting for stage {n - 1}{early}"
    if w is None:
        return "Reading the lanes"
    left = ", ".join(m.name for m in stage.unmerged())
    if stage.request is not None:
        return {ASKING: "Asking the integrator",
                ASKED: f"Shipping · Not merged yet: {left}",
                UNSURE: "Check whether the integrator was asked",
                }[stage.request.state]
    ready = {m.key for m in w.ready}
    late = [m.name for m in stage.unmerged() if m.key not in ready]
    return (f"{len(ready) + w.merged} of {w.count} ready"
            + (f" · Waiting for {', '.join(late)}" if late else ""))


def changes(old: Sequence, stages: list) -> list:
    """What `stages` (all of them, as Stage) change about `old`, in words."""
    def places(rows):
        return {m.key: (i, m) for i, s in enumerate(rows, 1)
                for m in s.members}
    was, now = places(old.stages), places(stages)
    out = [f"{m.name} is taken out of stage {i}"
           for k, (i, m) in was.items() if k not in now]
    for k, (i, m) in now.items():
        if k not in was:
            out.append(f"{m.name} is added to stage {i}: {m.about}")
            continue
        j, before = was[k]
        if i != j:
            out.append(f"{m.name} moves from stage {j} to stage {i}")
        if m is not before and m.to_dict() != before.to_dict():
            out.append(f"{m.name} ships another task: {m.about}")
    if len(stages) != len(old.stages):
        out.append(f"{len(old.stages)} stages become {len(stages)}")
    return out
