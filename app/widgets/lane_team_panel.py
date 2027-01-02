"""The New Workspace dialog's team panel: the agents a workspace with lanes
starts with (app/lane_team.py holds the data and the rules).

Two sections in one scroll area. Integrator: a checkbox, and under it the
model, effort and reviewers of the one Claude agent that gets the role.
Implementers: a row per installed AI CLI with its model, its effort and a
[-] n [+] count, plus rows added by hand for a second setup of the same CLI
(two Opus and one Sonnet, say). Under the rows, who reviews them: one list
for all, or a list under each row that opens at least one agent. Separate
lists start with another CLI than the row's own
(lane_team.suggested_reviewers).

The panel only collects the choice. `team()` is what the user sees and what
OK opens; `setup()` also keeps what this repository rules out (a Muse row
where Muse can't have a lane), so saving it as the default loses nothing.

In a folder inside a larger repository a saved team opens no agents until
the user picks some there: each lane would copy the whole repository, so a
default never decides that (`_hold_default`).

Which models a login's plan includes is asked of the CLIs in the background
(`codex debug models`, `agy models`), as in New Agent. A saved model stays
picked until such an answer says the login lacks it.
"""

from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QApplication, QButtonGroup, QCheckBox,
                               QComboBox, QFrame, QHBoxLayout, QLabel,
                               QLayout, QMenu, QPushButton, QRadioButton,
                               QScrollArea, QSizePolicy, QToolButton,
                               QVBoxLayout, QWidget)

from .. import account_fallback, accounts, lane_team, providers, reviewers
from .. import ui_theme
from ..process_worker import AI_KINDS
from .kind_icons import kind_icon
from .reviewers_dialog import ReviewerListEditor, _WheelToScroll

KIND_OF = {key: kind for kind, key in AI_KINDS.items()}
EFFORT_IN_MODEL = "In the model"


def _account(provider: str):
    """The login a new agent of `provider` runs on, None when AI Hive
    manages none for it (Gemini)."""
    return (accounts.active_account(provider)
            if provider in accounts.SWITCHABLE else None)


def model_rows(provider: str) -> list:
    """[(label, value, ok)] for `provider`'s new agents, as New Agent lists
    them: what the login offers, then what its plan lacks."""
    if provider == "gemini":
        return [(label, value, state == providers.GEMINI_OK)
                for label, value, state in providers.gemini_model_choices()
                if state != providers.GEMINI_UNKNOWN]
    return [(label, value, state == providers.MODEL_OK)
            for label, value, state in account_fallback.model_choices(
                provider, _account(provider))]


def start_pick(provider: str, agent_default=None) -> tuple:
    """(model, effort) a row starts on: the user's New Agent default when it
    is for this provider, else New Agent's own start pick."""
    d = agent_default or {}
    if d and d.get("kind") == KIND_OF[provider].value:
        return d.get("model", ""), d.get("effort", "")
    if provider == "claude":
        return providers.CLAUDE_START_MODEL, providers.CLAUDE_START_EFFORT
    return "", ""


