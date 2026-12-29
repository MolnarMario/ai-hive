"""The Hive Plans board: a plan as stage columns and task cards, and a panel
about the selected task.

It only shows and asks. show_plan(plan, readiness, run) hands it everything
it draws, and each click comes out of `intent` as one UserIntent
(app/plan_contracts.py). A click changes nothing here by itself: whoever
handles it calls show_plan again. Nothing in this file touches Git, a
process, an agent or a setting.

WHICH PLAN. With a run the board shows the run's own approved plan, whatever
`plan` says, so an edited draft never looks like what is running. A notice
says when the two differ.

WHO CHECKS. Start is off until the readiness allows this very revision.
Resume, Retry and Reassign need a fresh check too, but the runtime makes it
after the click (UserIntent), so they stay on: a result the board got
earlier may be about a problem the user has just fixed.

ONE CLICK, ONE INTENT. Pause takes Start's place the moment a run starts, so
the second half of a double click would land on it. _Button drops that half.
Cancel is final and asks first.

show_plan may come every second. It redraws in place: the cards are built
again only when the plan has other stages or tasks, so the selection, the
keyboard focus and the scroll position stay.

KEYBOARD. Tab reaches the cards once, at the selected one. The arrow keys
then move between tasks and stages.

A plan is text from a file somebody else may have written: every label is
plain text and every tooltip is escaped, or a title could load an image.
"""

from __future__ import annotations

import html

from PySide6.QtCore import QEvent, QSize, Qt, Signal
from PySide6.QtWidgets import (QApplication, QCheckBox, QDialog,
                               QDialogButtonBox, QFrame, QGridLayout,
                               QHBoxLayout, QLabel, QMenu, QMessageBox,
                               QPushButton, QScrollArea, QSizePolicy,
                               QSplitter, QVBoxLayout, QWidget)

from .. import plan_contracts as pc
from .. import plans, providers, reviewers
from ..ui_theme import Palette, repolish, rgba

# how a state looks: the `tone` property the sheet below colors by
GOOD, BUSY, WARN, BAD, QUIET = "good", "busy", "warn", "bad", "quiet"

TASK_STATUS = {
    pc.T_WAITING: ("Waiting", QUIET),
    pc.T_QUEUED: ("Queued", QUIET),
    pc.T_STARTING: ("Starting", BUSY),
    pc.T_WORKING: ("Working", BUSY),
    pc.T_REVIEWING: ("Reviewing", WARN),
    pc.T_DONE: ("Verified", GOOD),
    pc.T_SHIPPING: ("Shipping", BUSY),
    pc.T_MERGED: ("Merged", GOOD),
    pc.T_BLOCKED: ("Blocked", BAD),
}
# a finished revision that passed its checks
VERIFIED = (pc.T_DONE, pc.T_SHIPPING, pc.T_MERGED)

STAGE_MIN_PX = 260
NOTICES_MAX_PX = 150


# ------------------------------------------------------------ the words ---

def task_title(task_id: str) -> str:
    """ "help-and-shortcuts" as "Help and shortcuts"."""
    text = task_id.replace("-", " ")
    return text[:1].upper() + text[1:]


def cli_name(provider: str) -> str:
    known = reviewers.PROVIDER_LABELS.get(provider)
    if known:
        return known
    p = providers.get(provider)
    return p.display.split(" ")[0] if p else provider


def profile_label(plan, name: str) -> str:
    """A profile as "Codex GPT-6.2-Sol (high)", the words a reviewer goes by
    everywhere else (reviewers.label). What the CLI picks is left out."""
    p = plan.profile(name)
    if p is None:
        return name
    cli = cli_name(p.provider)
    model = reviewers.model_label(p.provider, p.model) if p.model else ""
    if model.lower().startswith(cli.lower()):
        cli = ""
    return " ".join(x for x in (cli, model, f"({p.effort})" if p.effort
                                else "") if x)


def review_round(task, tr) -> int:
    """The round a task is in: the one that runs now, else the last one. A
    round is over once every reviewer has finished it."""
    done = tr.rounds
    if tr.status != pc.T_REVIEWING:
        return done
    finished = {r.reviewer for r in tr.reviews if r.round == done}
    return done if done and len(finished) < len(task.reviewers) else done + 1


def reviewer_lines(plan, names, reviews) -> str:
    """One line per reviewer in the plan's order, with its last answer."""
    out = []
    for name in names:
        text = profile_label(plan, name)
        last = max((r for r in reviews if r.reviewer == text),
                   key=lambda r: r.round, default=None)
        if last is not None:
            text += (f": clean in round {last.round}" if last.clean else
                     f": round {last.round} found something to fix")
        out.append(text)
    return "\n".join(out)


def _count(n: int, one: str) -> str:
    return f"{n} {one}" if n == 1 else f"{n} {one}s"


