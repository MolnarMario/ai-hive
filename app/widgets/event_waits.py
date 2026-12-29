"""EventWaits: watches the lanes messages wait for, and sends each message
once (app/event_wait.py has the rules and the saved record).

Owned by MainWindow and driven by its one-second schedule tick, which runs
only while some message is held. It adds no lane poll of its own: LaneService
reads the lanes, and only when a source's head, base or flag moved is git
asked the one thing a LaneView can't say (`lanes.work_facts`), on the LaneOps
queue.

Delivery is the scheduled messages' own path, `TerminalAgent.nudge`, behind
the same holds plus three: the agent's turn must be over, it must not be
asking something, and the conversation must be the one the user armed the
wait for. In order:

1. the recipient's lane gets the merged work (`lanes.bring_in`) when the
   user asked for that. Fast-forward only, through the lane queue.
2. an agent asleep to free memory is woken, one per tick.
3. the wait is SENDING on disk before a character is typed.
4. its Enter is written: the wait goes, and the session is saved at once.

Only the user arms a wait, in the dialog. No bridge op reaches this.
"""

from __future__ import annotations

import time

from PySide6.QtCore import QObject

from .. import auto_ship, event_wait as ew, lanes, session_hook, session_sync
from .. import lane_service as lane_svc
from .. import transcripts
from ..perf_sections import perf_section

# a lane update that was refused, or a lane read that failed, is tried again
RETRY_S = 15.0
# how often a source whose card closed is looked at again: its work may
# still land from the integrator's branch
GONE_READ_S = 15.0


def _never_written(agent, sid: str) -> bool:
    """`sid` never held a message, so nothing is lost by another one taking
    its place: a new agent's id is minted again when it is started before
    anyone typed to it (TerminalAgent._recover_missing_resume_target)."""
    provider = agent.spec.provider
    if provider == "claude":
        return session_sync.written_nowhere(sid)
    if provider == "gemini":
        return not session_sync.gemini_transcript_exists(agent.spec.cwd, sid)
    if provider == "grok":
        return not transcripts.grok_session_exists(sid)
    return False        # Codex and Muse get an id with their first message


