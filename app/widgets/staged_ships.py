"""StagedShips: runs the shipping order the user approved (app/staged_ship.py
has the rules and the record).

Owned by MainWindow and driven by Auto-ship's own tick and by every lane
poll (`check`). It adds no lane poll: LaneService reads the lanes, and
event_waits.LaneReader asks git the rest. One look does this:

1. take in what each lane of the order holds, and close the stages whose
   commits are all on the target. That goes on while paused.
2. pause when the integrator, the target or a lane is not what was approved.
3. with a request under way: learn what became of it, or wait for its merge.
4. else, once every lane of the stage is done, wait SETTLE_S with the same
   commits, then for a lane read that began after that, then for the
   integrator to be free (MainWindow._auto_ship_hold), and ask once.

The request is MainWindow's own (`_send_ship`), so a stage reads like any
Auto-ship to the integrator. It is ASKING on disk before it is typed. One
that was certainly not typed pauses the order, and one that may have been is
the user's to settle: nothing is asked twice by code.

Only the user approves, changes, resumes or ends an order, in the Auto-ship
dialog. The methods below "for the dialog" are all it calls. No bridge op
reaches this.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field, replace

from PySide6.QtCore import QObject, QTimer

from .. import auto_ship, event_wait as ew, lanes, plan_contracts as pc
from .. import plan_dispatch, reviewers
from .. import staged_ship as ss
from ..perf_sections import perf_section
from .event_waits import LaneReader

# a save that failed is tried again after this
RETRY_S = 15.0
# how often the target is fetched while a stage waits for its merge
FETCH_S = 20.0
# the outcome of a request is looked at this soon after it was typed
FOLLOW_MS = 1500


@dataclass
class State:
    """What the dialog paints."""
    seq: ss.Sequence
    weighed: ss.Weighed | None
    note: str                   # what the next request waits for
    lines: list                 # one progress line per stage
    problems: list              # every lane that needs the user, any stage
    pulls: list                 # open pull requests: (number, title, url)


@dataclass
class Draft:
    """The stages as edited: [{"name", "lanes": {lane key: choice key}}],
    after the ones that can't change any more."""
    stages: list = field(default_factory=list)
    token: str = ""             # what the user was looking at


@dataclass
class Checked:
    problem: str = ""
    warnings: list = field(default_factory=list)
    stages: list = field(default_factory=list)      # lists of ss.Pick
    excluded: list = field(default_factory=list)    # names