def stage_line(plan, run, number: int) -> tuple:
    """(text, tone) of what stage `number` waits for, up to its merge."""
    stage = plan.stages[number - 1]
    before = f"Waits for stage {number - 1} to merge"
    if run is None or run.status == pc.READY:
        return (("Starts when you press Start", QUIET) if number == 1
                else (before, QUIET))
    sr = run.stage(number) or pc.StageRun(number)
    pull = f"PR #{sr.pull.number}" if sr.pull else ""
    if sr.status == pc.S_MERGED:
        return (f"{pull} merged" if pull else
                f"Merged into {plan.target}"), GOOD
    if run.status == pc.CANCELLED:
        return "Cancelled", QUIET
    current = run.current()
    if current is None or current.number != number:
        return before, QUIET
    if run.recovering:
        return "On hold: checking what happened before the restart", WARN
    if run.blockers:
        return f"On hold: {_count(len(run.blockers), 'blocker')}", BAD
    if run.status == pc.PAUSED:
        return "Paused", WARN
    held = next((r.detail for r in run.actions
                 if r.action.kind == pc.SHIP_STAGE and r.detail
                 and r.action.stage == number and r.state == pc.PLANNED), "")
    if held:
        return f"On hold: {held}", WARN
    if sr.status == pc.S_SHIPPING:
        return (f"{pull} on its way into {plan.target}" if pull else
                f"Shipping into {plan.target}"), BUSY
    if sr.status == pc.S_SETTLING:
        return "All tasks verified, ships in a moment", BUSY
    total = len(stage.tasks)
    ready = sum(1 for t in stage.tasks
                if (run.task(t.id) or t_none(t)).status in VERIFIED)
    return (f"Merges when all {total} tasks are verified ({ready} so far)"
            if total > 1 else "Merges when its task is verified"), WARN


def t_none(task):
    """What a task without a run shows."""
    return pc.TaskRun(task.id, task.agent)


def _tip(text: str) -> str:
    return f"<qt>{html.escape(text)}</qt>" if text else ""


# ---------------------------------------------------------- the widgets ---

def _label(name: str, parent, wrap: bool = True) -> QLabel:
    out = QLabel(parent)
    out.setObjectName(name)
    out.setTextFormat(Qt.TextFormat.PlainText)
    if wrap:
        # a long word is cut instead of widening the board
        out.setWordWrap(True)
        out.setSizePolicy(QSizePolicy.Policy.Ignored,
                          QSizePolicy.Policy.Preferred)
    return out


def _tone(widget, tone: str) -> None:
    if widget.property("tone") != tone:
        widget.setProperty("tone", tone)
        repolish(widget)


class _Button(QPushButton):
    """See ONE CLICK, ONE INTENT."""

    def __init__(self, text: str, parent, on_click=None):
        super().__init__(text, parent)
        self.setObjectName("PlanButton")
        self.setAutoDefault(False)
        if on_click is not None:
            self.clicked.connect(lambda _on=False: on_click())

    def mouseDoubleClickEvent(self, event) -> None:
        event.accept()


class TaskCard(QPushButton):
    """One task. A button, so a screen reader and the keyboard get it for
    free. The labels inside let the mouse through."""
    moved = Signal(object, int, int)    # self, stages, tasks: an arrow key

    _ARROWS = {Qt.Key.Key_Left: (-1, 0), Qt.Key.Key_Right: (1, 0),
               Qt.Key.Key_Up: (0, -1), Qt.Key.Key_Down: (0, 1)}

    def __init__(self, task_id: str, parent):
        super().__init__(parent)
        self.task_id = task_id
        self.setObjectName("PlanCard")
        self.setAutoDefault(False)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        box = QVBoxLayout(self)
        box.setContentsMargins(11, 9, 11, 9)
        box.setSpacing(4)
        head = QHBoxLayout()
        head.setSpacing(6)
        self.title = _label("PlanCardTitle", self)
        self.title.setText(task_title(task_id))
        self.round = _label("PlanPill", self, wrap=False)
        self.status = _label("PlanPill", self, wrap=False)
        head.addWidget(self.title, 1)
        head.addWidget(self.round)
        head.addWidget(self.status)
        box.addLayout(head)
        self.agent = _label("PlanDim", self)
        self.reviews = _label("PlanDim", self)
        self.note = _label("PlanCardNote", self)
        for w in (self.agent, self.reviews, self.note):
            box.addWidget(w)
        for w in self.findChildren(QLabel):
            w.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def sizeHint(self):
        return self.layout().sizeHint()

    def minimumSizeHint(self):
        return self.layout().minimumSize()

    def keyPressEvent(self, event) -> None:
        step = self._ARROWS.get(event.key())
        if step:
            self.moved.emit(self, *step)
        elif event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.click()
        else:
            super().keyPressEvent(event)

    def show_task(self, plan, task, tr, where: str) -> None:
        text, tone = TASK_STATUS.get(tr.status, (tr.status, QUIET))
        profile = profile_label(plan, tr.profile)
        agent = tr.agent.name if tr.agent else ""
        self.agent.setText(f"{agent}  /  {profile}" if agent else profile)
        names = [cli_name(p.provider) if (p := plan.profile(n)) else n
                 for n in task.reviewers]
        by = "Reviewed by " + ", ".join(names)
        self.reviews.setText(by)
        self.note.setText(tr.note)
        self.note.setVisible(bool(tr.note))
        _tone(self.note, BAD if tr.status == pc.T_BLOCKED else QUIET)
        self.status.setText(text)
        _tone(self.status, tone)
        n = review_round(task, tr)
        self.round.setText(f"Round {n}")
        self.round.setVisible(n > 0)
        _tone(self.round, QUIET)
        self.setAccessibleName(f"{self.title.text()}, {text}")
        self.setAccessibleDescription(". ".join(
            x for x in (where, self.agent.text(), by,
                        f"Review round {n}" if n else "", tr.note) if x))


