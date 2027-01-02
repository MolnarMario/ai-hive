"""The New Agent dialog.

It returns specs and the lane and role ticks. MainWindow creates the agents
and their lanes after it closes.
"""

import functools
import re
import time

from PySide6.QtCore import QProcess, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox,
                               QFileDialog, QFormLayout, QFrame, QHBoxLayout,
                               QLabel, QLineEdit, QPushButton, QSizePolicy,
                               QVBoxLayout)

from .. import account_fallback
from .. import accounts
from .. import lanes
from .. import providers
from .. import terminals
from .. import transcripts
from .. import ui_theme
from ..process_worker import (AI_KINDS, AgentKind, PTY_ONLY_KINDS,
                              TERMINAL_KINDS, build_spec, clean_agent_default)
from ..pty_worker import HAS_CONPTY
from ..workspace_manager import CLICK_ONLY, MAX_AGENTS_PER_WORKSPACE
from ..lane_kinds import LANE_KINDS, LANE_KINDS_TEXT, _muse_lane_blocked
from ..perf_sections import perf_section
from .lanes_help import help_link as lanes_help_link
from .kind_icons import kind_icon

# Grouped agent types for the creation dialog.
KIND_GROUPS = [
    ("AI agents", [
        ("Claude Code", AgentKind.CLAUDE),
        ("OpenAI (Codex CLI)", AgentKind.OPENAI),
        ("Gemini (agy)", AgentKind.GEMINI),
        ("Grok CLI", AgentKind.GROK),
        ("Muse Code (Meta)", AgentKind.MUSE),
    ]),
    # the user's own shell as a card (app/terminals.py), right under the AIs
    ("Terminals", [
        ("Terminal", AgentKind.TERMINAL),
        ("Terminal (Admin)", AgentKind.TERMINAL_ADMIN),
    ]),
    ("Shells", [
        ("PowerShell", AgentKind.POWERSHELL),
        ("Command Prompt (cmd)", AgentKind.CMD),
    ]),
    ("Scripts", [
        ("Python script", AgentKind.PYTHON_SCRIPT),
        ("Custom command", AgentKind.CUSTOM),
    ]),
]