class StagedShips(QObject):

    def __init__(self, win):
        super().__init__(win)
        self.win = win
        self.reader = LaneReader(win, self._audit)
        self._settle: dict = {}     # ws id -> the commits being waited out
        self._sending: dict = {}    # ws id -> the request being typed
        self._last: dict = {}       # ws id -> (sequence id, Weighed, note)
        self._retry: dict = {}      # ws id -> not before (monotonic)
        self._woke: dict = {}       # ws id -> the conversation it slept in
        self._told: set = set()     # (sequence, stage, reason) logged
        self._poked: set = set()
        self._chips: dict = {}
        self._checking: set = set()

    # ------------------------------------------------------------ state ---

    def sequence(self, ws) -> ss.Sequence | None:
        """The order that is on or paused, None without one."""
        return ss.load(auto_ship.stages(ws.auto_ship)) \
            if ws is not None else None

    def _store(self, ws, seq) -> None:
        self.win.manager.set_auto_ship(
            ws.id, {**ws.auto_ship, "stages": seq.to_dict()})

    def _audit(self, message: str) -> None:
        self.win._store_audit(f"STAGES {message}")

    def _log(self, ws, text: str, data=None) -> None:
        self._audit(f"ws={ws.id} {text}")
        lead = self.win.manager.integrator(ws.id)
        if self.win.event_hub is not None and lead is not None:
            self.win.event_hub.lane_event(lead, f"ship in stages: {text}",
                                          data)

    def _say_once(self, ws, seq, text: str) -> None:
        """A reason that needs the user, logged once and shown as long as it
        holds."""
        key = (seq.id, seq.locked(), text)
        if key not in self._told:
            self._told.add(key)
            self._log(ws, f"on hold: {text}")

    # ------------------------------------------------------------- look ---

    @perf_section("staged_ship")
    def check(self, ws_id: str) -> None:
        """One look at a workspace whose stages are on or paused."""
        ws = self.win.manager.workspace(ws_id)
        seq = self.sequence(ws)
        if seq is None or self.win._closing or ws_id in self._checking:
            return
        self._checking.add(ws_id)       # a save or a dialog may pump events
        try:
            self._look(ws, seq)
        finally:
            self._checking.discard(ws_id)
        self._paint(ws)

    def _look(self, ws, seq) -> None:
        before = seq.to_dict()
        lead = self.win.manager.integrator(ws.id)
        sent = ws.auto_ship["sent"]
        seen = self._observe(ws, seq, lead, sent)
        over = ss.advance(seq, time.time())
        w = ss.weigh(seq, seen, sent)
        note = ""
        for stage in over:
            self._landed(ws, seq, stage)
        if seq.status == ss.ON:
            why = self._must_pause(seq, lead, seen)
            if why:
                self._pause(ws, seq, why)
        if seq.to_dict() != before:
            self._store(ws, seq)
        if seq.status == ss.DONE:
            # its requests were noted as they were typed, but not one that
            # was typed just before a restart, or work merged without one
            self.win.after_ship.shipped(ws, [
                (m.source.lane(), m.source.met) for m in seq.members()])
        if over:
            self.win._save_now()
        if seq.status == ss.DONE:
            self._forget(ws.id)
            self._log(ws, "every stage is merged. Auto-ship is off")
            return
        stage = seq.current()
        for text in w.blocked:
            self._say_once(ws, seq, text)
        if stage.request is not None:
            note = self._follow(ws, seq, stage, lead)
        elif seq.status == ss.ON:
            note = self._settle_and_ask(ws, seq, stage, lead, w, seen)
        else:
            self._settle.pop(ws.id, None)
        self._last[ws.id] = (seq.id, w, note)

    def _observe(self, ws, seq, lead, sent) -> dict:
        """Lane key -> ss.Seen of every lane that is not merged yet."""
        self.reader.keep({s.id for w in self.win.manager.workspaces
                          if (s := self.sequence(w)) is not None})
        by_lane = self.reader.by_lane()
        shas = {sha for _k, sha in sent}
        rows = {ln.key: ln for ln in self.win._auto_ship_lanes(ws, lead)}
        seen = {}
        for stage in seq.stages:
            for m in stage.members:
                if m.merged:
                    continue
                asked = stage.asked(m)
                if asked:
                    m.source.pinned = asked     # what is asked of git
                users = by_lane.get(m.key, [])
                if m.pending() and not asked:
                    look = ew.Look(gone=not users)
                else:
                    look = self.reader.look(seq.id, m.source, by_lane)
                lane = rows.get(m.key)
                if lane is not None and len(users) > 1:
                    lane = replace(lane, name=m.name)
                seen[m.key] = ss.Seen(look, lane, next(
                    (x for a in users for x in a.event_waits()
                     if x.id == m.wait), None) if m.wait else None,
                    max((a.last_submit_at() for a in users), default=0.0))
                ss.observe(m, seen[m.key], asked, shas)
                if m.source.want_read and m.source.pinned not in self._poked:
                    self._poked.add(m.source.pinned)
                    self.win.lane_service.poke()
        return seen

    def _must_pause(self, seq, lead, seen: dict) -> str:
        """What is no longer as the user approved it, "" while all is."""
        if lead is None or lead.spec.uid != seq.integrator:
            return "The integrator changed. Resume to go on with the one " \
                   "there is now."
        bases = [lead.spec.lane.get("base") or ""]
        for stage in seq.stages:
            for m in stage.members:
                if m.merged or stage.request:
                    continue
                if m.gone:
                    return f"{m.blocked}. Edit the stages to go on."
                view = seen[m.key].look.view
                bases.append(view.base if view is not None else "")
        other = next((b for b in bases if b and b != seq.target), "")
        if other:
            return (f"The lanes merge into {other} now, not into "
                    f"{seq.target}. Edit the stages to approve that.")
        return ""

    def _pause(self, ws, seq, why: str) -> None:
        seq.status, seq.why = ss.PAUSED, why
        self._settle.pop(ws.id, None)
        self._log(ws, f"paused: {why}")

    def _landed(self, ws, seq, stage) -> None:
        """A stage is on the target. Its pull request is looked up after."""
        names = ", ".join(m.name for m in stage.members)
        self._settle.pop(ws.id, None)
        self._sending.pop(ws.id, None)
        self._log(ws, f"stage {seq.number(stage)} of {len(seq.stages)} is "
                  f"merged into {seq.target} ({names})",
                  {"landed": [[m.name, m.source.met, m.source.met_in]
                              for m in stage.members]})
        for m in stage.members:
            src = m.source
            self.win.lane_ops.submit(
                src.repo, plan_dispatch.read_landing, src.lane(), src.met,
                label="stage-landed",
                callback=lambda got, _err, key=src.key: self._pull_found(
                    ws.id, seq.id, key, got))

    def _pull_found(self, ws_id: str, seq_id: str, key: str, got) -> None:
        """The pull request that brought a lane in, for the dialog's link."""
        ws = self.win.manager.workspace(ws_id)
        seq = ss.load(ws.auto_ship.get("stages")) if ws is not None else None
        pull = got[1] if got else None
        if seq is None or seq.id != seq_id or pull is None:
            return
        stage = next((s for s in seq.stages
                      if any(m.key == key for m in s.members)), None)
        row = [pull.number, pull.url]
        if stage is not None and row not in stage.pulls:
            stage.pulls.append(row)
            self._store(ws, seq)

    # ------------------------------------------------- waiting and asking ---

    def _settle_and_ask(self, ws, seq, stage, lead, w, seen) -> str:
        """Ask for `stage` once nothing holds it. Returns what it waits
        for beside its lanes."""
        entry = self._settle.get(ws.id)
        if not w.can_ship():
            if entry is not None:
                self._settle.pop(ws.id, None)
                self._audit(f"RESET ws={ws.id} "
                            f"why={(w.blocked + w.waiting)[:1]}")
            return ""
        if self.win.plans.going(ws.id):
            text = ("A plan is at work here and ships its own stages. Let it "
                    "finish or cancel it")
            self._say_once(ws, seq, text)
            return text
        if time.monotonic() < self._retry.get(ws.id, 0.0):
            return "the session could not be saved"
        sig, n = w.signature(), seq.number(stage)
        names = ", ".join(m.name for m in w.ready)
        if entry is None or entry["sig"] != sig:
            self._settle[ws.id] = {"sig": sig, "since": time.monotonic(),
                                   "wall": time.time(), "poked": False,
                                   "why": ""}
            self._log(ws, f"stage {n} is done ({names}). Asking in "
                      f"{int(auto_ship.SETTLE_S)} s if nothing changes",
                      {"lanes": [list(p) for p in sig]})
            return ""
        if time.monotonic() - entry["since"] < auto_ship.SETTLE_S:
            return ""
        # a read of each lane that began after the wait
        fresh = entry["wall"] + auto_ship.SETTLE_S
        if any(seen[m.key].lane.view.read_at < fresh for m in w.ready):
            if not entry["poked"]:
                entry["poked"] = True
                self.win.lane_service.poke()
            return "reading the lanes again"
        only = frozenset(u for m in w.ready for u in seen[m.key].lane.uids)
        done, why = self._hold(ws, lead, only, sig)
        if why:
            if entry["why"] != why:
                entry["why"] = why
                self._audit(f"WAIT ws={ws.id} why={why!r}")
            return why
        if self.win._fresh_to_ship(ws, lead):
            self._woke.pop(ws.id, None)
            return f"{lead.spec.name} starts a new conversation"
        if lead.is_asleep():
            self._woke[ws.id] = lead.spec.session_id
            self.win._wake_agent(lead)
            self._audit(f"WAKE agent={lead.spec.name!r}")
            return f"waking {lead.spec.name}"
        self._ask(ws, seq, stage, lead, w.ready, done, only)
        return ""

    def _hold(self, ws, lead, only, sig) -> tuple:
        """(MainWindow's finished lanes, why the integrator can't be asked
        now)."""
        if lead.is_limit_blocked():
            return [], f"{lead.spec.name} reached its usage limit"
        slept = self._woke.get(ws.id)
        if (slept and not lead.is_asleep() and lead.is_running()
                and lead.spec.session_id != slept):
            # only the old conversation knows what it already merged
            return [], (f"{lead.spec.name} woke up in a new conversation. "
                        "Pause and resume the stages to go on in it")
        return self.win._auto_ship_hold(ws, lead, only, sig)

    def _ask(self, ws, seq, stage, lead, members, done, only) -> None:
        stage.request = ss.Request(
            uuid.uuid4().hex, time.time(),
            [[m.key, m.source.branch, m.source.pinned] for m in members],
            session=lead.spec.session_id or "")
        self._store(ws, seq)
        # on disk before anything is typed: a kill from here on must not ask
        # a second time at the next launch
        if not self.win._save_now():
            stage.request = None
            self._store(ws, seq)
            self._retry[ws.id] = time.monotonic() + RETRY_S
            self._audit(f"NOT-SAVED ws={ws.id}")
            return
        self._settle.pop(ws.id, None)
        self._woke.pop(ws.id, None)
        names = ", ".join(m.name for m in members)
        self._log(ws, f"asked {lead.spec.name} to ship stage "
                  f"{seq.number(stage)} of {len(seq.stages)} ({names})",
                  {"lanes": [list(row) for row in stage.request.work]})
        self._sending[ws.id] = {
            "id": stage.request.id, "agent": lead,
            "typed": lead.typed_tasks(), "submitted": lead.last_submit_at()}
        self.win._send_ship(lead, done, only)
        QTimer.singleShot(FOLLOW_MS, self, lambda: self.check(ws.id))

    def _follow(self, ws, seq, stage, lead) -> str:
        """A stage that was asked for: what became of the request, and
        whether the integrator is still on it."""
        req = stage.request
        if req.state == ss.ASKING:
            entry = self._sending.get(ws.id)
            if entry is not None and entry["id"] == req.id:
                got = plan_dispatch.ship_outcome(self.win, entry)
                if got is None:
                    return ""
                self._sending.pop(ws.id, None)
                self._settled(ws, seq, stage, *got)
            else:
                self._recover(ws, seq, stage, lead)
        if stage.request is None:
            return ""
        first = stage.unmerged()[0].source
        self.reader.fetch(first.repo, seq.target, FETCH_S, lambda _ok, _err:
                          self.win.lane_service.poke())
        if req.state == ss.UNSURE:
            self._say_once(ws, seq, req.why)
            return req.why
        if req.state != ss.ASKED or lead is None:
            return ""
        got = plan_dispatch.stuck(self.win, lead)
        why = got[1] if got else ""
        if not why and plan_dispatch.idle(lead, req.at):
            why = (f"{lead.spec.name} stopped before stage "
                   f"{seq.number(stage)} was merged. Read its last reply, "
                   "then tell it how to go on, or ask again")
        if why:
            self._say_once(ws, seq, why)
        return why

    def _settled(self, ws, seq, stage, outcome: str, why: str) -> None:
        """A request's outcome is known."""
        req = stage.request
        if outcome == pc.DONE:
            req.state, req.why = ss.ASKED, ""
        elif outcome == pc.HELD:
            # not a character was typed. The user goes on when they are
            # ready: a retry by code could go on for hours
            stage.request = None
            if seq.status == ss.ON:
                self._pause(ws, seq, f"{why}, so stage {seq.number(stage)} "
                            "was not asked for. Resume to try again.")
        else:
            req.state = ss.UNSURE
            req.why = (f"{why or 'AI Hive closed while the request went in.'} "
                       "Check the integrator's conversation: stage "
                       f"{seq.number(stage)} may have been asked for")
        self._store(ws, seq)
        self.win._save_now()

    def _recover(self, ws, seq, stage, lead) -> None:
        """AI Hive closed while the request was going in. The target was
        looked at first: what landed needs no answer."""
        req, left = stage.request, stage.unmerged()
        if any(not m.looked for m in left):
            return
        rows = [r for r in req.work if any(m.key == r[0] for m in left)]
        # `sent` is no evidence: it is noted before the Enter goes in
        if lead is None or (lead.spec.session_id or "") != req.session:
            outcome = pc.UNSURE
        else:
            said = {plan_dispatch._was_said(lead, f"{branch} at {sha[:12]}")
                    for _k, branch, sha in rows}
            outcome = (pc.DONE if said == {True} else
                       "" if said == {False} else pc.UNSURE)
        if outcome:
            self._settled(ws, seq, stage, outcome, "")
            return
        # its conversation shows that nothing went in: the wait starts over
        self._audit(f"NOT-ASKED ws={ws.id} stage={seq.number(stage)}")
        self._take_back(ws, seq, stage)

    def _take_back(self, ws, seq, stage) -> None:
        """The stage counts as not asked for, so it can be: with the commits
        it was asked for, since what its lanes were sent meanwhile was not
        looked at."""
        work = [[key, sha] for key, _b, sha in stage.request.work]
        for m in stage.unmerged():
            m.seal(stage.asked(m))
        stage.request = None
        self.win.manager.set_auto_ship(ws.id, {
            **ws.auto_ship, "stages": seq.to_dict(),
            "sent": [p for p in ws.auto_ship["sent"] if p not in work]})
        self.win._save_now()

    def delivered(self, agent, wait) -> None:
        """EventWaits sent a scheduled message. Its lane's task begins now.
        The caller saves this together with the message's own end."""
        ws = self.win.manager.workspace_of(agent.id)
        seq = self.sequence(ws)
        if seq is None or not agent.spec.lane:
            return
        key = auto_ship.lane_key(agent.spec.lane["root"])
        for m in seq.members():
            if (m.pending() and m.key == key and m.wait == wait.id
                    and m.mark == ss.mark(wait)):
                view = agent.lane_view
                m.deliver(view.head if view is not None else "", time.time())
                self._store(ws, seq)
                self._audit(f"STARTED ws={ws.id} agent={agent.spec.name!r}")

    def _forget(self, ws_id: str) -> None:
        for d in (self._settle, self._sending, self._last, self._retry,
                  self._woke):
            d.pop(ws_id, None)

    # ---------------------------------------------------------- the chip ---

    def _paint(self, ws) -> None:
        text = self.chip(ws)
        if self._chips.get(ws.id) != text:
            self._chips[ws.id] = text
            self.win._refresh_integrator_chip(ws.id)

    def _weighed(self, ws, seq) -> tuple:
        sid, w, note = self._last.get(ws.id, ("", None, ""))
        return (w, note) if sid == seq.id else (None, "")

    def chip(self, ws) -> str:
        seq = self.sequence(ws)
        if seq is None:
            return ""
        w, note = self._weighed(ws, seq)
        stage = seq.current()
        if (note and seq.status == ss.ON and stage.request is not None):
            # the integrator stopped short, or the request is unsure
            return f"Stage {seq.number(stage)}/{len(seq.stages)} · needs you"
        return ss.chip(seq, w)

    def describe(self, ws) -> str:
        """For the chip's menu: "stage 2 of 4"."""
        seq = self.sequence(ws)
        if seq is None:
            return ""
        at = f"stage {seq.number(seq.current())} of {len(seq.stages)}"
        return f"{at}, paused" if seq.status == ss.PAUSED else at

    def status_text(self, ws) -> str:
        """What the order waits for right now, in a sentence or two."""
        seq = self.sequence(ws)
        if seq is None:
            return ""
        if seq.status == ss.PAUSED:
            return f"Paused. {seq.why}".strip()
        w, note = self._weighed(ws, seq)
        if w is None:
            return "Reading the lanes."
        if seq.current().request is not None:
            return (f"{note}." if note else
                    ss.progress(seq, seq.current(), w) + ".")
        if w.blocked or w.waiting:
            return "Waiting: " + "; ".join((w.blocked + w.waiting)[:6]) + "."
        entry = self._settle.get(ws.id)
        if note:
            return f"All set. Waiting: {note}."
        left = (auto_ship.SETTLE_S - (time.monotonic() - entry["since"])
                if entry else auto_ship.SETTLE_S)
        return f"All set: asking in {max(0, int(left))} s if nothing changes."

    # ---------------------------------------------------- for the dialog ---

    def state(self, ws_id: str) -> State | None:
        ws = self.win.manager.workspace(ws_id)
        seq = self.sequence(ws)
        if seq is None:
            return None
        w, _note = self._weighed(ws, seq)
        problems = []
        if w is not None:
            # the later stages' lanes, as the last look left them
            seen = self._observe(ws, seq, self.win.manager.integrator(ws_id),
                                 ws.auto_ship["sent"])
            problems = [m.blocked for m in seq.members()
                        if m.key in seen and m.blocked]
        return State(seq, w, self.status_text(ws),
                     [ss.progress(seq, s, w) for s in seq.stages], problems,
                     self._open_pulls(ws, seq))

    def _open_pulls(self, ws, seq) -> list:
        """The repository's open pull requests while a stage ships, from the
        header's Open repo list."""
        if seq.current().request is None:
            return []
        self.win._load_repo_activity(ws.id)
        rows = (self.win._repo_activity.get(ws.id) or {}).get("result") or {}
        return [(p["number"], p["title"], p["url"])
                for p in rows.get("pull_requests") or ()
                if p["state"] == "open"]

    def unreadable(self, ws_id: str) -> bool:
        """The saved order could not be read, so nothing ships."""
        ws = self.win.manager.workspace(ws_id)
        got = ws.auto_ship.get("stages") if ws is not None else None
        return bool(got) and got.get("status") == ss.BROKEN

    def token(self, ws_id: str) -> str:
        """Changes whenever what an edit was based on does."""
        seq = self.sequence(self.win.manager.workspace(ws_id))
        return (f"{seq.id}:{seq.locked()}:{seq.approved_at}"
                if seq is not None else "")

    def target(self, ws_id: str) -> str:
        lead = self.win.manager.integrator(ws_id)
        if lead is None:
            return "main"
        view = lead.lane_view
        return ((view.base if view is not None else "")
                or (lead.spec.lane or {}).get("base")
                or self.win.event_waits.base_name(lead))

    def _held(self, ws) -> list:
        return [(auto_ship.lane_key(a.spec.lane["root"]), w)
                for a in ws.agents if a.spec.lane for w in a.event_waits()]

    def options(self, ws_id: str) -> list:
        """Every lane but the integrator's (ss.LaneOption), and the agents
        without one with the reason."""
        win = self.win
        ws, lead = win.manager.workspace(ws_id), win.manager.integrator(ws_id)
        if lead is None:
            return []
        held, seq = self._held(ws), self.sequence(ws)
        kept = {}
        if seq is not None:
            self._observe(ws, seq, lead, ws.auto_ship["sent"])
            kept = {m.key: m for s in seq.stages[seq.locked():]
                    for m in s.members if not m.blocked}
        rows = {ln.key: ln for ln in win._auto_ship_lanes(ws, lead)}
        out = []
        for opt in win.event_waits.options(lead):
            lane = rows.get(opt.key)
            if not opt.key or lane is None:
                out.append(ss.LaneOption(opt))
                continue
            users = [a for a in ws.agents if a.spec.uid in lane.uids]
            v = lane.view
            flagged = opt.ready == ew.DONE
            out.append(ss.LaneOption(
                opt, ss.choices(opt, [w for k, w in held if k == opt.key],
                                lane.working, kept.get(opt.key)),
                "; ".join(dict.fromkeys(reviewers.summary(
                    win.manager.effective_reviewers(ws, a)) for a in users)),
                any(a.pending_scheduled() for a in users),
                v.issues_text() if flagged else "",
                flagged and [opt.key, opt.work] in ws.auto_ship["sent"]))
        return out

    def propose(self, ws_id: str) -> tuple:
        """(chains, notes) from the scheduled messages (ss.infer). It only
        reads."""
        ws = self.win.manager.workspace(ws_id)
        names = {o.key: o.name for o in self.options(ws_id)
                 if o.key and not o.opt.reason}
        return ss.infer(self._held(ws), names, self.target(ws_id))

    def drafted(self, ws_id: str) -> Draft:
        """The stages that can still change, as a draft."""
        seq = self.sequence(self.win.manager.workspace(ws_id))
        if seq is None:
            return Draft([], "")
        offers = {o.key: o for o in self.options(ws_id)}
        return Draft([{"name": s.name, "lanes": {
            m.key: offers[m.key].default() if m.key in offers else ""
            for m in s.members}} for s in seq.stages[seq.locked():]],
            self.token(ws_id))

    def check_draft(self, ws_id: str, draft: Draft) -> Checked:
        """Whether these stages can be approved, and what to know first."""
        ws, lead = (self.win.manager.workspace(ws_id),
                    self.win.manager.integrator(ws_id))
        if lead is None:
            return Checked("The workspace has no integrator any more.")
        if draft.token != self.token(ws_id):
            return Checked("The stages moved on while you edited them. "
                           "Close this and open it again.")
        options = {o.key: o for o in self.options(ws_id) if o.key}
        seq = self.sequence(ws)
        locked = seq.stages[:seq.locked()] if seq is not None else []
        fixed = {m.key for s in locked for m in s.members}
        got, taken, problem = Checked(), set(fixed), ""
        target, repo = self.target(ws_id), lead.spec.lane["repo"]
        for n, row in enumerate(draft.stages, len(locked) + 1):
            picks = []
            if not row["lanes"]:
                problem = problem or f"Stage {n} has no lane."
            for key, picked in row["lanes"].items():
                o = options.get(key)
                if o is None:
                    problem = problem or (f"A lane of stage {n} is gone. "
                                          "Take it out of the stage.")
                    continue
                choice = o.choice(picked)
                if key in taken:
                    problem = problem or (f"{o.name} is in two stages. A "
                                          "lane ships once.")
                elif o.opt.reason:
                    problem = problem or (f"{o.name} can't ship: "
                                          f"{o.opt.reason}.")
                elif choice is None:
                    problem = problem or (f"Pick which task of {o.name} "
                                          "ships.")
                elif ((o.opt.lane.get("base") or target) != target
                      or not lanes.same_path(o.opt.lane["repo"], repo)):
                    problem = problem or (f"{o.name} does not merge into "
                                          f"{target} of this repository.")
                taken.add(key)
                if choice is not None:
                    picks.append(ss.Pick(o, choice))
            got.stages.append(picks)
        if not draft.stages and all(s.merged_at for s in locked):
            problem = "Add a stage and pick its lanes."
        got.excluded = [o.name for o in options.values()
                        if o.key not in taken]
        # what is merged or on its way counts as there
        ahead = [[ss.Pick(ss.LaneOption(ew.Option(m.name, m.source.lane())),
                          ss.Choice(ss.KEEP, ss.KEEP, m.about, member=m))
                  for m in s.members] for s in locked]
        got.problem = problem or ss.order_problem(ahead + got.stages, target)
        got.warnings = ss.warnings(got.stages)
        return got

    def drafted_stages(self, ws_id: str, draft: Draft, got: Checked,
                       now: float) -> list:
        """Every stage as it would be approved."""
        seq = self.sequence(self.win.manager.workspace(ws_id))
        return (seq.stages[:seq.locked()] if seq is not None else []) + [
            ss.Stage([ss.capture(p.option, p.choice, now) for p in picks],
                     row["name"].strip()[:ss.MAX_NAME])
            for row, picks in zip(draft.stages, got.stages)]

    def approve(self, ws_id: str, draft: Draft) -> str:
        """The user approved these stages. "" when they are on, else why
        not."""
        ws, lead = (self.win.manager.workspace(ws_id),
                    self.win.manager.integrator(ws_id))
        if self.win.plans.going(ws_id):
            return ("A plan is at work in this workspace, and it ships its "
                    "own stages. Let it finish or cancel it first.")
        got = self.check_draft(ws_id, draft)
        if got.problem:
            return got.problem
        if lead is not None and self.win.manager.click_only(lead):
            return self.win.manager.click_only(lead)
        old, now = self.sequence(ws), time.time()
        stages = self.drafted_stages(ws_id, draft, got, now)
        said = ss.changes(old, stages) if old is not None else []
        seq = ss.Sequence(lead.spec.uid, self.target(ws_id), stages,
                          approved_at=now)
        if old is not None:
            seq.id = old.id
        kept = ws.auto_ship
        self.win.manager.set_auto_ship(ws_id, {
            **kept, "on": False, "all": True, "uids": [],
            "stages": seq.to_dict()})
        if not self.win._save_now():
            self.win.manager.set_auto_ship(ws_id, kept)
            return ("AI Hive could not save the stages, so nothing was "
                    "approved. Check the disk, then try again.")
        typing = self._sending.get(ws_id)
        self._forget(ws_id)
        if typing is not None and old is not None:
            self._sending[ws_id] = typing       # its stage is still there
        self.win._drop_auto_ship_wait(ws_id)
        self._log(ws, "approved " + ", then ".join(
            " + ".join(m.name for m in s.members) for s in stages)
            + (f" (changed: {'; '.join(said)})" if said else ""),
            {"target": seq.target, "stages": [
                [[m.name, m.about] for m in s.members] for s in stages]})
        self.win._sync_auto_ship_timer()
        self.win.lane_service.poke()
        self.check(ws_id)
        self._refresh(ws)
        return ""

    def _refresh(self, ws) -> None:
        self._chips.pop(ws.id, None)
        self._paint(ws)

    def pause(self, ws_id: str) -> None:
        ws = self.win.manager.workspace(ws_id)
        seq = self.sequence(ws)
        if seq is not None and seq.status == ss.ON:
            self._pause(ws, seq, "You paused it. Nothing more is asked of "
                        "the integrator until you resume.")
            self._store(ws, seq)
            self.win._save_now()
            self._refresh(ws)

    def resume(self, ws_id: str) -> str:
        """The user goes on, with the integrator there is now. "" when it
        does, else why not."""
        ws, lead = (self.win.manager.workspace(ws_id),
                    self.win.manager.integrator(ws_id))
        seq = self.sequence(ws)
        if seq is None or seq.status != ss.PAUSED:
            return ""
        if lead is None:
            return "Make an agent the integrator first."
        if self.win.manager.click_only(lead):
            return self.win.manager.click_only(lead)
        if self.win.plans.going(ws_id):
            return ("A plan is at work in this workspace, and it ships its "
                    "own stages. Let it finish or cancel it first.")
        if lead.spec.uid != seq.integrator:
            self._log(ws, f"{lead.spec.name} is the integrator now")
        seq.integrator, seq.status, seq.why = lead.spec.uid, ss.ON, ""
        self._store(ws, seq)
        if not self.win._save_now():
            self._audit(f"NOT-SAVED ws={ws_id} resume")
        self._woke.pop(ws_id, None)
        self._settle.pop(ws_id, None)
        self._log(ws, "resumed")
        self.check(ws_id)
        self._refresh(ws)
        return ""

    def end(self, ws_id: str) -> None:
        """The user cancels the order. Lanes, pull requests and scheduled
        messages stay as they are."""
        ws = self.win.manager.workspace(ws_id)
        if ws is None or "stages" not in ws.auto_ship:
            return
        if self.sequence(ws) is not None:
            self._log(ws, "ended by you")
            self.win.after_ship.stages_ended(ws_id)
        self.win.manager.set_auto_ship(ws_id, {
            k: v for k, v in ws.auto_ship.items() if k != "stages"})
        self._forget(ws_id)
        self.win._save_now()
        self.win._sync_auto_ship_timer()
        self._refresh(ws)

    def can_ask_again(self, ws_id: str) -> bool:
        seq = self.sequence(self.win.manager.workspace(ws_id))
        return (seq is not None and seq.current().request is not None
                and seq.current().request.state != ss.ASKING)

    def ask_again(self, ws_id: str) -> None:
        """The user wants the stage's request typed once more. The lanes are
        waited out again first."""
        ws = self.win.manager.workspace(ws_id)
        if not self.can_ask_again(ws_id):
            return
        seq = self.sequence(ws)
        stage = seq.current()
        self._take_back(ws, seq, stage)
        self._log(ws, f"you had stage {seq.number(stage)} asked for again")
        self.check(ws_id)
        self._refresh(ws)

    def confirm_asked(self, ws_id: str) -> None:
        """The user looked: the unsure request did go in."""
        ws = self.win.manager.workspace(ws_id)
        seq = self.sequence(ws)
        req = seq.current().request if seq is not None else None
        if req is None or req.state != ss.UNSURE:
            return
        req.state, req.why = ss.ASKED, ""
        self._store(ws, seq)
        self.win._save_now()
        self._log(ws, "you confirmed that the integrator was asked")
        self.check(ws_id)
        self._refresh(ws)
