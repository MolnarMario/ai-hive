"""The Reviewers dialog: who reviews a workspace's lanes and its integrator,
or one card's own work (app/reviewers.py).

One dialog for both. The workspace's opens from its header's Reviewers
button (and from the New Workspace dialog, before there is a workspace)
with two sections, implementers and integrator, the first saying which
agents run reviewers of their own instead of its list. A card's opens from
its Reviewers tray button or its lane chip's menu with one section: for an
implementer a choice between the workspace's list and one of its own, for
the integrator the workspace's Integrator list itself. A row is one
reviewer: the CLI, the model and the effort, under column labels. Rows can
be added up to reviewers.MAX_REVIEWERS, and the last one has no remove
button: a lane always has a reviewer.

Each section sits in its own panel (#ReviewerSection) so two lists read as
two things. A card's own list stays visible while the workspace's is picked,
disabled and grayed (the theme's :disabled rules), so the user sees what
"its own" would start from; picking that option enables it.

A model the login a reviewer runs on can't use (its plan leaves it out)
is listed below a separator, greyed out and unselectable, saying why. The
caller passes the rows (`choices`: {provider: [(label, id, ok)]}) and may
hand fresher ones later (`set_choices`); a saved pick stays as it was,
even a greyed one, so nothing changes without the user.

The dialog only collects the choice; MainWindow hands it to the manager,
which rewrites the reviewers files running agents read at their next
review, so nothing restarts.
"""

import html

from PySide6.QtCore import QEvent, QObject, QTimer, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QApplication, QButtonGroup, QComboBox, QDialog,
                               QDialogButtonBox, QFrame, QHBoxLayout, QLabel,
                               QLayout,
                               QPushButton, QRadioButton, QScrollArea,
                               QSizePolicy,
                               QToolButton, QVBoxLayout, QWidget)

from .. import providers, reviewers, ui_theme
from ..perf_sections import perf_section


class _WheelToScroll(QObject):
    """A closed picker the user hasn't clicked passes the wheel on, so
    scrolling the dialog's list never changes a reviewer under the
    pointer."""

    def eventFilter(self, obj, event) -> bool:
        if event.type() == QEvent.Type.Wheel and not obj.hasFocus():
            event.ignore()
            return True
        return False


