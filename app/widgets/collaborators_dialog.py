"""The Collaborators dialog: which models advise the Planner on a draft
(app/collaborators.py). Looks like the Reviewers dialog and shares nothing
with it but the look: this list holds every AI CLI, allows a CLI's own
default, and never touches who reviews code.

A row is one model: the CLI, the model and the effort. A CLI whose efforts
are part of its model names (Gemini) shows "Built into model" there. Models
the login lacks, and CLIs that are not installed, are listed greyed out with
the reason. Two rows that ask for the same model at the same effort can't be
saved.

The list is the workspace's. Opened for one plan it can be kept to that plan
alone (`for_plan`), which leaves the workspace's as it is.

`value()` is the rows, `only_this_plan()` where they go. Nothing is sent by
saving: the Planner asks them once the user confirmed a draft.
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog,
                               QDialogButtonBox, QFrame,
                               QHBoxLayout, QLabel, QPushButton, QToolButton,
                               QVBoxLayout, QWidget)

from .. import accounts, collaborators, providers, ui_theme
from ..perf_sections import perf_section
from .reviewers_dialog import _WheelToScroll

BUILT_IN = "Built into model"


def footer_text(n: int) -> str:
    return (f"{n} {'model' if n == 1 else 'models'} · They check a draft "
            "once you confirmed it, and again only what changed"
            ) if n else "No model picked yet"


def receivers(rows) -> str:
    """Whose servers get the draft, and on which login."""
    seen = dict.fromkeys(r["provider"] for r in rows)
    out = []
    for provider in seen:
        name = collaborators.cli(provider)
        known = len(accounts.load().accounts(provider)) > 1
        out.append(f"{name} (account {collaborators.login(provider).label})"
                   if known else name)
    return ", ".join(out)


def _grey(box: QComboBox, index: int, why: str) -> None:
    item = box.model().item(index)
    item.setEnabled(False)
    item.setForeground(QColor(ui_theme.Palette.TEXT_FAINT))
    item.setToolTip(why)


class CollaboratorRow(QWidget):
    """One model. `changed` when anything about it did."""
    changed = Signal()
    removeRequested = Signal(object)

    def __init__(self, value: dict, parent=None, as_is: bool = False):
        """`as_is`: a model or effort that `value` leaves to the CLI stays
        that, and is offered, where the catalog has no such entry."""
        super().__init__(parent)
        self.provider, self.model, self.effort = (
            QComboBox(self), QComboBox(self), QComboBox(self))
        for box, name in ((self.provider, "Provider"), (self.model, "Model"),
                          (self.effort, "Effort")):
            box.setAccessibleName(name)
            box.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.provider.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.effort.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.model.setMinimumContentsLength(16)
        self._wheel = _WheelToScroll(self)
        for box in (self.provider, self.model, self.effort):
            box.installEventFilter(self._wheel)
        self.remove = QToolButton(self)
        self.remove.setText("✕")
        self.remove.setObjectName("ReviewerRemove")
        self.remove.setToolTip("Remove this collaborator")
        self.remove.setAccessibleName("Remove this collaborator")
        self.remove.setCursor(Qt.CursorShape.PointingHandCursor)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        row.addWidget(self.provider)
        row.addWidget(self.model, 1)
        row.addWidget(self.effort)
        row.addWidget(self.remove)
        for key in collaborators.PROVIDERS:
            why = collaborators.cant_run(key)
            self.provider.addItem(
                collaborators.cli(key) + (" (not installed)" if why else ""),
                key)
            if why:
                _grey(self.provider, self.provider.count() - 1, why)
        self.provider.setCurrentIndex(
            self.provider.findData(value["provider"]))
        self._fill_models(value["model"])
        if as_is and not value["model"] and self.model.findData("") < 0:
            self.model.blockSignals(True)
            self.model.insertItem(0, "CLI default", "")
            self.model.setCurrentIndex(0)
            self.model.blockSignals(False)
        self._fill_efforts(value["effort"])
        self.provider.currentIndexChanged.connect(self._on_provider)
        self.model.currentIndexChanged.connect(self._on_model)
        self.effort.currentIndexChanged.connect(
            lambda _i: self.changed.emit())
        self.remove.clicked.connect(lambda: self.removeRequested.emit(self))

    def _fill_models(self, model: str) -> None:
        provider = self.provider.currentData()
        box = self.model
        box.blockSignals(True)
        box.clear()
        rows = collaborators.model_choices(provider)
        for name, value, ok in rows:
            if ok:
                box.addItem(name, value)
        for name, value, ok in rows:
            if not ok:
                box.addItem(f"{name} ({providers.UNAVAILABLE_NOTE})", value)
                _grey(box, box.count() - 1, "The account this runs on "
                      f"doesn't include {name} in its plan.")
        if model and box.findData(model) < 0:
            # a pick the catalog dropped stays as it is: nothing replaces it
            # but the user
            box.addItem(model, model)
        box.setCurrentIndex(max(box.findData(model), 0))
        box.blockSignals(False)

    def _fill_efforts(self, effort: str) -> None:
        provider = self.provider.currentData()
        box = self.effort
        box.blockSignals(True)
        box.clear()
        built_in = collaborators.effort_in_model(provider)
        if built_in:
            box.addItem(BUILT_IN, "")
        else:
            for e in collaborators.efforts(provider,
                                           self.model.currentData() or ""):
                box.addItem(e.capitalize() if e else "Default", e)
            if effort and box.findData(effort) < 0:
                box.addItem(effort, effort)
                _grey(box, box.count() - 1,
                      "This model doesn't take that effort.")
        box.setEnabled(not built_in)
        box.setCurrentIndex(max(box.findData(effort), 0))
        box.blockSignals(False)

    def _on_provider(self, _index: int) -> None:
        self._fill_models("")
        self._fill_efforts("")
        self.changed.emit()

    def _on_model(self, _index: int) -> None:
        keep = self.effort.currentData() or ""
        takes = collaborators.efforts(self.provider.currentData(),
                                      self.model.currentData() or "")
        self._fill_efforts(keep if keep in takes else "")
        self.changed.emit()

    def value(self) -> dict:
        return {"provider": self.provider.currentData(),
                "model": self.model.currentData() or "",
                "effort": self.effort.currentData() or ""}

    def problem(self) -> str:
        """Why this row can't run as it is, "" when it can."""
        for box in (self.provider, self.model, self.effort):
            item = box.model().item(box.currentIndex())
            if item is not None and not item.isEnabled():
                return item.toolTip()
        return ""


