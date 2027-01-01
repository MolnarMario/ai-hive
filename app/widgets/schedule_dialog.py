"""The schedule dialog: a message typed into an agent later.

It only edits the agent's own list. Delivery is MainWindow's
(`_tick_schedules`) and, for a message waiting for lanes, `event_waits`.
"""

import time

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (QButtonGroup, QDialog, QDialogButtonBox,
                               QHBoxLayout, QLabel, QLineEdit, QMessageBox,
                               QPlainTextEdit, QPushButton, QToolButton,
                               QVBoxLayout, QWidget)

from .. import event_wait
from .. import scheduled_send
from ..perf_sections import perf_section
from .event_wait_panel import WhenPanel
from .terminal_card import _snippet

# what unblocks an agent whose dropped Enter left typed text in its box
# (TerminalAgent.typed_text_left): nudge refuses until a line is submitted
LEFT_TEXT_HELP = ("Press Enter in its card to send that text, or clear it "
                  "and press Enter.")


def _sent_now(agent, mid: str, ok: bool) -> None:
    """Send now's outcome. A module function, not a dialog method: the
    dialog may be closed before the Enter goes."""
    agent.set_scheduled_in_flight(mid, False)
    if ok:
        agent.mark_scheduled_sent(mid)
    elif agent.typed_text_left():
        agent.notice(f"[scheduled message NOT sent: its Enter could not go "
                     f"in, so its text is left in the input box. "
                     f"{LEFT_TEXT_HELP}]")


