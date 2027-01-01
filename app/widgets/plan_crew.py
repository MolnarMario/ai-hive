"""The Models dialog of a plan: who builds each task and who reviews it.

On top the pick for every task at once, with a button that copies it into the
rows below. Under it one box per task, each with the same dropdowns as
everywhere else: CLI, model, effort, and as many reviewers as the plan format
takes. Nothing changes until Save.

It starts on what the plan says. A model this PC lacks is greyed out with the
reason, and Save stays off while one is picked. A task that has started keeps
its models and is not listed (`tasks`).
"""

from __future__ import annotations

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QFrame, QGridLayout,
                               QHBoxLayout, QLabel, QPushButton, QScrollArea,
                               QVBoxLayout, QWidget)

from .. import collaborators, reviewers
from ..perf_sections import perf_section
from .collaborators_dialog import CollaboratorRow
from .plan_board import task_title
from .reviewers_dialog import ReviewerListEditor


def _label(text: str, name: str, parent) -> QLabel:
    out = QLabel(text, parent)
    out.setObjectName(name)
    out.setTextFormat(Qt.TextFormat.PlainText)
    return out


class CrewBox(QFrame):
    """One pick: who builds, who reviews."""

    def __init__(self, title: str, note: str, who: dict, reviewed_by: list,
                 choices: dict, parent=None):
        super().__init__(parent)
        self.setObjectName("ReviewerSection")
        self._choices = choices
        box = QVBoxLayout(self)
        box.setContentsMargins(14, 10, 14, 12)
        box.setSpacing(8)
        self.head = QHBoxLayout()
        self.head.addWidget(_label(title, "ReviewerSectionTitle", self))
        self.head.addWidget(_label(note, "ReviewerSectionNote", self))
        self.head.addStretch(1)
        box.addLayout(self.head)
        self.grid = QGridLayout()
        self.grid.setHorizontalSpacing(12)
        self.grid.setVerticalSpacing(8)
        self.grid.setColumnStretch(1, 1)
        box.addLayout(self.grid)
        top = Qt.AlignmentFlag.AlignTop
        for i, name in enumerate(("Builds it", "Reviews it")):
            key = _label(name, "ReviewerSectionNote", self)
            key.setContentsMargins(0, 6, 0, 0)
            self.grid.addWidget(key, i, 0, top)
        self.who = self.reviews = None
        self.set_value(who, reviewed_by)

    def set_value(self, who: dict, reviewed_by: list) -> None:
        for old in (self.who, self.reviews):
            if old is not None:
                self.grid.removeWidget(old)
                old.hide()
                old.deleteLater()
        self.who = CollaboratorRow(who, self, as_is=True)
        # the place stays, so the dropdowns line up with the reviewers'
        keep = self.who.remove.sizePolicy()
        keep.setRetainSizeWhenHidden(True)
        self.who.remove.setSizePolicy(keep)
        self.who.remove.hide()
        self.reviews = ReviewerListEditor(reviewed_by, self._choices,
                                          parent=self, heads=False)
        self.grid.addWidget(self.who, 0, 1)
        self.grid.addWidget(self.reviews, 1, 1)

    def value(self) -> tuple:
        return self.who.value(), self.reviews.value()

    def problem(self) -> str:
        why = self.who.problem()
        for row in self.reviews.rows:
            item = row.model.model().item(row.model.currentIndex())
            if not why and item is not None and not item.isEnabled():
                why = item.toolTip()
        return why


class CrewDialog(QDialog):
    """`tasks`: the plans.Task that may still change. `picks()` is what the
    user changed, for plans.with_crew."""

    @perf_section("dialog")
    def __init__(self, plan, tasks, first: str = "", parent=None):
        super().__init__(parent)
        self.setObjectName("ReviewersDialog")
        self.setWindowTitle("Who builds and who reviews")
        self.resize(820, 720)
        choices = {p: collaborators.model_choices(p)
                   for p in reviewers.REVIEWER_PROVIDERS}
        self.before = {t.id: (plan.profile(t.agent).reviewer(),
                              plan.reviewer_list(t.reviewers)) for t in tasks}
        box = QVBoxLayout(self)
        box.setContentsMargins(18, 16, 18, 14)
        box.setSpacing(12)
        same = (next(iter(self.before.values()))
                if all(v == next(iter(self.before.values()))
                       for v in self.before.values()) else
                (collaborators.DEFAULT_DOER, [collaborators.DEFAULT_ADVISER]))
        self.every = CrewBox("All tasks", "", *same, choices, self)
        self.all_btn = QPushButton("Set for all tasks", self.every)
        self.all_btn.setAutoDefault(False)
        self.all_btn.setToolTip("Copy this pick into every task below")
        self.all_btn.clicked.connect(lambda _on=False: self._set_all())
        self.every.head.addWidget(self.all_btn)
        box.addWidget(self.every)
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        body = QWidget(scroll)
        body.setObjectName("SyncBody")      # the theme's see-through one
        inner = QVBoxLayout(body)
        inner.setContentsMargins(0, 0, 8, 0)
        inner.setSpacing(10)
        self.boxes = {}
        for t in tasks:
            stage = plan.stage_of(t.id)
            self.boxes[t.id] = CrewBox(
                task_title(t.id), f"Stage {stage.number}",
                *self.before[t.id], choices, body)
            inner.addWidget(self.boxes[t.id])
        inner.addStretch(1)
        scroll.setWidget(body)
        box.addWidget(scroll, 1)
        self.every.setVisible(len(tasks) > 1)
        self.problem = _label("", "ReviewerOverrideNote", self)
        self.problem.setWordWrap(True)
        self.problem.hide()
        box.addWidget(self.problem)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Cancel
            | QDialogButtonBox.StandardButton.Save, parent=self)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        box.addWidget(buttons)
        if first in self.boxes:
            QTimer.singleShot(0, scroll, lambda: scroll.ensureWidgetVisible(
                self.boxes[first], 0, 40))

    def _set_all(self) -> None:
        for box in self.boxes.values():
            box.set_value(*self.every.value())

    def _save(self) -> None:
        for task_id, box in self.boxes.items():
            why = box.problem()
            if why:
                self.problem.setText(f"{task_title(task_id)}: {why}")
                self.problem.show()
                return
        self.accept()

    def picks(self) -> dict:
        return {task_id: box.value() for task_id, box in self.boxes.items()
                if box.value() != self.before[task_id]}
