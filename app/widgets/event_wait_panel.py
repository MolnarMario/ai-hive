"""The "When..." half of the schedule dialog: which lanes a message waits
for, what has to happen in them, and a preview of that exact condition
(app/event_wait.py).

It asks its `events` (widgets/event_waits.EventWaits) what each lane holds,
again every second while it is open, since the user can write for minutes
and the wait is armed on what the lanes hold at Schedule.

A lane that already holds finished work gets a This task / Next task choice.
A lane that can't be waited for stays listed, greyed, with the reason.
"""

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import (QButtonGroup, QCheckBox, QComboBox, QFrame,
                               QGridLayout, QHBoxLayout, QLabel, QPushButton,
                               QScrollArea, QVBoxLayout, QWidget)

from .. import event_wait as ew

# the source list scrolls past this height
ROWS_MAX_PX = 210


class _Row:
    """One lane's widgets. `opt` follows the lane; `kept` is the source of
    the wait being edited, which keeps what it has recorded so far."""

    def __init__(self, panel, grid, line: int, opt, kept=None):
        self.opt, self.kept = opt, kept
        self.box = QCheckBox(opt.name, panel)
        self.box.setChecked(kept is not None)
        self.task = QComboBox(panel)
        self.task.setObjectName("EventTask")
        self.task.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.task.addItem("", ew.THIS)
        self.task.addItem("Next task", ew.NEXT)
        if kept is not None and kept.task == ew.NEXT:
            self.task.setCurrentIndex(1)
        self.loaded_task = self.task.currentData()
        self.status = QLabel("", panel)
        self.status.setObjectName("EventStatus")
        self.status.setAlignment(Qt.AlignmentFlag.AlignRight
                                 | Qt.AlignmentFlag.AlignVCenter)
        grid.addWidget(self.box, line, 0)
        grid.addWidget(self.task, line, 1)
        grid.addWidget(self.status, line, 2)
        self.box.toggled.connect(panel._sync)
        self.task.currentIndexChanged.connect(panel._sync)

    def picked(self) -> bool:
        return self.box.isChecked() and self.box.isEnabled()

    def refresh(self, trigger: str) -> None:
        opt = self.opt
        usable = not opt.reason or self.kept is not None
        self.box.setText(opt.name)
        self.box.setEnabled(usable)
        self.status.setText(opt.status if not opt.reason else opt.reason)
        asks = opt.asks(trigger) and usable
        if asks:
            word = "merged" if opt.ready == ew.MERGED else "done"
            self.task.setItemText(0, f"This task ({word})")
            self.task.setToolTip(f"Finished work in this lane: "
                                 f"{opt.work[:7]}")
        self.task.setVisible(asks and self.box.isChecked())


