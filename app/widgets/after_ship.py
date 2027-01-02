"""AfterShip: sleep, hibernate, log off or shut the PC down once what
Auto-ship asked for is merged.

The user picks it in the Auto-ship dialog, per workspace, and no bridge op
may. It happens once and is then forgotten, and it is kept in memory only:
closing AI Hive forgets it too. Saved, it could turn the PC off under a user
who had just started it the next morning.

It waits until:

* auto-ship has nothing of its own left to ask for: every picked lane was
  sent and every stage is merged. Every-lane mode never ends, so there it is
  the ship under way.
* the target branch has every commit the integrator was asked for (`due`).
  A reply, a closed pull request or an idle integrator never counts, so work
  that was left out of the merge leaves the PC on.
* no AI agent in any workspace is working, no plan is running, no model is
  asked about a draft and no message waits for lanes: that work would stop
  with the PC. Nor is anything due to start by itself within SOON_S: a
  scheduled message, or an agent or a review that goes on once a usage limit
  resets. Later than that, a weekly limit say, doesn't keep the PC on for
  days. A plain terminal does not count, since one that shows a running
  server is never done. Nor does an agent that waits for the user, who is
  away.

Then a window counts down COUNTDOWN_S with a Cancel button, and looks again
every second: work that starts meanwhile takes the countdown back.

Owned by MainWindow and driven by Auto-ship's own timer (`tick`).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from PySide6.QtCore import QObject, Qt, QTimer
from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QLabel,
                               QVBoxLayout)

from .. import auto_ship, lanes, power_actions
from ..process_worker import AgentKind

COUNTDOWN_S = 60
# the target is fetched, and looked at, no more often than this
FETCH_S = 60.0
LOOK_S = 15.0
# work that starts by itself within this long keeps the PC on
SOON_S = 12 * 3600.0
AI_KINDS = (AgentKind.CLAUDE, AgentKind.OPENAI, AgentKind.GEMINI,
            AgentKind.GROK, AgentKind.MUSE)


@dataclass
class Want:
    do: str                     # power_actions.ACTIONS
    due: list = field(default_factory=list)     # (repo, base, commit)
    landed: tuple = ()          # the `due` last seen on the target
    looked: float = 0.0         # monotonic
    reading: bool = False
    note: str = ""              # what it waits for


class Countdown(QDialog):
    """Says what is about to happen. Closing it in any way cancels."""

    def __init__(self, name: str, verb: str, parent=None):
        super().__init__(parent)
        self.setObjectName("AfterShipCountdown")
        self.setWindowTitle("Auto-ship is done")
        # the user may be in another program
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint)
        # shown over an open dialog (the Auto-ship one, say), a plain window
        # gets no clicks, and Cancel has to work
        self.setWindowModality(Qt.WindowModality.ApplicationModal)
        self._name, self._verb, self.left = name, verb, COUNTDOWN_S
        lay = QVBoxLayout(self)
        self.label = QLabel(self)
        self.label.setTextFormat(Qt.TextFormat.PlainText)
        self.label.setWordWrap(True)
        self.label.setMinimumWidth(340)
        lay.addWidget(self.label)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel,
                                   parent=self)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)
        self.show_left()

    def show_left(self) -> None:
        self.label.setText(
            f"Everything Auto-ship sent in {self._name} is merged. This PC "
            f"will {self._verb} in {self.left} seconds.")


class AfterShip(QObject):

    def __init__(self, win):
        super().__init__(win)
        self.win = win
        self._wants: dict[str, Want] = {}
        self._box: Countdown | None = None
        self._box_ws = ""
        self._second = QTimer(self)
        self._second.setInterval(1000)
        self._second.timeout.connect(self._count)

    # ------------------------------------------------- the user's choice ---

    def armed(self) -> bool:
        return bool(self._wants)

    def chosen(self, ws_id: str) -> str:
        want = self._wants.get(ws_id)
        return want.do if want is not None else ""

    def choose(self, ws, do: str, same: bool) -> None:
        """What the user set in the dialog, "" for nothing. `same`: the rest
        of Auto-ship stayed as it was, so what it waits for does too."""
        old = self._wants.get(ws.id)
        if do not in power_actions.VERBS:
            if old is not None:
                self._drop(ws.id, "you turned it off")
            return
        if old is not None and same:
            if old.do == do:
                return
            old.do = do
            if self._box_ws == ws.id:
                self._close_box()
        else:
            self._close_box_of(ws.id)
            cfg = ws.auto_ship
            # a ship under way is the one the user means, unless they just
            # said which lanes or stages to wait for
            named = (auto_ship.stages(cfg) is not None
                     or auto_ship.is_on(cfg) and not cfg["all"])
            want = self._wants[ws.id] = Want(do)
            if not named:
                # without what landed meanwhile: that is pruned only while
                # auto-ship is on, and an old merge is not this one
                lead = self.win.manager.integrator(ws.id)
                sent = {tuple(p) for p in auto_ship.prune_sent(
                    cfg, self.win._auto_ship_lanes(ws, lead))}
                self._add(want, [
                    (a.spec.lane, sha) for a in ws.agents if a.spec.lane
                    for key, sha in sent
                    if key == auto_ship.lane_key(a.spec.lane["root"])])
        self._log(ws, f"this PC will {power_actions.VERBS[do]} once it is "
                      f"merged")
        self._changed(ws.id)

    def stages_ended(self, ws_id: str) -> None:
        """The user ended the stages before the last one was merged."""
        self._drop(ws_id, "you ended the stages")

    def _drop(self, ws_id: str, why: str) -> None:
        if self._wants.pop(ws_id, None) is None:
            return
        self._close_box_of(ws_id)
        ws = self.win.manager.workspace(ws_id)
        if ws is not None:
            self._log(ws, f"this PC stays on: {why}")
        self._changed(ws_id)

    def _changed(self, ws_id: str) -> None:
        self.win._sync_auto_ship_timer()
        self.win._refresh_integrator_chip(ws_id)

    def _log(self, ws, text: str) -> None:
        self.win._store_audit(f"AFTERSHIP ws={ws.id} {text}")
        lead = self.win.manager.integrator(ws.id)
        if self.win.event_hub is not None and lead is not None:
            self.win.event_hub.lane_event(lead, f"auto-ship: {text}")

    # ---------------------------------------------------- what was shipped ---

    @staticmethod
    def _add(want: Want, rows) -> None:
        for lane, sha in rows:
            row = (lane["repo"], lane.get("base") or "", sha)
            if sha and row not in want.due:
                want.due.append(row)

    def shipped(self, ws, rows) -> None:
        """(lane record, commit) pairs the integrator is asked for."""
        want = self._wants.get(ws.id)
        if want is not None:
            self._add(want, rows)

    def not_shipped(self, ws_id: str, shas) -> None:
        """A request was dropped before it was typed."""
        want = self._wants.get(ws_id)
        if want is not None:
            want.due = [r for r in want.due if r[2] not in shas]

    # ------------------------------------------------------------- waiting ---

    def _working(self) -> str:
        """An AI agent at work in any workspace, "" without one."""
        for a in self.win.manager.all_agents():
            if a.spec.kind in AI_KINDS and (
                    a.is_busy() or a.turn_pending() or a.submit_in_flight()
                    or a.is_bg_shell_busy()):
                return a.spec.name
        return ""

    def _hold(self, ws, want: Want) -> str:
        """Why it is not time yet, "" when only the merge is left to check."""
        win, cfg = self.win, ws.auto_ship
        if auto_ship.stages(cfg) is not None:
            return "not every stage is merged yet"
        if auto_ship.is_on(cfg) and not cfg["all"]:
            return "not every picked lane was sent to ship yet"
        if not want.due:
            return "nothing was sent to ship yet"
        busy = self._working()
        if busy:
            return f"{busy} is working"
        if win._auto_ship_pending or win._ship_waking:
            return "the next ship is about to start"
        if any(win.plans.going(w.id) for w in win.manager.workspaces):
            return "a plan is at work"
        if win.planning.consulting():
            return "models are still asked about a draft plan"
        held = next((a.spec.name for a in win.manager.all_agents()
                     if a.event_waits()), "")
        if held:
            return f"a message for {held} still waits for other lanes"
        return self._due_soon(time.time())

    def _due_soon(self, now: float) -> str:
        """Work of an agent that looks idle but that the PC going off would
        stop or miss, "" without any."""
        everyone = self.win.manager.all_agents()
        for a in everyone:      # a plain terminal has Send later too
            if any(m.due_ts < now + SOON_S for m in a.pending_scheduled()):
                return f"a scheduled message for {a.spec.name} is due soon"
        agents = [a for a in everyone if a.spec.kind in AI_KINDS]
        for a in agents:
            at = self.win.resumes_at(a)
            if at is not None and at < now + SOON_S:
                return f"{a.spec.name} goes on when a usage limit resets"
        for a in agents:
            if a.is_running() and a.work_in_claude(now):
                return f"{a.spec.name} has sub-agents or timers running"
        return ""

    def note(self, ws_id: str) -> str:
        """For the chip's menu: what it waits for."""
        want = self._wants.get(ws_id)
        return want.note if want is not None else ""

    def tick(self) -> None:
        for ws_id, want in list(self._wants.items()):
            ws = self.win.manager.workspace(ws_id)
            if ws is None or self.win.manager.integrator(ws_id) is None:
                self._drop(ws_id, "the workspace has no integrator any more")
                continue
            if not auto_ship.owns(ws.auto_ship) and not want.due:
                self._drop(ws_id, "auto-ship went off")
                continue
            want.note = self._hold(ws, want)
            if want.note:
                continue
            if want.landed == tuple(want.due):
                if self._box is None:
                    self._open_box(ws, want)
                continue
            want.note = "the work is not merged yet"
            self._look(want)

    def _look(self, want: Want) -> None:
        now = time.monotonic()
        if want.reading or (want.looked and now - want.looked < LOOK_S):
            return
        want.reading, want.looked = True, now
        due = tuple(want.due)
        for repo, base in dict.fromkeys(r[:2] for r in due):
            self.win.staged_ships.reader.fetch(repo, base, FETCH_S)

        def done(got, error):
            want.reading = False
            if got is True and error is None:
                want.landed = due
        self.win.lane_ops.submit(due[0][0], lanes.all_in_base, due,
                                 label="after-ship", callback=done)

    # ----------------------------------------------------------- countdown ---

    def _open_box(self, ws, want: Want) -> None:
        self._box_ws = ws.id
        self._box = Countdown(ws.name, power_actions.VERBS[want.do], self.win)
        self._box.rejected.connect(self._cancelled)
        self._box.show()
        self._box.raise_()
        self._second.start()
        self._log(ws, f"everything is merged. This PC will "
                      f"{power_actions.VERBS[want.do]} in {COUNTDOWN_S} s")

    def _close_box(self) -> None:
        self._second.stop()
        box, self._box, self._box_ws = self._box, None, ""
        if box is not None:
            box.rejected.disconnect(self._cancelled)
            box.close()
            box.deleteLater()

    def _close_box_of(self, ws_id: str) -> None:
        if self._box_ws == ws_id:
            self._close_box()

    def _cancelled(self) -> None:
        self._drop(self._box_ws, "you cancelled")

    def _count(self) -> None:
        ws = self.win.manager.workspace(self._box_ws)
        want = self._wants.get(self._box_ws)
        if self._box is None or ws is None or want is None:
            self._close_box()
            return
        if want.landed != tuple(want.due) or self._hold(ws, want):
            self._close_box()           # `tick` opens a new one
            return
        self._box.left -= 1
        self._box.show_left()
        if self._box.left <= 0:
            self._go(ws, want.do)

    def _go(self, ws, do: str) -> None:
        self._close_box()
        # once, and another workspace that is merged as well means this
        # same moment, not a second time right after the PC is back
        for ws_id, want in list(self._wants.items()):
            if ws_id == ws.id or (want.due
                                  and want.landed == tuple(want.due)):
                del self._wants[ws_id]
                self._changed(ws_id)
        win = self.win
        self._log(ws, f"{power_actions.VERBS[do]} now")
        win._save_now()
        if do in power_actions.ENDS_SESSION:
            # a full close first, so Windows never ends AI Hive halfway
            # through its final save
            win.close()
            why = power_actions.perform(do)
        else:
            win.let_sleep()
            why = power_actions.perform(do, int(win.winId()))
        if why:
            win._store_audit(f"AFTERSHIP {do} FAILED: {why}")
            if do not in power_actions.ENDS_SESSION:
                win.let_sleep(over=True)
                win._lane_message(
                    "This PC stayed on",
                    f"Everything is merged, but Windows did not "
                    f"{power_actions.VERBS[do]}: {why}")

    def shutdown(self) -> None:
        """AI Hive closes."""
        self._close_box()
        self._wants.clear()
