"""WorkspacePage: the agent grid for one workspace + its header bar.

Pages live forever inside the MainWindow's QStackedWidget until their
workspace is deleted — switching workspaces only changes which page is
visible, so hidden cards keep receiving agent output.

Two layout modes:
  - "auto": compute_grid(n) tiles exactly the cards (LCM straggler stretch).
  - "RxC": a fixed grid; cards fill left→right/top→bottom and unused slots
    show a clickable "＋ New agent" placeholder.

Retiling never destroys agent cards: the persistent QGridLayout is drained
with takeAt() and cards are re-seated, preserving process/scroll/console
state (no restart). Empty-slot placeholders are stateless and recreated.

Cards are drag-reorderable: dragging from a card's header (see _CardHeader in
terminal_card) starts a QDrag the grid host (_ReorderGrid) accepts. While
dragging, a gold insertion bar (_DropIndicator) shows exactly where the card
will land (_drop_index maps the cursor to an insertion index in reading order,
so it works for any grid shape). On drop the `cards` list is re-sequenced,
_retile() places everything, and _animate_reflow tweens each moved card from
its old cell to its new one for a snap-into-place feel — cosmetic only, the
final positions come from the layout. The new order is emitted via
reorderCommitted → WorkspaceManager.reorder_agents, which re-sequences
ws.agents (persisted by list position) and marks the session dirty.

Closing several cards at once (Close merged agents) goes through
fade_out_cards, then removals_batched: one retile for the batch, because each
retile resizes every card left and the TUIs redraw. The cards left settle in
with a short fade (_soften_reflow); nothing resizes during the fades.
"""

import contextlib
import html
import time

from PySide6.QtCore import (QAbstractAnimation, QEasingCurve, QEvent,
                            QParallelAnimationGroup, QPropertyAnimation, QRect,
                            QSequentialAnimationGroup, Qt, QTimer, Signal)
from PySide6.QtGui import QColor, QFontMetrics, QPainter
from PySide6.QtWidgets import (QFrame, QGraphicsOpacityEffect, QGridLayout,
                               QHBoxLayout, QLabel, QMenu, QScrollArea,
                               QToolButton, QVBoxLayout, QWidget)

from ..terminal_agent import TerminalAgent
from ..tiling import compute_grid, explicit_grid, parse_layout
from ..ui_theme import Palette, repolish
from ..workspace_manager import Workspace
from .grid_selector import GridButton
from .header_icons import (PATH_ICON_SIZE, IconLabel, IconToolButton,
                           PathIconButton)
from .lanes_help import toggle_lanes_explainer
from .ornaments import (ToggleSwitch, anchored_popup_pos,
                        close_on_anchor_press)
from .terminal_card import CARD_REORDER_MIME, TerminalCard

# the header path label's smallest width, and the floor of its elide budget
PATH_MIN_W = 60

# Closing several cards at once (Close merged agents): each card fades over
# FADE_OUT_MS, starting FADE_STEP_MAX_MS after the one before it, or less so
# the last one starts within FADE_BUDGET_MS. The cards left then settle from
# SETTLE_FROM opacity over SETTLE_MS.
FADE_OUT_MS = 200
FADE_STEP_MAX_MS = 45
FADE_BUDGET_MS = 270
SETTLE_FROM = 0.5
SETTLE_MS = 240

# the GitHub sync notice (SyncNotice): how often the busy dots step, how long
# the busy text stays up at least (a fast-forward takes a blink, and a notice
# that flashed gold and green in one frame reads as a glitch), how long it
# fades, and its gap below the header
SYNC_DOTS_MS = 400
SYNC_BUSY_MIN_MS = 1200
SYNC_FADE_MS = 600
SYNC_TOP_GAP = 10
FIGURE_SPACE = " "     # as wide as a digit, so roughly a dot's slot