class ReviewerRow(QWidget):
    """One reviewer: CLI, model, effort, and a remove button."""
    removeRequested = Signal(object)    # self
    changed = Signal()      # the CLI changed, so the column widths may

    def __init__(self, value: dict, choices=None, found=None,
                 parent=None):
        super().__init__(parent)
        self._choices = choices or {}
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        self.provider = QComboBox(self)
        self.provider.setToolTip("Which CLI runs the review")
        found = found or {}
        for key in reviewers.REVIEWER_PROVIDERS:
            name = reviewers.PROVIDER_LABELS[key]
            if found and not found.get(key, True):
                name += " (not found)"
            self.provider.addItem(name, key)
        self.model = QComboBox(self)
        self.model.setMinimumContentsLength(14)
        self.model.setToolTip("The model the reviewer uses")
        self.effort = QComboBox(self)
        self.effort.setToolTip("How hard the reviewer thinks")
        for box in (self.provider, self.effort):
            box.setSizeAdjustPolicy(
                QComboBox.SizeAdjustPolicy.AdjustToContents)
        self._wheel = _WheelToScroll(self)
        for box in (self.provider, self.model, self.effort):
            box.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            box.installEventFilter(self._wheel)
        self.remove = QToolButton(self)
        self.remove.setText("✕")
        self.remove.setObjectName("ReviewerRemove")
        self.remove.setToolTip("Remove this reviewer")
        self.remove.setCursor(Qt.CursorShape.PointingHandCursor)
        # hidden on a lone row, but it keeps its place so columns line up
        keep = self.remove.sizePolicy()
        keep.setRetainSizeWhenHidden(True)
        self.remove.setSizePolicy(keep)
        lay.addWidget(self.provider)
        lay.addWidget(self.model, 1)
        lay.addWidget(self.effort)
        lay.addWidget(self.remove)
        self.set_value(value)
        self.provider.currentIndexChanged.connect(self._on_provider)
        self.model.activated.connect(self._on_model_picked)
        self.remove.clicked.connect(lambda: self.removeRequested.emit(self))

    def _rows(self, provider: str) -> list:
        """(label, id, ok) rows for `provider`: the caller's, else every
        model the CLI offers."""
        rows = self._choices.get(provider)
        if rows:
            return list(rows)
        return [(label, mid, True)
                for label, mid in reviewers.model_choices(provider)]

    def _fill(self, provider: str, model: str, effort: str) -> None:
        # no model named: the row's pick is ours, not the user's, so
        # fresher rows (set_choices) may move it off a model they grey out
        self._auto = not model
        self.model.clear()
        rows = self._rows(provider)
        for label, mid, ok in rows:
            if ok:
                self.model.addItem(label, mid)
        faint = QColor(ui_theme.Palette.TEXT_FAINT)
        off = [(label, mid) for label, mid, ok in rows if not ok]
        if off:
            self.model.insertSeparator(self.model.count())
        for label, mid in off:
            # the id stays as data: a saved pick shows as it is, greyed
            self.model.addItem(f"{label} ({providers.UNAVAILABLE_NOTE})", mid)
            item = self.model.model().item(self.model.count() - 1)
            item.setEnabled(False)
            item.setForeground(faint)
            item.setToolTip(f"The account this reviewer runs on doesn't "
                            f"include {label} in its plan.")
        if model and self.model.findData(model) < 0:
            # a model the catalog no longer lists stays as it was picked
            self.model.addItem(model, model)
        at = self.model.findData(model or reviewers.DEFAULT_MODELS[provider])
        if not model and (at < 0
                          or not self.model.model().item(at).isEnabled()):
            # a new pick starts on a model the login has, never a greyed one
            at = next((i for i in range(self.model.count())
                       if self.model.model().item(i).isEnabled()
                       and self.model.itemData(i)), 0)
        self.model.setCurrentIndex(max(at, 0))
        # the list opens as wide as its longest name, not just the box, so
        # two IDs that differ at the end stay told apart
        fm = self.model.fontMetrics()
        widest = max((fm.horizontalAdvance(self.model.itemText(i))
                      for i in range(self.model.count())), default=0)
        self.model.view().setMinimumWidth(widest + 40)
        self.effort.clear()
        for e in reviewers.EFFORTS[provider]:
            self.effort.addItem(e, e)
        at = self.effort.findData(effort or reviewers.DEFAULT_EFFORT)
        self.effort.setCurrentIndex(
            at if at >= 0 else self.effort.findData(reviewers.DEFAULT_EFFORT))

    def _on_provider(self, _index: int) -> None:
        self._fill(self.provider.currentData(), "", self.effort.currentData())
        self.changed.emit()

    def _on_model_picked(self, _index: int) -> None:
        self._auto = False

    def set_choices(self, choices) -> None:
        """Fresher model rows; a saved or hand-picked model stays, a
        start pick moves to one the login has."""
        self._choices = choices or {}
        model = "" if self._auto else (self.model.currentData() or "")
        self._fill(self.provider.currentData(), model,
                   self.effort.currentData() or "")

    def set_value(self, value: dict) -> None:
        r = (reviewers.clean([value]) or list(reviewers.DEFAULT_REVIEWERS))[0]
        self.provider.blockSignals(True)
        self.provider.setCurrentIndex(self.provider.findData(r["provider"]))
        self.provider.blockSignals(False)
        # a row added without a model (Add reviewer) starts on one the
        # login has; clean() would fill in the default, greyed or not
        named = isinstance(value, dict) and bool(value.get("model"))
        self._fill(r["provider"], r["model"] if named else "", r["effort"])

    def value(self) -> dict:
        return {"provider": self.provider.currentData(),
                "model": self.model.currentData() or "",
                "effort": self.effort.currentData() or ""}


