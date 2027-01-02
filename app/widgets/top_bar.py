"""The window's top bar: the usage pills, the buttons and the Options panel.

It holds no model and never reaches into the window: every click is a signal
MainWindow connects, and MainWindow pushes state back in.
"""

import html
from PySide6.QtCore import QEvent, QPoint, Qt, Signal
from PySide6.QtWidgets import (QFrame, QHBoxLayout, QLabel, QMenu, QScrollArea,
                               QToolButton, QWidget)

from .. import __version__
from .. import chime
from .. import ui_theme
from ..usage_trackers import (DEFAULT_USAGE_TRACKERS, DYNAMIC_TRACKER_KEYS,
                              USAGE_TRACKER_KEYS, USAGE_TRACKER_LABELS)
from .ornaments import (DropDownComboBox, LogoRoundel, PlanUsageBadge,
                        RefreshGlyphButton, ToggleSwitch, close_on_anchor_press)
from .header_icons import IconToolButton, PlusButton, SidebarToggleButton
from . import options_panel as op
from .options_panel import OptionLabel, OptionsPanel
from .terminal_view import DEFAULT_WORD_STRENGTH, WORD_STRENGTHS

# Options > Terminal font: the data of the dropdown's last item, which opens
# a file picker instead of being a font (never a valid font id)
LOAD_CUSTOM_FONT = "load-custom-font"

# Options > Free up RAM: how many hours without activity put an agent to
# sleep
SLEEP_HOURS_DEFAULT = 1
SLEEP_HOURS_MAX = 24

# A CAP on the width the top bar's extras row may demand of the window, not a
# floor: whatever QAbstractScrollArea asks for is used when it is smaller
# (measured 54px), and this only stops a future style with a chunkier
# scrollbar or frame from quietly raising the whole window's minimum width -
# which is the property the scroll area exists to protect.
_EXTRAS_MIN_W = 120


class _AutoSizingScrollContent(QWidget):
    """A QScrollArea content widget that keeps itself sized to its own
    layout's sizeHint, for a QScrollArea built with `setWidgetResizable(False)`.

    Verified live: Qt does NOT do this automatically for such a widget. A
    usage pill starts hidden and only gains its real (much wider) size once a
    reading arrives; without this, `_extras` stayed frozen at the narrower
    size it happened to have when it was last laid out, and its own QHBoxLayout
    crammed the newly-widened pill into that stale rect, overlapping its
    neighbour (reported live - two usage pills drawing on top of each other).
    Catching `QEvent.LayoutRequest` - the event Qt already sends this widget
    whenever ITS OWN layout invalidates - covers every cause of a size change
    (a pill's reading, a pill closed or reopened, a theme's font swap)
    without having to remember each call site."""

    def event(self, e):
        if e.type() == QEvent.Type.LayoutRequest:
            # The MINIMUM is the belt to `adjustSize`'s braces. Resizing to
            # the sizeHint is a one-shot: anything that sizes this widget
            # afterwards (a scroll area rebuilding its layout, a future caller
            # that means well) can still leave it narrower than the row it
            # holds, and then the pills at its right-hand end are simply cut
            # off by its edge - the shape of the overlap bug this class was
            # written for. `resize()` and `setGeometry()` are both clamped to
            # `minimumWidth`, so pinning it to the row's real width takes that
            # state off the table instead of relying on nobody reaching for
            # it. The WINDOW stays free to be narrower than the row, because
            # the scroll area's own minimum is capped separately (see
            # `_HWheelScrollArea.minimumSizeHint`) and the row just scrolls.
            lay = self.layout()
            if lay is not None:
                self.setMinimumWidth(lay.sizeHint().width())
            self.adjustSize()
            # ...and tell the scroll area, because the area's own sizeHint is
            # a function of THIS widget's (see `_HWheelScrollArea.sizeHint`).
            # Without this the row would keep whatever width the outer layout
            # gave it before the pill arrived and scroll instead of growing.
            host = self.parentWidget()
            while host is not None and not isinstance(host, QScrollArea):
                host = host.parentWidget()
            if host is not None:
                host.updateGeometry()
        return super().event(e)


class _HWheelScrollArea(QScrollArea):
    """A QScrollArea whose ordinary (vertical) mouse wheel scrolls this row
    HORIZONTALLY. There is no vertical scrollbar here - the row is one line
    tall - so the plain wheel gesture would otherwise do nothing at all,
    leaving a 10px scrollbar handle as the ONLY way to reach whatever scrolled
    out of view (reported live as controls simply "disappearing"). Just
    hovering the row and scrolling reaches them instead, no precision
    drag-and-hunt required.

    It also ASKS FOR ITS CONTENT'S FULL WIDTH, which is the whole point of
    putting the row in a scroll area rather than a plain widget and is the one
    thing the first cut of this got wrong. `QAbstractScrollArea.sizeHint()` is
    a SMALL CONSTANT that has nothing to do with what is inside it (measured:
    468px whatever the row's real 1860px content), so with a bare stretch
    holding the layout's slack, EVERY pixel of a wider window went to that
    stretch and this row stayed frozen at 468px - identically on a 1280px
    laptop and a 3440px ultrawide. Reported live on a 1440p monitor as most of
    the top bar's controls simply being gone, behind a permanent scrollbar
    that looked like a stray divider. (The row carried every settings control
    then; it holds only the usage pills and their picker now, which is what
    the Options popup was for - but four pills at their real widths still
    outrun a laptop's spare bar width, so all of this still applies.)

    So `sizeHint` reports the content's natural width and `minimumSizeHint`
    stays small. A QHBoxLayout satisfies size HINTS before handing anything to
    a stretch, so the row now gets its full width whenever the window can
    afford it and the bar's own `addStretch(1)` absorbs the slack, keeping the
    cluster right-aligned exactly as it was before the scroll area existed.
    When the window cannot afford it, the layout shrinks towards minimums -
    the stretch to nothing first, then this row, which grows its scrollbar.
    That is what keeps the WINDOW's minimum width a small constant instead of
    the sum of everything the bar can show."""

    def sizeHint(self):
        hint = super().sizeHint()
        content = self.widget()
        if content is not None:
            hint.setWidth(max(content.sizeHint().width(),
                              content.minimumSizeHint().width()))
        return hint

    def minimumSizeHint(self):
        # deliberately NOT the content's: this is the number that decides how
        # narrow the whole window may be
        hint = super().minimumSizeHint()
        hint.setWidth(min(hint.width(), _EXTRAS_MIN_W))
        return hint

    def wheelEvent(self, event) -> None:
        delta = event.angleDelta().y() or event.angleDelta().x()
        if delta:
            bar = self.horizontalScrollBar()
            bar.setValue(bar.value() - delta)
            event.accept()
        else:
            super().wheelEvent(event)


class _FontComboBox(DropDownComboBox):
    """The Terminal font dropdown. `stepping` is True while the wheel or a
    key on the closed box changes the pick, which QComboBox does for every
    enabled item, "Load a custom font..." included. A key in the open list
    goes to the list, not here, so a pick made there never counts as a
    step."""

    stepping = False

    def wheelEvent(self, event) -> None:
        self.stepping = True
        try:
            super().wheelEvent(event)
        finally:
            self.stepping = False

    def keyPressEvent(self, event) -> None:
        self.stepping = True
        try:
            super().keyPressEvent(event)
        finally:
            self.stepping = False


