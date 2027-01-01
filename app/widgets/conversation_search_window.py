"""The conversation search window (Ctrl+Shift+F): one box over what was said
in every conversation, closed agents included. `app/conversation_search.py`
does the looking; this is the box, the results and the preview.

It opens on the selected agent's conversation only. Two boxes widen it, and
both start off every time the window is opened: "Whole workspace", and "All
workspaces", which takes the first one in with it. The agent the search
starts from stays the same while the window is up, so the order of the
results doesn't move when a result takes the user to another card.

Results are a tree: a conversation (where it is, whether it is open, its
title) with its matches under it, newest first. The button beside the preview
does what fits the conversation: go to the agent that holds it, or resume a
closed one. `action_of` decides that at the moment it is shown and again when
it is pressed, because an agent can close or start in between.

The search runs on a daemon thread that knows nothing of Qt and hands its
events over in a queue, which a timer empties here. A new search gets a new
queue, so a late event of the one before can't land in it.

No em dash in any string below: this is all read by the user.
"""

from __future__ import annotations

import queue
import threading
import time
from dataclasses import dataclass

from PySide6.QtCore import QRect, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (QColor, QFont, QFontMetrics, QTextCharFormat,
                           QTextCursor)
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QFrame,
                               QHBoxLayout, QLabel, QLineEdit, QPushButton,
                               QSplitter, QStyle, QStyledItemDelegate,
                               QTextEdit, QTreeWidget, QTreeWidgetItem,
                               QVBoxLayout, QWidget)

from .. import conversation_search as cs
from .. import ui_theme
from ..perf_sections import perf_section
from ..ui_theme import Palette
from .window_toggle import close_on_keys

FoundRole = Qt.ItemDataRole.UserRole + 1
HitRole = Qt.ItemDataRole.UserRole + 2
MoreRole = Qt.ItemDataRole.UserRole + 3

SHOWN_HITS = 5          # per conversation, until "Show all"
PAD = 10
WHO_W, TIME_W = 44, 92
AROUND = 2              # messages shown before and after the match
AROUND_CHARS = 1500     # of each of those
MESSAGE_CHARS = 60_000  # of the matching one, centred on the match


@dataclass(frozen=True)
class Snapshot:
    """What the search starts from, read on the GUI thread."""

    ws_id: str
    ws_name: str
    agent_id: str           # "" when no agent is selected
    agent_name: str
    places: tuple


@dataclass(frozen=True)
class Action:
    """What the button offers for a conversation."""

    label: str
    note: str = ""


def _when(at: float) -> str:
    if not at:
        return ""
    then, now = time.localtime(at), time.localtime()
    if then[:3] == now[:3]:
        return time.strftime("%H:%M", then)
    if then[0] == now[0]:
        return time.strftime("%b %d %H:%M", then)
    return time.strftime("%b %d %Y", then)


def _ink(provider: str) -> str:
    return ui_theme.usage_pill_ink(
        "codex" if provider == "openai" else provider) or Palette.TEXT


def where(conv: cs.Conversation) -> str:
    """Where a conversation is, in one line."""
    if conv.is_open:
        return f"{conv.ws_name}  ›  {conv.agent_name}"
    if conv.lane is not None:
        return f"{conv.ws_name}  ›  lane {conv.lane.lane_name}"
    return f"{conv.ws_name}  ›  closed conversation"