class AgentRow(QWidget):
    """One implementer setup, or the integrator's (`counted` False)."""
    changed = Signal()
    removeRequested = Signal(object)    # self

    def __init__(self, provider: str, model: str, effort: str, start: tuple,
                 count: int = 0, own_reviewers=(), counted: bool = True,
                 removable: bool = False, pending: bool = False,
                 parent=None):
        super().__init__(parent)
        self.provider = provider
        self._start = start
        self._want = model      # the pick, even while no list names it
        self._pending = pending
        self.count = count
        self.blocked = ""       # why this repository can't have one
        self.saved_reviewers = list(own_reviewers)
        self.editor = None      # its own reviewers, made when first shown
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(6)
        lay = QHBoxLayout()
        lay.setSpacing(6)
        outer.addLayout(lay)

        self.icon = QLabel(self)
        self.icon.setPixmap(kind_icon(KIND_OF[provider]).pixmap(QSize(16, 16)))
        self.icon.setFixedWidth(20)
        text = providers.get(provider).display
        account = _account(provider)
        if account is not None and accounts.login_known(account) is False:
            text += " (not signed in)"
        self.name = QLabel(text, self)
        self.model = QComboBox(self)
        self.model.setMinimumContentsLength(14)
        self.model.setMaxVisibleItems(20)
        self.model.setToolTip("The model this agent starts on")
        self.effort = QComboBox(self)
        self.effort.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToContents)
        self._wheel = _WheelToScroll(self)
        for box in (self.model, self.effort):
            box.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            box.installEventFilter(self._wheel)
        lay.addWidget(self.icon)
        lay.addWidget(self.name)
        lay.addWidget(self.model, 1)
        lay.addWidget(self.effort)

        self.minus = self.plus = self.value_label = self.remove = None
        if counted:
            self.minus = QPushButton("-", self)
            self.value_label = QLabel(self)
            self.plus = QPushButton("+", self)
            for btn in (self.minus, self.plus):
                btn.setObjectName("CountStepBtn")
                btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self.value_label.setObjectName("CountValue")
            self.value_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.value_label.setFixedWidth(24)
            self.minus.clicked.connect(lambda: self._step(-1))
            self.plus.clicked.connect(lambda: self._step(1))
            self.remove = QToolButton(self)
            self.remove.setText("✕")
            self.remove.setObjectName("ReviewerRemove")
            self.remove.setToolTip("Remove this row")
            self.remove.setCursor(Qt.CursorShape.PointingHandCursor)
            keep = self.remove.sizePolicy()
            keep.setRetainSizeWhenHidden(True)
            self.remove.setSizePolicy(keep)
            self.remove.setVisible(removable)
            self.remove.clicked.connect(
                lambda: self.removeRequested.emit(self))
            for w in (self.minus, self.value_label, self.plus, self.remove):
                lay.addWidget(w)

        self.reviews = QWidget(self)
        rev = QVBoxLayout(self.reviews)
        rev.setContentsMargins(26, 0, 0, 6)
        rev.setSpacing(4)
        head = QLabel("Reviewed by", self.reviews)
        head.setObjectName("ReviewerColumn")
        rev.addWidget(head)
        self._reviews_lay = rev
        self.reviews.setVisible(False)
        outer.addWidget(self.reviews)

        self.refill_models()
        self._fill_efforts(effort)
        self.model.activated.connect(self._on_model_picked)
        self.show_count(room=1)

    # ------------------------------------------------------- the pickers ---

    def refill_models(self, answered: bool = False) -> None:
        """List the login's models again, keeping the pick. `answered`: the
        CLI just said what the login includes, so a pick it lacks falls back
        to the start model (never silently before that)."""
        if answered:
            self._pending = False
        rows = model_rows(self.provider)
        self.model.blockSignals(True)
        self.model.clear()
        for label, value, ok in rows:
            if ok:
                self.model.addItem(label, value)
        off = [label for label, _value, ok in rows if not ok]
        if off:
            self.model.insertSeparator(self.model.count())
        faint = QColor(ui_theme.Palette.TEXT_FAINT)
        for label in off:
            self.model.addItem(f"{label} ({providers.UNAVAILABLE_NOTE})", None)
            item = self.model.model().item(self.model.count() - 1)
            item.setEnabled(False)
            item.setForeground(faint)
            item.setToolTip(f"The account new agents run on doesn't include "
                            f"{label} in its plan.")
        at = self.model.findData(self._want)
        if at < 0 and self._want and self._pending:
            self.model.addItem(self._want, self._want)
            at = self.model.count() - 1
        if at < 0:
            at = self.model.findData(self._start[0])
            self._want = self._start[0] if at >= 0 else ""
        self.model.setCurrentIndex(max(at, 0))
        self.model.blockSignals(False)
        fm = self.model.fontMetrics()
        self.model.view().setMinimumWidth(40 + max(
            (fm.horizontalAdvance(self.model.itemText(i))
             for i in range(self.model.count())), default=0))

    def _on_model_picked(self, _index: int) -> None:
        self._want = self.model.currentData() or ""
        self._fill_efforts(self.effort.currentData() or "")

    def _fill_efforts(self, effort: str) -> None:
        account = _account(self.provider)
        tokens = providers.provider_efforts(
            self.provider, self.model.currentData() or "",
            accounts.home_of(account) if account is not None else "")
        self.effort.clear()
        if not tokens:
            self.effort.addItem(EFFORT_IN_MODEL, "")
            self.effort.setEnabled(False)
            self.effort.setToolTip("This CLI's effort is part of the model "
                                   "you pick.")
            return
        for tok in tokens:
            self.effort.addItem(tok.capitalize() if tok else "Default", tok)
        self.effort.setCurrentIndex(max(self.effort.findData(effort), 0))
        self.effort.setToolTip(
            "How hard this agent thinks. Default leaves it to the CLI's own "
            "setting.")

    # --------------------------------------------------------- the count ---

    def _step(self, by: int) -> None:
        self.count = max(0, self.count + by)
        self.changed.emit()

    def set_blocked(self, why: str) -> None:
        self.blocked = why

    def active_count(self) -> int:
        """How many agents this row opens here."""
        return 0 if self.blocked else self.count

    def show_count(self, room: int) -> None:
        """Redraw the stepper; `room` is how many more agents fit."""
        if self.minus is None:
            return
        n = self.active_count()
        self.value_label.setText(str(n))
        self.minus.setEnabled(n > 0)
        self.plus.setEnabled(not self.blocked and room > 0)
        tip = self.blocked or (
            "" if room > 0 else "The workspace is at its agent limit.")
        for w in (self.name, self.value_label, self.plus):
            w.setToolTip(tip)
        self.name.setEnabled(not self.blocked)

    # ----------------------------------------------------- its reviewers ---

    def show_reviewers(self, on: bool, choices, found, resized) -> None:
        if on and self.editor is None:
            self.editor = ReviewerListEditor(
                self.saved_reviewers
                or lane_team.suggested_reviewers(self.provider, found),
                choices, found, self.reviews, heads=False)
            _no_auto_default(self.editor)
            self.editor.resized.connect(resized)
            self._reviews_lay.addWidget(self.editor)
        self.reviews.setVisible(on)

    def value(self) -> dict:
        return {"provider": self.provider,
                "model": self.model.currentData() or "",
                "effort": self.effort.currentData() or "",
                "count": self.count,
                "reviewers": (self.editor.value() if self.editor is not None
                              else list(self.saved_reviewers))}