class CollaboratorsDialog(QDialog):

    @perf_section("dialog")
    def __init__(self, title: str, rows: list, parent=None,
                 for_plan: bool = False, own: bool = False):
        super().__init__(parent)
        self.setObjectName("ReviewersDialog")
        self.setWindowTitle(title)
        self.setMinimumWidth(600)
        box = QVBoxLayout(self)
        box.setContentsMargins(18, 16, 18, 14)
        box.setSpacing(12)
        intro = self._label(
            "Once you confirm a draft in the Planner's chat, these models "
            "check it, each on its own, and again only what changed. They can't change files or approve anything, and they are "
            "not code reviewers. One is enough, even the Planner's own "
            "model: it answers in a fresh conversation.", "ReviewersIntro")
        box.addWidget(intro)
        panel = QFrame(self)
        panel.setObjectName("ReviewerSection")
        inner = QVBoxLayout(panel)
        inner.setContentsMargins(14, 12, 14, 12)
        inner.setSpacing(6)
        self._rows_box = QVBoxLayout()
        self._rows_box.setSpacing(6)
        inner.addLayout(self._rows_box)
        add = QHBoxLayout()
        self.add_btn = QPushButton("+  Add collaborator", panel)
        self.add_btn.setObjectName("ReviewerAdd")
        self.add_btn.setAutoDefault(False)
        self.add_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.add_btn.clicked.connect(lambda _on=False: self._add_new())
        add.addWidget(self.add_btn)
        add.addStretch(1)
        inner.addLayout(add)
        box.addWidget(panel)
        self.only = QCheckBox("Only for this plan", self)
        self.only.setToolTip("Leaves the workspace's list as it is")
        self.only.setChecked(own)
        self.only.setVisible(for_plan)
        box.addWidget(self.only)
        self.footer = self._label("", "ReviewerSectionNote")
        box.addWidget(self.footer)
        self.problem = self._label("", "ReviewerOverrideNote")
        box.addWidget(self.problem)
        box.addStretch(1)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Cancel
            | QDialogButtonBox.StandardButton.Save, parent=self)
        self.save_btn = buttons.button(QDialogButtonBox.StandardButton.Save)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        box.addWidget(buttons)
        self.rows: list = []
        for r in rows:
            self._add(r)
        if not rows:
            self._add_new()
        self._sync()

    def _label(self, text: str, name: str) -> QLabel:
        out = QLabel(text, self)
        out.setObjectName(name)
        out.setTextFormat(Qt.TextFormat.PlainText)
        out.setWordWrap(True)
        return out

    def _add(self, value: dict) -> None:
        row = CollaboratorRow(value, self)
        row.changed.connect(self._sync)
        row.removeRequested.connect(self._remove)
        self.rows.append(row)
        self._rows_box.addWidget(row)

    def _add_new(self) -> None:
        # most useful is a CLI that is not in the list yet
        used = {r.value()["provider"] for r in self.rows}
        there = [p for p in collaborators.PROVIDERS
                 if not collaborators.cant_run(p)]
        pick = next((p for p in there if p not in used),
                    (there or list(collaborators.PROVIDERS))[0])
        self._add({"provider": pick, "model": "", "effort": ""})
        self._sync()

    def _remove(self, row) -> None:
        self.rows.remove(row)
        row.setParent(None)
        row.deleteLater()
        self._sync()

    def _sync(self) -> None:
        rows = [r.value() for r in self.rows]
        for name in ("provider", "effort"):
            boxes = [getattr(r, name) for r in self.rows]
            for b in boxes:
                b.ensurePolished()
            wide = max((b.sizeHint().width() for b in boxes), default=0)
            for b in boxes:
                b.setFixedWidth(wide)
        for r in self.rows:
            r.setMinimumHeight(r.sizeHint().height())
        full = len(rows) >= collaborators.MAX_COLLABORATORS
        self.add_btn.setEnabled(not full)
        self.add_btn.setToolTip(
            f"Up to {collaborators.MAX_COLLABORATORS} models" if full else
            "Another model reads the same draft, at the same time")
        twice = next((r for i, r in enumerate(rows) if r in rows[:i]), None)
        why = next((p for p in (r.problem() for r in self.rows) if p), "")
        if twice is not None:
            why = (f"{collaborators.label(twice)} is listed twice. Change or "
                   "remove one.")
        elif not rows:
            why = "Add at least one model."
        self.problem.setText(why)
        self.problem.setVisible(bool(why))
        self.save_btn.setEnabled(not why)
        text = footer_text(len(rows))
        if rows:
            text += f"\nThe draft goes to: {receivers(rows)}"
        self.footer.setText(text)
        self._fit()

    def _fit(self) -> None:
        """Tall enough for the wrapped texts at this width, which a dialog's
        size hint does not count."""
        self.layout().activate()
        self.setMinimumHeight(self.layout().totalHeightForWidth(
            max(self.width(), self.minimumWidth())))

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._fit()

    def value(self) -> list:
        return collaborators.clean([r.value() for r in self.rows])

    def only_this_plan(self) -> bool:
        return self.only.isVisibleTo(self) and self.only.isChecked()