class LaneReader:
    """What the lanes that event_wait.Sources name hold, for a message that
    waits for them and for a staged ship (staged_ships.py). `owner` is the id
    of either: each asks its own question about a lane."""

    def __init__(self, win, audit):
        self.win, self.audit = win, audit
        self._facts: dict = {}      # (owner, lane key) -> last read
        self._reading: set = set()
        self._fetched: dict = {}    # repo -> monotonic

    def by_lane(self) -> dict:
        """Lane key -> the agents that work there."""
        out: dict = {}
        for a in self.win.manager.all_agents():
            if a.spec.lane:
                out.setdefault(auto_ship.lane_key(a.spec.lane["root"]),
                               []).append(a)
        return out

    def keep(self, owners: set) -> None:
        self._facts = {k: v for k, v in self._facts.items()
                       if k[0] in owners}

    def look(self, owner: str, src, by_lane: dict) -> ew.Look:
        users = by_lane.get(src.key, [])
        view = next((a.lane_view for a in users if a.lane_view is not None),
                    None)
        now, mono = time.time(), time.monotonic()
        look = ew.Look(
            view=view, gone=not users, now=now, mono=mono,
            working=any(self.win._lane_agent_working(a) for a in users),
            integrator=any(self.win.manager.is_integrator(a) for a in users))
        if users and view is None:
            return look             # not read yet, or being created
        moved = ((view.head, view.base_head, view.exists,
                  tuple(view.done_issues)) if view is not None
                 else ("gone", int(mono // GONE_READ_S)))
        key, asked = (owner, src.key), (src.question(), moved)
        rec = self._facts.get(key)
        if rec is None or rec["asked"] != asked or (
                rec["facts"] is None and mono >= rec["retry"]):
            self._read(key, asked, src)
        elif rec["facts"] is None:
            src.note = "its lane could not be read"
        elif view is None or not view.exists \
                or rec["facts"].head == view.head:
            look.facts = rec["facts"]
        return look

    def _read(self, key, asked, src) -> None:
        if key in self._reading:
            return
        self._reading.add(key)

        def done(facts, error):
            self._reading.discard(key)
            self._facts[key] = {"asked": asked, "facts": facts,
                                "retry": time.monotonic() + RETRY_S}
            if error is not None:
                self.audit(f"READ-FAIL root={src.root}: {error}")
        self.win.lane_ops.submit(
            src.repo, lanes.work_facts, src.lane(), src.start, src.since,
            src.pinned, src.seen, label="event-read", callback=done)

    def fetch(self, repo: str, base: str, every_s: float, then=None) -> None:
        """Fetch the base unless that was done less than `every_s` ago."""
        last, mono = self._fetched.get(repo), time.monotonic()
        if last is None or mono - last >= every_s:
            self._fetched[repo] = mono
            self.win.lane_ops.submit(repo, lanes.fetch_base, repo, base,
                                     label="fetch", exclusive=False,
                                     callback=then)


class EventWaits(QObject):

    def __init__(self, win):
        super().__init__(win)
        self.win = win
        self.reader = LaneReader(win, self._audit)
        self._updating: set = set()     # wait ids with a lane update queued
        self._updated: dict = {}        # wait id -> when its lane was ready
        self._retry: dict = {}          # wait id -> (monotonic, status)
        self._told: set = set()         # (wait id, reason) already logged
        self._poked: set = set()
        self._blank: dict = {}          # (old id, new id) -> _never_written

    # -------------------------------------------------------------- tick ---

    @perf_section("event_waits")
    def tick(self) -> None:
        held = [(a, w) for a in self.win.manager.all_agents()
                for w in a.event_waits()]
        if not held:
            self.reader.keep(set())
            return
        by_lane = self.reader.by_lane()
        ids = {w.id for _a, w in held}
        self.reader.keep(ids)
        self._retry = {k: v for k, v in self._retry.items() if k in ids}
        for agent, wait in held:
            self._step(agent, wait, by_lane)

    def _step(self, agent, wait, by_lane: dict) -> None:
        if wait.state == ew.SENDING:
            agent.set_event_status(wait, "Sending", ew.QUIET)
            return
        if wait.state == ew.UNSURE:
            self._attention(agent, wait, "Check whether this was sent",
                            wait.why)
            return
        changed = False
        for src in wait.sources:
            if src.met and wait.trigger != ew.DONE:
                continue
            look = self.reader.look(wait.id, src, by_lane)
            if (look.view is None and wait.trigger == ew.MERGED
                    and not self.win.lane_service.is_running()):
                # with no lane left anywhere LaneService fetches nothing, so
                # the base would never be seen to move
                self.reader.fetch(src.repo, src.base,
                                  lane_svc.FETCH_MS / 1000)
            changed |= ew.observe(src, wait.trigger, look)
            if src.want_read and (wait.id, src.pinned) not in self._poked:
                # once: a poke restarts its own timer
                self._poked.add((wait.id, src.pinned))
                self.win.lane_service.poke()
        if changed:
            agent.event_waits_edited()
        if self._other_conversation(agent, wait):
            self._attention(agent, wait, "Its conversation changed",
                            "the agent is in another conversation now")
            return
        broken = wait.broken()
        if broken:
            self._attention(agent, wait, broken, broken)
        elif not wait.ready():
            agent.set_event_status(wait, wait.waiting_line(), ew.QUIET)
        else:
            self._deliver(agent, wait)

    def _attention(self, agent, wait, status: str, why: str) -> None:
        agent.set_event_status(wait, status, ew.ATTENTION)
        if (wait.id, why) in self._told:
            return
        self._told.add((wait.id, why))
        self._audit(f"NEEDS-USER agent={agent.spec.name} ({why})")
        if self.win.event_hub is not None:
            self.win.event_hub.scheduled(agent, False, wait.text, why)

    def _audit(self, message: str) -> None:
        self.win._schedule_audit(f"EVENT {message}")

    # ---------------------------------------------------------- delivery ---

    def _other_conversation(self, agent, wait) -> bool:
        """The agent has left the conversation the wait was armed for. One
        that had no message in it yet simply becomes the current one."""
        sid = agent.spec.session_id
        if sid == wait.session:
            return False
        blank = not wait.session
        if not blank:
            pair = (wait.session, sid)
            if pair not in self._blank:
                self._blank[pair] = _never_written(agent, wait.session)
            blank = self._blank[pair]
        if blank and sid:
            wait.session = sid
            agent.event_waits_edited()
        return not blank

    def _hold(self, agent, wait) -> str:
        """What keeps a ready message out of the agent right now, or ""."""
        if not agent.is_running():
            return ("Agent is starting" if agent.start_coming()
                    else "Start the agent first")
        if agent.is_limit_blocked():
            return "Usage limit reached"
        if not agent.prompt_ready():
            return "Agent is starting"
        if agent.is_waiting():
            return "Answer its question first"
        if agent.is_busy() or agent.turn_pending():
            return "Waiting for its turn to end"
        if self._draft(agent):
            return "Finish your draft first"
        why = self.win._schedule_hold(agent)
        return ("Finish your draft first" if why.startswith("a draft")
                else why[:1].upper() + why[1:])

    def _draft(self, agent) -> bool:
        """_maybe_draft takes any key in a box other than Claude's as a
        draft until a line is sent. The Escape that clears a scheduled text
        is one too, so in Codex a box that is seen to be empty decides. An
        empty Gemini, Grok or Muse box is not recognized for sure, so there
        it takes that Escape as the last key and its text gone."""
        if not self.win._maybe_draft(agent):
            return False
        card = self.win._card_for_agent(agent.id)
        if card is None or agent.spec.provider == "claude":
            return True
        if agent.spec.provider == "openai":
            return not card.codex_box_empty()
        at, text = self.win._draft_cleared.get(agent.id, (0.0, ""))
        return (agent.last_key_at() != at or card.has_draft()
                or card.input_box_shows(text))

    def _deliver(self, agent, wait) -> None:
        if wait.id in self._updating:
            return
        until, said = self._retry.get(wait.id, (0.0, ""))
        if time.monotonic() < until:
            agent.set_event_status(wait, said, ew.HELD)
            return
        update = (wait.update and wait.trigger == ew.MERGED
                  and not wait.bypass)
        if agent.is_asleep():
            # its lane first, so it wakes up on the new code
            fresh = time.monotonic() - self._updated.get(wait.id, -1e9)
            if update and fresh >= RETRY_S:
                self._update_lane(agent, wait)
                return
            agent.set_event_status(wait, "Ready · Waking the agent", ew.HELD)
            if not self.win._schedule_woke and self.win._wake_agent(agent):
                self.win._schedule_woke = True
                self._audit(f"WAKE agent={agent.spec.name}")
            return
        hold = self._hold(agent, wait)
        if hold:
            agent.set_event_status(wait, f"Ready · {hold}", ew.HELD)
        elif update:
            self._update_lane(agent, wait)
        else:
            self._send(agent, wait)

    def _update_lane(self, agent, wait) -> None:
        win, lane = self.win, dict(agent.spec.lane or {})
        mates = win.manager.lane_mates(agent)
        if not lane or any(
                u in win._lane_pending or u in win._lane_adopting
                for u in [agent.spec.uid] + [m.spec.uid for m in mates]):
            agent.set_event_status(
                wait, "Ready · Its lane is being set up" if lane
                else "Ready · It has no lane to update", ew.HELD)
            return
        agent.set_event_status(wait, "Ready · Checking its lane", ew.HELD)
        self._updating.add(wait.id)
        work = [(s.met, s.met_in) for s in wait.met()]
        win.lane_ops.submit(
            lane["repo"], lanes.bring_in, lane, work, bool(mates),
            label="event-update",
            callback=lambda res, err: self._lane_updated(
                agent.id, wait, lane, res, err))

    def _lane_updated(self, agent_id: str, wait, lane: dict, moved,
                      error) -> None:
        self._updating.discard(wait.id)
        win = self.win
        agent = next((a for a in win.manager.all_agents()
                      if a.id == agent_id), None)
        if moved:
            self._audit(f"LANE-REFRESH root={lane['root']} to={moved}")
            self._tell_lane_moved(agent, lane, moved)
            win.lane_service.poke()
        if (win._closing or agent is None
                or agent.find_event_wait(wait.id) is not wait
                or wait.state != ew.WAITING):
            return              # cancelled, edited or closed meanwhile
        if error is not None:
            said = f"Ready · Lane not updated: {error}"
            if self._retry.get(wait.id, (0, ""))[1] != said:
                self._audit(f"HOLD agent={agent.spec.name} "
                            f"{getattr(error, 'code', 'error')}: {error}")
            self._retry[wait.id] = (time.monotonic() + RETRY_S, said)
            agent.set_event_status(wait, said, ew.HELD)
            return
        self._retry.pop(wait.id, None)
        self._updated[wait.id] = time.monotonic()
        # the queue took a moment: anything may have changed. A hold leaves
        # it to the next tick, which checks the lane again too
        if (wait.ready() and not wait.broken() and not agent.is_asleep()
                and lanes.same_lane(agent.spec.lane, lane)
                and not self._other_conversation(agent, wait)
                and not self._hold(agent, wait)):
            self._send(agent, wait)

    def _tell_lane_moved(self, agent, lane: dict, moved: str) -> None:
        """The lane's files changed under its agent (_refresh_idle_lanes
        tells it the same way)."""
        ws = (self.win.manager.workspace_of(agent.id)
              if agent is not None else None)
        if ws is None or ws.board is None:
            return
        for uid in self.win._lane_notice_uids(ws, agent.spec.uid, lane):
            try:
                session_hook.append_notice(
                    lane_svc.notices_path(ws, uid),
                    f"refresh|{time.time():.3f}",
                    f"AI Hive fast-forwarded your lane to {moved} for a "
                    f"scheduled message. Files in your lane may have changed "
                    f"since you read them; read a file again before you edit "
                    f"it.")
            except OSError:
                pass

    def _send(self, agent, wait) -> None:
        wait.state = ew.SENDING
        agent.event_waits_edited()
        # on disk before anything is typed: a kill from here on must not
        # send it again at the next launch
        if not self.win._save_now():
            wait.state = ew.WAITING
            agent.event_waits_edited()
            said = "Ready · The session could not be saved"
            self._retry[wait.id] = (time.monotonic() + RETRY_S, said)
            agent.set_event_status(wait, said, ew.HELD)
            return
        agent.set_event_status(wait, "Sending", ew.QUIET)
        if not agent.nudge(wait.text,
                           lambda ok: self._sent(agent, wait, ok)):
            # every other reason to refuse was checked just now, so the
            # write itself failed, and part of the text may be in the box
            self._unsure(agent, wait, "the text could not be typed in "
                                      "completely")

    def _sent(self, agent, wait, ok: bool) -> None:
        if not ok:
            self._unsure(agent, wait,
                         "it was typed in, but its Enter could not go in")
            return
        after = wait.revisions()
        self.win.staged_ships.delivered(agent, wait)
        agent.drop_event_wait(wait.id, sent=True)
        self.win._save_now()
        agent.notice("[scheduled message sent]")
        if self.win.event_hub is not None:
            self.win.event_hub.scheduled(agent, True, wait.text, after=after)
        self._audit(f"SENT agent={agent.spec.name} on={wait.trigger}"
                    + (" send-now" if wait.bypass else "") + " after="
                    + ",".join(f"{r['branch']}@{r['sha'][:7]}"
                               for r in after))

    def _unsure(self, agent, wait, why: str) -> None:
        wait.state, wait.why, wait.bypass = ew.UNSURE, why, False
        agent.event_waits_edited()
        self.win._save_now()
        self._attention(agent, wait, "Check whether this was sent", why)

    # ------------------------------------------------ for the dialog ---

    def send_now(self, agent, wait) -> str:
        """The user's Send now: skip the conditions and the lane update,
        never a hold. "" when it is on its way, else why not."""
        if agent.find_event_wait(wait.id) is not wait \
                or wait.state == ew.SENDING:
            return ""
        if self._other_conversation(agent, wait):
            return (f"{agent.spec.name} is in another conversation than the "
                    f"one this was scheduled for. Edit the message and save "
                    f"it to send it to the current one.")
        wait.state, wait.why, wait.bypass = ew.WAITING, "", True
        self._retry.pop(wait.id, None)
        agent.event_waits_edited()
        self._audit(f"SEND-NOW agent={agent.spec.name}")
        self.win._sync_schedule_timer()
        return ""

    def send_now_warning(self, agent, wait) -> str:
        """What the user should know before Send now, or ""."""
        if wait.state == ew.UNSURE:
            return (f"{wait.why[:1].upper()}{wait.why[1:].rstrip('.')}. If "
                    f"it did go in, sending it now sends it twice.")
        left = ", ".join(s.name for s in wait.unmet())
        if wait.trigger == ew.MERGED and left:
            return (f"The work of {left} is not merged yet, so its code is "
                    f"missing for {agent.spec.name}.")
        if left:
            return f"Still waiting for {left}, whose work may be unfinished."
        if wait.trigger == ew.MERGED and wait.update:
            return (f"{agent.spec.name}'s lane will not be updated, so the "
                    f"merged code may be missing from it.")
        return ""

    def options(self, agent) -> list:
        """Every lane of the agent's workspace as a source (ew.Option), and
        the agents that can't be one with the reason."""
        win = self.win
        ws = win.manager.workspace_of(agent.id)
        out: dict = {}
        for a in (ws.agents if ws is not None else []):
            if a is agent or win.manager.is_planner(a):
                continue        # the Planner ships nothing to wait for
            lane = a.spec.lane
            if not lane:
                if a.is_pty and a.spec.provider:
                    out[a.id] = ew.Option(name=a.spec.name,
                                          reason="has no lane")
                continue
            key = auto_ship.lane_key(lane["root"])
            if key in out:
                out[key].name += f" + {a.spec.name}"
                if (win._lane_agent_working(a)
                        and out[key].status == "No work yet"):
                    out[key].status = "Working"
                continue
            opt = out[key] = ew.Option(name=a.spec.name, lane=dict(lane))
            v = a.lane_view
            if lanes.same_lane(lane, agent.spec.lane):
                opt.reason = f"works in {agent.spec.name}'s own lane"
            elif win.manager.is_integrator(a):
                opt.reason = "is the integrator"
            elif v is None or a.spec.uid in win._lane_pending:
                opt.reason = "its lane has not been read yet"
            elif not v.exists or v.error or not v.head:
                opt.reason = "its lane could not be read"
            else:
                opt.head, opt.ahead = v.head, v.ahead
                working = win._lane_agent_working(a)
                if v.merged:
                    opt.ready, opt.work = ew.MERGED, v.merged
                    opt.status = "Merged"
                elif v.done:
                    opt.ready, opt.work = ew.DONE, v.done
                    opt.status = ("Task done" if v.verified
                                  else "Done, not verified")
                else:
                    opt.status = ("Working" if working else "Not done yet"
                                  if v.ahead or v.dirty else "No work yet")
        return list(out.values())

    def base_name(self, agent) -> str:
        """The branch the workspace's lanes merge into."""
        ws = self.win.manager.workspace_of(agent.id)
        for a in (ws.agents if ws is not None else []):
            view = a.lane_view
            base = ((view.base if view is not None else "")
                    or (a.spec.lane or {}).get("base", ""))
            if base:
                return base
        return "main"

    def shares_lane(self, agent) -> bool:
        return bool(self.win.manager.lane_mates(agent))

    def cycle(self, agent, mode: str, keys: list, ignore: str = "") -> str:
        """Why waiting for these lanes would be a loop, or "". `ignore`: the
        wait being edited."""
        me = (auto_ship.lane_key(agent.spec.lane["root"])
              if agent.spec.lane else "")
        waits: dict = {}
        names: dict = {}
        for a in self.win.manager.all_agents():
            if not a.spec.lane:
                continue
            key = auto_ship.lane_key(a.spec.lane["root"])
            names.setdefault(key, a.spec.name)
            for w in a.event_waits():
                if (w.id != ignore and w.state == ew.WAITING
                        and not w.ready()):
                    waits.setdefault(key, []).append(
                        # a closed lane is no other way for an Any to start
                        (w.mode, [s.key for s in w.unmet()
                                  if w.mode == ew.ALL or not s.broken]))
        path = ew.find_cycle(me, mode, keys, waits)
        if not path:
            return ""
        names[me] = agent.spec.name
        chain = ", which waits for ".join(names.get(k, "a closed lane")
                                          for k in path)
        return (f"This would be a loop: {agent.spec.name} waits for {chain}. "
                f"None of them would ever start.")

    def auto_ship_loop(self, agent, wait, pending: list) -> str:
        """Auto-ship waits for every lane, this agent's lane holds
        unfinished work, and the message waits for that very ship: the two
        would wait for each other. "" when they don't. `pending`: (lane key,
        name) of the lanes not merged yet."""
        ws = self.win.manager.workspace_of(agent.id)
        view = agent.lane_view if agent.spec.lane else None
        if (wait.trigger != ew.MERGED or ws is None or view is None
                or self.win.manager.integrator(ws.id) is None
                or self.win.manager.is_integrator(agent)
                or not auto_ship.is_on(ws.auto_ship)
                or not ws.auto_ship["all"]
                # what auto_ship.plan ships: a verified flag at the tip
                or (view.verified and view.head == view.done)
                or not (view.ahead or view.dirty) or not pending):
            return ""
        names = ", ".join(name for _key, name in pending)
        return (f"Auto-ship waits until every lane is done, and "
                f"{agent.spec.name}'s lane has unfinished work. If "
                f"{agent.spec.name} finishes it only after this message, "
                f"{names} never ships and the message is never sent.\n\n"
                f"You can let Auto-ship ship only the lanes this message "
                f"waits for.")

    def pick_auto_ship(self, agent, pending: list) -> None:
        """Open the Auto-ship dialog on just the wait's lanes. The user
        confirms it there: what ships never changes on its own."""
        ws = self.win.manager.workspace_of(agent.id)
        integrator = self.win.manager.integrator(ws.id) if ws else None
        if integrator is None:
            return
        keys = {key for key, _name in pending}
        self.win._edit_auto_ship(ws.id, integrator, preset=[
            a.spec.uid for a in ws.agents if a.spec.lane
            and auto_ship.lane_key(a.spec.lane["root"]) in keys])