class ReviewerListEditor(QWidget):
    """An ordered list of ReviewerRow, at least one, at most MAX, under
    CLI / Model / Effort column labels (`heads`; without them the rows sit
    under another row's, as in the New Workspace team panel)."""
    resized = Signal()      # a row came or went

    def __init__(self, value, choices=None, found=None, parent=None,
                 heads: bool = True):
        super().__init__(parent)
        self._choices = choices
        show_heads = heads
        self._found = found
        self.rows: list[ReviewerRow] = []
        self._lay = QVBoxLayout(self)
        self._lay.setContentsMargins(0, 0, 0, 0)
        self._lay.setSpacing(6)
        heads = QHBoxLayout()
        heads.setContentsMargins(0, 0, 0, 0)
        heads.setSpacing(6)
        self._head_cli = QLabel("CLI", self)
        self._head_model = QLabel("Model", self)
        self._head_effort = QLabel("Effort", self)
        self._head_pad = QWidget(self)
        for head in (self._head_cli, self._head_model, self._head_effort):
            head.setObjectName("ReviewerColumn")
            head.setIndent(2)
        for head in (self._head_cli, self._head_model, self._head_effort,
                     self._head_pad):
            head.setVisible(show_heads)
        heads.addWidget(self._head_cli)
        heads.addWidget(self._head_model, 1)
        heads.addWidget(self._head_effort)
        heads.addWidget(self._head_pad)
        self._lay.addLayout(heads)
        self._rows_lay = QVBoxLayout()
        self._rows_lay.setSpacing(6)
        self._lay.addLayout(self._rows_lay)
        add_row = QHBoxLayout()
        self.add_btn = QPushButton("+  Add reviewer", self)
        self.add_btn.setObjectName("ReviewerAdd")
        self.add_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.add_btn.clicked.connect(self._add_default)
        add_row.addWidget(self.add_btn)
        add_row.addStretch(1)
        self._lay.addLayout(add_row)
        self.set_value(value)

    def _add(self, value: dict) -> None:
        row = ReviewerRow(value, self._choices, self._found, self)
        row.removeRequested.connect(self._remove)
        row.changed.connect(self._sync)
        self.rows.append(row)
        self._rows_lay.addWidget(row)
        self._sync()

    def _add_default(self) -> None:
        # a second reviewer is most often the other company's model
        taken = {r.value()["provider"] for r in self.rows}
        other = next((p for p in reviewers.REVIEWER_PROVIDERS
                      if p not in taken), reviewers.REVIEWER_PROVIDERS[0])
        self._add({"provider": other})

    def _remove(self, row) -> None:
        if len(self.rows) <= 1 or row not in self.rows:
            return
        self.rows.remove(row)
        row.setParent(None)
        row.deleteLater()
        self._sync()

    def _sync(self) -> None:
        full = len(self.rows) >= reviewers.MAX_REVIEWERS
        self.add_btn.setEnabled(not full)
        self.add_btn.setToolTip(
            f"Up to {reviewers.MAX_REVIEWERS} reviewers" if full else
            "Another reviewer reviews the same changes, at the same time.")
        for row in self.rows:
            row.remove.setVisible(len(self.rows) > 1)
        # one width per column, so every row's boxes and the labels line up
        if not self.rows:
            return
        for row in self.rows:
            # unpolished, a combo's size hint leaves out the theme's padding
            # and its text gets cut
            row.provider.ensurePolished()
            row.effort.ensurePolished()
        cli = max(r.provider.sizeHint().width() for r in self.rows)
        effort = max(r.effort.sizeHint().width() for r in self.rows)
        remove = self.rows[0].remove.sizeHint().width()
        for row in self.rows:
            row.provider.setFixedWidth(cli)
            row.effort.setFixedWidth(effort)
        self._head_cli.setFixedWidth(cli)
        self._head_effort.setFixedWidth(effort)
        self._head_pad.setFixedWidth(remove)
        self.resized.emit()

    def set_choices(self, choices) -> None:
        self._choices = choices
        for row in self.rows:
            row.set_choices(choices)

    def set_value(self, value) -> None:
        for row in list(self.rows):
            row.setParent(None)
            row.deleteLater()
        self.rows = []
        for r in reviewers.resolve(value):
            self._add(r)

    def value(self) -> list:
        return reviewers.clean([row.value() for row in self.rows]) or []