def _no_auto_default(widget) -> None:
    """Enter creates the workspace: no button in here may take it."""
    for btn in widget.findChildren(QPushButton):
        btn.setAutoDefault(False)


class LaneTeamPanel(QWidget):
    """`team`: a saved default (lane_team.clean_team) to start from.
    `agent_default`: New Agent's saved default, for the start picks.
    `inputs`: () -> ({provider: [(label, id, ok)]}, {provider: found}) for
    the reviewer rows (MainWindow._reviewer_dialog_inputs). `max_agents`:
    the workspace's agent limit."""
    resized = Signal()      # its height may have changed

    def __init__(self, team=None, agent_default=None, inputs=None,
                 max_agents: int = 12, parent=None):
        super().__init__(parent)
        team = lane_team.clean_team(team)
        self._agent_default = agent_default or {}
        self._inputs = inputs or (lambda: ({}, {}))
        self._max = max_agents
        self._choices, self._found = self._inputs()
        self.providers = [p for p in providers.AI_PROVIDER_KEYS
                          if providers.detected(p)]
        self._pending = {p for p in ("openai", "gemini")
                         if p in self.providers}
        self._muse_why = self._nested_in = ""
        # a saved team nobody changed yet, and its counts while a nested
        # folder holds them back (_hold_default)
        self._untouched = bool(team)
        self._held = None

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(6)
        self._body = QWidget(self)
        self._body.setObjectName("ReviewersBody")
        body = QVBoxLayout(self._body)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(10)
        self._scroll = QScrollArea(self)
        self._scroll.setObjectName("ReviewersScroll")
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setWidgetResizable(True)
        self._scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setWidget(self._body)
        root.addWidget(self._scroll, 1)

        self._build_integrator(body, team)
        self._build_implementers(body, team)
        body.addStretch(1)

        self.summary = QLabel(self)
        self.summary.setObjectName("ReviewerSectionNote")
        self.summary.setWordWrap(True)
        root.addWidget(self.summary)
        self.note = QLabel(self)
        self.note.setObjectName("ReviewerOverrideNote")
        self.note.setTextFormat(Qt.TextFormat.PlainText)
        self.note.setWordWrap(True)
        self.note.setVisible(False)
        root.addWidget(self.note)
        _no_auto_default(self)
        self._sync()
        self._ask_plans()

    # -------------------------------------------------------------- build ---

    def _section(self, body) -> QVBoxLayout:
        panel = QFrame(self._body)
        panel.setObjectName("ReviewerSection")
        box = QVBoxLayout(panel)
        box.setContentsMargins(14, 12, 14, 12)
        box.setSpacing(6)
        body.addWidget(panel)
        return box

    @staticmethod
    def _label(text: str, name: str, parent) -> QLabel:
        label = QLabel(text, parent)
        label.setObjectName(name)
        label.setWordWrap(name == "ReviewerSectionNote")
        return label

    def _build_integrator(self, body, team: dict) -> None:
        box = self._section(body)
        panel = box.parentWidget()
        has_claude = "claude" in self.providers
        self.integrator_check = QCheckBox("Start with an integrator", panel)
        self.integrator_check.setObjectName("TeamIntegrator")
        self.integrator_check.setChecked(
            has_claude and bool(team.get("integrator")))
        self.integrator_check.setEnabled(has_claude)
        self.integrator_check.setToolTip(
            "A Claude agent that merges the finished lanes into one pull "
            "request when you ask it to." if has_claude else
            "The integrator of a new team is a Claude agent, and Claude Code "
            "was not found on this PC.")
        box.addWidget(self.integrator_check)
        self._integrator_body = QWidget(panel)
        inner = QVBoxLayout(self._integrator_body)
        inner.setContentsMargins(0, 2, 0, 0)
        inner.setSpacing(6)
        start = start_pick("claude", self._agent_default)
        self.integrator_row = AgentRow(
            "claude", team.get("integrator_model", start[0]),
            team.get("integrator_effort", start[1]), start, counted=False,
            parent=self._integrator_body)
        inner.addWidget(self.integrator_row)
        inner.addSpacing(4)
        inner.addWidget(self._label("Reviewers of its pull requests",
                                    "ReviewerSectionNote",
                                    self._integrator_body))
        self.integrator_reviewers = ReviewerListEditor(
            team.get("integrator_reviewers"), self._choices, self._found,
            self._integrator_body)
        self.integrator_reviewers.resized.connect(self._later_fit)
        inner.addWidget(self.integrator_reviewers)
        box.addWidget(self._integrator_body)
        self.integrator_check.clicked.connect(lambda _on: self._touch())

    def _build_implementers(self, body, team: dict) -> None:
        box = self._section(body)
        panel = box.parentWidget()
        box.addWidget(self._label("Implementers", "ReviewerSectionTitle",
                                  panel))
        box.addWidget(self._label(
            "How many agents of each to open. Each one works in its own "
            "lane.", "ReviewerSectionNote", panel))
        self.rows: list[AgentRow] = []
        self._rows_lay = QVBoxLayout()
        self._rows_lay.setSpacing(6)
        box.addLayout(self._rows_lay)
        saved = [r for r in team.get("rows", ())
                 if r["provider"] in self.providers]
        for provider in self.providers:
            mine = [r for r in saved if r["provider"] == provider]
            for i, r in enumerate(mine or [None]):
                self._add_row(provider, r, removable=i > 0)
        more = QHBoxLayout()
        self.more_btn = QPushButton("+  Add another setup", panel)
        self.more_btn.setObjectName("ReviewerAdd")
        self.more_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.more_btn.setToolTip(
            "Another model or effort of the same CLI: two agents on Opus "
            "and one on Sonnet, for example.")
        self.more_btn.setEnabled(bool(self.providers))
        self.more_btn.clicked.connect(self._pop_more)
        more.addWidget(self.more_btn)
        more.addStretch(1)
        box.addLayout(more)

        box.addSpacing(6)
        self.shared_radio = QRadioButton("One reviewer setup for all "
                                         "implementers", panel)
        self.own_radio = QRadioButton("Separate reviewers for each", panel)
        own = bool(team.get("own_reviewers"))
        self._review_mode = QButtonGroup(self)
        for radio in (self.shared_radio, self.own_radio):
            radio.setObjectName("ReviewerChoice")
            self._review_mode.addButton(radio)
        self.own_radio.setToolTip(
            "Pick who reviews each row's agents. A Codex row starts with a "
            "Claude reviewer, since a model tends to miss its own mistakes.")
        (self.own_radio if own else self.shared_radio).setChecked(True)
        box.addWidget(self.shared_radio)
        self._shared_body = QWidget(panel)
        shared = QVBoxLayout(self._shared_body)
        shared.setContentsMargins(24, 0, 0, 4)
        self.shared_reviewers = ReviewerListEditor(
            team.get("reviewers"), self._choices, self._found,
            self._shared_body)
        self.shared_reviewers.resized.connect(self._later_fit)
        shared.addWidget(self.shared_reviewers)
        box.addWidget(self._shared_body)
        box.addWidget(self.own_radio)
        self.own_radio.toggled.connect(lambda _on: self._sync())

    def _add_row(self, provider: str, saved=None, removable=False,
                 count: int = 0, at: int | None = None) -> AgentRow:
        start = start_pick(provider, self._agent_default)
        r = saved or {"model": start[0], "effort": start[1], "count": count,
                      "reviewers": []}
        row = AgentRow(provider, r["model"], r["effort"], start, r["count"],
                       r["reviewers"], removable=removable,
                       pending=provider in self._pending,
                       parent=self._body)
        _no_auto_default(row)
        row.changed.connect(self._touch)
        row.removeRequested.connect(self._remove_row)
        at = len(self.rows) if at is None else at
        self.rows.insert(at, row)
        self._rows_lay.insertWidget(at, row)
        return row

    def _pop_more(self) -> None:
        menu = QMenu(self)
        for provider in self.providers:
            menu.addAction(kind_icon(KIND_OF[provider]),
                           providers.get(provider).display,
                           lambda p=provider: self.add_setup(p))
        menu.exec(self.more_btn.mapToGlobal(
            self.more_btn.rect().bottomLeft()))
        menu.deleteLater()

    def add_setup(self, provider: str) -> AgentRow:
        """Another row of `provider`, under its last one, opening one agent
        while there is room."""
        at = max((i for i, r in enumerate(self.rows)
                  if r.provider == provider), default=len(self.rows) - 1) + 1
        row = self._add_row(provider, removable=True,
                            count=1 if self._room() > 0 else 0, at=at)
        self._touch()
        return row

    def _remove_row(self, row) -> None:
        if row not in self.rows:
            return
        self.rows.remove(row)
        row.setParent(None)
        row.deleteLater()
        self._touch()

    # --------------------------------------------------------------- state ---

    def _room(self) -> int:
        return self._max - lane_team.agent_count(self.team())

    def set_repo(self, nested_in: str = "", muse_why: str = "") -> None:
        """What the picked folder changes: a workspace inside a larger
        repository says what its lanes copy, and Muse's row says why it
        can't have a lane here."""
        self._muse_why = muse_why
        self._nested_in = nested_in
        self._hold_default(bool(nested_in))
        self._sync()

    def _touch(self) -> None:
        """The user changed who the team is: it is their pick now, in any
        folder."""
        self._untouched = False
        self._sync()

    def _hold_default(self, hold: bool) -> None:
        """Open no agents from an untouched saved team while `hold`, and
        bring its counts back after."""
        if not self._untouched or hold == (self._held is not None):
            return
        if hold:
            self._held = (self.integrator_check.isChecked(),
                          [row.count for row in self.rows])
            integrator, counts = False, [0] * len(self.rows)
        else:
            (integrator, counts), self._held = self._held, None
        self.integrator_check.setChecked(integrator)
        for row, count in zip(self.rows, counts):
            row.count = count

    def _sync(self) -> None:
        self._integrator_body.setVisible(self.integrator_check.isChecked())
        for row in self.rows:
            if row.provider == "muse":
                row.set_blocked(self._muse_why)
        # a folder where Muse can take a lane again brings its saved count
        # back: never past the limit
        over = -self._room()
        for row in reversed(self.rows):
            if over <= 0:
                break
            cut = min(over, row.active_count())
            row.count -= cut
            over -= cut
        room = self._room()
        own = self.own_radio.isChecked()
        for row in self.rows:
            row.show_count(room)
            row.show_reviewers(own and row.active_count() > 0, self._choices,
                               self._found, self._later_fit)
        self.integrator_check.setEnabled(
            "claude" in self.providers
            and (room > 0 or self.integrator_check.isChecked()))
        self._shared_body.setVisible(not own)
        self._align()
        n = lane_team.agent_count(self.team())
        self.summary.setText(
            "No agents yet: the workspace opens empty." if not n else
            f"Opens {n} agent{'' if n == 1 else 's'}, "
            + ("in its own lane." if n == 1 else "each in its own lane."))
        notes = []
        if self._nested_in:
            notes.append(f"This folder is inside the repository at "
                         f"{self._nested_in}. Each lane copies the whole "
                         f"repository.")
        mode = (self._agent_default.get("permission_mode")
                if self._agent_default.get("kind") == "claude" else "")
        if mode and (self.integrator_check.isChecked()
                     or any(r.provider == "claude" and r.active_count()
                            for r in self.rows)):
            mode = providers.permission_mode_display(mode)
            notes.append(f"Claude agents start in {mode} mode, your New "
                         f"Agent default.")
        self.note.setText("\n".join(notes))
        self.note.setVisible(bool(notes))
        self._later_fit()

    def _align(self) -> None:
        """One width per column across the implementer rows."""
        if not self.rows:
            return
        for row in self.rows:
            row.name.ensurePolished()
            row.effort.ensurePolished()
        name = max(r.name.sizeHint().width() for r in self.rows)
        effort = max(r.effort.sizeHint().width() for r in self.rows)
        for row in self.rows + [self.integrator_row]:
            row.name.setFixedWidth(name)
            row.effort.setFixedWidth(effort)

    def setup(self) -> dict:
        """Everything picked, for the saved default."""
        return lane_team.clean_team({
            "integrator": self.integrator_check.isChecked(),
            "integrator_model":
                self.integrator_row.model.currentData() or "",
            "integrator_effort":
                self.integrator_row.effort.currentData() or "",
            "integrator_reviewers": self.integrator_reviewers.value(),
            "rows": [r.value() for r in self.rows],
            "own_reviewers": self.own_radio.isChecked(),
            "reviewers": self.shared_reviewers.value()})

    def team(self) -> dict:
        """The team OK opens in this repository."""
        out = self.setup()
        for row, r in zip(self.rows, out["rows"]):
            r["count"] = row.active_count()
        return out

    # ------------------------------------------------------ what plans have ---

    def _ask_plans(self) -> None:
        from .self_update_dialog import Job
        asks = {"openai": lambda home=accounts.home_of(
                    accounts.active_account("openai")):
                providers.fetch_codex_models(home),
                "gemini": providers.fetch_gemini_models}
        for provider in sorted(self._pending):
            job = Job(asks[provider], self,
                      name=f"ai-hive-{provider}-models", poll_ms=50)
            job.finished.connect(
                lambda got, p=provider: self._on_plan(p, got))
            job.start()

    def _on_plan(self, provider: str, got) -> None:
        # no answer (offline, not signed in) says nothing about the plan:
        # the picks stay as they are
        answered = isinstance(got, tuple) and bool(got)
        if answered:
            self._pending.discard(provider)
        for row in self.rows:
            if row.provider == provider:
                row.refill_models(answered=answered)
        if provider == "openai":
            self._choices = self._inputs()[0]
            for editor in ([self.integrator_reviewers, self.shared_reviewers]
                           + [r.editor for r in self.rows
                              if r.editor is not None]):
                editor.set_choices(self._choices)
        self._align()

    # ---------------------------------------------------------------- size ---

    def _later_fit(self) -> None:
        # after the event loop, once a removed row has left its layout
        QTimer.singleShot(0, self, self.fit)

    def fit(self) -> None:
        """Size the scroll area to its content, capped so the dialog's
        buttons stay on the screen."""
        for lay in self._body.findChildren(QLayout):
            lay.invalidate()
        self._body.updateGeometry()
        screen = self.screen() or QApplication.primaryScreen()
        tall = screen.availableGeometry().height() if screen else 10_000
        # the dialog's other rows, its buttons and title bar
        cap = max(tall - 340, 160)
        height = self._body.sizeHint().height()
        self._scroll.setMinimumHeight(min(height, cap))
        # no horizontal scrollbar: the dialog is as wide as the rows need,
        # the vertical scrollbar beside them included
        self._scroll.setMinimumWidth(
            self._body.minimumSizeHint().width()
            + self._scroll.verticalScrollBar().sizeHint().width())
        self.resized.emit()
