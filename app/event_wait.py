"""A message the user wrote now and wants sent once other agents' work is
ready, even with no idea when that will be.

The sibling of `scheduled_send.py` (a message sent at a time). An EventWait
names one trigger and one or more source lanes:

* "commit": a new commit is made in the lane after the wait was armed. It
  may be a halfway commit.
* "done": the lane's tip is a verified "Task done", the lane is clean and
  every agent in it has been idle for `auto_ship.SETTLE_S`, and a lane read
  that began after that wait agrees.
* "merged" (default): the lane's finished work is on the base branch.

THE LANE IS THE SOURCE, not the agent: agents sharing one are one source,
and a commit counts whoever made it.

ONE TASK. A source remembers which work it waits for. `start` (the lane's
head when armed) and `since` leave out what was there before, `pinned` is
the finished revision once one was seen, and `met` the revision that
satisfied it. All are saved, so neither a restart nor the agent's next task
moves the target. Only a flag the lane dropped (an amend, a reset) is looked
for again. An idle terminal, another lane's merge or a fast-forward to the
base never counts (`lanes.work_facts`).

A SOURCE THAT GOES. Its card closed: a revision the base has still counts,
from what was recorded. Otherwise the source is `broken` and the wait needs
the user. That is worked out again on every look, never saved, so work that
lands later still counts.

NO EXPIRY. Unlike a timed message, nothing here goes stale by the clock.

SENT ONCE. `state` goes to SENDING, and the session to disk, BEFORE the text
is typed, and the wait goes away once its Enter is written. A wait that comes
back from disk as SENDING, or whose Enter was dropped, is UNSURE: it may have
been sent, so only the user sends it again.

Qt-free: `widgets/event_waits.py` feeds it what the lanes hold and delivers.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field

from .auto_ship import SETTLE_S, lane_key

COMMIT = "commit"
DONE = "done"
MERGED = "merged"
TRIGGERS = (MERGED, DONE, COMMIT)

WAITING = "waiting"
SENDING = "sending"
UNSURE = "unsure"
STATES = (WAITING, SENDING, UNSURE)

ALL = "all"
ANY = "any"

THIS = "this"
NEXT = "next"

# how a wait's status reads on the card: nothing to do, ready but held by
# something that passes, or needs the user
QUIET = "quiet"
HELD = "held"
ATTENTION = "attention"

MAX_SOURCES = 40

_VERB = {MERGED: "merged", DONE: "done", COMMIT: "committed"}
_BEFORE = {MERGED: "before merge", DONE: "before its task was done",
           COMMIT: "before its next commit"}
_WHY_CLOSED = ("AI Hive closed while this message was going in. Check the "
               "conversation: it may have been sent.")
_WHY_SEND_NOW = ("AI Hive closed before Send now had gone in, so it was not "
                 "sent.")


@dataclass
class Source:
    """One lane a message waits for, as recorded when the wait was armed."""
    name: str                   # its agents, for the user
    root: str
    branch: str
    repo: str
    base: str = ""
    task: str = ""              # THIS or NEXT, "" when there was no choice
    start: str = ""
    since: float = 0.0
    pinned: str = ""
    seen: str = ""              # the newest work seen in the lane
    met: str = ""
    met_in: str = ""            # with MERGED: the base commit that has it
    met_at: float = 0.0
    # worked out on every look, never saved
    note: str = field(default="", compare=False)
    broken: str = field(default="", compare=False)
    want_read: bool = field(default=False, compare=False)
    settling: tuple = field(default=(), compare=False)

    @property
    def key(self) -> str:
        return lane_key(self.root)

    def lane(self) -> dict:
        return {"root": self.root, "branch": self.branch, "repo": self.repo,
                "base": self.base}

    def question(self) -> tuple:
        """What lanes.work_facts is asked: facts for another question say
        nothing about this one. `seen` is asked too, but follows from the
        answer while the lane is there."""
        return (self.start, self.since, self.pinned)

    def to_dict(self) -> dict:
        return {k: getattr(self, k) for k in _SOURCE_TEXT + _SOURCE_TIMES}

    @classmethod
    def from_dict(cls, data) -> "Source | None":
        if not isinstance(data, dict):
            return None
        vals = {k: data.get(k) if isinstance(data.get(k), str) else ""
                for k in _SOURCE_TEXT}
        if not (vals["root"] and vals["branch"] and vals["repo"]):
            return None
        for k in _SOURCE_TIMES:
            vals[k] = _number(data.get(k))
        return cls(**vals)


_SOURCE_TEXT = ("name", "root", "branch", "repo", "base", "task", "start",
                "pinned", "seen", "met", "met_in")
_SOURCE_TIMES = ("since", "met_at")


def _number(value) -> float:
    return (float(value) if isinstance(value, (int, float))
            and not isinstance(value, bool) else 0.0)


@dataclass
class EventWait:
    """One message waiting for lanes, held by the agent it goes to."""
    text: str
    trigger: str = MERGED
    mode: str = ALL
    sources: list = field(default_factory=list)
    # MERGED only: fast-forward the recipient's lane first
    update: bool = False
    # the recipient's conversation when armed, "" when it had none yet
    session: str = ""
    state: str = WAITING
    why: str = ""               # with UNSURE: what happened
    # the user's Send now: the conditions and the lane update are skipped,
    # the holds (a draft, a question, a limit) are not
    bypass: bool = False
    created_ts: float = field(default_factory=time.time)
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    # what the card shows, set by the window. Never saved.
    status: str = field(default="", compare=False)
    level: str = field(default=QUIET, compare=False)

    def met(self) -> list:
        return [s for s in self.sources if s.met]

    def unmet(self) -> list:
        return [s for s in self.sources if not s.met]

    def ready(self) -> bool:
        if self.bypass:
            return True
        met = len(self.met())
        return bool(met) and (self.mode == ANY or met == len(self.sources))

    def broken(self) -> str:
        """Why the condition can no longer come true, or "". With ANY, one
        source that is still there keeps it alive."""
        if self.ready():
            return ""
        bad = [s for s in self.unmet() if s.broken]
        if not bad or (self.mode == ANY and len(bad) < len(self.sources)):
            return ""
        return bad[0].broken

    def progress(self) -> str:
        """"1 of 2 merged"."""
        return f"{len(self.met())} of {len(self.sources)} {_VERB[self.trigger]}"

    def waiting_line(self) -> str:
        """"1 of 2 merged · Waiting for Filters"."""
        left = [s.name for s in self.unmet()]
        glue = " or " if self.mode == ANY else ", "
        names = glue.join(left[:2]) + (f" (+{len(left) - 2})"
                                       if len(left) > 2 else "")
        return f"{self.progress()} · Waiting for {names}"

    def revisions(self) -> list:
        """What the event log records with the delivery."""
        return [{"name": s.name, "branch": s.branch, "sha": s.met}
                for s in self.met()]

    def to_dict(self) -> dict:
        return {"id": self.id, "text": self.text, "trigger": self.trigger,
                "mode": self.mode, "update": self.update,
                "session": self.session, "state": self.state,
                "why": self.why, "bypass": self.bypass,
                "created_ts": self.created_ts,
                "sources": [s.to_dict() for s in self.sources]}

    @classmethod
    def from_dict(cls, data) -> "EventWait | None":
        """Rebuild from a session record, or None when it is unusable. A
        record caught mid-delivery comes back UNSURE (SENT ONCE above). So
        does one with a value this build doesn't know: guessing a trigger
        could send it early."""
        if not isinstance(data, dict):
            return None
        text = data.get("text")
        if not isinstance(text, str) or not text.strip():
            return None
        rows = data.get("sources")
        rows = rows if isinstance(rows, list) else []
        sources = [s for s in map(Source.from_dict, rows[:MAX_SOURCES]) if s]
        wait = cls(text=text, sources=sources,
                   update=data.get("update") is True,
                   session=str(data.get("session") or ""),
                   why=str(data.get("why") or ""),
                   created_ts=_number(data.get("created_ts")) or time.time(),
                   id=str(data.get("id") or uuid.uuid4().hex))
        trigger, mode = data.get("trigger"), data.get("mode")
        state = data.get("state", WAITING)
        if trigger in TRIGGERS:
            wait.trigger = trigger
        if mode in (ALL, ANY):
            wait.mode = mode
        if state == SENDING:
            wait.state, wait.why = UNSURE, _WHY_CLOSED
        elif data.get("bypass") is True:
            wait.state, wait.why = UNSURE, _WHY_SEND_NOW
        elif state == UNSURE:
            wait.state = UNSURE
        elif (state != WAITING or trigger not in TRIGGERS
              or mode not in (ALL, ANY) or not sources
              or len(sources) != len(rows)):
            wait.state = UNSURE
            wait.why = ("Its saved conditions could not be read. Edit it to "
                        "set them again.")
        return wait


# ------------------------------------------------------------- arming ---

@dataclass
class Option:
    """A lane as the dialog offers it. `reason` says why it can't be picked.
    `ready` is DONE or MERGED when it already holds finished work, and
    `work` that revision: the user then says which task they mean."""
    name: str
    lane: dict = field(default_factory=dict)
    head: str = ""
    ahead: int = 0
    status: str = ""
    reason: str = ""
    ready: str = ""
    work: str = ""

    @property
    def key(self) -> str:
        return lane_key(self.lane.get("root", "")) if self.lane else ""

    def asks(self, trigger: str) -> bool:
        return bool(self.ready) and trigger != COMMIT


def arm(opt: Option, trigger: str, task: str = THIS,
        now: float | None = None) -> Source:
    """The source record for a lane the user just picked."""
    now = time.time() if now is None else now
    lane = opt.lane
    src = Source(name=opt.name, root=lane["root"], branch=lane["branch"],
                 repo=lane["repo"], base=lane.get("base") or "",
                 start=opt.head)
    if opt.asks(trigger):
        src.task = NEXT if task == NEXT else THIS
    if src.task == THIS:
        src.pinned = opt.work
    elif src.task == NEXT or trigger == COMMIT:
        # the lane read is some seconds old: a commit from just before the
        # wait was armed is not a new one
        src.since = now
    elif opt.ahead:
        src.seen = opt.head     # work under way: it is what is waited for
    return src


def satisfied(opt: Option, trigger: str, task: str) -> bool:
    """Already true when armed, so nothing waits on that lane."""
    return trigger == MERGED and opt.ready == MERGED and task != NEXT


# ------------------------------------------------------------ looking ---

@dataclass
class Look:
    """What one source lane holds right now."""
    view: object = None         # lanes.LaneView, None before the first read
    facts: object = None        # lanes.WorkFacts for this very question
    working: bool = False       # any of its agents busy or asking
    gone: bool = False          # no agent has this lane any more
    integrator: bool = False    # its agent became the integrator
    now: float = 0.0            # wall time
    mono: float = 0.0


def _meet(src: Source, sha: str, look: Look, base: str = "") -> None:
    src.met = src.pinned = sha
    src.met_in, src.met_at = base, look.now
    src.settling = ()


def observe(src: Source, trigger: str, look: Look) -> bool:
    """Take in one look at a source. True when something that is saved
    changed. Without facts for the question it asks, nothing is concluded."""
    before = src.to_dict()
    src.want_read = False
    f = look.facts
    if f is None:
        return False
    src.note = src.broken = ""
    if src.met:
        if trigger == DONE and f.exists and not (f.pin_kept or f.pin_landed):
            # the flag was amended or reset away before the message went:
            # that finished work is no more
            src.met = src.met_in = src.pinned = ""
            src.met_at = 0.0
        else:
            return False
    if f.own:
        src.seen = f.own[0]
    {MERGED: _see_merged, DONE: _see_done, COMMIT: _see_commit}[trigger](
        src, look)
    if not src.met and look.gone:
        src.broken = f"{src.name} removed {_BEFORE[trigger]}"
    elif not src.met and look.integrator and not src.pinned:
        src.broken = (f"{src.name} became the integrator "
                      f"{_BEFORE[trigger]}")
    elif not src.met and not src.note:
        v = look.view
        if v is not None and not v.exists:
            src.note = "its lane folder is missing"
        elif v is not None and v.error:
            src.note = "its lane could not be read"
        elif look.working:
            src.note = "working"
    return src.to_dict() != before


def _see_merged(src: Source, look: Look) -> None:
    f, v = look.facts, look.view
    if src.pinned:
        if f.pin_landed:
            _meet(src, src.pinned, look, f.base_head)
            return
        if f.exists and not f.pin_kept:
            src.pinned = ""     # amended or reset: look for the flag again
        else:
            src.note = "done, not merged yet"
    if not src.pinned:
        if f.flags:
            # the OLDEST flag since the start: a newer one can be the next
            # task's, and a fix on top still brings this one along
            src.pinned = f.flags[-1]
            src.want_read = True
        elif f.seen_landed and (look.gone or (
                f.head_landed and not look.working and v is not None
                and v.exists and not v.error and not v.dirty)):
            # work that landed without a flag (the user merged it by hand):
            # only with nothing else left in the lane
            _meet(src, src.seen, look, f.base_head)


def _see_done(src: Source, look: Look) -> None:
    f, v = look.facts, look.view
    if src.pinned and f.pin_landed:
        # shipped before it had settled here, or picked as this task
        if not f.pin_issues:
            _meet(src, src.pinned, look, f.base_head)
        else:
            src.note = "merged, but its \"Task done\" is not verified"
        return
    if src.pinned and f.exists and not f.pin_kept:
        src.pinned = ""
    if (v is None or not v.exists or v.error or not v.done
            or v.done not in [*f.flags, src.pinned]):
        src.settling = ()
        return
    if not src.pinned:
        # the oldest, as for a merge. A newer flag on top never replaces it,
        # but its review covers everything below it, so it can verify it
        src.pinned = f.flags[-1] if f.flags else v.done
    if v.head != v.done:
        src.settling = ()
        src.note = "has commits after its \"Task done\""
        return
    if v.done_issues:
        src.settling = ()
        src.note = f"\"Task done\" not verified: {v.issues_text()}"
        return
    if look.working or v.dirty:
        src.settling = ()
        src.note = "done, still working"
        return
    if not src.settling or src.settling[0] != v.done:
        src.settling = (v.done, look.mono, look.now)
    _sha, mono, wall = src.settling
    src.note = "done, checking that it stays so"
    if look.mono - mono >= SETTLE_S:
        if v.read_at >= wall + SETTLE_S:
            _meet(src, src.pinned, look)
        else:
            src.want_read = True


def _see_commit(src: Source, look: Look) -> None:
    if look.facts.plain:
        _meet(src, look.facts.plain[0], look)


# ------------------------------------------------------------- cycles ---

def find_cycle(me: str, mode: str, sources: list, waits: dict) -> list:
    """The chain of lane keys that leads from one of `sources` back to `me`
    and keeps the message from ever going out, or []. `waits`: lane key ->
    [(mode, lane keys)] of the messages its agents still wait for. A lane
    can start once each of them can: ALL needs every source, ANY just one,
    so an ANY with another way to start is no loop."""
    if not me:
        return []               # a recipient without a lane is no source
    waits = {**waits, me: [*waits.get(me, ()), (mode, list(sources))]}
    free: set = set()

    def starts(key) -> bool:
        return key not in waits or key in free
    while True:
        more = {k for k, held in waits.items() if k not in free and all(
            (any if m == ANY else all)(starts(s) for s in keys)
            for m, keys in held)}
        if not more:
            break
        free |= more
    todo = [[s] for s in sources if not starts(s)] if me not in free else []
    seen = set()
    while todo:
        path = todo.pop(0)
        if path[-1] == me:
            return path
        if path[-1] in seen:
            continue
        seen.add(path[-1])
        todo += [path + [s] for _m, keys in waits[path[-1]]
                 for s in keys if not starts(s)]
    return []


# ------------------------------------------------------------ wording ---

def trigger_label(trigger: str, base: str = "main") -> str:
    return {MERGED: f"Merged into {base}", DONE: "Task done",
            COMMIT: "Next commit"}[trigger]


TRIGGER_HELP = {
    MERGED: "The finished work is on the branch, so you can build on it.",
    DONE: "Verified and idle, still on its own lane. For a review before it "
          "ships.",
    COMMIT: "May include unfinished work. For a look at a first pass.",
}


def condition_line(trigger: str, mode: str, names: list, base: str,
                   recipient: str) -> str:
    """The exact condition, as the dialog's preview says it."""
    if not names:
        return "Pick at least one lane to wait for."
    if len(names) == 1:
        who, one = names[0], True
    elif mode == ANY:
        who, one = ", ".join(names[:-1]) + f" or {names[-1]}", True
    else:
        who, one = ", ".join(names[:-1]) + f" and {names[-1]}", False
    if trigger == MERGED:
        what = f"{'is' if one else 'are'} merged into {base}"
    elif trigger == DONE:
        what = f"{'has' if one else 'each have'} a verified \"Task done\""
    else:
        what = f"{'makes' if one else 'have each made'} a new commit"
    return f"Once {who} {what}, this goes to {recipient}."