class _Stage(QFrame):
    """One column: the heading, the cards, and what its merge waits for."""

    def __init__(self, stage, parent):
        super().__init__(parent)
        self.number = stage.number
        self.setObjectName("PlanStage")
        self.setMinimumWidth(STAGE_MIN_PX)
        box = QVBoxLayout(self)
        box.setContentsMargins(11, 11, 11, 11)
        box.setSpacing(9)
        self.head = _label("PlanStageTitle", self)
        self.head.setText(f"{stage.number:02d}   {stage.name}")
        box.addWidget(self.head)
        self.cards = [TaskCard(t.id, self) for t in stage.tasks]
        for card in self.cards:
            box.addWidget(card)
        box.addStretch(1)
        self.merge = _label("PlanMerge", self)
        self.merge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        box.addWidget(self.merge)

    def minimumSizeHint(self):
        """No height: the scroll area takes that from heightForWidth. The
        layout's own is for text wrapped as narrow as it goes, and put a
        scrollbar over empty space."""
        return QSize(super().minimumSizeHint().width(), 0)


class ReviewerPicker(QDialog):
    """Which profiles review one task, or the integrator's pull requests.
    The plan's own parser says whether a choice is valid."""

    def __init__(self, plan, task_id: str, parent):
        super().__init__(parent)
        self.plan, self.task_id = plan, task_id
        owner = plan.task(task_id) if task_id else plan.integrator
        self.before = owner.reviewers
        self.setObjectName("PlanReviewers")
        self.setWindowTitle("Change reviewers")
        self.setMinimumWidth(380)
        box = QVBoxLayout(self)
        box.setContentsMargins(18, 16, 18, 14)
        box.setSpacing(8)
        head = _label("PlanDim", self)
        head.setText(
            (f"Who reviews {task_title(task_id)}." if task_id else
             "Who reviews the integrator's pull requests.")
            + " This changes the plan, so you approve it again.")
        box.addWidget(head)
        self.boxes = {}
        for p in plan.profiles:
            can = p.provider in reviewers.REVIEWER_PROVIDERS
            text = f"{p.name}: {profile_label(plan, p.name)}"
            tick = QCheckBox((text if can else f"{text}, can't review")
                             .replace("&", "&&"), self)
            tick.setChecked(p.name in self.before)
            tick.setEnabled(can or tick.isChecked())
            tick.toggled.connect(self._sync)
            self.boxes[p.name] = tick
            box.addWidget(tick)
        self.problem = _label("PlanProblem", self)
        box.addWidget(self.problem)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Cancel
            | QDialogButtonBox.StandardButton.Save, parent=self)
        self.save = buttons.button(QDialogButtonBox.StandardButton.Save)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        box.addWidget(buttons)
        self._sync()

    def names(self) -> tuple:
        """The ones it had keep their order, new ones follow."""
        on = [n for n, tick in self.boxes.items() if tick.isChecked()]
        return tuple([n for n in self.before if n in on]
                     + [n for n in on if n not in self.before])

    def _sync(self) -> None:
        names = self.names()
        problem = "Pick at least one reviewer."
        if names:
            got = plans.with_reviewers(self.plan, self.task_id, names)
            problem = got.errors[0].message if got.errors else ""
        self.problem.setText(problem)
        self.problem.setVisible(bool(problem))
        self.save.setEnabled(not problem and names != self.before)


