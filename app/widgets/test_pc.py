"""The user's test PC in the window: its switch with its setup, and the Tests
dialog behind each workspace's header button (app/remote_tests.py runs them).

ONE SWITCH, SHOWN TWICE: in Options and in the Tests dialog. Either one goes
through `TestPc.toggle` and both show what came of it, at once and for every
workspace. The rest of the dialog, where this workspace tests and what the
test PC runs for it, is only kept on Save.

OFF UNTIL THE USER SETS IT UP. The switch starts off. Turning it on
the first time opens the setup, and it goes on only once that PC answered and
has Git. From then on the setup stays saved: switching it off and on again
asks nothing, and only Forget removes it. Off, a workspace that picked the
test PC tests on this PC and keeps its pick (WorkspaceManager.tests_place).

ONLY THE USER'S CLICKS, here, set a test PC up, switch it, pick it for a
workspace or change a command. The switch alone sends nothing anywhere: a
workspace uses the test PC after the user picked it there and typed what it
runs. A PC's key is trusted only after the user's yes to its fingerprint, a
changed one again.

Everything that talks to the other PC runs on a worker thread (`_work`).
"""

from __future__ import annotations

import html
import threading

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (QApplication, QButtonGroup, QCheckBox, QDialog,
                               QDialogButtonBox, QFormLayout, QFrame,
                               QHBoxLayout, QLabel, QLayout, QLineEdit,
                               QMessageBox, QPushButton, QRadioButton,
                               QScrollArea, QSpinBox, QVBoxLayout, QWidget)

from .. import github_tests, lanes, remote_tests, test_pc_setup
from ..perf_sections import perf_section
from .ornaments import ToggleSwitch
from .reviewers_dialog import _WheelToScroll

GB = 1024 ** 3


class _Job(QObject):
    done = Signal(object, object)       # result, error text


def _work(parent, job, then) -> None:
    """Run `job()` on a thread, then `then(result, error)` here. Nothing is
    called once `parent` is gone."""
    carrier = _Job(parent)

    def finish(result, error):
        carrier.deleteLater()
        then(result, error)
    carrier.done.connect(finish, Qt.ConnectionType.QueuedConnection)

    def run():
        result, error = None, ""
        try:
            result = job()
        except (remote_tests.CantRun, test_pc_setup.SetupError) as e:
            error = str(e)
        except Exception as e:          # said, never swallowed
            error = f"{type(e).__name__}: {e}"
        try:
            carrier.done.emit(result, error)
        except RuntimeError:
            pass                        # the dialog was closed meanwhile
    threading.Thread(target=run, daemon=True).start()


def _note(text: str, parent) -> QLabel:
    label = QLabel(text, parent)
    label.setWordWrap(True)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setTextInteractionFlags(
        Qt.TextInteractionFlag.TextSelectableByMouse)
    return label


def _number(low: int, high: int, value: int, parent) -> QSpinBox:
    """A number to type, as the theme draws it: it has no arrows."""
    box = QSpinBox(parent)
    box.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
    box.setRange(low, high)
    box.setValue(value)
    box.setMaximumWidth(130)
    return box


