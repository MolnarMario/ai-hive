"""The Auto-ship dialog: when the integrator ships on its own
(app/auto_ship.py).

Opened from the integrator's lane chip menu. One switch turns auto-ship on;
under it are its three ways: once every lane is done, just the lanes picked
from a list, or groups of lanes in an approved order (ship_stages_panel.py).
For the first two the dialog only collects the choice, and MainWindow hands
it to the manager. Stages are approved, paused and ended here, through
staged_ships.StagedShips.

Under them is what the PC does once it is merged (after_ship.py), for any of
the three. A way this PC can't do is greyed out.
"""

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QButtonGroup, QCheckBox, QComboBox, QDialog,
                               QDialogButtonBox, QFrame, QHBoxLayout, QLabel,
                               QRadioButton, QScrollArea, QVBoxLayout)

from .. import auto_ship, power_actions, ui_theme
from ..perf_sections import perf_section
from .ship_stages_panel import END_NOTE, ShipStagesPanel

STAGES_SIZE = (780, 760)
# left around it on a small screen, for the window's frame and title bar
FRAME_PX, TITLE_PX = 10, 40


class AutoShipDialog(QDialog):
    """`lanes`: (uid, name, status) for every laned agent but the
    integrator, one per lane, in card order. `desk`: the window's
    StagedShips, for `ws_id`. `then`: what the PC does after, as set now
    (power_actions.ACTIONS)."""

    @perf_section("dialog")
    def __init__(self, integrator: str, cfg: dict, lanes: list, parent=None,
                 desk=None, ws_id: str = "", then: str = ""):
        super().__init__(parent)
        self.setObjectName("AutoShipDialog")
        self.setWindowTitle(f"Auto-ship: {integrator}")
        # a caller that opens it on picked lanes wants those
        preset = cfg.get("on") is True
        cfg = auto_ship.clean(cfg)
        self._live = desk is not None and auto_ship.stages(cfg) is not None
        self._approved = False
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
        self.on.setChecked(cfg["on"] or preset or self._live)
        lay.addWidget(self.on)

        # indented under the switch: what it waits for
        scope = QFrame(self)
        scope.setObjectName("AutoShipScope")
        scope_lay = QVBoxLayout(scope)
        scope_lay.setContentsMargins(20, 0, 0, 0)
        scope_lay.setSpacing(6)
        lay.addWidget(scope, 1)
        self._ways = QButtonGroup(self)
        self.every = QRadioButton("When every lane is done", scope)
        self.every.setToolTip(
            "Ships every finished lane once all lanes with work in them are "
            "done. A lane with no commits, nothing uncommitted and an idle "
            "agent has no task to wait for and is left out. Stays on after "
            "each ship.")
        self.picked = QRadioButton("Only selected lanes", scope)
        self.picked.setToolTip("Ships just these lanes, once each is done. A "
                               "lane leaves the list once it ships.")
        self.staged = QRadioButton("Ship in stages", scope)
        self.staged.setToolTip(
            "Groups of lanes in an order you approve once. Each group ships "
            "as one pull request, after the group before it is merged.")
        for way in (self.every, self.picked, self.staged):
            self._ways.addButton(way)
            scope_lay.addWidget(way)
        self.staged.setVisible(desk is not None)

        self.box = QFrame(scope)
        self.box.setObjectName("AutoShipLanes")
        box_lay = QVBoxLayout(self.box)
        box_lay.setContentsMargins(20, 0, 0, 0)
        box_lay.setSpacing(4)
        self.picks: dict = {}
        picked = set(cfg["uids"])
        for uid, name, status in lanes:
            cb = QCheckBox(f"{name}  ({status})" if status else name, self.box)
            cb.setChecked(uid in picked)
            cb.toggled.connect(self._sync)
            box_lay.addWidget(cb)
            self.picks[uid] = cb
        if not lanes:
            none = QLabel("No other agent has a lane yet.", self.box)
            none.setEnabled(False)
            box_lay.addWidget(none)
        # under its own way, above the stages
        scope_lay.insertWidget(scope_lay.indexOf(self.staged), self.box)
        self.panel = None
        if desk is not None:
            self.panel = ShipStagesPanel(desk, ws_id, scope)
            self.panel.changed.connect(self._sync)
            # it scrolls, so the buttons stay on a laptop's screen
            self.scroll = QScrollArea(scope)
            self.scroll.setObjectName("ShipStagesScroll")
            self.panel.setObjectName("ShipStagesBody")
            self.scroll.setWidgetResizable(True)
            self.scroll.setFrameShape(QFrame.Shape.NoFrame)
            self.scroll.setHorizontalScrollBarPolicy(
                Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self.scroll.setWidget(self.panel)
            scope_lay.addWidget(self.scroll, 1)
        self.ends = QLabel(f"This ends the stages. {END_NOTE}", self)
        self.ends.setObjectName("EventProblem")
        self.ends.setWordWrap(True)
        lay.addWidget(self.ends)

        row = QHBoxLayout()
        row.setContentsMargins(20, 0, 0, 0)
        self.then_label = QLabel("After everything is merged:", self)
        row.addWidget(self.then_label)
        self.then = QComboBox(self)
        self.then.setToolTip(
            "What this PC does once the work is merged and no agent is "
            "working any more. A 60 second countdown comes first, and you "
            "can cancel it. It happens once. Closing AI Hive forgets it.")
        self.then.addItem("Do nothing", "")
        for key, name, _verb in power_actions.ACTIONS:
            self.then.addItem(name, key)
            why = power_actions.unavailable(key)
            if why:
                item = self.then.model().item(self.then.count() - 1)
                item.setEnabled(False)
                item.setForeground(QColor(ui_theme.Palette.TEXT_FAINT))
                item.setToolTip(why)
            elif key == then:
                self.then.setCurrentIndex(self.then.count() - 1)
        self.then_label.setBuddy(self.then)
        row.addWidget(self.then)
        row.addStretch(1)
        lay.addLayout(row)
        self._then_was = self.then.currentData()
        # the last picked lanes are on their way: Auto-ship is off already,
        # and this still waits for the merge
        self._then_waits = bool(self._then_was) and not self.on.isChecked()

        unreadable = desk is not None and desk.unreadable(ws_id)
        (self.staged if self._live or unreadable
         else self.every if cfg["all"] else self.picked).setChecked(True)
        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel, parent=self)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        lay.addWidget(self.buttons)
        self.on.toggled.connect(self._sync)
        self._ways.buttonToggled.connect(self._sync)
        self.then.currentIndexChanged.connect(self._sync)
        self._sync()
        if self.staged.isChecked():
            self._grow()

    def _grow(self) -> None:
        """Room for the stages, inside the screen."""
        room = self.screen().availableGeometry().adjusted(
            FRAME_PX, TITLE_PX, -FRAME_PX, -FRAME_PX)
        self.resize(self.size().expandedTo(QSize(*STAGES_SIZE))
                    .boundedTo(room.size()))
        if self.isVisible():
            at = self.geometry()
            at.moveRight(min(at.right(), room.right()))
            at.moveBottom(min(at.bottom(), room.bottom()))
            at.moveLeft(max(at.left(), room.left()))
            at.moveTop(max(at.top(), room.top()))
            self.move(at.topLeft() - self.geometry().topLeft() + self.pos())

    def _in_stages(self) -> bool:
        return (self.panel is not None and self.on.isChecked()
                and self.staged.isChecked())

    def _only_then(self) -> bool:
        """Stages that are on stay as they are, and only what the PC does
        after them was changed."""
        return (self._in_stages() and not self.panel.editing()
                and self.then.currentData() != self._then_was)

    def _sync(self, *_a) -> None:
        on, stages = self.on.isChecked(), self._in_stages()
        for w in (self.then_label, self.then):
            w.setEnabled(on or self._then_waits)
        for way in (self.every, self.picked, self.staged):
            way.setEnabled(on)
        listed = on and self.picked.isChecked()
        self.box.setVisible(self.picked.isChecked())
        for cb in self.picks.values():
            cb.setEnabled(listed)
        if self.panel is not None:
            shown = self.staged.isChecked()
            grow = shown and self.scroll.isHidden()
            self.panel.setVisible(shown)
            self.scroll.setVisible(shown)
            self.panel.setEnabled(on)
            if grow:
                self._grow()
            self._live = self.panel.state is not None
        self.ends.setVisible(self._live and not stages)
        ok = self.buttons.button(QDialogButtonBox.StandardButton.Ok)
        only_then = self._only_then()
        # stages that are on have nothing to confirm: only an edit has
        ok.setVisible(not stages or only_then or self.panel.editing())
        ok.setText("Approve stages" if stages and not only_then else "OK")
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(
            "Close" if stages and not only_then
            and not self.panel.editing() else "Cancel")
        if stages and not only_then:
            ok.setEnabled(self.panel.can_approve())
            ok.setToolTip(self.panel.checked.problem)
            return
        empty = listed and not any(cb.isChecked()
                                   for cb in self.picks.values())
        ok.setEnabled(not empty)
        ok.setToolTip("Pick at least one lane, or pick another way."
                      if empty else "")

    def accept(self) -> None:
        if self._only_then():
            self._approved = True
        elif self._in_stages():
            if not self.panel.can_approve() or self.panel.approve():
                return
            self._approved = True
        super().accept()

    def values(self) -> dict:
        then = self.then.currentData() if self.then.isEnabled() else ""
        if self._approved:
            return {"stages": True, "then": then}
        return {"then": then, "on": self.on.isChecked(),
                "all": not self.picked.isChecked(),
                "uids": [u for u, cb in self.picks.items() if cb.isChecked()]}