class WhenPanel(QWidget):
    changed = Signal()

    def __init__(self, events, agent, parent=None):
        super().__init__(parent)
        self.events, self.agent = events, agent
        self.rows: dict = {}            # option key (or name) -> _Row
        self._kept: dict = {}           # lane key -> Source being edited
        self._kept_trigger = ""
        self._shape: list = []
        self._wait_id = ""
        self.base = events.base_name(agent)
        self.shared = events.shares_lane(agent)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(14)
        left = QVBoxLayout()
        lay.addLayout(left, 3)

        head = QHBoxLayout()
        head.addWidget(QLabel("Source lanes", self))
        head.addStretch(1)
        self.all_btn = QPushButton("All", self)
        self.any_btn = QPushButton("Any", self)
        self.all_btn.setToolTip("Send once every picked lane is there")
        self.any_btn.setToolTip("Send as soon as one picked lane is there")
        self._modes = QButtonGroup(self)
        for btn in (self.all_btn, self.any_btn):
            btn.setObjectName("ScheduleMode")
            btn.setCheckable(True)
            self._modes.addButton(btn)
            head.addWidget(btn)
        self.all_btn.setChecked(True)
        left.addLayout(head)

        self.scroll = QScrollArea(self)
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        left.addWidget(self.scroll)

        row = QHBoxLayout()
        row.addWidget(QLabel("Trigger", self))
        self.trigger = QComboBox(self)
        for t in ew.TRIGGERS:
            self.trigger.addItem(ew.trigger_label(t, self.base), t)
        row.addWidget(self.trigger, 1)
        left.addLayout(row)

        self.update_box = QCheckBox("Update its lane before starting", self)
        can_update = bool(agent.spec.lane) and not self.shared
        self.update_box.setChecked(can_update)
        self.update_box.setEnabled(can_update)
        left.addWidget(self.update_box)
        self.update_hint = QLabel("", self)
        self.update_hint.setObjectName("ScheduleWhen")
        self.update_hint.setWordWrap(True)
        left.addWidget(self.update_hint)
        left.addStretch(1)

        box = QFrame(self)
        box.setObjectName("EventPreview")
        side = QVBoxLayout(box)
        side.setContentsMargins(12, 10, 12, 10)
        side.setSpacing(8)
        side.addWidget(QLabel("Delivery preview", box))
        self.progress = QLabel("", box)
        self.progress.setObjectName("EventProgress")
        side.addWidget(self.progress, 0, Qt.AlignmentFlag.AlignLeft)
        self.condition = QLabel("", box)
        self.condition.setWordWrap(True)
        side.addWidget(self.condition)
        self.trigger_help = QLabel("", box)
        self.trigger_help.setObjectName("ScheduleWhen")
        self.trigger_help.setWordWrap(True)
        side.addWidget(self.trigger_help)
        self.problem_label = QLabel("", box)
        self.problem_label.setObjectName("EventProblem")
        self.problem_label.setWordWrap(True)
        side.addWidget(self.problem_label)
        side.addStretch(1)
        box.setMinimumWidth(230)
        lay.addWidget(box, 2)

        self.trigger.currentIndexChanged.connect(self._sync)
        self._modes.buttonClicked.connect(self._sync)
        self.update_box.toggled.connect(self._sync)
        self.refresh()

    # ------------------------------------------------------------- state ---

    def refresh(self) -> None:
        """Read the lanes again. Rows are rebuilt only when a lane came or
        went, so a menu the user has open is left alone."""
        options = self.events.options(self.agent)
        listed = {o.key for o in options if o.key}
        # a source whose card closed: still listed while the user edits, so
        # they can see it and pick a replacement
        options += [ew.Option(name=s.name, lane=s.lane(),
                              reason="its card is closed")
                    for k, s in self._kept.items() if k not in listed]
        shape = [(o.key or o.name) for o in options]
        if shape != self._shape or not self.rows:
            self._build_rows(options, shape)
        for opt in options:
            self.rows[opt.key or opt.name].opt = opt
        self._sync()

    def _build_rows(self, options: list, shape: list) -> None:
        old = self.rows
        self._shape, self.rows = shape, {}
        body = QWidget(self.scroll)
        body.setObjectName("EventSources")
        grid = QGridLayout(body)
        grid.setContentsMargins(0, 0, 6, 0)
        grid.setColumnStretch(2, 1)
        for i, opt in enumerate(options):
            key = opt.key or opt.name
            row = self.rows[key] = _Row(self, grid, i, opt,
                                        self._kept.get(opt.key))
            if key in old:
                row.box.setChecked(old[key].box.isChecked())
                row.task.setCurrentIndex(old[key].task.currentIndex())
                row.loaded_task = old[key].loaded_task
        if not options:
            grid.addWidget(QLabel("No other agent in this workspace.", body),
                           0, 0)
        self.scroll.setWidget(body)

    def load(self, wait) -> None:
        """Edit `wait`: its sources keep what they recorded so far, unless
        the user changes the trigger or the task."""
        self._wait_id = wait.id
        self._kept = {s.key: s for s in wait.sources}
        self._kept_trigger = wait.trigger
        with QSignalBlocker(self.trigger):
            self.trigger.setCurrentIndex(ew.TRIGGERS.index(wait.trigger))
        (self.any_btn if wait.mode == ew.ANY else self.all_btn).setChecked(True)
        if self.update_box.isEnabled() and wait.trigger == ew.MERGED:
            self.update_box.setChecked(wait.update)
        self.rows = {}
        self.refresh()

    def forget(self) -> None:
        """The message being edited is out of the dialog (cancelled, sent,
        or another one is edited): what its sources recorded is not the next
        message's, which would go out on it early. The picks stay."""
        self._kept, self._kept_trigger, self._wait_id = {}, "", ""
        for row in self.rows.values():
            row.kept = None
        self.refresh()

    def picked(self) -> list:
        return [r for r in self.rows.values() if r.picked()]

    def _keeps(self, row) -> bool:
        """The row's recorded source still stands for what is picked."""
        return (row.kept is not None
                and self.trigger.currentData() == self._kept_trigger
                and row.task.currentData() == row.loaded_task)

    def _is_met(self, row) -> bool:
        if self._keeps(row):
            return bool(row.kept.met)
        return ew.satisfied(row.opt, self.trigger.currentData(),
                            row.task.currentData())

    def pending(self) -> list:
        """(lane key, name) of the picked lanes the message still waits
        for."""
        return [(r.opt.key, r.opt.name) for r in self.picked()
                if not self._is_met(r)]

    def problem(self) -> str:
        """Why this can't be scheduled, or ""."""
        rows = self.picked()
        if not rows:
            return "Pick at least one lane to wait for."
        stuck = [r.opt.name for r in rows
                 if r.opt.reason and not self._keeps(r)]
        if stuck:
            return (f"{', '.join(stuck)} can't be waited for any more. Pick "
                    f"another lane.")
        pending = [k for k, _n in self.pending()]
        mode = ew.ANY if self.any_btn.isChecked() else ew.ALL
        if mode == ew.ANY and len(pending) < len(rows):
            return ""           # one of them is there already
        return self.events.cycle(self.agent, mode, pending, self._wait_id)

    def build(self, text: str):
        """The wait as picked, armed now, or None with a problem."""
        if self.problem():
            return None
        trigger = self.trigger.currentData()
        return ew.EventWait(
            text=text, trigger=trigger,
            mode=ew.ANY if self.any_btn.isChecked() else ew.ALL,
            update=trigger == ew.MERGED and self.update_box.isChecked(),
            session=self.agent.spec.session_id,
            sources=[r.kept if self._keeps(r)
                     else ew.arm(r.opt, trigger, r.task.currentData())
                     for r in self.picked()])

    # ----------------------------------------------------------- painting ---

    def _sync(self, *_a) -> None:
        trigger = self.trigger.currentData()
        for row in self.rows.values():
            row.refresh(trigger)
        # here and not once at the build: the theme and a task menu that
        # shows up both make the rows taller
        height = self.scroll.widget().sizeHint().height() + 4
        self.scroll.setFixedHeight(min(ROWS_MAX_PX, height))
        rows = self.picked()
        self.all_btn.setText(f"All ({len(rows)})" if rows else "All")
        merged = trigger == ew.MERGED
        self.update_box.setVisible(merged)
        self.update_hint.setText(self._update_text(merged))
        mode = ew.ANY if self.any_btn.isChecked() else ew.ALL
        met = sum(1 for r in rows if self._is_met(r))
        verb = {ew.MERGED: "merged", ew.DONE: "done",
                ew.COMMIT: "committed"}[trigger]
        self.progress.setVisible(bool(rows))
        self.progress.setText(f"{met} of {len(rows)} {verb}")
        self.condition.setText(ew.condition_line(
            trigger, mode, [r.opt.name for r in rows], self.base,
            self.agent.spec.name))
        self.trigger_help.setText(ew.TRIGGER_HELP[trigger])
        problem = self.problem() if rows else ""
        self.problem_label.setText(problem)
        self.problem_label.setVisible(bool(problem))
        self.changed.emit()

    def _update_text(self, merged: bool) -> str:
        name = self.agent.spec.name
        if not merged:
            return (f"The work stays on its own lane. {name} does not get "
                    f"its code.")
        if self.update_box.isChecked():
            return "Fast-forward only. Holds if local work would be at risk."
        why = (f"{name} has no lane of its own to update. " if
               not self.agent.spec.lane else
               f"{name} shares its lane, so it is not updated. "
               if self.shared else "")
        return why + "The merged code may be missing from its folder."
