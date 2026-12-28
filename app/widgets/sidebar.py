"""Sidebar: the WORKSPACES panel — rows, badges, inline rename, collapse,
drag-reorder, (M2) collapsible categories, and an inline file explorer.

The panel is a model-driven `QTreeWidget`: `Sidebar._nodes` is the ordered list
of top-level nodes (workspaces and, in M2, categories with workspace children),
and `rebuild()` recreates the tree's items + custom row widgets from that model.
Drag-and-drop never moves Qt items directly (that would strand the rich
`setItemWidget` row widgets); instead a drop mutates `_nodes` and rebuilds, which
keeps ordering, category membership, and persistence driven by a single source
of truth. Rows themselves initiate the `QDrag` (they cover the viewport, so the
view can't), and the tree resolves the drop target + position.

Two things expand INLINE under a workspace row as child items (folder-tree
style), each toggled by a hover control and both rebuilt from state — never by
moving items: the AGENT list (count-badge / "?" click → `_expanded_ws`) and the
FILE explorer (the ▸ toggle → `_expanded_files`). The file explorer is a lazy,
VS Code-style tree: `_add_file_rows`/`_add_dir_children` scandir the workspace
root (`files_root_provider`) and recurse only into directories the user has
opened (`_expanded_dirs`, relative paths). A `QFileSystemWatcher` on the visible
dirs refreshes it when files change on disk. `reveal_file` scrolls to +
highlights a file (used when a path is Ctrl+clicked in a conversation). The
coarse per-workspace open/closed set persists (`filesToggled` → the session
"ui" blob); per-directory expansion + the reveal highlight are transient like
the agent expansion — in-memory, rebuild-only, never marking the session dirty.

The header also has a SEARCH toggle (magnifier next to "add category"): clicking
it reveals an overlay `QLineEdit` positioned by hand over the WORKSPACES title +
count (`_position_search`), and each keystroke recomputes highlight sets
(`_apply_search`) — a workspace matches on its name or on any agent's
name/summary (`_agent_haystack`), a matching agent's workspace is auto-expanded
to reveal it, and matches get a `search_hit` tint (`set_search_hit`). Search is
transient too: it saves/restores the pre-search expansion and never persists.

The header's buttons are square and the same size, with painted icons
(`header_icons`), so they sit on one line with the title. The sidebar is
resizable, so `_fit_header` spends the width it has: wider gaps on a wide
rail, then smaller buttons, and on the narrowest rail it drops the count
before it clips the WORKSPACES title.
"""

import contextlib
import os
import uuid

from PySide6.QtCore import (QAbstractAnimation, QEasingCurve, QEvent,
                            QFileSystemWatcher, QMimeData, QPoint,
                            QPropertyAnimation, QRect, QRectF, QSize, Qt, QTimer,
                            Signal)
from PySide6.QtGui import (QAction, QColor, QDrag, QFont, QFontMetrics,
                           QPainter, QPen, QPixmap)
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QFrame,
                               QHBoxLayout, QLabel, QLineEdit, QMenu,
                               QSizePolicy, QToolButton, QToolTip, QTreeWidget,
                               QTreeWidgetItem, QVBoxLayout, QWidget)

from .. import scheduled_send, tooltips
from ..filetypes import EMOJI_FONT, FOLDER_ICON, FOLDER_OPEN_ICON, file_icon
from ..process_worker import describe_pid
from ..terminal_agent import AgentStatus
from ..ui_theme import Palette, repolish
from .activity_panel import _ICON
from .header_icons import (AddWorkspaceButton, CloudSyncButton,
                           SidebarIconButton)
from .ornaments import (AgentCountBadge, ElidingLabel, FadingLabel,
                        OrnamentDivider, WorkspaceSpinner,
                        close_on_anchor_press, working_pulse)
from ..perf_sections import perf_section

SIDEBAR_WIDTH = 230
ROW_HEIGHT = 44
CAT_HEIGHT = 32
AGENT_HEIGHT = 34
TREE_ROW_HEIGHT = 24
# soft cap on entries shown per directory — a huge folder (node_modules) would
# otherwise stall paint; the overflow collapses to a muted "… N more" row
FILE_TREE_CAP = 800


def _agent_haystack(agent) -> str:
    """Lowercased 'name + summary' text for sidebar search matching. The summary
    is the agent's live one-liner (assigned task, else its AI conversation
    title) — the same text shown beside the name in the inline agent list."""
    name = getattr(getattr(agent, "spec", None), "name", "") or ""
    get = getattr(agent, "summary", None)
    summary = (get() if callable(get) else getattr(agent, "current_task", "")) or ""
    return f"{name} {summary}".lower()

# drag payload: b"workspace:<id>" or b"category:<id>"
NODE_MIME = "application/x-aihive-sidebar-node"


def ws_state(stats: dict) -> str:
    """A workspace's status light, the key into `AgentCountBadge._STATE_COLOR`.
    Shared by the row's count badge and the collapsed rail, so the two never
    disagree. Amber pulses ONLY when an agent is actually working; a
    running-but-quiet agent (standby, no errors) reads green. Working wins over
    a stale error, so an active row is amber even if a sibling errored. Red is
    only for an agent that crashed, failed or exited with an error. A row
    where no agent has a live process (all asleep to free memory, stopped,
    or not started yet) reads grey, a shade stronger than an empty row's.
    Green needs at least one running agent: a requested stop ends EXITED_OK,
    so keying grey on the sleepers alone left a hand-stopped row green."""
    total = stats.get("total", 0)
    if not total:
        return "empty"
    if stats.get("busy", 0) > 0:
        return "working"
    if stats.get("error", 0) > 0:
        return "error"
    return "idle" if stats.get("active", 0) > 0 else "stopped"


