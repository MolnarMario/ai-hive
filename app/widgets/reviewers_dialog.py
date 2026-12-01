"""The Reviewers dialog: who reviews a workspace's lanes and its integrator,
or one card's own work (app/reviewers.py).

One dialog for both. The workspace's opens from its header's Reviewers
button (and from the New Workspace dialog, before there is a workspace)
with two lists, implementers and integrator. A card's opens from its ⚖
tray button or its lane chip's menu with one list, and a box that keeps
the workspace's list for its role. A row is one reviewer: the CLI, the
model and the effort. Rows can be added up to reviewers.MAX_REVIEWERS, and
the last one can't be removed: a lane always has a reviewer.

The dialog only collects the choice; MainWindow hands it to the manager,
which rewrites the reviewers files running agents read at their next
review, so nothing restarts.
"""

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog,
                               QDialogButtonBox, QHBoxLayout, QLabel,
                               QPushButton, QToolButton, QVBoxLayout, QWidget)

from .. import reviewers


class ReviewerRow(QWidget):
    """One reviewer: CLI, model, effort, and a remove button."""
    removeRequested = Signal(object)    # self

    def __init__(self, value: dict, codex_catalog=None, found=None,
                 parent=None):
        super().__init__(parent)
        self._codex_catalog = codex_catalog
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.provider = QComboBox(self)
        found = found or {}
        for key in reviewers.REVIEWER_PROVIDERS:
            name = reviewers.PROVIDER_LABELS[key]
            if found and not found.get(key, True):
                name += " (not found)"
            self.provider.addItem(name, key)
        self.model = QComboBox(self)
        self.model.setMinimumContentsLength(14)
        self.effort = QComboBox(self)
        self.remove = QToolButton(self)
        self.remove.setText("✕")
        self.remove.setObjectName("ReviewerRemove")
        self.remove.setToolTip("Remove this reviewer")
        self.remove.setCursor(Qt.CursorShape.PointingHandCursor)
        lay.addWidget(self.provider)
        lay.addWidget(self.model, 1)
        lay.addWidget(self.effort)
        lay.addWidget(self.remove)
        self.set_value(value)
        self.provider.currentIndexChanged.connect(self._on_provider)
        self.remove.clicked.connect(lambda: self.removeRequested.emit(self))

    def _fill(self, provider: str, model: str, effort: str) -> None:
        self.model.clear()
        choices = reviewers.model_choices(provider, self._codex_catalog)
        for label, mid in choices:
            self.model.addItem(label, mid)
        if model and self.model.findData(model) < 0:
            # a model the catalog no longer lists stays as it was picked
            self.model.addItem(model, model)
        at = self.model.findData(model or reviewers.DEFAULT_MODELS[provider])
        self.model.setCurrentIndex(max(at, 0))
        self.effort.clear()
        for e in reviewers.EFFORTS[provider]:
            self.effort.addItem(e, e)
        at = self.effort.findData(effort or reviewers.DEFAULT_EFFORT)
        self.effort.setCurrentIndex(
            at if at >= 0 else self.effort.findData(reviewers.DEFAULT_EFFORT))

    def _on_provider(self, _index: int) -> None:
        self._fill(self.provider.currentData(), "", self.effort.currentData())

    def set_value(self, value: dict) -> None:
        r = (reviewers.clean([value]) or list(reviewers.DEFAULT_REVIEWERS))[0]
        self.provider.blockSignals(True)
        self.provider.setCurrentIndex(self.provider.findData(r["provider"]))
        self.provider.blockSignals(False)
        self._fill(r["provider"], r["model"], r["effort"])

    def value(self) -> dict:
        return {"provider": self.provider.currentData(),
                "model": self.model.currentData() or "",
                "effort": self.effort.currentData() or ""}


class ReviewerListEditor(QWidget):
    """An ordered list of ReviewerRow, at least one, at most MAX."""

    def __init__(self, value, codex_catalog=None, found=None, parent=None):
        super().__init__(parent)
        self._codex_catalog = codex_catalog
        self._found = found
        self.rows: list[ReviewerRow] = []
        self._lay = QVBoxLayout(self)
        self._lay.setContentsMargins(0, 0, 0, 0)
        self._rows_lay = QVBoxLayout()
        self._lay.addLayout(self._rows_lay)
        add_row = QHBoxLayout()
        self.add_btn = QPushButton("Add reviewer", self)
        self.add_btn.setObjectName("ReviewerAdd")
        self.add_btn.setToolTip("Each reviewer reviews the same changes, all "
                                "at once.")
        self.add_btn.clicked.connect(self._add_default)
        add_row.addWidget(self.add_btn)
        add_row.addStretch(1)
        self._lay.addLayout(add_row)
        self.set_value(value)

    def _add(self, value: dict) -> None:
        row = ReviewerRow(value, self._codex_catalog, self._found, self)
        row.removeRequested.connect(self._remove)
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
        self.add_btn.setEnabled(len(self.rows) < reviewers.MAX_REVIEWERS)
        for row in self.rows:
            row.remove.setEnabled(len(self.rows) > 1)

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
    """`sections`: [(key, heading, value, inherited)]. `inherited` is the
    list the section falls back to (a card's workspace list) or None for a
    workspace section. `values()` gives {key: list}, with None for a card
    section left on the workspace's list."""

    def __init__(self, title: str, intro: str, sections: list,
                 codex_catalog=None, found=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setObjectName("ReviewersDialog")
        self.setMinimumWidth(520)
        root = QVBoxLayout(self)
        note = QLabel(intro, self)
        note.setWordWrap(True)
        root.addWidget(note)
        self.editors: dict = {}
        self.inherit: dict = {}
        for key, heading, value, inherited in sections:
            head = QLabel(f"<b>{heading}</b>", self)
            root.addWidget(head)
            editor = ReviewerListEditor(
                value if value else inherited, codex_catalog, found, self)
            if inherited is not None:
                box = QCheckBox(f"Use the workspace's: "
                                f"{reviewers.summary(inherited)}", self)
                box.setChecked(not value)
                editor.setEnabled(not value)
                box.toggled.connect(
                    lambda on, ed=editor, inh=inherited: (
                        ed.setEnabled(not on),
                        ed.set_value(inh) if on else None))
                root.addWidget(box)
                self.inherit[key] = box
                editor.setEnabled(not box.isChecked())
            self.editors[key] = editor
            root.addWidget(editor)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Cancel
            | QDialogButtonBox.StandardButton.Save, parent=self)
        self.reset_btn = buttons.addButton(
            "Reset to default", QDialogButtonBox.ButtonRole.ResetRole)
        self.reset_btn.setToolTip(
            "Back to " + reviewers.summary(None) + (
                " (or the workspace's reviewers, for a card)"
                if self.inherit else ""))
        self.reset_btn.clicked.connect(self.reset)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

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