class AddTerminalDialog(QDialog):
    """Configure a new agent: type, and for AI agents provider/model/effort.

    Model stays dialog-free — the dialog only produces AgentSpecs via
    result_spec() / result_specs(); headless tests build specs directly.

    The Count stepper launches several identical agents in one go. It is
    capped at the workspace's free slots (max_count) and pinned to 1 while a
    past conversation is picked: two agents resuming one transcript race for
    it and one of them destroys it.

    Agent lanes (app/lanes.py): the "Own lane (git
    worktree)" checkbox exists in any git workspace (`repo_root`), whatever
    the lanes toggles say, so one agent can opt in alone. It starts ticked
    for Claude when `lane_default` (the Options switch or the workspace's
    own toggle) is on. The Conversation picker also lists conversations
    that started in one of the repo's lanes: picking one revives that lane
    at its identical path (`revive_lane`). Lanes of agents that still have
    a card (`live_lane_roots`) are left out.

    Share lane (`join_lanes`, MainWindow._joinable_lanes): put the new
    agent in a lane another agent of this workspace already works in,
    instead of a new one. A fresh conversation only: a picked past one
    resumes where it started, so it turns the choice off.

    Role (`role_holders`, {"integrator" or "planner": the name of the agent
    that has it}): the new agent starts as the workspace's integrator or
    Planner, never both. A role somebody holds is greyed out until that card
    is closed or gives it up; taking it over is the card's Replace button,
    which asks first. The integrator needs a lane of its own, so its tick
    ticks Own lane too, and unticking Own lane takes it away again. A role
    goes to one agent, so it pins Count to 1. Any AI CLI can have either. An
    integrator whose screen can't be read ships only on the user's click
    (workspace_manager.CLICK_ONLY), and its tip says so.

    Make this the default (`agent_default`, process_worker.
    clean_agent_default), under a line of its own because it is about the
    whole dialog and not about the role above it: ticked, OK saves this
    dialog's Type, Model, Effort and Mode, and every later New Agent opens
    on them instead of the built-in start pick (Claude on
    providers.CLAUDE_START_*). A saved model the picked login doesn't offer
    falls back to that start pick.

    The picker's list is read on a worker thread: over a folder with a
    hundred transcripts the read took 60 ms warm and 230 ms cold, on every
    opening, before the dialog appeared. Until it arrives the picker says
    "Loading conversations" and can't be opened, but OK works and starts a
    new conversation, the picker's own default. OK used to wait for the
    list, and on the first opening after AI Hive starts (cold caches, every
    restored agent replaying its screen) that wait was seconds. `busy_ids` and
    `live_lane_roots` may be callables. The read starts with what they say
    then, so it skips parsing those transcripts, and they are asked again
    when the list arrives: an agent that started meanwhile holds its
    conversation by then. `audit` takes one line for session.log when the
    read fails.

    `resume` (conversation_search.Conversation) opens the dialog for that
    one closed conversation, found by the conversation search: its Type and
    Conversation are set and can't be changed, and no list is read. It works
    for every AI kind, and the agent starts on Default, so the CLI keeps the
    model the conversation was on.
    """

    @perf_section("dialog")
    def __init__(self, default_name: str, parent=None,
                 cwd: str = "", busy_ids=(),
                 max_count: int = MAX_AGENTS_PER_WORKSPACE,
                 lane_default: bool = False, repo_root: str = "",
                 live_lane_roots=(), audit=None, join_lanes=(),
                 agent_default=None, role_holders=None, resume=None,
                 resume_title: str = ""):
        super().__init__(parent)
        self.setWindowTitle("Resume conversation" if resume else "New Agent")
        self._resume = resume
        self._role_holders = dict(role_holders or {})
        # the setup the user made the default ({} = the built-in start pick)
        self._default = clean_agent_default(agent_default)
        self.setMinimumWidth(480)
        self._cwd = cwd
        self._audit = audit or (lambda _line: None)
        # conversations a running agent holds
        self._busy_ids = self._supplier(busy_ids)
        self._resume_loaded = False     # the read has started (once per dialog)
        # `agy models` has been asked, once per dialog, for the Gemini picker
        self._gemini_check = None       # None, "running" or "done"
        # Codex logins whose `codex debug models` has been asked, once per
        # login per dialog (_ensure_codex_checked); the one asking now
        self._codex_checked: set = set()
        self._codex_checking = ""
        self._resume_job = None         # the read in flight
        self._count = 1
        # the user chose Model / Effort by hand (_follow_resume_pick)
        self._model_picked = False
        self._effort_picked = False
        self._max_count = max(1, max_count)
        self._repo_root = repo_root
        self._live_lane_roots = self._supplier(live_lane_roots)
        # resumable lane conversations by session id (lanes.LaneConversation)
        self._lane_convs: dict = {}
        # the user's own tick, kept while Type is flipped away and back. It
        # starts at the workspace's lane default. A workspace inside a larger
        # repository starts unticked whatever the default: its lane would
        # copy the whole repository (a dotfiles repo in the home folder,
        # say), which the user should choose knowingly.
        self._nested_in = ("" if not repo_root or lanes.same_path(repo_root, cwd)
                           else repo_root)
        self._lane_wanted = bool(lane_default) and not self._nested_in

        form = QFormLayout()
        self.name_edit = QLineEdit(default_name, self)

        self.kind_combo = QComboBox(self)
        first = True
        for group_name, entries in KIND_GROUPS:
            if not first:
                self.kind_combo.insertSeparator(self.kind_combo.count())
            first = False
            for label, kind in entries:
                # each provider's mark, so the one wanted stands out
                self.kind_combo.addItem(kind_icon(kind), label, kind)
        # Claude, unless the user made another Type the default
        self.kind_combo.setCurrentIndex(max(0, self.kind_combo.findData(
            AgentKind(self._default["kind"]) if self._default
            else AgentKind.CLAUDE)))

        # AI provider fields
        self.provider_note = QLabel(self)
        self.provider_note.setObjectName("ProviderNote")
        self.provider_note.setWordWrap(True)
        self.model_combo = QComboBox(self)
        # Qt's 10 rows hid the greyed models at the end of the Gemini list
        # behind a scrollbar, where nobody saw why they were missing
        self.model_combo.setMaxVisibleItems(20)
        self.effort_combo = QComboBox(self)
        # startup permission mode: the modes the Claude TUI cycles through
        # with Shift+Tab (Claude only). Default omits the flag.
        self.mode_combo = QComboBox(self)
        self.mode_combo.setToolTip(
            "Which permission mode this Claude agent starts in: the same modes "
            "you flip through with Shift+Tab in the terminal. Default is the "
            "mode Claude starts in on its own; the agent can still switch "
            "modes once running.")
        # resume an existing conversation from this workspace folder (Claude)
        self.resume_combo = QComboBox(self)
        self.resume_combo.setToolTip(
            "Start this Claude agent by resuming a past conversation from this "
            "workspace's folder, instead of a fresh one.")
        # its list arrives after the first show. Sized to its text, the box
        # (and the dialog with it) opened at the width of "Loading
        # conversations" and jumped wider when a preview came in. A fixed
        # contents length and the other rows' stretch keep the width the
        # same before and after; a long row is elided, its tooltip is whole
        self.resume_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.resume_combo.setMinimumContentsLength(24)
        self.resume_combo.setSizePolicy(QSizePolicy.Policy.Expanding,
                                        QSizePolicy.Policy.Fixed)
        self.command_edit = QLineEdit(self)
        self.command_edit.setPlaceholderText("full launch command (editable)")

        # script/shell fields
        self.program_edit = QLineEdit(self)
        self.program_edit.setPlaceholderText("script path / executable")
        self.browse_btn = QPushButton("Browse…", self)
        prog_row = QHBoxLayout()
        prog_row.addWidget(self.program_edit, 1)
        prog_row.addWidget(self.browse_btn)
        self.args_edit = QLineEdit(self)
        self.args_edit.setPlaceholderText("extra arguments (optional)")

        self.pty_check = QCheckBox(
            "Full terminal (interactive: TUIs, colors, Ctrl+C)", self)
        self.pty_check.setToolTip(
            "Run inside a real pseudo-console (ConPTY). Uncheck for a "
            "lightweight line-only console.")
        self.pty_check.setChecked(HAS_CONPTY)
        self.pty_check.setEnabled(HAS_CONPTY)

        # outside a git repository there is no checkbox at all: there is
        # nothing a lane could be made from
        self.lane_check = None
        self.lanes_help = None
        if repo_root:
            self.lane_check = QCheckBox("Own lane (git worktree)", self)
            self.lane_check.toggled.connect(self._on_lane_toggled)
            self.lanes_help = lanes_help_link(self)
        # existing lanes a new agent can share: (label, lane record)
        self.join_combo = None
        if repo_root and join_lanes:
            self.join_combo = QComboBox(self)
            self.join_combo.addItem("No", None)
            for label, lane in join_lanes:
                self.join_combo.addItem(label, dict(lane))
                self.join_combo.setItemData(
                    self.join_combo.count() - 1,
                    f"{lane['root']}" + chr(10) + f"branch {lane['branch']}",
                    Qt.ItemDataRole.ToolTipRole)

        self.role_checks = {
            "integrator": QCheckBox("Integrator", self),
            "planner": QCheckBox("Planner", self)}
        for role, box in self.role_checks.items():
            if self._role_holders.get(role):
                box.setText(f"{box.text()} (taken)")
            box.toggled.connect(
                lambda on, r=role: self._on_role_toggled(r, on))

        # how many agents to open: [-] n [+]
        self.count_minus = QPushButton("-", self)
        self.count_value = QLabel(self)
        self.count_plus = QPushButton("+", self)
        for btn in (self.count_minus, self.count_plus):
            btn.setObjectName("CountStepBtn")
            # a dialog's QPushButtons are autoDefault, so Enter would step
            # the count instead of pressing OK
            btn.setAutoDefault(False)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.count_value.setObjectName("CountValue")
        self.count_value.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.count_value.setMinimumWidth(28)
        count_row = QHBoxLayout()
        count_row.setSpacing(6)
        count_row.addWidget(self.count_minus)
        count_row.addWidget(self.count_value)
        count_row.addWidget(self.count_plus)
        count_row.addStretch(1)
        self.count_minus.clicked.connect(lambda: self._set_count(self._count - 1))
        self.count_plus.clicked.connect(lambda: self._set_count(self._count + 1))

        form.addRow("Name", self.name_edit)
        form.addRow("Type", self.kind_combo)
        self._note_row = self.provider_note
        form.addRow("", self.provider_note)
        form.addRow("Count", count_row)
        self._model_label = QLabel("Model", self)
        form.addRow(self._model_label, self.model_combo)
        self._effort_label = QLabel("Effort", self)
        form.addRow(self._effort_label, self.effort_combo)
        self._mode_label = QLabel("Mode", self)
        form.addRow(self._mode_label, self.mode_combo)
        self._resume_label = QLabel("Conversation", self)
        form.addRow(self._resume_label, self.resume_combo)
        # which login the agent runs on (app/accounts.py): only for a
        # provider with an account added in Accounts and Integrations
        self.account_combo = QComboBox(self)
        self.account_combo.setToolTip(
            "Which of this provider's logins the agent runs on. Add and sign "
            "in accounts under Options > Accounts and Integrations.")
        self._account_label = QLabel("Account", self)
        form.addRow(self._account_label, self.account_combo)
        self._account_widgets = (self._account_label, self.account_combo)
        # Codex and Grok list what the picked login's plan offers
        self.account_combo.activated.connect(
            lambda _i: self._follow_account_pick())
        if self.lane_check is not None:
            lane_row = QHBoxLayout()
            lane_row.addWidget(self.lane_check)
            lane_row.addStretch(1)
            lane_row.addWidget(self.lanes_help)
            form.addRow("", lane_row)
        if self.join_combo is not None:
            self._join_label = QLabel("Share lane", self)
            form.addRow(self._join_label, self.join_combo)
        self._role_row = QHBoxLayout()
        self._role_row.setSpacing(28)
        for box in self.role_checks.values():
            self._role_row.addWidget(box)
        self._role_row.addStretch(1)
        form.addRow("Role", self._role_row)
        self._cmd_label = QLabel("Command", self)
        form.addRow(self._cmd_label, self.command_edit)
        self._prog_label = QLabel("Program", self)
        form.addRow(self._prog_label, prog_row)
        self._args_label = QLabel("Args", self)
        form.addRow(self._args_label, self.args_edit)
        form.addRow("", self.pty_check)
        self.default_check = QCheckBox(
            "Make this the default for new agents", self)
        self.default_check.setToolTip(
            "New Agent opens on this Type, Model, Effort and Mode from now "
            "on. Tick it again on another setup to change the default.")
        self._form = form

        self._ai_widgets = (self._model_label, self.model_combo,
                            self._effort_label, self.effort_combo)
        # Claude-only, so kept out of _ai_widgets (which is every AI provider)
        self._mode_widgets = (self._mode_label, self.mode_combo)
        self._resume_widgets = (self._resume_label, self.resume_combo)
        self._script_widgets = (self._prog_label, self.program_edit,
                                self.browse_btn, self._args_label, self.args_edit)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                                   | QDialogButtonBox.StandardButton.Cancel,
                                   parent=self)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        self._ok_btn = buttons.button(QDialogButtonBox.StandardButton.Ok)

        line = QFrame(self)
        line.setObjectName("OptionsSep")    # Options' own rule
        line.setFrameShape(QFrame.Shape.HLine)
        line.setFrameShadow(QFrame.Shadow.Plain)
        line.setFixedHeight(1)
        root = QVBoxLayout(self)
        root.addLayout(form)
        root.addSpacing(8)
        root.addWidget(line)
        root.addSpacing(4)
        root.addWidget(self.default_check)
        root.addSpacing(4)
        root.addWidget(buttons)

        self.kind_combo.currentIndexChanged.connect(self._on_kind_changed)
        # claude saves /effort per model, so the effort Default follows it
        self.model_combo.currentIndexChanged.connect(
            lambda _i: self._name_effort_default())
        # a Grok model takes the efforts its catalog lists
        self.model_combo.currentIndexChanged.connect(
            lambda _i: self._follow_grok_efforts())
        self.program_edit.textChanged.connect(self._validate)
        self.command_edit.textChanged.connect(self._validate)
        self.browse_btn.clicked.connect(self._browse)
        self.resume_combo.currentIndexChanged.connect(
            lambda _i: self._set_count(self._count))
        self.resume_combo.currentIndexChanged.connect(
            lambda _i: self._refresh_lane_check())
        self.resume_combo.currentIndexChanged.connect(
            lambda _i: self._follow_resume_pick())
        # a pick the user made by hand is theirs: _follow_resume_pick keeps it
        self.model_combo.activated.connect(
            lambda _i: setattr(self, "_model_picked", True))
        # High is the start effort for Opus only: another model the user
        # picks starts on its own saved effort (Default)
        self.model_combo.activated.connect(
            lambda _i: self._follow_resume_pick())
        self.effort_combo.activated.connect(
            lambda _i: setattr(self, "_effort_picked", True))
        if self.join_combo is not None:
            self.join_combo.currentIndexChanged.connect(
                lambda _i: self._refresh_lane_check())
        if resume is not None:
            self._preset_resume(resume, resume_title)
        self._on_kind_changed(0)

    def _preset_resume(self, conv, title: str) -> None:
        """Lock Type and Conversation on the one closed conversation this
        dialog was opened for."""
        self._resume_loaded = True      # never read the folder's list
        if conv.lane is not None:
            self._lane_convs[conv.session_id] = conv.lane
        kind = next(k for k, key in AI_KINDS.items() if key == conv.provider)
        when = time.strftime("%b %d %H:%M", time.localtime(conv.mtime))
        for combo in (self.kind_combo, self.resume_combo):
            combo.blockSignals(True)
        self.kind_combo.setCurrentIndex(self.kind_combo.findData(kind))
        self.resume_combo.addItem(f"{when}  ·  {title}", conv.session_id)
        for combo in (self.kind_combo, self.resume_combo):
            combo.blockSignals(False)
            combo.setEnabled(False)
        self.resume_combo.setToolTip(title)

    def count(self) -> int:
        """How many agents OK opens (1 unless the stepper was used)."""
        return self._count

    def _count_cap(self) -> int:
        # a resumed conversation can only be held by one agent, and so can
        # a role
        if self.role():
            return 1
        if not self.resume_combo.isHidden() and self.resume_combo.currentData():
            return 1
        return self._max_count

    def _set_count(self, n: int) -> None:
        cap = self._count_cap()
        self._count = max(1, min(n, cap))
        self.count_value.setText(str(self._count))
        self.count_minus.setEnabled(self._count > 1)
        self.count_plus.setEnabled(self._count < cap)
        if cap == 1 and self._max_count > 1:
            self.count_plus.setToolTip(
                f"Only one agent can be the {self.role()}." if self.role()
                else "A past conversation can only be resumed by one agent.")
        elif self._count >= cap:
            self.count_plus.setToolTip(
                f"This workspace has room for {cap} more agent"
                f"{'' if cap == 1 else 's'}.")
        else:
            self.count_plus.setToolTip("")

    def _kind(self) -> AgentKind:
        return self.kind_combo.currentData()

    def _is_ai(self) -> bool:
        return self._kind() in AI_KINDS

    def _needs_program(self) -> bool:
        return self._kind() in (AgentKind.PYTHON_SCRIPT, AgentKind.CUSTOM)

    def _on_kind_changed(self, _index: int) -> None:
        kind = self._kind()
        if kind is None:  # a separator got selected — snap to next real item
            self.kind_combo.setCurrentIndex(self.kind_combo.currentIndex() + 1)
            return
        is_ai = self._is_ai()
        needs_program = self._needs_program()

        for w in self._script_widgets:
            w.setVisible(needs_program)

        # AI provider fields
        self.provider_note.setVisible(is_ai or kind in TERMINAL_KINDS)
        if kind == AgentKind.TERMINAL:
            self.provider_note.setText(terminals.TERMINAL_NOTE)
        elif kind == AgentKind.TERMINAL_ADMIN:
            _, how = terminals.admin_route()
            self.provider_note.setText(
                terminals.ADMIN_NOTE + "\n"
                + (f"✓ {how}" if how else f"⚠ {terminals.ADMIN_SETUP_HINT}"))
        self._cmd_label.setVisible(False)
        self.command_edit.setVisible(False)
        for w in (self._ai_widgets + self._mode_widgets + self._resume_widgets
                  + self._account_widgets):
            w.setVisible(False)

        # resume picker: Claude-only, shown while its list loads and then
        # only when the folder has a resumable conversation that isn't
        # already held by a running agent
        if kind == AgentKind.CLAUDE:
            # startup permission mode (Shift+Tab modes) — Claude only
            self._populate_modes(providers.get("claude"))
            for w in self._mode_widgets:
                w.setVisible(True)
            self._ensure_resume_loaded()
            if self.resume_pending() or self.resume_combo.count() > 1:
                for w in self._resume_widgets:
                    w.setVisible(True)
        if self._resume is not None:
            for w in self._resume_widgets:
                w.setVisible(True)

        if is_ai:
            # a hand pick belongs to the Type it was made in: another
            # provider starts on its own start pick or saved default
            self._model_picked = self._effort_picked = False
            prov = providers.get(AI_KINDS[kind])
            detected = providers.detected(AI_KINDS[kind])
            if AI_KINDS[kind] == "gemini":
                self._ensure_gemini_checked(detected)
            if self._populate_accounts(AI_KINDS[kind]):
                for w in self._account_widgets:
                    w.setVisible(True)
            self._populate_models(prov)
            self._model_label.setVisible(True)
            self.model_combo.setVisible(True)
            if prov.efforts:
                self._populate_efforts(prov)
                self._effort_label.setVisible(True)
                self.effort_combo.setVisible(True)
            if kind != AgentKind.CLAUDE:
                # Claude's start pick is _follow_resume_pick's
                default = self._default_for(kind)
                if default:
                    self._select_enabled(self.model_combo, default["model"])
                    self._select_enabled(self.effort_combo, default["effort"])
            # template providers (and any undetected AI) expose an editable command
            if not prov.native_flags or not detected:
                self._cmd_label.setVisible(True)
                self.command_edit.setVisible(True)
                if not self.command_edit.text().strip() and prov.base_cmd:
                    tmpl = prov.base_cmd + (" " + prov.model_flag if prov.model_flag else "")
                    self.command_edit.setPlaceholderText(tmpl + "  (edit to taste)")
            status = "✓ detected" if detected else "⚠ CLI not detected; install it or edit the command"
            if not detected and prov.install_hint:
                status += "\n" + prov.install_hint
            self.provider_note.setText(f"{prov.note}\n{status}")

        # AI agents are always interactive (ConPTY), so the box is hidden
        # for them (it would only show a checked, disabled choice).
        # Shells/scripts choose.
        if kind in PTY_ONLY_KINDS:
            self.pty_check.setChecked(True)
            self.pty_check.setEnabled(False)
        else:
            self.pty_check.setEnabled(HAS_CONPTY)
        self._form.setRowVisible(self.pty_check, kind not in PTY_ONLY_KINDS)
        self._form.setRowVisible(self._role_row, is_ai)
        self._validate()
        self._set_count(self._count)  # the resume picker may have come or gone
        self._refresh_lane_check()

    def _populate_accounts(self, key: str) -> bool:
        """Fill the Account picker for provider `key`, starting on the
        account Accounts and Integrations picked for new agents. True when
        there is a choice to show (more than the main login)."""
        self.account_combo.clear()
        registry = accounts.load()
        rows = registry.accounts(key)
        if key not in accounts.SWITCHABLE or len(rows) < 2:
            return False
        active = registry.active(key)
        for acc in rows:
            text = acc.label
            if not accounts.has_login(acc):
                text += " (not signed in)"
            self.account_combo.addItem(text, acc.id)
            if acc.id == active:
                self.account_combo.setCurrentIndex(
                    self.account_combo.count() - 1)
        return True

    def _picked_account(self, key: str):
        """The login the Account picker names, or the main one when it
        shows no choice."""
        acc_id = (self.account_combo.currentData()
                  if self.account_combo.count() else "") or ""
        return accounts.find_account(key, acc_id) or accounts.main_account(key)

    def _follow_account_pick(self) -> None:
        """Another login picked: list its catalog, keeping the model when
        that login offers it too."""
        kind = self._kind()
        key = AI_KINDS.get(kind)
        if (key not in account_fallback.PER_LOGIN_CATALOG
                and key not in account_fallback.PLAN_GATED):
            return
        self._redraw_models(providers.get(key))

    def _redraw_models(self, prov) -> None:
        """Fill the Model picker again, keeping the pick when the picked
        login offers it. A default model the first list greyed out wins
        when this login offers it, unless the user picked by hand."""
        was = self.model_combo.currentData()
        picked = self._model_picked
        default = self._default_for(self._kind())
        self.model_combo.blockSignals(True)
        self._populate_models(prov)
        if ((picked or not default or prov is None or prov.key == "claude"
                or not self._select_enabled(self.model_combo,
                                            default["model"]))
                and self._select_enabled(self.model_combo, was)):
            self._model_picked = picked
        self.model_combo.blockSignals(False)
        if prov is not None and prov.key == "claude":
            # a pick the new login lacks falls back to the start model
            self._follow_resume_pick()

    def _populate_models(self, prov) -> None:
        self.model_combo.clear()
        if prov and prov.key == "gemini":
            self._populate_gemini_models()
            return
        if prov and prov.key in account_fallback.PLAN_GATED:
            self._populate_plan_models(prov)
            return
        if prov and prov.key in account_fallback.PER_LOGIN_CATALOG:
            # the picked login's own catalog: its plan decides what it lists
            models = account_fallback.model_catalog(
                prov.key, self._picked_account(prov.key))
        else:
            models = prov.models if prov else ()
        for label, value in models:
            self.model_combo.addItem(label, value)

    def _populate_plan_models(self, prov) -> None:
        """Codex and Claude rows for the picked login: what its plan
        includes, then a separator and the models it lacks, greyed out and
        unselectable, each saying why (account_fallback.model_choices)."""
        account = self._picked_account(prov.key)
        if prov.key == "openai":
            self._ensure_codex_checked(account)
        combo = self.model_combo
        model = combo.model()
        faint = QColor(ui_theme.Palette.TEXT_FAINT)
        separated = False
        for label, value, state in account_fallback.model_choices(
                prov.key, account):
            if state == providers.MODEL_OK:
                combo.addItem(label, value)
                continue
            if not separated:
                combo.insertSeparator(combo.count())
                separated = True
            combo.addItem(f"{label} ({providers.UNAVAILABLE_NOTE})", None)
            item = model.item(combo.count() - 1)
            item.setEnabled(False)
            item.setForeground(faint)
            item.setToolTip(self._plan_tip(prov.key, label))
        if prov.key == "claude":
            self._name_claude_default(
                combo, self._claude_default_model(), "/model",
                "--model", "run /model in a terminal and choose Default")
            self._model_picked = False

    @staticmethod
    def _plan_tip(key: str, label: str) -> str:
        if key == "openai":
            return (f"{label} is in Codex's model list, but the login "
                    "picked under Account doesn't include it (OpenAI "
                    "leaves it out of that plan's models). Upgrade the "
                    "plan or pick another account to use it.")
        return (f"The Claude subscription picked under Account doesn't "
                f"include {label}. Upgrade the plan, turn on extra usage "
                "or pick another account to use it.")

    def _ensure_codex_checked(self, account) -> None:
        """Ask `codex debug models` which models `account`'s plan includes,
        once per login per dialog, off the GUI thread. The picker opens on
        the login's cached list (or, with none, every model) and
        `_on_codex_checked` redraws it. Asked every dialog, like agy: a plan
        changed while AI Hive runs shows up on the next New Agent."""
        home = accounts.home_of(account)
        if (not home or home in self._codex_checked or self._codex_checking
                or not providers.detected("openai")):
            return
        self._codex_checked.add(home)
        self._codex_checking = home
        from .self_update_dialog import Job
        self._codex_job = Job(lambda: providers.fetch_codex_models(home),
                              self, name="ai-hive-codex-models", poll_ms=50)
        self._codex_job.finished.connect(self._on_codex_checked)
        self._codex_job.start()

    def _on_codex_checked(self, _result) -> None:
        self._codex_checking = ""
        if self._kind() != AgentKind.OPENAI:
            return
        # another login picked meanwhile asks for its own list now
        self._redraw_models(providers.get("openai"))

    def _ensure_gemini_checked(self, detected: bool) -> None:
        """Ask `agy models` which models the signed-in plan includes, once per
        dialog. It answers in about a second, so the picker opens on the last
        answer (or the plain catalog) and `_on_gemini_checked` redraws it. A
        new ask every dialog: a plan changed while AI Hive runs shows up on
        the next New Agent."""
        if self._gemini_check is not None or not detected:
            return
        self._gemini_check = "running"
        from .self_update_dialog import Job
        self._gemini_job = Job(providers.fetch_gemini_models, self,
                               name="ai-hive-gemini-models", poll_ms=50)
        self._gemini_job.finished.connect(self._on_gemini_checked)
        self._gemini_job.start()

    def _on_gemini_checked(self, _result) -> None:
        self._gemini_check = "done"
        if self._kind() != AgentKind.GEMINI:
            return
        # keep the user's pick unless their plan turned out not to have it.
        # A default model that waited for this answer wins when the plan has
        # it and nothing was picked by hand.
        keep = self.model_combo.currentData()
        default = self._default_for(AgentKind.GEMINI)
        self.model_combo.blockSignals(True)
        self.model_combo.clear()
        self._populate_gemini_models()
        if (self._model_picked or not default
                or not self._select_enabled(self.model_combo,
                                            default["model"])):
            self._select_enabled(self.model_combo, keep)
        self.model_combo.blockSignals(False)

    def _populate_gemini_models(self) -> None:
        """Gemini rows: what the plan includes, then a separator and the
        catalog models it lacks, greyed out and unselectable, each saying
        why. With nothing known about the plan, the plan-only families stay
        greyed without a verdict: while `agy models` is being asked a faint
        row above them says so, after a failed ask they say it wasn't
        checked."""
        combo = self.model_combo
        model = combo.model()
        faint = QColor(ui_theme.Palette.TEXT_FAINT)

        def add_grey(text: str, tip: str) -> None:
            combo.addItem(text, None)
            item = model.item(combo.count() - 1)
            item.setEnabled(False)
            item.setForeground(faint)
            item.setToolTip(tip)

        checking = self._gemini_check == "running"
        separated = False
        for label, value, state in providers.gemini_model_choices():
            if state == providers.GEMINI_OK:
                combo.addItem(label, value)
                continue
            if not separated:
                combo.insertSeparator(combo.count())
                separated = True
                if state == providers.GEMINI_UNKNOWN and checking:
                    add_grey("Checking which models your subscription "
                             "includes…",
                             "Asking `agy models`. Models your plan "
                             "doesn't include will be greyed out in a "
                             "moment.")
            if state == providers.GEMINI_UNAVAILABLE:
                add_grey(f"{label} ({providers.GEMINI_UNAVAILABLE_NOTE})",
                         f"{label} is in agy's model list, but the "
                         "Google account agy is signed in with doesn't "
                         "include it (`agy models` leaves it out). Upgrade "
                         "the plan or sign in with another account to use "
                         "it.")
            elif checking:
                add_grey(label, "Waiting for `agy models` to say whether "
                         "your plan includes it.")
            else:
                add_grey(f"{label} (subscription not checked)",
                         "AI Hive couldn't ask `agy models` which models "
                         "your subscription includes, and this model's "
                         "launch name comes from that list. Check that "
                         "agy is installed and signed in, then open New "
                         "Agent again.")

    def _follow_grok_efforts(self) -> None:
        if self._kind() != AgentKind.GROK or not self.effort_combo.count():
            return
        was = self.effort_combo.currentData()
        self._populate_efforts(providers.get("grok"))
        self._select_enabled(self.effort_combo, was)

    def _populate_efforts(self, prov) -> None:
        self.effort_combo.clear()
        home = (accounts.home_of(self._picked_account("grok"))
                if prov.key == "grok" else "")
        for tok in providers.provider_efforts(
                prov.key, self.model_combo.currentData() or "", home):
            self.effort_combo.addItem(tok.capitalize() if tok else "Default", tok)
        if prov.key == "claude":
            self._effort_picked = False
            self._follow_resume_pick()
        # Ultracode isn't a launch flag (claude --effort only takes
        # low/medium/high/xhigh/max); it's an in-session mode. Show it, greyed
        # out, so users know to enable it manually in the terminal.
        if prov.native_flags and prov.key == "claude":
            self.effort_combo.addItem(
                "Ultracode (activate manually in terminal, model-dependent)", None)
            model = self.effort_combo.model()
            item = model.item(self.effort_combo.count() - 1)
            item.setEnabled(False)  # visible but non-selectable

    def _follow_resume_pick(self) -> None:
        """Claude starts a fresh conversation on its start pick
        (`_claude_start`): Opus 5.6 at High unless the user made another
        setup the default. The CLI's own default can be xhigh, more than
        most tasks need. A resumed conversation starts on Default
        instead, so claude restores the model it was saved with rather than
        being switched by a flag nobody asked for. A Model or Effort the
        user picked by hand stays. The start effort goes with the start
        model only: a model the user picked by hand starts on its own saved
        effort (Default), since claude saves /effort per model."""
        if self._kind() != AgentKind.CLAUDE:
            return
        fresh = not self._resume_id()
        start_model, start_effort = self._claude_start()
        if not self._model_picked:
            self.model_combo.setCurrentIndex(max(0, self.model_combo.findData(
                start_model if fresh else "")))
        if not self._effort_picked:
            on_start = (fresh and self.model_combo.currentData()
                        == start_model)
            self.effort_combo.setCurrentIndex(max(0, self.effort_combo.findData(
                start_effort if on_start else "")))
        self._name_effort_default()

    def _default_for(self, kind) -> dict:
        """The saved default when it is for `kind`, else {}. None for a
        conversation the search found, which keeps the model it was on;
        Claude's (`_follow_resume_pick`) already knows a resume."""
        if self._resume is not None and kind != AgentKind.CLAUDE:
            return {}
        if self._default and kind is not None and \
                self._default["kind"] == AgentKind(kind).value:
            return self._default
        return {}

    def _claude_start(self) -> tuple:
        """(model, effort) a fresh Claude agent starts on: the saved
        default's, or Opus 5.6 at High (providers.CLAUDE_START_*) with no
        default or when the picked login doesn't offer its model."""
        default = self._default_for(AgentKind.CLAUDE)
        if default and self.model_combo.findData(default["model"]) >= 0:
            return default["model"], default["effort"]
        return providers.CLAUDE_START_MODEL, providers.CLAUDE_START_EFFORT

    @staticmethod
    def _select_enabled(combo, value) -> bool:
        """Select the row holding `value` when there is one the user could
        pick (not greyed out). True when it did."""
        i = combo.findData(value) if value is not None else -1
        if i < 0 or not combo.model().item(i).isEnabled():
            return False
        combo.setCurrentIndex(i)
        return True

    def default_setup(self) -> dict:
        """What OK makes the default for new agents, or {} when the box
        is not ticked. A resume's automatic Default is saved as the fresh
        start pick, like Ctrl+Shift+T repeats it (`repeat_pick`)."""
        if not self.default_check.isChecked():
            return {}
        model, effort = self.repeat_pick() or ("", "")
        mode = (self.mode_combo.currentData() or ""
                if not self.mode_combo.isHidden() else "")
        return clean_agent_default({
            "kind": AgentKind(self._kind()).value, "model": model, "effort": effort,
            "permission_mode": mode})

    def repeat_pick(self) -> tuple:
        """(model, effort) for Ctrl+Shift+T to repeat. That always starts a
        new conversation, so a resume's automatic Default becomes the fresh
        start pick again; a hand pick is kept. () for a non-AI agent."""
        if not self._is_ai():
            return ()
        model = self.model_combo.currentData() or ""
        effort = (self.effort_combo.currentData() or ""
                  if not self.effort_combo.isHidden() else "")
        if self._kind() == AgentKind.CLAUDE and self._resume_id():
            start_model, start_effort = self._claude_start()
            if not self._model_picked:
                model = start_model
            if not self._effort_picked:
                effort = start_effort if model == start_model else ""
        return model, effort

    def _name_effort_default(self) -> None:
        """Name the effort Default for the model picked above it. claude
        2.1.316 saves /effort per model, so Opus at xhigh and Sonnet at high
        are both "the saved effort" (providers.user_default_effort)."""
        if self._kind() != AgentKind.CLAUDE:
            return
        model = self.model_combo.currentData() or ""
        self._name_claude_default(
            self.effort_combo, providers.user_default_effort(model),
            "/effort", "--effort", "run /effort auto in a terminal")

    @staticmethod
    def _claude_default_model() -> str:
        """The saved /model pick as the picker labels it ("opus" -> "Opus
        5.5"), or "" when nothing is saved."""
        return transcripts.claude_model_label(providers.user_default_model())

    @staticmethod
    def _name_claude_default(combo, saved: str, command: str, flag: str,
                             reset: str) -> None:
        """Say on the Default entry what Claude will run. Default launches
        without `flag`, so the CLI uses the pick `command` last saved from
        ANY terminal, not Anthropic's recommendation; users read it as the
        previous agent's settings carrying over. No launch flag undoes a
        saved pick (providers.user_default_effort), so the label says it."""
        i = combo.findData("")
        if i < 0:
            return
        if saved:
            combo.setItemText(i, f"Default ({saved}, saved by {command})")
            tip = (f"Launches without {flag}, so Claude uses the pick "
                   f"{command} last saved in any terminal. To go back to "
                   f"the recommended default, {reset}.")
        else:
            combo.setItemText(i, "Default (recommended)")
            tip = (f"Launches without {flag}, so Claude picks its "
                   f"recommended default. A {command} pick in any terminal "
                   f"becomes the new default.")
        combo.setItemData(i, tip, Qt.ItemDataRole.ToolTipRole)

    def _populate_modes(self, prov) -> None:
        # populate once so a user's choice survives toggling Type away and back
        if self.mode_combo.count() or prov is None:
            return
        for label, value in prov.permission_modes:
            self.mode_combo.addItem(label, value)  # index 0 = "" = default
        default = self._default_for(AgentKind(prov.key))
        if default:
            self._select_enabled(self.mode_combo, default["permission_mode"])
        # Default launches with no --permission-mode, which claude 2.1.316
        # starts in auto, not ask-each-time: name what it resolves to
        mode = providers.permission_mode_display(
            providers.user_default_permission_mode(self._cwd))
        i = self.mode_combo.findData("")
        if i >= 0:
            self.mode_combo.setItemText(i, f"Default ({mode})")
            self.mode_combo.setItemData(
                i, "Launches without --permission-mode, so Claude starts in "
                   "the mode your Claude settings name "
                   "(permissions.defaultMode), else its own default. Pick "
                   "Manual to be asked before each action.",
                Qt.ItemDataRole.ToolTipRole)

    @staticmethod
    def _supplier(value):
        """`value` when it is a callable, else one that returns it."""
        if callable(value):
            return value
        fixed = frozenset(value or ())
        return lambda: fixed

    def resume_pending(self) -> bool:
        """True while the resume list is being read."""
        return self._resume_job is not None

    def _ensure_resume_loaded(self) -> None:
        """Start reading the resume picker's list, once per dialog: every past
        conversation in this workspace's folder and in the repo's lanes. The
        worker returns plain tuples and `_on_resume_read` fills the picker
        on the GUI thread."""
        if self._resume_loaded:
            return
        self._resume_loaded = True
        self.resume_combo.clear()
        self.resume_combo.addItem("Loading conversations…", None)
        self.resume_combo.setEnabled(False)
        cwd, repo = self._cwd, self._repo_root
        # what is busy now never makes the list, so the read skips parsing
        # it. `_on_resume_read` filters again for what turned busy meanwhile
        skip_ids = frozenset(self._busy_ids())
        skip_roots = tuple(r for r in self._live_lane_roots() if r)

        def read() -> list:
            # no Qt in here. lane_conversations reads transcripts under
            # ~/.claude and never a lane folder, so it needs no lane lock
            from app import session_sync
            rows = []              # (mtime, preview, session id, lane or None)
            if cwd:
                rows += [(c.mtime, c.preview, c.session_id, None)
                         for c in session_sync.conversation_previews(cwd)]
            if repo:
                rows += [(c.mtime, c.preview, c.session_id, c)
                         for c in lanes.lane_conversations(
                             repo, exclude_roots=skip_roots,
                             exclude_ids=skip_ids)]
            return rows

        from .self_update_dialog import Job
        # the user waits on this one with OK off: poll faster than the
        # update check's 80 ms, for the 0.1 to 0.3 s the read takes
        self._resume_job = Job(read, self, name="ai-hive-resume-list",
                               poll_ms=15)
        self._resume_job.finished.connect(self._on_resume_read)
        self._resume_job.start()

    def _on_resume_read(self, rows) -> None:
        """Fill the picker: 'New conversation' plus the conversations read,
        newest first. The busy ids and live lanes are asked for now, not when
        the read started: resuming a conversation a running agent holds
        races it and truncates its transcript, and a lane that still has a
        card isn't up for revival."""
        if self._resume_job is None:
            return              # the dialog closed first
        self._resume_job = None
        if not isinstance(rows, list):
            # both readers promise never to raise, so this is a bug. Offer a
            # fresh conversation, and leave a trace: an empty picker alone
            # looks like a folder with nothing to resume
            self._audit(f"RESUME-LIST-FAIL {type(rows).__name__}: {rows}")
            rows = []
        busy = set(self._busy_ids())
        live = [r for r in self._live_lane_roots() if r]
        self.resume_combo.clear()
        self.resume_combo.addItem("New conversation", "")
        for mtime, preview, sid, conv in sorted(rows, key=lambda r: r[0],
                                                reverse=True):
            if sid in busy:
                continue  # a running agent holds it, and two would race it
            if conv is not None:
                if any(lanes.same_path(conv.root, r) for r in live):
                    continue
                self._lane_convs[sid] = conv
            when = time.strftime("%b %d %H:%M", time.localtime(mtime))
            full = preview or "(empty session)"
            preview = full if len(full) <= 48 else full[:47] + "…"
            where = f"lane {conv.lane_name}  ·  " if conv is not None else ""
            self.resume_combo.addItem(f"{when}  ·  {where}{preview}", sid)
            self.resume_combo.setItemData(
                self.resume_combo.count() - 1, f"{where}{full}",
                Qt.ItemDataRole.ToolTipRole)
        self.resume_combo.setEnabled(True)
        if self._kind() == AgentKind.CLAUDE and self.resume_combo.count() <= 1:
            for w in self._resume_widgets:
                w.setVisible(False)
        self._validate()
        self._set_count(self._count)
        self._refresh_lane_check()
        if self.isVisible():
            self._refit()

    def _refit(self) -> None:
        """Size the open dialog to its contents again, around the same
        center. It opened sized for "Loading conversations"; the list
        widens the picker, or its row goes, and a shown window keeps its
        size on its own."""
        center = self.frameGeometry().center()
        self.layout().activate()    # adjustSize alone reads the stale hint
        self.adjustSize()
        self.move(self.pos() + center - self.frameGeometry().center())

    def done(self, r: int) -> None:
        # a list that arrives after the dialog closed is dropped: its Job
        # goes now, timer and all
        job, self._resume_job = self._resume_job, None
        if job is not None:
            job.deleteLater()
        super().done(r)

    def _resume_id(self) -> str:
        return (self.resume_combo.currentData() or ""
                if not self.resume_combo.isHidden() else "")

    def revive_lane(self):
        """The lane conversation picked under Conversation
        (lanes.LaneConversation), or None. Works whatever the lanes toggles
        say: it restores existing work, it creates no new isolation."""
        return self._lane_convs.get(self._resume_id())

    def wants_lane(self) -> bool:
        """True when OK should give each new agent its own lane."""
        return (self.lane_check is not None and self.lane_check.isEnabled()
                and self.lane_check.isChecked() and self.revive_lane() is None
                and self.join_lane() is None)

    def join_lane(self):
        """The existing lane picked under Share lane (a lane record), or
        None for no sharing."""
        cb = self.join_combo
        if cb is None or not cb.isEnabled():
            return None
        return cb.currentData() or None

    def _on_lane_toggled(self, on: bool) -> None:
        if self.lane_check is not None and self.lane_check.isEnabled():
            self._lane_wanted = bool(on)
            if not on and self.role() == "integrator":
                self.role_checks["integrator"].setChecked(False)

    def role(self) -> str:
        """The role OK gives the new agent: "integrator", "planner" or ""."""
        return next((r for r, box in self.role_checks.items()
                     if box.isEnabled() and box.isChecked()), "")

    def _on_role_toggled(self, role: str, on: bool) -> None:
        if on:
            for other, box in self.role_checks.items():
                if other != role:
                    box.blockSignals(True)
                    box.setChecked(False)
                    box.blockSignals(False)
        self._refresh_lane_check()

    def _role_gap(self, role: str, resume_id: str, conv, join) -> str:
        """Why the agent set up here can't have `role`, "" when it can."""
        holder = self._role_holders.get(role)
        if holder:
            return (f"{holder} is this workspace's {role}. The role is free "
                    "again once that agent is closed or its role is removed "
                    "on its card.")
        if not self._is_ai():
            return "Only an AI agent can have a role."
        if conv is not None:
            # its lane may hold work that a role would keep from shipping,
            # and nobody has read it yet (Planning.lane_hold)
            return ("This conversation comes back in its own lane, which may "
                    "hold work that is not shipped yet. Open it first, then "
                    "give it the role on its card.")
        if role == "planner":
            return ""
        if self.lane_check is None:
            return ("The integrator needs its own lane, and this folder is "
                    "not a git repository.")
        gap = self._kind_lane_gap()
        if gap:
            return f"The integrator needs its own lane. {gap}"
        if join is not None:
            return ("The integrator needs a lane of its own, not the one "
                    "picked under Share lane.")
        if resume_id:
            return ("The integrator needs its own lane, and a past "
                    "conversation from the workspace folder resumes there, "
                    "without one.")
        return ""

    def _kind_lane_gap(self) -> str:
        """Why an agent of the picked type can't have a lane here, or ""."""
        if self._kind() not in LANE_KINDS:
            return LANE_KINDS_TEXT
        if self._kind() == AgentKind.MUSE and self._nested_in:
            return ("Muse reads its lane rules at its workspace's top "
                    "folder, so a Muse agent gets a lane only in a "
                    "workspace at the repository's top folder.")
        if (self._kind() == AgentKind.MUSE
                and _muse_lane_blocked(self._repo_root)):
            return ("This repository tracks its own AGENTS.md, the file "
                    "Muse reads its rules from, so a Muse agent can't be "
                    "given its lane rules here.")
        return ""

    def _refresh_roles(self, resume_id: str, conv, join) -> None:
        """Offer each role where it can apply; one that can't loses its
        tick."""
        tips = {
            "integrator": "Starts this agent as the workspace's integrator, "
                          "in its own lane. When you ask it to, it merges the "
                          "finished lanes and ships them in one pull "
                          "request.",
            "planner": "Starts this agent as the workspace's Planner. Tell "
                       "it in its chat what you want built: it asks you what "
                       "matters, writes the plan and has your Collaborators "
                       "check it. It builds nothing."}
        click_only = (CLICK_ONLY.get(AI_KINDS[self._kind()])
                      if self._is_ai() else "")
        if click_only:
            tips["integrator"] += f"\n\n{click_only}"
        for role, box in self.role_checks.items():
            gap = self._role_gap(role, resume_id, conv, join)
            box.blockSignals(True)
            if gap:
                box.setChecked(False)
            box.setEnabled(not gap)
            box.blockSignals(False)
            box.setToolTip(gap or tips[role])
        self._set_count(self._count)

    def _refresh_lane_check(self) -> None:
        cb = self.lane_check
        resume_id = self._resume_id()
        conv = self._lane_convs.get(resume_id) if resume_id else None
        join = self._refresh_join(resume_id)
        self._refresh_roles(resume_id, conv, join)
        if cb is None:
            return
        cb.blockSignals(True)
        if join is not None:
            cb.setText("Own lane (git worktree)")
            cb.setChecked(False)
            cb.setEnabled(False)
            tip = (f"This agent shares the lane {join['root']} (branch "
                   f"{join['branch']}) picked under Share lane.")
        elif conv is not None:
            cb.setText("Resumes in its own lane")
            cb.setChecked(True)
            cb.setEnabled(False)
            tip = (f"This conversation started in the lane {conv.root} "
                   f"(branch {conv.branch}) and resumes there.")
        else:
            cb.setText("Own lane (git worktree)")
            reason = self._kind_lane_gap()
            if not reason and resume_id:
                reason = ("A past conversation from the workspace folder "
                          "resumes there, without a lane.")
            cb.setChecked(not reason and (self._lane_wanted
                                          or self.role() == "integrator"))
            cb.setEnabled(not reason)
            tip = reason or (
                "Give this agent its own git worktree and branch beside the "
                "repository, so agents cannot overwrite or reset each other's "
                "work. Each agent opened at once gets its own lane.")
            if not reason and self._nested_in:
                tip = (f"This folder is inside the repository at "
                       f"{self._nested_in}. A lane copies the whole "
                       f"repository.\n\n{tip}")
        cb.setToolTip(tip)
        cb.blockSignals(False)

    def _refresh_join(self, resume_id: str):
        """Enable Share lane where it can apply, and return the lane it
        picks, or None."""
        jc = self.join_combo
        if jc is None:
            return None
        if self._kind() not in LANE_KINDS:
            reason = LANE_KINDS_TEXT
        elif self._kind() == AgentKind.MUSE:
            reason = ("A Muse agent's lane rules are the AGENTS.md in its "
                      "lane, which another agent there would read as its "
                      "own, so a Muse agent works in a lane of its own.")
        elif resume_id:
            reason = ("A past conversation resumes where it started. Sharing "
                      "a lane starts a new conversation.")
        else:
            reason = ""
        jc.blockSignals(True)
        if reason:
            jc.setCurrentIndex(0)
        jc.setEnabled(not reason)
        jc.blockSignals(False)
        jc.setToolTip(reason or (
            "Put this agent in a lane another agent already works in: the "
            "same worktree and branch. They commit, review and flag \"Task "
            "done\" there exactly as in a lane of their own, so ask them to "
            "keep to their own files."))
        return self.join_lane()

    def _validate(self) -> None:
        ok = True
        if self._needs_program():
            ok = bool(self.program_edit.text().strip())
        elif self._kind() == AgentKind.TERMINAL_ADMIN:
            # with no way to elevate inside a console it would only open
            # sudo's error, or a terminal that is not admin
            ok = bool(terminals.admin_route()[1])
        elif self._is_ai() and not self.command_edit.isHidden():
            # undetected AI needs a runnable command; detected native (Claude) is fine
            prov = providers.get(AI_KINDS[self._kind()])
            if not providers.detected(prov.key):
                ok = bool(self.command_edit.text().strip())
        self._ok_btn.setEnabled(ok)

    def _browse(self) -> None:
        pattern = ("Python scripts (*.py);;All files (*)"
                   if self._kind() == AgentKind.PYTHON_SCRIPT else
                   "Programs (*.exe *.bat *.cmd);;All files (*)")
        path, _ = QFileDialog.getOpenFileName(self, "Choose program", "", pattern)
        if path:
            self.program_edit.setText(path)

    def result_spec(self, cwd: str, *, resolve=None):
        kind = self._kind()
        name = self.name_edit.text().strip() or "Agent"
        if self._is_ai():
            model = self.model_combo.currentData() or ""
            effort = (self.effort_combo.currentData() or ""
                      if not self.effort_combo.isHidden() else "")
            mode = (self.mode_combo.currentData() or ""
                    if not self.mode_combo.isHidden() else "")
            custom = (self.command_edit.text().strip()
                      if not self.command_edit.isHidden() else "")
            extra = QProcess.splitCommand(self.args_edit.text().strip()) \
                if not self.args_edit.isHidden() else []
            spec = build_spec(kind, name, cwd=cwd, model=model, effort=effort,
                              permission_mode=mode,
                              custom_command=custom, args=extra, resolve=resolve)
            if not self.account_combo.isHidden():
                spec.account = self.account_combo.currentData() or ""
            # resume a chosen past conversation: pin it and launch --resume <id>
            resume_id = (self.resume_combo.currentData()
                         if not self.resume_combo.isHidden() else "")
            if resume_id:
                spec.session_id = resume_id
                spec.resume = True
                # the closed card may have been the Planner or the
                # integrator, and this one starts as whatever it is now
                spec.fresh_prompt = resume_id
                conv = self._lane_convs.get(resume_id)
                if conv is not None:
                    # a lane conversation resumes in its lane, at the path it
                    # started in, never in the workspace folder
                    spec.lane = conv.lane_dict()
                    spec.cwd = conv.cwd
            return spec
        program = self.program_edit.text().strip()
        args = QProcess.splitCommand(self.args_edit.text().strip())
        pty = self.pty_check.isChecked() and HAS_CONPTY
        return build_spec(kind, name, cwd=cwd, program=program, args=args, pty=pty)

    def result_specs(self, cwd: str) -> list:
        """One fresh spec per agent the stepper asked for. The first keeps the
        typed name; the rest count on from it ("Agent 4" -> "Agent 5", 6...;
        "Reviewer" -> "Reviewer 2", 3...)."""
        if self._count == 1:
            return [self.result_spec(cwd=cwd)]
        resolve = functools.cache(providers.resolve_program)
        specs = [self.result_spec(cwd=cwd, resolve=resolve)
                 for _ in range(self._count)]
        m = re.fullmatch(r"(.*\S)\s+(\d+)", specs[0].name)
        base, first = (m.group(1), int(m.group(2))) if m else (specs[0].name, 1)
        for i, spec in enumerate(specs[1:], start=1):
            spec.name = f"{base} {first + i}"
        return specs