class ReviewersDialog(QDialog):
    """`sections`: [(key, heading, value, inherited[, note[, overridden]])].
    `inherited` is the list the section falls back to (a card's workspace
    list) or None for a workspace section. `note`, optional, is one line
    under the heading. `overridden`, optional and only on a workspace
    section, says which agents run their own list instead of this one.
    `values()` gives {key: list}, with None for a card section left on the
    workspace's list.

    A section with an `inherited` list shows two choices instead of a
    heading: the workspace's list, or one of its own. `self.inherit[key]`
    is the first choice's button; checked means the workspace's.
    `choices`: {provider: [(label, model id, ok)]}, the rows each CLI's
    model picker offers (ReviewerRow)."""

    @perf_section("dialog")
    def __init__(self, title: str, intro: str, sections: list,
                 choices=None, found=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setObjectName("ReviewersDialog")
        self.setMinimumWidth(540)
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 14)
        root.setSpacing(12)
        note = QLabel(intro, self)
        note.setObjectName("ReviewersIntro")
        note.setWordWrap(True)
        root.addWidget(note)
        # the panels scroll when the screen is too short for them (four
        # reviewers in both lists on a small or scaled display), so the
        # buttons below never leave the screen
        self._body = QWidget(self)
        self._body.setObjectName("ReviewersBody")
        body = QVBoxLayout(self._body)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(12)
        self._scroll = QScrollArea(self)
        self._scroll.setObjectName("ReviewersScroll")
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setWidgetResizable(True)
        self._scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setWidget(self._body)
        root.addWidget(self._scroll, 1)
        self.editors: dict = {}
        self.inherit: dict = {}
        self.overridden: dict = {}      # key: the override line's label
        self._groups: list = []
        for section in sections:
            key, heading, value, inherited = section[:4]
            sub = section[4] if len(section) > 4 else ""
            overridden = section[5] if len(section) > 5 else ""
            panel = QFrame(self._body)
            panel.setObjectName("ReviewerSection")
            box = QVBoxLayout(panel)
            box.setContentsMargins(14, 12, 14, 12)
            box.setSpacing(4)
            editor = ReviewerListEditor(
                value if value else inherited, choices, found, panel)
            if inherited is None:
                if heading:
                    head = QLabel(heading, panel)
                    head.setObjectName("ReviewerSectionTitle")
                    box.addWidget(head)
                if sub:
                    line = QLabel(sub, panel)
                    line.setObjectName("ReviewerSectionNote")
                    line.setWordWrap(True)
                    box.addWidget(line)
                if overridden:
                    line = QLabel(overridden, panel)
                    line.setObjectName("ReviewerOverrideNote")
                    # it carries agent names, which the user types
                    line.setTextFormat(Qt.TextFormat.PlainText)
                    line.setWordWrap(True)
                    # a long model ID wraps instead of widening the dialog
                    line.setSizePolicy(QSizePolicy.Policy.Ignored,
                                       QSizePolicy.Policy.Preferred)
                    # a tooltip guesses rich text on its own: escape it
                    line.setToolTip(
                        f"<qt>{html.escape(overridden)}</qt>")
                    box.addWidget(line)
                    self.overridden[key] = line
                box.addSpacing(6)
                box.addWidget(editor)
            else:
                same = QRadioButton("Same as the workspace", panel)
                same.setObjectName("ReviewerChoice")
                same_note = QLabel(reviewers.summary(inherited), panel)
                same_note.setObjectName("ReviewerChoiceNote")
                same_note.setWordWrap(True)
                same_note.setToolTip(same_note.text())
                own = QRadioButton("Its own reviewers", panel)
                own.setObjectName("ReviewerChoice")
                own_note = QLabel(sub or "Only this agent uses them.", panel)
                own_note.setObjectName("ReviewerChoiceNote")
                own_note.setWordWrap(True)
                for wide in (same_note, own_note):
                    # a long model ID never widens the panel past the
                    # dialog, where the rows' Effort would scroll off
                    wide.setSizePolicy(QSizePolicy.Policy.Ignored,
                                       QSizePolicy.Policy.Preferred)
                group = QButtonGroup(self)
                group.addButton(same)
                group.addButton(own)
                self._groups.append(group)
                box.addWidget(same)
                box.addWidget(same_note)
                box.addSpacing(6)
                box.addWidget(own)
                box.addWidget(own_note)
                indent = QHBoxLayout()
                indent.setContentsMargins(24, 6, 0, 0)
                indent.addWidget(editor)
                box.addLayout(indent)
                (own if value else same).setChecked(True)
                same.toggled.connect(
                    lambda on, ed=editor, inh=inherited:
                    self._set_inherited(ed, on, inh))
                self._set_inherited(editor, same.isChecked(), None)
                self.inherit[key] = same
            self.editors[key] = editor
            # after the event loop, once a removed row has left its layout
            editor.resized.connect(
                lambda: QTimer.singleShot(0, self, self._fit))
            body.addWidget(panel)
        body.addStretch(1)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Cancel
            | QDialogButtonBox.StandardButton.Save, parent=self)
        self.reset_btn = buttons.addButton(
            "Reset to default", QDialogButtonBox.ButtonRole.ResetRole)
        self.reset_btn.setToolTip(
            "Back to the workspace's reviewers" if self.inherit
            else "Back to " + reviewers.summary(None)
            + (" for both" if len(self.editors) > 1 else ""))
        self.reset_btn.clicked.connect(self.reset)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addSpacing(2)
        root.addWidget(buttons)
        self._fit()

    def _screen_rect(self):
        screen = self.screen() or QApplication.primaryScreen()
        return screen.availableGeometry() if screen is not None else None

    def _room(self) -> int:
        """The tallest the scroll area may be: the screen less the intro,
        the buttons and the title bar."""
        avail = self._screen_rect()
        if avail is None:
            return 10_000
        # a layout item's hint is the larger of the widget's hint and its
        # minimum, so this is everything but the scroll area
        scroll = max(self._scroll.sizeHint().height(),
                     self._scroll.minimumHeight())
        other = max(self.layout().sizeHint().height() - scroll, 0)
        return max(avail.height() - other - 80, 120)

    def _fit(self) -> None:
        """Size the scroll area to its panels, capped by `_room`."""
        # a removed row stays in the cached hints up the chain until
        # something invalidates them, and then the body measures stale
        for lay in self._body.findChildren(QLayout):
            lay.invalidate()
        for editor in self.editors.values():
            w = editor
            while w is not None and w is not self._scroll:
                w.updateGeometry()
                w = w.parentWidget()
        self._scroll.setMinimumHeight(
            min(self._body.sizeHint().height(), self._room()))
        if self.isVisible():
            # grow or shrink with the rows, keeping the user's width
            QTimer.singleShot(0, self, self._fit_height)

    def showEvent(self, event) -> None:
        # measured again once the theme has polished every widget: before
        # that a combo's hint leaves out its padding
        self._fit()
        super().showEvent(event)

    def _fit_height(self) -> None:
        """Resize to the content, never past the screen's bottom edge."""
        avail = self._screen_rect()
        height = self.sizeHint().height()
        if avail is not None:
            height = min(height, avail.height() - 40)
        self.resize(self.width(), max(height, self.minimumHeight()))
        if avail is not None:
            over = self.frameGeometry().bottom() - avail.bottom()
            if over > 0:
                self.move(self.x(), max(avail.top(), self.y() - over))

    @staticmethod
    def _set_inherited(editor, on: bool, inherited) -> None:
        """Gray the own-list editor while the workspace's list is picked;
        `inherited` (when given) resets the rows to it, so switching back
        to its own starts from what the agent runs now."""
        editor.setEnabled(not on)
        if on and inherited is not None:
            editor.set_value(inherited)

    def set_choices(self, choices) -> None:
        """Fresher model rows (a login's plan asked meanwhile)."""
        for editor in self.editors.values():
            editor.set_choices(choices)

    def reset(self) -> None:
        for key, editor in self.editors.items():
            box = self.inherit.get(key)
            if box is not None:
                box.setChecked(True)
            else:
                editor.set_value(None)

    def values(self) -> dict:
        out = {}
        for key, editor in self.editors.items():
            box = self.inherit.get(key)
            out[key] = None if box is not None and box.isChecked() \
                else editor.value()
        return out