class ScheduleMessageDialog(QDialog):
    """Compose a message now, choose when it is typed in.

    Opened by Ctrl+Shift+Enter in an agent's terminal (prefilled with whatever
    was typed) or from the card's ⏱ tray button (empty). It doubles as the
    manage view: everything already queued for this agent is listed with a
    cancel button, and a MISSED entry can be sent immediately or dismissed.

    The prefill is INFERRED from the painted input box, which can come up short
    on a very long horizontally-scrolled line, so it is shown in an editable box
    rather than scheduled behind the user's back. That is the whole reason this
    is a dialog and not a silent hotkey.

    Three ways to say when, one at a time: In a delay, At a clock time, or
    When other agents' lanes are ready (`WhenPanel`, needs `events`, the
    window's EventWaits). It produces a (text, due_ts) pair or an EventWait,
    and the window does the scheduling, so headless tests never need it.
    """

    PRESETS = [("5m", 300), ("15m", 900), ("30m", 1800),
               ("1h", 3600), ("2h", 7200)]

    @perf_section("dialog")
    def __init__(self, agent, parent=None, prefill: str = "", events=None):
        super().__init__(parent)
        self.agent = agent
        self.events = events
        self._due_ts = None
        self._wait = None
        self.editing_id: str | None = None      # a timed message...
        self.editing_wait: str | None = None    # ...or one waiting for lanes
        self.setWindowTitle(f"Send later to {agent.spec.name}")
        self.setMinimumWidth(460)

        root = QVBoxLayout(self)
        root.addWidget(QLabel("Message", self))
        self.text_edit = QPlainTextEdit(prefill or "", self)
        self.text_edit.setPlaceholderText(
            "what to type into this agent when it is time")
        self.text_edit.setMinimumHeight(90)
        root.addWidget(self.text_edit)

        modes = QHBoxLayout()
        modes.addWidget(QLabel("Start", self))
        self.mode_in = QPushButton("In…", self)
        self.mode_at = QPushButton("At…", self)
        self.mode_when = QPushButton("When…", self)
        self._modes = QButtonGroup(self)
        for btn in (self.mode_in, self.mode_at, self.mode_when):
            btn.setObjectName("ScheduleMode")
            btn.setCheckable(True)
            self._modes.addButton(btn)
            modes.addWidget(btn, 1)
        self.mode_in.setToolTip("After a delay")
        self.mode_at.setToolTip("At a time of day")
        self.mode_when.setToolTip(
            "Once other agents' work is committed, done or merged"
            if events is not None else "Not available here")
        self.mode_when.setEnabled(events is not None)
        root.addLayout(modes)

        self.in_box = QWidget(self)
        in_lay = QVBoxLayout(self.in_box)
        in_lay.setContentsMargins(0, 0, 0, 0)
        root.addWidget(self.in_box)
        presets = QHBoxLayout()
        presets.addWidget(QLabel("Send in:", self))
        for label, seconds in self.PRESETS:
            btn = QPushButton(label, self)
            btn.setObjectName("SchedulePreset")
            btn.clicked.connect(
                lambda _checked=False, s=seconds: self._set_preset(s))
            presets.addWidget(btn)
        presets.addStretch(1)
        in_lay.addLayout(presets)

        custom = QHBoxLayout()
        in_lay.addLayout(custom)
        self.at_box = QWidget(self)
        at_lay = QHBoxLayout(self.at_box)
        at_lay.setContentsMargins(0, 0, 0, 0)
        root.addWidget(self.at_box)
        self.delay_edit = QLineEdit(self)
        self.delay_edit.setPlaceholderText("45m, 1h30, 2:15")
        self.delay_edit.setToolTip(
            "A delay from now. A bare number means minutes.")
        self.clock_edit = QLineEdit(self)
        self.clock_edit.setPlaceholderText("03:30")
        self.clock_edit.setToolTip(
            "A wall-clock time. A time already past today means tomorrow.")
        custom.addWidget(QLabel("or in", self))
        custom.addWidget(self.delay_edit, 1)
        at_lay.addWidget(QLabel("Send at", self))
        at_lay.addWidget(self.clock_edit, 1)

        self.when_panel = None
        if events is not None:
            self.when_panel = WhenPanel(events, agent, self)
            root.addWidget(self.when_panel)

        # says exactly when this will fire, so "at 3" is never ambiguous
        self.when_label = QLabel("", self)
        self.when_label.setObjectName("ScheduleWhen")
        self.when_label.setWordWrap(True)
        root.addWidget(self.when_label)

        self.pending_box = QVBoxLayout()
        root.addLayout(self.pending_box)

        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel, self)
        self.buttons.button(
            QDialogButtonBox.StandardButton.Ok).setText("Schedule")
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        root.addWidget(self.buttons)

        self.text_edit.textChanged.connect(self._revalidate)
        # the two time fields are alternatives: typing in one clears the other,
        # so there is never a hidden second answer deciding the fire time
        self.delay_edit.textEdited.connect(lambda *_: self._on_time_edited(True))
        self.clock_edit.textEdited.connect(lambda *_: self._on_time_edited(False))
        self._set_preset(self.PRESETS[0][1])
        self._modes.buttonClicked.connect(self._on_mode_clicked)
        if self.when_panel is not None:
            self.when_panel.changed.connect(self._revalidate)
            # the lanes move while the user writes
            self._lane_timer = QTimer(self)
            self._lane_timer.setInterval(1000)
            self._lane_timer.timeout.connect(self._refresh_lanes)
            self._lane_timer.start()
        self.refresh_pending()
        # the list follows the queue while open: a Send now is done only
        # when its Enter goes in, after the click (_sent_now)
        agent.scheduled_changed.connect(self.refresh_pending)
        agent.scheduled_flight_changed.connect(self.refresh_pending)
        agent.event_status_changed.connect(self.refresh_pending)

    def done(self, r: int) -> None:
        if self.when_panel is not None:
            self._lane_timer.stop()
        # the dialog outlives exec() (parented to the window), so a live
        # connection would rebuild a hidden list on every queue change
        for signal in (self.agent.scheduled_changed,
                       self.agent.scheduled_flight_changed,
                       self.agent.event_status_changed):
            try:
                signal.disconnect(self.refresh_pending)
            except (RuntimeError, TypeError):
                pass
        super().done(r)

    # ------------------------------------------------------------ helpers ---

    def _set_mode(self, btn) -> None:
        """Show one way to say when. The others keep what was typed, except
        that In and At clear each other as they always did."""
        btn.setChecked(True)
        self.in_box.setVisible(btn is self.mode_in)
        self.at_box.setVisible(btn is self.mode_at)
        self.when_label.setVisible(btn is not self.mode_when)
        if self.when_panel is not None:
            self.when_panel.setVisible(btn is self.mode_when)
        # the lane list and its preview sit side by side
        self.setMinimumWidth(700 if btn is self.mode_when else 460)

    def _on_mode_clicked(self, btn) -> None:
        self._set_mode(btn)
        if btn is self.mode_at:
            self.delay_edit.clear()
            self.clock_edit.setFocus()
        elif btn is self.mode_in and not self.delay_edit.text():
            self._set_preset(self.PRESETS[0][1])
        self._revalidate()
        self.adjustSize()

    def _in_when_mode(self) -> bool:
        return self.when_panel is not None and self.mode_when.isChecked()

    def _refresh_lanes(self) -> None:
        if self._in_when_mode():
            self.when_panel.refresh()

    def _set_preset(self, seconds: int) -> None:
        # Write the preset in the DELAY vocabulary ("5m", "1h"), never the
        # countdown one: `format_countdown(300)` is "5:00", and "H:MM" means
        # five HOURS to `parse_delay`. The two formats look alike and mean
        # different things, so a preset must never round-trip through the
        # display format.
        self.delay_edit.setText(f"{seconds // 3600}h" if seconds % 3600 == 0
                                else f"{seconds // 60}m")
        self.clock_edit.clear()
        self._set_mode(self.mode_in)
        self._revalidate()

    def _on_time_edited(self, from_delay: bool) -> None:
        self._set_mode(self.mode_in if from_delay else self.mode_at)
        if from_delay:
            self.clock_edit.clear()
        else:
            self.delay_edit.clear()
        self._revalidate()

    def _resolve_due(self) -> float | None:
        """The chosen fire time, or None when neither field parses. The clock
        wins only when the delay field is empty, which the mutual clearing
        above guarantees."""
        delay = scheduled_send.parse_delay(self.delay_edit.text())
        if delay is not None:
            return time.time() + delay
        return scheduled_send.parse_clock(self.clock_edit.text())

    def _revalidate(self) -> None:
        when = self._in_when_mode()
        self._due_ts = None if when else self._resolve_due()
        has_text = bool(self.text_edit.toPlainText().strip())
        ok = self.buttons.button(QDialogButtonBox.StandardButton.Ok)
        delay, clock = self.delay_edit.text(), self.clock_edit.text()
        self.mode_in.setText(f"In {delay}" if delay else "In…")
        self.mode_at.setText(f"At {clock}" if clock else "At…")
        if when:
            ok.setEnabled(has_text and not self.when_panel.problem())
            return
        ok.setEnabled(has_text and self._due_ts is not None)
        if self._due_ts is None:
            self.when_label.setText("Enter a delay (45m, 1h30, 2:15) or a "
                                    "time (03:30).")
            return
        left = scheduled_send.format_countdown(self._due_ts - time.time())
        self.when_label.setText(
            f"Sends {scheduled_send.format_clock(self._due_ts)}, in {left}.")

    def refresh_pending(self) -> None:
        """(Re)build the list of what this agent is already holding."""
        while self.pending_box.count():
            item = self.pending_box.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
            elif item.layout() is not None:
                self._clear_layout(item.layout())
        held = self.agent.scheduled_messages()
        waits = self.agent.event_waits()
        if not held and not waits:
            return
        self.pending_box.addWidget(
            QLabel(f"Already queued ({len(held) + len(waits)})", self))
        for msg in held:
            self.pending_box.addLayout(self._pending_row(msg))
        for wait in waits:
            self.pending_box.addLayout(self._wait_row(wait))

    def _clear_layout(self, layout) -> None:
        while layout.count():
            item = layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
            elif item.layout() is not None:
                self._clear_layout(item.layout())
        layout.deleteLater()

    def _pending_row(self, msg):
        row = QHBoxLayout()
        missed = msg.state == scheduled_send.MISSED and not msg.in_flight
        when = ("sending" if msg.in_flight else "missed" if missed
                else scheduled_send.format_countdown(msg.seconds_left()))
        label = QLabel(f"{when}  {_snippet(msg.text, 60)}", self)
        label.setToolTip(f"{scheduled_send.format_clock(msg.due_ts)}\n{msg.text}")
        row.addWidget(label, 1)
        if msg.in_flight:
            # typed already, its Enter on the way: nothing left to edit or
            # cancel (TerminalAgent.cancel_scheduled refuses it too)
            return row
        edit = QToolButton(self)
        edit.setText("✏")
        edit.setToolTip("Edit this message or its time")
        edit.clicked.connect(lambda _checked=False, m=msg: self._start_edit(m))
        row.addWidget(edit)
        if missed:
            send_now = QToolButton(self)
            send_now.setText("send now")
            send_now.setToolTip("Type this into the agent right away")
            send_now.clicked.connect(
                lambda _checked=False, m=msg: self._send_now(m))
            row.addWidget(send_now)
        drop = QToolButton(self)
        drop.setText("✕")
        drop.setToolTip("Cancel this message")
        drop.clicked.connect(lambda _checked=False, m=msg: self._cancel(m))
        row.addWidget(drop)
        return row

    def _wait_row(self, wait):
        """A message waiting for lanes: its state, then edit, send now and
        cancel, unless it is being typed in."""
        row = QHBoxLayout()
        label = QLabel(f"{wait.status or wait.waiting_line()}  "
                       f"{_snippet(wait.text, 60)}", self)
        label.setWordWrap(True)
        lines = [f"{s.name}: " + (f"{s.met[:7]}" if s.met
                                  else s.broken or s.note or "waiting")
                 for s in wait.sources]
        label.setToolTip("\n".join(
            [f"{event_wait.trigger_label(wait.trigger, 'its base branch')}, "
             f"{wait.mode} of:", *lines, "", wait.text]))
        row.addWidget(label, 1)
        if wait.state == event_wait.SENDING:
            return row
        for text, tip, act in (
                ("✏", "Edit this message or what it waits for",
                 self._start_edit_wait),
                ("send now", "Send it without waiting any longer",
                 self._send_wait_now),
                ("✕", "Cancel this message", self._cancel_wait)):
            if self.events is None and act != self._cancel_wait:
                continue
            btn = QToolButton(self)
            btn.setText(text)
            btn.setToolTip(tip)
            btn.clicked.connect(lambda _checked=False, a=act, w=wait: a(w))
            row.addWidget(btn)
        return row

    def _start_edit_wait(self, wait) -> None:
        self.editing_id, self.editing_wait = None, wait.id
        self.text_edit.setPlainText(wait.text)
        self.text_edit.setFocus()
        self.when_panel.load(wait)
        self._on_mode_clicked(self.mode_when)
        self._show_editing()

    def _cancel_wait(self, wait) -> None:
        self.agent.drop_event_wait(wait.id)
        if wait.id == self.editing_wait:
            self._cancel_edit()
        self.refresh_pending()

    def _send_wait_now(self, wait) -> None:
        """The user's own say-so, which skips the condition and nothing
        else: a draft, a question or a limit still holds it (EventWaits)."""
        warn = self.events.send_now_warning(self.agent, wait)
        if warn and QMessageBox.question(
                self, "Send now?", f"{warn}\n\nSend it anyway?"
                ) != QMessageBox.StandardButton.Yes:
            return
        why = self.events.send_now(self.agent, wait)
        if why:
            QMessageBox.information(self, "Not sent", why)
        elif wait.id == self.editing_wait:
            self._cancel_edit()
        self.refresh_pending()

    def _show_editing(self) -> None:
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Save")
        self.setWindowTitle(f"Edit message for {self.agent.spec.name}")

    def _start_edit(self, msg) -> None:
        """Load an already-queued message back into the compose form so its
        text and/or fire time can be changed in place, instead of
        cancel-and-recreate (which would silently lose its spot in the
        queue)."""
        self.editing_id, self.editing_wait = msg.id, None
        if self.when_panel is not None:
            self.when_panel.forget()
        self.text_edit.setPlainText(msg.text)
        self.text_edit.setFocus()
        self.text_edit.selectAll()
        remaining = msg.due_ts - time.time()
        if remaining > 0:
            self.delay_edit.setText(f"{max(1, round(remaining / 60))}m")
            self.clock_edit.clear()
            self._set_mode(self.mode_in)
            self._revalidate()
        else:
            self._set_preset(self.PRESETS[0][1])  # missed: the old time is gone
        self._show_editing()

    def _cancel_edit(self) -> None:
        self.editing_id = self.editing_wait = None
        if self.when_panel is not None:
            self.when_panel.forget()
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText(
            "Schedule")
        self.setWindowTitle(f"Send later to {self.agent.spec.name}")

    def _cancel(self, msg) -> None:
        self.agent.cancel_scheduled(msg.id)
        if msg.id == self.editing_id:
            self._cancel_edit()
        self.refresh_pending()

    def _send_now(self, msg) -> None:
        """Deliver a missed message immediately, on the user's say-so.

        Goes through `nudge` exactly as the timed path does, so this can never
        become an assignment. A refusal (the agent is stopped, or another
        message is still going in) leaves the entry alone so it is still
        there to try again. So does an Enter a restart dropped: the entry
        goes only once its Enter was written (`_sent_now`). A saved prompt
        is queued again instead: the draft or approval that held it may
        still be there, and only the tick checks for it."""
        agent, mid = self.agent, msg.id
        if msg.saved:
            agent.retry_scheduled(mid)
            self.refresh_pending()
            return
        if not msg.in_flight and agent.nudge(
                msg.text, lambda ok: _sent_now(agent, mid, ok)):
            agent.set_scheduled_in_flight(mid, True)
        elif agent.typed_text_left():
            QMessageBox.information(
                self, "Not sent",
                f"An earlier message's text is still in "
                f"{agent.spec.name}'s input box, and nothing more is typed "
                f"in after it. {LEFT_TEXT_HELP}")
        self.refresh_pending()

    # -------------------------------------------------------------- result ---

    def accept(self) -> None:
        if self._in_when_mode():
            self.when_panel.refresh()       # armed on what the lanes hold now
            wait = self.result_wait()
            if wait is None:
                self._revalidate()
                return
            if not self._settle_auto_ship(wait):
                return
            self._wait = wait
        super().accept()

    def _settle_auto_ship(self, wait) -> bool:
        """Auto-ship would wait for this agent while this message waits for
        Auto-ship: show it, and offer picked lanes instead. True to go on.
        The user confirms any change in Auto-ship's own dialog."""
        pending = self.when_panel.pending()
        loop = self.events.auto_ship_loop(self.agent, wait, pending)
        if not loop:
            return True
        box = QMessageBox(QMessageBox.Icon.Warning, "This may never be sent",
                          loop, parent=self)
        pick = box.addButton("Pick lanes for Auto-ship…",
                             QMessageBox.ButtonRole.ActionRole)
        anyway = box.addButton("Schedule anyway",
                               QMessageBox.ButtonRole.AcceptRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.exec()
        if box.clickedButton() is anyway:
            return True
        if box.clickedButton() is not pick:
            return False
        self.events.pick_auto_ship(self.agent, pending)
        return not self.events.auto_ship_loop(self.agent, wait, pending)

    def result_wait(self):
        """The EventWait the user set up, or None (another way was picked,
        or it is not complete)."""
        if not self._in_when_mode():
            return None
        text = self.text_edit.toPlainText().strip()
        return self._wait or (self.when_panel.build(text) if text else None)

    def result_message(self) -> tuple[str, float] | None:
        """(text, due_ts), or None when the dialog produced nothing usable."""
        text = self.text_edit.toPlainText().strip()
        if not text or self._due_ts is None:
            return None
        return text, self._due_ts