class TestPcDialog(QDialog):
    """Set the test PC up, connect it again, or forget it. What it holds is
    saved by `TestPc` the moment the other PC answered."""

    connected = Signal(dict)        # remote_tests.clean_pc, switched on
    forgotten = Signal()
    slotsChanged = Signal(int)

    INTRO = (
        "AI Hive can run your projects' tests on another Windows PC of yours, "
        "over SSH, so they don't slow this one down. It needs only Git and "
        "what your tests need there, and AI Hive is not installed on it. You "
        "set it up once and it stays saved.")
    RISK = (
        "The tests run whatever your agents wrote, as the Windows user above. "
        "A normal user made for this limits what they can reach. An "
        "administrator's tests can reach everything on that PC. Agents run as "
        "you on this PC, so they could use AI Hive's key themselves.")
    AWAY = (
        "Away from home, put both PCs in a private VPN such as Tailscale and "
        "use that PC's VPN name or address. Never open SSH to the internet.")
    # said once connected (the Tests dialog has its own)
    next_step = "Now pick it for a workspace: Tests, in its header."

    @perf_section("dialog")
    def __init__(self, pc: dict, files: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Test PC")
        self.setObjectName("TestPcDialog")
        self.setMinimumWidth(560)
        self._files = files
        self._saved = dict(pc)
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 14)
        root.setSpacing(10)
        root.addWidget(_note(self.INTRO, self))
        form = QFormLayout()
        self.host = QLineEdit(pc.get("host", ""), self)
        self.host.setPlaceholderText("DESKTOP-ABC or 192.168.1.20")
        self.user = QLineEdit(pc.get("user", ""), self)
        self.user.setPlaceholderText(
            "your own there, or a new name for a user made for this")
        self.port = _number(1, 65535, pc.get("port", 22), self)
        form.addRow("PC name or address", self.host)
        form.addRow("Windows user name", self.user)
        form.addRow("Port", self.port)
        root.addLayout(form)
        root.addWidget(_note(self.RISK, self))
        root.addWidget(_note(
            "1. Copy the setup script, read it, and paste it there into "
            "PowerShell opened as administrator. It asks before the bigger "
            "changes, and prints that PC's name and key.", self))
        self.copy_btn = QPushButton("Copy setup script", self)
        self.copy_btn.clicked.connect(self._copy_script)
        root.addWidget(self.copy_btn, 0, Qt.AlignmentFlag.AlignLeft)
        root.addWidget(_note("2. Then connect. " + self.AWAY, self))
        self.connect_btn = QPushButton("Connect", self)
        self.connect_btn.clicked.connect(self._connect)
        root.addWidget(self.connect_btn, 0, Qt.AlignmentFlag.AlignLeft)
        self.status = _note("", self)
        self.status.setObjectName("TestPcStatus")
        root.addWidget(self.status)
        row = QHBoxLayout()
        row.addWidget(QLabel(
            f"Tests at once (1 to {remote_tests.MAX_SLOTS})", self))
        self.slots = _number(1, remote_tests.MAX_SLOTS,
                             pc.get("slots", remote_tests.DEFAULT_SLOTS),
                             self)
        self.slots.setToolTip("How many runs that PC takes at the same time, "
                              "over all projects. More of them wait.")
        self.slots.valueChanged.connect(self.slotsChanged)
        row.addWidget(self.slots)
        row.addStretch(1)
        root.addLayout(row)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close,
                                   parent=self)
        self.forget_btn = buttons.addButton(
            "Forget this PC...", QDialogButtonBox.ButtonRole.ResetRole)
        self.forget_btn.setEnabled(bool(pc))
        self.forget_btn.clicked.connect(self._forget)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)
        for button in (self.copy_btn, self.connect_btn, self.forget_btn):
            button.setAutoDefault(False)
        if pc:
            self.status.setText(f"{pc['name']} is set up. Connect again to "
                                f"check it or after you changed something.")

    # ------------------------------------------------------- the script ---

    def _copy_script(self) -> None:
        if not remote_tests.valid_user(self.user.text().strip()):
            self.status.setText("Type the Windows user name first: yours on "
                                "that PC, or a new one the script creates.")
            self.user.setFocus()
            return
        try:
            script = test_pc_setup.setup_script(
                test_pc_setup.public_key(self._files),
                self.user.text().strip(), self.port.value())
        except test_pc_setup.SetupError as e:
            self.status.setText(str(e))
            return
        QApplication.clipboard().setText(script)
        self.status.setText("Copied. Get it to the other PC, read it there "
                            "and run it.")

    # ------------------------------------------------------- connecting ---

    def _connect(self) -> None:
        host, user = self.host.text().strip(), self.user.text().strip()
        if not remote_tests.valid_host(host):
            self.status.setText("Type that PC's name or address first.")
            return
        if not remote_tests.valid_user(user):
            self.status.setText("Type the Windows user name first.")
            return
        pc = remote_tests.clean_pc({
            "on": True, "host": host, "user": user,
            "port": self.port.value(), "slots": self.slots.value()})
        self._busy(f"Looking for {host}...")

        def look():
            test_pc_setup.public_key(self._files)
            return test_pc_setup.scan(host, pc["port"])
        _work(self, look, lambda key, error: self._seen(pc, key, error))

    def _seen(self, pc: dict, key, error: str) -> None:
        if error:
            self._ready(error)
            return
        known = test_pc_setup.trusted(self._files)
        if key != known:
            if not self._confirm_key(pc, test_pc_setup.fingerprint(key),
                                     bool(known)):
                self._ready("Not connected: you did not confirm that PC's "
                            "key.")
                return
            try:
                test_pc_setup.trust(self._files, key)
            except test_pc_setup.SetupError as e:
                self._ready(str(e))
                return
        self._busy(f"Signing in on {pc['host']}...")
        _work(self, lambda: remote_tests.hello(pc, self._files),
              lambda got, error: self._answered(pc, got, error))

    def _confirm_key(self, pc: dict, shown: str, changed: bool) -> bool:
        """The user's yes to a key AI Hive has not seen (tests replace it)."""
        text = (f"{pc['host']} shows this key:\n\n{shown}\n\nIs it one of "
                f"those the setup script printed on that PC? Say no if it is "
                f"not: something else may answer at that address.")
        if changed:
            text = ("This is another key than the one you confirmed before. "
                    "That is normal for another PC, or after its Windows was "
                    "installed again.\n\n" + text)
        return QMessageBox.question(
            self, "Test PC", text,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes

    def _answered(self, pc: dict, got, error: str) -> None:
        if error:
            self._ready(f"Not connected: {error}.")
            return
        if not got.get("git"):
            self._ready(
                "Signed in, but Git is missing there. Install Git for Windows "
                "on that PC (winget install --id Git.Git -e), then connect "
                "again.")
            return
        name = got.get("computer")
        pc = remote_tests.clean_pc({
            **pc, "name": name if isinstance(name, str) else "",
            "slots": self.slots.value()})
        self._saved = pc
        self.connected.emit(pc)
        self._ready(self._about(pc, got))
        self.forget_btn.setEnabled(True)

    def _about(self, pc: dict, got: dict) -> str:
        def size(value):
            value = abs(value) if isinstance(value, (int, float)) else 0
            return f"{value / GB:.1f} GB"
        said = [f"Connected to {pc['name']}, and the test PC is on. It has "
                f"{got['git']} and {size(got.get('free'))} of free space.",
                f"Tests run in {got.get('folder')}, which takes "
                f"{size(got.get('size'))} now."]
        if got.get("admin"):
            said.append("That user is an administrator, so the tests can "
                        "reach everything on that PC.")
        said.append(self.next_step)
        return "\n".join(said)

    def _busy(self, text: str) -> None:
        self.status.setText(text)
        for widget in (self.connect_btn, self.copy_btn, self.forget_btn,
                       self.host, self.user, self.port):
            widget.setEnabled(False)

    def _ready(self, text: str) -> None:
        for widget in (self.connect_btn, self.copy_btn, self.host, self.user,
                       self.port):
            widget.setEnabled(True)
        self.forget_btn.setEnabled(bool(self._saved))
        self.status.setText(text)

    # -------------------------------------------------------- forgetting ---

    def _confirm_forget(self) -> bool:
        return QMessageBox.question(
            self, "Test PC",
            f"Forget {self._saved.get('name', 'this PC')}?\n\nThis deletes "
            f"AI Hive's key for it from this PC, and the workspaces that "
            f"tested there test on this PC again, or on GitHub if Options "
            f"has that on for every workspace.\n\nThe other PC keeps its files "
            f"in %LOCALAPPDATA%\\AIHiveTests of that user, and its copy of "
            f"the key: the line that ends with \"aihive\" and this PC's name "
            f"in that user's .ssh\\authorized_keys, or for an administrator "
            f"in %ProgramData%\\ssh\\administrators_authorized_keys. Delete "
            f"both there if you no longer need them.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes

    def _forget(self) -> None:
        if not self._confirm_forget():
            return
        gone = test_pc_setup.forget(self._files)
        self._saved = {}
        self.forgotten.emit()
        self._ready("Forgotten." if gone else
                    f"Forgotten, but a file in {self._files} could not be "
                    f"deleted.")


class TestsDialog(QDialog):
    """Where one workspace's finished work is tested, and what the test PC
    runs for it. `state` is `TestPc.state`, handed in again (`refresh`) when
    the test PC was switched, set up or forgotten meanwhile. `pick` is what
    the user picked here, `start` what the workspace has."""

    switched = Signal(bool)         # the test PC's switch, clicked
    setupRequested = Signal()

    INTRO = (
        "Before an agent flags work in its lane as done, its review can also "
        "run the project's tests somewhere else, so they don't slow this PC "
        "down. A change here applies from each agent's next review.")

    @perf_section("dialog")
    def __init__(self, workspace: str, state: dict, commands: dict,
                 parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"Tests: {workspace}")
        self.setObjectName("TestsDialog")
        self.setMinimumWidth(580)
        self.pick = self.start = state["place"]
        self._on = state["on"]
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 14)
        root.setSpacing(12)
        intro = _note(self.INTRO, self)
        intro.setObjectName("ReviewersIntro")
        root.addWidget(intro)
        # it scrolls on a short screen, so the buttons never leave it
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
        body.addWidget(self._switch_panel())
        body.addWidget(self._place_panel(commands))
        body.addStretch(1)
        self.missing = _note("", self)
        self.missing.setObjectName("ReviewerOverrideNote")
        root.addWidget(self.missing)
        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Cancel
            | QDialogButtonBox.StandardButton.Save, parent=self)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        root.addWidget(self.buttons)
        self.finish.textChanged.connect(self._sync)
        self.refresh(state)

    def _panel(self, title: str):
        panel = QFrame(self._body)
        panel.setObjectName("ReviewerSection")
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(4)
        head = QLabel(title, panel)
        head.setObjectName("ReviewerSectionTitle")
        head.setTextFormat(Qt.TextFormat.PlainText)
        return panel, lay, head

    def _switch_panel(self) -> QFrame:
        panel, lay, self.pc_title = self._panel("Test PC")
        row = QHBoxLayout()
        row.setSpacing(10)
        row.addWidget(self.pc_title)
        row.addStretch(1)
        self.setup_btn = QPushButton("Setup...", panel)
        self.setup_btn.setAutoDefault(False)
        self.setup_btn.setToolTip(
            "Set your test PC up, connect it again or forget it")
        self.setup_btn.clicked.connect(self.setupRequested)
        row.addWidget(self.setup_btn)
        self.switch = ToggleSwitch(panel)
        self.switch.setAccessibleName("Test PC")
        self.switch.toggled.connect(self.switched)
        row.addWidget(self.switch)
        lay.addLayout(row)
        self.pc_note = _note("", panel)
        self.pc_note.setObjectName("ReviewerSectionNote")
        lay.addWidget(self.pc_note)
        return panel

    def _place_panel(self, commands: dict) -> QFrame:
        panel, lay, head = self._panel("This workspace tests on")
        lay.addWidget(head)
        lay.addSpacing(4)
        self.places: dict = {}          # place: its button
        self.notes: dict = {}           # place: the line under it
        self._group = QButtonGroup(self)
        for place in ("", "github", "pc"):
            button = QRadioButton(panel)
            button.setObjectName("ReviewerChoice")
            button.clicked.connect(
                lambda _on=False, place=place: self._picked(place))
            note = _note("", panel)
            note.setObjectName("ReviewerChoiceNote")
            self._group.addButton(button)
            self.places[place], self.notes[place] = button, note
            lay.addWidget(button)
            lay.addWidget(note)
            lay.addSpacing(6)
        self.commands_box = QWidget(panel)
        box = QVBoxLayout(self.commands_box)
        box.setContentsMargins(22, 0, 0, 0)
        box.setSpacing(8)
        form = QFormLayout()
        self.finish = QLineEdit(commands.get("finish", ""), panel)
        self.finish.setPlaceholderText("npm test")
        self.finish.setToolTip("Finished work must pass it")
        self.full = QLineEdit(commands.get("full", ""), panel)
        self.full.setPlaceholderText("optional")
        self.full.setToolTip("A slower, complete run an agent can start with "
                             "aihive-test full, the integrator say")
        self.prepare = QLineEdit(commands.get("prepare", ""), panel)
        self.prepare.setPlaceholderText("optional, e.g. npm ci")
        self.prepare.setToolTip(
            "Installs what the tests need. It runs the first time and when "
            "the project's dependencies change.")
        self.limit = _number(
            1, remote_tests.MAX_LIMIT_MIN,
            commands.get("limit", remote_tests.DEFAULT_LIMIT_MIN), panel)
        self.limit.setSuffix(" minutes")
        # the wheel scrolls the dialog, never changes the number
        self.limit.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.limit.installEventFilter(_WheelToScroll(self))
        for edit in (self.finish, self.full, self.prepare):
            edit.setMaxLength(remote_tests.COMMAND_CHARS)
        form.addRow("Finish check", self.finish)
        form.addRow("Full tests", self.full)
        form.addRow("Prepare", self.prepare)
        form.addRow("Time limit for one run", self.limit)
        box.addLayout(form)
        self.here = QCheckBox(panel)
        self.here.setChecked(
            commands.get("unreachable") == remote_tests.HERE)
        box.addWidget(self.here)
        self.about = _note("", panel)
        self.about.setObjectName("ReviewerSectionNote")
        box.addWidget(self.about)
        lay.addWidget(self.commands_box)
        return panel

    # --------------------------------------------------------- its state ---

    def refresh(self, state: dict) -> None:
        was_on, self._on = self._on, state["on"]
        self.start = state["place"]
        if self.pick == "pc" and not self._on and self.start != "pc":
            self.pick = self.start      # off again, or forgotten
        elif self._on and not was_on:
            self.pick = "pc"            # what the user turned it on for
        name, flow = state["pc"] or "Test PC", state["flow"]
        everywhere = state["everywhere"]
        self.switch.setChecked(self._on)
        self.pc_title.setText(f"Test PC: {state['pc']}" if state["pc"]
                              else "Test PC")
        if not state["pc"]:
            text = ("Run tests on another Windows PC of yours. Turning it on "
                    "opens the setup, once.")
        elif self._on:
            text = f"On. Workspaces that pick {name} test there."
        else:
            text = "Off. It stays set up, and nothing runs there."
        self.pc_note.setText(f"{text} This is the same switch as in Options: "
                             f"it applies to every workspace, right away.")

        self.places[""].setText("This PC")
        self.places[""].setEnabled(not everywhere)
        self.notes[""].setText(
            "Options has GitHub tests on in every workspace." if everywhere
            else "Agents test their finished work here.")
        self.places["github"].setText("GitHub")
        self.places["github"].setEnabled(
            bool(flow or everywhere or self.start == "github"))
        self.notes["github"].setText(
            "The lane's branch is on GitHub while its tests run there."
            if flow else
            "This project can't yet: it needs .github/workflows/tests.yml "
            "with workflow_dispatch.")
        self.places["pc"].setText(name.replace("&", "&&"))
        self.places["pc"].setEnabled(self._on)
        self.notes["pc"].setText(
            "Runs the commands below there." if self._on else
            "Turn on Test PC above first." if self.start != "pc" else
            "Test PC is off, so this workspace tests on this PC until you "
            "turn it on again.")
        self.here.setText(
            f"If {name} can't run the tests, test on this PC instead".replace(
                "&", "&&"))
        self.about.setText(
            f"Unticked, the agent stops then and tells you. Its work isn't "
            f"marked as done, so Auto-ship waits too while {name} is off.\n"
            f"The review copies the lane's commits to {name}, unfinished ones "
            f"too, and runs each command through cmd.exe in this workspace's "
            f"folder, as the Windows user you set up. Files Git ignores, such "
            f"as a .env, are never copied: put one into the project's slot "
            f"folders there yourself if the tests need it.")
        self._sync()

    def _picked(self, place: str) -> None:
        self.pick = place
        self._sync()
        if place == "pc" and not self.finish.text().strip():
            self.finish.setFocus()

    def _sync(self) -> None:
        self.places[self.pick].setChecked(True)
        runs_there = self.pick == "pc" and self._on
        missing = runs_there and not self.values()
        self.commands_box.setVisible(runs_there)
        self.missing.setText("Type a finish check to save." if missing
                             else "")
        self.missing.setVisible(missing)
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(
            not missing)
        self._fit()

    def values(self) -> dict:
        """remote_tests.clean_commands, {} without a finish check."""
        return remote_tests.clean_commands({
            "finish": self.finish.text(), "full": self.full.text(),
            "prepare": self.prepare.text(), "limit": self.limit.value(),
            "unreachable": (remote_tests.HERE if self.here.isChecked()
                            else remote_tests.STOP)})

    def confirm(self) -> bool:
        """Asked before Save closes the dialog (`TestPc` sets it)."""
        return True

    def accept(self) -> None:
        if self.confirm():
            super().accept()

    # ---------------------------------------------------------- its size ---

    def showEvent(self, event) -> None:
        self._fit()         # the theme has polished every widget by now
        super().showEvent(event)

    def _fit(self) -> None:
        """As tall as what it shows, never taller than the screen."""
        margins = self.layout().contentsMargins()
        width = max(self.width(), self.minimumWidth())
        inner = width - margins.left() - margins.right()
        # a row shown or hidden just now is still in the cached sizes of
        # every layout above it
        for lay in self._body.findChildren(QLayout):
            lay.invalidate()
        self.commands_box.parentWidget().updateGeometry()
        want = self._body.layout().totalHeightForWidth(inner)
        rest = margins.top() + margins.bottom()
        shown = [w for w in (self.layout().itemAt(i).widget()
                             for i in range(self.layout().count()))
                 if w is not self._scroll and not w.isHidden()]
        for w in shown:
            rest += (w.heightForWidth(inner) if w.hasHeightForWidth()
                     else w.sizeHint().height()) + self.layout().spacing()
        room = self.screen().availableGeometry()
        height = min(want + rest, room.height() - 60)
        self.setMinimumHeight(min(height, 260))
        self.resize(width, height)
        if self.isVisible():
            over = self.frameGeometry().bottom() - room.bottom()
            if over > 0:
                self.move(self.x(), max(room.top(), self.y() - over))