class ResultDelegate(QStyledItemDelegate):
    """Draws a conversation in two lines and a match in one, with the
    matched words picked out. Plain item text can't colour a part."""

    def sizeHint(self, option, index) -> QSize:
        h = QFontMetrics(option.font).height()
        if index.data(HitRole) is None and not index.data(MoreRole):
            return QSize(200, 2 * h + 14)
        return QSize(200, h + 9)

    def paint(self, painter, option, index) -> None:
        painter.save()
        r = option.rect
        if option.state & QStyle.StateFlag.State_Selected:
            painter.fillRect(r, QColor(Palette.BG_ACTIVE))
        elif option.state & QStyle.StateFlag.State_MouseOver:
            painter.fillRect(r, QColor(Palette.BG_HOVER))
        bold = QFont(option.font)
        bold.setBold(True)
        found, hit = index.data(FoundRole), index.data(HitRole)
        if index.data(MoreRole):
            painter.setPen(QColor(Palette.ACCENT_GOLD))
            painter.drawText(r.adjusted(PAD, 0, -PAD, 0),
                             Qt.AlignmentFlag.AlignVCenter,
                             index.data(Qt.ItemDataRole.DisplayRole))
        elif hit is not None:
            self._paint_hit(painter, option.font, bold, r, hit)
        elif found is not None:
            self._paint_conversation(painter, option.font, bold, r, found)
        painter.restore()

    @staticmethod
    def _text(painter, font, color, rect, text, right=False) -> int:
        """Draw `text` elided into `rect`; the width it took."""
        fm = QFontMetrics(font)
        text = fm.elidedText(text, Qt.TextElideMode.ElideRight,
                             max(0, rect.width()))
        painter.setFont(font)
        painter.setPen(QColor(color))
        painter.drawText(rect, Qt.AlignmentFlag.AlignVCenter
                         | (Qt.AlignmentFlag.AlignRight if right
                            else Qt.AlignmentFlag.AlignLeft)
                         | Qt.TextFlag.TextSingleLine, text)
        return fm.horizontalAdvance(text)

    def _paint_conversation(self, painter, font, bold, r, found) -> None:
        conv = found.conversation
        painter.fillRect(QRect(r.left(), r.top(), r.width(), 1),
                         QColor(Palette.BORDER_SOFT))
        line = QRect(r.left() + PAD, r.top() + 5, r.width() - 2 * PAD,
                     QFontMetrics(font).height())
        n = len(found.hits)
        side = (f"{'open' if conv.is_open else 'closed'}  ·  {n} "
                f"match{'es' if n != 1 else ''}")
        used = self._text(painter, font, Palette.GREEN if conv.is_open
                          else Palette.TEXT_DIM, line, side, right=True)
        self._text(painter, bold, _ink(conv.provider),
                   line.adjusted(0, 0, -used - 12, 0), where(conv))
        self._text(painter, font, Palette.TEXT_DIM,
                   line.translated(0, line.height() + 2), found.title)

    def _paint_hit(self, painter, font, bold, r, hit) -> None:
        x, right = r.left() + PAD, r.right() - PAD
        self._text(painter, font, Palette.TEXT_DIM,
                   QRect(x, r.top(), WHO_W, r.height()),
                   "You" if hit.role == cs.YOU else "Agent")
        x += WHO_W
        self._text(painter, font, Palette.TEXT_FAINT,
                   QRect(x, r.top(), TIME_W - 8, r.height()), _when(hit.at))
        x += TIME_W
        for text, f, color in ((hit.before, font, Palette.TEXT_DIM),
                               (hit.match, bold, Palette.ACCENT_GOLD),
                               (hit.after, font, Palette.TEXT_DIM)):
            if x < right:
                x += self._text(painter, f, color,
                                QRect(x, r.top(), right - x, r.height()),
                                text)