class SyncNotice(QFrame):
    """The small notice over a workspace while its folder syncs with GitHub
    (MainWindow.sync_all_workspaces): gold while it works, then green with
    what it did, or amber when GitHub has commits the folder could not take.

    It floats over the top of the agent grid, outside the layout, so showing
    it never moves or resizes a card (a resize makes every TUI redraw). It
    lets the mouse through except on itself, where a click dismisses it."""

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setObjectName("SyncNotice")
        self.setProperty("state", "busy")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(14, 7, 14, 7)
        self.label = QLabel(self)
        self.label.setObjectName("SyncNoticeText")
        self.label.setWordWrap(True)
        lay.addWidget(self.label)
        self._text = ""
        self._dots = 0
        self._busy_since = 0.0
        self._pending = None            # (state, text, hide_after_ms)
        self._effect = QGraphicsOpacityEffect(self)
        self._effect.setOpacity(1.0)
        self.setGraphicsEffect(self._effect)
        self._fade = QPropertyAnimation(self._effect, b"opacity", self)
        self._fade.setDuration(SYNC_FADE_MS)
        self._fade.setEasingCurve(QEasingCurve.Type.InOutQuad)
        self._fade.finished.connect(self._on_faded)
        self._dots_timer = QTimer(self)
        self._dots_timer.setInterval(SYNC_DOTS_MS)
        self._dots_timer.timeout.connect(self._step_dots)
        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self.fade_out)
        self._apply_timer = QTimer(self)
        self._apply_timer.setSingleShot(True)
        self._apply_timer.timeout.connect(self._apply_pending)
        self.hide()

    def state(self) -> str:
        return "" if self.isHidden() else str(self.property("state"))

    def text(self) -> str:
        return self._text

    def show_state(self, state: str, text: str,
                   hide_after_ms: int = 0) -> None:
        """Show `text` in `state` ("busy", "ok", "warn" or "info"). A final
        state that arrives while the busy text is younger than
        SYNC_BUSY_MIN_MS waits out the rest, then shows."""
        if state != "busy" and self.state() == "busy":
            wait = SYNC_BUSY_MIN_MS - (time.monotonic()
                                       - self._busy_since) * 1000
            if wait > 0:
                self._pending = (state, text, hide_after_ms)
                self._apply_timer.start(int(wait))
                return
        self._pending = None
        self._apply_timer.stop()
        self._hide_timer.stop()
        self._fade.stop()
        self._effect.setOpacity(1.0)
        if state == "busy" and self.state() != "busy":
            self._busy_since = time.monotonic()
            self._dots = 0
        self._text = text
        self.setProperty("state", state)
        repolish(self)
        repolish(self.label)
        if state == "busy":
            self._dots_timer.start()
        else:
            self._dots_timer.stop()
        self._render()
        self.show()
        self.raise_()
        if hide_after_ms > 0:
            self._hide_timer.start(hide_after_ms)

    def _apply_pending(self) -> None:
        if self._pending is not None:
            state, text, hide_after_ms = self._pending
            self._busy_since = 0.0
            self.show_state(state, text, hide_after_ms)

    def _step_dots(self) -> None:
        self._dots = (self._dots + 1) % 4
        self._render()

    def _render(self) -> None:
        dots = "." * self._dots if self.property("state") == "busy" else ""
        # pad to three dots with figure spaces so the pill does not
        # twitch as they step
        if self.property("state") == "busy":
            self.label.setText(self._text + dots
                               + FIGURE_SPACE * (3 - len(dots)))
        else:
            self.label.setText(self._text)
        self.place()

    def place(self) -> None:
        """Center it under the page header, at most 70% of the page wide."""
        page = self.parentWidget()
        if page is None:
            return
        top = SYNC_TOP_GAP
        header = getattr(page, "header", None)
        if header is not None and not header.isHidden():
            top += header.geometry().bottom() + 1
        # one line when it fits, wrapped only past 70% of the page. A word
        # wrapping label's own size hint is far narrower than its text, so
        # the width comes from the text. Busy text is measured with three
        # figure spaces, the widest the dots' slot ever gets, so the pill
        # keeps one width and one line while they step
        room = max(160, min(int(page.width() * 0.7), page.width() - 24))
        m = self.layout().contentsMargins()
        pad = m.left() + m.right() + 2 * self.frameWidth() + 2
        busy = self.property("state") == "busy"
        text_w = self.label.fontMetrics().horizontalAdvance(
            self._text + (FIGURE_SPACE * 3 if busy else "")) + 4
        width = min(room, text_w + pad)
        self.setFixedWidth(width)
        self.setFixedHeight(self.label.heightForWidth(width - pad)
                            + m.top() + m.bottom() + 2 * self.frameWidth())
        self.move((page.width() - width) // 2, top)

    def fade_out(self) -> None:
        if self.isHidden() or self._pending is not None:
            return
        self._dots_timer.stop()
        self._fade.stop()
        self._fade.setStartValue(self._effect.opacity())
        self._fade.setEndValue(0.0)
        self._fade.start()

    def _on_faded(self) -> None:
        if self._effect.opacity() <= 0.01:
            self.hide()
            self._effect.setOpacity(1.0)

    def mousePressEvent(self, event) -> None:
        if self.property("state") != "busy":
            self._hide_timer.stop()
            self.fade_out()
        event.accept()


class EmptySlot(QFrame):
    """A clickable placeholder occupying an unused grid cell."""

    addRequested = Signal(str)  # ws_id

    def __init__(self, ws_id: str, parent=None):
        super().__init__(parent)
        self.ws_id = ws_id
        self.setObjectName("EmptySlot")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMinimumSize(220, 140)
        lay = QVBoxLayout(self)
        lay.setAlignment(Qt.AlignmentFlag.AlignCenter)
        plus = QLabel("＋", self)
        plus.setObjectName("EmptySlotPlus")
        plus.setAlignment(Qt.AlignmentFlag.AlignCenter)
        label = QLabel("New agent", self)
        label.setObjectName("EmptySlotLabel")
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(plus)
        lay.addWidget(label)

    def mousePressEvent(self, event):
        self.addRequested.emit(self.ws_id)
        super().mousePressEvent(event)


class _DropIndicator(QWidget):
    """A gold insertion bar painted between cards to show exactly where a
    dragged card will land. Transparent to mouse so it never eats drop events."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.hide()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(Palette.ACCENT_GOLD))
        p.drawRoundedRect(self.rect(), 2, 2)


class _ReorderGrid(QWidget):
    """The grid host that holds the agent cards; it accepts card-reorder drops
    and forwards the drag events to its WorkspacePage (which owns the card
    order + the drop indicator)."""

    def __init__(self, page, parent=None):
        super().__init__(parent)
        self._page = page
        self.setAcceptDrops(True)

    def dragEnterEvent(self, event):
        self._page._drag_enter(event)

    def dragMoveEvent(self, event):
        self._page._drag_move(event)

    def dragLeaveEvent(self, event):
        self._page._drag_leave(event)

    def dropEvent(self, event):
        self._page._drop(event)


class WorkspacePage(QWidget):
    closeRequested = Signal(str)        # agent id
    focusGained = Signal(object)        # TerminalCard
    scheduleRequested = Signal(str, str)  # agent id, text to prefill
    addRequested = Signal(str)          # ws_id (empty slot or + New Agent)
    layoutChosen = Signal(str, str)     # ws_id, layout
    deleteRequested = Signal(str)       # ws_id
    openFolderRequested = Signal(str)   # ws_id
    openRepoRequested = Signal(str)     # ws_id
    connectRepoRequested = Signal(str)  # ws_id: the folder has no origin
    repoActivityRequested = Signal(str)  # ws_id
    changePathRequested = Signal(str)   # ws_id
    activityToggled = Signal(str)       # ws_id (wired in Phase 6)
    mapRequested = Signal(str)          # ws_id (open the Agent/File Map window)
    fileActivated = Signal(str, str)    # ws_id, abs path (Ctrl+clicked in a card)
    reorderCommitted = Signal(str, list)  # ws_id, new ordered agent ids
    laneActionRequested = Signal(str, str, str)  # ws_id, agent id, action
    lanesToggled = Signal(str, bool)    # ws_id, the header's ⎇ Lanes toggle
    githubTestsToggled = Signal(str, bool)  # ws_id, its GitHub tests switch
    reviewersRequested = Signal(str)    # ws_id, the header's Reviewers
    plansRequested = Signal(str)        # ws_id, the header's Plans
    terminalRequested = Signal(str)     # ws_id, open a Windows Terminal there

    def __init__(self, workspace: Workspace, parent=None):
        super().__init__(parent)
        self.workspace = workspace
        self.cards: list[TerminalCard] = []
        self._empty_slots: list[EmptySlot] = []
        self._layout = workspace.layout or "auto"
        self._hist_rows = 0
        self._hist_vcols = 0
        # transient solo view: when set, _retile shows ONLY this card full-area
        # and hides its siblings (view only — their processes keep running).
        # Never persisted; restore is free (layout is derived from cards+layout).
        self._solo_card: "TerminalCard | None" = None
        # the card that last had focus here, so coming back to this workspace
        # returns to it (see return_card). Never persisted.
        self._last_card: "TerminalCard | None" = None
        # drag-to-reorder state (transient): the card being dragged, the point
        # it was dropped at (start of the snap animation), and a handle on the
        # in-flight reflow animation so it isn't garbage-collected mid-flight.
        self._drag_card: "TerminalCard | None" = None
        self._reflow_anim = None
        self._batching = False        # removals_batched is open
        self._retile_owed = False     # a removal inside it asked for a retile
        # MainWindow's view of an agent's lane roles, for the cards'
        # menus: callable(agent) -> dict (see TerminalCard.integration_info)
        self.integration_info = None

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # MainWindow's F11 fullscreen hides it and lends it to an overlay
        self.header = self._build_header()
        root.addWidget(self.header)

        self.body = QWidget(self)
        body_lay = QVBoxLayout(self.body)
        body_lay.setContentsMargins(0, 0, 0, 0)
        body_lay.setSpacing(0)
        # an empty workspace must never read as data loss: say what's true —
        # THIS workspace has no agents; everything elsewhere is untouched
        self.empty = QLabel(
            "This workspace has no agents.\n\n"
            "＋ New Agent (Ctrl+T) adds one, or pick a grid layout.\n"
            "Agents in your other workspaces are untouched and still\n"
            "running; see the workspace list in the sidebar.",
            self.body)
        self.empty.setObjectName("EmptyState")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.scroll = QScrollArea(self.body)
        self.scroll.setWidgetResizable(True)
        self.grid_host = _ReorderGrid(self, self.scroll)
        self.grid_host.setObjectName("GridHost")
        self.grid = QGridLayout(self.grid_host)
        self.grid.setSpacing(8)
        self.grid.setContentsMargins(10, 10, 10, 10)
        self.scroll.setWidget(self.grid_host)
        # gold insertion bar shown over the grid while a card is being dragged
        self._drop_indicator = _DropIndicator(self.grid_host)
        body_lay.addWidget(self.empty, 1)
        body_lay.addWidget(self.scroll, 1)
        root.addWidget(self.body, 1)

        self.grid_button.set_current(self._layout)
        self._retile()
        self._update_empty_state()

    # ------------------------------------------------------------- header ---

    def _build_header(self) -> QFrame:
        header = QFrame(self)
        header.setObjectName("WorkspaceHeader")
        header.setFixedHeight(38)
        hl = QHBoxLayout(header)
        hl.setContentsMargins(10, 0, 8, 0)
        hl.setSpacing(6)

        # line icons, not the 🗀/🗑 font glyphs: those drew thinner than the
        # Lanes/Layout/Map icons on the same row (header_icons)
        folder_icon = IconLabel("folder", "", header, PATH_ICON_SIZE)
        folder_icon.setFixedWidth(PATH_ICON_SIZE)
        self.path_label = QLabel(self.workspace.project_path, header)
        self.path_label.setObjectName("WsHeaderPath")
        self.path_label.setToolTip(self.workspace.project_path)
        # a QLabel's minimum size is its whole text, which would hold the
        # window at least as wide as the full path plus every button and
        # leave _elide_path nothing to elide
        self.path_label.setMinimumWidth(PATH_MIN_W)

        def tool(text, tip, obj="", icon="", hover_ink=""):
            if icon:
                # textless: the larger icon beside the path
                b = (IconToolButton(icon, header, hover_ink, text_height=True)
                     if text else PathIconButton(icon, header, hover_ink))
            else:
                b = QToolButton(header)
            b.setText(text)
            b.setToolTip(tip)
            if obj:
                b.setObjectName(obj)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            return b

        # a plain Windows Terminal in this folder, for the user's own
        # commands; it sits right after the path it opens in. Not an agent:
        # AI Hive neither tracks nor closes it.
        self.terminal_btn = tool("", "Open new Windows Terminal in this folder",
                                 "WsTerminal", "terminal")
        self.terminal_btn.setAccessibleName("Open new Windows Terminal")
        # the New Agent dialog for this workspace (Ctrl+T); it lived on the
        # top bar, but an agent belongs to a workspace, so it sits here
        self.add_agent_btn = tool("＋ New Agent",
                                  "Add an agent to this workspace (Ctrl+T)",
                                  "HeaderNewAgent")
        # delete sits LEFT of open/change — the sidebar used to duplicate both
        # open-folder and delete as hover buttons on the workspace row; both
        # actions now live here, once, next to the folder they act on.
        # it turns red on hover like every delete
        self.delete_btn = tool("", "Delete workspace", "WsTrash", "trash",
                               hover_ink="RED")
        self.delete_btn.setAccessibleName("Delete workspace")
        self.repo_btn = tool("Open repo", "Open this workspace's GitHub repository in a browser",
                             "RepoOpenButton")
        self.repo_activity_btn = tool("▾", "Show recent GitHub pull requests and commits",
                                      "RepoActivityMenuButton")
        # Treat the activity menu as the dropdown half of the repository
        # action. A zero-spacing host keeps the two controls visually joined
        # while preserving separate click targets.
        repo_actions = QWidget(header)
        repo_actions_lay = QHBoxLayout(repo_actions)
        repo_actions_lay.setContentsMargins(0, 0, 0, 0)
        repo_actions_lay.setSpacing(0)
        repo_actions_lay.addWidget(self.repo_btn)
        repo_actions_lay.addWidget(self.repo_activity_btn)
        # Open repo has no right border (the ▾ draws the shared edge), so its
        # hover lights that edge on the ▾ or the hover box reads open
        self.repo_btn.installEventFilter(self)
        self.repo_activity_menu = QMenu(self.repo_activity_btn)
        close_on_anchor_press(self.repo_activity_menu, self.repo_activity_btn)
        # MainWindow fills it in the background (app/repo_activity.py); a
        # click shows whatever is here at once
        self._repo_activity_shown = None
        self.reset_repo_activity()
        # Open repo until MainWindow's probe says the folder has no origin
        # (app/repo_activity.repo_state); then Connect to repo, ▾ greyed
        self.repo_connected = True
        self.open_btn = tool("Open folder", "Open this workspace's folder",
                             "HeaderOpenFolder")
        self.change_btn = tool("Change folder", "Change the workspace folder",
                               "HeaderChangeFolder")
        self.grid_button = GridButton(header)
        self.map_btn = tool("Map", "Show the agent / file map (who is "
                                   "working on which files)", "MapToggle", "map")
        self.activity_btn = tool("Activity", "Show the workspace activity board",
                                 "ActivityToggle", "activity")
        self.activity_btn.setCheckable(True)
        # the workspace's lanes toggle: the default
        # "Own lane" tick for its new agents. Hidden outside a git
        # repository; MainWindow sets its state (set_lanes_state).
        self.lanes_box = QWidget(header)
        lanes_lay = QHBoxLayout(self.lanes_box)
        lanes_lay.setContentsMargins(0, 0, 0, 0)
        lanes_lay.setSpacing(5)
        self.lanes_label = IconLabel("lanes", "Lanes", self.lanes_box)
        self.lanes_label.setObjectName("HeaderLanesLabel")
        self.lanes_switch = ToggleSwitch(self.lanes_box)
        self.lanes_switch.setObjectName("HeaderLanesSwitch")
        # a tooltip can't hold a link, so the explainer has its own button
        self.lanes_help_btn = QToolButton(self.lanes_box)
        self.lanes_help_btn.setText("?")
        self.lanes_help_btn.setObjectName("HeaderLanesHelp")
        self.lanes_help_btn.setToolTip("What are lanes?")
        self.lanes_help_btn.setAccessibleName("What are lanes?")
        self.lanes_help_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        # who reviews this workspace's lanes and its integrator
        # (app/reviewers.py); MainWindow sets the tooltip
        # (set_reviewers_tip). It lives with the toggle: lanes are what
        # gets reviewed.
        self.reviewers_btn = QToolButton(self.lanes_box)
        self.reviewers_btn.setText("Reviewers")
        self.reviewers_btn.setObjectName("HeaderReviewers")
        self.reviewers_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.reviewers_btn.setToolTip("Who reviews this workspace's lanes")
        # test finished lanes on GitHub (app/github_tests.py), in the same
        # review those reviewers do. MainWindow sets it
        # (set_github_tests_state).
        self.tests_label = IconLabel("github_tests", "GitHub tests",
                                     self.lanes_box)
        self.tests_label.setObjectName("HeaderTestsLabel")
        self.tests_switch = ToggleSwitch(self.lanes_box)
        self.tests_switch.setObjectName("HeaderTestsSwitch")
        self.tests_switch.setAccessibleName("Test finished work on GitHub")
        # Hive Plans (plan_window.py), which run on lanes and reviewers.
        # MainWindow keeps its state (set_plans_state).
        self.plans_btn = tool("Plans", "Plans", "HeaderPlans", "plans")
        lanes_lay.addWidget(self.lanes_label)
        lanes_lay.addWidget(self.lanes_switch)
        lanes_lay.addWidget(self.lanes_help_btn)
        lanes_lay.addWidget(self.tests_label)
        lanes_lay.addWidget(self.tests_switch)
        lanes_lay.addWidget(self.reviewers_btn)
        lanes_lay.addWidget(self.plans_btn)
        self.lanes_box.hide()

        hl.addWidget(folder_icon)
        hl.addWidget(self.path_label)
        hl.addWidget(self.terminal_btn)
        # the gap goes AFTER the terminal button, so it stays beside the
        # path's text instead of drifting to the far side of the gap.
        # `_path_budget` counts widgets only, so the stretch costs nothing.
        hl.addStretch(1)
        hl.addWidget(self.delete_btn)
        hl.addWidget(repo_actions)
        hl.addWidget(self.lanes_box)
        hl.addWidget(self.open_btn)
        hl.addWidget(self.change_btn)
        hl.addWidget(self.grid_button)
        hl.addWidget(self.map_btn)
        hl.addWidget(self.activity_btn)
        hl.addWidget(self.add_agent_btn)
        # a header a little too narrow first trims these buttons' side
        # padding (`tight`), and only then drops labels (`_fit_header`)
        self._tight_buttons = (
            self.repo_btn, self.repo_activity_btn, self.reviewers_btn,
            self.plans_btn, self.open_btn, self.change_btn, self.grid_button,
            self.map_btn, self.activity_btn, self.add_agent_btn,
            self.tests_label)
        # (button, label, compact label): on a header too narrow for every
        # label these drop to their icon (`_fit_header`), so New Agent and
        # the terminal button never push the sidebar off a laptop screen
        self._compact_labels = (
            (self.map_btn, "Map", ""),
            (self.activity_btn, "Activity", ""),
            (self.add_agent_btn, "＋ New Agent", "＋"),
            (self.plans_btn, "Plans", ""),
            (self.tests_label, "GitHub tests", ""))
        # screen readers keep the full name while only the icon shows
        for btn, full, _ in self._compact_labels:
            btn.setAccessibleName(full.lstrip("＋ "))
        # 0: full, 1: tight padding, 2: tight and icons only
        self._header_level = 0
        self._header_compact = False
        # each tight button's width at every level; None: measure again
        self._level_widths = None
        # kept for `_elide_path`: the space the path label may claim is the
        # header's width minus every OTHER item in this same row
        self._header_lay = hl

        self.delete_btn.clicked.connect(
            lambda: self.deleteRequested.emit(self.workspace.id))
        self.open_btn.clicked.connect(
            lambda: self.openFolderRequested.emit(self.workspace.id))
        self.terminal_btn.clicked.connect(
            lambda: self.terminalRequested.emit(self.workspace.id))
        self.add_agent_btn.clicked.connect(
            lambda: self.addRequested.emit(self.workspace.id))
        self.repo_btn.clicked.connect(self._on_repo_clicked)
        self.repo_activity_btn.clicked.connect(self._show_repo_activity_menu)
        self.change_btn.clicked.connect(
            lambda: self.changePathRequested.emit(self.workspace.id))
        self.grid_button.layoutChosen.connect(self._on_layout_chosen)
        self.map_btn.clicked.connect(
            lambda: self.mapRequested.emit(self.workspace.id))
        # clicked (not toggled) so programmatic setChecked never re-fires
        self.activity_btn.clicked.connect(
            lambda: self.activityToggled.emit(self.workspace.id))
        self.lanes_switch.clicked.connect(self._on_lanes_clicked)
        self.tests_switch.clicked.connect(self._on_tests_clicked)
        self.lanes_help_btn.clicked.connect(
            lambda: toggle_lanes_explainer(self.window()))
        self.reviewers_btn.clicked.connect(
            lambda: self.reviewersRequested.emit(self.workspace.id))
        self.plans_btn.clicked.connect(
            lambda: self.plansRequested.emit(self.workspace.id))
        return header

    def _on_lanes_clicked(self) -> None:
        # emitted even while forced: MainWindow then puts the switch back
        self.lanesToggled.emit(self.workspace.id, self.lanes_switch.isChecked())

    def set_lanes_state(self, on: bool, forced: bool = False,
                        available: bool = True) -> None:
        """Reflect the workspace's lane default (no signal). `forced`: the
        Options switch "Lanes in every workspace" is on, so the toggle shows
        on and can't be changed here. `available`: the folder is in a git
        repository; outside one there is nothing to make a lane from."""
        self.lanes_switch.setChecked(bool(on))
        self.lanes_switch.setEnabled(not forced)
        if self.lanes_label.property("forced") is not bool(forced):
            self.lanes_label.setProperty("forced", bool(forced))
            repolish(self.lanes_label)
        if forced:
            tip = ("Lanes: ON for every workspace (the Options switch "
                   "\"Lanes in every workspace\" is on). Turn that off to "
                   "choose per workspace.")
        elif on:
            tip = ("Lanes: ON. A new Claude agent in this workspace gets its "
                   "own git worktree and branch (the New Agent dialog ticks "
                   "Own lane). Agents that are already here stay where they "
                   "are; each card offers Restart in own lane.\nClick to turn "
                   "off. Existing lanes are never touched.")
        else:
            tip = ("Lanes: OFF. New agents in this workspace share the "
                   "workspace folder. The New Agent dialog can still give one "
                   "agent its own lane.\nClick to turn on. Nothing runs and "
                   "no agent moves: it only changes the default for new "
                   "agents.")
        self.lanes_switch.setToolTip(tip)
        self.lanes_label.setToolTip(tip)
        if self.lanes_box.isHidden() == bool(available):
            self.lanes_box.setVisible(bool(available))
            self._elide_path()

    def _on_tests_clicked(self) -> None:
        # emitted even while forced, and the switch goes back until the user
        # confirmed: MainWindow sets it again either way
        self.githubTestsToggled.emit(self.workspace.id,
                                     self.tests_switch.isChecked())

    def set_github_tests_state(self, on: bool, forced: bool = False,
                               workflow: str = "") -> None:
        """Reflect "Test finished work on GitHub" here (no signal).
        `forced`: the Options switch is on for every workspace. `workflow`:
        the project's test workflow in the workspace's folder; without one
        the switch can't be turned on. One that is on stays on and can be
        turned off: the lanes may still hold the workflow."""
        self.tests_switch.setChecked(bool(on))
        self.tests_switch.setEnabled(bool(workflow or on) and not forced)
        dim = bool(forced or not workflow)
        if self.tests_label.property("forced") is not dim:
            self.tests_label.setProperty("forced", dim)
            repolish(self.tests_label)
        if not workflow:
            tip = ("GitHub tests: this folder has no test workflow, so agents "
                   "without one in their lane test on this PC. Ask an agent to add "
                   ".github/workflows/tests.yml that runs the project's tests "
                   "and can be started by hand (workflow_dispatch), and ship "
                   "it. Then you can turn this on.")
        elif forced:
            tip = ("GitHub tests: ON for every workspace (the Options switch "
                   "\"GitHub tests in every workspace\" is on). Turn that "
                   "off to choose per workspace.")
        elif on:
            tip = (f"GitHub tests: ON. Before an agent flags work in its lane "
                   f"as done, its review also runs the project's tests on "
                   f"GitHub ({workflow}), so they don't slow this PC down. "
                   f"The lane's branch is on GitHub while they run.\nClick "
                   f"to turn off. It applies from each agent's next review.")
        else:
            tip = ("GitHub tests: OFF. Agents test their finished work on "
                   "this PC.\nClick to run those tests on GitHub instead, "
                   "which helps when several agents test at once. That puts "
                   "unfinished work on GitHub while the tests run.")
        self.tests_switch.setToolTip(tip)
        self.tests_label.setToolTip(tip)

    def set_reviewers_tip(self, text: str) -> None:
        """The header Reviewers button's tooltip: who reviews what now."""
        self.reviewers_btn.setToolTip(text)

    def set_plans_state(self, state: str, tip: str) -> None:
        """The header Plans button: "running", "paused", "held" (the plan
        needs the user), "ready" (a finished one waits to be read) or "" for
        no plan at work."""
        # a plan's text is somebody's file, and a tooltip would render it
        self.plans_btn.setToolTip(
            "<qt>" + html.escape(tip).replace("\n", "<br>") + "</qt>")
        self.plans_btn.setAccessibleDescription(tip)
        if (self.plans_btn.property("plan") or "") != state:
            self.plans_btn.setProperty("plan", state)
            repolish(self.plans_btn)

    def eventFilter(self, obj, event):
        if obj is self.repo_btn and event.type() in (QEvent.Type.Enter,
                                                     QEvent.Type.Leave):
            lit = event.type() == QEvent.Type.Enter
            seam = self.repo_activity_btn
            if seam.property("seamLit") is not lit:
                seam.setProperty("seamLit", lit)
                repolish(seam)
        return super().eventFilter(obj, event)

    def _on_repo_clicked(self) -> None:
        if self.repo_connected:
            self.openRepoRequested.emit(self.workspace.id)
        else:
            self.connectRepoRequested.emit(self.workspace.id)

    def set_repo_connected(self, connected: bool) -> None:
        """Open repo (with its ▾) for a folder that has an origin remote,
        Connect to repo (▾ greyed: there is no activity to list) for one
        that doesn't."""
        connected = bool(connected)
        if connected is self.repo_connected:
            return
        self.repo_connected = connected
        if connected:
            self.repo_btn.setText("Open repo")
            self.repo_btn.setToolTip(
                "Open this workspace's GitHub repository in a browser")
            self.repo_activity_btn.setToolTip(
                "Show recent GitHub pull requests and commits")
        else:
            self.repo_btn.setText("Connect to repo")
            self.repo_btn.setToolTip(
                "This folder has no GitHub repository. Click to connect one.")
            self.repo_activity_btn.setToolTip(
                "Connect a GitHub repository to see its pull requests and "
                "commits")
            self.repo_activity_menu.hide()
        self.repo_activity_btn.setEnabled(connected)
        # the button's width changed: the path label gets what is left
        self._elide_path()

    def _show_repo_activity_menu(self) -> None:
        menu = self.repo_activity_menu
        # Measure it before showing so Qt never paints it at the raw anchor
        # first and then visibly shifts it back onto the screen.
        menu.ensurePolished()
        menu.adjustSize()
        menu.popup(anchored_popup_pos(self.repo_activity_btn, menu.sizeHint(),
                                      align_right=True))
        self.repoActivityRequested.emit(self.workspace.id)

    def reset_repo_activity(self) -> None:
        """Back to the loading line: nothing fetched yet for this folder."""
        self._repo_activity_shown = None
        self.repo_activity_menu.clear()
        self.repo_activity_menu.addAction(
            "Loading recent GitHub activity…").setEnabled(False)

    def show_repo_activity(self, pull_requests: list, commits: list,
                           error: str = "", repo_url: str = "") -> None:
        """Replace the menu with GitHub activity for this workspace. The same
        data again is a no-op, so a refresh that found nothing new never
        rebuilds a menu the user has open."""
        shown = (pull_requests, commits, error, repo_url)
        if shown == self._repo_activity_shown:
            return
        self._repo_activity_shown = shown
        menu = self.repo_activity_menu
        menu.clear()
        self._fill_repo_activity(menu, pull_requests, commits, error, repo_url)
        if menu.isVisible():
            # rebuilt while open: re-measure and re-anchor, as on popup
            menu.adjustSize()
            menu.move(anchored_popup_pos(self.repo_activity_btn,
                                         menu.sizeHint(), align_right=True))

    def _fill_repo_activity(self, menu, pull_requests: list, commits: list,
                            error: str, repo_url: str) -> None:
        if error:
            menu.addAction(error).setEnabled(False)
            return
        if not repo_url:
            menu.addAction("No recent activity found").setEnabled(False)
            return

        menu.addSection("Pull requests")
        for item in pull_requests:
            label = f"#{item['number']}  {item['title']}"
            if item.get("state") == "closed" and item.get("merged"):
                label += "  (merged)"
            elif item.get("state") == "closed":
                label += "  (closed)"
            menu.addAction(label, lambda url=item["url"]: self._open_activity_url(url))
        if not pull_requests:
            menu.addAction("No pull requests found").setEnabled(False)
        menu.addSeparator()
        menu.addAction("Open all pull requests",
                       lambda url=repo_url + "/pulls?q=is%3Apr":
                       self._open_activity_url(url))

        menu.addSection("Commits")
        for item in commits:
            message = item["message"].splitlines()[0]
            label = f"{item['sha'][:7]}  {message}"
            menu.addAction(label, lambda url=item["url"]: self._open_activity_url(url))
        if not commits:
            menu.addAction("No commits found").setEnabled(False)
        menu.addSeparator()
        menu.addAction("Open all commits",
                       lambda url=repo_url + "/commits":
                       self._open_activity_url(url))

    @staticmethod
    def _open_activity_url(url: str) -> None:
        from .. import fsopen
        fsopen.open_url(url)

    def set_path_text(self, path: str) -> None:
        self.path_label.setToolTip(path)
        self._full_path = path
        self._elide_path()

    def _elide_path(self) -> None:
        """Show the FULL path whenever it fits; elide only the overflow.

        The available width is computed from the header row itself (this
        widget's own width minus every OTHER item's natural width), never
        from the label's OWN current width — eliding against the label's own
        width is self-referential: once elided down, its sizeHint shrinks to
        match, so it never grows back even when the window widens (reported
        live: a wide window still showed "C:/Users…/ai-hive" with a large gap
        of empty space before the buttons)."""
        self._fit_header()
        path = getattr(self, "_full_path", self.workspace.project_path)
        fm = QFontMetrics(self.path_label.font())
        self.path_label.setText(fm.elidedText(
            path, Qt.TextElideMode.ElideMiddle, self._path_budget()))

    def _path_budget(self) -> int:
        """The width the header row leaves the path label. Its one spacer
        item, the stretch after the terminal button, takes only what the
        widgets leave, so it is not charged. QBoxLayout puts no spacing beside a
        hidden widget, so only the visible ones count: charging the hidden
        lanes box its 6px slot elided the path that much too early."""
        if getattr(self, "_header_lay", None) is None:
            return max(PATH_MIN_W, self.path_label.width())
        return max(PATH_MIN_W, self.width() - self._header_used())

    def _header_used(self) -> int:
        """The header row's width without the path label: margins, gaps and
        every other visible widget at its size hint."""
        hl = self._header_lay
        others = [hl.itemAt(i).widget() for i in range(hl.count())]
        others = [w for w in others if w is not None
                  and w is not self.path_label and not w.isHidden()]
        margins = hl.contentsMargins()
        return (margins.left() + margins.right()
                + hl.spacing() * len(others)
                + sum(w.sizeHint().width() for w in others))

    def _set_header_level(self, level: int) -> None:
        self._header_level = level
        self._header_compact = compact = level >= 2
        for btn, full, short in self._compact_labels:
            btn.setText(short if compact else full)
            btn.setProperty("compact", compact)
        for btn in self._tight_buttons:
            btn.setProperty("tight", level >= 1)
            repolish(btn)

    def _header_need(self, level: int) -> int:
        """The width the header row needs at `level`, path minimum included.
        Measured from the row as it stands, adjusted by what each visible
        tight button would gain or lose; a button's padding is the same
        whatever its text (Open repo / Connect to repo)."""
        cur = self._header_level
        delta = sum(w[cur] - w[level]
                    for b, w in self._level_widths.items()
                    if b.isVisibleTo(self.header))
        return self._header_used() - delta + PATH_MIN_W

    def _fit_header(self) -> None:
        """Full labels and padding while the full row fits, then trimmed
        side padding, and icons only for Map, Activity and New Agent when
        even that doesn't fit. The header's minimum is the compact row, so
        the splitter can narrow the page instead of squeezing the sidebar."""
        if getattr(self, "_header_lay", None) is None:
            return
        if self._level_widths is None:
            widths = {b: [] for b in self._tight_buttons}
            for level in range(3):
                if level != self._header_level:
                    self._set_header_level(level)
                for b, w in widths.items():
                    w.append(b.sizeHint().width())
            # _header_need adjusts from the current level. Go straight to
            # the one that fits instead of restyling the old level first.
            self._level_widths = widths
        need = [self._header_need(level) for level in range(3)]
        if self.header.minimumWidth() != need[2]:
            self.header.setMinimumWidth(need[2])
        width = self.width()
        level = 0 if width >= need[0] else 1 if width >= need[1] else 2
        if level != self._header_level:
            self._set_header_level(level)

    def changeEvent(self, event):
        super().changeEvent(event)
        # a theme or font change gives the labels new widths
        if event.type() in (QEvent.Type.StyleChange, QEvent.Type.FontChange):
            self._level_widths = None

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._elide_path()
        notice = getattr(self, "sync_notice", None)
        if notice is not None and not notice.isHidden():
            notice.place()

    def show_sync_notice(self, state: str, text: str,
                         hide_after_ms: int = 0) -> None:
        """The GitHub sync notice over this workspace (SyncNotice)."""
        if getattr(self, "sync_notice", None) is None:
            self.sync_notice = SyncNotice(self)
        self.sync_notice.show_state(state, text, hide_after_ms)

    # ------------------------------------------------------------- layout ---

    def set_layout(self, layout: str) -> None:
        self._layout = layout or "auto"
        self.grid_button.set_current(self._layout)
        self._retile()
        self._update_empty_state()

    def _on_layout_chosen(self, layout: str) -> None:
        self.set_layout(layout)                      # apply instantly
        self.layoutChosen.emit(self.workspace.id, layout)  # persist

    # ------------------------------------------------------------- cards ---

    def add_agent(self, agent: TerminalAgent) -> TerminalCard:
        return self.add_agents([agent])[0]

    def add_agents(self, agents) -> list[TerminalCard]:
        """Restore all the cards before laying out the grid. A fixed grid
        would otherwise recreate every remaining empty slot on each add."""
        cards = [self._make_card(agent) for agent in agents]
        if cards:
            self.cards.extend(cards)
            # A new agent must never be invisible behind a maximized sibling.
            self._exit_solo()
            self._retile()
            self._update_empty_state()
        return cards

    def _make_card(self, agent: TerminalAgent) -> TerminalCard:
        card = TerminalCard(agent, parent=self.grid_host)
        card.closeRequested.connect(self.closeRequested)
        card.focusGained.connect(self.remember_card)
        card.focusGained.connect(self.focusGained)
        card.scheduleRequested.connect(self.scheduleRequested)
        card.maximizeRequested.connect(self.toggle_solo)
        card.fileActivated.connect(
            lambda p: self.fileActivated.emit(self.workspace.id, p))
        card.laneActionRequested.connect(
            lambda aid, action: self.laneActionRequested.emit(
                self.workspace.id, aid, action))
        card.integration_info = self._integration_info_for
        return card

    def _integration_info_for(self, agent):
        fn = self.integration_info
        return fn(agent) if fn is not None else None

    def remove_agent(self, agent_id: str) -> None:
        card = next((c for c in self.cards if c.agent.id == agent_id), None)
        if card is None:
            return
        card.detach()
        self.cards.remove(card)
        if card is self._last_card:
            self._last_card = None
        # closing the maximized card auto-restores the tiling (never strand a
        # blank workspace pinned to a card that no longer exists)
        if card is self._solo_card:
            self._exit_solo()
        card.setParent(None)
        card.deleteLater()
        if self._batching:
            self._retile_owed = True
            return
        self._retile()
        self._update_empty_state()

    @contextlib.contextmanager
    def removals_batched(self):
        """Cards removed inside the block share one retile, run when it
        ends. Every retile resizes every card left, and each resize makes
        the TUI inside redraw: closing ten cards one retile at a time was a
        visible flicker. The cards that stay then fade back in over the
        snap (_soften_reflow), but only when a card went or one is still
        dimmed from fade_out_cards: with nothing moved, the fade would be a
        flash over a grid that never changed."""
        self._batching = True
        self._retile_owed = False
        try:
            yield
        finally:
            self._batching = False
            removed, self._retile_owed = self._retile_owed, False
            if removed:
                self._retile()
                self._update_empty_state()
            if removed or any(c.graphicsEffect() is not None
                              for c in self.cards):
                self._soften_reflow()

    def fade_out_cards(self, agent_ids, on_done) -> None:
        """Dissolve the cards of `agent_ids` one after another, then call
        `on_done` (at once when none of them is on screen: a hidden page, a
        card behind a maximized one). Cosmetic: nothing moves or resizes, so
        no TUI redraws, and the cards stay until the caller removes them."""
        cards = [c for c in self.cards
                 if c.agent.id in agent_ids and c.isVisible()]
        if not cards:
            on_done()
            return
        step = min(FADE_STEP_MAX_MS, FADE_BUDGET_MS // len(cards))
        group = QParallelAnimationGroup(self)
        for n, card in enumerate(cards):
            effect = QGraphicsOpacityEffect(card)
            effect.setOpacity(1.0)
            card.setGraphicsEffect(effect)
            seq = QSequentialAnimationGroup(group)
            seq.addPause(n * step)
            fade = QPropertyAnimation(effect, b"opacity", seq)
            fade.setDuration(FADE_OUT_MS)
            fade.setStartValue(1.0)
            fade.setEndValue(0.0)
            fade.setEasingCurve(QEasingCurve.Type.InOutSine)
            seq.addAnimation(fade)
            group.addAnimation(seq)
        group.finished.connect(on_done)
        group.start(QAbstractAnimation.DeletionPolicy.DeleteWhenStopped)

    def _soften_reflow(self) -> None:
        """After a batch of removals: the cards left (any that fade_out_cards
        dimmed too) ease up from half opacity, so the one snap into the new
        grid reads as a settle and not a jump."""
        if not self.isVisible():
            for c in self.cards:
                c.setGraphicsEffect(None)
            return
        group = QParallelAnimationGroup(self)
        for card in self.cards:
            if not card.isVisible():
                continue
            effect = QGraphicsOpacityEffect(card)
            effect.setOpacity(SETTLE_FROM)
            card.setGraphicsEffect(effect)
            a = QPropertyAnimation(effect, b"opacity", group)
            a.setDuration(SETTLE_MS)
            a.setStartValue(SETTLE_FROM)
            a.setEndValue(1.0)
            a.setEasingCurve(QEasingCurve.Type.OutCubic)
        if group.animationCount() == 0:
            group.deleteLater()
            return
        # a card's effect is dropped once it is back to full opacity: an
        # offscreen render per paint is no cost to keep on a live TUI
        group.finished.connect(self._drop_card_effects)
        group.start(QAbstractAnimation.DeletionPolicy.DeleteWhenStopped)

    def _drop_card_effects(self) -> None:
        for card in self.cards:     # only live cards: a closed one is gone
            card.setGraphicsEffect(None)

    def card_for(self, agent_id: str) -> TerminalCard | None:
        return next((c for c in self.cards if c.agent.id == agent_id), None)

    def lead_card(self) -> TerminalCard | None:
        """The top-left card (both tilings fill row by row from cards[0]), or
        the maximized card while one is soloed, since it's the only one shown."""
        if self._solo_card is not None and self._solo_card in self.cards:
            return self._solo_card
        return self.cards[0] if self.cards else None

    def remember_card(self, card: TerminalCard) -> None:
        self._last_card = card

    def return_card(self) -> TerminalCard | None:
        """The card to focus when the user opens this workspace: the one they
        were last on, or the lead card before any had focus. A maximized card
        wins, since it's the only one shown."""
        if self._solo_card is None and self._last_card in self.cards:
            return self._last_card
        return self.lead_card()

    def step_card(self, card: "TerminalCard | None",
                  step: int) -> "TerminalCard | None":
        """Ctrl+Tab: the card `step` places after `card` in reading order,
        wrapping at both ends, or the lead card when `card` isn't on this
        page. Both tilings fill row by row from cards[0], so list order is
        left to right along a row, then the next row down. While a card is
        maximized the maximize moves to the returned card, which is
        otherwise hidden, and the step counts from the maximized card, the
        one on screen, not from a hidden one that still has focus."""
        if not self.cards:
            return None
        if self._solo_card is not None:
            card = self._solo_card
        if card not in self.cards:
            return self.lead_card()
        card = self.cards[(self.cards.index(card) + step) % len(self.cards)]
        if self._solo_card is not None:
            self.maximize_card(card)
        return card

    def running_count(self) -> int:
        return sum(1 for c in self.cards if c.agent.is_running())

    def toggle_solo(self, card: "TerminalCard") -> None:
        # maximize this card (or restore if it's already the soloed one). Pure
        # view change: siblings are only hidden, their agents keep running.
        self._solo_card = None if self._solo_card is card else card
        for c in self.cards:
            c.set_maximized(c is self._solo_card)
        self._retile()

    def maximize_card(self, card: "TerminalCard") -> None:
        """Ctrl+Up: show only `card`. Unlike toggle_solo, asking again for the
        card that is already maximized leaves it alone."""
        if card in self.cards and card is not self._solo_card:
            self.toggle_solo(card)

    def restore_tiling(self) -> None:
        """Ctrl+Down: bring every card back. A no-op when nothing is soloed."""
        if self._solo_card is not None:
            self.toggle_solo(self._solo_card)

    def _exit_solo(self) -> None:
        if self._solo_card is None:
            return
        self._solo_card = None
        for c in self.cards:
            c.set_maximized(False)

    # --------------------------------------------------- drag-to-reorder ---

    def _card_by_id(self, agent_id: str) -> "TerminalCard | None":
        return next((c for c in self.cards if c.agent.id == agent_id), None)

    def _reorderable(self, event) -> bool:
        # only our own card-reorder drags, and never while soloed (one visible
        # card) or with fewer than two cards to shuffle
        return (event.mimeData().hasFormat(CARD_REORDER_MIME)
                and self._solo_card is None and len(self.cards) > 1)

    def _drag_enter(self, event) -> None:
        if not self._reorderable(event):
            return
        aid = bytes(event.mimeData().data(CARD_REORDER_MIME)).decode("utf-8")
        self._drag_card = self._card_by_id(aid)
        if self._drag_card is None:      # a drag from another workspace's card
            return
        event.acceptProposedAction()
        self._position_indicator(self._drop_index(event.position().toPoint()))

    def _drag_move(self, event) -> None:
        if self._drag_card is None or not self._reorderable(event):
            return
        event.acceptProposedAction()
        self._position_indicator(self._drop_index(event.position().toPoint()))

    def _drag_leave(self, event) -> None:
        self._drop_indicator.hide()

    def _drop(self, event) -> None:
        if self._drag_card is None:
            self._drop_indicator.hide()
            return
        self._drop_indicator.hide()
        idx = self._drop_index(event.position().toPoint())
        card = self._drag_card
        self._drag_card = None
        event.acceptProposedAction()
        self._reorder_to(card, idx)

    def _drop_index(self, pos) -> int:
        """Insertion index (among the cards OTHER than the dragged one) for a
        cursor at `pos` in grid-host coordinates. A card counts as 'before' the
        cursor when the cursor is below its row, or within its row band and to
        its right — reading order, so it works for any grid shape."""
        idx = 0
        for c in self.cards:
            if c is self._drag_card:
                continue
            g = c.geometry()
            cy, half = g.center().y(), g.height() / 2
            below_row = pos.y() > cy + half
            same_row = abs(pos.y() - cy) <= half
            if below_row or (same_row and pos.x() > g.center().x()):
                idx += 1
        return idx

    def _position_indicator(self, idx: int) -> None:
        """Show the gold insertion bar at the boundary for insertion `idx`
        (left edge of the card that would be pushed right, or after the last)."""
        others = [c for c in self.cards if c is not self._drag_card]
        if not others:
            self._drop_indicator.hide()
            return
        idx = max(0, min(idx, len(others)))
        if idx < len(others):
            g = others[idx].geometry()
            x = g.left() - 5
            y, h = g.top(), g.height()
        else:                                   # after the last card
            g = others[-1].geometry()
            x = g.right() + 1
            y, h = g.top(), g.height()
        self._drop_indicator.setGeometry(int(x), int(y), 4, int(h))
        self._drop_indicator.show()
        self._drop_indicator.raise_()

    def _reorder_to(self, card: "TerminalCard", idx: int) -> None:
        """Move `card` to insertion index `idx`, re-tile, animate the reflow,
        and persist the new order. No-ops if the order is unchanged."""
        others = [c for c in self.cards if c is not card]
        idx = max(0, min(idx, len(others)))
        new = others[:idx] + [card] + others[idx:]
        if [c.agent.id for c in new] == [c.agent.id for c in self.cards]:
            return
        old_geoms = {c: QRect(c.geometry()) for c in self.cards}
        self.cards = new
        self._retile()
        self.grid.activate()          # finalize geometries + clear the layout's
        #                               dirty flag, so the queued LayoutRequest
        #                               won't override the animation below
        self._animate_reflow(old_geoms)
        self.reorderCommitted.emit(self.workspace.id,
                                   [c.agent.id for c in self.cards])

    def _animate_reflow(self, old_geoms: dict) -> None:
        """Tween every card that moved from its old cell to its new one — the
        'snap into place' feel. Purely cosmetic: the cards are already at their
        correct final geometries (from _retile); this only eases them there."""
        group = QParallelAnimationGroup(self)
        for c in self.cards:
            new_g = QRect(c.geometry())
            old_g = old_geoms.get(c)
            if old_g is None or old_g == new_g:
                continue
            c.setGeometry(old_g)
            a = QPropertyAnimation(c, b"geometry", group)
            a.setDuration(180)
            a.setStartValue(old_g)
            a.setEndValue(new_g)
            a.setEasingCurve(QEasingCurve.Type.OutCubic)
        if group.animationCount() == 0:
            group.deleteLater()
            return
        self._reflow_anim = group     # hold a ref (else GC'd mid-flight)
        group.start(QAbstractAnimation.DeletionPolicy.DeleteWhenStopped)

    # ------------------------------------------------------------ tiling ---

    def _retile(self) -> None:
        for slot in self._empty_slots:  # stateless placeholders: recreate
            slot.setParent(None)
            slot.deleteLater()
        self._empty_slots = []

        n = len(self.cards)
        self.grid_host.setUpdatesEnabled(False)
        try:
            while self.grid.count():
                self.grid.takeAt(0)  # detaches items; agent cards survive
            parsed = parse_layout(self._layout)
            if self._solo_card is not None and self._solo_card in self.cards:
                # SOLO: one card fills the whole area, siblings hidden (their
                # processes are untouched). Wins over both AUTO and FIXED.
                for card in self.cards:
                    card.setVisible(card is self._solo_card)
                self.grid.addWidget(self._solo_card, 0, 0, 1, 1)
                rows, vcols = 1, 1
            elif parsed is None:  # AUTO
                plan = compute_grid(n)
                for card, cell in zip(self.cards, plan.cells):
                    self.grid.addWidget(card, cell.row, cell.col,
                                        cell.row_span, cell.col_span)
                    card.setVisible(True)
                rows, vcols = plan.rows, plan.vcols
            else:  # FIXED R×C with empty slots
                ep = explicit_grid(parsed[0], parsed[1], n)
                for card, cell in zip(self.cards, ep.agent_cells):
                    self.grid.addWidget(card, cell.row, cell.col, 1, 1)
                    card.setVisible(True)
                for cell in ep.empty_cells:
                    slot = EmptySlot(self.workspace.id, self.grid_host)
                    slot.addRequested.connect(self.addRequested)
                    self.grid.addWidget(slot, cell.row, cell.col, 1, 1)
                    self._empty_slots.append(slot)
                rows, vcols = ep.rows, ep.cols

            # reset stretch up to the historical max (QGridLayout never shrinks
            # its row/col count — leftover stretch is the phantom-gap bug)
            self._hist_rows = max(self._hist_rows, rows, self.grid.rowCount())
            self._hist_vcols = max(self._hist_vcols, vcols, self.grid.columnCount())
            for c in range(self._hist_vcols):
                self.grid.setColumnStretch(c, 1 if c < vcols else 0)
            for r in range(self._hist_rows):
                self.grid.setRowStretch(r, 1 if r < rows else 0)
        finally:
            self.grid_host.setUpdatesEnabled(True)
        self.grid.invalidate()

    def _update_empty_state(self) -> None:
        # a fixed layout always shows its grid (empty slots invite adding);
        # auto with zero cards shows the hint label
        has_content = bool(self.cards) or parse_layout(self._layout) is not None
        self.empty.setVisible(not has_content)
        self.scroll.setVisible(has_content)