class TopBar(QFrame):
    sidebarToggleClicked = Signal()
    globalFontDelta = Signal(int)
    themeChanged = Signal(str)   # theme id
    terminalFontChanged = Signal(str)   # ui_theme.terminal_fonts() id
    customFontRequested = Signal()      # the "Load a custom font" item
    letterSpacingDelta = Signal(int)    # -1 / +1 px between letters
    soundToggled = Signal(bool)  # question chime enabled/muted
    replySoundToggled = Signal(bool)  # reply-finished chime enabled/muted
    # the chime rows' note-button menu, each carrying the chime kind
    # (chime.QUESTION / chime.REPLY). TopBar only asks; MainWindow opens the
    # file dialog, copies the file and persists it.
    chimeSoundChooseRequested = Signal(str)
    chimeSoundResetRequested = Signal(str)
    chimePreviewRequested = Signal(str)
    # show/hide ONE usage readout: (tracker key, wanted). One signal for both
    # affordances - the X on a pill and the + menu - so the two controls of the
    # same preference can never disagree.
    usageTrackerToggled = Signal(str, bool)
    # should Claude agents run the classic renderer, so their scrollback (and
    # therefore the terminal scrollbar and its prompt milestones) is ours?
    terminalScrollbackToggled = Signal(bool)
    taskbarBadgeToggled = Signal(bool)     # show/hide the taskbar count overlay
    usageLeftToggled = Signal(bool)        # usage pills say "% left", not "% used"
    usageCompactToggled = Signal(bool)     # short usage pills, number in the ring
    replyStampsToggled = Signal(bool)      # date/time under each finished reply
    cacheMarksToggled = Signal(bool)       # prompt cache icon on Claude cards
    tooltipsToggled = Signal(bool)         # hover tooltips, app-wide
    boldWordStartsToggled = Signal(bool)   # first half of each word in bold
    wordStrengthDelta = Signal(int)        # -1 / +1 Contrast level
    # install newer Claude Code / agy CLIs at the NEXT startup, before any
    # agent launches (the only moment those binaries are not locked)
    autoUpdateToggled = Signal(bool)
    # "Update AI Hive in the background": the hourly check that installs a
    # newer AI Hive while the app runs (MainWindow.start_app_update_checks)
    appAutoUpdateToggled = Signal(bool)
    workspaceAutoSyncToggled = Signal(bool)
    # "Keep the PC awake": no idle sleep, dark screen or lock while AI Hive
    # runs (MainWindow._apply_keep_awake, app/keep_awake.py)
    keepAwakeToggled = Signal(bool)
    # "Lanes in every workspace": does every new agent start with Own lane
    agentLanesToggled = Signal(bool)
    githubTestsToggled = Signal(bool)
    testPcToggled = Signal(bool)
    testPcSetupRequested = Signal()        # Options > Agents > Test PC
    # "Confirm Ship finished lanes": ask before typing the request (True)
    shipConfirmToggled = Signal(bool)
    # "Confirm Close merged agents": ask before closing them (True)
    closeMergedConfirmToggled = Signal(bool)
    # Free up RAM: "Sleep inactive agents", its hours, and "Sleep inactive
    # at startup" (MainWindow._sleep_tick, autostart_active_workspace)
    sleepIdleToggled = Signal(bool)
    sleepHoursChanged = Signal(int)
    sleepAtStartupToggled = Signal(bool)
    # the down-arrow button: open the Updates panel (the install-method control
    # and the startup-check checkbox live there, so the bar gains no button)
    updatesPanelRequested = Signal()
    autoContinueToggled = Signal(bool)     # resume cut-off agents at the reset
    startupRecoveryToggled = Signal(bool)  # recover cut-off agents on startup
    usageRefreshRequested = Signal()       # user clicked the readout
    # user right-clicked a readout: (its tracker key, global QPoint)
    usageAccountMenuRequested = Signal(str, object)
    searchClicked = Signal()               # search the conversations
    eventLogClicked = Signal()             # open the event log window
    savedPromptsClicked = Signal()         # open the Saved prompts window
    fullscreenToggled = Signal()           # the Options switch twin of F11
    appUpdateClicked = Signal()            # check for / show an AI Hive update
    shortcutsHelpRequested = Signal()      # Options > Help > Keyboard shortcuts
    accountsRequested = Signal()           # Options > Agents > Accounts

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("TopBar")
        self.setFixedHeight(42)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 0, 8, 0)
        lay.setSpacing(8)

        self.toggle_btn = SidebarToggleButton(self)
        self.toggle_btn.setObjectName("SidebarToggle")
        self.toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.toggle_btn.clicked.connect(self.sidebarToggleClicked)

        self._logo = LogoRoundel(self)  # gilt roundel in illuminated themes, ⬡ else
        self._logo.setObjectName("Logo")
        self._name = QLabel("AI Hive", self)
        self._name.setObjectName("AppName")
        self._version = QLabel(f"v{__version__}", self)
        self._version.setObjectName("VersionBadge")
        self.app_update_btn = RefreshGlyphButton(self)
        self.app_update_btn.setObjectName("AppUpdateBtn")
        self.app_update_btn.setAccessibleName("Check for AI Hive updates")
        # as tall as the 42px bar allows while keeping 4px clear above and
        # below, so the hover frame never touches the bar's gilt bottom rule
        self.app_update_btn.setFixedHeight(self.APP_UPDATE_BTN_SIDE)
        self.app_update_btn.setMinimumWidth(self.APP_UPDATE_BTN_SIDE)
        self.app_update_btn.clicked.connect(self.appUpdateClicked)
        self.set_app_update_state()

        def font_btn(text, tip, delta):
            b = QToolButton(self)
            b.setText(text)
            b.setToolTip(tip)
            b.setObjectName("GlobalFontBtn")
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda: self.globalFontDelta.emit(delta))
            return b

        self.font_dec_btn = font_btn("A−", "Decrease font size (all agents)",
                                     -1)
        self.font_inc_btn = font_btn("A+", "Increase font size (all agents)", +1)

        # "Terminal font" and "Letter spacing": the agent terminals' family
        # and the extra px between their letters, for every agent at once.
        # A per-agent font size stays that agent's own.
        self.terminal_font_select = _FontComboBox(self)
        self.terminal_font_select.setObjectName("TerminalFontSelect")
        self.terminal_font_select.setCursor(Qt.CursorShape.PointingHandCursor)
        self.terminal_font_select.setToolTip(
            "The font of the agent terminals. Default keeps Consolas, as "
            "before. Theme font uses the skin's own terminal font, Share "
            "Tech Mono in Adeptus Mechanicus. OpenDyslexic Mono is drawn "
            "for dyslexic readers, Atkinson Hyperlegible Mono for low vision. "
            "Load a custom font adds your own .ttf, .otf or .ttc file.")
        self._font_pick = ui_theme.TERMINAL_FONT
        self.fill_terminal_fonts()
        self.terminal_font_select.currentIndexChanged.connect(
            self._on_terminal_font_picked)

        def step_btn(text, tip, signal, delta):
            b = QToolButton(self)
            b.setText(text)
            b.setToolTip(tip)
            b.setObjectName("GlobalFontBtn")
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda: signal.emit(delta))
            return b

        self.letter_dec_btn = step_btn(
            "−", "Less space between letters", self.letterSpacingDelta, -1)
        self.letter_inc_btn = step_btn(
            "+", "More space between letters", self.letterSpacingDelta, +1)
        self.letter_px_label = QLabel(self)
        self.letter_px_label.setObjectName("OptionsRowLabel")
        self.letter_px_label.setToolTip(
            "Extra space between the letters in the agent terminals, 0 to "
            f"{ui_theme.MAX_LETTER_PX} px. Wider spacing helps some dyslexic "
            "readers.")
        self.set_letter_spacing(ui_theme.TERMINAL_LETTER_PX)

        # Every switch below is one row of the Options panel: a plain-words
        # label (icon + name) on the left, an actual track-and-thumb
        # `ToggleSwitch` on the right — green/slid-right when armed, grey/
        # slid-left when off. This replaced a whole-row button carrying an
        # LED glyph in its own text: it read as a clickable link rather than
        # a switch (reported live), and a real switch says on/off in a shape
        # everyone already recognizes without reading the row at all.
        # `ToggleSwitch` mirrors `QAbstractButton`'s API (`isChecked`,
        # `setChecked`, `click`, `clicked`), so every caller below is
        # unchanged beyond the type.

        def toggle_label(icon: str) -> OptionLabel:
            # the caption text is set by each row's `_refresh_*`
            return OptionLabel(icon, "", self)

        # notification-chime mute toggle: rings when an agent raises "?"
        # (settles on a question). The bell glyph carries the state too.
        self._sound_on = True
        self.sound_label = toggle_label(op.ICON_BELL)
        self.sound_btn = ToggleSwitch(self)
        self.sound_btn.clicked.connect(self._on_sound_clicked)
        self._refresh_sound_btn()

        # reply-finished chime: the second, rising-then-held sound, for "an
        # agent finished what you asked". OFF by default, since a busy hive
        # finishes replies far more often than it asks questions.
        self._reply_sound_on = False
        self.reply_sound_label = toggle_label(op.ICON_BELL)
        self.reply_sound_btn = ToggleSwitch(self)
        self.reply_sound_btn.clicked.connect(self._on_reply_sound_clicked)
        self._refresh_reply_sound_btn()

        # ...and a note button beside each of those two switches, for picking
        # the user's own sound. The file name behind each (empty = built-in)
        # is only for the tooltips; MainWindow owns the real path.
        self._custom_sound_names = {chime.QUESTION: "", chime.REPLY: ""}
        self.chime_sound_btns = {}
        for kind in chime.KINDS:
            btn = QToolButton(self)
            btn.setObjectName("OptionsAction")
            btn.setProperty("compact", True)
            btn.setFixedHeight(18)
            btn.setText("♪")
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(
                lambda _c=False, k=kind: self._open_chime_sound_menu(k))
            self.chime_sound_btns[kind] = btn
        self._refresh_chime_sound_btns()

        # taskbar working-count overlay toggle. Sits next to the chime because
        # both are the same kind of thing: a signal that reaches the user when
        # the window is NOT the one they are looking at.
        self._taskbar_badge = True
        self.taskbar_label = toggle_label(op.ICON_TASKBAR)
        self.taskbar_btn = ToggleSwitch(self)
        self.taskbar_btn.clicked.connect(self._on_taskbar_clicked)
        self._refresh_taskbar_btn()

        # startup CLI auto-update. Default OFF and one click to arm, like the
        # two recovery switches: it mutates installed software unattended, so
        # it is the user's decision, made once and persisted.
        self._auto_update = False
        self._install_state = ""
        self.auto_update_label = toggle_label(op.ICON_DOWNLOAD)
        self.auto_update_btn = ToggleSwitch(self)
        self.auto_update_btn.clicked.connect(self._on_auto_update_clicked)
        self._refresh_auto_update_btn()

        # AI Hive's own background update. Default ON: the launch stopped
        # pulling from GitHub, so this is what keeps a clone current, and it
        # never runs before the window is up.
        self._app_auto_update = True
        self.app_auto_update_label = toggle_label(op.ICON_UPDATE)
        self.app_auto_update_btn = ToggleSwitch(self)
        self.app_auto_update_btn.clicked.connect(
            self._on_app_auto_update_clicked)
        self._refresh_app_auto_update_btn()

        # "Sync workspaces with GitHub at launch". Default OFF: it moves the
        # user's project folders forward unattended, so the user arms it.
        self._workspace_auto_sync = False
        self.workspace_auto_sync_label = toggle_label(op.ICON_SYNC)
        self.workspace_auto_sync_btn = ToggleSwitch(self)
        self.workspace_auto_sync_btn.clicked.connect(
            self._on_workspace_auto_sync_clicked)
        self._refresh_workspace_auto_sync_btn()

        # "Keep the PC awake". Default OFF: it changes how the whole machine
        # behaves, so the user arms it.
        self._keep_awake = False
        self.keep_awake_label = toggle_label(op.ICON_COFFEE)
        self.keep_awake_btn = ToggleSwitch(self)
        self.keep_awake_btn.clicked.connect(self._on_keep_awake_clicked)
        self._refresh_keep_awake_btn()

        # "Lanes in every workspace". Default OFF: armed, it ticks "Own lane" for every new
        # Claude agent in every git workspace, so it is the user's decision,
        # made once and persisted. Each workspace has its own toggle too.
        self._agent_lanes = False
        self.agent_lanes_label = toggle_label(op.ICON_BRANCH)
        self.agent_lanes_btn = ToggleSwitch(self)
        self.agent_lanes_btn.clicked.connect(self._on_agent_lanes_clicked)
        self._refresh_agent_lanes_btn()

        # "GitHub tests in every workspace" (app/github_tests.py). Default
        # OFF: it puts unfinished work on GitHub.
        self._github_tests = False
        self.github_tests_label = toggle_label(op.ICON_CLOUD)
        self.github_tests_btn = ToggleSwitch(self)
        self.github_tests_btn.clicked.connect(self._on_github_tests_clicked)
        self.set_github_tests(False)

        # "Test PC" (widgets/test_pc.py). Default OFF. Turned on the first
        # time it opens the setup, and it goes on once that PC answered.
        self._test_pc_on = False
        self.test_pc_label = toggle_label(op.ICON_TEST_PC)
        self.test_pc_btn = ToggleSwitch(self)
        self.test_pc_btn.clicked.connect(self._on_test_pc_clicked)
        self.test_pc_setup_btn = QToolButton(self)
        self.test_pc_setup_btn.setObjectName("OptionsAction")
        self.test_pc_setup_btn.setText("Setup...")
        self.test_pc_setup_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.test_pc_setup_btn.clicked.connect(self.testPcSetupRequested)
        self.set_test_pc("", False)

        # "Confirm Ship finished lanes". Default ON. The dialog's "Don't ask
        # again" turns it off, and this switch is the way back.
        self._ship_confirm = True
        self.ship_confirm_label = toggle_label(op.ICON_SHIP)
        self.ship_confirm_btn = ToggleSwitch(self)
        self.ship_confirm_btn.clicked.connect(self._on_ship_confirm_clicked)
        self._refresh_ship_confirm_btn()

        # "Confirm Close merged agents": the same shape, its own switch, so
        # trusting one chip item never switches the other's dialog off.
        self._close_merged_confirm = True
        self.close_merged_confirm_label = toggle_label(op.ICON_CLOSE)
        self.close_merged_confirm_btn = ToggleSwitch(self)
        self.close_merged_confirm_btn.clicked.connect(
            self._on_close_merged_confirm_clicked)
        self._refresh_close_merged_confirm_btn()

        # Free up RAM. "Sleep inactive agents" stops an agent that has been
        # idle for the hours below, and its card resumes the conversation
        # on a click. Default OFF: it stops processes the user started.
        # "Sleep inactive at startup" only means something while the
        # first is on, so it and the hours show only then.
        self._sleep_idle = False
        self._sleep_hours = SLEEP_HOURS_DEFAULT
        self._sleep_at_startup = True
        self.sleep_idle_label = toggle_label(op.ICON_MOON)
        self.sleep_idle_btn = ToggleSwitch(self)
        self.sleep_idle_btn.clicked.connect(self._on_sleep_idle_clicked)

        def hours_btn(text, tip, delta):
            b = QToolButton(self)
            b.setText(text)
            b.setToolTip(tip)
            b.setObjectName("GlobalFontBtn")
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda: self._step_sleep_hours(delta))
            return b

        self.sleep_hours_dec_btn = hours_btn(
            "−", "Put agents to sleep sooner", -1)
        self.sleep_hours_inc_btn = hours_btn(
            "+", "Let agents stay idle longer before they sleep", +1)
        self.sleep_hours_label = QLabel(self)
        self.sleep_hours_label.setObjectName("OptionsRowLabel")
        self.sleep_hours_label.setToolTip(
            "Hours without activity before an agent is put to sleep, 1 to "
            f"{SLEEP_HOURS_MAX}. Activity is a reply it prints, a key you "
            "type into it, or a start. Looking at an agent is not.")
        self.sleep_startup_label = toggle_label(op.ICON_LOCK)
        self.sleep_startup_btn = ToggleSwitch(self)
        self.sleep_startup_btn.clicked.connect(
            self._on_sleep_startup_clicked)
        self._refresh_sleep_btns()

        # The everything-about-updates door. Separate from the switch above
        # because the two do different things: one arms the startup gate, the
        # other opens the install-method control. Its tooltip names the
        # detected install method (`note_install_state`), and the Updates
        # panel behind it states it in full.
        self.updates_manage_btn = QToolButton(self)
        self.updates_manage_btn.setObjectName("OptionsAction")
        self.updates_manage_btn.setText("Manage...")
        self._refresh_updates_manage_tip()
        self.updates_manage_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.updates_manage_btn.clicked.connect(self.updatesPanelRequested)

        # ...and the quiet report from the LAST gated startup. Hidden unless
        # something needs saying (an update that could not apply), never a
        # chime: it answers "why am I still seeing the update banner?" without
        # interrupting, the same principle as the usage badge's can't-read pill.
        # It lives inside the panel, so `note_update_pending` also lights the
        # Options button: a warning nobody can see is not a warning.
        self.update_pill = QLabel("", self)
        self.update_pill.setObjectName("UpdatePill")
        self.update_pill.setVisible(False)

        # The usage readouts: "21% used, resets in 1h20m at 14:49". All
        # start hidden and EMPTY - no cached figure is ever painted (see
        # `MainWindow.start_usage_polling`), so a pill appears when polling puts
        # it into its loading state and stays only while it has something to
        # say and the user wants it.
        self.usage_badge = PlanUsageBadge(self, window="five_hour")
        self.usage_weekly_badge = PlanUsageBadge(self, window="weekly")
        self._scrollback_wanted = True  # AI Hive owns the terminal scrollback

        # Gemini rate-limit usage readout (5-hour limit and weekly limit pills)
        from .gemini_usage_badge import GeminiUsageBadge
        self.gemini_badge = GeminiUsageBadge(self, window="five_hour")
        self.gemini_weekly_badge = GeminiUsageBadge(self, window="weekly")
        from .codex_usage_badge import CodexUsageBadge
        self.codex_badge = CodexUsageBadge(self)
        self.codex_secondary_badge = CodexUsageBadge(self, secondary=True)
        from .grok_usage_badge import GrokUsageBadge
        self.grok_badge = GrokUsageBadge(self)
        self.grok_secondary_badge = GrokUsageBadge(self, secondary=True)
        from .muse_usage_badge import MuseUsageBadge
        self.muse_badge = MuseUsageBadge(self)
        self.muse_secondary_badge = MuseUsageBadge(self, secondary=True)

        self._usage_pills = {
            "claude_five_hour": self.usage_badge,
            "claude_weekly": self.usage_weekly_badge,
            "gemini_five_hour": self.gemini_badge,
            "gemini_weekly": self.gemini_weekly_badge,
            "codex_five_hour": self.codex_badge,
            "codex_secondary": self.codex_secondary_badge,
            "grok_primary": self.grok_badge,
            "grok_secondary": self.grok_secondary_badge,
            "muse_primary": self.muse_badge,
            "muse_secondary": self.muse_secondary_badge,
        }
        self._trackers = dict(DEFAULT_USAGE_TRACKERS)
        # "Show usage left": every pill states what remains instead of what
        # is spent. Default OFF, the wording the pills always had.
        self._usage_left = False
        self.usage_left_label = toggle_label(op.ICON_PIE)
        self.usage_left_btn = ToggleSwitch(self)
        self.usage_left_btn.clicked.connect(self._on_usage_left_clicked)
        self._refresh_usage_left_btn()
        # "Compact usage pills": percent in the ring, window and countdown
        # beside it, for a bar too narrow for the sentences. Default OFF.
        self._usage_compact = False
        self.usage_compact_label = toggle_label(op.ICON_SHRINK)
        self.usage_compact_btn = ToggleSwitch(self)
        self.usage_compact_btn.clicked.connect(self._on_usage_compact_clicked)
        self._refresh_usage_compact_btn()
        # "Reply times": the date and time each finished reply is stamped with,
        # drawn inside every terminal. Default ON, the way it has always been.
        self._reply_stamps = True
        self.reply_stamps_label = toggle_label(op.ICON_CLOCK)
        self.reply_stamps_btn = ToggleSwitch(self)
        self.reply_stamps_btn.clicked.connect(self._on_reply_stamps_clicked)
        self._refresh_reply_stamps_btn()
        # "Cache status": the icon beside a Claude card's context badge that
        # says whether the conversation is still cached. Default ON.
        self._cache_marks = True
        self.cache_marks_label = toggle_label(op.ICON_BOX)
        self.cache_marks_btn = ToggleSwitch(self)
        self.cache_marks_btn.clicked.connect(self._on_cache_marks_clicked)
        self._refresh_cache_marks_btn()
        # "Fullscreen": the same toggle as F11, for whoever looks for it in
        # the menu. MainWindow's FullscreenController reflects its state.
        self._fullscreen = False
        self.fullscreen_label = toggle_label(op.ICON_FULLSCREEN)
        self.fullscreen_btn = ToggleSwitch(self)
        self.fullscreen_btn.clicked.connect(self._on_fullscreen_clicked)
        self._refresh_fullscreen_btn()
        # "Tooltips": the hover explanations on nearly every control. Default
        # ON. The switch is read by `app.tooltips`, which every tooltip goes
        # through, so one flag silences all of them.
        self._tooltips = True
        self.tooltips_label = toggle_label(op.ICON_MESSAGE)
        self.tooltips_btn = ToggleSwitch(self)
        self.tooltips_btn.clicked.connect(self._on_tooltips_clicked)
        self._refresh_tooltips_btn()
        # "Bionic reading": every terminal draws the first half of each
        # prose word in bold (TerminalView._word_starts_enabled). Default
        # OFF, an opt-in comfort setting.
        self._bold_word_starts = False
        self.bold_word_starts_label = toggle_label(op.ICON_BOOK)
        self.bold_word_starts_btn = ToggleSwitch(self)
        self.bold_word_starts_btn.clicked.connect(
            self._on_bold_word_starts_clicked)
        self._refresh_bold_word_starts_btn()
        # "Contrast": how far the bold start of each word stands out from
        # the rest of it, 1 to len(WORD_STRENGTHS). The row shows only while
        # Bionic reading is on. MainWindow keeps a level per terminal font,
        # since every font's Bold sits at its own distance from Regular.

        self.word_strength_dec_btn = step_btn(
            "−", "Less contrast between the bold start and the rest of "
            "each word", self.wordStrengthDelta, -1)
        self.word_strength_inc_btn = step_btn(
            "+", "More contrast between the bold start and the rest of "
            "each word", self.wordStrengthDelta, +1)
        self.word_strength_label = QLabel(self)
        self.word_strength_label.setObjectName("OptionsRowLabel")
        self.word_strength_label.setToolTip(
            "How far the bold start of each word stands out from the rest "
            f"of it, 1 to {len(WORD_STRENGTHS)}. 1 is the font's plain "
            "bold. Higher levels thicken the start and fade the rest. "
            "Each terminal font keeps its own level.")
        self.set_word_strength(DEFAULT_WORD_STRENGTH)
        for key, pill in self._usage_pills.items():
            pill.setVisible(False)
            pill.refreshRequested.connect(self.usageRefreshRequested)
            pill.accountMenuRequested.connect(
                lambda pos, k=key: self.usageAccountMenuRequested.emit(k, pos))
            pill.closeRequested.connect(
                lambda k=key: self.usageTrackerToggled.emit(k, False))

        # The pill picker, immediately RIGHT of the readouts it governs. It is
        # the ONLY way back once a pill has been closed, so it is never hidden:
        # not by a missing reading, not by every tracker being off, and (unlike
        # the two recovery switches) not by `set_recovery_available` either - a
        # machine with no Claude login still has Gemini pills to manage.
        self.usage_add_btn = PlusButton(self)
        self.usage_add_btn.setObjectName("UsageTrackerAdd")
        self.usage_add_btn.setText("+")
        self.usage_add_btn.setToolTip("Choose which usage readouts to show")
        # square, at the height its old padded pill had, so the row does not
        # shift; the QSS drops the side padding that made it wide
        self.usage_add_btn.setFixedSize(self.USAGE_ADD_BTN_SIDE,
                                        self.USAGE_ADD_BTN_SIDE)
        self.usage_add_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.usage_add_btn.clicked.connect(self._open_tracker_menu)

        # The two auto-recovery switches. Both act on agents the plan limit cut
        # off; they differ only in WHEN the cut-off is discovered - on opening
        # the app, or while it runs. They decide whether unattended work
        # resumes, which is why "will my work resume by itself?" has to be
        # answerable at a glance from the switch alone, not a border colour.
        self._startup_recovery = True
        self._auto_continue = True
        self.recover_label = toggle_label(op.ICON_POWER)
        self.recover_btn = ToggleSwitch(self)
        self.recover_btn.clicked.connect(self._on_recover_clicked)
        self.resume_label = toggle_label(op.ICON_REFRESH)
        self.resume_btn = ToggleSwitch(self)
        self.resume_btn.clicked.connect(self._on_resume_clicked)
        self._refresh_recovery_btns()

        # skin selector (Winamp-style): swaps the whole chrome palette live
        self.theme_select = DropDownComboBox(self)
        self.theme_select.setObjectName("ThemeSelect")
        self.theme_select.setToolTip("Theme")
        self.theme_select.setCursor(Qt.CursorShape.PointingHandCursor)
        for tid, theme in ui_theme.THEMES.items():
            self.theme_select.addItem(theme.name, tid)
        self.theme_select.currentIndexChanged.connect(
            lambda _i: self.themeChanged.emit(self.theme_select.currentData()))

        # ---- the Options panel -------------------------------------------
        # Every setting that used to compete for room on the bar, stacked with
        # a label each. `TopBar` still constructs and drives all of these; the
        # panel supplies only the rows (see options_panel.py).
        self.options_panel = OptionsPanel(self)
        self.options_panel.add_section("Automation")
        self.options_panel.add_switch_row(self.recover_label, self.recover_btn)
        self.options_panel.add_switch_row(self.resume_label, self.resume_btn)
        self.options_panel.add_switch_row(self.keep_awake_label,
                                          self.keep_awake_btn)
        self.options_panel.add_switch_row(
            self.sound_label, self.sound_btn,
            self.chime_sound_btns[chime.QUESTION])
        self.options_panel.add_switch_row(
            self.reply_sound_label, self.reply_sound_btn,
            self.chime_sound_btns[chime.REPLY])
        self.options_panel.add_switch_row(self.usage_left_label,
                                          self.usage_left_btn)
        self.options_panel.add_switch_row(self.usage_compact_label,
                                          self.usage_compact_btn)
        self.options_panel.add_switch_row(self.taskbar_label, self.taskbar_btn)
        self.options_panel.add_switch_row(self.app_auto_update_label,
                                          self.app_auto_update_btn)
        self.options_panel.add_switch_row(self.workspace_auto_sync_label,
                                          self.workspace_auto_sync_btn)
        self.options_panel.add_switch_row(self.auto_update_label,
                                          self.auto_update_btn)
        self.options_panel.add_row("", self.update_pill,
                                   self.updates_manage_btn)
        self.options_panel.add_separator()
        self.options_panel.add_section("Agents")
        self.options_panel.add_switch_row(self.agent_lanes_label,
                                          self.agent_lanes_btn)
        self.options_panel.add_switch_row(self.github_tests_label,
                                          self.github_tests_btn)
        self.options_panel.add_switch_row(
            self.test_pc_label, self.test_pc_btn, self.test_pc_setup_btn)
        self.options_panel.add_switch_row(self.ship_confirm_label,
                                          self.ship_confirm_btn)
        self.options_panel.add_switch_row(self.close_merged_confirm_label,
                                          self.close_merged_confirm_btn)
        self.accounts_btn = QToolButton(self)
        self.accounts_btn.setObjectName("OptionsAction")
        self.accounts_btn.setText("Manage...")
        self.accounts_btn.setToolTip(
            "Which AI CLIs are installed and signed in, and more than one "
            "login per provider to switch agents between")
        self.accounts_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.accounts_btn.clicked.connect(self.accountsRequested)
        self.options_panel.add_row("Accounts and Integrations",
                                   self.accounts_btn)
        # the right column: about as tall as the left with every row shown
        self.options_panel.add_column()
        self.options_panel.add_section("Free up RAM")
        self.options_panel.add_switch_row(self.sleep_idle_label,
                                          self.sleep_idle_btn)
        self._sleep_hours_row = self.options_panel.add_row(
            "Asleep after", self.sleep_hours_dec_btn,
            self.sleep_hours_label, self.sleep_hours_inc_btn)
        self._sleep_startup_row = self.options_panel.add_switch_row(
            self.sleep_startup_label, self.sleep_startup_btn)
        self._refresh_sleep_rows()
        self.options_panel.add_separator()
        self.options_panel.add_section("Appearance")
        self.options_panel.add_switch_row(self.fullscreen_label,
                                          self.fullscreen_btn)
        self.options_panel.add_switch_row(self.reply_stamps_label,
                                          self.reply_stamps_btn)
        self.options_panel.add_switch_row(self.cache_marks_label,
                                          self.cache_marks_btn)
        self.options_panel.add_switch_row(self.tooltips_label,
                                          self.tooltips_btn)
        self.options_panel.add_switch_row(self.bold_word_starts_label,
                                          self.bold_word_starts_btn)
        self._word_strength_row = self.options_panel.add_row(
            "Contrast", self.word_strength_dec_btn,
            self.word_strength_label, self.word_strength_inc_btn)
        self._refresh_word_strength_row()
        self.options_panel.add_row("Theme", self.theme_select)
        self.options_panel.add_row("Font size", self.font_dec_btn,
                                   self.font_inc_btn)
        self.options_panel.add_row("Terminal font", self.terminal_font_select)
        self.options_panel.add_row("Letter spacing", self.letter_dec_btn,
                                   self.letter_px_label, self.letter_inc_btn)
        self.options_panel.add_separator()
        self.options_panel.add_section("Help")
        self.shortcuts_btn = QToolButton(self)
        self.shortcuts_btn.setObjectName("OptionsAction")
        self.shortcuts_btn.setText("Show...")
        self.shortcuts_btn.setToolTip("Every keyboard shortcut AI Hive has")
        self.shortcuts_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.shortcuts_btn.clicked.connect(self.shortcutsHelpRequested)
        self.options_panel.add_row("Keyboard shortcuts", self.shortcuts_btn)

        self.options_btn = QToolButton(self)
        self.options_btn.setObjectName("OptionsBtn")
        # deliberately NOT the hamburger: it reads as "menu", and the far-left
        # `toggle_btn` once wore it for the sidebar. A gear says settings.
        self.options_btn.setText("⚙ Options")
        self.options_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.options_btn.clicked.connect(self._open_options)
        self._refresh_options_btn()

        self.search_btn = IconToolButton("search", self, text_height=True)
        self.search_btn.setObjectName("ConversationSearchBtn")
        self.search_btn.setToolTip("Search conversations (Ctrl+Shift+F)")
        self.search_btn.setAccessibleName("Search conversations")
        self.search_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.search_btn.clicked.connect(self.searchClicked)

        # the event log: every agent's prompts, questions, replies and limit
        # cut-offs across all workspaces. It counts the questions nobody has
        # answered yet, so a "?" in a workspace you are not looking at still
        # shows up here.
        self.log_btn = QToolButton(self)
        self.log_btn.setObjectName("EventLogBtn")
        self.log_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.log_btn.clicked.connect(self.eventLogClicked)
        self.set_log_attention(0)
        # saved prompts go to agents in any workspace, so their button sits
        # on the bar too
        self.prompts_btn = QToolButton(self)
        self.prompts_btn.setObjectName("PromptsBtn")
        self.prompts_btn.setText("\u270e Prompts")
        self.prompts_btn.setToolTip(
            "Saved prompts: messages you reuse, for one agent or several "
            "(Ctrl+Shift+P)")
        self.prompts_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.prompts_btn.clicked.connect(self.savedPromptsClicked)

        # The usage readouts are the one thing left on the bar that keeps
        # changing and is worth glancing at, so they stay - inside a scroll
        # area, because the pills at their real widths still outrun a laptop's
        # spare bar width. `QAbstractScrollArea.minimumSizeHint()` is a small
        # constant regardless of what is inside it (unlike a plain
        # QWidget-with-layout, whose minimum is the sum of every child's own
        # minimum), so the WINDOW is free to shrink; the row just grows a thin
        # horizontal scrollbar instead of forcing the window wider. Nothing is
        # reparented out of the visible tree: an earlier overflow popup did
        # that and both crashed (a QWidgetAction deletes its widget once
        # released from a menu) and broke every `pill.isVisible()` check in the
        # smoke suite. The Options panel sidesteps that trap by holding its
        # widgets permanently rather than borrowing them per click.
        self._extras = _AutoSizingScrollContent(self)
        self._extras.setObjectName("TopBarExtras")
        extras_lay = QHBoxLayout(self._extras)
        extras_lay.setContentsMargins(0, 0, 0, 0)
        extras_lay.setSpacing(8)
        # The pills and their picker are ONE group and sit on the layout's own
        # spacing with nothing added between them, which reads as one readout
        # with a control rather than unrelated widgets.
        extras_lay.addWidget(self.usage_badge)
        extras_lay.addWidget(self.usage_weekly_badge)
        extras_lay.addWidget(self.gemini_badge)
        extras_lay.addWidget(self.gemini_weekly_badge)
        extras_lay.addWidget(self.codex_badge)
        extras_lay.addWidget(self.codex_secondary_badge)
        extras_lay.addWidget(self.grok_badge)
        extras_lay.addWidget(self.grok_secondary_badge)
        extras_lay.addWidget(self.muse_badge)
        extras_lay.addWidget(self.muse_secondary_badge)
        extras_lay.addWidget(self.usage_add_btn)

        self._extras_scroll = _HWheelScrollArea(self)
        self._extras_scroll.setObjectName("TopBarExtrasScroll")
        self._extras_scroll.setWidget(self._extras)
        self._extras_scroll.setWidgetResizable(False)
        self._extras_scroll.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        self._extras_scroll.setFixedHeight(42)
        self._extras_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._extras_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._extras_scroll.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        # Transparent so it reads as part of the bar, not a separate panel.
        # Scoped by object name rather than left selector-less so it cannot
        # reach the row's own scrollbar as this grows; the themed groove and
        # handle come from `build_qss` and the row must not fight them.
        self._extras_scroll.setStyleSheet(
            "#TopBarExtrasScroll { background: transparent; border: none; }")
        self._extras_scroll.viewport().setStyleSheet("background: transparent;")

        lay.addWidget(self.toggle_btn)
        lay.addWidget(self._logo)
        lay.addWidget(self._name)
        lay.addWidget(self._version)
        lay.addWidget(self.app_update_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        lay.addSpacing(12)
        # A bare stretch keeps the identity block left-anchored and the extras
        # row does NOT get one, which only works because
        # `_HWheelScrollArea.sizeHint()` reports the row's real content width:
        # a QHBoxLayout satisfies size hints first and only then hands the
        # leftover to the stretch, so the row gets every pill it can afford
        # and the stretch absorbs what remains. Giving the stretch to the row
        # instead would left-anchor the whole cluster against the identity
        # block and leave the gap on the right, beside Options.
        lay.addStretch(1)
        lay.addWidget(self._extras_scroll)
        lay.addSpacing(8)
        lay.addWidget(self.prompts_btn)
        lay.addWidget(self.search_btn)
        lay.addWidget(self.log_btn)
        lay.addWidget(self.options_btn)

    def _open_options(self) -> None:
        self.options_panel.toggle_under(self.options_btn)

    def set_identity_visible(self, visible: bool) -> None:
        """Show or hide the left block: sidebar toggle, logo, name, version and the
        update button. F11 hides it while the bar floats in fullscreen."""
        for w in (self.toggle_btn, self._logo, self._name, self._version,
                  self.app_update_btn):
            w.setVisible(visible)

    APP_UPDATE_BTN_SIDE = 34
    USAGE_ADD_BTN_SIDE = 26
    APP_UPDATE_IDLE_TIP = "Check GitHub for a newer AI Hive"

    def set_app_update_state(self, text: str = "", tooltip: str = "",
                             attention: bool = False,
                             interactive: bool = True) -> None:
        """The button beside the version badge. No arguments is the idle
        refresh glyph (painted by `RefreshGlyphButton` when the text is
        empty); anything else is what the last check found. A
        non-interactive state is a notice, not a control: disabled, no hand
        cursor, and only the tooltip the caller passes."""
        btn = self.app_update_btn
        idle = not text
        btn.setText(text)
        btn.setToolTip(tooltip or (self.APP_UPDATE_IDLE_TIP if idle else ""))
        btn.setProperty("attention", bool(attention))
        btn.setEnabled(interactive)
        btn.setCursor(Qt.CursorShape.PointingHandCursor if interactive
                      else Qt.CursorShape.ArrowCursor)
        ui_theme.repolish(btn)

    def set_log_attention(self, open_questions: int) -> None:
        """The log button reads "Log", or "Log ? 2" while two agents are
        waiting on an answer."""
        n = max(0, int(open_questions))
        self.log_btn.setText("\u2630 Log" + (f"  ? {n}" if n else ""))
        tip = ("Event log: what every agent in every workspace did "
               "(Ctrl+Shift+L)")
        if n:
            tip += f"\n{n} question{'s' if n != 1 else ''} waiting for you"
        self.log_btn.setToolTip(tip)
        self.log_btn.setProperty("attention", bool(n))
        ui_theme.repolish(self.log_btn)

    def _refresh_options_btn(self) -> None:
        """The button names what is behind it, and LIGHTS UP when the update
        pill inside has something to report. That pill used to sit on the bar
        where it could not be missed; moving it into a panel without this would
        turn a warning into a secret."""
        pending = self.update_pill.text()
        self.options_btn.setToolTip(
            "Settings: auto-recovery, notifications, updates, theme and font "
            "size." + ("\n" + pending if pending else ""))
        self.options_btn.setProperty("attention", bool(pending))
        ui_theme.repolish(self.options_btn)

    def _on_sound_clicked(self) -> None:
        self.set_sound_enabled(not self._sound_on)
        self.soundToggled.emit(self._sound_on)

    def _on_reply_sound_clicked(self) -> None:
        self.set_reply_sound_enabled(not self._reply_sound_on)
        self.replySoundToggled.emit(self._reply_sound_on)

    def _on_taskbar_clicked(self) -> None:
        self.set_taskbar_badge(not self._taskbar_badge)
        self.taskbarBadgeToggled.emit(self._taskbar_badge)

    def set_taskbar_badge(self, on: bool) -> None:
        """Reflect the taskbar-overlay preference (no signal emitted)."""
        self._taskbar_badge = bool(on)
        self._refresh_taskbar_btn()

    def _refresh_taskbar_btn(self) -> None:
        self.taskbar_btn.setChecked(self._taskbar_badge)
        self.taskbar_label.setText("Taskbar count")
        tip = (
            "Taskbar count: ON. The taskbar icon carries a badge with the "
            "number of agents working, blue when one of them is waiting on a "
            "question, and nothing at all when the hive is idle.\n"
            "Click to turn off."
            if self._taskbar_badge else
            "Taskbar count: OFF. The taskbar icon stays plain, so you cannot "
            "tell from other apps whether agents are still working.\n"
            "Click to turn on.")
        self.taskbar_btn.setToolTip(tip)
        self.taskbar_label.setToolTip(tip)

    def _on_usage_left_clicked(self) -> None:
        self.set_usage_left(not self._usage_left)
        self.usageLeftToggled.emit(self._usage_left)

    def set_usage_left(self, on: bool) -> None:
        """Reflect the "Show usage left" switch onto itself and every usage
        pill (no signal emitted)."""
        self._usage_left = bool(on)
        self._refresh_usage_left_btn()
        for pill in self._usage_pills.values():
            pill.set_show_left(self._usage_left)

    def _refresh_usage_left_btn(self) -> None:
        self.usage_left_btn.setChecked(self._usage_left)
        self.usage_left_label.setText("Show usage left")
        tip = (
            "Show usage left: ON. Each usage pill counts down what remains of "
            "its window, \"Claude 79% left\", and its ring empties as you "
            "use it.\nClick to show the share used instead."
            if self._usage_left else
            "Show usage left: OFF. Each usage pill counts up what you have "
            "used of its window, \"Claude 21% used\".\n"
            "Click to show what is left instead.")
        self.usage_left_btn.setToolTip(tip)
        self.usage_left_label.setToolTip(tip)

    def _on_usage_compact_clicked(self) -> None:
        self.set_usage_compact(not self._usage_compact)
        self.usageCompactToggled.emit(self._usage_compact)

    def set_usage_compact(self, on: bool) -> None:
        """Reflect the "Compact usage pills" switch onto itself and every
        usage pill (no signal emitted)."""
        self._usage_compact = bool(on)
        self._refresh_usage_compact_btn()
        for pill in self._usage_pills.values():
            pill.set_compact(self._usage_compact)

    def _refresh_usage_compact_btn(self) -> None:
        self.usage_compact_btn.setChecked(self._usage_compact)
        self.usage_compact_label.setText("Compact usage pills")
        tip = (
            "Compact usage pills: ON. Each pill shows its percent inside the "
            "ring, then its window and the time to the reset, \"5h 1h20m\". "
            "The colour tells the providers apart, and hovering a pill shows "
            "the full line.\nClick for the full sentence on the bar."
            if self._usage_compact else
            "Compact usage pills: OFF. Each pill spells out its provider, "
            "percent and reset, \"5h Claude 21% used, resets in 1h20m at "
            "14:49\".\nClick for short pills that leave room on a small "
            "screen.")
        self.usage_compact_btn.setToolTip(tip)
        self.usage_compact_label.setToolTip(tip)

    def _on_reply_stamps_clicked(self) -> None:
        self.set_reply_stamps(not self._reply_stamps)
        self.replyStampsToggled.emit(self._reply_stamps)

    def set_reply_stamps(self, on: bool) -> None:
        """Reflect the "Reply times" switch (no signal emitted)."""
        self._reply_stamps = bool(on)
        self._refresh_reply_stamps_btn()

    def _refresh_reply_stamps_btn(self) -> None:
        self.reply_stamps_btn.setChecked(self._reply_stamps)
        self.reply_stamps_label.setText("Reply times")
        tip = (
            "Reply times: ON. Each finished reply in a Claude, Codex or "
            "Gemini terminal carries the date and time it ended, on the row "
            "under the reply.\nClick to hide them."
            if self._reply_stamps else
            "Reply times: OFF. Terminals show no date or time under finished "
            "replies. They are still tracked, so turning this on brings them "
            "back.\nClick to show them.")
        self.reply_stamps_btn.setToolTip(tip)
        self.reply_stamps_label.setToolTip(tip)

    def _on_cache_marks_clicked(self) -> None:
        self.set_cache_marks(not self._cache_marks)
        self.cacheMarksToggled.emit(self._cache_marks)

    def set_cache_marks(self, on: bool) -> None:
        """Reflect the "Cache status" switch (no signal emitted)."""
        self._cache_marks = bool(on)
        self._refresh_cache_marks_btn()

    def _refresh_cache_marks_btn(self) -> None:
        self.cache_marks_btn.setChecked(self._cache_marks)
        self.cache_marks_label.setText("Cache status")
        tip = (
            "Cache status: ON. A box beside each Claude agent's context "
            "percentage shows whether its conversation is still cached. A "
            "box with an X means it is not, so your next message re-reads "
            "the whole conversation and uses more of your limit.\n"
            "Click to hide the icon."
            if self._cache_marks else
            "Cache status: OFF. Claude agents don't show whether their "
            "conversation is still cached.\nClick to show an icon beside "
            "the context percentage.")
        self.cache_marks_btn.setToolTip(tip)
        self.cache_marks_label.setToolTip(tip)

    def _on_fullscreen_clicked(self) -> None:
        # the panel would float over a window that is changing size under
        # it, and entering moves this bar into the fullscreen overlay
        self.options_panel.hide()
        self.fullscreenToggled.emit()

    def set_fullscreen(self, on: bool) -> None:
        """Reflect the "Fullscreen" switch (no signal emitted)."""
        self._fullscreen = bool(on)
        self._refresh_fullscreen_btn()

    def _refresh_fullscreen_btn(self) -> None:
        self.fullscreen_btn.setChecked(self._fullscreen)
        self.fullscreen_label.setText("Fullscreen (F11)")
        tip = (
            "Fullscreen: ON. Only the agent grid shows. Rest the cursor on "
            "the top or left edge to bring the bars back.\n"
            "Click or press F11 to leave."
            if self._fullscreen else
            "Fullscreen: OFF.\nClick or press F11 to show only the agent "
            "grid.")
        self.fullscreen_btn.setToolTip(tip)
        self.fullscreen_label.setToolTip(tip)

    def _on_tooltips_clicked(self) -> None:
        self.set_tooltips(not self._tooltips)
        self.tooltipsToggled.emit(self._tooltips)

    def set_tooltips(self, on: bool) -> None:
        """Reflect the "Tooltips" switch (no signal emitted)."""
        self._tooltips = bool(on)
        self._refresh_tooltips_btn()

    def _refresh_tooltips_btn(self) -> None:
        self.tooltips_btn.setChecked(self._tooltips)
        self.tooltips_label.setText("Tooltips")
        tip = (
            "Tooltips: ON. Hovering a control explains what it does.\n"
            "Click to turn every tooltip off."
            if self._tooltips else
            "Tooltips: OFF. Hovering shows nothing.\n"
            "Click to turn the explanations back on.")
        self.tooltips_btn.setToolTip(tip)
        self.tooltips_label.setToolTip(tip)

    def _on_bold_word_starts_clicked(self) -> None:
        self.set_bold_word_starts(not self._bold_word_starts)
        self.boldWordStartsToggled.emit(self._bold_word_starts)

    def set_bold_word_starts(self, on: bool) -> None:
        """Reflect the "Bionic reading" switch (no signal emitted)."""
        self._bold_word_starts = bool(on)
        self._refresh_bold_word_starts_btn()
        self._refresh_word_strength_row()

    def _refresh_word_strength_row(self) -> None:
        """The Contrast row has nothing to adjust while Bionic reading is
        off, so it shows only when the switch is on."""
        self.options_panel.set_row_visible(self._word_strength_row,
                                           self._bold_word_starts)

    def _refresh_bold_word_starts_btn(self) -> None:
        self.bold_word_starts_btn.setChecked(self._bold_word_starts)
        self.bold_word_starts_label.setText("Bionic reading")
        # an opt-in comfort setting: the tests published so far show no
        # reading-speed gain, so the tip promises none
        why = (
            "The bold start gives the eye an anchor in each word, so the "
            "eye can jump from start to start and the mind fills in the "
            "rest. Some readers, people with dyslexia or ADHD among them, "
            "report that this keeps their place in a line. Studies have "
            "not shown a reading speed gain, so treat it as a comfort "
            "setting.")
        tip = (
            "Bionic reading: ON. The terminals draw the first half of each "
            "word in bold. Code, paths, links and the line you are typing "
            "keep their regular weight.\n" + why + "\nClick to turn it off."
            if self._bold_word_starts else
            "Bionic reading: OFF.\nClick to draw the first half of each "
            "word in the terminals in bold.\n" + why)
        self.bold_word_starts_btn.setToolTip(tip)
        self.bold_word_starts_label.setToolTip(tip)

    def _on_agent_lanes_clicked(self) -> None:
        self.set_agent_lanes(not self._agent_lanes)
        self.agentLanesToggled.emit(self._agent_lanes)

    def set_agent_lanes(self, on: bool) -> None:
        """Reflect the "Lanes in every workspace" switch (no signal)."""
        self._agent_lanes = bool(on)
        self._refresh_agent_lanes_btn()

    def _refresh_agent_lanes_btn(self) -> None:
        self.agent_lanes_btn.setChecked(self._agent_lanes)
        self.agent_lanes_label.setText("Lanes in every workspace")
        # "off" must read as safe for agents that already have a lane: the
        # switch sets the default for NEW agents only, and never moves,
        # deletes or silences an existing lane
        tip = (
            "Lanes in every workspace: ON. Every workspace's lanes toggle is "
            "forced on, and the New Agent dialog ticks Own lane for every new "
            "Claude agent in a git workspace: its own git worktree and "
            "branch, so agents cannot overwrite or reset each other's work. "
            "The dialog can still untick it.\n"
            "Click to turn off. Each workspace's own toggle decides again; "
            "existing lanes are never touched."
            if self._agent_lanes else
            "Lanes in every workspace: OFF. Each workspace's ⎇ Lanes toggle "
            "(in its header) decides whether its new agents get a lane. "
            "Existing lanes are never touched.\nClick to turn on.")
        self.agent_lanes_btn.setToolTip(tip)
        self.agent_lanes_label.setToolTip(tip)

    def _on_github_tests_clicked(self) -> None:
        # the window asks first and sets the switch to what was decided
        self.githubTestsToggled.emit(not self._github_tests)

    def github_tests_on(self) -> bool:
        """What the user confirmed: the switch itself already shows on while
        the question is open."""
        return self._github_tests

    def set_github_tests(self, on: bool) -> None:
        """Reflect "GitHub tests in every workspace" (no signal)."""
        self._github_tests = bool(on)
        self.github_tests_btn.setChecked(self._github_tests)
        self.github_tests_label.setText("GitHub tests in every workspace")
        tip = (
            "GitHub tests in every workspace: ON. Before an agent flags work "
            "in its lane as done, its review also runs the project's tests on "
            "GitHub, so they don't slow this PC down. A project without a "
            "test workflow is still tested on this PC.\n"
            "A workspace that tests on your test PC stays there.\n"
            "Click to turn off. Each workspace's own choice counts again."
            if self._github_tests else
            "GitHub tests in every workspace: OFF. Tests in each workspace's "
            "header decides where finished work is tested.\nClick to turn on everywhere. That puts unfinished work "
            "on GitHub while the tests run.")
        self.github_tests_btn.setToolTip(tip)
        self.github_tests_label.setToolTip(tip)

    def _on_test_pc_clicked(self) -> None:
        # the window sets the switch to what came of it
        self.testPcToggled.emit(not self._test_pc_on)

    def set_test_pc(self, name: str, on: bool) -> None:
        """Reflect the test PC (no signal): its name, "" before a setup, and
        whether it is switched on."""
        self._test_pc_on = bool(name and on)
        self.test_pc_btn.setChecked(self._test_pc_on)
        self.test_pc_label.setText(f"Test PC: {name}" if name else "Test PC")
        if self._test_pc_on:
            tip = (f"Test PC: ON. Tests in a workspace's header can send its "
                   f"tests to {name}, so they don't slow this PC down.\n"
                   f"Click to turn off. Those workspaces then test on this PC, "
                   f"and the setup stays saved.")
        elif name:
            tip = (f"Test PC: OFF. {name} stays set up, and nothing runs "
                   f"there.\nClick to turn on. The workspaces that tested "
                   f"there do again.")
        else:
            tip = ("Test PC: OFF. Agents' tests can run on another Windows "
                   "PC of yours, so they don't slow this one down.\nClick to "
                   "set it up, once. You still choose which workspaces use "
                   "it.")
        tip = f"<qt>{html.escape(tip)}</qt>".replace("\n", "<br>")
        self.test_pc_btn.setToolTip(tip)
        self.test_pc_label.setToolTip(tip)
        self.test_pc_setup_btn.setToolTip(
            "Set your test PC up, connect it again or forget it")

    def _on_ship_confirm_clicked(self) -> None:
        self.set_ship_confirm(not self._ship_confirm)
        self.shipConfirmToggled.emit(self._ship_confirm)

    def set_ship_confirm(self, on: bool) -> None:
        """Reflect the "Confirm Ship finished lanes" switch (no signal)."""
        self._ship_confirm = bool(on)
        self._refresh_ship_confirm_btn()

    def _refresh_ship_confirm_btn(self) -> None:
        self.ship_confirm_btn.setChecked(self._ship_confirm)
        self.ship_confirm_label.setText("Confirm Ship finished lanes")
        tip = (
            "Confirm Ship finished lanes: ON. Ship finished lanes on the "
            "integrator's chip lists the lanes and waits for your OK before "
            "it types the request.\nClick to ship on the click alone."
            if self._ship_confirm else
            "Confirm Ship finished lanes: OFF. Ship finished lanes types the "
            "request into the integrator as soon as you click it.\n"
            "Click to be asked first again.")
        self.ship_confirm_btn.setToolTip(tip)
        self.ship_confirm_label.setToolTip(tip)

    def _on_close_merged_confirm_clicked(self) -> None:
        self.set_close_merged_confirm(not self._close_merged_confirm)
        self.closeMergedConfirmToggled.emit(self._close_merged_confirm)

    def set_close_merged_confirm(self, on: bool) -> None:
        """Reflect the "Confirm Close merged agents" switch (no signal)."""
        self._close_merged_confirm = bool(on)
        self._refresh_close_merged_confirm_btn()

    def _refresh_close_merged_confirm_btn(self) -> None:
        self.close_merged_confirm_btn.setChecked(self._close_merged_confirm)
        self.close_merged_confirm_label.setText(
            "Confirm Close merged agents")
        tip = (
            "Confirm Close merged agents: ON. Close merged agents on the "
            "integrator's chip lists the agents and waits for your OK before "
            "it closes them.\nClick to close on the click alone."
            if self._close_merged_confirm else
            "Confirm Close merged agents: OFF. Close merged agents closes the "
            "merged agents and removes their lanes as soon as you click it.\n"
            "Click to be asked first again.")
        self.close_merged_confirm_btn.setToolTip(tip)
        self.close_merged_confirm_label.setToolTip(tip)

    def _on_sleep_idle_clicked(self) -> None:
        on = not self._sleep_idle
        if on and not self._sleep_at_startup:
            # turning sleep on starts its startup switch on, every time
            self.set_sleep_at_startup(True)
            self.sleepAtStartupToggled.emit(True)
        self.set_sleep_idle(on)
        self.sleepIdleToggled.emit(on)

    def _on_sleep_startup_clicked(self) -> None:
        self.set_sleep_at_startup(not self._sleep_at_startup)
        self.sleepAtStartupToggled.emit(self._sleep_at_startup)

    def _step_sleep_hours(self, delta: int) -> None:
        hours = max(1, min(SLEEP_HOURS_MAX, self._sleep_hours + delta))
        if hours != self._sleep_hours:
            self.set_sleep_hours(hours)
            self.sleepHoursChanged.emit(hours)

    def set_sleep_idle(self, on: bool) -> None:
        """Reflect "Sleep inactive agents" (no signal)."""
        self._sleep_idle = bool(on)
        self._refresh_sleep_btns()
        self._refresh_sleep_rows()

    def set_sleep_hours(self, hours: int) -> None:
        """Reflect the hours before an idle agent sleeps (no signal)."""
        self._sleep_hours = max(1, min(SLEEP_HOURS_MAX, int(hours)))
        self._refresh_sleep_btns()

    def set_sleep_at_startup(self, on: bool) -> None:
        """Reflect "Sleep inactive at startup" (no signal)."""
        self._sleep_at_startup = bool(on)
        self._refresh_sleep_btns()

    def _refresh_sleep_rows(self) -> None:
        # built after the switches, so the first refresh has no rows yet
        if hasattr(self, "_sleep_startup_row"):
            self.options_panel.set_row_visible(self._sleep_hours_row,
                                               self._sleep_idle)
            self.options_panel.set_row_visible(self._sleep_startup_row,
                                               self._sleep_idle)

    def _refresh_sleep_btns(self) -> None:
        hours = self._sleep_hours
        span = f"{hours} hour" + ("" if hours == 1 else "s")
        self.sleep_idle_btn.setChecked(self._sleep_idle)
        self.sleep_idle_label.setText("Sleep inactive agents")
        tip = (
            f"Sleep inactive agents: ON. An agent with no activity for {span} "
            "is stopped to give its memory back. Its card turns black with "
            "the conversation's summary, and a click resumes the same "
            "conversation. An agent that is working, asking you something, "
            "running a background command or background agent, or holding "
            "a scheduled message or a cron job is never put to sleep. A "
            "sleeping agent wakes on its own only "
            "when AI Hive has to type into it: Ship finished lanes into the "
            "integrator, or a message you scheduled for it.\nClick to turn "
            "off. Agents asleep now stay asleep until you click them, also "
            "after AI Hive is closed and opened again."
            if self._sleep_idle else
            "Sleep inactive agents: OFF. Every agent keeps running, and "
            "using memory, until you stop or close it.\nClick to stop agents "
            "that have been idle for a while. A click on the card brings "
            "the conversation back.")
        self.sleep_idle_btn.setToolTip(tip)
        self.sleep_idle_label.setToolTip(tip)
        self.sleep_hours_label.setText(f"{hours} h")
        self.sleep_hours_dec_btn.setEnabled(hours > 1)
        self.sleep_hours_inc_btn.setEnabled(hours < SLEEP_HOURS_MAX)
        self.sleep_startup_btn.setChecked(self._sleep_at_startup)
        self.sleep_startup_label.setText("Sleep inactive at startup")
        tip = (
            "Sleep inactive at startup: ON. When AI Hive opens, an agent "
            f"that was running but had no activity for {span} starts asleep "
            "instead of resuming. A click on its card resumes it.\nClick to "
            "resume every agent that was running."
            if self._sleep_at_startup else
            "Sleep inactive at startup: OFF. When AI Hive opens, every "
            "agent that was running resumes.\nClick to start the inactive "
            "ones asleep.")
        tip += (" An agent already asleep when AI Hive closed stays asleep "
                "either way, until you click it.")
        self.sleep_startup_btn.setToolTip(tip)
        self.sleep_startup_label.setToolTip(tip)

    def _on_auto_update_clicked(self) -> None:
        """Arm or disarm the startup update gate, like every other row here.

        On the bar this button could not be a toggle: there was room for ONE
        update control, so it had to be the door to the Updates panel and the
        preference lived on a checkbox inside. The panel has room for both, so
        the switch is a switch again and `updates_manage_btn` is the door.

        This is not a second control for one setting. `open_updates_panel`
        already wires the Updates panel's checkbox to BOTH `set_auto_update`
        and the window's handler, so the two are driven from the same signal
        and cannot disagree."""
        self.set_auto_update(not self._auto_update)
        self.autoUpdateToggled.emit(self._auto_update)

    def set_auto_update(self, on: bool) -> None:
        """Reflect the CLI auto-update preference (no signal emitted)."""
        self._auto_update = bool(on)
        self._refresh_auto_update_btn()

    def auto_update(self) -> bool:
        return self._auto_update

    def note_install_state(self, text: str) -> None:
        """Name the detected Claude Code install state on the Manage button's
        tooltip. It sat under the switch as a two-line caption, which cost
        the Options panel about 40px on a laptop screen it already filled.
        The Updates panel the button opens states it in full."""
        self._install_state = text or ""
        self._refresh_updates_manage_tip()
        self._refresh_auto_update_btn()

    def _refresh_updates_manage_tip(self) -> None:
        tip = ("Open the Updates panel: how Claude Code is installed, and "
               "whether it may update itself in the background.")
        if self._install_state:
            tip = f"{self._install_state}\n\n{tip}"
        self.updates_manage_btn.setToolTip(tip)

    def _refresh_auto_update_btn(self) -> None:
        self.auto_update_btn.setChecked(self._auto_update)
        self.auto_update_label.setText("Check for CLI updates at start-up")
        # the tooltip states plainly what the armed switch does, because it
        # changes software on the user's machine rather than anything inside
        # the app. The detected install state is on the tooltip of the
        # Manage button, on the row below (`note_install_state`).
        tip = (
            "Startup check: ON. Next time AI Hive starts, it checks every "
            "installed CLI (Claude Code, Codex, Gemini (agy), Grok and Muse) "
            "for a newer version while the window opens, and installs it. "
            "The agents of each CLI start once its own check is done, because "
            "a running CLI can't always be replaced. Muse is a large download that locks nothing, so "
            "it arrives in the background instead.\n"
            "Click to turn off."
            if self._auto_update else
            "Startup check: OFF. Startup is untouched, so you keep whatever "
            "CLI version is installed and may keep seeing Claude's own "
            "'update available' banner. Turning it on lets AI Hive install "
            "CLI updates at startup, which changes installed software on "
            "your machine.\nClick to turn on.")
        self.auto_update_btn.setToolTip(tip)
        self.auto_update_label.setToolTip(tip)

    def _on_app_auto_update_clicked(self) -> None:
        self.set_app_auto_update(not self._app_auto_update)
        self.appAutoUpdateToggled.emit(self._app_auto_update)

    def set_app_auto_update(self, on: bool) -> None:
        """Reflect the AI Hive background-update preference (no signal)."""
        self._app_auto_update = bool(on)
        self._refresh_app_auto_update_btn()

    def app_auto_update(self) -> bool:
        return self._app_auto_update

    def _refresh_app_auto_update_btn(self) -> None:
        self.app_auto_update_btn.setChecked(self._app_auto_update)
        self.app_auto_update_label.setText(
            "Update AI Hive in the background")
        tip = (
            "Background updates: ON. A minute after AI Hive opens, and every "
            "hour after that, it checks GitHub for a newer AI Hive and "
            "installs it while you work. The new version runs the next time "
            "you open AI Hive. An update that needs new Python packages "
            "waits for you to click the button next to the version. Opening "
            "AI Hive never waits for any of this.\nClick to turn off."
            if self._app_auto_update else
            "Background updates: OFF. AI Hive never checks GitHub on its "
            "own. Click the button next to the version number to check and "
            "update.\nClick to turn on.")
        self.app_auto_update_btn.setToolTip(tip)
        self.app_auto_update_label.setToolTip(tip)

    def _on_workspace_auto_sync_clicked(self) -> None:
        self.set_workspace_auto_sync(not self._workspace_auto_sync)
        self.workspaceAutoSyncToggled.emit(self._workspace_auto_sync)

    def set_workspace_auto_sync(self, on: bool) -> None:
        """Reflect the sync-at-launch preference (no signal)."""
        self._workspace_auto_sync = bool(on)
        self._refresh_workspace_auto_sync_btn()

    def workspace_auto_sync(self) -> bool:
        return self._workspace_auto_sync

    def _refresh_workspace_auto_sync_btn(self) -> None:
        self.workspace_auto_sync_btn.setChecked(self._workspace_auto_sync)
        self.workspace_auto_sync_label.setText(
            "Sync workspaces with GitHub at launch")
        tip = (
            "Sync at launch: ON. Once AI Hive has finished opening and your "
            "agents are back, it checks every workspace's folder against "
            "GitHub and pulls newer commits into it, the way the sync "
            "button at the top of the workspace list does. It only ever "
            "moves a branch forward: local commits and changes to the same "
            "files are left alone and reported. A notice over each "
            "workspace it updates says so. Opening AI Hive never waits for "
            "this.\nClick to turn off."
            if self._workspace_auto_sync else
            "Sync at launch: OFF. Workspaces sync with GitHub only when you "
            "click the sync button at the top of the workspace list.\n"
            "Click to turn on.")
        self.workspace_auto_sync_btn.setToolTip(tip)
        self.workspace_auto_sync_label.setToolTip(tip)

    def _on_keep_awake_clicked(self) -> None:
        self.set_keep_awake(not self._keep_awake)
        self.keepAwakeToggled.emit(self._keep_awake)

    def set_keep_awake(self, on: bool) -> None:
        """Reflect the Keep the PC awake preference (no signal)."""
        self._keep_awake = bool(on)
        self._refresh_keep_awake_btn()

    def keep_awake(self) -> bool:
        return self._keep_awake

    def _refresh_keep_awake_btn(self) -> None:
        self.keep_awake_btn.setChecked(self._keep_awake)
        self.keep_awake_label.setText("Keep the PC awake")
        tip = (
            "Keep the PC awake: ON. While AI Hive is open, Windows does not "
            "sleep, turn the screen off or lock because you are away, the "
            "way it stays on for a playing video. Agents keep working and "
            "you come back to the PC as you left it. The screen stays lit, "
            "on battery too, and anyone near the PC can use it: press Win+L "
            "to lock it yourself. Closing the lid or pressing the power "
            "button still does what Windows is set to do, and the PC is "
            "kept awake again once you wake it.\nClick to turn off."
            if self._keep_awake else
            "Keep the PC awake: OFF. Windows turns the screen off, locks and "
            "sleeps on its normal timers, and sleep stops every agent until "
            "the PC wakes.\nClick to turn on.")
        self.keep_awake_btn.setToolTip(tip)
        self.keep_awake_label.setToolTip(tip)

    def note_update_pending(self, text: str, tooltip: str = "") -> None:
        """Show (or hide, on an empty text) the last gate's report.

        The pill lives inside the Options panel now, so this also lights the
        Options button. Without that, an update that could not apply would be
        reported somewhere nobody has open, which is the same as not reporting
        it at all."""
        self.update_pill.setText(text or "")
        self.update_pill.setToolTip(tooltip or text or "")
        self.update_pill.setVisible(bool(text))
        self._refresh_options_btn()

    def set_sound_enabled(self, on: bool) -> None:
        """Reflect the chime on/off state in the button (no signal emitted)."""
        self._sound_on = bool(on)
        self._refresh_sound_btn()

    def _refresh_sound_btn(self) -> None:
        # the switch itself says on/off; the bell/muted-bell icon in the
        # label is still a second, always-visible tell.
        self.sound_btn.setChecked(self._sound_on)
        self.sound_label.set_icon(
            op.ICON_BELL if self._sound_on else op.ICON_BELL_OFF)
        self.sound_label.setText("Question chime")
        tip = (
            "Question chime: ON. A rising \"bweep?\" plays when an agent "
            "settles on a question and needs you, even from another "
            "workspace.\nClick to mute."
            if self._sound_on else
            "Question chime: OFF. An agent waiting on a question raises "
            "its \"?\" silently.\nClick to turn on.")
        tip += self._sound_tip_line(chime.QUESTION)
        self.sound_btn.setToolTip(tip)
        self.sound_label.setToolTip(tip)

    def set_reply_sound_enabled(self, on: bool) -> None:
        """Reflect the reply chime on/off state in the button (no signal)."""
        self._reply_sound_on = bool(on)
        self._refresh_reply_sound_btn()

    def _refresh_reply_sound_btn(self) -> None:
        self.reply_sound_btn.setChecked(self._reply_sound_on)
        self.reply_sound_label.set_icon(
            op.ICON_BELL if self._reply_sound_on else op.ICON_BELL_OFF)
        self.reply_sound_label.setText("Reply finished chime")
        tip = (
            "Reply finished chime: ON. A short \"ta-da!\" plays when an agent "
            "finishes a reply you asked for, even from another workspace.\n"
            "Click to mute."
            if self._reply_sound_on else
            "Reply finished chime: OFF. Agents finish replies silently.\n"
            "Click to turn on.")
        tip += self._sound_tip_line(chime.REPLY)
        self.reply_sound_btn.setToolTip(tip)
        self.reply_sound_label.setToolTip(tip)

    def set_custom_sound(self, kind: str, name: str) -> None:
        """Reflect which sound a chime plays: a custom file's name, or "" for
        the built-in one (no signal emitted)."""
        if kind in self._custom_sound_names:
            self._custom_sound_names[kind] = name or ""
            self._refresh_chime_sound_btns()
            self._refresh_sound_btn()
            self._refresh_reply_sound_btn()

    def custom_sound_name(self, kind: str) -> str:
        """The custom file name shown for this chime, "" when built-in."""
        return self._custom_sound_names.get(kind, "")

    def _sound_tip_line(self, kind: str) -> str:
        name = getattr(self, "_custom_sound_names", {}).get(kind, "")
        return (f"\nSound: {name} (your own)." if name
                else "\nSound: the built-in one.")

    def _refresh_chime_sound_btns(self) -> None:
        for kind, btn in self.chime_sound_btns.items():
            name = self._custom_sound_names.get(kind, "")
            btn.setToolTip(
                (f"Playing your own sound: {name}" if name
                 else "Playing the built-in sound")
                + "\nClick to preview it, choose a WAV or MP3 of your own, "
                "or go back to the built-in one.")

    def build_chime_sound_menu(self, kind: str) -> QMenu:
        """The note button's menu for one chime. Built fresh per click, like
        the tracker menu, so "Use built-in sound" is never stale. Public so
        the smoke suite can trigger the entries without a modal popup."""
        menu = QMenu(self)
        menu.addAction("Play preview").triggered.connect(
            lambda: self.chimePreviewRequested.emit(kind))
        menu.addAction("Choose sound file...").triggered.connect(
            lambda: self.chimeSoundChooseRequested.emit(kind))
        reset = menu.addAction("Use built-in sound")
        reset.setEnabled(bool(self._custom_sound_names.get(kind)))
        reset.triggered.connect(
            lambda: self.chimeSoundResetRequested.emit(kind))
        return menu

    def _open_chime_sound_menu(self, kind: str) -> None:
        btn = self.chime_sound_btns[kind]
        menu = self.build_chime_sound_menu(kind)
        close_on_anchor_press(menu, btn)
        menu.exec(btn.mapToGlobal(QPoint(0, btn.height())))

    def _on_recover_clicked(self) -> None:
        self.set_startup_recovery(not self._startup_recovery)
        self.startupRecoveryToggled.emit(self._startup_recovery)

    def _on_resume_clicked(self) -> None:
        self.set_auto_continue(not self._auto_continue)
        self.autoContinueToggled.emit(self._auto_continue)

    def set_startup_recovery(self, on: bool) -> None:
        """Reflect the startup-recovery preference (no signal emitted)."""
        self._startup_recovery = bool(on)
        self._refresh_recovery_btns()

    def startup_recovery(self) -> bool:
        return self._startup_recovery

    def set_auto_continue(self, on: bool) -> None:
        """Reflect the resume-on-reset preference (no signal emitted)."""
        self._auto_continue = bool(on)
        self._refresh_recovery_btns()

    def auto_continue(self) -> bool:
        return self._auto_continue

    def _refresh_recovery_btns(self) -> None:
        # the switch itself (green/slid-right when armed, grey/slid-left when
        # off) is the whole tell now - "will my work resume by itself?" is
        # answerable at a glance without reading a border colour or an LED.
        self.recover_btn.setChecked(self._startup_recovery)
        self.recover_label.setText("Recover at start-up")
        recover_tip = (
            "Recover at startup: ON. When AI Hive opens, agents whose work "
            "stopped because the plan limit ran out are continued "
            "automatically.\nClick to turn off."
            if self._startup_recovery else
            "Recover at startup: OFF. Agents left stuck on a spent plan "
            "limit stay stopped when AI Hive opens.\nClick to turn on.")
        self.recover_btn.setToolTip(recover_tip)
        self.recover_label.setToolTip(recover_tip)
        self.resume_btn.setChecked(self._auto_continue)
        self.resume_label.setText("Resume on usage reset")
        resume_tip = (
            "Resume on limit reset: ON. While AI Hive is running, agents cut "
            "off mid-work by the plan limit are continued the moment the "
            "limit resets.\nClick to turn off."
            if self._auto_continue else
            "Resume on limit reset: OFF. Agents cut off by the plan limit "
            "wait for you.\nClick to turn on.")
        self.resume_btn.setToolTip(resume_tip)
        self.resume_label.setToolTip(resume_tip)

    def build_tracker_menu(self) -> QMenu:
        """The pill picker's menu: one checkable entry per usage readout.

        Built fresh on every click (rather than kept as an `InstantPopup` menu)
        so its checkmarks can never be stale. Public because the smoke suite
        asserts the entries without opening a modal popup.
        """
        menu = QMenu(self)
        for key in USAGE_TRACKER_KEYS:
            label = (self._usage_pills[key].tracker_label()
                     if key in DYNAMIC_TRACKER_KEYS
                     else USAGE_TRACKER_LABELS[key])
            if label is None:
                continue
            act = menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(bool(self._trackers.get(key, True)))
            act.toggled.connect(
                lambda on, k=key: self.usageTrackerToggled.emit(k, on))
        return menu

    def _open_tracker_menu(self) -> None:
        menu = self.build_tracker_menu()
        close_on_anchor_press(menu, self.usage_add_btn)
        menu.exec(self.usage_add_btn.mapToGlobal(
            QPoint(0, self.usage_add_btn.height())))

    def usage_pills_for(self, keys) -> list:
        """The pills behind these tracker keys, for the poller that feeds
        them (`usage_poll.UsagePoller` reports poll health to them directly)."""
        return [self._usage_pills[k] for k in keys if k in self._usage_pills]

    def set_usage_reading(self, keys, reading) -> None:
        """Push a reading into the pills behind these tracker keys. Each pill
        picks its own window out of it."""
        for pill in self.usage_pills_for(keys):
            pill.set_usage(reading)
        self._sync_usage_pills()

    def set_usage(self, usage) -> None:
        """Push a plan-usage reading into both Claude pills (5h and 7d)."""
        self.set_usage_reading(("claude_five_hour", "claude_weekly"), usage)

    def sync_usage_pills(self) -> None:
        """Re-decide visibility after a poll changed what a pill has to say
        (a can't-read pill appearing, or a readout going absent)."""
        self._sync_usage_pills()

    def tick_usage(self) -> None:
        """Re-render every pill's countdown from the clock alone (no network)."""
        for pill in self._usage_pills.values():
            pill.tick()

    def set_usage_trackers(self, trackers: dict) -> None:
        """Reflect the per-pill show/hide preference (no signal emitted)."""
        self._trackers = {k: bool(trackers.get(k, True))
                          for k in USAGE_TRACKER_KEYS}
        self._sync_usage_pills()

    def usage_trackers(self) -> dict:
        return dict(self._trackers)

    def _sync_usage_pills(self) -> None:
        """The ONE place a usage pill's visibility is decided, and it is the
        product of TWO independent facts: does the user want this pill (the
        tracker preference), and does it have anything to say (`has_content` —
        a reading, the can't-read pill, or the loading state).

        Keeping them separate is what lets a CLOSED pill vanish, which is the
        point of the X, without regressing the rule that a FAILED read must
        never make the readout look deleted. Neither state can be mistaken for
        the other, and no badge class calls `setVisible` on itself.
        """
        for key, pill in self._usage_pills.items():
            pill.setVisible(bool(self._trackers.get(key, True))
                            and pill.has_content())

    def mark_usage_loading(self, key: str | None = None) -> None:
        """Put the enabled pills (or just one) into their loading state and show
        them. This is what fills the bar at startup and the moment a tracker is
        switched back on, so a fetch in flight is never a blank gap."""
        for k, pill in self._usage_pills.items():
            if (key is None or k == key) and self._trackers.get(k, True):
                pill.mark_loading()
        self._sync_usage_pills()

    def mark_usage_absent(self, key: str) -> None:
        """This readout has nothing to show and never will this run (no login).
        Clears its content, so no later re-sync can resurrect it."""
        pill = self._usage_pills.get(key)
        if pill is not None:
            pill.mark_absent()
        self._sync_usage_pills()

    def set_recovery_available(self, on: bool) -> None:
        """Show/hide both recovery toggles. They act only on Claude agents cut
        off by a plan limit, so with no Claude login there is nothing for them
        to do — hide them with the readout rather than offer dead switches.

        `usage_add_btn` is deliberately NOT hidden with them: it is the only way
        to bring a closed pill back, and a Gemini-only user (who by definition
        has no Claude login) would otherwise be left with no control at all."""
        self.recover_label.setVisible(bool(on))
        self.recover_btn.setVisible(bool(on))
        self.resume_label.setVisible(bool(on))
        self.resume_btn.setVisible(bool(on))

    def set_terminal_scrollback(self, on: bool) -> None:
        """Reflect the scrollback-ownership preference (no signal emitted)."""
        self._scrollback_wanted = bool(on)

    def terminal_scrollback(self) -> bool:
        return self._scrollback_wanted

    def contextMenuEvent(self, event):
        """Right-click anywhere on the bar: the set-once display preferences.

        Context-menu items rather than more buttons — the bar is already busy,
        and these are set-once preferences. The two RECOVERY switches are
        deliberately NOT here: they decide whether unattended work resumes, so
        they get visible buttons instead (and each setting has exactly one
        control, never two that can disagree).

        The usage readouts used to live here too, as a single "Show plan usage"
        that hid all three at once. They moved to the + button, per pill: the
        same one-setting-one-control rule, applied the other way round — a
        master toggle sitting on top of three per-pill checkboxes is two
        controls for the same preference, and a pill checked in one but hidden
        by the other is not explainable.
        """
        menu = QMenu(self)
        act2 = menu.addAction("Scrollback lives in AI Hive")
        act2.setCheckable(True)
        act2.setChecked(self._scrollback_wanted)
        act2.setToolTip(
            "Claude agents run the classic renderer, so their conversation "
            "scrolls into AI Hive's own scrollbar. Applies to agents started "
            "from now on.")
        act2.toggled.connect(self.terminalScrollbackToggled)
        menu.exec(event.globalPos())

    def set_theme(self, theme_id: str) -> None:
        """Reflect the active theme in the dropdown without re-emitting."""
        i = self.theme_select.findData(theme_id)
        if i >= 0:
            self.theme_select.blockSignals(True)
            self.theme_select.setCurrentIndex(i)
            self.theme_select.blockSignals(False)

    def set_terminal_font(self, font_id: str) -> None:
        """Reflect the terminal font in the dropdown without re-emitting."""
        i = self.terminal_font_select.findData(font_id)
        if i >= 0:
            self._font_pick = font_id
            self.terminal_font_select.blockSignals(True)
            self.terminal_font_select.setCurrentIndex(i)
            self.terminal_font_select.blockSignals(False)

    def fill_terminal_fonts(self) -> None:
        """(Re)build the terminal font dropdown: the built-in fonts, the
        user's own, then the item that loads another. The pick stays, and
        nothing is emitted."""
        sel = self.terminal_font_select
        sel.blockSignals(True)
        sel.clear()
        for fid, (label, _families) in ui_theme.terminal_fonts().items():
            sel.addItem(label, fid)
        sel.insertSeparator(sel.count())
        sel.addItem("Load a custom font…", LOAD_CUSTOM_FONT)
        sel.blockSignals(False)
        self.set_terminal_font(self._font_pick)

    def _on_terminal_font_picked(self, _index: int) -> None:
        fid = self.terminal_font_select.currentData()
        if fid == LOAD_CUSTOM_FONT:
            # the dropdown keeps showing the font in use until a file loads,
            # and the wheel or an arrow key stepping onto the item never
            # opens the file picker: only a pick from the open list does
            self.set_terminal_font(self._font_pick)
            if not self.terminal_font_select.stepping:
                self.customFontRequested.emit()
        elif fid:
            self._font_pick = fid
            self.terminalFontChanged.emit(fid)

    def set_letter_spacing(self, px: int) -> None:
        """Reflect the letter spacing between its two buttons."""
        self.letter_px_label.setText(f"{int(px)} px")

    def set_word_strength(self, level: int) -> None:
        """Reflect the Contrast level between its two buttons."""
        self.word_strength_label.setText(
            f"{int(level)} of {len(WORD_STRENGTHS)}")
        self.word_strength_dec_btn.setEnabled(level > 1)
        self.word_strength_inc_btn.setEnabled(level < len(WORD_STRENGTHS))