class ConversationSearchWindow(QWidget):
    """Top-level, non-modal, reused across opens (like EventLogWindow)."""

    openRequested = Signal(object, str, str)    # Conversation, title, query

    TYPING_MS = 250
    POLL_MS = 30

    @perf_section("conversation_search")
    def __init__(self, snapshot, action_of, parent=None):
        """`snapshot()` gives a fresh Snapshot, `action_of(conversation)`
        the Action its button offers now."""
        super().__init__(parent, Qt.WindowType.Window)
        self.setObjectName("ConversationSearchWindow")
        self.setWindowTitle("Search conversations")
        self.resize(1040, 660)
        self._snapshot = snapshot
        self._action_of = action_of
        self.origin: Snapshot | None = None
        self._events: queue.Queue | None = None
        self._stop = threading.Event()
        self._rx = None
        self._touched = False       # the user picked a result themselves
        self._matches = self._conversations = 0

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        bar = QFrame(self)
        bar.setObjectName("WorkspaceHeader")
        bl = QHBoxLayout(bar)
        bl.setContentsMargins(10, 8, 10, 8)
        bl.setSpacing(14)
        self.edit = QLineEdit(bar)
        self.edit.setObjectName("LogSearch")
        self.edit.setPlaceholderText("Search what you and your agents said")
        self.edit.setClearButtonEnabled(True)
        bl.addWidget(self.edit, 1)
        self.workspace_check = QCheckBox("Whole workspace", bar)
        self.workspace_check.setToolTip(
            "Search every conversation in this workspace: its other agents "
            "and the closed ones too")
        self.app_check = QCheckBox("All workspaces", bar)
        self.app_check.setToolTip(
            "Search every conversation of every workspace in AI Hive. "
            "The closest ones come first")
        bl.addWidget(self.workspace_check)
        bl.addWidget(self.app_check)
        root.addWidget(bar)

        info = QFrame(self)
        info.setObjectName("LogInfoRow")
        il = QHBoxLayout(info)
        il.setContentsMargins(12, 4, 12, 4)
        self.status = QLabel(info)
        self.status.setObjectName("HeaderPath")
        il.addWidget(self.status, 1)
        root.addWidget(info)

        split = QSplitter(Qt.Orientation.Horizontal, self)
        split.setChildrenCollapsible(False)
        self.tree = QTreeWidget(split)
        self.tree.setObjectName("ConversationResults")
        self.tree.setHeaderHidden(True)
        self.tree.setIndentation(0)
        self.tree.setRootIsDecorated(False)
        self.tree.setMouseTracking(True)
        self.tree.setExpandsOnDoubleClick(False)
        self.tree.setVerticalScrollMode(
            QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.tree.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.tree.setItemDelegate(ResultDelegate(self.tree))
        split.addWidget(self.tree)
        side = QWidget(split)
        sl = QVBoxLayout(side)
        sl.setContentsMargins(12, 10, 12, 12)
        sl.setSpacing(6)
        self.place = QLabel(side)
        self.place.setObjectName("ConversationPlace")
        self.place.setWordWrap(True)
        self.place.setTextFormat(Qt.TextFormat.PlainText)
        sl.addWidget(self.place)
        self.preview = QTextEdit(side)
        self.preview.setReadOnly(True)
        sl.addWidget(self.preview, 1)
        self.note = QLabel(side)
        self.note.setObjectName("HeaderPath")
        self.note.setWordWrap(True)
        self.note.setTextFormat(Qt.TextFormat.PlainText)
        sl.addWidget(self.note)
        row = QHBoxLayout()
        row.addStretch(1)
        self.go_btn = QPushButton(side)
        self.go_btn.clicked.connect(self._go)
        row.addWidget(self.go_btn)
        sl.addLayout(row)
        split.addWidget(side)
        split.setSizes([580, 460])
        root.addWidget(split, 1)
        self._side = side

        self.empty = QLabel(self.tree.viewport())
        self.empty.setObjectName("HeaderPath")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.setWordWrap(True)
        self.empty.setMargin(24)
        self.empty.setTextFormat(Qt.TextFormat.PlainText)

        self._typing = QTimer(self)
        self._typing.setSingleShot(True)
        self._typing.setInterval(self.TYPING_MS)
        self._typing.timeout.connect(self.run)
        self._poll = QTimer(self)
        self._poll.setInterval(self.POLL_MS)
        self._poll.timeout.connect(self._drain)

        self.edit.textChanged.connect(lambda _t: self._typing.start())
        self.edit.returnPressed.connect(self._enter)
        self.workspace_check.toggled.connect(lambda _on: self.run())
        self.app_check.toggled.connect(self._on_app_toggled)
        self.tree.currentItemChanged.connect(
            lambda item, _old: self._show(item))
        self.tree.itemPressed.connect(self._on_pressed)
        self.tree.itemActivated.connect(self._on_activated)
        close_on_keys(self, "Escape", run=self._escape)
        # the main window's shortcut can't fire while this one is active
        close_on_keys(self, "Ctrl+Shift+F")
        close_on_keys(self, "Ctrl+F", run=self._focus_edit)
        self._show(None)

    # ------------------------------------------------------------ opening ---

    def start_from(self, origin: Snapshot) -> None:
        """Begin at `origin`, in its conversation only: both boxes off. What
        was typed last time stays, selected, and is searched again."""
        self.origin = origin
        for box in (self.workspace_check, self.app_check):
            box.blockSignals(True)
            box.setChecked(False)
            box.blockSignals(False)
        self.workspace_check.setEnabled(True)
        self._focus_edit()
        self.run()

    def scope(self) -> str:
        if self.app_check.isChecked():
            return cs.APP
        return (cs.WORKSPACE if self.workspace_check.isChecked()
                else cs.AGENT)

    def _focus_edit(self) -> None:
        self.edit.setFocus(Qt.FocusReason.ShortcutFocusReason)
        self.edit.selectAll()

    def _on_app_toggled(self, on: bool) -> None:
        # every workspace takes this one in, so its box has nothing to say
        self.workspace_check.setEnabled(not on)
        self.run()

    def _escape(self) -> None:
        """Esc in a search clears it first, as in the event log."""
        if self.edit.hasFocus() and self.edit.text():
            self.edit.clear()
        else:
            self.close()

    def closeEvent(self, event) -> None:
        self._cancel()
        super().closeEvent(event)

    # ---------------------------------------------------------- searching ---

    def _cancel(self) -> None:
        self._typing.stop()
        self._poll.stop()
        self._stop.set()
        self._events = None

    def searching(self) -> bool:
        return self._events is not None or self._typing.isActive()

    def run(self) -> None:
        """Search for what is typed, dropping the search before it."""
        self._cancel()
        if self.origin is None:
            return
        self.tree.clear()
        self._show(None)    # clear() reports no change of the current item
        self._touched = False
        self._matches = self._conversations = 0
        self._rx = cs.pattern(self.edit.text())
        scope = self.scope()
        if self._rx is None:
            self._say(self._scope_text(scope), "Type at least two letters.")
            return
        now = self._snapshot()
        places, ws_id = now.places, self.origin.ws_id
        agent_id, rx = self.origin.agent_id, self._rx
        stop, events = threading.Event(), queue.Queue()
        self._stop, self._events = stop, events

        def work():
            try:
                cs.search(rx, scope, ws_id, agent_id, places, events.put,
                          stop.is_set)
            except Exception as exc:  # noqa: BLE001 - never a stuck search
                events.put(("failed", exc))

        self._say("Searching…", "")
        self._poll.start()
        threading.Thread(target=work, name="ai-hive-conversation-search",
                         daemon=True).start()

    def _drain(self) -> None:
        events = self._events
        until = time.monotonic() + 0.02     # keep the window answering
        while events is not None and time.monotonic() < until:
            try:
                event = events.get_nowait()
            except queue.Empty:
                return
            if event[0] == "found":
                self._add(event[1])
            elif event[0] == "progress":
                self.status.setText(
                    f"{self._count_text()}  ·  reading conversation "
                    f"{event[1] + 1} of {event[2]}")
            else:
                self._poll.stop()
                self._events = events = None
                self._finish(event)

    def _finish(self, event) -> None:
        scope = self.scope()
        if event[0] == "failed":
            self._say("The search stopped: " + str(event[1]),
                      "" if self._matches else "The search failed.")
            return
        _done, read, unread = event
        text = f"{self._count_text()}  ·  {self._scope_text(scope)}"
        if self._conversations > 1:
            text += "  ·  closest first"
        if unread:
            text += (f"  ·  {unread} conversation"
                     f"{'s' if unread != 1 else ''} could not be read")
        if self._matches:
            self._say(text, "")
            return
        if not read and scope == cs.AGENT:
            nothing = (f"{self.origin.agent_name} has no conversation to "
                       f"search." if self.origin.agent_id
                       else "No agent is selected.")
        else:
            nothing = "Nothing found."
        wider = {cs.AGENT: " Tick Whole workspace to look further.",
                 cs.WORKSPACE: " Tick All workspaces to look further."}
        self._say(text, nothing + wider.get(scope, ""))

    def _count_text(self) -> str:
        n, c = self._matches, self._conversations
        return (f"{n} match{'es' if n != 1 else ''} in {c} "
                f"conversation{'s' if c != 1 else ''}")

    def _scope_text(self, scope: str) -> str:
        if scope == cs.APP:
            return "in all workspaces"
        if scope == cs.WORKSPACE:
            return f"in {self.origin.ws_name}"
        if not self.origin.agent_id:
            return "no agent selected"
        return f"in {self.origin.agent_name}'s conversation"

    def _say(self, status: str, empty: str) -> None:
        self.status.setText(status)
        self.empty.setText(empty)
        self.empty.setVisible(bool(empty))
        self._place_empty()

    def _place_empty(self) -> None:
        self.empty.resize(self.tree.viewport().size())

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._place_empty()

    # ------------------------------------------------------------ results ---

    def _add(self, found: cs.Found) -> None:
        """One more conversation, below the ones closer than it."""
        self._conversations += 1
        self._matches += len(found.hits)
        top = QTreeWidgetItem()
        top.setData(0, FoundRole, found)
        top.setToolTip(0, f"{where(found.conversation)}\n{found.title}")
        self.tree.addTopLevelItem(top)
        self._add_hits(top, found, found.hits[:SHOWN_HITS])
        if len(found.hits) > SHOWN_HITS:
            more = QTreeWidgetItem(
                top, [f"Show all {len(found.hits)} matches"])
            more.setData(0, MoreRole, True)
        top.setExpanded(True)
        if not self._touched and self.tree.currentItem() is None:
            self.tree.setCurrentItem(top.child(0))

    @staticmethod
    def _add_hits(top, found, hits) -> None:
        for hit in hits:
            item = QTreeWidgetItem(top)
            item.setData(0, FoundRole, found)
            item.setData(0, HitRole, hit)

    def _on_pressed(self, item, _column: int) -> None:
        self._touched = True
        if item.data(0, MoreRole):
            self._show_all(item)

    def _show_all(self, more) -> None:
        top = more.parent()
        found = top.data(0, FoundRole)
        top.removeChild(more)
        self._add_hits(top, found, found.hits[SHOWN_HITS:])
        self.tree.setCurrentItem(top.child(SHOWN_HITS))

    def _on_activated(self, item, _column: int) -> None:
        """A double click or Enter on a result."""
        self._touched = True
        if item.data(0, MoreRole):
            self._show_all(item)
        elif item.data(0, FoundRole) is not None:
            self._go()

    def _enter(self) -> None:
        """Enter in the box: search now, or step into the results."""
        if self._typing.isActive():
            self.run()
        elif self.tree.topLevelItemCount():
            self._touched = True
            self.tree.setFocus(Qt.FocusReason.TabFocusReason)

    def current(self) -> cs.Found | None:
        item = self.tree.currentItem()
        return item.data(0, FoundRole) if item is not None else None

    def _go(self) -> None:
        found = self.current()
        if found is not None:
            self.openRequested.emit(found.conversation, found.title,
                                    " ".join(self.edit.text().split()))
            if self.isVisible():
                self._offer(found.conversation)

    # ------------------------------------------------------------ preview ---

    def _offer(self, conv: cs.Conversation) -> None:
        action = self._action_of(conv)
        self.go_btn.setText(action.label)
        self.go_btn.setVisible(bool(action.label))
        self.note.setText(action.note)
        self.note.setVisible(bool(action.note))

    def _show(self, item) -> None:
        found = item.data(0, FoundRole) if item is not None else None
        for w in (self.place, self.preview):
            w.setVisible(found is not None)
        if found is None:
            self.go_btn.hide()
            self.note.hide()
            return
        hit = item.data(0, HitRole) or found.hits[0]
        self.place.setText(f"{where(found.conversation)}\n{found.title}")
        self._offer(found.conversation)
        self._write(found, hit)

    def _write(self, found: cs.Found, hit: cs.Hit) -> None:
        """The matching message between its neighbours, scrolled to the
        match."""
        edit = self.preview
        edit.clear()
        cursor = QTextCursor(edit.document())
        agent = found.conversation.agent_name or "Agent"
        head, body, mark = (QTextCharFormat() for _ in range(3))
        head.setFontWeight(QFont.Weight.Bold)
        body.setForeground(QColor(Palette.TEXT))
        mark.setBackground(QColor(Palette.SELECTION))
        mark.setForeground(QColor(Palette.SELECTION_FG))
        first = None
        lo = max(0, hit.index - AROUND)
        for i, message in enumerate(
                found.messages[lo:hit.index + AROUND + 1], start=lo):
            if i > lo:
                cursor.insertText("\n\n", body)
            head.setForeground(QColor(Palette.ACCENT_BLUE if message.role
                                      == cs.YOU else
                                      _ink(found.conversation.provider)))
            who = "You" if message.role == cs.YOU else agent
            cursor.insertText("  ·  ".join(
                part for part in (who, _when(message.at)) if part) + "\n",
                head)
            text = message.text
            if i != hit.index:
                if len(text) > AROUND_CHARS:
                    text = text[:AROUND_CHARS].rstrip() + "…"
                cursor.insertText(text, body)
                continue
            m = self._rx.search(text) if self._rx is not None else None
            if len(text) > MESSAGE_CHARS:
                start = max(0, (m.start() if m else 0) - MESSAGE_CHARS // 2)
                text = ("…" if start else "") + text[
                    start:start + MESSAGE_CHARS] + "…"
            at = 0
            for m in (self._rx.finditer(text) if self._rx is not None
                      else ()):
                cursor.insertText(text[at:m.start()], body)
                if first is None:
                    first = cursor.position()
                cursor.insertText(m.group(), mark)
                at = m.end()
            cursor.insertText(text[at:], body)
        place = QTextCursor(edit.document())
        place.setPosition(first or 0)
        edit.setTextCursor(place)
        # the match about a third down, with what led to it above
        bar = edit.verticalScrollBar()
        bar.setValue(bar.value() + edit.cursorRect(place).top()
                     - edit.viewport().height() // 3)