class PlanBoard(QWidget):
    intent = Signal(object)     # a plan_contracts.UserIntent

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("PlanBoard")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.plan = self.readiness = self.run = None
        self.selected = ""          # a task id
        self.cards: dict = {}       # task id -> TaskCard
        self.stages: list = []      # _Stage
        self.picker = self.confirm = None
        self._given = self._shape = None
        self._notices_shown: list = []
        self.notice_buttons: list = []
        self._sheet = ""

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 14, 18, 14)
        root.setSpacing(10)
        self._build_header(root)
        self.notices = QScrollArea(self)
        self.notices.setObjectName("PlanScroll")
        self.notices.setFrameShape(QFrame.Shape.NoFrame)
        self.notices.setWidgetResizable(True)
        self.notices.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.notices.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        root.addWidget(self.notices)
        self.split = QSplitter(Qt.Orientation.Vertical, self)
        self.split.setChildrenCollapsible(False)
        root.addWidget(self.split, 1)
        self.columns = QScrollArea(self.split)
        self.columns.setObjectName("PlanScroll")
        self.columns.setFrameShape(QFrame.Shape.NoFrame)
        self.columns.setWidgetResizable(True)
        self.columns.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.split.addWidget(self.columns)
        self._build_inspector()
        self.split.setStretchFactor(0, 3)
        self.split.setStretchFactor(1, 2)
        for w in (*self.controls, self.notices, self.split):
            w.hide()
        self.title.setText("No plan yet")
        self._restyle()

    # -------------------------------------------------------------- build ---

    def _build_header(self, root) -> None:
        row = QHBoxLayout()
        row.setSpacing(8)
        self.title = _label("PlanTitle", self)
        self.status = _label("PlanPill", self, wrap=False)
        self.status.hide()
        row.addWidget(self.title, 1)
        row.addWidget(self.status)
        self.start_btn = _Button("Start", self,
                                 lambda: self._emit(pc.START))
        self.start_btn.setObjectName("PlanStart")
        self.pause_btn = _Button("Pause", self, lambda: self._emit(pc.PAUSE))
        self.pause_btn.setToolTip(_tip(
            "Start no more agents and ship nothing until you resume. Agents "
            "already working go on."))
        self.resume_btn = _Button("Resume", self,
                                  lambda: self._emit(pc.RESUME))
        self.stop_btn = _Button("Stop after stage", self,
                                lambda: self._emit(pc.STOP_AFTER_STAGE))
        self.cancel_btn = _Button("Cancel plan", self, self._ask_cancel)
        self.controls = (self.start_btn, self.pause_btn, self.resume_btn,
                         self.stop_btn, self.cancel_btn)
        for btn in self.controls:
            row.addWidget(btn)
        root.addLayout(row)
        self.summary = _label("PlanDim", self)
        root.addWidget(self.summary)

    def _build_inspector(self) -> None:
        panel = QFrame(self.split)
        panel.setObjectName("PlanInspector")
        self.split.addWidget(panel)
        outer = QHBoxLayout(panel)
        outer.setContentsMargins(14, 11, 14, 11)
        outer.setSpacing(16)

        left = QVBoxLayout()
        left.setSpacing(8)
        outer.addLayout(left, 3)
        head = QHBoxLayout()
        head.setSpacing(6)
        self.task_title = _label("PlanStageTitle", panel)
        self.task_status = _label("PlanPill", panel, wrap=False)
        self.task_round = _label("PlanPill", panel, wrap=False)
        head.addWidget(self.task_title, 1)
        head.addWidget(self.task_round)
        head.addWidget(self.task_status)
        left.addLayout(head)
        links = QHBoxLayout()
        links.setSpacing(6)
        self.preview_btn = _Button(
            "Full assignment", panel, lambda: self._emit_task(pc.PREVIEW))
        self.preview_btn.setToolTip(_tip(
            "The whole message this task's agent gets"))
        self.terminal_btn = _Button(
            "Open terminal", panel, lambda: self._emit_task(pc.OPEN_TERMINAL))
        self.diff_btn = _Button(
            "View diff", panel, lambda: self._emit_task(pc.OPEN_DIFF))
        self.reviewers_btn = _Button(
            "Change reviewers", panel,
            lambda: self._pick_reviewers(self.selected))
        self.retry_btn = _Button("Retry", panel,
                                 lambda: self._emit_task(pc.RETRY))
        self.retry_btn.setToolTip(_tip("Start this task over"))
        self.reassign_btn = _Button("Reassign", panel)
        self.reassign_btn.setToolTip(_tip(
            "Start this task over with another agent"))
        self.reassign_menu = QMenu(self.reassign_btn)
        self.reassign_btn.setMenu(self.reassign_menu)
        self.task_buttons = (self.preview_btn, self.terminal_btn,
                             self.diff_btn, self.reviewers_btn,
                             self.retry_btn, self.reassign_btn)
        for btn in self.task_buttons:
            links.addWidget(btn)
        links.addStretch(1)
        left.addLayout(links)

        self.details = self._scroller(panel, "Task details")
        body = QWidget(self.details)
        body.setObjectName("PlanBody")
        grid = QGridLayout(body)
        grid.setContentsMargins(0, 0, 8, 0)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(6)
        grid.setColumnStretch(1, 1)
        self.rows: dict = {}        # name -> (its label, its text)
        for line, name in enumerate((
                "Now", "Scope", "Accept", "Verify", "Review", "Tests",
                "Ignored findings", "Choices", "Stage passes when",
                "Prompt")):
            key = _label("PlanKey", body, wrap=False)
            key.setText(name)
            value = _label("PlanValue", body)
            top = Qt.AlignmentFlag.AlignTop
            grid.addWidget(key, line, 0, top)
            grid.addWidget(value, line, 1, top)
            self.rows[name] = (key, value)
        grid.setRowStretch(len(self.rows), 1)
        self.details.setWidget(body)
        left.addWidget(self.details, 1)

        rule = QFrame(panel)
        rule.setObjectName("PlanRule")
        rule.setFixedWidth(1)
        outer.addWidget(rule)
        self.lead_scroll = self._scroller(panel, "Integrator")
        outer.addWidget(self.lead_scroll, 2)
        panel = QWidget(self.lead_scroll)
        panel.setObjectName("PlanBody")
        self.lead_scroll.setWidget(panel)
        right = QVBoxLayout(panel)
        right.setContentsMargins(0, 0, 8, 0)
        right.setSpacing(8)
        title = _label("PlanStageTitle", panel)
        title.setText("Integrator")
        right.addWidget(title)
        self.next_merge = _label("PlanValue", panel)
        self.integrator = _label("PlanDim", panel)
        right.addWidget(self.next_merge)
        right.addWidget(self.integrator)
        row = QHBoxLayout()
        self.lead_btn = _Button("Change its reviewers", panel,
                                lambda: self._pick_reviewers(""))
        row.addWidget(self.lead_btn)
        row.addStretch(1)
        right.addLayout(row)
        right.addStretch(1)

    @staticmethod
    def _scroller(parent, name: str) -> QScrollArea:
        """Text that scrolls. It takes the focus, so the keys scroll it."""
        out = QScrollArea(parent)
        out.setObjectName("PlanScroll")
        out.setFrameShape(QFrame.Shape.NoFrame)
        out.setWidgetResizable(True)
        out.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        out.setAccessibleName(name)
        return out

    # -------------------------------------------------------------- style ---

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.StyleChange and hasattr(self, "_sheet"):
            self._restyle()

    def _restyle(self) -> None:
        """The board's own sheet, on top of the app's. Setting it is a style
        change as well, so only a new one is set."""
        sheet = _qss()
        if sheet != self._sheet:
            self._sheet = sheet
            self.setStyleSheet(sheet)

    # --------------------------------------------------------------- show ---

    def show_plan(self, plan, readiness, run) -> None:
        """Show this and nothing of what was there. `readiness` None: not
        checked yet. `run` None: not started."""
        given = (plan, readiness, run)
        if given == self._given:
            return
        self._given = given
        focused = self._focused()
        old = self.plan
        self.run = run
        self.plan = run.plan if run is not None else plan
        self.readiness = readiness
        self._changed_since = plan.revision != self.plan.revision
        if self.picker is not None and (self.plan != old or not
                                        self._can_review(self.picker.task_id)):
            self.picker.reject()
        if self.confirm is not None and not self._active():
            self.confirm.reject()
        shape = [(s.number, s.name, [t.id for t in s.tasks])
                 for s in self.plan.stages]
        rebuilt = shape != self._shape
        if rebuilt:
            self._shape = shape
            self._build_columns()
        if self.selected not in self.cards:
            self.selected = self._first_choice()
        self.split.show()
        self._show_header()
        rebuilt = self._show_notices() or rebuilt
        for stage, column in zip(self.plan.stages, self.stages):
            text, tone = stage_line(self.plan, run, stage.number)
            column.merge.setText(text)
            _tone(column.merge, tone)
            column.head.setToolTip(_tip(f"Passes when: {stage.passes}"))
            column.setAccessibleName(f"Stage {stage.number}, {stage.name}")
            column.setAccessibleDescription(text)
            for task in stage.tasks:
                self.cards[task.id].show_task(
                    self.plan, task, self._task_run(task.id),
                    f"Stage {stage.number}, {stage.name}")
        self._show_selected()
        if rebuilt:
            self._tab_order()
        # the button that had the focus may be gone or off now. Never on to
        # its neighbour: a second press there would be another decision
        if focused is not None and self._focused() is not focused:
            self.cards[self.selected].setFocus()

    def _focused(self):
        """The board's widget with the keyboard focus, None while it is
        somewhere else in the window: the board never takes it from there."""
        w = QApplication.focusWidget()
        return w if w is not None and self.isAncestorOf(w) else None

    def _task_run(self, task_id: str):
        got = self.run.task(task_id) if self.run is not None else None
        return got or t_none(self.plan.task(task_id))

    def _active(self) -> bool:
        return self.run is not None and self.run.status in (pc.RUNNING,
                                                            pc.PAUSED)

    def _first_choice(self) -> str:
        """What needs the user, else the first task that isn't merged."""
        runs = [self._task_run(t.id) for t in self.plan.tasks]
        for good in (lambda t: t.status == pc.T_BLOCKED,
                     lambda t: t.status != pc.T_MERGED, lambda t: True):
            for tr in runs:
                if good(tr):
                    return tr.id
        return ""

    def _build_columns(self) -> None:
        body = QWidget(self.columns)
        body.setObjectName("PlanBody")
        row = QHBoxLayout(body)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        self.stages, self.cards = [], {}
        for stage in self.plan.stages:
            if self.stages:
                arrow = _label("PlanArrow", body, wrap=False)
                arrow.setText("→")
                row.addWidget(arrow, 0, Qt.AlignmentFlag.AlignTop)
            column = _Stage(stage, body)
            self.stages.append(column)
            row.addWidget(column, 1)
            for card in column.cards:
                self.cards[card.task_id] = card
                card.clicked.connect(
                    lambda _on=False, c=card: self.select(c.task_id))
                card.moved.connect(self._move)
        self.columns.setWidget(body)

    def _show_header(self) -> None:
        plan, run = self.plan, self.run
        self.title.setText(plan.title)
        ready = self.readiness is not None and self.readiness.allows(plan)
        if run is None or run.status == pc.READY:
            text, tone = (("Ready to start", GOOD) if ready else
                          ("Draft", WARN) if plan.state == plans.DRAFT else
                          ("Not ready", WARN))
        elif run.status == pc.RUNNING:
            text, tone = (("Checking after a restart", WARN)
                          if run.recovering else
                          ("On hold", BAD) if run.blockers else
                          ("Running", GOOD))
        else:
            text, tone = {pc.PAUSED: ("Paused", WARN),
                          pc.FINISHED: ("Finished", GOOD)}.get(
                              run.status, ("Cancelled", QUIET))
        self.status.setText(text)
        self.status.show()
        _tone(self.status, tone)
        runs = [self._task_run(t.id) for t in plan.tasks]
        merged = sum(1 for s in plan.stages if run is not None
                     and (run.stage(s.number) or pc.StageRun(0)).status
                     == pc.S_MERGED)
        self.summary.setText("     /     ".join((
            f"{sum(t.status in VERIFIED for t in runs)} of "
            f"{_count(len(runs), 'task')} verified",
            f"{merged} of {_count(len(plan.stages), 'stage')} merged",
            f"Up to {_count(plan.parallel, 'agent')} at once",
            f"Target {plan.target}")))

        self.start_btn.setVisible(run is None or run.status == pc.READY)
        self.start_btn.setEnabled(ready)
        self.start_btn.setToolTip(_tip(
            f"Open the agents of stage 1. Each stage merges into "
            f"{plan.target} before the next one starts." if ready else
            self._why_not()))
        active = self._active()
        paused = active and run.status == pc.PAUSED
        self.pause_btn.setVisible(active and not paused)
        self.resume_btn.setVisible(paused)
        self.cancel_btn.setVisible(active)
        self.stop_btn.setVisible(active)
        current = run.current() if active else None
        last = current is None or current.number == len(plan.stages)
        asked = active and run.stop_after_stage
        self.stop_btn.setText(f"Stops after stage {current.number}"
                              if asked and current else "Stop after stage")
        self.stop_btn.setEnabled(active and not (last or asked or paused))
        self.stop_btn.setToolTip(_tip(
            "The plan pauses once this stage is merged." if asked else
            "The plan ends after this stage anyway." if last else
            "The plan is paused already." if paused else
            "Finish and merge this stage, then pause."))

    def _why_not(self) -> str:
        if self.readiness is None:
            return "The plan has not been checked yet."
        n = len(self.readiness.blockers)
        if n:
            return f"{_count(n, 'thing')} to settle before this can start."
        return ("The checks were for another version of this plan. It has to "
                "be checked again.")

    # ------------------------------------------------------------ notices ---

    def _notice_rows(self) -> list:
        """[(tone, text, task to show, ((button, intent), ...))], what stops
        the plan first."""
        run, out = self.run, []
        if self._active():
            for b in run.blockers:
                out.append((BAD, b.message, b.task, self._ways_out(b)))
        if run is not None and self._changed_since and self._active():
            out.append((QUIET, "The plan file changed after you approved "
                        "this run. The run keeps the version you approved.",
                        "", ()))
        if run is None or run.status in (pc.READY, pc.PAUSED):
            ready = self.readiness
            if run is None and not (ready and (ready.blockers
                                               or ready.allows(self.plan))):
                out.append((WARN, self._why_not(), "", ()))
            for f in ready.findings if ready else ():
                where = f"{task_title(f.task)}: " if f.task else ""
                line = f" (line {f.line})" if f.line else ""
                out.append((BAD if f.level == pc.BLOCKER else WARN,
                            f"{where}{f.message}{line}", f.task, ()))
        return out

    def _ways_out(self, b) -> tuple:
        """The buttons beside one blocker."""
        run = self.run
        if run.recovering:
            return ()
        out = []
        rec = run.record(b.action_id) if b.action_id else None
        if rec is not None and rec.state == pc.UNSURE:
            out.append(("It did happen", pc.UserIntent(
                pc.CONFIRM, action_id=b.action_id)))
        if b.task:
            out.append(("Retry", pc.UserIntent(pc.RETRY, task=b.task)))
        elif rec is not None or b.kind == pc.B_SHIP:
            current = run.current()
            stage = (rec.action.stage if rec is not None else
                     current.number if current else 0)
            if stage:
                out.append(("Retry", pc.UserIntent(pc.RETRY, stage=stage)))
        return tuple(out)

    def _show_notices(self) -> bool:
        """True when the rows were built again."""
        rows = self._notice_rows()
        if rows == self._notices_shown:
            return False
        self._notices_shown = rows
        body = QWidget(self.notices)
        body.setObjectName("PlanBody")
        box = QVBoxLayout(body)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(5)
        self.notice_buttons = []
        for tone, text, task, ways in rows:
            frame = QFrame(body)
            frame.setObjectName("PlanNotice")
            frame.setProperty("tone", tone)
            lay = QHBoxLayout(frame)
            lay.setContentsMargins(10, 5, 6, 5)
            lay.setSpacing(6)
            label = _label("PlanValue", frame)
            label.setText(text)
            lay.addWidget(label, 1)
            buttons = [_Button(name, frame,
                               lambda i=intent: self.intent.emit(i))
                       for name, intent in ways]
            if task in self.cards:
                buttons.append(_Button("Show task", frame,
                                       lambda t=task: self.select(t, True)))
            for btn in buttons:
                btn.setAccessibleDescription(text)
                lay.addWidget(btn)
            self.notice_buttons += buttons
            box.addWidget(frame)
        box.addStretch(1)
        # its sender may be a button in the old body, which setWidget would
        # delete at once
        old = self.notices.takeWidget()
        if old is not None:
            old.hide()
            old.deleteLater()
        self.notices.setWidget(body)
        self.notices.setVisible(bool(rows))
        self._fit_notices()
        return True

    def _fit_notices(self) -> None:
        body = self.notices.widget()
        if body is None:
            return
        width = max(self.width() - 40, 200)
        need = body.layout().totalHeightForWidth(width)
        if need < 0:
            need = body.sizeHint().height()
        self.notices.setFixedHeight(min(max(need, 1), NOTICES_MAX_PX))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._fit_notices()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._fit_notices()     # the sheet's fonts count only once shown

    # ---------------------------------------------------------- selection ---

    def select(self, task_id: str, focus: bool = False) -> None:
        """Show this task below. The board's own state, not an intent."""
        if task_id not in self.cards:
            return
        self.selected = task_id
        self._show_selected()
        card = self.cards[task_id]
        self.columns.ensureWidgetVisible(card)
        if focus:
            card.setFocus()

    def _move(self, card, stages: int, tasks: int) -> None:
        at = next(i for i, s in enumerate(self.stages) if card in s.cards)
        row = self.stages[at].cards.index(card) + tasks
        to = self.stages[min(max(at + stages, 0), len(self.stages) - 1)].cards
        self.select(to[min(max(row, 0), len(to) - 1)].task_id, True)

    def _show_selected(self) -> None:
        plan, task_id = self.plan, self.selected
        task, tr = plan.task(task_id), self._task_run(task_id)
        for key, card in self.cards.items():
            on = key == task_id
            card.setFocusPolicy(Qt.FocusPolicy.StrongFocus if on
                                else Qt.FocusPolicy.ClickFocus)
            if card.property("selected") != on:
                card.setProperty("selected", on)
                repolish(card)
        text, tone = TASK_STATUS.get(tr.status, (tr.status, QUIET))
        self.task_title.setText(
            f"{tr.agent.name}  /  {task_title(task_id)}"
            if tr.agent and tr.agent.name else task_title(task_id))
        self.task_status.setText(text)
        _tone(self.task_status, tone)
        n = review_round(task, tr)
        self.task_round.setText(f"Round {n}")
        self.task_round.setVisible(n > 0)
        _tone(self.task_round, QUIET)

        now = [b.message for b in (self.run.blockers if self._active()
                                   else ()) if b.task == task_id]
        values = {
            "Now": "\n".join(now) or tr.note,
            "Scope": task.owns, "Accept": task.accept, "Verify": task.verify,
            "Review": reviewer_lines(plan, task.reviewers, tr.reviews),
            "Tests": "\n".join(
                f"{t.command}: {'passed' if t.passed else 'failed'}"
                + (f" ({t.summary})" if t.summary else "")
                for t in tr.tests),
            "Ignored findings": "\n".join(
                f"{what}. Why: {why}" for r in tr.reviews
                for what, why in r.ignored),
            "Choices": "\n".join(tr.choices),
            "Stage passes when": plan.stage_of(task_id).passes,
            "Prompt": task.text}
        for name, (key, value) in self.rows.items():
            value.setText(values[name])
            key.setVisible(bool(values[name]))
            value.setVisible(bool(values[name]))

        for btn, what in ((self.terminal_btn, "The task's agent"),
                          (self.diff_btn, "What this task changed so far")):
            btn.setEnabled(tr.agent is not None)
            btn.setToolTip(_tip(what if tr.agent is not None else
                                "This task has no agent yet."))
        for btn, owner in ((self.reviewers_btn, task_id),
                           (self.lead_btn, "")):
            can = self._can_review(owner)
            btn.setEnabled(can)
            btn.setToolTip(_tip(
                "" if can else "The plan is over." if not self._active() else
                "Pause the plan first." if self.run.status != pc.PAUSED else
                "This task has started, so its reviewers stay."))
        stuck = (self._active() and not self.run.recovering
                 and tr.status == pc.T_BLOCKED)
        self.retry_btn.setVisible(stuck)
        others = [p.name for p in plan.profiles if p.name != tr.profile]
        self.reassign_btn.setVisible(stuck and bool(others))
        shown = [a.data() for a in self.reassign_menu.actions()]
        if shown != [(task_id, n) for n in others]:
            # not clear(), which deletes them at once: one of them may be
            # the click that brought this state
            for act in self.reassign_menu.actions():
                self.reassign_menu.removeAction(act)
                act.deleteLater()
            for name in others:
                label = f"{name}: {profile_label(plan, name)}"
                act = self.reassign_menu.addAction(label.replace("&", "&&"))
                act.setData((task_id, name))
                act.triggered.connect(
                    lambda _on=False, t=task_id, p=name:
                    self._emit(pc.REASSIGN, task=t, profile=p))
        self._show_integrator()

    def _show_integrator(self) -> None:
        plan, run = self.plan, self.run
        current = run.current() if run is not None else pc.StageRun(1)
        if current is None:
            text = f"Every stage is merged into {plan.target}."
        elif run is not None and run.status == pc.CANCELLED:
            text = "The plan was cancelled. Nothing more is merged."
        else:
            stage = plan.stages[current.number - 1]
            text = (f"Next merge: stage {stage.number}, {stage.name}, into "
                    f"{plan.target}.\n"
                    f"{stage_line(plan, run, stage.number)[0]}.")
        self.next_merge.setText(text)
        pull = current.pull if current is not None else None
        self.integrator.setText(
            f"{profile_label(plan, plan.integrator.agent)} makes one pull "
            "request for the whole stage.\nReviewed by:\n" + reviewer_lines(
                plan, plan.integrator.reviewers, pull.reviews if pull else ()))

    def _tab_order(self) -> None:
        """Top to bottom, though the cards are the newest widgets."""
        chain = [*self.controls, *self.notice_buttons, *self.cards.values(),
                 *self.task_buttons, self.details, self.lead_scroll,
                 self.lead_btn]
        for a, b in zip(chain, chain[1:]):
            QWidget.setTabOrder(a, b)

    # ------------------------------------------------------------- clicks ---

    def _emit(self, kind: str, **what) -> None:
        self.intent.emit(pc.UserIntent(kind, **what))

    def _emit_task(self, kind: str) -> None:
        self._emit(kind, task=self.selected)

    def _can_review(self, task_id: str) -> bool:
        """An approved run takes other reviewers only as a new revision,
        while paused, and never for a task that has started (ADOPT)."""
        if self.run is None or self.run.status == pc.READY:
            return not task_id or self.plan.task(task_id) is not None
        if self.run.status != pc.PAUSED or self.run.recovering:
            return False
        return not task_id or (
            self.plan.task(task_id) is not None
            and self._task_run(task_id).agent is None
            and self._task_run(task_id).status in (pc.T_WAITING, pc.T_QUEUED))

    def _pick_reviewers(self, task_id: str) -> None:
        if self.picker is not None:
            return
        picker = self.picker = ReviewerPicker(self.plan, task_id, self)

        def done(result):
            self.picker = None
            picker.deleteLater()
            if result == QDialog.DialogCode.Accepted:
                self._emit(pc.SET_REVIEWERS, task=task_id,
                           reviewers=picker.names())
        picker.finished.connect(done)
        picker.open()

    def _ask_cancel(self) -> None:
        if self.confirm is not None:
            return
        box = self.confirm = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle("Cancel plan")
        box.setText("Cancel this plan?")
        box.setInformativeText(
            "It starts no more agents and ships nothing more, and it can't "
            "be resumed. Agents already working go on, and what is merged "
            "stays merged.")
        yes = box.addButton("Cancel the plan",
                            QMessageBox.ButtonRole.AcceptRole)
        no = box.addButton("Keep it", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(no)
        box.setEscapeButton(no)

        def done(_result):
            self.confirm = None
            box.deleteLater()
            if box.clickedButton() is yes:
                self._emit(pc.CANCEL)
        box.finished.connect(done)
        box.open()


# ------------------------------------------------------------- the sheet ---

def _qss() -> str:
    """The board's look in the current skin. The app's sheet turns the focus
    outline off, so the borders here show the focus."""
    p = Palette
    inks = {GOOD: p.GREEN, BUSY: p.ACCENT_ORANGE, WARN: p.YELLOW, BAD: p.RED,
            QUIET: p.TEXT_DIM}
    tones = "".join(
        f'#PlanPill[tone="{t}"], #PlanMerge[tone="{t}"] {{ color: {c};'
        f" background: {rgba(c, 0.15)}; }}\n"
        f'#PlanCardNote[tone="{t}"] {{ color: {c}; }}\n'
        f'#PlanNotice[tone="{t}"] {{ background: {rgba(c, 0.10)};'
        f" border: 1px solid {rgba(c, 0.45)}; }}\n"
        for t, c in inks.items())
    return f"""
#PlanBoard {{ background: {p.BG_ROOT}; }}
#PlanScroll, #PlanBody {{ background: transparent; }}
#PlanScroll:focus {{ border: 1px solid {p.ACCENT_ORANGE}; }}
#PlanBoard QLabel {{ background: transparent; }}
#PlanTitle {{ font-size: 22px; font-weight: 600; }}
#PlanStageTitle {{ font-size: 15px; font-weight: 600; }}
#PlanDim, #PlanKey {{ color: {p.TEXT_DIM}; }}
#PlanKey {{ font-weight: 600; }}
#PlanArrow {{ color: {p.ACCENT_GOLD}; font-size: 16px; padding-top: 10px; }}
#PlanProblem {{ color: {p.RED}; }}
#PlanStage, #PlanInspector {{
    background: {p.BG_PANEL}; border: 1px solid {p.BORDER};
    border-radius: 8px;
}}
#PlanRule {{ background: {p.BORDER}; border: none; }}
#PlanCard {{
    background: {p.BG_CARD}; border: 1px solid {p.BORDER};
    border-radius: 6px; padding: 0; text-align: left;
}}
#PlanCard:hover {{ background: {p.BG_HOVER}; }}
#PlanCard[selected="true"] {{
    background: {p.BG_ACTIVE}; border-color: {p.ACCENT_GOLD};
}}
#PlanCard:focus {{ border: 2px solid {p.ACCENT_ORANGE}; }}
#PlanCardTitle {{ font-size: 14px; font-weight: 600; }}
#PlanPill {{
    border-radius: 5px; padding: 2px 8px; font-size: 12px; font-weight: 600;
}}
#PlanMerge {{
    border-radius: 6px; padding: 8px; font-weight: 600;
}}
#PlanNotice {{ border-radius: 5px; }}
#PlanButton, #PlanStart {{
    background: {p.BG_INPUT}; color: {p.TEXT};
    border: 1px solid {p.BORDER}; border-radius: 4px; padding: 4px 11px;
}}
#PlanStart {{
    border-color: {p.ACCENT_GOLD}; color: {p.ACCENT_GOLD}; font-weight: 700;
}}
#PlanButton:hover, #PlanStart:hover {{ background: {p.BG_HOVER}; }}
#PlanButton:focus, #PlanStart:focus {{ border-color: {p.ACCENT_ORANGE}; }}
#PlanButton:disabled, #PlanStart:disabled {{
    background: transparent; color: {p.TEXT_FAINT};
    border-color: {p.BORDER_SOFT};
}}
#PlanBoard QSplitter::handle {{ background: transparent; height: 8px; }}
""" + tones