class TestPc:
    """The test PC's switch and setup, and each workspace's Tests dialog,
    owned by the main window."""

    def __init__(self, win):
        self.win = win
        self._open = None       # (Tests dialog, ws_id) while one is open

    # --------------------------------------------------------- the switch ---

    def restore(self, saved) -> None:
        self.win.manager.set_test_pc(saved)
        self._show()

    def _show(self) -> None:
        pc = self.win.manager.test_pc()
        self.win.top_bar.set_test_pc(pc.get("name", ""),
                                     pc.get("on") is True)
        if self._open:
            dialog, ws_id = self._open
            ws = self.win.manager.workspace(ws_id)
            if ws is not None:
                dialog.refresh(self.state(ws))

    def _set(self, pc: dict, why: str) -> None:
        self.win.manager.set_test_pc(pc)
        self.win.store.audit(f"TEST-PC {why}")
        self._show()
        self.win._schedule_save()

    def toggle(self, on: bool) -> None:
        """The switch. On for the first time it is the setup's to turn on."""
        pc = self.win.manager.test_pc()
        if pc:
            self._set({**pc, "on": bool(on)}, "on" if on else "off")
            return
        self._show()
        if on:
            self.open_setup()

    def open_setup(self) -> None:
        self.win.top_bar.options_panel.hide()
        tests = self._open[0] if self._open else None
        dialog = TestPcDialog(self.win.manager.test_pc(),
                              self.win.manager.test_pc_files(),
                              tests or self.win)
        if tests:
            dialog.next_step = ("Close this, then type what it runs for this "
                                "workspace.")
        self._wire(dialog)
        dialog.exec()
        dialog.deleteLater()

    def _wire(self, dialog: TestPcDialog) -> None:
        dialog.connected.connect(lambda pc: self._set(pc, "connected"))
        dialog.forgotten.connect(lambda: self._set({}, "forgotten"))
        dialog.slotsChanged.connect(self._set_slots)

    def _set_slots(self, slots: int) -> None:
        pc = self.win.manager.test_pc()
        if pc:
            self._set({**pc, "slots": slots}, f"slots={slots}")

    # ---------------------------------------------- a workspace's dialog ---

    def _workflow(self, ws) -> str:
        root = lanes.find_repo_root(ws.project_path)
        return github_tests.workflow(str(root)) if root else ""

    def refresh_page(self, page, ws) -> None:
        """The header's Tests button: where this workspace tests now."""
        manager = self.win.manager
        place, pc = manager.tests_place(ws), manager.test_pc()
        if place == "pc":
            tip = (f"Tests: on {pc['name']}. Before an agent flags work in "
                   f"its lane as done, its review also runs "
                   f"{ws.test_commands['finish']} there, so it doesn't slow "
                   f"this PC down.")
        elif place == "github":
            tip = ("Tests: on GitHub. Before an agent flags work in its lane "
                   "as done, its review also runs the project's tests there, "
                   "so they don't slow this PC down. The lane's branch is on "
                   "GitHub while they run.")
            if self.win.top_bar.github_tests_on():
                tip += ("\nThe Options switch \"GitHub tests in every "
                        "workspace\" is on.")
        else:
            tip = "Tests: on this PC. Agents test their finished work here."
            if ws.tests_on == "pc":
                tip += ("\nThis workspace uses your test PC again once you "
                        "turn that on.")
        page.set_tests_state(bool(place), tip + "\nClick to choose. A change "
                             "applies from each agent's next review.")

    def state(self, ws) -> dict:
        """What the Tests dialog shows of a workspace and the test PC. Its
        `place` is the user's pick, also while the test PC is off."""
        pc = self.win.manager.test_pc()
        everywhere = self.win.top_bar.github_tests_on()
        place = ws.tests_on
        if everywhere and place != "pc":
            place = "github"
        return {"place": place, "pc": pc.get("name", ""),
                "on": self.win.manager.test_pc_on(),
                "everywhere": everywhere, "flow": self._workflow(ws)}

    def dialog(self, ws) -> TestsDialog:
        dialog = TestsDialog(ws.name, self.state(ws), ws.test_commands,
                             self.win)
        dialog.switched.connect(self.toggle)
        dialog.setupRequested.connect(self.open_setup)
        dialog.confirm = lambda: self._confirm(ws, dialog)
        self._open = (dialog, ws.id)
        return dialog

    def open_tests(self, ws_id: str) -> None:
        ws = self.win.manager.workspace(ws_id)
        if ws is None or self._open:
            return
        dialog = self.dialog(ws)
        try:
            saved = dialog.exec() == QDialog.DialogCode.Accepted
        finally:
            self._open = None
            dialog.deleteLater()
        if saved:
            self.save(ws_id, dialog)

    def _confirm(self, ws, dialog: TestsDialog) -> bool:
        """A yes to unfinished work on GitHub, where it is newly picked. The
        Options switch for every workspace had its own."""
        return (dialog.pick != "github" or dialog.start == "github"
                or self.win.top_bar.github_tests_on()
                or self.win._confirm_github_tests(ws.name,
                                                  self._workflow(ws)))

    def save(self, ws_id: str, dialog: TestsDialog) -> None:
        manager = self.win.manager
        ws = manager.workspace(ws_id)
        if ws is None:
            return
        place = dialog.pick
        if place == dialog.start:
            place = ws.tests_on
        elif place == "github" and self.win.top_bar.github_tests_on():
            place = ""          # as in every other workspace
        # emptied commands are kept as they were: only a place that isn't the
        # test PC can be saved without one
        manager.set_workspace_tests(ws_id, place, dialog.values() or None)
        # a command can hold a password: the audit gets only the place
        self.win.store.audit(
            f"TESTS ws={ws.name!r} on={ws.tests_on or 'this PC'}")
        self.win._refresh_workspace_lane_toggles(ws_id)
