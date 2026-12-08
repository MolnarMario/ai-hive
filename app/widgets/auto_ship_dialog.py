"""The Auto-ship dialog: when the integrator ships on its own
(app/auto_ship.py).

Opened from the integrator's lane chip menu. One switch turns auto-ship on;
under it, "When every lane is done" is the default, and unticking it opens
a list of the workspace's other laned agents to pick from, so the user can
let a few lanes ship while they are away and keep the rest for a look
first. The dialog only collects the choice; MainWindow hands it to the
manager.
"""

from PySide6.QtWidgets import (QCheckBox, QDialog, QDialogButtonBox, QFrame,
                               QLabel, QVBoxLayout)

from .. import auto_ship
from ..perf_sections import perf_section


class AutoShipDialog(QDialog):
    """`lanes`: (uid, name, status) for every laned agent but the
    integrator, one per lane, in card order."""

    @perf_section("dialog")
    def __init__(self, integrator: str, cfg: dict, lanes: list, parent=None):
        super().__init__(parent)
        self.setObjectName("AutoShipDialog")
        self.setWindowTitle(f"Auto-ship: {integrator}")
        cfg = auto_ship.clean(cfg)
        lay = QVBoxLayout(self)
        lay.setSpacing(8)
        intro = QLabel(
            f"{integrator} ships on its own, as if you clicked Ship finished "
            f"lanes, once the lanes below are marked done. After the last "
            f"\"Task done\" it waits {int(auto_ship.SETTLE_S)} seconds and "
            f"reads the lanes again before it asks. It waits while "
            f"{integrator} is working or has text in its input box.", self)
        intro.setWordWrap(True)
        intro.setObjectName("AutoShipIntro")
        lay.addWidget(intro)

        self.on = QCheckBox("Ship automatically", self)
        self.on.setChecked(cfg["on"])
        lay.addWidget(self.on)

        # indented under the switch: what it waits for
        scope = QFrame(self)
        scope.setObjectName("AutoShipScope")
        scope_lay = QVBoxLayout(scope)
        scope_lay.setContentsMargins(20, 0, 0, 0)
        scope_lay.setSpacing(6)
        lay.addWidget(scope)
        self.every = QCheckBox("When every lane is done", scope)
        self.every.setToolTip(
            "Ships every finished lane once all lanes with work in them are "
            "done. A lane with no commits, nothing uncommitted and an idle "
            "agent has no task to wait for and is left out. Stays on after "
            "each ship.")
        self.every.setChecked(cfg["all"])
        scope_lay.addWidget(self.every)

        self.pick_label = QLabel("Or only these lanes, once each is done. A "
                                 "lane leaves the list once it ships:", scope)
        self.pick_label.setWordWrap(True)
        scope_lay.addWidget(self.pick_label)
        box = QFrame(scope)
        box.setObjectName("AutoShipLanes")
        box_lay = QVBoxLayout(box)
        box_lay.setContentsMargins(20, 0, 0, 0)
        box_lay.setSpacing(4)
        self.picks: dict = {}
        picked = set(cfg["uids"])
        for uid, name, status in lanes:
            cb = QCheckBox(f"{name}  ({status})" if status else name, box)
            cb.setChecked(uid in picked)
            cb.toggled.connect(self._sync)
            box_lay.addWidget(cb)
            self.picks[uid] = cb
        if not lanes:
            none = QLabel("No other agent has a lane yet.", box)
            none.setEnabled(False)
            box_lay.addWidget(none)
        scope_lay.addWidget(box)

        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel, parent=self)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        lay.addWidget(self.buttons)
        self.on.toggled.connect(self._sync)
        self.every.toggled.connect(self._sync)
        self._sync()

    def _sync(self, *_a) -> None:
        on = self.on.isChecked()
        self.every.setEnabled(on)
        listed = on and not self.every.isChecked()
        self.pick_label.setEnabled(listed)
        for cb in self.picks.values():
            cb.setEnabled(listed)
        ok = self.buttons.button(QDialogButtonBox.StandardButton.Ok)
        empty = listed and not any(cb.isChecked()
                                   for cb in self.picks.values())
        ok.setEnabled(not empty)
        ok.setToolTip("Pick at least one lane, or tick When every lane is "
                      "done." if empty else "")

    def values(self) -> dict:
        return {"on": self.on.isChecked(),
                "all": self.every.isChecked(),
                "uids": [u for u, cb in self.picks.items() if cb.isChecked()]}