class WorkspaceRow(QFrame):
    """One sidebar workspace row: status badge, name (+ inline rename),
    working-count spinner. Initiates a drag past the drag threshold. Open
    folder / delete workspace live in the workspace header bar now (not
    duplicated here as hover buttons)."""

    selected = Signal(str)              # ws_id
    renameCommitted = Signal(str, str)  # ws_id, new name
    agentsRequested = Signal(str)       # ws_id (count-badge clicked; M3)
    filesRequested = Signal(str)        # ws_id (file-tree toggle clicked)

    # clear air kept between the end of the name's ink and the first badge
    _ICON_TEXT_GAP = 6

    def __init__(self, ws_id: str, name: str, folder: str, parent=None):
        super().__init__(parent)
        self.ws_id = ws_id
        self._renaming = False
        self._folder = folder
        self._press_pos: QPoint | None = None
        self._last_stats = {"total": 0, "active": 0, "idle": 0, "error": 0}
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setProperty("active", False)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(ROW_HEIGHT)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 4, 10, 4)  # right margin mirrors the left
        lay.setSpacing(8)

        # the agent tally doubles as the workspace's status light
        self.count_badge = AgentCountBadge(self)
        self.count_badge.setObjectName("WsCount")
        self.count_badge.clicked.connect(
            lambda: self.agentsRequested.emit(self.ws_id))

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(0)
        self.name_label = FadingLabel(name, self)
        self.name_label.setObjectName("WsName")
        # allowed to shrink all the way to 0: the icons/badges to its right
        # must NEVER be squeezed out or collapsed behind a "..." overflow to
        # make room for the name — the name concedes the space instead. What
        # it concedes is INK, not width: the badges are painted over the
        # label's right end (see _icon_stack below), and the label fades its
        # text out just before them (_fade_name_under_icons), so a long name
        # dissolves into the row instead of colliding with a gear or a
        # spinner. Nothing is elided: on a row with no badges lit the name
        # gets the whole row and paints in full.
        self.name_label.setMinimumWidth(0)
        # ...and an Ignored width policy so the layout believes it. A plain
        # QLabel reports its whole text as its minimumSizeHint, which the row
        # then inherits: the tree column grew to fit the longest NAME (333px
        # measured against a 230px sidebar) and pushed the badge stack, pinned
        # to the row's right edge, clean out of the visible column - the same
        # "an icon is missing" failure the stack exists to prevent, arriving
        # from the opposite direction.
        self.name_label.setSizePolicy(QSizePolicy.Policy.Ignored,
                                      QSizePolicy.Policy.Preferred)
        self.rename_edit = QLineEdit(self)
        self.rename_edit.setObjectName("WsRenameEdit")
        self.rename_edit.hide()
        text_col.addWidget(self.name_label)
        text_col.addWidget(self.rename_edit)

        # inline file-tree toggle (a caret that turns as the tree opens) —
        # ALWAYS visible (it sits between the count badge and the name) so the
        # file explorer is a first-class, discoverable affordance.
        self.tree_btn = QToolButton(self)
        self.tree_btn.setObjectName("WsTreeBtn")
        self.tree_btn.setText("▸")
        self.tree_btn.setToolTip("Show files")
        self.tree_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.tree_btn.clicked.connect(
            lambda: self.filesRequested.emit(self.ws_id))

        # "?" notification: an agent here is waiting for the user (a permission
        # prompt or a question). Clicking it opens the agent dropdown so the
        # user can see WHICH agent and jump to it.
        self.q_badge = QToolButton(self)
        self.q_badge.setObjectName("WsQ")
        self.q_badge.setText("?")
        self.q_badge.setToolTip("An agent is waiting for your input")
        self.q_badge.setCursor(Qt.CursorShape.PointingHandCursor)
        self.q_badge.hide()
        self.q_badge.clicked.connect(
            lambda: self.agentsRequested.emit(self.ws_id))

        # hourglass + count: agent(s) here were cut off by the plan usage limit
        # and haven't resumed yet (manually or via auto-continue). Same click
        # target as the "?" badge — open the dropdown so the user can see WHICH
        # agent and jump to it. Text carries the count since more than one
        # agent can be stuck on the same window.
        self.limit_badge = QToolButton(self)
        self.limit_badge.setObjectName("WsLimit")
        self.limit_badge.setCursor(Qt.CursorShape.PointingHandCursor)
        self.limit_badge.hide()
        self.limit_badge.clicked.connect(
            lambda: self.agentsRequested.emit(self.ws_id))

        # stopwatch + count: agent(s) here are holding a message the user
        # deferred (Ctrl+Shift+Enter). Same click target as the two badges
        # above. No countdown here on purpose: the row would then have to
        # repaint every second for every workspace, and the card already shows
        # the time. This just says "something is queued over here".
        self.sched_badge = QToolButton(self)
        self.sched_badge.setObjectName("WsSched")
        self.sched_badge.setCursor(Qt.CursorShape.PointingHandCursor)
        self.sched_badge.hide()
        self.sched_badge.clicked.connect(
            lambda: self.agentsRequested.emit(self.ws_id))

        # gear + count: agent(s) here are idle (not busy) but a background
        # command they started (a Bash run_in_background call, a shell's
        # `cmd &`) is still running. Same click target as the badges above.
        self.bg_badge = QToolButton(self)
        self.bg_badge.setObjectName("WsBgShell")
        self.bg_badge.setCursor(Qt.CursorShape.PointingHandCursor)
        self.bg_badge.hide()
        self.bg_badge.clicked.connect(
            lambda: self.agentsRequested.emit(self.ws_id))

        # a sweeping-arc throbber with the WORKING count; pinned far-right
        self.work_spinner = WorkspaceSpinner(self)
        self.work_spinner.setObjectName("WsSpinner")

        lay.addWidget(self.count_badge)
        lay.addWidget(self.tree_btn)      # always-visible file-explorer caret
        lay.addLayout(text_col, 1)

        # every status badge lives OUTSIDE `lay`, in their own tiny widget with
        # its own layout, positioned by hand (_position_icon_stack) pinned to
        # the row's right edge and RAISED above the name. A shared QHBoxLayout
        # with the name would fight it for width and, once enough badges lit
        # up at once (measured: three badges at once already strains the
        # 230px sidebar), the layout engine crushes the losers down to a
        # sliver — small enough that Qt's own button painter starts eliding
        # their glyph+count text down to a bare "…", which is the exact
        # "icons collapse under a ...' the user reported (and had
        # pre-emptively asked to avoid). Living outside `lay` means this stack
        # is sized ONLY from its own visible children's natural width, so it
        # is NEVER a party to that squeeze; the name concedes the space
        # instead by shrinking (down to 0, see name_label above), up to and
        # including being covered outright.
        self._icon_stack = QWidget(self)
        icon_lay = QHBoxLayout(self._icon_stack)
        icon_lay.setContentsMargins(0, 0, 0, 0)
        icon_lay.setSpacing(8)
        icon_lay.addWidget(self.sched_badge)
        icon_lay.addWidget(self.limit_badge)
        icon_lay.addWidget(self.bg_badge)
        icon_lay.addWidget(self.q_badge)
        icon_lay.addWidget(self.work_spinner)
        self._icon_stack.raise_()

        self.rename_edit.returnPressed.connect(self._commit_rename)
        self.rename_edit.installEventFilter(self)
        self._position_icon_stack()

    # -------------------------------------------------------- icon stack ---

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._position_icon_stack()

    def _position_icon_stack(self) -> None:
        """Pin the icon stack to the row's right edge, sized to exactly what
        its currently-visible children need — never squeezed, never elided."""
        self._icon_stack.adjustSize()
        w, h = self._icon_stack.width(), self._icon_stack.height()
        margin = self.layout().contentsMargins().right()
        x = self.width() - w - margin
        # in the rare case where every badge is lit at once and there simply
        # isn't 230px of room, prefer covering the count badge/name over
        # letting the stack hang off the row's LEFT edge (which would clip
        # its leftmost icon instead of just overlapping other chrome) — clamp
        # so the stack always stays fully inside the row when it can fit at
        # all, and is right-anchored (never left-clipped) when it can't.
        x = max(0, x)
        y = (self.height() - h) // 2
        self._icon_stack.move(x, y)
        self._fade_name_under_icons(x, w)

    def _fade_name_under_icons(self, stack_x: int, stack_w: int) -> None:
        """Tell the name where the badge stack starts, so its text dissolves
        into the row rather than painting through the icons.

        This is the readability half of the overlay above: the stack is raised
        over the name and owns no layout width, so without it a name long
        enough to reach the badges renders its letters and their glyphs in the
        same pixels (live report: a gear and a spinner sitting inside "Video
        Production"). The fade is driven by the stack's MEASURED position, so
        it tracks exactly which badges happen to be lit, and it is dropped
        entirely the moment none are - a quiet row is a plain label again."""
        if stack_w <= 2:            # nothing lit: the name owns the whole row
            self.name_label.set_fade_x(None)
            return
        left = self.name_label.mapFrom(self, QPoint(stack_x, 0)).x()
        self.name_label.set_fade_x(left - self._ICON_TEXT_GAP)

    # ------------------------------------------------------------- state ---

    def set_active(self, active: bool) -> None:
        if self.property("active") != active:
            self.setProperty("active", active)
            repolish(self)
            # The name's color comes from `WorkspaceRow[active] #WsName`, and
            # Qt does not re-evaluate a child's rules when the parent's
            # property flips: the old active row kept its gold name.
            repolish(self.name_label)

    def set_search_hit(self, hit: bool) -> None:
        """Tint the row when it matches the active sidebar search."""
        if bool(self.property("search_hit")) != bool(hit):
            self.setProperty("search_hit", bool(hit))
            repolish(self)

    def set_name(self, name: str) -> None:
        self.name_label.setText(name)

    def set_folder(self, folder: str) -> None:
        self._folder = folder
        self.set_stats(self._last_stats)  # folder lives in the tooltip now

    def set_stats(self, stats: dict) -> None:
        self._last_stats = dict(stats)
        busy = stats.get("busy", 0)      # actively streaming output = working
        running = stats.get("active", 0)  # process alive (may be idle at prompt)
        e = stats.get("error", 0)
        total = stats.get("total", 0)
        self.count_badge.set_state(total, ws_state(stats))
        # the right-edge spinner mirrors just the working count (hidden at 0)
        self.work_spinner.set_count(busy)
        # the "?" shows when any agent is waiting for the user (hidden at 0)
        waiting = stats.get("waiting", 0)
        self.q_badge.setVisible(waiting > 0)
        if waiting > 0:
            self.q_badge.setToolTip(
                f"{waiting} agent(s) waiting for your input, click to see who")
        # the hourglass + count shows agent(s) cut off by the plan usage limit
        # and not yet resumed; hidden the instant the count drops back to 0
        # (a resume, manual or auto-continue), same live wiring as "?" above
        blocked = stats.get("limit_blocked", 0)
        self.limit_badge.setVisible(blocked > 0)
        if blocked > 0:
            self.limit_badge.setText(f"⏳{blocked}")
            self.limit_badge.setToolTip(
                f"{blocked} agent(s) stopped by the usage limit, "
                "click to see who")
        # the stopwatch + count shows agent(s) holding a deferred message
        scheduled = stats.get("scheduled", 0)
        self.sched_badge.setVisible(scheduled > 0)
        if scheduled > 0:
            self.sched_badge.setText(f"⏱{scheduled}")
            self.sched_badge.setToolTip(
                f"{scheduled} agent(s) with a scheduled message, "
                "click to see who")
        # the gear + count shows agent(s) idle but waiting on a background
        # command they started to finish (see TerminalAgent.poll_bg_shell)
        bg = stats.get("bg_shell", 0)
        self.bg_badge.setVisible(bg > 0)
        if bg > 0:
            self.bg_badge.setText(f"⚙{bg}")
            self.bg_badge.setToolTip(
                f"{bg} agent(s) idle but still waiting on a background "
                "command to finish, click to see who")
        tip = (f"{total} agent(s): {busy} working, {running} running, "
               f"{e} error, {waiting} waiting, {blocked} limit-stopped, "
               f"{scheduled} scheduled, {bg} background-shell, "
               f"{stats.get('asleep', 0)} asleep")
        self.setToolTip(f"{tip}\n{self._folder}" if self._folder else tip)
        # any of the above may have changed the icon stack's visible children
        # (and so its natural width) — re-pin it to the right edge
        self._position_icon_stack()

    # ------------------------------------------------------------ rename ---

    def start_rename(self) -> None:
        self._renaming = True
        self.rename_edit.setText(self.name_label.text())
        self.name_label.hide()
        self.rename_edit.show()
        self.rename_edit.setFocus()
        self.rename_edit.selectAll()

    def _commit_rename(self) -> None:
        # Guard against re-entrancy: _end_rename()'s hide() delivers a
        # synchronous FocusOut which routes right back here. Without the
        # flag, Escape would commit instead of cancel and Enter would
        # commit twice.
        if not self._renaming:
            return
        name = self.rename_edit.text().strip()
        self._end_rename()
        if name and name != self.name_label.text():
            self.renameCommitted.emit(self.ws_id, name)

    def _end_rename(self) -> None:
        self._renaming = False
        self.rename_edit.hide()
        self.name_label.show()

    # ------------------------------------------------------------ events ---

    def eventFilter(self, obj, event):
        if obj is self.rename_edit:
            if (event.type() == QEvent.Type.KeyPress
                    and event.key() == Qt.Key.Key_Escape):
                self._end_rename()  # true cancel
                return True
            if event.type() == QEvent.Type.FocusOut:
                # a context-menu popup is not a real focus loss
                if event.reason() != Qt.FocusReason.PopupFocusReason:
                    self._commit_rename()
        return super().eventFilter(obj, event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_pos = event.position().toPoint()
        self.selected.emit(self.ws_id)
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        # start a drag once the pointer leaves the click threshold (but never
        # while inline-renaming, which owns the mouse for text selection)
        if (self._press_pos is not None and not self._renaming
                and event.buttons() & Qt.MouseButton.LeftButton):
            moved = (event.position().toPoint()
                     - self._press_pos).manhattanLength()
            if moved >= QApplication.startDragDistance():
                self._press_pos = None
                start_node_drag(self, "workspace", self.ws_id)
                return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self._press_pos = None
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        self.start_rename()
        super().mouseDoubleClickEvent(event)

    def set_files_open(self, is_open: bool) -> None:
        """Reflect the file-tree open state in the toggle caret (▾ open / ▸)."""
        self.tree_btn.setText("▾" if is_open else "▸")
        self.tree_btn.setToolTip("Hide files" if is_open else "Show files")


class CategoryRow(QFrame):
    """A collapsible category header: disclosure caret + editable name + a
    child-count chip + hover delete. Draggable (categories reorder at the top
    level only, they never nest). A click on the caret or anywhere on the
    row expands/collapses its workspaces, and a double-click on the name text
    renames. A click on the name text waits out the double-click interval
    before it toggles (`_name_click`), so a rename never collapses the group
    first. A click anywhere else toggles on release, with no delay."""

    toggled = Signal(str)               # cat_id (caret or row clicked)
    renameCommitted = Signal(str, str)  # cat_id, new name
    deleteRequested = Signal(str)       # cat_id

    def __init__(self, cat_id: str, name: str, collapsed: bool,
                 count: int = 0, parent=None):
        super().__init__(parent)
        self.cat_id = cat_id
        self._renaming = False
        self._collapsed = collapsed
        self._press_pos: QPoint | None = None
        # a click on the name text toggles only once no second click follows
        self._name_click = QTimer(self)
        self._name_click.setSingleShot(True)
        self._name_click.timeout.connect(
            lambda: self.toggled.emit(self.cat_id))
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setObjectName("WsCategory")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(CAT_HEIGHT)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(8, 2, 10, 2)
        lay.setSpacing(6)

        self.caret = QToolButton(self)
        self.caret.setObjectName("CatCaret")
        self.caret.setCursor(Qt.CursorShape.PointingHandCursor)
        self.caret.setText("▸" if collapsed else "▾")
        self.caret.clicked.connect(lambda: self.toggled.emit(self.cat_id))

        self.name_label = QLabel(name, self)
        self.name_label.setObjectName("CatName")
        self.rename_edit = QLineEdit(self)
        self.rename_edit.setObjectName("WsRenameEdit")
        self.rename_edit.hide()
        self.rename_edit.returnPressed.connect(self._commit_rename)
        self.rename_edit.installEventFilter(self)

        self.count_label = QLabel(str(count), self)
        self.count_label.setObjectName("CatCount")

        self.delete_btn = QToolButton(self)
        self.delete_btn.setObjectName("WsDelete")
        self.delete_btn.setText("✖")  # heavy multiplication x — thicker than ✕
        self.delete_btn.setToolTip("Delete category (its workspaces move out)")
        self.delete_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.delete_btn.hide()
        self.delete_btn.clicked.connect(
            lambda: self.deleteRequested.emit(self.cat_id))

        lay.addWidget(self.caret)
        lay.addWidget(self.name_label, 1)
        lay.addWidget(self.rename_edit, 1)
        lay.addWidget(self.count_label)
        lay.addWidget(self.delete_btn)

    def set_collapsed(self, collapsed: bool) -> None:
        self._collapsed = collapsed
        self.caret.setText("▸" if collapsed else "▾")

    def set_count(self, count: int) -> None:
        self.count_label.setText(str(count))

    # ------------------------------------------------------------ rename ---

    def start_rename(self) -> None:
        self._renaming = True
        self.rename_edit.setText(self.name_label.text())
        self.name_label.hide()
        self.rename_edit.show()
        self.rename_edit.setFocus()
        self.rename_edit.selectAll()

    def _commit_rename(self) -> None:
        if not self._renaming:
            return
        name = self.rename_edit.text().strip()
        self._end_rename()
        if name and name != self.name_label.text():
            self.renameCommitted.emit(self.cat_id, name)

    def _end_rename(self) -> None:
        self._renaming = False
        self.rename_edit.hide()
        self.name_label.show()

    def eventFilter(self, obj, event):
        if obj is self.rename_edit:
            if (event.type() == QEvent.Type.KeyPress
                    and event.key() == Qt.Key.Key_Escape):
                self._end_rename()
                return True
            if event.type() == QEvent.Type.FocusOut:
                if event.reason() != Qt.FocusReason.PopupFocusReason:
                    self._commit_rename()
        return super().eventFilter(obj, event)

    # ------------------------------------------------------------ events ---

    def _on_name_text(self, pos: QPoint) -> bool:
        """True when `pos` (row coords) lands on the drawn name text, not on
        the empty stretch the label fills to its right."""
        lab = self.name_label
        if not lab.isVisible():
            return False
        text_w = lab.fontMetrics().horizontalAdvance(lab.text())
        text_rect = QRect(lab.geometry().topLeft(), QSize(text_w, lab.height()))
        return text_rect.adjusted(-2, 0, 2, 0).contains(pos)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_pos = event.position().toPoint()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if (self._press_pos is not None and not self._renaming
                and event.buttons() & Qt.MouseButton.LeftButton):
            moved = (event.position().toPoint()
                     - self._press_pos).manhattanLength()
            if moved >= QApplication.startDragDistance():
                self._press_pos = None
                # a drag swallows this row's Leave, and a drop rebuilds the
                # tree, so the row may be gone once the drag returns. Drop
                # the hover look now rather than leave it stuck on
                self._set_hover(False)
                start_node_drag(self, "category", self.cat_id)
                return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        # a press that never turned into a drag is a click: toggle the group
        pos = event.position().toPoint()
        clicked = (self._press_pos is not None
                   and event.button() == Qt.MouseButton.LeftButton
                   and not self._renaming and self.rect().contains(pos))
        self._press_pos = None
        if clicked:
            if self._on_name_text(pos):
                self._name_click.start(QApplication.doubleClickInterval())
            else:
                self.toggled.emit(self.cat_id)
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if (event.button() == Qt.MouseButton.LeftButton
                and not self._renaming):
            if (self._name_click.isActive()
                    and self._on_name_text(event.position().toPoint())):
                self._name_click.stop()
                self.start_rename()
            else:
                # the second click of a fast pair off the name counts as a
                # click of its own and toggles on release. If the first one
                # landed on the name, its pending toggle is dropped, or the
                # pair toggles twice and the group flickers back
                self._name_click.stop()
                self._press_pos = event.position().toPoint()
        super().mouseDoubleClickEvent(event)

    def _set_hover(self, on: bool) -> None:
        """Show the delete button and flag the row for the hover QSS. The
        tint, caret and count all restyle off this property, not :hover,
        because Qt never repolishes children when their parent's hover state
        flips."""
        self.delete_btn.setVisible(on)
        self.setProperty("hover", on)
        for w in (self, self.caret, self.count_label):
            repolish(w)

    def enterEvent(self, event):
        self._set_hover(True)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._set_hover(False)
        super().leaveEvent(event)


def start_node_drag(widget: QWidget, kind: str, node_id: str) -> None:
    """Begin a sidebar drag from a row/header widget. The payload is the node's
    kind+id; the sidebar tree resolves the drop target and rebuilds its model."""
    drag = QDrag(widget)
    mime = QMimeData()
    mime.setData(NODE_MIME, f"{kind}:{node_id}".encode("utf-8"))
    drag.setMimeData(mime)
    pm = QPixmap(widget.size())
    widget.render(pm)
    drag.setPixmap(pm)
    drag.setHotSpot(QPoint(16, widget.height() // 2))
    drag.exec(Qt.DropAction.MoveAction)


class _SidebarTree(QTreeWidget):
    """The workspace/category tree. Rows initiate drags; this view only handles
    drops: it resolves the target node + relative position and emits
    `nodeDropped` for the Sidebar to reorder its model and rebuild."""

    # kind, node_id (dragged), target_id ("" = empty space), position
    nodeDropped = Signal(str, str, str, str)  # position: above|below|on

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setHeaderHidden(True)
        self.setColumnCount(1)
        self.setRootIsDecorated(False)  # category rows draw their own caret
        self.setIndentation(14)
        self.setUniformRowHeights(False)
        self.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setExpandsOnDoubleClick(False)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollMode(
            QAbstractItemView.ScrollMode.ScrollPerPixel)
        # accept drops + show the built-in indicator, but never start view drags
        # (the row widgets start them) — DragDrop mode + drag disabled does that
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
        self.setDragEnabled(False)
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(True)

    def dragEnterEvent(self, event):
        if event.mimeData().hasFormat(NODE_MIME):
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event):
        if event.mimeData().hasFormat(NODE_MIME):
            super().dragMoveEvent(event)   # positions the drop indicator
            event.acceptProposedAction()
        else:
            super().dragMoveEvent(event)

    def dropEvent(self, event):
        data = event.mimeData().data(NODE_MIME)
        if not data:
            super().dropEvent(event)
            return
        kind, _, node_id = bytes(data.data()).decode("utf-8").partition(":")
        target = self.itemAt(event.position().toPoint())
        ind = self.dropIndicatorPosition()
        Ind = QAbstractItemView.DropIndicatorPosition
        if ind == Ind.AboveItem:
            position = "above"
        elif ind == Ind.OnItem:
            position = "on"
        else:                              # BelowItem / OnViewport
            position = "below"
        target_id = ""
        if target is not None:
            info = target.data(0, Qt.ItemDataRole.UserRole) or {}
            target_id = info.get("id", "")
        event.acceptProposedAction()
        self.nodeDropped.emit(kind, node_id, target_id, position)

    # ---- category container: a tinted box behind a category + its visible ----
    # descendants (workspaces, and their agents when expanded). Composed per
    # row in drawRow, so it grows/shrinks automatically with any expand/collapse.

    def _row_category(self, index) -> str:
        """The id of the top-level category this row belongs to, or "" if the
        row isn't inside a category."""
        item = self.itemFromIndex(index)
        if item is None:
            return ""
        top = item
        while top.parent() is not None:
            top = top.parent()
        info = top.data(0, Qt.ItemDataRole.UserRole) or {}
        return info.get("id", "") if info.get("type") == "category" else ""

    def _is_category_header(self, index) -> bool:
        item = self.itemFromIndex(index)
        return (item is not None and item.parent() is None
                and (item.data(0, Qt.ItemDataRole.UserRole)
                     or {}).get("type") == "category")

    def drawRow(self, painter, option, index):
        cat = self._row_category(index)
        if cat:
            r = option.rect
            x0, x1 = 3, self.viewport().width() - 3
            # The group box is NEUTRAL, not accent-tinted: the theme accent is
            # reserved for the SELECTED workspace (see ui_theme's active-row
            # QSS), so a categorized row can never be mistaken for the current
            # one. TEXT_DIM is the theme's muted neutral, so the box still fits
            # each skin (warm gray on parchment, cool slate on Obsidian, ...).
            group = QColor(Palette.TEXT_DIM)
            fill = QColor(group)
            fill.setAlpha(16)
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
            painter.fillRect(QRect(x0, r.top(), x1 - x0, r.height()), fill)
            bar = QColor(group)
            bar.setAlpha(130)
            painter.fillRect(QRect(x0, r.top(), 2, r.height()), bar)
            edge = QColor(group)
            edge.setAlpha(80)
            painter.setPen(QPen(edge, 1))
            painter.drawLine(x1, r.top(), x1, r.bottom())
            if self._is_category_header(index):
                painter.drawLine(x0, r.top(), x1, r.top())
            below = self.indexBelow(index)          # last visible row of group?
            if not below.isValid() or self._row_category(below) != cat:
                painter.drawLine(x0, r.bottom(), x1, r.bottom())
            painter.restore()
        super().drawRow(painter, option, index)


class AgentRow(QFrame):
    """One agent shown inline under its workspace (folder-tree style): a status
    dot, the agent's NAME on the left, its current-task SUMMARY beside the name,
    and a "?" when it's waiting for the user. Clicking it reveals the card."""

    activated = Signal(str, str)        # ws_id, agent_id
    schedRequested = Signal(str, str)   # ws_id, agent_id (⏱ clicked)

    def __init__(self, ws_id: str, agent, parent=None):
        super().__init__(parent)
        self.setObjectName("WsAgentRow")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.ws_id = ws_id
        self.agent_id = agent.id
        # kept live by refresh() on every poll -- the gear's kill menu is
        # built directly from this (unlike sched_mark, which only needs to
        # ask MainWindow to open a dialog), since a menu of what to kill
        # depends on this exact agent's current process list, not just its id
        self.agent = agent
        self._full = ""     # untruncated summary, re-elided to the live width
        self.setFixedHeight(AGENT_HEIGHT)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(8, 3, 10, 3)
        lay.setSpacing(6)
        self.dot = QLabel(self)
        self.dot.setObjectName("WsAgentDot")
        self.name = QLabel(self)
        self.name.setObjectName("WsAgentName")
        # shares the card header's eliding label: fits itself to whatever width
        # the row leaves, keeps the whole summary on hover
        self.summary = ElidingLabel(self)
        self.summary.setObjectName("WsAgentTask")
        self.q = QLabel("?", self)
        self.q.setObjectName("WsAgentQ")
        self.q.setToolTip("Waiting for your input")
        self.q.hide()
        # the usage limit stopped this agent — same marker as the card header,
        # so an interrupted agent is findable from a collapsed workspace
        self.limit_mark = QLabel("⏳", self)
        self.limit_mark.setObjectName("WsAgentLimit")
        self.limit_mark.hide()
        # idle but a background command it started is still running -- same
        # marker as the card header, and same QToolButton-not-QLabel trick as
        # sched_mark below: a click opens a menu of what to kill and must be
        # CONSUMED rather than bubbling to the row's whole-row activation.
        self.bg_mark = QToolButton(self)
        self.bg_mark.setObjectName("WsAgentBgShell")
        self.bg_mark.setText("⚙")
        self.bg_mark.setCursor(Qt.CursorShape.PointingHandCursor)
        self.bg_mark.setToolTip(
            "Idle, but a background command it started is still running. "
            "Click to choose what to stop")
        self.bg_mark.hide()
        self.bg_mark.clicked.connect(self._show_bg_shell_menu)
        # a message is queued to be typed into this agent later, so a scheduled
        # send is findable from a collapsed workspace too. A QToolButton (not a
        # QLabel like q/limit_mark above) so its own click is CONSUMED instead
        # of bubbling to the row's whole-row "reveal the card" handler -- same
        # trick WorkspaceRow's badges already use to stay independently
        # clickable inside a row that is itself one big click target.
        self.sched_mark = QToolButton(self)
        self.sched_mark.setObjectName("WsAgentSched")
        self.sched_mark.setText("⏱")
        self.sched_mark.setCursor(Qt.CursorShape.PointingHandCursor)
        self.sched_mark.hide()
        self.sched_mark.clicked.connect(
            lambda: self.schedRequested.emit(self.ws_id, self.agent_id))
        lay.addWidget(self.dot)
        lay.addWidget(self.name)
        lay.addWidget(self.summary, 1)
        lay.addWidget(self.sched_mark)
        lay.addWidget(self.limit_mark)
        lay.addWidget(self.bg_mark)
        lay.addWidget(self.q)
        self.refresh(agent)

    def refresh(self, agent) -> None:
        self.agent = agent   # kept live -- see the comment in __init__
        # WORK, not liveness (mirrors the sidebar workspace badge): a RUNNING
        # agent that is actively producing output (is_busy) shows amber; a
        # RUNNING-but-quiet agent stays green. Other statuses map as usual.
        busy = bool(getattr(agent, "is_busy", lambda: False)())
        icon = "🟡" if (busy and agent.status == AgentStatus.RUNNING) \
            else _ICON.get(agent.status, "⚪")
        # asleep to free memory (Options > Free up RAM): a gray dot and a
        # dimmed row. No emoji circle is gray, so it is a plain glyph the
        # QSS colors.
        asleep = bool(getattr(agent, "is_asleep", lambda: False)())
        if asleep:
            icon = "⬤"
        self.dot.setToolTip("Asleep to free memory. Click the card to "
                            "resume the conversation." if asleep else "")
        if bool(self.property("asleep")) != asleep:
            self.setProperty("asleep", asleep)
            self.dot.setProperty("asleep", asleep)
            repolish(self)
            repolish(self.dot)
            repolish(self.name)
            repolish(self.summary)
        self.dot.setText(icon)
        self.name.setText(agent.spec.name)
        waiting = bool(getattr(agent, "is_waiting", lambda: False)())
        self.q.setVisible(waiting)
        self.setProperty("waiting", waiting)
        # cut off by the usage limit: refreshed on the same poll as the rest of
        # the row, so the tooltip follows the recovery (reset time filled in
        # from the account reading, retries counted) without its own timer
        blocked = bool(getattr(agent, "is_limit_blocked", lambda: False)())
        self.limit_mark.setVisible(blocked)
        if blocked:
            self.limit_mark.setToolTip(
                getattr(agent, "limit_summary", lambda: "")())
        # idle but a background command it started is still running, polled
        # on the same tick as everything else here
        self.bg_mark.setVisible(
            bool(getattr(agent, "is_bg_shell_busy", lambda: False)()))
        # deferred messages, polled on the same tick as everything else here.
        # The countdown itself stays on the card: this row only says one exists.
        held = list(getattr(agent, "scheduled_messages", lambda: [])())
        waits = list(getattr(agent, "event_waits", lambda: [])())
        self.sched_mark.setVisible(bool(held or waits))
        if held or waits:
            missed = sum(1 for m in held if m.state == scheduled_send.MISSED)
            self.sched_mark.setToolTip(
                f"{len(held) + len(waits)} scheduled message(s)"
                + (f", {missed} missed" if missed else "")
                + "".join(f"\n{w.status}" for w in waits if w.status)
                + " -- click to view or edit")
        # summary = the CLI's live conversation title, else the assigned task
        get = getattr(agent, "summary", None)
        self._full = (get() if callable(get) else agent.current_task or "").strip()
        self.summary.set_full_text(self._full)

    def _show_bg_shell_menu(self) -> None:
        """List each process behind the gear badge so the user can kill one
        at a time instead of an all-or-nothing click -- an accidental click
        near the badge must not risk killing something an agent is actually
        waiting on. Same menu the card header's gear builds."""
        pids = list(getattr(self.agent, "bg_shell_extra_pids", lambda: [])())
        if not pids:
            return
        menu = QMenu(self)
        for pid in pids:
            act = QAction(f"Kill {describe_pid(pid)} (pid {pid})", menu)
            act.triggered.connect(
                lambda checked=False, p=pid: self.agent.kill_bg_shell_pid(p))
            menu.addAction(act)
        if len(pids) > 1:
            menu.addSeparator()
            act_all = QAction(f"Kill all {len(pids)}", menu)
            act_all.triggered.connect(self.agent.kill_bg_shell_extras)
            menu.addAction(act_all)
        close_on_anchor_press(menu, self.bg_mark)
        menu.exec(self.bg_mark.mapToGlobal(self.bg_mark.rect().bottomLeft()))

    def set_search_hit(self, hit: bool) -> None:
        """Tint the agent row when it matches the active sidebar search."""
        if bool(self.property("search_hit")) != bool(hit):
            self.setProperty("search_hit", bool(hit))
            repolish(self)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.activated.emit(self.ws_id, self.agent_id)
            event.accept()
            return
        super().mousePressEvent(event)


class TreeEntryRow(QFrame):
    """One entry in a workspace's inline file explorer (VS Code style): a small
    type icon (folder / file-by-extension) and the name. A directory row shows a
    disclosure caret and toggles its children on click; a file row opens the
    file on click. Modeled on AgentRow — same folder-tree look, same click-to-act
    interaction. Nesting/indentation comes from the QTreeWidget item depth."""

    dirToggled = Signal(str, str)      # ws_id, relpath (expand/collapse)
    fileActivated = Signal(str, str)   # ws_id, abspath (open it)

    def __init__(self, ws_id, rel, name, abspath, is_dir, is_open, parent=None):
        super().__init__(parent)
        self.setObjectName("WsTreeRow")
        self.setProperty("dir", bool(is_dir))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.ws_id = ws_id
        self.rel = rel
        self.abspath = abspath
        self.is_dir = is_dir
        self._full = name
        self.setFixedHeight(TREE_ROW_HEIGHT)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(6, 1, 8, 1)
        lay.setSpacing(4)
        # caret column: a fixed width kept even for files so names line up
        self.caret = QLabel(self)
        self.caret.setObjectName("WsTreeCaret")
        self.caret.setFixedWidth(10)
        if is_dir:
            self.caret.setText("▾" if is_open else "▸")  # ▾ / ▸
        self.glyph = QLabel(self)
        self.glyph.setObjectName("WsTreeIcon")
        ef = QFont(EMOJI_FONT)
        ef.setPixelSize(11)
        self.glyph.setFont(ef)
        self.glyph.setText((FOLDER_OPEN_ICON if is_open else FOLDER_ICON)
                           if is_dir else file_icon(name))
        self.name = QLabel(self)
        self.name.setObjectName("WsTreeName")
        lay.addWidget(self.caret)
        lay.addWidget(self.glyph)
        lay.addWidget(self.name, 1)
        self._elide()

    def _elide(self) -> None:
        w = self.name.contentsRect().width()
        if w > 8:
            fm = QFontMetrics(self.name.font())
            self.name.setText(
                fm.elidedText(self._full, Qt.TextElideMode.ElideMiddle, w))
        else:
            self.name.setText(self._full)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._elide()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            if self.is_dir:
                self.dirToggled.emit(self.ws_id, self.rel)
            else:
                self.fileActivated.emit(self.ws_id, self.abspath)
            event.accept()
            return
        super().mousePressEvent(event)


class WorkspaceRail(QWidget):
    """What stays of the sidebar while it is collapsed: one thin strip per
    workspace, in sidebar order, coloured like that row's count badge. A click
    opens the workspace and leaves the sidebar closed.

    The rail exists for small screens. Workspace order rarely changes, so the
    user learns which strip is which by position and gets the 230px back.
    `Sidebar` feeds it (`set_rail`) from the same model and stats as its rows,
    and MainWindow shows it only while the splitter has the sidebar at width
    0. Colours come from the live `Palette` at paint time, so it follows every
    skin. The pulse animation runs only while the rail is shown and some
    workspace is working, like the badge's own."""

    workspaceSelected = Signal(str)

    WIDTH = 10
    _STRIP_H = 28      # strip height when there is room for all of them
    _GAP = 6
    _TOP = 8

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedWidth(self.WIDTH)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._entries: list[tuple[str, str, dict]] = []  # (ws_id, name, stats)
        self._active_id = ""
        self._pulse = 0.0
        self._anim = working_pulse(self, self._on_pulse)

    def set_entries(self, entries: list, active_id: str) -> None:
        entries = [(wid, name, dict(stats or {})) for wid, name, stats in entries]
        if entries == self._entries and active_id == self._active_id:
            return
        self._entries, self._active_id = entries, active_id
        self._sync_anim()
        self.update()

    def _sync_anim(self) -> None:
        want = self.isVisible() and any(
            ws_state(st) == "working" for _, _, st in self._entries)
        running = self._anim.state() == QAbstractAnimation.State.Running
        if want and not running:
            self._anim.start()
        elif not want and running:
            self._anim.stop()
            self._pulse = 0.0

    def _on_pulse(self, value) -> None:
        self._pulse = float(value or 0.0)
        self.update()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._sync_anim()

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        self._sync_anim()

    # ----------------------------------------------------------- geometry ---

    def _metrics(self) -> tuple[int, int]:
        """(strip height, gap): full size when everything fits, otherwise
        squeezed so every workspace keeps a strip, down to 3px each."""
        n = len(self._entries)
        avail = self.height() - 2 * self._TOP
        if n == 0 or n * self._STRIP_H + (n - 1) * self._GAP <= avail:
            return self._STRIP_H, self._GAP
        gap = self._GAP if avail / n >= 12 else 2
        return max(3, (avail - (n - 1) * gap) // n), gap

    def strip_rect(self, i: int) -> QRect:
        """The painted strip for entry `i`. The active workspace's strip is
        the wide one."""
        h, gap = self._metrics()
        y = self._TOP + i * (h + gap)
        if self._entries[i][0] == self._active_id:
            return QRect(1, y, self.WIDTH - 3, h)
        return QRect(3, y, 3, h)

    def index_at(self, y: int) -> int:
        """The entry whose slot (its strip plus half the gap on each side)
        holds `y`, or -1. Clicks count across the full rail width."""
        h, gap = self._metrics()
        rel = y - self._TOP + gap // 2
        if rel < 0:
            return -1
        i = rel // (h + gap)
        return i if i < len(self._entries) else -1

    # -------------------------------------------------------------- paint ---

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(Palette.BG_PANEL))
        p.setPen(QColor(Palette.BORDER))
        p.drawLine(self.width() - 1, 0, self.width() - 1, self.height())
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        for i, (_wid, _name, stats) in enumerate(self._entries):
            state = ws_state(stats)
            color = QColor(AgentCountBadge._STATE_COLOR[state]())
            if state == "working":
                color.setAlpha(150 + int(105 * self._pulse))
            elif state == "empty":
                color.setAlpha(140)
            p.setBrush(color)
            p.drawRoundedRect(QRectF(self.strip_rect(i)), 1.5, 1.5)
        p.end()

    # -------------------------------------------------------------- mouse ---

    def mouseMoveEvent(self, event) -> None:
        over = self.index_at(int(event.position().y())) >= 0
        self.setCursor(Qt.CursorShape.PointingHandCursor if over
                       else Qt.CursorShape.ArrowCursor)
        super().mouseMoveEvent(event)

    def mousePressEvent(self, event) -> None:
        i = self.index_at(int(event.position().y()))
        if event.button() == Qt.MouseButton.LeftButton and i >= 0:
            self.workspaceSelected.emit(self._entries[i][0])
            event.accept()
            return
        super().mousePressEvent(event)

    def event(self, event) -> bool:
        if event.type() == QEvent.Type.ToolTip:
            i = self.index_at(event.pos().y())
            if i < 0:
                QToolTip.hideText()
                event.ignore()
                return True
            tooltips.show_text(event.globalPos(), self.tooltip_for(i), self)
            return True
        return super().event(event)

    def tooltip_for(self, i: int) -> str:
        _wid, name, st = self._entries[i]
        tip = f"{name}\n{st.get('total', 0)} agent(s), " \
              f"{st.get('busy', 0)} working"
        if st.get("waiting", 0):
            tip += f", {st['waiting']} waiting for you"
        if st.get("error", 0):
            tip += f", {st['error']} error"
        if st.get("asleep", 0):
            tip += f", {st['asleep']} asleep"
        return tip


class Sidebar(QFrame):
    addRequested = Signal()
    addCategoryRequested = Signal()          # M2
    syncRequested = Signal()                 # sync every workspace from GitHub
    workspaceSelected = Signal(str)
    renameRequested = Signal(str, str)
    agentsRequested = Signal(str)            # ws_id (count badge clicked; M3)
    agentActivated = Signal(str, str)        # ws_id, agent_id (reveal its card)
    agentScheduleRequested = Signal(str, str)  # ws_id, agent_id (⏱ clicked)
    reordered = Signal(list)                 # flattened ws-id order (M1)
    layoutChanged = Signal(list)             # full node model: order+categories
    filesRequested = Signal(str)             # ws_id (file-tree toggle clicked)
    filesToggled = Signal()                  # a file tree opened/closed (persist)
    fileActivated = Signal(str, str)         # ws_id, abs path (open the file)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("Sidebar")
        self.setMinimumWidth(0)
        self.setMaximumWidth(SIDEBAR_WIDTH)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        self._collapsed = False
        # model: ordered top-level nodes. M1 nodes are all workspaces:
        #   {"type": "workspace", "id": ws_id}
        # (M2 adds {"type": "category", "id", "name", "collapsed", "children"})
        self._nodes: list[dict] = []
        self._ws_data: dict[str, dict] = {}   # ws_id -> {name, folder, stats}
        self._active_id = ""
        self._rail: WorkspaceRail | None = None   # see set_rail
        self._batching = False        # see rebuilds_batched
        self._rebuild_owed = False
        # rebuilt each rebuild(): ws_id -> row widget / tree item
        self._ws_widgets: dict[str, WorkspaceRow] = {}
        self._ws_items: dict[str, QTreeWidgetItem] = {}
        self._cat_widgets: dict[str, CategoryRow] = {}
        self._cat_items: dict[str, QTreeWidgetItem] = {}
        # inline agent expansion: which workspaces show their agents as child
        # rows, and the live agent-row widgets (rebuilt). agents_provider is set
        # by MainWindow to fetch a workspace's live agents on demand.
        self.agents_provider = None
        self._expanded_ws: set[str] = set()
        self._agent_rows: dict[str, AgentRow] = {}
        self._rendered_agents: dict[str, list] = {}   # ws_id -> agent ids shown
        self._agent_timer = QTimer(self)
        self._agent_timer.setInterval(600)
        self._agent_timer.timeout.connect(self._sync_expanded)
        # inline FILE explorer (VS Code style, transient like agent expansion):
        # which workspaces show their file tree, and which directories within
        # each are expanded (workspace-relative paths). files_root_provider is
        # set by MainWindow to resolve a ws_id -> its project_path root. The
        # per-directory expansion + the reveal highlight are purely in-memory
        # (never persisted, never dirty); only the coarse open/closed set is
        # persisted (via filesToggled -> the "ui" blob).
        self.files_root_provider = None
        self._expanded_files: set[str] = set()
        self._expanded_dirs: dict[str, set] = {}      # ws_id -> {relpath, ...}
        self._file_items: dict[tuple, QTreeWidgetItem] = {}  # (ws_id, abs)->item
        self._file_rows: dict[tuple, TreeEntryRow] = {}
        self._revealed: tuple | None = None           # (ws_id, abs) highlighted
        self._watched_dirs: list[str] = []            # visible dirs, per rebuild
        self._fs_watcher = QFileSystemWatcher(self)
        self._fs_watcher.directoryChanged.connect(lambda _p: self._fs_debounce.start())
        self._fs_debounce = QTimer(self)              # coalesce burst FS events
        self._fs_debounce.setInterval(300)
        self._fs_debounce.setSingleShot(True)
        self._fs_debounce.timeout.connect(self.rebuild)
        # search: transient filter/highlight over workspaces + their agents.
        # While active it may auto-expand workspaces that have agent matches so
        # the hits are visible; the prior expansion is saved and restored on
        # close. None of this persists or marks the session dirty.
        self._search_active = False
        self._search_query = ""
        self._search_saved_expanded: set | None = None
        self._search_ws_hits: set = set()      # ws_ids to highlight
        self._search_agent_hits: set = set()   # agent ids to highlight

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 8, 0, 0)
        lay.setSpacing(4)

        header = QWidget(self)
        header.setObjectName("SidebarHeader")
        header.setFixedHeight(self.HEADER_H)
        hl = QHBoxLayout(header)
        hl.setContentsMargins(12, 0, 10, 0)
        self.header = header
        self._header_layout = hl
        self.title = QLabel("WORKSPACES", header)
        self.title.setObjectName("SidebarTitle")
        self.count_label = QLabel("0", header)
        self.count_label.setObjectName("WsCount")
        self.count_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        # search: a magnifier next to "add category"; clicking it expands an
        # input that OVERLAYS everything to its left (the title + count) and
        # live-highlights matching workspaces, agents, and agent summaries
        self.search_btn = SidebarIconButton("search", header)
        self.search_btn.setObjectName("SearchBtn")
        self.search_btn.setToolTip("Search workspaces & agents")
        self.search_btn.setAccessibleName("Search workspaces and agents")
        self.search_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.search_btn.clicked.connect(lambda: self._toggle_search())
        self.add_cat_btn = SidebarIconButton("folders", header)
        self.add_cat_btn.setObjectName("AddCatBtn")
        self.add_cat_btn.setToolTip("Add category (group related workspaces)")
        self.add_cat_btn.setAccessibleName("Add category")
        self.add_cat_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        # lambda: clicked() passes a `checked` bool that must not shadow `name`
        self.add_cat_btn.clicked.connect(lambda: self._add_category())
        # one click pulls every connected workspace's folder forward from
        # GitHub (MainWindow.sync_all_workspaces, app/workspace_sync.py)
        self.sync_btn = CloudSyncButton(header)
        self.sync_btn.setObjectName("SyncBtn")
        self.sync_btn.setAccessibleName("Sync with GitHub")
        self.sync_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.sync_btn.clicked.connect(self.syncRequested)
        self.set_sync_busy(False)
        self.add_btn = AddWorkspaceButton(header)
        self.add_btn.setObjectName("AddWsBtn")
        self.add_btn.setToolTip("Add workspace (choose a project folder)")
        self.add_btn.setAccessibleName("Add workspace")
        self.add_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.add_btn.clicked.connect(self.addRequested)
        self._header_buttons = (self.search_btn, self.sync_btn,
                                self.add_cat_btn, self.add_btn)
        hl.setSpacing(0)
        hl.addWidget(self.title, 0, Qt.AlignmentFlag.AlignVCenter)
        hl.addSpacing(8)
        hl.addWidget(self.count_label, 0, Qt.AlignmentFlag.AlignVCenter)
        hl.addStretch(1)
        # the gaps between the buttons are spacer items _fit_header sizes
        self._button_gaps = []
        for i, btn in enumerate(self._header_buttons):
            if i:
                hl.addSpacing(0)
                self._button_gaps.append(hl.itemAt(hl.count() - 1))
            hl.addWidget(btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self._header_fit = None
        self._count_hidden_for_room = False
        # overlay search field: a child of the header positioned by hand (NOT in
        # the layout) so it can cover the title/count region exactly when shown
        self.search_edit = QLineEdit(header)
        self.search_edit.setObjectName("SidebarSearch")
        self.search_edit.setPlaceholderText("Search workspaces & agents…")
        self.search_edit.hide()
        self.search_edit.textChanged.connect(self._on_search_text)
        self.search_edit.installEventFilter(self)

        self.tree = _SidebarTree(self)
        self.tree.setObjectName("WsList")
        self.tree.nodeDropped.connect(self._on_node_dropped)

        lay.addWidget(header)
        lay.addWidget(OrnamentDivider(parent=self))  # gilt section rule
        lay.addWidget(self.tree, 1)

        self._anim = QPropertyAnimation(self, b"maximumWidth", self)
        self._anim.setDuration(160)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)

    def set_sync_busy(self, busy: bool) -> None:
        """The sync button while a sync runs: disabled, its arrows turning,
        saying so."""
        self.sync_btn.setEnabled(not busy)
        self.sync_btn.set_spinning(busy)
        self.sync_btn.setToolTip(
            "Syncing with GitHub..." if busy else
            "Sync with GitHub: pull the newest commits into every workspace "
            "connected to a repository (fast-forward only, local work is "
            "never overwritten). The results list the others, to connect.")

    # the header's height, and its buttons' sizes from roomy to tight
    HEADER_H = 38
    # (button side, gap between buttons, extra gap before the add button).
    # 32px leaves 3px above and below in the 38px header; the icons scale
    # with the side (header_icons: icon_px, PlusButton.ARM fits down to 24)
    HEADER_FITS = ((32, 8, 6), (32, 5, 4), (30, 3, 3), (28, 2, 2),
                   (26, 0, 2), (24, 0, 2))

    def _fit_header(self) -> None:
        """Size the header's buttons and gaps for the width it has (see the
        module docstring): the roomiest fit that keeps the title and count
        whole, else the roomiest that keeps the title, without the count."""
        hl = self._header_layout
        left, _t, right, _b = hl.getContentsMargins()
        # the header spans the sidebar, and is laid out after this resize
        room = self.width() - left - right
        title = self.title.sizeHint().width()
        count = 8 + self.count_label.sizeHint().width()

        def width(fit) -> int:
            side, gap, extra = fit
            n = len(self._header_buttons)
            return n * side + (n - 1) * gap + extra + 8

        choice, with_count = self.HEADER_FITS[-1], False
        for keep_count in (True, False):
            need = title + (count if keep_count else 0)
            fit = next((f for f in self.HEADER_FITS
                        if need + width(f) <= room), None)
            if fit is not None:
                choice, with_count = fit, keep_count
                break
        key = (choice, with_count)
        if key == self._header_fit:
            return
        self._header_fit = key
        side, gap, extra = choice
        for btn in self._header_buttons:
            btn.setFixedSize(side, side)
        for i, item in enumerate(self._button_gaps):
            wide = gap + (extra if i == len(self._button_gaps) - 1 else 0)
            item.changeSize(wide, 0)
        self._count_hidden_for_room = not with_count
        if not self._search_active:
            self.count_label.setVisible(with_count)
        hl.invalidate()

    # -------------------------------------------------------------- search ---

    def _toggle_search(self) -> None:
        self._close_search() if self._search_active else self._open_search()

    def _open_search(self) -> None:
        """Reveal the overlay search field over the title/count region."""
        self._search_active = True
        self._search_saved_expanded = set(self._expanded_ws)
        self.title.hide()
        self.count_label.hide()
        self.search_edit.show()
        self._position_search()
        self.search_edit.raise_()
        self.search_edit.setFocus(Qt.FocusReason.ShortcutFocusReason)

    def _close_search(self) -> None:
        """Hide the search field, clear the filter, and restore the header +
        the workspace expansion that was in effect before searching."""
        if not self._search_active:
            return
        self._search_active = False        # so the clear() below no-ops
        self.search_edit.hide()
        self.search_edit.clear()
        self.title.show()
        self.count_label.setVisible(
            not getattr(self, "_count_hidden_for_room", False))
        self._search_query = ""
        self._search_ws_hits = set()
        self._search_agent_hits = set()
        self._expanded_ws = self._search_saved_expanded or set()
        self._search_saved_expanded = None
        self.rebuild()
        self._agent_timer.start() if self._expanded_ws else self._agent_timer.stop()

    def _position_search(self) -> None:
        """Size the overlay to span from the left edge to the search button —
        covering the WORKSPACES title and count exactly."""
        if not self._search_active:
            return
        left = 10
        right = self.search_btn.x() - 4
        h = self.header.height()
        self.search_edit.setGeometry(left, 3, max(40, right - left), max(18, h - 6))

    def _on_search_text(self, text: str) -> None:
        if not self._search_active:
            return
        self._search_query = text.strip().lower()
        self._apply_search()

    def _apply_search(self) -> None:
        """Recompute the highlight sets from the query and rebuild. A workspace
        matches on its name OR on any of its agents (name/summary); a matching
        agent's workspace is auto-expanded so the hit is visible. Empty query
        clears highlights but keeps the field open."""
        q = self._search_query
        ws_hits, agent_hits = set(), set()
        expand = set(self._search_saved_expanded or set())
        if q:
            for ws_id in self._ws_data:
                name = (self._ws_data[ws_id].get("name") or "").lower()
                hit_here = q in name
                agents = self.agents_provider(ws_id) if self.agents_provider else []
                for a in (agents or []):
                    if q in _agent_haystack(a):
                        agent_hits.add(a.id)
                        expand.add(ws_id)     # reveal the matching agent
                        hit_here = True
                if hit_here:
                    ws_hits.add(ws_id)
        self._search_ws_hits = ws_hits
        self._search_agent_hits = agent_hits
        self._expanded_ws = expand
        self.rebuild()
        self._agent_timer.start() if self._expanded_ws else self._agent_timer.stop()

    def eventFilter(self, obj, event):
        # Esc in the search box closes it and clears the filter
        if obj is self.search_edit and event.type() == QEvent.Type.KeyPress \
                and event.key() == Qt.Key.Key_Escape:
            self._close_search()
            return True
        return super().eventFilter(obj, event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_header()
        self._position_search()   # keep the overlay aligned as the rail resizes

    # ------------------------------------------------------------- model ---

    @property
    def _rows(self) -> dict:
        """Back-compat view: ws_id -> (tree item, row widget). The model moved
        to `_nodes`/`_ws_widgets`; this keeps the historic accessor working."""
        return {wid: (self._ws_items.get(wid), w)
                for wid, w in self._ws_widgets.items()}

    def _ws_node_ids(self) -> list[str]:
        """All workspace ids in display order (top-level + category children)."""
        ids: list[str] = []
        for n in self._nodes:
            if n["type"] == "workspace":
                ids.append(n["id"])
            elif n["type"] == "category":
                ids.extend(n.get("children", []))
        return ids

    def add_row(self, ws_id: str, name: str, folder: str) -> None:
        if ws_id in self._ws_data:
            return
        self._ws_data[ws_id] = {"name": name, "folder": folder, "stats": {}}
        self._nodes.append({"type": "workspace", "id": ws_id})
        self.rebuild()

    def remove_row(self, ws_id: str) -> None:
        if ws_id not in self._ws_data:
            return
        self._ws_data.pop(ws_id, None)
        self._expanded_ws.discard(ws_id)
        # drop from top level and from any category's children
        self._nodes = [n for n in self._nodes
                       if not (n["type"] == "workspace" and n["id"] == ws_id)]
        for n in self._nodes:
            if n["type"] == "category":
                n["children"] = [c for c in n.get("children", [])
                                 if c != ws_id]
        self.rebuild()

    def set_row_name(self, ws_id: str, name: str) -> None:
        if ws_id in self._ws_data:
            self._ws_data[ws_id]["name"] = name
        w = self._ws_widgets.get(ws_id)
        if w is not None:
            w.set_name(name)
        self._sync_rail()

    def set_row_folder(self, ws_id: str, folder: str) -> None:
        if ws_id in self._ws_data:
            self._ws_data[ws_id]["folder"] = folder
        w = self._ws_widgets.get(ws_id)
        if w is not None:
            w.set_folder(folder)

    def set_stats(self, ws_id: str, stats: dict) -> None:
        if ws_id in self._ws_data:
            self._ws_data[ws_id]["stats"] = dict(stats)
        w = self._ws_widgets.get(ws_id)
        if w is not None:
            w.set_stats(stats)
        self._sync_rail()
        # if this workspace is expanded, keep its inline agent list in sync the
        # instant an agent is added/removed (stats fire on terminal add/remove)
        if (ws_id in self._expanded_ws
                and self._agent_ids(ws_id) != self._rendered_agents.get(ws_id, [])):
            self.rebuild()

    def set_active_row(self, ws_id: str) -> None:
        self._active_id = ws_id
        for wid, w in self._ws_widgets.items():
            w.set_active(wid == ws_id)
        self._sync_rail()

    def set_rail(self, rail: WorkspaceRail) -> None:
        """Attach the collapsed-sidebar rail. The sidebar keeps it in step
        with its own rows: order, names, stats and the active workspace."""
        self._rail = rail
        rail.workspaceSelected.connect(self.workspaceSelected)
        self._sync_rail()

    def _sync_rail(self) -> None:
        if self._rail is None:
            return
        self._rail.set_entries(
            [(wid, self._ws_data[wid]["name"], self._ws_data[wid]["stats"])
             for wid in self._ws_node_ids() if wid in self._ws_data],
            self._active_id)

    def begin_rename(self, ws_id: str) -> None:
        w = self._ws_widgets.get(ws_id)
        if w is not None:
            w.start_rename()

    def is_renaming(self, ws_id: str) -> bool:
        w = self._ws_widgets.get(ws_id)
        return w is not None and w._renaming

    def badge_for(self, ws_id: str):
        """The workspace row's count badge widget (dropdown anchor), or None."""
        w = self._ws_widgets.get(ws_id)
        return w.count_badge if w is not None else None

    # -------------------------------------------------------------- build ---

    @contextlib.contextmanager
    def rebuilds_batched(self):
        """Rebuilds asked for inside the block become one, run when it ends.
        A session restore adds every row, then the saved order and
        categories, then the open file trees, and each step rebuilt the
        whole tree: 17 rebuilds and 150 rows for 15 workspaces
        (`MainWindow._adopt_existing_model`). Worse, the tree drops old rows
        by deleteLater and no event loop runs while the window builds, so
        all 150 were still alive for both stylesheet passes in
        `_restore_ui_state`. Inside the block the row widgets are still the
        ones from before it."""
        self._batching = True
        self._rebuild_owed = False
        try:
            yield
        finally:
            self._batching = False
            owed, self._rebuild_owed = self._rebuild_owed, False
            if owed:
                self.rebuild()

    @perf_section("sidebar")
    def rebuild(self) -> None:
        """Recreate every tree item + row widget from `self._nodes`. Cheap (a
        handful of rows) and the single path that reflects model changes."""
        if self._batching:
            self._rebuild_owed = True
            return
        self.tree.clear()
        self._ws_widgets = {}
        self._ws_items = {}
        self._cat_widgets = {}
        self._cat_items = {}
        self._agent_rows = {}
        self._rendered_agents = {}
        self._file_items = {}
        self._file_rows = {}
        self._watched_dirs = []
        root = self.tree.invisibleRootItem()
        for node in self._nodes:
            if node["type"] == "workspace":
                self._add_ws_item(node["id"], root)
            elif node["type"] == "category":
                self._add_cat_item(node)
        self._update_count()
        self._rewatch()
        self._reapply_reveal()
        self._sync_rail()

    def _add_cat_item(self, node: dict) -> None:
        cid = node["id"]
        children = [c for c in node.get("children", []) if c in self._ws_data]
        item = QTreeWidgetItem(self.tree.invisibleRootItem())
        item.setData(0, Qt.ItemDataRole.UserRole,
                     {"type": "category", "id": cid})
        item.setSizeHint(0, QSize(SIDEBAR_WIDTH, CAT_HEIGHT))
        row = CategoryRow(cid, node.get("name", "Category"),
                          bool(node.get("collapsed", False)), len(children))
        row.toggled.connect(self._on_cat_toggled)
        row.renameCommitted.connect(self._on_cat_renamed)
        row.deleteRequested.connect(self._on_cat_deleted)
        self.tree.setItemWidget(item, 0, row)
        self._cat_widgets[cid] = row
        self._cat_items[cid] = item
        for ws_id in children:
            self._add_ws_item(ws_id, item)
        item.setExpanded(not node.get("collapsed", False))

    def _add_ws_item(self, ws_id: str, parent) -> None:
        data = self._ws_data.get(ws_id)
        if data is None:
            return
        item = QTreeWidgetItem(parent)
        item.setData(0, Qt.ItemDataRole.UserRole,
                     {"type": "workspace", "id": ws_id})
        item.setSizeHint(0, QSize(SIDEBAR_WIDTH, ROW_HEIGHT))
        row = WorkspaceRow(ws_id, data["name"], data["folder"])
        row.selected.connect(self.workspaceSelected)
        row.renameCommitted.connect(self.renameRequested)
        row.agentsRequested.connect(self._toggle_agents)  # inline expand/close
        row.filesRequested.connect(self._toggle_files)    # inline file tree
        row.set_files_open(ws_id in self._expanded_files)
        self.tree.setItemWidget(item, 0, row)
        self._ws_widgets[ws_id] = row
        self._ws_items[ws_id] = item
        if data.get("stats"):
            row.set_stats(data["stats"])
        row.set_active(ws_id == self._active_id)
        row.set_search_hit(ws_id in self._search_ws_hits)
        if ws_id in self._expanded_ws:      # show its agents as child rows
            self._add_agent_rows(ws_id, item)
            item.setExpanded(True)
        if ws_id in self._expanded_files:   # show its file tree as child rows
            self._add_file_rows(ws_id, item)
            item.setExpanded(True)

    def _add_agent_rows(self, ws_id: str, ws_item: QTreeWidgetItem) -> None:
        agents = self.agents_provider(ws_id) if self.agents_provider else []
        for agent in agents:
            child = QTreeWidgetItem(ws_item)
            child.setData(0, Qt.ItemDataRole.UserRole,
                          {"type": "agent", "id": agent.id})
            child.setSizeHint(0, QSize(SIDEBAR_WIDTH, AGENT_HEIGHT))
            arow = AgentRow(ws_id, agent)
            arow.activated.connect(self.agentActivated)
            arow.schedRequested.connect(self.agentScheduleRequested)
            arow.set_search_hit(agent.id in self._search_agent_hits)
            self.tree.setItemWidget(child, 0, arow)
            self._agent_rows[agent.id] = arow
        self._rendered_agents[ws_id] = [a.id for a in agents]

    def _agent_ids(self, ws_id: str) -> list:
        agents = self.agents_provider(ws_id) if self.agents_provider else []
        return [a.id for a in agents]

    def _toggle_agents(self, ws_id: str) -> None:
        """Expand/collapse a workspace's agent list inline (folder-tree style).
        Also emitted for external listeners via agentsRequested."""
        self.agentsRequested.emit(ws_id)
        if ws_id in self._expanded_ws:
            self._expanded_ws.discard(ws_id)
        else:
            self._expanded_ws.add(ws_id)
        self.rebuild()
        if self._expanded_ws:
            self._agent_timer.start()
        else:
            self._agent_timer.stop()

    # -------------------------------------------------- inline file explorer ---

    def _toggle_files(self, ws_id: str) -> None:
        """Expand/collapse a workspace's inline file tree. This is a deliberate,
        low-frequency user action, so it persists (via filesToggled). The
        per-directory expansion below it is transient and never persisted."""
        self.filesRequested.emit(ws_id)
        if ws_id in self._expanded_files:
            self._expanded_files.discard(ws_id)
            self._expanded_dirs.pop(ws_id, None)
        else:
            self._expanded_files.add(ws_id)
        self.rebuild()
        self.filesToggled.emit()

    def _on_dir_toggled(self, ws_id: str, rel: str) -> None:
        """Expand/collapse one directory inside a file tree (transient)."""
        dirs = self._expanded_dirs.setdefault(ws_id, set())
        dirs.discard(rel) if rel in dirs else dirs.add(rel)
        self.rebuild()

    def _add_file_rows(self, ws_id: str, ws_item: QTreeWidgetItem) -> None:
        root = (self.files_root_provider(ws_id)
                if self.files_root_provider else None)
        if not root or not os.path.isdir(root):
            return
        self._watched_dirs.append(root)
        self._add_dir_children(ws_id, ws_item, root, "")

    def _add_dir_children(self, ws_id, parent_item, dir_path, rel_prefix) -> None:
        """Populate one directory level; recurse only into expanded subdirs
        (lazy, VS Code style). Guarded so a permission error never breaks the
        rebuild path. Directories sort before files, case-insensitive."""
        try:
            with os.scandir(dir_path) as it:
                entries = list(it)
        except OSError:
            return

        def is_dir(e):
            try:
                return e.is_dir()
            except OSError:
                return False

        dirs = sorted((e for e in entries if is_dir(e)),
                      key=lambda e: e.name.lower())
        files = sorted((e for e in entries if not is_dir(e)),
                       key=lambda e: e.name.lower())
        ordered = dirs + files
        expanded = self._expanded_dirs.get(ws_id, set())
        for e in ordered[:FILE_TREE_CAP]:
            entry_is_dir = is_dir(e)
            rel = f"{rel_prefix}/{e.name}" if rel_prefix else e.name
            abspath = os.path.abspath(e.path)
            is_open = entry_is_dir and rel in expanded
            child = QTreeWidgetItem(parent_item)
            child.setData(0, Qt.ItemDataRole.UserRole,
                          {"type": "dir" if entry_is_dir else "file",
                           "path": abspath})
            child.setSizeHint(0, QSize(SIDEBAR_WIDTH, TREE_ROW_HEIGHT))
            trow = TreeEntryRow(ws_id, rel, e.name, abspath, entry_is_dir, is_open)
            if entry_is_dir:
                trow.dirToggled.connect(self._on_dir_toggled)
            else:
                trow.fileActivated.connect(self.fileActivated)
            self.tree.setItemWidget(child, 0, trow)
            self._file_items[(ws_id, abspath)] = child
            self._file_rows[(ws_id, abspath)] = trow
            if is_open:
                self._watched_dirs.append(abspath)
                self._add_dir_children(ws_id, child, abspath, rel)
                child.setExpanded(True)
        if len(ordered) > FILE_TREE_CAP:
            more = QTreeWidgetItem(parent_item)
            more.setSizeHint(0, QSize(SIDEBAR_WIDTH, TREE_ROW_HEIGHT))
            lbl = QLabel(f"… {len(ordered) - FILE_TREE_CAP} more")
            lbl.setObjectName("WsTreeMore")
            self.tree.setItemWidget(more, 0, lbl)

    def _rewatch(self) -> None:
        """Point the filesystem watcher at exactly the directories currently
        visible in open file trees, so external add/delete refreshes the view."""
        existing = self._fs_watcher.directories()
        if existing:
            self._fs_watcher.removePaths(existing)
        if self._watched_dirs:
            self._fs_watcher.addPaths(self._watched_dirs)

    def reveal_file(self, ws_id: str, abspath: str) -> None:
        """Scroll to + highlight a file in its workspace's tree. No-ops unless
        that tree is already open (respecting 'reveal only when the explorer is
        showing'); expands every ancestor directory to bring it into view. All
        transient — never marks the session dirty."""
        if ws_id not in self._expanded_files:
            return
        root = (self.files_root_provider(ws_id)
                if self.files_root_provider else None)
        if not root:
            return
        try:
            rel = os.path.relpath(abspath, root)
        except ValueError:            # different drive — not under this root
            return
        rel = rel.replace("\\", "/")
        if rel.startswith("../") or rel == "..":
            return                    # outside the workspace root
        parts = rel.split("/")
        dirs = self._expanded_dirs.setdefault(ws_id, set())
        acc = ""
        for p in parts[:-1]:
            acc = f"{acc}/{p}" if acc else p
            dirs.add(acc)
        self._revealed = (ws_id, os.path.abspath(abspath))
        self.rebuild()               # reapplies the highlight for _revealed
        item = self._file_items.get(self._revealed)
        if item is not None:
            self.tree.scrollToItem(item)

    def _reapply_reveal(self) -> None:
        """Re-mark the revealed row after a rebuild (the widgets are recreated).
        A revealed file that is no longer visible simply isn't highlighted."""
        if not self._revealed:
            return
        row = self._file_rows.get(self._revealed)
        if row is not None:
            row.setProperty("revealed", True)
            repolish(row)

    def reset_file_tree(self, ws_id: str) -> None:
        """Drop a workspace's per-directory expansion (e.g. its root folder
        changed) and rebuild if its tree is currently open."""
        self._expanded_dirs.pop(ws_id, None)
        if ws_id in self._expanded_files:
            self.rebuild()

    def open_file_trees(self) -> list:
        """The ws-ids whose file tree is open (for persistence)."""
        return sorted(self._expanded_files)

    def set_open_file_trees(self, ids) -> None:
        """Restore which workspaces show their file tree (session restore).
        Intersected with known workspaces so a stale id is dropped. The set
        it already has rebuilds nothing: the window restores the trees with
        the rows, and `_restore_ui_state` applies them again."""
        trees = {i for i in (ids or []) if i in self._ws_data}
        if trees == self._expanded_files:
            return
        self._expanded_files = trees
        self.rebuild()

    def _sync_expanded(self) -> None:
        """Keep expanded agent rows live (status / summary / "?"); rebuild only
        if an expanded workspace's agent set changed (add/remove/reorder)."""
        if not self._expanded_ws or self.agents_provider is None:
            self._agent_timer.stop()
            return
        for ws_id in list(self._expanded_ws):
            agents = self.agents_provider(ws_id) or []
            # compare to what is CURRENTLY rendered for this ws (catches both
            # additions and removals — an earlier check missed removals)
            if [a.id for a in agents] != self._rendered_agents.get(ws_id, []):
                self.rebuild()
                return
            for agent in agents:
                row = self._agent_rows.get(agent.id)
                if row is None:
                    continue
                try:
                    row.refresh(agent)
                    row.style().unpolish(row)
                    row.style().polish(row)
                except RuntimeError:
                    self.rebuild()
                    return

    def _update_count(self) -> None:
        text = str(len(self._ws_data))
        if text == self.count_label.text():
            return
        self.count_label.setText(text)
        # a wider count (9 to 10) may no longer fit beside the title
        self._header_fit = None
        self._fit_header()

    # --------------------------------------------------------- reordering ---

    def _snapshot(self) -> list:
        return [{"type": "workspace", "id": n["id"]} if n["type"] == "workspace"
                else {"type": "category", "id": n["id"],
                      "name": n.get("name", ""),
                      "collapsed": n.get("collapsed", False),
                      "children": list(n.get("children", []))}
                for n in self._nodes]

    def _emit_layout(self) -> None:
        self.layoutChanged.emit(self._snapshot())
        self.reordered.emit(self._ws_node_ids())

    def apply_layout(self, nodes: list) -> None:
        """Install a full layout (order + categories), e.g. on session restore.
        Normalized against the workspaces currently known to the sidebar."""
        self._nodes = self._normalize(nodes)
        self.rebuild()

    def _normalize(self, nodes: list) -> list:
        seen: set[str] = set()
        out: list[dict] = []
        for n in nodes or []:
            if not isinstance(n, dict):
                continue
            if n.get("type") == "workspace":
                wid = n.get("id")
                if wid in self._ws_data and wid not in seen:
                    seen.add(wid)
                    out.append({"type": "workspace", "id": wid})
            elif n.get("type") == "category":
                kids = [c for c in n.get("children", [])
                        if c in self._ws_data and c not in seen]
                seen.update(kids)
                out.append({"type": "category",
                            "id": n.get("id") or uuid.uuid4().hex,
                            "name": str(n.get("name", "Category")),
                            "collapsed": bool(n.get("collapsed", False)),
                            "children": kids})
        for wid in self._ws_data:        # any unplaced workspace -> top level
            if wid not in seen:
                out.append({"type": "workspace", "id": wid})
        return out

    # ---- drag/drop node placement (single-level categories) --------------

    def _top_index(self, kind: str, node_id: str):
        for i, n in enumerate(self._nodes):
            if n["type"] == kind and n["id"] == node_id:
                return i
        return None

    def _locate_ws(self, ws_id: str):
        """('top', i) or ('cat', cat_index, child_index) or None."""
        for i, n in enumerate(self._nodes):
            if n["type"] == "workspace" and n["id"] == ws_id:
                return ("top", i)
            if n["type"] == "category" and ws_id in n.get("children", []):
                return ("cat", i, n["children"].index(ws_id))
        return None

    def _detach_node(self, kind: str, node_id: str):
        for i, n in enumerate(self._nodes):
            if n["type"] == kind and n["id"] == node_id:
                return self._nodes.pop(i)
            if n["type"] == "category" and kind == "workspace":
                if node_id in n.get("children", []):
                    n["children"].remove(node_id)
                    return {"type": "workspace", "id": node_id}
        return None

    def _on_node_dropped(self, kind: str, node_id: str,
                         target_id: str, position: str) -> None:
        if node_id == target_id:
            return                            # dropped on itself -> no-op
        before = self._snapshot()
        node = self._detach_node(kind, node_id)
        if node is None:
            return
        if kind == "workspace":
            self._place_workspace(node, target_id, position)
        else:
            self._place_category(node, target_id, position)
        if self._snapshot() == before:
            return                            # no-op drop
        self.rebuild()
        self._emit_layout()

    def _place_workspace(self, node, target_id, position) -> None:
        if not target_id:
            self._nodes.append(node)
            return
        cat_idx = self._top_index("category", target_id)
        if cat_idx is not None:
            if position == "above":
                self._nodes.insert(cat_idx, node)          # out, before cat
            else:                                          # on/below -> into
                self._nodes[cat_idx].setdefault(
                    "children", []).append(node["id"])
            return
        loc = self._locate_ws(target_id)
        if loc is None:
            self._nodes.append(node)
        elif loc[0] == "top":
            self._nodes.insert(loc[1] + (0 if position == "above" else 1), node)
        else:                                              # into that category
            _, cat_i, child_i = loc
            ins = child_i + (0 if position == "above" else 1)
            self._nodes[cat_i]["children"].insert(ins, node["id"])

    def _place_category(self, node, target_id, position) -> None:
        # categories live only at the top level (never nest)
        if not target_id:
            self._nodes.append(node)
            return
        cat_idx = self._top_index("category", target_id)
        if cat_idx is not None:
            self._nodes.insert(cat_idx + (0 if position == "above" else 1), node)
            return
        loc = self._locate_ws(target_id)
        if loc is None:
            self._nodes.append(node)
        else:                              # adjacent to the ws's top-level slot
            top_i = loc[1]
            self._nodes.insert(top_i + (0 if position == "above" else 1), node)

    # ---- category CRUD ---------------------------------------------------

    def _add_category(self, name: str = "New category") -> str:
        cid = uuid.uuid4().hex
        self._nodes.append({"type": "category", "id": cid, "name": name,
                            "collapsed": False, "children": []})
        self.rebuild()
        self._emit_layout()
        row = self._cat_widgets.get(cid)   # let the user name it right away
        if row is not None:
            row.start_rename()
        return cid

    def _cat_node(self, cid: str):
        return next((n for n in self._nodes
                     if n["type"] == "category" and n["id"] == cid), None)

    def _on_cat_toggled(self, cid: str) -> None:
        node = self._cat_node(cid)
        if node is None:
            return
        node["collapsed"] = not node.get("collapsed", False)
        item = self._cat_items.get(cid)
        row = self._cat_widgets.get(cid)
        if item is not None:
            item.setExpanded(not node["collapsed"])
        if row is not None:
            row.set_collapsed(node["collapsed"])
        self._emit_layout()

    def _on_cat_renamed(self, cid: str, name: str) -> None:
        node = self._cat_node(cid)
        if node is None:
            return
        node["name"] = name
        row = self._cat_widgets.get(cid)
        if row is not None:
            row.name_label.setText(name)
        self._emit_layout()

    def _on_cat_deleted(self, cid: str) -> None:
        idx = self._top_index("category", cid)
        if idx is None:
            return
        node = self._nodes.pop(idx)
        kids = [{"type": "workspace", "id": c}
                for c in node.get("children", []) if c in self._ws_data]
        for j, k in enumerate(kids):        # children spill out in place
            self._nodes.insert(idx + j, k)
        self.rebuild()
        self._emit_layout()

    # ---------------------------------------------------------- collapse ---

    @property
    def collapsed(self) -> bool:
        return self._collapsed

    def toggle_collapsed(self) -> None:
        self.set_collapsed(not self._collapsed)

    def set_collapsed(self, collapsed: bool, animate: bool = True) -> None:
        if collapsed == self._collapsed:
            return
        self._collapsed = collapsed
        if collapsed:
            # the panel shrinks to width 0 but its children stay alive:
            # pull focus out (an invisible rename editor must not keep
            # eating keystrokes) and drop the panel from the tab order
            focus = QApplication.focusWidget()
            if focus is not None and self.isAncestorOf(focus):
                focus.clearFocus()
            for w in self._ws_widgets.values():
                w._end_rename()
            for c in self._cat_widgets.values():
                c._end_rename()
        self.setEnabled(not collapsed)
        end = 0 if collapsed else SIDEBAR_WIDTH
        if animate:
            self._anim.stop()
            self._anim.setStartValue(self.maximumWidth())
            self._anim.setEndValue(end)
            self._anim.start()
        else:
            self.setMaximumWidth(end)
