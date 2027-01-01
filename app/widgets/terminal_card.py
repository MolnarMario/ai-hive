"""TerminalCard: one tiled agent view — header, console, command input.

The card is a pure view over a model-owned TerminalAgent: it renders the
agent's log/output and forwards user input. It never owns the process, so
deleting a card can never kill anything by side effect; teardown goes
through WorkspaceManager. Call detach() before deleting the card so late
agent signals can't fire into a dead widget.
"""

import datetime
import re
import time

from PySide6.QtCore import (QEvent, QMimeData, QPoint, QPointF, QRectF, QSize,
                            Qt, QTimer, Signal)
from PySide6.QtGui import (QAction, QColor, QCursor, QDrag, QGuiApplication,
                           QPainter, QPainterPath, QPen, QPixmap,
                           QTextCharFormat, QTextCursor)
from PySide6.QtWidgets import (QApplication, QFrame, QHBoxLayout, QLabel,
                               QLineEdit, QMenu, QPlainTextEdit, QSizePolicy,
                               QToolButton, QToolTip, QVBoxLayout, QWidget)

from .. import (event_wait, providers, scheduled_send, transcripts,
                ui_theme)
from ..ansi_parser import AnsiSgrParser, CharStyle
from ..process_worker import AI_KINDS, describe_pid
from ..terminal_agent import (ANSWER_TEXT, BUSY_IDLE_MS, FOCUS_REPORTS,
                              MARK_ANSWER, MARK_PROMPT, STREAM_INPUT,
                              STREAM_SYSTEM, AgentStatus, TerminalAgent)
from ..ui_theme import Palette, repolish
from .header_icons import CacheMark, LaneChip
from .options_panel import icon_family
from .ornaments import BootVeil, ElidingLabel, close_on_anchor_press
from .terminal_view import (is_answer_echo, is_reply_footer,
                            reply_footer_clock)
from ..perf_sections import perf_section

_LINE_BREAKS = re.compile(r"[\r\n]")

# How long the boot veil may cover a launching terminal before it lifts on its
# own. Readiness normally arrives in a second or two; this only exists so a
# child that never emits the ready signal at all (an exotic pty shell) can
# never leave the user looking at a cover instead of their terminal.
BOOT_VEIL_MAX_MS = 25_000
# The same veil covers a terminal while it takes a new font (begin_font_veil).
# It lifts once the pty has its new size and the child has printed nothing for
# FONT_VEIL_QUIET_MS, which is the end of the child's redraw at the new size,
# or after FONT_VEIL_MAX_MS, because a working agent's spinner never goes
# quiet.
FONT_VEIL_QUIET_MS = 300
FONT_VEIL_MAX_MS = 3000
# How often the open lane chip menu re-reads its integrator items.
LANE_MENU_REFRESH_MS = 400
# How much of an agent's raw pty tail is replayed when a card is (re)built or
# a restored snapshot changes width. This is a COMPROMISE, not a free bound: re-measured
# on real classic-renderer captures at ~100 cols, 128 KiB projects only 844-1519
# of HISTORY_LINES' 2000 lines, so the cap is already what truncates reachable
# scrollback, and LOWERING it costs milestones (an earlier note here claimed
# 96 KiB filled all 2000; that was wrong on this data -- 96 KiB reaches 576-1126).
# The other side is that this runs on the GUI thread per card: 128 KiB costs
# ~80ms per card since the pyte wrapper came off (~250ms before it), so a retile
# across a six-agent hive spends about half a second projecting.
# See TerminalCard._replay_with_marks and _reproject_on_size.
REPLAY_PROJECT_CAP = 128 * 1024
# How much is projected in the CONSTRUCTOR, before the tiling grid has given the
# card its real width. That first projection is guaranteed to be thrown away and
# redone (see _rerender_restored), so spending the full cap on it was pure waste:
# every card at launch projected 128 KiB twice, once at a width that never
# reaches the screen. A screenful is enough to paint something immediately --
# which is the only reason to feed anything this early -- and costs ~5ms instead
# of ~80ms. Do NOT raise it to "get the scrollback sooner": the settled-size
# projection is what puts scrollback in, and it lands within ~120ms.
REPLAY_SEED_CAP = 8 * 1024
# Backstop for that settled-size projection. TerminalView._apply_resize returns
# EARLY when rows/cols are unchanged, so sizeChanged is NOT guaranteed to fire --
# a card built at exactly its final size would otherwise keep the seed forever
# and show a screenful with no scrollback behind it. Comfortably past the view's
# own 120ms resize debounce, so a real resize wins the race and this stays a
# backstop rather than a second projection.
REPLAY_SETTLE_MS = 300
# how much of a transcript prompt must be found on a scrollback line to call it
# that prompt's echo (see TerminalCard._recover_marks)
_MARK_MATCH_CHARS = 28
_MARK_WS_RE = re.compile(r"\s+")
# markdown syntax and drawing glyphs the renderer paints rather than prints,
# dropped from both sides of a reply match (see _norm_reply_line)
_MARK_MD_RE = re.compile("[*`_#>❯•⏺─-╿]")
# quiet spells a card will spend looking for the newest finished reply of its
# conversation in a scrollback the child drew after the card was built (see
# TerminalCard._rescan_recovery). The scan is ~35 ms over a full history, so
# this is a handful of attempts per reply, not a poll: it stops once that reply
# has its stamp.
_RECOVER_RESCAN_TRIES = 6
# How long a card's terminal must be quiet before it runs that check. Longer
# than the agent's own settle (BUSY_IDLE_MS), so the live mark that settle
# places is already on the card when the check looks.
STAMP_CHECK_MS = BUSY_IDLE_MS + 500
# how soon after a redraw a Codex card looks for the footers its stamps go
# under (see _place_screen_stamps). A ceiling, not a debounce: Codex redraws
# without a pause while it works.
SCREEN_STAMP_MS = 150
# how many rows above a footer hold the end of its reply
_FOOTER_REPLY_ROWS = 8
# how much of the END of a reply's last line must be found on a scrollback row
# to call it that reply's last row (see _reply_end_row). Shorter than the
# prompt window: a wrapped line's final row holds only what spilled onto it,
# which can be a few words.
_REPLY_TAIL_CHARS = 16
# rows of hook output allowed between a reply's last line and the blank row
# under it: a Stop hook's "⎿  Stop says: ..." message plus the rows it wraps
# onto (see _reply_end_row)
_HOOK_ROWS = 4
# how far apart a LIVE reply mark and a RECOVERED one may sit and still be the
# same reply (see _refresh_reply_marks). The two anchors normally agree exactly
# -- reply_anchor_line returns the footer row + 1, _reply_end_row returns i + 3
# where i + 2 is that same footer -- so this only covers the shapes where they
# fall back differently: recovery to the blank row directly under the reply
# text, the live path to the footer row itself. Three rows spans that gap and
# nothing else; a reply is never two turns away from itself.
_STAMP_MERGE_SLACK = 3
# providers whose transcript records say when each reply finished (see
# TerminalCard._recover_marks)
_RECOVERABLE = ("claude", "gemini", "openai")

# How long an answer dot placed before Claude printed its "User answered"
# row keeps watching the output for that row (TerminalCard._mark_anchor).
# The row follows the PostToolUse hook by one render, well inside this.
_ANSWER_WAIT_S = 10.0
# ...and how often it looks. One look scans up to _ANSWER_ANCHOR_SCAN rows,
# about 4 ms at 120 columns, too much for every chunk of a streaming reply.
_ANSWER_POLL_MS = 100


def _norm_line(text: str) -> str:
    """Lowered, whitespace-collapsed, prompt glyphs dropped -- the form both
    sides of the milestone-recovery match are compared in."""
    return _MARK_WS_RE.sub(" ", text.replace(">", " ").replace("❯", " ")
                           .lower()).strip()


def _norm_reply_line(text: str) -> str:
    """_norm_line, plus the markdown the renderer eats. A reply is written as
    markdown and PAINTED as styled text -- `code`, **bold** and heading hashes
    arrive on screen as SGR runs with the syntax characters gone -- so matching
    a transcript reply against a rendered line has to drop them from both
    sides. Bullet and box glyphs go too: the renderer draws its own."""
    return _MARK_WS_RE.sub(" ", _MARK_MD_RE.sub(" ", text).lower()).strip()


def _last_content_line(text: str) -> str:
    """The last line of a reply that has anything on it once normalized -- the
    line that ends up at the bottom of that reply on screen."""
    for line in reversed(text.splitlines()):
        if _norm_reply_line(line):
            return line
    return ""


def _reply_tail(text: str) -> str:
    """What _reply_end_row looks for on screen: the normalized end of a
    reply's last line, or "" when that is too short to identify a row."""
    tail = _norm_reply_line(_last_content_line(text))[-_REPLY_TAIL_CHARS:]
    return tail if len(tail) >= 8 else ""


def _merge_replies(old: list, fresh: list) -> list:
    """A cached reply list brought up to date with a fresh read.

    The fresh read is authoritative from its first reply on, because
    transcripts.reply_times reads only the transcript's tail. Older replies
    drop out of that window as the conversation grows, but their rows are
    still in the scrollback and keep their stamps from the cached list. An
    empty read (no transcript yet) changes nothing."""
    if not fresh:
        return list(old)
    start = fresh[0][0]
    return [r for r in old if r[0] < start] + list(fresh)


def _reply_end_row(lines: list[str], tail: str, start: int) -> int | None:
    """The blank row directly under where a reply ENDED, at or after `start`.

    Two conditions, and each is load-bearing. The row must contain the TAIL of
    the reply's last line -- not its head, because a long final line wraps and
    only its last rendered row carries the tail, which is precisely the row the
    reply ends on. And the row BELOW must be blank, which is what proves the
    reply really ended there.

    Both come from the same measured failure. pyte does not reflow, so a card
    resized mid-session keeps BOTH renders of a reply in its scrollback, the
    older one truncated wherever the redraw overwrote it. Matching the head
    found that stale copy first and stamped 4 rows into it, i.e. the middle of
    a paragraph. The tail is usually missing from a truncated copy, and the
    blank-row test rejects it outright when it is not, so the scan simply walks
    on to the real one.

    A footer directly below that blank row moves the anchor down past it, so a
    recovered stamp and a live one land in the SAME place relative to the
    "<verb> for Ns" line (see TerminalView.reply_anchor_line).

    The blank row is also the right place to draw: the stamp is painted into a
    row's empty right-hand tail and skipped when the row's own content runs too
    close to the edge (see TerminalView.paintEvent), so a full line of prose
    would silently lose the very stamp this feature exists to show. Nothing
    matching means no stamp -- the same contract reply_anchor_line() and the
    paint-time skip already follow.

    One thing may sit between the reply and that blank row: a hook's message,
    which Claude prints as a "⎿" row directly under the reply. A user-level
    Stop hook that echoes the time puts one under EVERY reply, and requiring
    the very next row to be blank lost every recovered stamp in every
    terminal (measured on the user's saved screens). Only a row that STARTS
    with that glyph opens the allowance, so a reply that simply carries on
    below its matched row is still rejected."""
    for i in range(start, len(lines) - 1):
        if tail not in lines[i]:
            continue
        blank = i + 1
        if lines[blank].startswith("⎿"):
            while (blank < len(lines) - 1 and lines[blank]
                   and blank - i <= _HOOK_ROWS):
                blank += 1
        if lines[blank]:
            continue
        # the blank row under the reply text is only the stamp's home when
        # Claude's own turn footer is NOT there. When it is (the newest reply,
        # the one whose footer survived), the stamp belongs UNDER it, beside
        # nothing rather than wedged between the reply and its own footer --
        # which is exactly what the user asked to have moved.
        if (blank + 2 < len(lines) and is_reply_footer(lines[blank + 1])
                and not lines[blank + 2]):
            return blank + 2
        return blank
    return None


def _format_reply_stamp(ts: float) -> str:
    """The date AND time a reply finished, e.g. "Aug 19, 19:14".

    Never time-only, not even for a reply from today: this is now the ONLY
    surface carrying a reply time (the card header's badge was removed at the
    user's request), and a bare HH:MM on a conversation reopened days later
    reads as "just now". Computed at REFRESH time rather than capture time,
    so a stamp minted today still says so once the day turns over."""
    return datetime.datetime.fromtimestamp(ts).strftime("%b %d, %H:%M")


def _clock_times(ts: float) -> set[tuple[int, int]]:
    """The (hour, minute) a footer may show for a reply that ended at `ts`:
    Codex reads the clock again to draw it, up to a moment later."""
    ends = (datetime.datetime.fromtimestamp(ts + late) for late in (0, 2))
    return {(at.hour, at.minute) for at in ends}

_GLYPH_STATE = {
    AgentStatus.IDLE: "idle",
    AgentStatus.STARTING: "starting",
    AgentStatus.RUNNING: "running",
    AgentStatus.STOPPING: "starting",
    AgentStatus.EXITED_OK: "dead",
    AgentStatus.EXITED_ERR: "dead",
    AgentStatus.CRASHED: "dead",
    AgentStatus.FAILED: "dead",
}

_ENDED = (AgentStatus.EXITED_OK, AgentStatus.EXITED_ERR,
          AgentStatus.CRASHED, AgentStatus.FAILED)

INPUT_STYLE = CharStyle(fg=Palette.INPUT_ECHO, bold=True)
SYSTEM_STYLE = CharStyle(fg=Palette.SYSTEM_MSG, italic=True)

# drag payload for reordering agent cards within a workspace (started by
# _CardHeader, resolved by WorkspacePage's drop handling)
CARD_REORDER_MIME = "application/x-aihive-card-reorder"


def _snippet(text: str, limit: int = 140) -> str:
    """One-line preview of a queued message for a tooltip or a list row."""
    flat = " ".join((text or "").split())
    return flat if len(flat) <= limit else flat[:limit - 1] + "…"


class _CardHeader(QFrame):
    """The card's title bar, which doubles as its drag handle. A left-drag
    from EMPTY header space past a small threshold starts a reorder drag; the
    buttons consume their own presses, so they never drag, while the labels
    (name/model/summary/usage) don't consume presses, so the whole strip
    except the buttons is grabbable, exactly the area the user asked to drag
    from. A plain click (no movement) is left alone, so double-click-to-rename
    on the title still works.

    There is no right-click menu any more. Restart and the lane
    actions it carried live in the hover tray (see _HeaderTools), where the
    user can find them: the user forgot a right-click menu on a title bar was
    there at all."""

    _SLOP = 8

    def __init__(self, card, parent=None):
        super().__init__(parent)
        self._card = card
        self._press = None
        # an open-hand over the empty strip hints it's a drag handle; the child
        # buttons/title set their own cursors, so only the grabbable area shows it
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        # Qt hands a Resize or LayoutRequest to the widget's layout BEFORE its
        # event filters, so the layout has already placed the old forms when
        # this runs; _fit_header redoes the layout at once when it changed one
        self.installEventFilter(self)

    def eventFilter(self, obj, event):
        if obj is self and event.type() in (QEvent.Type.LayoutRequest,
                                            QEvent.Type.Resize,
                                            QEvent.Type.Show):
            self._card._fit_header()
        return False

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._press = event.position().toPoint()
            event.accept()   # take the implicit grab so we see the moves
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if (self._press is not None
                and event.buttons() & Qt.MouseButton.LeftButton
                and (event.position().toPoint() - self._press).manhattanLength()
                > self._SLOP):
            self._press = None
            self._card._begin_reorder_drag()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self._press = None
        super().mouseReleaseEvent(event)


# The "⋯" tray's icons, from the Windows icon font the Options panel's rows
# use (options_panel.icon_family), so the card and the Options panel share one
# set: one stroke, one size, and a picture for each action rather than a
# symbol to decode (the old flag, scales and arrows said little about Make
# integrator, Reviewers and Remote control). Each is (icon-font code point,
# Segoe UI Symbol glyph): the second is drawn only on a system with neither
# icon font, where a private-use code point would draw as an empty box. The
# QSS gives these buttons the icon font first and Segoe UI Symbol after it.
# A-/A+ stay text: the icon font's FontDecrease/FontIncrease are an "A" with
# a caret too small to read at this size.
_TRAY_ICONS = {
    "CardStop": ("", "■"),            # Stop
    "CardRestart": ("", "↻"),         # Refresh
    "CardAdopt": ("", "⎇"),           # the Options panel's lanes icon
    "CardJoinLane": ("", "⇉"),        # People: a lane shared
    "CardIntegrator": ("", "⚑"),      # the ship: it ships the lanes
    "CardPlanner": (chr(0xE70F), chr(0x270E)),  # Edit: it writes plans
    "CardReviewers": ("", "⚖"),       # a clipboard checklist
    "CardScheduleSend": ("", "⏱"),    # Stopwatch: a countdown
    "CardRemoteControl": ("", "⇄"),   # phone and screen: hand it over
    "CardMaximize": ("", ""),         # FullScreen
    "CardRestore": ("", ""),          # BackToWindow
}


def _tray_icon(name: str) -> str:
    """The tray button's glyph: the icon font's when it is installed, else
    the Segoe UI Symbol fallback."""
    glyph, fallback = _TRAY_ICONS[name]
    return glyph if icon_family() else fallback


class _MaximizeButton(QToolButton):
    """The maximize / restore button. With the icon font it is that font's
    FullScreen / BackToWindow glyph, like every other tray icon
    (`_TRAY_ICONS`). Without it, the button paints four diagonal arrows:
    maximize points them out at the corners, restore points them in at the
    middle, in the header's own inks (CARDHEAD_SUB, then CARDHEAD_FG while
    hovered), read from Palette at paint time."""

    _BOX = 16   # icon edge in px; the 24-unit drawing below is scaled to it
    # the top-left arrow on a 24 grid, the other three mirror about 12:
    # (tail, tip, the two head ends). Restore points the arrow back in.
    _OUT = ((10.0, 10.0), (3.0, 3.0), ((3.0, 8.5), (8.5, 3.0)))
    _IN = ((3.0, 3.0), (9.0, 9.0), ((3.5, 9.0), (9.0, 3.5)))

    def __init__(self, parent=None):
        super().__init__(parent)
        self.restored = False
        self._glyphs = bool(icon_family())
        self._sync_glyph()

    def _sync_glyph(self) -> None:
        if self._glyphs:
            self.setText(_tray_icon(
                "CardRestore" if self.restored else "CardMaximize"))

    def set_restored(self, on: bool) -> None:
        if on != self.restored:
            self.restored = on
            self._sync_glyph()
            self.update()

    def sizeHint(self):
        if self._glyphs:
            return super().sizeHint()
        # an iconless, textless QToolButton collapses to its padding; match
        # the height of the glyph buttons beside it (about 26px)
        return QSize(self._BOX + 12, self._BOX + 10)

    def paintEvent(self, event):
        super().paintEvent(event)   # the QSS hover plate, and the glyph
        if self._glyphs:
            return
        tail, tip, head = self._IN if self.restored else self._OUT
        ink = Palette.CARDHEAD_FG if self.underMouse() else Palette.CARDHEAD_SUB
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        k = self._BOX / 24.0
        p.translate((self.width() - self._BOX) / 2.0,
                    (self.height() - self._BOX) / 2.0)
        p.scale(k, k)
        pen = QPen(QColor(ink), 2.4)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        path = QPainterPath()
        for sx in (1, -1):
            for sy in (1, -1):
                def pt(x, y, sx=sx, sy=sy):
                    return QPointF(x if sx > 0 else 24 - x,
                                   y if sy > 0 else 24 - y)
                path.moveTo(pt(*tail))
                path.lineTo(pt(*tip))
                path.moveTo(pt(*head[0]))
                path.lineTo(pt(*tip))
                path.lineTo(pt(*head[1]))
        p.drawPath(path)
        p.end()


class _TaskSummaryLabel(ElidingLabel):
    """The header's task summary. When the header leaves it room for only an
    ellipsis, it draws a clipboard in its place and shows the whole text the
    moment the pointer arrives.

    A lone "…" sat right beside the "⋯" actions strip and read as a second
    copy of it. The clipboard says "a task is here" instead, and the peek is
    shown on enter rather than after the platform's tooltip delay, matching
    the actions tray next to it. A summary that merely loses its tail keeps
    its text and the ordinary tooltip: it already says what it is."""

    _ICON_W = 18        # also the floor under the label while it has text
    _BOX = 16           # icon edge in px; the 24-unit drawing is scaled to it
    _MIN_SHOWN = 6      # fewer real characters than this is not a summary
    _PEEK_W = 380       # the peek wraps past this many px

    def __init__(self, parent=None):
        super().__init__(parent)
        self._icon = False

    def icon_mode(self) -> bool:
        return self._icon

    def set_full_text(self, text: str) -> None:
        super().set_full_text(text)
        self.setMinimumWidth(self._ICON_W if self._full else 0)

    def _refit(self) -> None:
        super()._refit()
        shown = self.text()
        icon = bool(self._full) and shown != self._full \
            and len(shown.rstrip("…").strip()) < self._MIN_SHOWN
        if icon:
            self.clear()
        if icon != self._icon:
            self._icon = icon
            if not icon:
                QToolTip.hideText()
            self.update()

    def _peek(self) -> None:
        from html import escape
        fm = self.fontMetrics()
        w = min(self._PEEK_W, fm.horizontalAdvance(self._full) + 8)
        QToolTip.showText(
            self.mapToGlobal(QPoint(0, self.height())),
            f'<table width="{w}"><tr><td>{escape(self._full)}</td></tr></table>',
            self, self.rect())

    def enterEvent(self, event):
        if self._icon:
            self._peek()
            self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        if self._icon:
            QToolTip.hideText()
            self.update()
        super().leaveEvent(event)

    def event(self, event):
        if self._icon and event.type() == QEvent.Type.ToolTip:
            return True      # the peek is already up, don't re-show it late
        return super().event(event)

    def paintEvent(self, event):
        super().paintEvent(event)
        if not self._icon:
            return
        ink = Palette.CARDHEAD_FG if self.underMouse() else Palette.CARDHEAD_SUB
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        k = self._BOX / 24.0
        p.translate(0.0, (self.height() - self._BOX) / 2.0)
        p.scale(k, k)
        pen = QPen(QColor(ink), 2.2)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.drawRoundedRect(QRectF(4.5, 4.5, 15.0, 17.0), 2.5, 2.5)   # board
        p.setBrush(QColor(ink))
        p.drawRoundedRect(QRectF(8.5, 2.0, 7.0, 5.0), 1.5, 1.5)      # clip
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawLine(QPointF(8.5, 12.0), QPointF(15.5, 12.0))          # text rows
        p.drawLine(QPointF(8.5, 16.0), QPointF(13.5, 16.0))
        p.end()


class _FitLabel(QLabel):
    """A header label with shorter forms of its text, longest first: the model
    chip's "Opus 5.5 · high · auto", "Opus 5.5 · high", "Opus 5.5", or the
    context badge's "10% of 1M", "10%". `TerminalCard._fit_header` picks the
    form (`set_level`) so the header never asks for more room than it has.

    A plain QLabel can't shrink below its text, and an over-subscribed header
    squeezes it anyway (see _HeaderTools), so the label clipped mid-word:
    "10% of 1" read as one percent of one. `text()` is the form shown and
    `full_text()` the longest one, which the tooltip also spells out."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._forms = [""]
        self._level = 0

    def set_forms(self, forms) -> None:
        kept = []
        for f in forms:
            if f and f not in kept:
                kept.append(f)
        self._forms = kept or [""]
        self.setText(self._forms[min(self._level, len(self._forms) - 1)])

    def full_text(self) -> str:
        return self._forms[0]

    def levels(self) -> int:
        return len(self._forms)

    def level(self) -> int:
        return self._level

    def width_at(self, level: int) -> int:
        # QLabel's own hint less the shown text, plus the form's text, both
        # measured the way QLabel measures: the form's exact hint
        self.ensurePolished()
        fm = self.fontMetrics()
        flags = int(Qt.AlignmentFlag.AlignLeft.value)

        def text_w(t):
            return fm.boundingRect(0, 0, 4000, 2000, flags, t).width()
        form = self._forms[min(level, len(self._forms) - 1)]
        return (self.minimumSizeHint().width() - text_w(self.text())
                + text_w(form))

    def set_level(self, level: int) -> None:
        self._level = level
        self.setText(self._forms[min(level, len(self._forms) - 1)])


class _ToolsTray(QFrame):
    """The floating strip that carries the card's actions while the pointer is
    on the header tools.

    It is a child of the HEADER, not of `_HeaderTools`, so it can hang out to
    the left over the summary and the model chip. Enter/leave are forwarded to
    the owner: the pointer moving from the hint onto a button crosses a widget
    boundary Qt reports as a Leave, and the tray is a sibling rather than a
    child, so `_HeaderTools` never hears the pointer arrive or depart."""

    def __init__(self, owner, parent):
        super().__init__(parent)
        self._owner = owner
        self.setObjectName("CardToolsTray")
        # a plain QWidget ignores a stylesheet background; the tray covers the
        # header text underneath it, so an opaque fill is the whole point
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)

    def enterEvent(self, event):
        self._owner._set_open(True)
        super().enterEvent(event)

    def leaveEvent(self, event):
        QTimer.singleShot(0, self._owner._recheck)
        super().leaveEvent(event)


class _HeaderTools(QWidget):
    """The card's action buttons (restart, the lane actions,
    scheduled send, remote control, A- / A+ / maximize), collapsed to a narrow "⋯"
    strip until the pointer is over them.

    Laid out permanently they would cost ~300px of every header, and that
    width comes straight out of the task summary, which is the thing that
    tells two agents apart on a split screen. Collapsing them gives it back
    without hiding them anywhere the user has to go looking for. Each button
    is a single glyph, so each carries a tooltip that names its action.

    `before_open` runs just before the tray shows, so the card sets which
    buttons are enabled, and which are offered at all (`withhold`), from the
    agent's state at that moment.

    THE EXPANDED BUTTONS DO NOT LIVE IN THE HEADER'S LAYOUT, and that is the
    invariant here. This widget's own footprint is FIXED at the hint width for
    the life of the card; hovering only shows a `_ToolsTray` floating over the
    header, right-aligned to this strip. Growing inside the layout worked only
    while the header had slack to give: past three cards across a 1080p screen
    the header is already OVER-SUBSCRIBED (the model chip alone asks for
    ~260px and a QLabel cannot shrink below its own text), and Qt's response
    to a layout it cannot satisfy is to shrink EVERY item proportionally,
    minimums included -- measured at a 480px header, 27px for a button whose
    sizeHint is 65, at which point QToolButton elides "A-" and "A+" to "...".
    Three ellipses in a row where two font steppers should be, reported live.
    A widget that is never asked for space cannot be squeezed, so do not put
    these buttons back in the layout, and do not "fix" this by giving them a
    minimum width: the over-subscribed path shrinks below the minimum too.

    Qt sends Leave to a parent when the pointer enters one of its children, so
    a naive leaveEvent would hide the buttons the instant the user reached for
    one. The close is therefore deferred by one turn of the event loop and
    checked against the real cursor position, which is inside this widget's
    rect -- or the tray's -- for as long as the pointer is over any of them.

    That one check is not enough on its own. A slow exit fires Leave on the
    first pixel past the edge, and under fractional DPI scaling (main.py sets
    PassThrough) QCursor.pos() can round that pixel back inside the tray. The
    check says "inside", the pointer is already gone, and no event ever comes
    to close it: the tray stuck open on every slow exit up or down. So while
    the tray is open a timer repeats the check, and a missed Leave costs at
    most one tick."""

    _HINT_W = 20   # wide enough for the "⋯" at its 18px (#CardToolsHint)
    _WATCH_MS = 150

    def __init__(self, parent=None):
        super().__init__(parent)
        self._open = False
        self._buttons = []
        self._withheld = set()
        self.before_open = None
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)
        self.hint = QLabel("⋯", self)   # midline horizontal ellipsis
        self.hint.setObjectName("CardToolsHint")
        self.hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.hint.setFixedWidth(self._HINT_W)
        self.hint.setToolTip("Agent actions")
        lay.addWidget(self.hint)
        self.setFixedWidth(self._HINT_W)
        self.tray = _ToolsTray(self, parent)
        tl = QHBoxLayout(self.tray)
        # no margins or gaps: every pixel of the tray is a button, so there is
        # no dead strip between them or at the edge the pointer arrives from
        tl.setContentsMargins(1, 1, 1, 1)   # the tray's own 1px border
        tl.setSpacing(0)
        self.tray.hide()
        self._watch = QTimer(self)
        self._watch.setInterval(self._WATCH_MS)
        self._watch.timeout.connect(self._recheck)

    def add(self, btn) -> None:
        btn.setParent(self.tray)
        # fill the tray's full height, so the hover area is the whole header
        # strip and leaving it up or down closes the tray
        btn.setSizePolicy(QSizePolicy.Policy.Preferred,
                          QSizePolicy.Policy.Expanding)
        btn.hide()
        self._buttons.append(btn)
        self.tray.layout().addWidget(btn)

    def is_open(self) -> bool:
        return self._open

    def withhold(self, btn, on: bool) -> None:
        """Keep `btn` out of the tray (True) or offer it again (False). A
        withheld button takes no room. One that applies but can't run right
        now is disabled instead, so its tooltip can say why."""
        if on:
            self._withheld.add(btn)
        else:
            self._withheld.discard(btn)
        if self._open:
            btn.setVisible(not on)
            self._place_tray()

    def _place_tray(self) -> None:
        """Right-align the tray on this strip, inside the header.

        The strip is the thing the pointer is on, so the tray has to reach it;
        everything else it covers is text the hover is deliberately borrowing.
        Clamped to the header's left edge so a card too narrow for the tray
        loses the left end of the header rather than pushing the buttons off
        the near side."""
        head = self.parentWidget()
        if head is None:
            return
        size = self.tray.sizeHint()
        mine = self.geometry()
        x = max(0, mine.right() + 1 - size.width())
        h = max(size.height(), mine.height())
        y = mine.center().y() - h // 2
        self.tray.setGeometry(x, max(0, y), size.width(), h)

    def _set_open(self, on: bool) -> None:
        if on == self._open:
            return
        self._open = on
        if on and self.before_open is not None:
            self.before_open()
        self.hint.setVisible(not on)
        for b in self._buttons:
            b.setVisible(on and b not in self._withheld)
        if on:
            self._place_tray()          # before show(), or it flashes at 0,0
            self.tray.show()
            self.tray.raise_()
            self._watch.start()
        else:
            self._watch.stop()
            self.tray.hide()

    def enterEvent(self, event):
        self._set_open(True)
        super().enterEvent(event)

    def leaveEvent(self, event):
        QTimer.singleShot(0, self._recheck)
        super().leaveEvent(event)

    def moveEvent(self, event):
        if self._open:
            self._place_tray()
        super().moveEvent(event)

    def resizeEvent(self, event):
        if self._open:
            self._place_tray()
        super().resizeEvent(event)

    def _recheck(self) -> None:
        try:
            pos = QCursor.pos()
            # while the tray is up it covers the strip, so only the tray
            # counts: a pointer above or below it must close it
            if self.tray.isVisible():
                inside = self.tray.rect().contains(self.tray.mapFromGlobal(pos))
            else:
                inside = self.rect().contains(self.mapFromGlobal(pos))
        except RuntimeError:      # widget went away under the timer
            return
        if not inside:
            self._set_open(False)


# the sleep screen's summary is a few lines in the middle of the card, not
# the whole title: a longer one is cut here
_SLEEP_SUMMARY_CHARS = 240
# Claude's recaps run two or three sentences, about 300 characters; this cut
# only stops a freak one from pushing the resume button off a small card
_SLEEP_RECAP_CHARS = 600
_SLEEP_RECAP_WIDTH = 560


class SleepScreen(QFrame):
    """What a card shows while its agent is asleep to free memory (Options >
    Free up RAM): black, the conversation's summary in the middle, Claude's
    recap of where the work stands under it (when it wrote one that is still
    current), when it was last active, and the way back. A click anywhere on it resumes the
    conversation, and so does a key, like on any stopped card."""

    resumeRequested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("SleepScreen")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 24, 24, 24)
        lay.setSpacing(10)
        lay.addStretch(1)
        self.caption = QLabel("ASLEEP TO FREE MEMORY", self)
        self.caption.setObjectName("SleepCaption")
        self.summary = QLabel(self)
        self.summary.setObjectName("SleepSummary")
        self.summary.setWordWrap(True)
        self.recap = QLabel(self)
        self.recap.setObjectName("SleepRecap")
        self.recap.setWordWrap(True)
        self.recap.hide()
        self.since = QLabel(self)
        self.since.setObjectName("SleepSince")
        for label in (self.caption, self.summary, self.recap, self.since):
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            lay.addWidget(label)
        lay.addSpacing(6)
        self.resume_btn = QToolButton(self)
        self.resume_btn.setObjectName("SleepResume")
        self.resume_btn.setText("Click to resume conversation")
        self.resume_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.resume_btn.clicked.connect(self.resumeRequested)
        lay.addWidget(self.resume_btn, 0, Qt.AlignmentFlag.AlignHCenter)
        lay.addStretch(1)
        self.hide()

    def set_agent_text(self, summary: str, last_active: float,
                       recap: str = "") -> None:
        summary = " ".join(summary.split())
        if len(summary) > _SLEEP_SUMMARY_CHARS:
            summary = summary[:_SLEEP_SUMMARY_CHARS - 3].rstrip() + "..."
        self.summary.setText(summary or "No summary yet")
        recap = " ".join(recap.split())
        if len(recap) > _SLEEP_RECAP_CHARS:
            recap = recap[:_SLEEP_RECAP_CHARS - 3].rstrip() + "..."
        self.recap.setText(recap)
        self.recap.setVisible(bool(recap))
        when = ""
        if last_active > 0:
            at = datetime.datetime.fromtimestamp(last_active)
            fmt = ("%H:%M" if at.date() == datetime.date.today()
                   else "%b %d, %H:%M")
            when = f"Last active {at.strftime(fmt)}"
        self.since.setText(when)
        self.since.setVisible(bool(when))

    def resizeEvent(self, event) -> None:
        # A recap is a paragraph, and on a maximized card a line the card's
        # full width is too long to read. Side margins keep its lines near
        # 80 characters. A maximum width would not do: a word-wrapped label
        # that the layout does not stretch gets a height for the wrong
        # width and loses its last lines.
        side = max(0, (event.size().width() - 48 - _SLEEP_RECAP_WIDTH) // 2)
        self.recap.setContentsMargins(side, 0, side, 0)
        super().resizeEvent(event)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            event.accept()
            self.resumeRequested.emit()
            return
        super().mousePressEvent(event)


class TerminalCard(QFrame):
    closeRequested = Signal(str)     # agent id
    focusGained = Signal(object)     # self
    maximizeRequested = Signal(object)  # self (toggle solo view of this card)
    fileActivated = Signal(str)      # abs path Ctrl+clicked in the conversation
    scheduleRequested = Signal(str, str)  # agent id, text to prefill (may be "")
    # the lane chip's and the action tray's lane actions: agent id, "open" |
    # "refresh" (app/lanes.py) | "integrator" | "adopt" (Restart in own lane)
    # | "join" (Restart in another agent's lane)
    # | "ship" (the integrator's Ship finished lanes) | "auto_ship" (its
    # Auto-ship...) | "close_merged" (its Close merged agents)
    laneActionRequested = Signal(str, str)

    @perf_section("card")
    def __init__(self, agent: TerminalAgent, parent=None):
        super().__init__(parent)
        self.agent = agent
        self.is_pty = agent.is_pty
        self.setObjectName("TerminalCard")
        self.setProperty("focused", False)
        self.setMinimumSize(300, 180)

        # one parser per stream: a partial escape carried from a stdout
        # chunk must never be glued onto the next stderr chunk
        self._parsers: dict[str, AnsiSgrParser] = {}
        self._fmt_cache: dict = {}
        self._cr_pending = False
        self._renaming = False  # inline title-edit in progress
        # what the lane poller last saw in this agent's lane (lanes.LaneView),
        # or None before its first read. Transient view state.
        self._lane_view = None
        # MainWindow's view of this agent's lane roles, asked when the action
        # tray or a menu opens or the lane chip repaints: callable(agent) ->
        # dict with "integrator" and "auto_ship_on" (bool), "auto_ship_stage"
        # (where approved stages stand, for the chip), "role", "adopt",
        # "join", "ship", "auto_ship" and "close_merged" ((label, enabled,
        # tooltip) or absent).
        # Set by WorkspacePage; None when nothing provides it.
        self.integration_info = None
        self._task_full = ""    # untruncated current-task (the label elides it)
        self._pending_replay = ""  # restored screen, re-rendered once at size
        # is the boot veil up because a RESTORED SNAPSHOT has not been
        # projected at a real width yet? Distinct from the veil being up
        # because a child is booting, and it decides who is allowed to lower
        # it (see __init__, _on_status, _rerender_restored).
        self._boot_seed = False
        self._restored_hooked = False  # is _rerender_restored still armed?
        # did the user click Restart and the new child is not up yet? Holds
        # the veil over the old child's dying frame (see _on_restart_clicked)
        self._restarting = False
        # the boot veil already lifted for the child now running (a dialog it
        # drew before its prompt, a keystroke, the backstop). _on_status must
        # not raise it again: it runs on every activity change, and the
        # prompt is still not ready while that dialog waits, so a dialog the
        # veil had just uncovered went back under it 2 s later. Cleared once
        # the child leaves the live states, so the next one boots veiled.
        self._boot_lifted = False
        # a click or key woke this sleeping card while the child the sleep
        # stopped was still exiting (see _resume_from_sleep)
        self._wake_pending = False
        # prompt milestone uid -> absolute line IN THIS VIEW. Per-card because
        # a rebuilt view has a different `pushed` origin; keyed on uid because
        # id() is reused after a FIFO eviction (see PromptMark).
        self._mark_lines: dict[int, int] = {}
        # same shape/reasoning as _mark_lines, for reply-finished milestones
        # (see ReplyMark / TerminalView.reply_anchor_line).
        self._reply_mark_lines: dict[int, int] = {}
        # milestones located by matching the transcript against a scrollback we
        # did not watch being typed (a restored conversation); recomputed on
        # every projection, never persisted
        self._recovered: list[tuple[int, str]] = []
        # same, for the "User answered Claude's questions" rows: lines only,
        # found on screen rather than in the transcript (see _recover_marks)
        self._recovered_answers: list[int] = []
        # (uid, deadline) of an answer mark placed before its "User answered"
        # row printed; output starts _answer_timer, which moves it there
        # (see _mark_anchor)
        self._answer_wait: tuple[int, float] | None = None
        self._answer_timer = QTimer(self)
        self._answer_timer.setSingleShot(True)
        self._answer_timer.setInterval(_ANSWER_POLL_MS)
        self._answer_timer.timeout.connect(self._place_waiting_answer)
        # same, for reply-finished stamps: (absolute line, epoch)
        self._recovered_replies: list[tuple[int, float]] = []
        # typed-prompt texts for _recover_marks and finished-reply times for
        # _recover_reply_marks, cached per conversation under ONE key. The
        # read is O(transcript) and a live transcript's mtime changes
        # constantly, so transcripts' own mtime cache never hits for exactly
        # the agents that matter. See _recover_marks for why re-reading within
        # one conversation cannot find anything the card doesn't already know.
        self._recover_key: tuple = ()
        # a real wipe dropped this run's live marks: read the replies again,
        # keeping the ones the transcript's tail no longer holds
        self._recover_stale = False
        # the last reply read ran while a turn was open, so it may hold the
        # turn's narration as its newest reply: read them again after it
        self._replies_mid_turn = False
        # (live mark uid, fresh reads spent on it): a newest live mark with
        # no row on the card gets a bounded number of transcript reads
        self._fresh_reads: tuple = (None, 0)
        # True while this card clears its own screen only to project the SAME
        # conversation again (see _clear_for_projection)
        self._reprojecting = False
        # the newest finished reply _rescan_recovery is trying to stamp (its
        # transcript time), and the quiet spells left for it
        self._recover_target: float | None = None
        self._recover_tries = _RECOVER_RESCAN_TRIES
        self._recover_prompts: list[str] = []
        # when _recover_prompts was read: a live milestone typed before then
        # is in it (see _recover_marks)
        self._recover_prompts_ts = 0.0
        self._recover_replies: list[tuple[float, str]] = []
        # runs _rescan_recovery once the terminal has been quiet for
        # STAMP_CHECK_MS, whatever the agent's busy flag did
        self._stamp_timer = QTimer(self)
        self._stamp_timer.setSingleShot(True)
        self._stamp_timer.setInterval(STAMP_CHECK_MS)
        self._stamp_timer.timeout.connect(self._rescan_recovery)
        self._screen_stamp_timer = QTimer(self)
        self._screen_stamp_timer.setSingleShot(True)
        self._screen_stamp_timer.setInterval(SCREEN_STAMP_MS)
        self._screen_stamp_timer.timeout.connect(self._place_screen_stamps)
        # runs it again when an open turn's TURN_QUIET_S runs out, the one
        # turn ending that emits no turn_closed
        self._turn_wait_timer = QTimer(self)
        self._turn_wait_timer.setSingleShot(True)
        self._turn_wait_timer.timeout.connect(self._rescan_recovery)
        self.scroll_bar = None
        # the column count the scrollback was last projected at; a change means
        # every history line is wrapped for a screen that no longer exists
        self._proj_cols = None
        self._overlay_compact = False
        # single-shot backstop for the settled-size projection (see __init__)
        self._settle_timer = QTimer(self)
        self._settle_timer.setSingleShot(True)
        self._settle_timer.timeout.connect(self._rerender_restored)
        # single-shot backstop for the boot veil (see _begin_boot_veil)
        self._boot_timer = QTimer(self)
        self._boot_timer.setSingleShot(True)
        self._boot_timer.timeout.connect(self._dismiss_boot_veil)
        # the veil is up for a font change, not a boot (see begin_font_veil)
        self._font_veil = False
        self._font_quiet_timer = QTimer(self)
        self._font_quiet_timer.setSingleShot(True)
        self._font_quiet_timer.setInterval(FONT_VEIL_QUIET_MS)
        self._font_quiet_timer.timeout.connect(self._on_font_quiet)
        self._font_cap_timer = QTimer(self)
        self._font_cap_timer.setSingleShot(True)
        self._font_cap_timer.timeout.connect(self._end_font_veil)
        self._follow = True  # sticky auto-scroll (survives resizes/retiles)
        self._history: list[str] = []
        self._hist_idx = 0
        self._draft = ""
        self.terminal = None
        self.console = None
        self.input = None

        self._build_ui()
        self._wire()
        if self.is_pty:
            replay = self.agent.pty_replay()
            if replay:
                # Only a SCREENFUL here. This projection happens before the
                # tiling grid has sized the card, so it is thrown away and
                # redone at the settled width no matter what -- doing the full
                # cap twice is what made every launch and retile hitch. The
                # seed exists purely so the terminal is never briefly blank.
                self._replay_with_marks(replay, cap=REPLAY_SEED_CAP,
                                        recover=False)
                # A RESTORED screen (app/screen_snapshot.py) is fed here, in
                # the constructor, which is BEFORE the tiling grid hands the
                # card its real size — and pyte neither reflows on resize nor
                # keeps the lines it drops off the TOP when it shrinks, so the
                # newest part of the conversation is exactly what would
                # vanish. Re-render once at the settled size instead.
                # This is deliberately NOT gated on the agent being stopped.
                # The launch autostart starts agents SYNCHRONOUSLY right after
                # show(), while TerminalView debounces its resize by 120ms, so
                # "is running" is already true by the time the first real size
                # arrives — the gate that used to be here therefore skipped
                # precisely the cards that needed it, and every autostarted
                # agent came back showing a mangled 24-column fragment in the
                # top-left of a full-width terminal until its child finished
                # launching. `_rerender_restored` guards the live case the
                # only way that is actually true: the agent's own buffer.
                self._pending_replay = replay
                self.terminal.sizeChanged.connect(self._rerender_restored)
                self._restored_hooked = True
                # ...and a backstop, because sizeChanged is not guaranteed:
                # _apply_resize bails when rows/cols are unchanged, so a card
                # built at exactly its final size would keep the seed forever.
                self._settle_timer.start(REPLAY_SETTLE_MS)
        else:
            self._replay_log()
        self._on_status(agent.status)
        # ...and cover that seed, because the user WOULD otherwise see it.
        # main.py shows the window before autostart_active_workspace raises
        # any veil, so this projection is painted first -- and it can only
        # ever paint scrambled: REPLAY_SEED_CAP is a cut through the MIDDLE
        # of a classic-renderer frame (no banner, no known cursor row, column
        # jumps referring to rows that were never drawn) at a width the card
        # does not have yet. Measured on real captures: the same bytes render
        # as clean prose at their capture width and as overlapping fragments
        # at any other. Reported as "gibberish in the top left corner, then
        # the loader, then it looks normal". Deliberately AFTER _on_status,
        # whose not-running branch would dismiss what this raises.
        if self.is_pty and self.agent.has_pristine_seed():
            self._boot_seed = True
            self._begin_boot_veil()
        self._on_assignment(agent.assignment)
        self._on_task()
        self._on_tokens(agent.token_badge())
        self._on_model(agent.model_badge())

    # ----------------------------------------------------------------- ui ---

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        header = self.header = _CardHeader(self, self)
        header.setObjectName("CardHeader")
        header.setToolTip("Drag to reorder this agent")
        header.setFixedHeight(38)   # room for the larger 14px glyph buttons
        hl = QHBoxLayout(header)
        hl.setContentsMargins(8, 0, 3, 0)
        hl.setSpacing(7)

        self.glyph = QLabel("●", header)
        self.glyph.setObjectName("StatusGlyph")
        self.title = QLabel(self.agent.spec.name, header)
        self.title.setObjectName("CardTitle")
        self.title.setToolTip("Double-click to rename")
        self.title.setCursor(Qt.CursorShape.PointingHandCursor)
        # hidden inline editor swapped in on double-click (see start_rename);
        # mirrors the workspace-row rename UX in sidebar.py
        self.title_edit = QLineEdit(self.agent.spec.name, header)
        self.title_edit.setObjectName("CardTitleEdit")
        self.title_edit.hide()
        # What this agent RUNS: "PowerShell", "cmd", "python foo.py". Set once
        # by build_spec from the kind and never mutated (the task-to-role
        # heuristic that used to rewrite it, and rename the agent with it, is
        # gone). It is hidden on an AI agent, where it only ever said the
        # provider name ("Claude Code") that #CardModel says better and more
        # precisely one widget to its right -- and where the 128px it cost
        # (121px of text in the chrome serif at 11px, plus the 7px layout gap,
        # MEASURED) came straight out of the summary, which is the thing that
        # tells two agents apart on a split screen.
        self.role = QLabel(self._kind_label(), header)
        self.role.setObjectName("CardRole")
        self.role.setVisible(bool(self.role.text()))
        # what the agent is RUNNING ON right now. The user can change both from
        # inside the terminal (/model, /effort), so this follows the live
        # conversation rather than the launch flags; hidden when unknown, which
        # is every non-AI shell.
        self.model_label = _FitLabel(header)
        self.model_label.setObjectName("CardModel")
        # WHOSE agent this is, as a QSS property: the chip is inked in the
        # vendor's own colour (ui_theme.PROVIDER_INK) rather than the skin's,
        # so Claude reads terracotta and Gemini blue under every theme and two
        # providers side by side are tellable apart without reading the model
        # name. The kind never changes for an agent, so this is set once here
        # and never repolished. A kind with no ink keeps the gold-dim default.
        self.model_label.setProperty("provider", AI_KINDS.get(self.agent.spec.kind, ""))
        self.model_label.hide()
        # "the usage limit stopped this agent" marker. Visible for as long as
        # the cut-off is latched, so an interrupted agent is identifiable at a
        # glance instead of by reading its terminal — and so an auto-continue
        # that is about to happen is visible BEFORE it happens. Transient, like
        # the latch behind it.
        self.limit_mark = QLabel("⏳", header)   # hourglass
        self.limit_mark.setObjectName("CardLimitMark")
        self.limit_mark.hide()
        # "this agent's child runs outside its Windows Job Object": an AI
        # Hive crash would leave its processes running, and the gear can't
        # count them (TerminalAgent.is_job_degraded). The card notice for a
        # pty card, whose screen belongs to the child.
        self.job_mark = QLabel("!", header)
        self.job_mark.setObjectName("CardJobMark")
        self.job_mark.hide()
        # "idle, but a background command it started is still running" — same
        # transient-marker treatment as limit_mark above, but clickable: a
        # QToolButton (not a QLabel) so a click hard-kills whatever is still
        # running (see TerminalAgent.kill_bg_shell_extras) without also
        # triggering anything the marker sits inside.
        self.bg_mark = QToolButton(header)
        self.bg_mark.setObjectName("CardBgShell")
        self.bg_mark.setText("⚙")
        self.bg_mark.setCursor(Qt.CursorShape.PointingHandCursor)
        self.bg_mark.hide()
        # "a message is queued to be typed in at N" — the countdown for a
        # deferred submit (Ctrl+Shift+Enter). Visible for as long as something
        # is held, so a scheduled send is never a surprise: the user can see it
        # coming and click to change or cancel it. Ticked by MainWindow, which
        # updates the LABEL only and never the model.
        self.sched_mark = QToolButton(header)
        self.sched_mark.setObjectName("CardSchedule")
        self.sched_mark.setCursor(Qt.CursorShape.PointingHandCursor)
        self.sched_mark.hide()
        # "this agent works in its own git worktree" (agent lanes): branch
        # icon, commits ahead, uncommitted files. Neutral when the lane is
        # quiet, amber when another lane or the base changed one of its files,
        # red when a real merge of the two would conflict. Clickable for the
        # lane's actions; hidden for an agent without a lane.
        self.lane_mark = LaneChip(header)
        self.lane_mark.setObjectName("CardLane")
        self.lane_mark.setCursor(Qt.CursorShape.PointingHandCursor)
        self.lane_mark.setProperty("lane", "clean")
        self.lane_mark.hide()
        # "this agent is the workspace's Planner" (widgets/planning.py).
        # Clickable for its drafts and Collaborators
        self.planner_mark = LaneChip(header)
        self.planner_mark.setObjectName("CardPlannerMark")
        self.planner_mark.setCursor(Qt.CursorShape.PointingHandCursor)
        self.planner_mark.setProperty("lane", "clean")
        self.planner_mark.set_icon_name("plans")
        self.planner_mark.setText("planner")
        self.planner_mark.hide()
        # one-line summary of what this agent is working on (its current task),
        # so several agents in a workspace are tellable apart at a glance
        # without reading each terminal. It takes every pixel the fixed chrome
        # beside it leaves and elides only what genuinely doesn't fit; the full
        # text is always on hover.
        self.task_summary = _TaskSummaryLabel(header)
        self.task_summary.setObjectName("CardTaskSummary")
        # compact context-window usage (e.g. "20% of 1M"), right after the
        # summary snippet — hidden until the transcript reports usage (Claude
        # only). Fixed content, so no stretch: the summary keeps the slack.
        self.token_label = _FitLabel(header)
        self.token_label.setObjectName("CardTokens")
        self.token_label.hide()
        # is that conversation still in Claude's prompt cache (Claude only)
        self.cache_mark = CacheMark(self.agent.cache_tip, header)
        hl.addWidget(self.glyph)
        hl.addWidget(self.title)
        hl.addWidget(self.title_edit)
        hl.addWidget(self.role)
        hl.addWidget(self.model_label)
        hl.addSpacing(6)
        hl.addWidget(self.limit_mark)
        hl.addWidget(self.job_mark)
        hl.addWidget(self.bg_mark)
        hl.addWidget(self.sched_mark)
        hl.addWidget(self.planner_mark)
        hl.addWidget(self.lane_mark)
        hl.addWidget(self.task_summary, 1)  # takes the middle space, elides

        def tool(text, obj_name, tip, owner=None):
            b = QToolButton(owner or header)
            b.setText(text)
            b.setObjectName(obj_name)
            b.setToolTip(tip)
            # the icon font's glyphs are private-use code points, which a
            # screen reader can't name
            b.setAccessibleName(tip.split("\n")[0])
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            return b

        # Every card action is hover-revealed behind the "⋯" strip (see
        # _HeaderTools): the terminal itself is how this app is driven (any
        # keystroke wakes a stopped card), so their idle width belongs to the
        # summary. Glyphs only, so every one gets a tooltip naming it.
        # _refresh_actions sets their enablement each time the tray opens.
        self.header_tools = _HeaderTools(header)
        self.header_tools.before_open = self._refresh_actions
        # Stop only on a line-console card: a terminal card's Ctrl+C stops
        # its child, and a stopped card only waits for the next keystroke to
        # start again. A line console has no per-command Ctrl+C, so its Stop
        # (graceful, stdin EOF) is the only way to end a child but Restart.
        self.btn_stop = (None if self.is_pty else
                         tool(_tray_icon("CardStop"), "CardStop",
                              "Stop (graceful, stdin EOF)",
                              self.header_tools))
        # Restart is "close this card, open a new agent like it": see
        # TerminalAgent.restart for what it resets. It also starts a stopped
        # agent, and so does any keystroke in the terminal, so there is no
        # separate Start button.
        self.btn_restart = tool(_tray_icon("CardRestart"), "CardRestart",
                                "Restart (replace with a fresh agent)",
                                self.header_tools)
        # lane scopes: an existing agent moves into its own worktree. Label
        # and tooltip come from integration_info each time the tray opens.
        self.btn_adopt = tool(_tray_icon("CardAdopt"), "CardAdopt",
                              "Restart in own lane",
                              self.header_tools)
        # ...or into a lane another agent already works in, shared
        self.btn_join = tool(_tray_icon("CardJoinLane"), "CardJoinLane",
                             "Restart in another agent's lane",
                             self.header_tools)
        # agent lanes Phase 3: one integrator per workspace
        self.btn_integrator = tool(_tray_icon("CardIntegrator"),
                                   "CardIntegrator",
                                   "Make integrator", self.header_tools)
        # ...and one Planner, laned or not
        self.btn_planner = tool(_tray_icon("CardPlanner"), "CardPlanner",
                                "Make planner", self.header_tools)
        # a laned card's own reviewers (app/reviewers.py), or on the Planner
        # the Collaborators that check its plans (_judges); label and tooltip
        # come from integration_info each time the tray opens
        self.btn_reviewers = tool(_tray_icon("CardReviewers"),
                                  "CardReviewers",
                                  "Reviewers", self.header_tools)
        # the discoverable half of Ctrl+Shift+Enter (which needs the terminal
        # focused and something typed); this opens the same dialog empty
        self.btn_sched = tool(_tray_icon("CardScheduleSend"),
                              "CardScheduleSend",
                              "Send a message later, or when other lanes are ready",
                              self.header_tools)
        # hands this session to the provider's own app or website
        # (providers.REMOTE_CONTROL_COMMANDS); offered only where the CLI
        # has a per-session command, its tooltip set as the tray opens
        self.btn_remote = tool(_tray_icon("CardRemoteControl"),
                               "CardRemoteControl", "Remote control",
                               self.header_tools)
        self.btn_font_dec = tool("A−", "CardFontDec", "Smaller font (Ctrl+-)",
                                 self.header_tools)
        self.btn_font_inc = tool("A+", "CardFontInc", "Larger font (Ctrl+=)",
                                 self.header_tools)
        # solo/restore this card in the workspace grid — a pure view toggle;
        # never touches sibling processes (see WorkspacePage.toggle_solo)
        self.btn_max = _MaximizeButton(self.header_tools)
        self.btn_max.setObjectName("CardMaximize")
        self.btn_max.setToolTip("Maximize (focus this agent)")
        self.btn_max.setAccessibleName("Maximize")
        self.btn_max.setCursor(Qt.CursorShape.PointingHandCursor)
        for _b in (self.btn_stop, self.btn_restart, self.btn_adopt,
                   self.btn_join, self.btn_planner, self.btn_integrator,
                   self.btn_reviewers, self.btn_sched, self.btn_remote,
                   self.btn_font_dec, self.btn_font_inc,
                   self.btn_max):
            if _b is not None:
                self.header_tools.add(_b)
        self.header_tools.withhold(self.btn_adopt, True)
        self.header_tools.withhold(self.btn_join, True)
        self.header_tools.withhold(self.btn_planner, True)
        self.header_tools.withhold(self.btn_integrator, True)
        self.header_tools.withhold(self.btn_reviewers, True)
        self.header_tools.withhold(self.btn_sched, not self.is_pty)
        self.header_tools.withhold(self.btn_remote,
                                   not self.agent.remote_control_command())
        hl.addWidget(self.header_tools)
        # the usage chip sits between the collapsed tools and the close button,
        # so the strip that reveals them is the space to the chip's LEFT. The
        # two share a tight sub-row so the chip hugs the (square) close button
        # rather than sitting a full header gap from it.
        tail = self._header_tail = QWidget(header)
        tl = QHBoxLayout(tail)
        tl.setContentsMargins(0, 0, 0, 0)
        tl.setSpacing(2)
        self.btn_close = tool("✕", "CardClose", "Close terminal")
        self.btn_close.setFixedSize(24, 24)
        tl.addWidget(self.token_label)
        tl.addWidget(self.cache_mark)
        tl.addWidget(self.btn_close)
        hl.addWidget(tail)

        root.addWidget(header)
        if self.is_pty:
            from .terminal_view import TerminalView
            self.terminal = TerminalView(
                rows=self.agent.worker.rows, cols=self.agent.worker.cols,
                parent=self, font_px=self.agent.spec.font_px,
                claude_repaints=self.agent.spec.provider == "claude",
                prompt_box=self.agent.spec.kind in AI_KINDS,
                codex_wraps=self.agent.spec.provider == "openai")
            root.addWidget(self.terminal, 1)
            # Overlay children of the terminal, created in z-order (each new
            # one sits above the last): the scrollbar is chrome the veil and
            # the wake banner are both entitled to cover.
            from .terminal_scrollbar import TerminalScrollBar
            self.scroll_bar = TerminalScrollBar(self.terminal, self.terminal)
            # Ctrl+F's Chrome-style find box, hidden until asked for
            from .terminal_find import FindBar
            self.find_bar = FindBar(self.terminal, self.terminal)
            # a stopped terminal must NEVER read as a dead black screen: a
            # visible banner says so, and any keystroke starts the session.
            # It takes TWO shapes, because the banner is only the whole story
            # when there is nothing else to look at. A card restored with its
            # previous conversation on screen (see app/screen_snapshot.py) gets
            # a slim footer instead: covering that conversation with a centred
            # box is what made a reopened hive read as a wall of dead
            # terminals, which is the thing this was supposed to prevent.
            self.overlay = QLabel(self.terminal)
            self.overlay.setAlignment(Qt.AlignmentFlag.AlignCenter)
            # a start hold's reason names a folder: it wraps, never clips
            self.overlay.setWordWrap(True)
            self._overlay_compact = False
            self._overlay_held = False
            self.overlay.hide()
            # ...and a LAUNCHING terminal shows a quiet loader rather than the
            # child's half-drawn boot frame, which at app launch is drawn at
            # the pre-layout width and cannot reflow (see BootVeil).
            self.boot = BootVeil(self.terminal)
            # ...and an agent asleep to free memory shows its summary on
            # black, over everything else (see SleepScreen)
            self.sleep_screen = SleepScreen(self.terminal)
        else:
            self.console = QPlainTextEdit(self)
            self.console.setObjectName("Console")
            self.console.setReadOnly(True)
            self.console.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
            self.console.document().setMaximumBlockCount(5000)
            self.console.setVerticalScrollBarPolicy(
                Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            self.input = QLineEdit(self)
            self.input.setObjectName("CardInput")
            self.input.setPlaceholderText("type a command and press Enter…")
            self.input.setClearButtonEnabled(False)
            root.addWidget(self.console, 1)
            root.addWidget(self.input)
            if self.agent.spec.font_px:  # per-agent override of the QSS default
                self._apply_font(self.agent.spec.font_px)

    def _wire(self) -> None:
        self.agent.status_changed.connect(self._on_status)
        self.agent.activity_changed.connect(self._on_activity)
        self.agent.assignment_changed.connect(self._on_assignment)
        self.agent.name_changed.connect(self._on_name)
        self.agent.task_changed.connect(self._on_task)
        self.agent.summary_changed.connect(self._on_task)  # incl. live AI title
        self.agent.tokens_changed.connect(self._on_tokens)
        self.agent.cache_changed.connect(self._refresh_cache_mark)
        self.agent.model_changed.connect(self._on_model)
        self.agent.limit_blocked_changed.connect(self._on_limit_blocked)
        self._on_limit_blocked(self.agent.is_limit_blocked())
        self.agent.bg_shell_changed.connect(self._on_bg_shell)
        self._on_bg_shell(self.agent.is_bg_shell_busy())
        self.agent.job_degraded_changed.connect(self._on_job_degraded)
        self._on_job_degraded(self.agent.is_job_degraded())
        self.bg_mark.clicked.connect(self._show_bg_shell_menu)
        self.agent.scheduled_changed.connect(self.refresh_schedule)
        self.agent.event_status_changed.connect(self.refresh_schedule)
        self.sched_mark.clicked.connect(
            lambda: self.scheduleRequested.emit(self.agent.id, ""))
        self.refresh_schedule()
        self.lane_mark.clicked.connect(self._show_lane_menu)
        self.planner_mark.clicked.connect(self._show_planner_menu)
        self.refresh_lane()
        self.title.installEventFilter(self)        # double-click to rename
        self.title_edit.installEventFilter(self)   # Esc cancels, focus-out commits
        self.title_edit.returnPressed.connect(self._commit_rename)
        if self.btn_stop is not None:
            self.btn_stop.clicked.connect(self.agent.stop)
        self.btn_restart.clicked.connect(self._on_restart_clicked)
        self.btn_adopt.clicked.connect(
            lambda: self.laneActionRequested.emit(self.agent.id, "adopt"))
        self.btn_join.clicked.connect(
            lambda: self.laneActionRequested.emit(self.agent.id, "join"))
        self.btn_integrator.clicked.connect(
            lambda: self.laneActionRequested.emit(self.agent.id, "integrator"))
        self.btn_planner.clicked.connect(
            lambda: self.laneActionRequested.emit(self.agent.id, "planner"))
        self.btn_reviewers.clicked.connect(
            lambda: self.laneActionRequested.emit(self.agent.id,
                                                  self._judges()))
        self.btn_sched.clicked.connect(
            lambda: self.scheduleRequested.emit(self.agent.id, ""))
        self.btn_remote.clicked.connect(self._on_remote_control_clicked)
        self.btn_max.clicked.connect(lambda: self.maximizeRequested.emit(self))
        self.btn_close.clicked.connect(self._on_close_clicked)
        self.btn_font_dec.clicked.connect(lambda: self._font_delta(-1))
        self.btn_font_inc.clicked.connect(lambda: self._font_delta(+1))

        if self.is_pty:
            self.agent.pty_output.connect(self._on_pty_output)
            self.agent.prompt_ready_changed.connect(self._on_prompt_ready)
            self.agent.dialog_before_prompt.connect(self._end_boot_veil)
            self.agent.start_coming_changed.connect(self._on_start_coming)
            self.agent.cli_wait_changed.connect(self._on_cli_wait)
            self.agent.start_hold_changed.connect(self._refresh_overlay)
            self.agent.asleep_changed.connect(self._on_asleep)
            self.agent.summary_changed.connect(self._refresh_sleep_screen)
            self.sleep_screen.resumeRequested.connect(self._resume_from_sleep)
            self.terminal.keyInput.connect(self._on_key_input)
            self.terminal.sizeChanged.connect(self.agent.resize)
            self.terminal.sizeChanged.connect(self._reproject_on_size)
            self.terminal.sizeChanged.connect(self._on_font_resized)
            # relative paths in the output resolve against the agent's cwd, and
            # Ctrl+clicking a file bubbles up so the app can reveal it
            self.terminal.set_base_dir(getattr(self.agent.spec, "cwd", "") or "")
            self.terminal.fileActivated.connect(self.fileActivated)
            # a click must never drive the child's caret while an interactive
            # menu (AskUserQuestion/ExitPlanMode/permission prompt) is open --
            # see TerminalView._reposition_cursor for why. is_waiting() is the
            # same authoritative signal _on_prompt_submitted already trusts.
            self.terminal.set_waiting_probe(self.agent.is_waiting)
            self.terminal.set_repaint_probe(self.agent.repaint_in_flight)
            # Ctrl+Shift+Enter in the terminal: "send this, but later". The view
            # hands up what is currently typed; the window turns it into the
            # countdown dialog and, only on confirm, clears the input box.
            self.terminal.scheduleRequested.connect(
                lambda text: self.scheduleRequested.emit(self.agent.id, text))
            # scrollbar + prompt milestones. All four are transient view wiring:
            # nothing here may reach a save (see prompt_marks_changed).
            self.terminal.viewChanged.connect(self.scroll_bar.refresh)
            self.terminal.promptSubmitted.connect(self._on_prompt_submitted)
            self.terminal.historyCleared.connect(self._on_history_cleared)
            self.terminal.reflowStarted.connect(self._on_reflow_started)
            self.terminal.reflowEnded.connect(self._on_reflow_ended)
            # self-heal: the classic renderer stranded the input box above a
            # dead gap (see TerminalView._check_input_gap) -- silently ask
            # Claude to redraw. request_repaint() is already a no-op when the
            # agent isn't a running pty, so no extra guard is needed here.
            self.terminal.staleLayoutDetected.connect(self.agent.request_repaint)
            self.terminal.duplicateRowsSeen.connect(self._on_duplicate_rows)
            self.agent.prompt_marks_changed.connect(
                self._on_prompt_marks_changed)
            self.agent.reply_marks_changed.connect(self._on_reply_mark_added)
            self.agent.conversation_replaced.connect(
                self.terminal.clear_history)
            self.agent.screen_reset.connect(self._on_screen_reset)
            self.agent.turn_closed.connect(self._on_turn_closed)
            self.scroll_bar.markActivated.connect(self.terminal.scroll_to_abs)
            self.terminal.findRequested.connect(self._open_find)
            self.terminal.findChanged.connect(
                lambda *_: self.scroll_bar.update())     # the find ticks
            self.terminal.installEventFilter(self)
            # typing in the find box selects this card, as the terminal does
            self.find_bar.edit.installEventFilter(self)
            return

        self.agent.output_segment.connect(self._on_segment)
        self.agent.cleared.connect(self._on_cleared)
        self.input.returnPressed.connect(self._submit)
        self.console.installEventFilter(self)
        self.input.installEventFilter(self)
        sb = self.console.verticalScrollBar()
        sb.valueChanged.connect(self._on_scroll_value)
        sb.rangeChanged.connect(self._on_scroll_range)

    def _refresh_actions(self) -> None:
        """Set the action tray's buttons from the agent's state right now.
        Runs as the tray opens, and on a status change while it is open, so
        a button the user can see is never enabled for an action its agent
        can't take."""
        if self.btn_stop is not None:
            self.btn_stop.setEnabled(self.agent.status in (
                AgentStatus.STARTING, AgentStatus.RUNNING))
        info = self._integration()
        for btn, key in ((self.btn_adopt, "adopt"), (self.btn_join, "join"),
                         (self.btn_planner, "planner"),
                         (self.btn_integrator, "role"),
                         (self.btn_reviewers, self._judges())):
            offer = info.get(key)
            self.header_tools.withhold(btn, not offer)
            if offer:
                label, enabled, tip = offer
                btn.setEnabled(bool(enabled))
                btn.setToolTip(f"{label}\n\n{tip}" if tip else label)
        command = self.agent.remote_control_command()
        if command:
            why = self._remote_control_blocker()
            where = providers.REMOTE_CONTROL_WHERE.get(
                self.agent.spec.provider, "another device")
            tip = (f"Remote control: continue this agent from {where}"
                   f"\nTypes {command} into the agent")
            self.btn_remote.setEnabled(not why)
            self.btn_remote.setToolTip(f"{tip}\n\n{why}" if why else tip)

    def _remote_control_blocker(self) -> str:
        """Why the remote-control command can't be typed right now, or ""."""
        agent = self.agent
        if not agent.is_running() or agent.is_asleep():
            return "Start the agent first (type in its terminal)."
        if not agent.prompt_ready():
            return "Wait for the agent's prompt to appear."
        if agent.submit_in_flight() or agent.typed_text_left():
            return "A message is still being sent."
        # Claude's box must be recognizably on screen and empty: a
        # permission dialog or menu would take the Enter as its answer.
        # Other CLIs' boxes aren't recognized, so only a draft counts there.
        if agent.spec.provider == "claude":
            if not self.terminal.prompt_box_free():
                return ("Answer the agent's question, or send or clear the "
                        "text in its input box, first.")
        elif self.terminal.input_box_has_text():
            # typed after a draft, the command would join it as one message
            return "Send or clear the text in the input box first."
        return ""

    def _on_remote_control_clicked(self) -> None:
        why = self._remote_control_blocker()
        if not why and not self.agent.start_remote_control():
            why = "The agent did not take the command. Try again."
        if why:
            QToolTip.showText(self.btn_remote.mapToGlobal(
                self.btn_remote.rect().bottomLeft()), why, self.btn_remote)
        # The keyboard is NOT moved to the terminal: a key typed before the
        # command's Enter goes out would be submitted as part of it. The CLI
        # shows its link or QR code in the card either way.

    def _begin_reorder_drag(self) -> None:
        """Start a drag the WorkspacePage turns into a card reorder. Carries the
        agent id and a translucent snapshot of the card as the drag pixmap."""
        drag = QDrag(self)
        mime = QMimeData()
        mime.setData(CARD_REORDER_MIME, self.agent.id.encode("utf-8"))
        drag.setMimeData(mime)
        pm = self.grab()
        if not pm.isNull():
            pm = pm.scaledToWidth(min(pm.width(), 280),
                                  Qt.TransformationMode.SmoothTransformation)
            ghost = QPixmap(pm.size())
            ghost.fill(Qt.GlobalColor.transparent)
            p = QPainter(ghost)
            p.setOpacity(0.72)
            p.drawPixmap(0, 0, pm)
            p.end()
            drag.setPixmap(ghost)
            drag.setHotSpot(QPoint(pm.width() // 2, 16))
        drag.exec(Qt.DropAction.MoveAction)

    def detach(self) -> None:
        """Unhook from the agent before the card widget is deleted."""
        pairs = [(self.agent.status_changed, self._on_status),
                 (self.agent.activity_changed, self._on_activity),
                 (self.agent.assignment_changed, self._on_assignment),
                 (self.agent.name_changed, self._on_name),
                 (self.agent.task_changed, self._on_task),
                 (self.agent.summary_changed, self._on_task),
                 (self.agent.tokens_changed, self._on_tokens),
                 (self.agent.cache_changed, self._refresh_cache_mark),
                 (self.agent.model_changed, self._on_model),
                 (self.agent.limit_blocked_changed, self._on_limit_blocked),
                 (self.agent.bg_shell_changed, self._on_bg_shell),
                 (self.agent.job_degraded_changed, self._on_job_degraded),
                 (self.agent.scheduled_changed, self.refresh_schedule),
                 (self.agent.event_status_changed, self.refresh_schedule)]
        if self.is_pty:
            pairs.append((self.agent.pty_output, self._on_pty_output))
            pairs.append((self.agent.prompt_ready_changed,
                          self._on_prompt_ready))
            pairs.append((self.agent.dialog_before_prompt,
                          self._end_boot_veil))
            pairs.append((self.agent.start_coming_changed,
                          self._on_start_coming))
            pairs.append((self.agent.cli_wait_changed, self._on_cli_wait))
            pairs.append((self.agent.start_hold_changed,
                          self._refresh_overlay))
            pairs.append((self.agent.asleep_changed, self._on_asleep))
            pairs.append((self.agent.summary_changed,
                          self._refresh_sleep_screen))
            pairs.append((self.agent.screen_reset, self._on_screen_reset))
            pairs.append((self.agent.turn_closed, self._on_turn_closed))
            self._stamp_timer.stop()
            self._screen_stamp_timer.stop()
            self._turn_wait_timer.stop()
            # a card on its way out must not leave a throbber animating
            self._dismiss_boot_veil()
        else:
            pairs.append((self.agent.output_segment, self._on_segment))
            pairs.append((self.agent.cleared, self._on_cleared))
        for sig, slot in pairs:
            try:
                sig.disconnect(slot)
            except (RuntimeError, TypeError):
                pass

    def _on_pty_output(self, text: str) -> None:
        self.terminal.feed(text)
        if self._font_veil:
            self._font_quiet_timer.start()   # still redrawing
        if self._answer_wait is not None and not self._answer_timer.isActive():
            self._answer_timer.start()
        if self.agent.spec.provider in _RECOVERABLE:
            self._stamp_timer.start()   # restarted by every chunk
        if (self._stamps_on_screen()
                and not self._screen_stamp_timer.isActive()):
            self._screen_stamp_timer.start()

    def _on_turn_closed(self) -> None:
        """The turn's end came in after its output went quiet (Claude's Stop
        hook is polled, the others wait REPLY_QUIET_MS), so nothing else
        would run the stamp check for it."""
        if self.agent.spec.provider in _RECOVERABLE:
            self._stamp_timer.start()

    def _on_screen_reset(self) -> None:
        """A Restart's new child is starting: blank the view and its modes
        (alt screen, bracketed paste, mouse) the way a fresh terminal would.
        A restored screen still waiting for its settled-size projection goes
        with it, timer and resize hook included, or that projection would
        replay over the new child's boot."""
        self.drop_restored_screen()
        self.terminal.reset()
        self._proj_cols = self.terminal.screen.columns

    def _on_key_input(self, seq: str) -> None:
        """Keystrokes reach the process — and a stopped terminal is never a
        dead end: the first keypress starts (or resumes) the session."""
        if seq in FOCUS_REPORTS:
            # The view sends these when focus enters or leaves it, and its
            # ?1004 mode outlives a child that slept or exited. Clicking
            # another card is not a key: it reaches a running child, but
            # never wakes, starts or unveils one, or Free up RAM's sleeping
            # card woke and pulled focus back the moment you left it.
            if self.agent.is_running() and not self.agent.is_asleep():
                self.agent.write(seq)
            return
        if self.agent.is_asleep():
            # a sleeping card wakes like a click on its screen, even while
            # the child the sleep stopped is still exiting: that child must
            # not get the key
            self._resume_from_sleep()
        elif self.agent.is_running():
            # typing into a still-booting child means the user wants the
            # terminal, not the loader: the veil gets out of the way at once
            self._dismiss_boot_veil()
            self.agent.write(seq)
        elif self.agent.awaiting_cli():
            self.agent.skip_cli_wait()
        else:
            self.agent.start()  # the waking keystroke is deliberately eaten

    def _on_asleep(self, _asleep: bool) -> None:
        """The agent was put to sleep or woken: the glyph, the stopped
        banner and the sleep screen all follow from the status pass."""
        self._on_status(self.agent.status)

    def _refresh_sleep_screen(self, *_args) -> None:
        if not self.is_pty:
            return
        screen = self.sleep_screen
        if not self.agent.is_asleep():
            screen.hide()
            return
        screen.set_agent_text(self.agent.summary() or self.agent.spec.name,
                              self.agent.last_active_at(),
                              self.agent.recap())
        screen.setGeometry(self.terminal.rect())
        screen.show()
        screen.raise_()

    def has_draft(self) -> bool:
        """Text typed into the terminal's input box and not sent yet."""
        return self.is_pty and self.terminal.has_draft()

    def empty_input_then(self, done, failed) -> bool:
        """Empty the terminal's input box, then call `done()`, or
        `failed(why)` when it can't be emptied
        (TerminalView.empty_input_then). Its keys go out only while the
        child runs awake, since a key on a stopped or sleeping card starts
        or wakes it. A task or nudge AI Hive types into the box meanwhile
        (a scheduled message coming due) ends it with `why` "sent": the
        next round would Backspace that text, and a box read empty before
        Claude drew it would get the request typed after it. A line-mode
        card keeps no box of the child's: `done()` at once."""
        if not self.is_pty:
            done()
            return True
        agent = self.agent
        typed = agent.typed_tasks()

        def ready():
            return (agent.is_running() and not agent.is_asleep()
                    and agent.typed_tasks() == typed)

        def emptied():
            if agent.typed_tasks() == typed:
                done()
            else:
                failed("sent")

        def why(cause):
            failed(cause or ("sent" if agent.typed_tasks() != typed else ""))
        return self.terminal.empty_input_then(emptied, why, ready)

    def is_emptying_input(self) -> bool:
        return self.is_pty and self.terminal.is_emptying()

    def input_box_has_text(self) -> bool:
        """empty_input_then would erase something."""
        return self.is_pty and self.terminal.input_box_has_text()

    def prompt_box_free(self) -> bool:
        """Claude's input box is drawn and empty (TerminalView.prompt_box_free)."""
        return self.is_pty and self.terminal.prompt_box_free()

    def codex_box_empty(self) -> bool:
        """Codex's input box is drawn and empty."""
        return self.is_pty and self.terminal.codex_box_empty()

    def input_box_shows(self, text: str) -> bool:
        """`text` is painted in the input box (TerminalView's)."""
        return self.is_pty and self.terminal.input_box_shows(text)

    def _resume_from_sleep(self) -> None:
        """A click on the sleep screen, or a key on a sleeping card. The
        child the sleep stopped may still be exiting (PtyWorker.stop's
        grace), and a start then would be refused, so the wake waits for
        the exit (`_on_status`)."""
        self.terminal.setFocus()
        if self.agent.is_running():
            self._wake_pending = True
        else:
            self.agent.start()

    def _on_assignment(self, state) -> None:
        # The lifecycle state is no longer painted as a header badge: what an
        # agent is doing is plain from its terminal, and the badge cost the
        # summary its width. The state itself still drives the model (and the
        # sidebar), so nothing is lost from the record.
        self.btn_close.setToolTip(
            "Close terminal (agents never close on their own, you decide)")

    def _kind_label(self) -> str:
        """The header's kind sublabel, or "" when it would say nothing new.

        An AI agent gets "": spec.role holds the provider display name there,
        which is redundant beside the live model chip. Everything else keeps
        its descriptor, since a shell has no model chip to read instead.
        """
        if self.agent.spec.kind in AI_KINDS:
            return ""
        return (self.agent.spec.role or "").replace(" (Antigravity CLI)", "")

    def _on_name(self, name: str) -> None:
        self.title.setText(name)

    def _on_task(self, *_ignore) -> None:
        # show the agent's summary — the CLI's live conversation title, else
        # its assigned task. The label collapses it to one line, fits it to
        # whatever width the header leaves and keeps the full text on hover.
        # It stays IN the layout even when empty (it carries the header's
        # stretch): hidden, the stretch vanishes and the status glyph absorbs
        # the slack, shoving the agent name to the middle.
        text = self.agent.summary() if hasattr(self.agent, "summary") \
            else (self.agent.current_task or "")
        self.task_summary.set_full_text(text or "")
        self._task_full = self.task_summary.full_text()

    def _on_limit_blocked(self, blocked: bool) -> None:
        """Show/hide the 'the usage limit stopped this agent' marker. The
        tooltip is rebuilt each time because the agent's state moves under it
        (a reset time arrives from the account reading; retries accumulate)."""
        self.limit_mark.setVisible(bool(blocked))
        if blocked:
            self.limit_mark.setToolTip(self.agent.limit_summary())

    def _on_bg_shell(self, active: bool) -> None:
        """Show/hide the 'idle, but a background command it started is still
        running' marker."""
        self.bg_mark.setVisible(bool(active))
        if active:
            self.bg_mark.setToolTip(
                "Idle, but a background command it started is still "
                "running. Click to choose what to stop")

    def _on_job_degraded(self, degraded: bool) -> None:
        """Show/hide the 'outside its Job Object' warning mark."""
        self.job_mark.setVisible(bool(degraded))
        if degraded:
            self.job_mark.setToolTip(
                "Windows would not put this agent in a job object. "
                "Processes it started may keep running after it stops or "
                "if AI Hive crashes, and background processes are not "
                "counted, so check for leftovers by hand. Restart the "
                "agent to try again")

    def _show_bg_shell_menu(self) -> None:
        """List each process behind the gear badge so the user can kill one
        at a time instead of an all-or-nothing click -- an accidental click
        near the badge must not risk killing something an agent is actually
        waiting on."""
        pids = self.agent.bg_shell_extra_pids()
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

    def refresh_schedule(self) -> None:
        """Repaint the deferred-message chip: the countdown to the soonest one,
        or a warning that one was missed.

        Called both on `scheduled_changed` (the queue changed) and once a second
        from MainWindow's tick while anything is pending. It touches nothing but
        this label, which is what keeps a per-second countdown off the session
        file - see the `scheduled_changed` wiring in WorkspaceManager.
        """
        msg = self.agent.next_scheduled()
        missed = self.agent.missed_scheduled()
        waits = self.agent.event_waits()
        stuck = [w for w in waits if w.level == event_wait.ATTENTION]
        if waits and (stuck or (msg is None and not missed)):
            # messages waiting for lanes: one that needs the user comes
            # before any countdown
            wait = (stuck or waits)[0]
            line = wait.status or wait.waiting_line()
            others = len(waits) + len(self.agent.scheduled_messages()) - 1
            self.sched_mark.setText(
                f"⏱ {line if len(line) <= 44 else line[:43] + '…'}")
            self.sched_mark.setToolTip(
                f"{line}\n{_snippet(wait.text)}"
                + (f"\n(+{others} more)" if others else "")
                + "\n\nClick to edit, cancel or send now")
            self._set_sched_missed(bool(stuck))
        elif msg is not None and msg.saved:
            self.sched_mark.setText("⏱ sending prompt" if not msg.held
                                    else "⏱ prompt waiting")
            self.sched_mark.setToolTip(
                f"Saved prompt “{msg.saved}”"
                + (f" waits, because {msg.held}" if msg.held else "")
                + f":\n{_snippet(msg.text)}\n\nClick to change or cancel")
            self._set_sched_missed(False)
        elif msg is not None:
            count = len(self.agent.pending_scheduled())
            self.sched_mark.setText(
                f"⏱ {scheduled_send.format_countdown(msg.seconds_left())}")
            more = f" (+{count - 1} more)" if count > 1 else ""
            self.sched_mark.setToolTip(
                f"Sending {scheduled_send.format_clock(msg.due_ts)}{more}:\n"
                f"{_snippet(msg.text)}\n\nClick to change or cancel")
            self._set_sched_missed(False)
        elif missed:
            self.sched_mark.setText(f"⏱ missed ({len(missed)})")
            self.sched_mark.setToolTip(
                f"{len(missed)} scheduled message(s) came due while this agent "
                f"was unreachable and were NOT sent.\n"
                f"Click to send one now or dismiss it.")
            self._set_sched_missed(True)
        self.sched_mark.setVisible(msg is not None or bool(missed or waits))

    # ------------------------------------------------------------ lane chip ---

    def set_lane_view(self, view) -> None:
        """What the lane poller saw (lanes.LaneView), or None before its
        first read of this lane. View state only."""
        self._lane_view = view
        self.refresh_lane()

    def _integration(self) -> dict:
        try:
            info = self.integration_info(self.agent) \
                if self.integration_info is not None else None
        except Exception:
            info = None         # a menu must open whatever the queue says
        return info if isinstance(info, dict) else {}

    def refresh_lane(self) -> None:
        """Repaint the lane chip from the agent's lane record and the last
        view. Called on every poll that changed something, and whenever the
        lane record itself changed (created, failed, revived) or a role
        moved: the Planner's badge is drawn here too."""
        self._refresh_planner()
        lane = getattr(self.agent.spec, "lane", None) or {}
        if not lane.get("branch"):
            self.lane_mark.hide()
            return
        view = self._lane_view
        info = self._integration()
        integrator = bool(info.get("integrator"))
        parts = ["integrator"] if integrator else []
        # auto-ship armed (app/auto_ship.py): it may type into this agent
        # while the user is away, so the chip says so
        stage = info.get("auto_ship_stage") if integrator else ""
        if integrator and info.get("auto_ship_on"):
            parts.append(stage or "auto")
        if view is not None:
            if view.ahead:
                parts.append(f"↑{view.ahead}")
            if view.dirty:
                parts.append(f"±{len(view.dirty)}")
            if view.done:
                parts.append("✓" if view.verified else "✓?")
            elif view.merged and not integrator:
                parts.append("merged")
        state = view.state if view is not None else "clean"
        if state == "clean" and parts[-1:] == ["merged"]:
            state = "merged"    # its own colour, apart from done's green
        self.lane_mark.setText(" ".join(parts))
        self.lane_mark.set_icon_name("merge" if integrator else "lanes")
        tip = self._lane_tooltip(lane, view)
        offer = info.get("reviewers")
        if offer:
            tip = f"{offer[0]}\n" + tip
        if integrator and info.get("auto_ship_on"):
            what = (info.get("auto_ship") or ("",))[0].rstrip("…")
            does = ("Auto-ship ships your lanes in the stages you approved"
                    if stage else
                    "Auto-ship is on: it ships on its own once the lanes you "
                    "picked are marked \"Task done\"")
            tip = (f"This agent is the workspace's integrator. {does}. "
                   f"{what}.\n\n" + tip)
        elif integrator:
            tip = ("This agent is the workspace's integrator: when you ask "
                   "it to, it ships the lanes whose agent committed \"Task "
                   "done\".\n\n" + tip)
        elif view is not None and view.done:
            # red outranks the green of done, but a conflict is the
            # integrator's to resolve (docs/agents/integration.md), not the
            # user's: say so, or a red chip reads as "fix me first"
            clash = ("\nIt conflicts with another lane or the base. The "
                     "integrator resolves that when it merges, and tells you "
                     "only if the two changes can't both hold."
                     if view.state == "conflict" else "")
            unchecked = (f"\nAI Hive could not verify it: "
                         f"{view.issues_text()}. Auto-ship waits for this "
                         f"lane: ask the agent to finish its review."
                         if view.done_issues else "")
            tip = (f"✓ Work marked done at {view.done[:7]} (a \"Task "
                   f"done\" commit). It ships when you ask the integrator "
                   f"to.{unchecked}{clash}\n\n" + tip)
        elif view is not None and view.merged:
            # landed counts the local base branch or its remote (a ship can
            # leave a dirty local main behind origin), so name both
            refs = " or ".join(dict.fromkeys(
                r for r in (view.base or lane.get("base"), view.base_ref)
                if r)) or "the base branch"
            tip = (f"Merged: this agent's work up to {view.merged[:7]} is in "
                   f"{refs}, with no newer commit or uncommitted change in "
                   f"the lane.\n\n" + tip)
        self.lane_mark.setToolTip(tip)
        if self.lane_mark.property("lane") != state:
            self.lane_mark.setProperty("lane", state)
            repolish(self.lane_mark)
        self.lane_mark.show()

    def _judges(self) -> str:
        """Who checks this agent's work, as its tray button offers it."""
        return ("collaborators" if "collaborators" in self._integration()
                else "reviewers")

    def _refresh_planner(self) -> None:
        tip = self._integration().get("planner_tip") or ""
        self.planner_mark.setToolTip(tip)
        self.planner_mark.setVisible(bool(tip))

    def _show_planner_menu(self) -> None:
        menu = self._planner_menu()
        if menu is not None:
            close_on_anchor_press(menu, self.planner_mark)
            menu.exec(self.planner_mark.mapToGlobal(
                self.planner_mark.rect().bottomLeft()))

    def _planner_menu(self):
        """The Planner badge's menu, built but not shown (tests read it)."""
        info = self._integration()
        if not info.get("planner_tip"):
            return None
        menu = QMenu(self)
        menu.setToolTipsVisible(True)
        for key in ("draft", "new_plan", "collaborators", "planner"):
            if key == "planner":
                menu.addSeparator()
            label, enabled, tip = info[key]
            act = QAction(label, menu)
            act.setEnabled(bool(enabled))
            act.setToolTip(tip)
            act.triggered.connect(
                lambda _c=False, k=key: self.laneActionRequested.emit(
                    self.agent.id, k))
            menu.addAction(act)
        return menu

    @staticmethod
    def _lane_tooltip(lane: dict, view) -> str:
        base = lane.get("base") or "the base branch"
        lines = [f"Own lane: {lane['branch']} (from {base})",
                 f"Folder: {lane.get('root', '')}"]
        if view is None:
            lines.append("Reading what this lane holds and where it overlaps "
                         "other lanes...")
        elif not view.exists:
            lines.append("The lane folder is missing.")
        else:
            ref = view.base_ref or base
            lines.append(f"{view.ahead} commit{'s' if view.ahead != 1 else ''}"
                         f" ahead of {ref}, {view.behind} behind")
            n = len(view.dirty)
            lines.append(f"{n} uncommitted file{'s' if n != 1 else ''}")
            if view.overlaps:
                lines.append("")
                lines.append("Overlaps:")
                for o in view.overlaps[:12]:
                    if not o.peer_uid:
                        what = ("CONFLICTS with " if o.level == "conflicts"
                                else "also changed on ") + o.peer
                    elif o.level == "conflicts":
                        what = f"CONFLICTS with {o.peer}"
                    else:
                        what = (f"{o.peer} changed it too ("
                                f"{'uncommitted' if o.state == 'dirty' else 'committed'})")
                    lines.append(f"  {o.path}: {what}")
                if len(view.overlaps) > 12:
                    lines.append(f"  ...and {len(view.overlaps) - 12} more")
        lines.append("")
        lines.append("Click for lane actions")
        return "\n".join(lines)

    def _show_lane_menu(self) -> None:
        menu = self._lane_menu()
        if menu is not None:
            close_on_anchor_press(menu, self.lane_mark)
            menu.exec(self.lane_mark.mapToGlobal(
                self.lane_mark.rect().bottomLeft()))

    def _lane_menu(self):
        """The chip's menu, built but not shown (tests read it)."""
        lane = getattr(self.agent.spec, "lane", None) or {}
        branch = lane.get("branch")
        if not branch:
            return None
        menu = QMenu(self)
        menu.setToolTipsVisible(True)
        # the integrator's chip: the user's own "ship it now", typed into
        # this agent only on that click (MainWindow._ship_lanes), and
        # closing the agents whose work is merged (_close_merged_agents)
        info = self._integration()
        offers = [(info[key], key)
                  for key in ("ship", "auto_ship", "close_merged")
                  if info.get(key)]
        live = {}
        for (label, enabled, tip), key in offers:
            act = QAction(label, menu)
            act.setEnabled(bool(enabled))
            act.setToolTip(tip)
            act.triggered.connect(
                lambda _c=False, k=key: self.laneActionRequested.emit(
                    self.agent.id, k))
            menu.addAction(act)
            live[key] = act
        if offers:
            menu.addSeparator()
            # the integrator's turn can end, or a lane get flagged, while
            # the menu is open: it follows, so nobody has to reopen it
            timer = QTimer(menu)
            timer.setInterval(LANE_MENU_REFRESH_MS)
            timer.timeout.connect(lambda: self._refresh_offers(live))
            menu.aboutToShow.connect(timer.start)
            menu.aboutToHide.connect(timer.stop)
        if info.get("reviewers"):
            label, enabled, tip = info["reviewers"]
            act = QAction(label + "…", menu)
            act.setEnabled(bool(enabled))
            act.setToolTip(tip)
            act.triggered.connect(
                lambda _c=False: self.laneActionRequested.emit(
                    self.agent.id, "reviewers"))
            menu.addAction(act)
            menu.addSeparator()
        act_open = QAction("Open lane folder", menu)
        act_open.triggered.connect(
            lambda: self.laneActionRequested.emit(self.agent.id, "open"))
        menu.addAction(act_open)
        act_diff = QAction("View changes…", menu)
        act_diff.setToolTip("What this lane changed: its commits over the "
                            "base branch (what its review read and what "
                            "would ship), then anything not committed yet.")
        act_diff.triggered.connect(
            lambda: self.laneActionRequested.emit(self.agent.id, "diff"))
        menu.addAction(act_diff)
        menu.addAction("Copy branch name",
                       lambda: QGuiApplication.clipboard().setText(branch))
        view = self._lane_view
        base = (view.base_ref if view is not None and view.base_ref
                else lane.get("base") or "the base branch")
        act_refresh = QAction(f"Update lane to {base} (fast-forward)", menu)
        act_refresh.triggered.connect(
            lambda: self.laneActionRequested.emit(self.agent.id, "refresh"))
        # moving files under a working agent changes what it just read
        working = self.agent.is_busy() or self.agent.is_waiting()
        ok = view is not None and view.can_refresh() and not working
        act_refresh.setEnabled(ok)
        if view is None:
            why = "Waiting for the lane's first status read."
        elif working:
            why = "Wait until this agent has finished its turn."
        elif view.dirty or view.ahead:
            why = ("Only a lane with no commits and no uncommitted changes of "
                   "its own is updated this way.")
        elif not view.behind:
            why = f"The lane is already at {base}."
        else:
            why = (f"Moves this lane to the newest {base} without a merge "
                   f"commit. Nothing of its own can be lost.")
        act_refresh.setToolTip(why)
        menu.addAction(act_refresh)
        return menu

    def _refresh_offers(self, live: dict) -> None:
        """Bring the open chip menu's integrator items (`live`: key ->
        QAction) up to date. An item no longer offered is disabled, not
        removed, so nothing moves under the pointer."""
        info = self._integration()
        for key, act in live.items():
            offer = info.get(key)
            if not offer:
                act.setEnabled(False)
                continue
            label, enabled, tip = offer
            act.setText(label)
            act.setEnabled(bool(enabled))
            act.setToolTip(tip)

    def _set_sched_missed(self, missed: bool) -> None:
        """Flip the chip's warning state, restyling ONLY on a real change.
        `refresh_schedule` runs once a second while a countdown is live, and an
        unconditional repolish would re-run the stylesheet on every tick."""
        if self.sched_mark.property("missed") is missed:
            return
        self.sched_mark.setProperty("missed", missed)
        repolish(self.sched_mark)

    def _fit_header(self) -> None:
        """Shorten the header's chips, a whole word at a time, until the
        header's minimum width fits its real width.

        Qt's answer to an over-subscribed row is to shrink every item, below
        its minimum too (see _HeaderTools), and a QLabel squeezed that way
        clips: a narrow integrator card read "Opus 5.5 · high ·" and
        "10% of 1". So the header gives the space up in a fixed order before
        the layout is asked for it. The task summary goes first, down to its
        clipboard, since it is the stretch item. Then the role words of the
        planner's and the integrator's chips (their icons say it), the model
        chip's mode and effort, the " of 1M" of the context badge, and the
        lane chip's counts down to its icon. Runs from the header's event filter on every layout
        request, resize and show, and only touches a chip whose form
        changes, so the layout request it causes finds nothing to do.

        The filter runs after the layout has placed the old forms, and a
        posted layout request would leave a frame where Qt paints them
        squeezed, so a fit that changed a chip activates the layouts
        itself."""
        header = getattr(self, "header", None)
        tail = getattr(self, "_header_tail", None)
        if header is None or tail is None or not header.isVisible():
            return
        model, lane, tokens = self.model_label, self.lane_mark, self.token_label
        planner = self.planner_mark
        chips = [w for w in (planner, model, lane, tokens)
                 if not w.isHidden()]
        if not chips:
            return
        steps = [] if planner.isHidden() else [(planner, 1)]
        role = 0
        if not lane.isHidden():
            role = 1 if lane.text().split()[:1] == ["integrator"] else 0
            steps += [(lane, k) for k in range(1, role + 1)]
        if not model.isHidden():
            steps += [(model, k) for k in range(1, model.levels())]
        if not tokens.isHidden():
            steps += [(tokens, k) for k in range(1, tokens.levels())]
        if not lane.isHidden():
            steps += [(lane, k) for k in range(role + 1, lane.levels())]
        # the row's minimum without the chips, from the layout itself so the
        # gaps, margins and the summary's floor are counted the way Qt does
        bare = header.layout().minimumSize().width() - sum(
            w.width_at(w.level()) for w in chips)
        levels = dict.fromkeys(chips, 0)
        room = header.width()
        for w, k in steps:
            if bare + sum(c.width_at(levels[c]) for c in chips) <= room:
                break
            levels[w] = k
        changed = False
        for w in chips:
            if w.level() != levels[w]:
                w.set_level(levels[w])
                changed = True
                if w is tokens:
                    # the badge sits in the tail's own row: tell the header
                    tail.updateGeometry()
        if changed:
            tail.layout().activate()
            header.layout().activate()

    def _on_tokens(self, badge: str = "") -> None:
        # context-window usage badge beside the summary; hidden until the
        # provider reports an actual context size and token count.
        if badge:
            # "10% of 1M", then "10%": the percentage is the reading, the
            # window size is the same for every turn of the conversation
            self.token_label.set_forms([badge, badge.split()[0]])
            self.token_label.setToolTip(
                f"Context window: {badge} used by this conversation")
        else:
            self.token_label.set_forms([])
        self.token_label.setVisible(bool(badge))
        self._refresh_cache_mark()
        self._header_tail.updateGeometry()   # its row's minimum moved

    # The "Cache status" switch in Options. One flag for every card: the
    # agents keep judging their cache either way, so switching it back on
    # shows the current state at once.
    _cache_marks_enabled = True

    @classmethod
    def set_cache_marks_enabled(cls, on: bool) -> None:
        on = bool(on)
        if on == TerminalCard._cache_marks_enabled:
            return
        TerminalCard._cache_marks_enabled = on
        for w in QApplication.allWidgets():
            if isinstance(w, TerminalCard):
                w._refresh_cache_mark()

    @classmethod
    def cache_marks_enabled(cls) -> bool:
        return TerminalCard._cache_marks_enabled

    def _refresh_cache_mark(self, _state: str = "") -> None:
        """Show the cache icon beside the context badge, never without it:
        the badge is what says how much there is to re-read."""
        show = self._cache_marks_enabled and bool(self.agent.token_badge())
        state = self.agent.cache_state() if show else ""
        if state != self.cache_mark.state():
            self.cache_mark.set_state(state)
            self._header_tail.updateGeometry()

    def _on_model(self, badge: str = "") -> None:
        # "Opus 5 · high · plan", tracking /model, /effort and the Shift+Tab
        # permission mode inside the terminal. Hidden when empty so a plain
        # shell shows nothing (never a guess).
        if badge:
            model, effort = self.agent.live_model()
            tip = f"Model: {model}"
            if effort:
                tip += f"\nEffort: {effort}"
            mode = self.agent.permission_mode_label()
            if mode and self.agent.spec.provider == "grok":
                # grok keeps the toggle itself; AI Hive saves no mode for it
                tip += f"\nPermission mode: {mode}"
            elif mode:
                tip += (f"\nPermission mode: {mode}"
                        "\nKept for the next launch, so this agent reopens"
                        " in the same mode")
            # the mode, then the effort, drop before the model name does
            parts = badge.split(" · ")
            self.model_label.set_forms(
                [" · ".join(parts[:n]) for n in range(len(parts), 0, -1)])
            provider = self.agent.spec.provider
            if provider == "openai":
                tip += "\nFollows the model and reasoning level used in Codex turns"
            elif provider == "grok":
                tip += ("\nFollows /model and the auto-approve toggle in "
                        "this terminal")
            elif provider == "muse":
                tip += "\nFollows the model used in Muse turns"
            else:
                tip += "\nFollows /model, /effort and Shift+Tab in this terminal"
            self.model_label.setToolTip(tip)
        else:
            self.model_label.set_forms([])
        self.model_label.setVisible(bool(badge))

    # -------------------------------------------------------- inline rename ---

    def start_rename(self) -> None:
        self._renaming = True
        self.title_edit.setText(self.title.text())
        self.title.hide()
        self.title_edit.show()
        self.title_edit.setFocus()
        self.title_edit.selectAll()

    def _commit_rename(self) -> None:
        # re-entrancy guard: _end_rename()'s hide() delivers a synchronous
        # FocusOut that routes right back here (see WorkspaceRow). Without it,
        # Escape would commit instead of cancel and Enter would commit twice.
        if not self._renaming:
            return
        name = self.title_edit.text().strip()
        self._end_rename()
        if name and name != self.title.text():
            self.agent.set_name(name)  # model persists via name_changed -> _touch

    def _end_rename(self) -> None:
        self._renaming = False
        self.title_edit.hide()
        self.title.show()

    # ------------------------------------------------------- per-agent font ---

    def current_font_px(self) -> int:
        if self.is_pty:
            return self.terminal.font_size()
        # per-agent override wins; otherwise the app-wide QSS default renders
        return self.agent.spec.font_px or ui_theme.CONSOLE_FONT_PX

    def _apply_font(self, px: int) -> None:
        px = max(7, min(40, int(px)))
        if self.is_pty:
            self.terminal.set_font_size(px)
        else:
            # a per-widget stylesheet outranks the app-wide #Console/#CardInput
            # font-size rule (plain setFont() does NOT), so the override sticks
            # even after a global setStyleSheet re-polish
            self.console.setStyleSheet(f"#Console {{ font-size: {px}px; }}")
            self.input.setStyleSheet(f"#CardInput {{ font-size: {px}px; }}")

    def reapply_font(self) -> None:
        """Re-assert this card's per-agent font (after a global QSS change)."""
        if self.agent.spec.font_px:
            self._apply_font(self.agent.spec.font_px)

    def _font_delta(self, delta: int) -> None:
        px = max(7, min(40, self.current_font_px() + delta))
        self._apply_font(px)
        self.agent.set_font(px)  # persist per-agent override

    def _on_cleared(self) -> None:
        self.console.clear()
        self._parsers = {}
        self._cr_pending = False
        self._follow = True

    # ------------------------------------------------------------- events ---

    def eventFilter(self, obj, event):
        if obj is self.title:
            if event.type() == QEvent.Type.MouseButtonDblClick:
                self.start_rename()
                return True
            return super().eventFilter(obj, event)
        if obj is self.title_edit:
            if (event.type() == QEvent.Type.KeyPress
                    and event.key() == Qt.Key.Key_Escape):
                self._end_rename()  # true cancel
                return True
            if event.type() == QEvent.Type.FocusOut:
                # a context-menu popup is not a real focus loss
                if event.reason() != Qt.FocusReason.PopupFocusReason:
                    self._commit_rename()
            return super().eventFilter(obj, event)
        if event.type() == QEvent.Type.FocusIn:
            self.focusGained.emit(self)
        elif event.type() == QEvent.Type.KeyPress:
            ctrl = bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier)
            if ctrl and event.key() in (Qt.Key.Key_Plus, Qt.Key.Key_Equal):
                self._font_delta(+1)
                return True
            if ctrl and event.key() in (Qt.Key.Key_Minus, Qt.Key.Key_Underscore):
                self._font_delta(-1)
                return True
            if obj is self.input and event.key() == Qt.Key.Key_Up:
                self._history_step(-1)
                return True
            if obj is self.input and event.key() == Qt.Key.Key_Down:
                self._history_step(1)
                return True
        elif (event.type() == QEvent.Type.Resize and self.is_pty
                and obj is self.terminal):
            self._place_overlay()
        return super().eventFilter(obj, event)

    def _unhook_restored(self) -> None:
        """Disarm the one-shot settled-size projection, once.

        Both teardown paths (`drop_restored_screen` and `_rerender_restored`
        itself) can run for the same card, and PySide warns rather than raises
        on a disconnect that has already happened -- so the flag, not a
        try/except, is what makes the second call silent."""
        if not self._restored_hooked:
            return
        self._restored_hooked = False
        try:
            self.terminal.sizeChanged.disconnect(self._rerender_restored)
        except (RuntimeError, TypeError):
            pass

    def hold_settle_backstop(self) -> bool:
        """Stop the REPLAY_SETTLE_MS backstop. True if it was armed, and then
        the caller owes this card a `release_settle_backstop`.

        `MainWindow.settle_layout` holds them. The window build takes longer
        than the backstop, so its first queue pump would fire every one and
        project each restored screen at its constructor's width, only for the
        resize flush right after to project it again at the settled one."""
        if not self._settle_timer.isActive():
            return False
        self._settle_timer.stop()
        return True

    def release_settle_backstop(self) -> None:
        """Run a held backstop now, unless a size change already projected
        the restored screen."""
        if self._pending_replay:
            self._rerender_restored()

    def drop_restored_screen(self) -> None:
        """Give the launching child a clean terminal.

        A restored screen (`app/screen_snapshot.py`) exists so a card the user
        left STOPPED reopens showing its conversation instead of a black
        rectangle. The moment a child is launching behind that card the
        snapshot has no job left: the TUI paints its own frame within seconds,
        and the snapshot is the PREVIOUS run's screen — hard-wrapped for
        whatever width that card had then, which nothing can reflow. An empty
        terminal that fills in a few seconds is what a restored hive looked
        like before snapshots existed, and snapshots were never meant to
        change it.

        Called EXPLICITLY by `MainWindow.autostart_active_workspace` for the
        agents it is about to start, because that is the only party that knows
        a start is the launch restore rather than a wake. It used to infer it
        from `_pending_replay` still being set — "this card has never rendered
        at a settled size" — which held only because the autostart ran ahead of
        `TerminalView`'s 120ms resize debounce. `MainWindow.settle_layout` now
        deliberately settles those sizes FIRST (a child must never paint at a
        width its card does not have), so that proxy no longer distinguishes
        anything and the caller says what it means instead. `_on_status` keeps
        it as a backstop for a card whose child starts before any layout.

        A card WOKEN by a keystroke is untouched: its conversation still
        scrolls up out of the way as a real terminal's would.

        Safe to call twice, and safe once the child has drawn: the real guard
        is `TerminalAgent.drop_seeded_screen`, which drops only a buffer that
        is still nothing but the snapshot."""
        if not self.is_pty or self.terminal is None:
            return          # a line-mode card has no screen to restore
        self._pending_replay = ""
        # the seed is gone, so the veil is no longer holding a screen back --
        # from here it belongs to the booting child (_on_status raises it
        # again a moment later and lifts it on prompt_ready)
        self._boot_seed = False
        # the settled-size projection must be cancelled too, not just the
        # signal: its backstop timer would otherwise fire a moment later and
        # re-project the very screen this just decided to drop
        self._settle_timer.stop()
        self._unhook_restored()
        # drop it on the AGENT too, or a card rebuilt later (a retile, a
        # workspace switch) replays the same stale seed under the child
        if self.agent.drop_seeded_screen():
            self.terminal.note_history_cleared()   # bypasses feed()'s check
            self.terminal.screen.reset()
            self.terminal.update()

    def _rerender_restored(self, *_) -> None:
        """One-shot: project the conversation at the card's settled size.

        The constructor only seeds a screenful (REPLAY_SEED_CAP) because it runs
        before the tiling grid sizes the card, and pyte neither reflows on resize
        nor keeps the lines it drops off the TOP when it shrinks -- so the newest
        part of a restored conversation is exactly what a pre-layout projection
        would lose. This is the projection that actually counts, and it is the
        ONLY full one: doing it in the constructor as well meant every card at
        launch and every retile paid the full cap twice, at a width that never
        reached the screen.

        Consumes `_pending_replay` first, so a resize storm (a retile, a sidebar
        toggle, a window drag) and the REPLAY_SETTLE_MS backstop between them can
        only ever project once.

        It projects the agent's CURRENT buffer, not the snapshot the constructor
        took. For an ordinary rebuild (a retile, a workspace switch) the buffer
        IS the live conversation, replayed at the sizes it was drawn at
        (TerminalAgent.replay_geometry); comparing against the
        constructor snapshot and bailing on any difference -- as an earlier
        version did -- would leave a busy agent's card showing nothing but the
        8 KiB seed, because a live child's buffer is different by the time the
        settled size arrives.

        Two cases are left alone. An EMPTY buffer: restart() clears it and the
        child owns the screen from there. And a restored snapshot a child has
        since drawn over (`seed_written_over`): that seed is the PREVIOUS run's
        screen, and an agent that comes back running is deliberately given a
        clean terminal it fills itself, so replaying the seed under it would put
        back the mangled fragment `drop_restored_screen` exists to remove."""
        self._pending_replay = ""
        seeded, self._boot_seed = self._boot_seed, False
        self._settle_timer.stop()
        self._unhook_restored()
        replay = self.agent.pty_replay()
        if not replay or self.agent.seed_written_over():
            return
        # screen.reset() wipes history WITHOUT going through feed(), so the
        # shrink check there never sees it -- tell the view explicitly, then
        # re-derive the milestones from the same replay.
        self._clear_for_projection()
        self._replay_with_marks(replay)
        self._proj_cols = self.terminal.screen.columns
        self._refresh_overlay()
        if seeded and not self.agent.is_running()                 and not self._awaiting_start():
            # this projection IS the stopped card's final picture, so it is
            # the moment to dissolve. A card about to autostart never gets
            # here: autostart_active_workspace drops its seed before
            # settle_layout flushes the resize. A start that does follow a
            # projection doesn't flicker either: BootVeil.begin() stops the
            # fader and resets _fade.
            self._end_boot_veil()

    def _refresh_overlay(self) -> None:
        """Pick the banner's shape from what is already on the screen.

        Deciding here (on a status change) rather than in `_place_overlay`
        keeps `screen_text()` off the resize path, which fires per pixel
        while a card is dragged or a workspace retiles."""
        if not self.is_pty:
            return
        compact = bool(self.terminal.screen_text().strip())
        self._overlay_compact = compact
        # a held start says why it is held (a missing folder, a lane that
        # could not be restored): notices never reach a terminal card
        held = self.agent.start_hold().strip().strip("[]")
        self._overlay_held = bool(held)
        self.overlay.setToolTip(held)
        if compact:
            self.overlay.setText(f"not running · {held}" if held else
                                 "not running · press any key to resume")
            self.overlay.setStyleSheet(
                "QLabel { background: rgba(10, 10, 12, 225);"
                f" color: {Palette.ACCENT_ORANGE}; font-size: 12px;"
                " font-style: italic; border-top: 1px dashed #6b5b28;"
                " padding: 4px; }")
        else:
            self.overlay.setText(f"terminal not running\n{held}" if held
                                 else "terminal not running\n"
                                 "press any key to start")
            self.overlay.setStyleSheet(
                "QLabel { background: rgba(10, 10, 12, 200);"
                f" color: {Palette.ACCENT_ORANGE}; font-size: 13px;"
                " font-style: italic; border: 1px dashed #6b5b28;"
                " border-radius: 6px; padding: 10px; }")
        self._place_overlay()

    def _begin_boot_veil(self) -> None:
        """Cover a launching terminal until its conversation is on screen.

        The veil lifts on the FIRST of: the child reporting an interactive
        prompt (`prompt_ready_changed`, which for Claude is the input-box
        footer, i.e. after any trust dialog AND after a `--resume` replay has
        finished drawing), the child drawing a dialog that waits for the user
        before that prompt (`dialog_before_prompt`: the folder-trust dialog a
        new lane always gets), the user typing, the agent stopping, or
        `BOOT_VEIL_MAX_MS`. A terminal is never covered for good.

        A start held for the agent's new lane (`_awaiting_start`) keeps the
        veil until the release, with no timeout: dismissing it there would
        leave a card with neither loader nor banner, and the release either
        starts a child or hands the card its banner back. `prompt_ready` only
        counts for a live child, because a stopped one keeps its last value
        (Restart in own lane stops a ready agent, then waits for the lane)."""
        if not self.is_pty or (self.agent.prompt_ready()
                               and self.agent.is_running()):
            return
        # `spec.resume` is cleared by `start()` right after the worker is
        # launched, so at STARTING it still says whether this launch is
        # reopening a conversation or beginning one.
        if self.agent.cli_wait_text():
            caption = self.agent.cli_wait_text()
        elif self._restarting:
            caption = "restarting…"
        elif self.agent.spec.resume:
            caption = "restoring conversation…"
        else:
            caption = "starting…"
        # The veil covers the find bar but not its keyboard focus, so typing
        # would go into a box nobody can see. The conversation is redrawn
        # under the veil anyway.
        self.find_bar.close_find()
        self._stop_font_veil()   # a boot owns the veil from here
        self.boot.begin(caption)
        self._place_overlay()
        if self._awaiting_start():
            self._boot_timer.stop()
        else:
            self._boot_timer.start(BOOT_VEIL_MAX_MS)

    def _awaiting_start(self) -> bool:
        """A start held for the agent's new lane folder or its CLI's update
        check, or queued by the launch restore behind the active workspace:
        a boot that has not reached the child yet."""
        return self.agent.start_coming() and not self.agent.is_running()

    def _end_boot_veil(self) -> None:
        """Ready: dissolve, so the conversation appears rather than snaps in.
        A font change's veil ignores this: the child is still redrawing at
        the new size, and the font veil's own timers lift it."""
        self._boot_timer.stop()
        self._restarting = False
        self._note_boot_lifted()
        if self.is_pty and not self._font_veil:
            self.boot.finish()

    def _dismiss_boot_veil(self) -> None:
        """Drop it immediately (stopped, typed into, or timed out)."""
        self._boot_timer.stop()
        self._restarting = False
        self._note_boot_lifted()
        self._stop_font_veil()
        if self.is_pty:
            self.boot.dismiss()

    def _note_boot_lifted(self) -> None:
        """A veil lowered while a child is live stays down for that child
        (`_boot_lifted`). One lowered over a stopping or stopped agent says
        nothing about the next child."""
        if self.agent.status in (AgentStatus.STARTING, AgentStatus.RUNNING):
            self._boot_lifted = True

    def begin_font_veil(self) -> None:
        """Cover the terminal while it takes a new font or letter spacing.

        A font change used to show three wrong frames in a row: the old
        screen in the new font (wider or narrower than the grid), the screen
        cut to the new grid 120 ms later, then the child's redraw at the new
        size. The boot veil covers all three and dissolves once the pty has
        its new size and the output has gone quiet (`_on_font_quiet`), or at
        `FONT_VEIL_MAX_MS`. Call it BEFORE the view gets the font, so the
        first wrong frame is never painted. A terminal still booting keeps
        its boot veil, which lifts on the child's prompt as usual. A veil
        that is already dissolving, from a boot or the last font change,
        goes back up: otherwise a second click inside its fade showed the
        frames this hides."""
        if not self.is_pty or (self.boot.is_active()
                               and not self.boot.is_leaving()
                               and not self._font_veil):
            return
        self._font_veil = True
        self.boot.begin("applying the new font…")
        self._font_quiet_timer.start()
        self._font_cap_timer.start(FONT_VEIL_MAX_MS)

    def font_veil_active(self) -> bool:
        return self._font_veil

    def _on_font_resized(self, *_) -> None:
        """The pty learns its new size now: wait for the child's redraw."""
        if self._font_veil:
            self._font_quiet_timer.start()

    def _on_font_quiet(self) -> None:
        if self.terminal is not None and self.terminal.resize_pending():
            self._font_quiet_timer.start()   # the grid has not changed yet
            return
        self._end_font_veil()

    def _end_font_veil(self) -> None:
        """The new font is on screen: dissolve, as a boot does."""
        if not self._font_veil:
            return
        self._stop_font_veil()
        self.boot.finish()

    def _stop_font_veil(self) -> None:
        self._font_veil = False
        self._font_quiet_timer.stop()
        self._font_cap_timer.stop()

    def _on_restart_clicked(self) -> None:
        """Restart, with the veil up from the click rather than from STARTING.

        A running child is killed first, and until it is gone (a second or
        more on a busy Claude) the worker sits in STOPPING with the old
        frame frozen on screen. Nothing said the click had landed. The veil
        goes up now and `_restarting` keeps `_on_status` from lowering it
        through STOPPING, the exit and IDLE, until the new child's prompt
        lifts it like any other boot."""
        if not self.is_pty:
            self.agent.restart()
            return
        self._restarting = True
        self.agent.restart()
        if self.agent.status is AgentStatus.STOPPING:
            self._begin_boot_veil()
        elif (not self.boot.is_active() or self.agent.start_hold()
              or self.agent.awaiting_cli()):
            self._restarting = False   # held, or the start failed at once

    def _settle_restart(self) -> None:
        """Queued by `_on_status` when a restarting card leaves the live
        states. The new child normally starts in the same call stack as the
        old one's exit (`PtyWorker._on_exit`), so by now it is STARTING. If it
        is not, the restart failed: drop the veil and show the stopped card."""
        if not self._restarting or self.agent.status in (
                AgentStatus.STARTING, AgentStatus.RUNNING,
                AgentStatus.STOPPING):
            return
        self._dismiss_boot_veil()
        self._on_status(self.agent.status)

    def _on_prompt_ready(self, ready: bool) -> None:
        if ready:
            self._end_boot_veil()
        if self.header_tools.is_open():
            # Remote control waits on the prompt box, and the frame that
            # draws it arrives just after this signal: look a turn later
            QTimer.singleShot(0, self, self._refresh_if_open)

    def _refresh_if_open(self) -> None:
        if self.header_tools.is_open():
            self._refresh_actions()

    def _on_cli_wait(self) -> None:
        """The CLI's update check has other words for the loader. A card the
        launch queue already covered gets them here too."""
        text = self.agent.cli_wait_text()
        if text and self.boot.is_active():
            self.boot.set_caption(text)

    def _on_start_coming(self, _coming: bool) -> None:
        """The agent's held start became a wait (loader up) or ended without a
        child (banner back). A release that did start a child already went
        through `_on_status(STARTING)`, and by now `spec.resume` is cleared,
        so repeating it would only reword the loader's caption."""
        if not self.agent.is_running():
            self._on_status(self.agent.status)

    def _clear_for_projection(self) -> None:
        """Blank the screen so the agent's pty stream can be projected onto it
        again, at a new width or on a rebuilt card.

        That is a view-only reset: the conversation has not changed, so the
        agent's prompt and reply marks have to survive it. They are exactly
        what _replay_with_marks re-anchors from (each mark's `pos` is an offset
        into this same stream). Going through note_history_cleared alone
        wiped them, because its historyCleared signal is also what a REAL wipe
        (a /clear, an ED 3) uses to drop the agent's marks. So every width
        change, sidebar toggle, retile and card rebuild erased every reply
        stamp of every live agent, and the replay that followed had nothing
        left to place. Only the transcript could bring a stamp back, and only
        for the replies it could match on screen."""
        self._reprojecting = True
        try:
            self.terminal.note_history_cleared()
            self.terminal.screen.reset()
        finally:
            self._reprojecting = False

    def _reproject_on_size(self, _rows: int, cols: int) -> None:
        """Re-render a restored snapshot's scrollback when the terminal's
        WIDTH changes, and nothing else.

        pyte does not reflow: a history line keeps the column count it had when
        it was pushed. A restored snapshot (`seed_pty_replay`) never recorded
        the size it was drawn at, so the only way to fit it to a new width is
        to project it again at that width, as before.

        A stream drawn this run is left alone. It was drawn at the sizes the
        agent recorded (`replay_geometry`), and the live view already shows it
        exactly as it was fed. Projecting it at the new width is what doubled
        Claude's replies: the classic renderer erases a streaming frame by
        moving up one row per line it drew at the OLD width, so at another
        width the erase stops short and every older frame stays stacked above
        the next. The child redraws at the new width on its own."""
        if not self.is_pty or self._pending_replay:
            return          # the restored-screen path owns the first render
        if cols == self._proj_cols:
            return          # height-only change: wrapping is unaffected
        self._proj_cols = cols
        if not self.agent.has_pristine_seed():
            return          # drawn this run: the live view is already right
        if not len(self.terminal.screen.history.top):
            return          # nothing captured at the old width yet
        replay = self.agent.pty_replay()
        if not replay:
            return
        self._clear_for_projection()
        self._replay_with_marks(replay)

    def _replay_with_marks(self, replay: str, cap: int | None = None,
                           recover: bool = True) -> None:
        """Feed a rebuilt/restored screen, re-deriving each prompt milestone's
        line as it goes.

        A card rebuild (retile, workspace switch) throws the TerminalView away,
        and the new one starts at `pushed == 0`, so no absolute line stored by
        the old view is portable. What IS portable is how far into the agent's
        pty stream each submit happened. Splitting the replay at those offsets
        reproduces the exact screen state of each submit -- the typed text was
        echoed as it was typed, so the input box is already painted -- and
        `anchor_line()` then returns what it returned live. One function over
        identical state on both sides is the whole trick.

        Do NOT "improve" this by extending a segment past the submit echo to
        catch the reprinted prompt: that breaks the symmetry and re-anchors to
        a different row than the live path used. The reprint lands a line or
        two below the input box, and `scroll_to_abs`'s lead absorbs it.

        Splitting mid-escape is safe -- feed() carries a trailing partial
        escape across calls.

        The stream is split at the agent's recorded view sizes too
        (`replay_geometry`), and each part is fed at the size it was drawn
        at. Fed at one size instead, Claude's erase-and-redraw of a streaming
        reply misses its rows and the reply shows up several times over.

        Only the TAIL is replayed, bounded by `cap`. Feeding a full 512 KiB
        buffer through pyte measures ~1.25s, unaffordable per resize across a
        hive of cards; the default REPLAY_PROJECT_CAP is the compromise
        documented beside the constant (it does NOT saturate HISTORY_LINES --
        an earlier note here claimed 96 KiB filled all 2000 lines, which
        re-measurement disproved). The constructor passes the much smaller
        REPLAY_SEED_CAP because its projection is always redone at the settled
        width. The cut is moved to the next escape so the projection never
        starts mid-sequence and prints an orphan parameter string as text.
        The terminal modes set before the cut are fed first (`replay_modes`).

        `recover=False` skips the transcript-backed milestone recovery, which
        the seed projection has no use for: it is replaced within ~120ms, and
        the read is O(whole transcript) on the launch path (90-165ms on a real
        50MB transcript). The settled projection does it once, for real."""
        if cap is None:
            cap = REPLAY_PROJECT_CAP
        skip = 0
        if len(replay) > cap:
            skip = len(replay) - cap
            esc = replay.find("\x1b", skip)
            skip = esc if esc >= 0 else skip
        self._mark_lines = {}
        self._reply_mark_lines = {}
        # merged into ONE pass over the (capped) replay text -- a second full
        # feed just for reply marks would double the pyte cost of every card
        # rebuild, exactly what _rerender_restored's single-projection rule
        # exists to avoid.
        tagged = ([(off, "prompt", mark) for off, mark in self.agent.replay_marks()] +
                  [(off, "reply", mark) for off, mark in self.agent.reply_replay_marks()] +
                  [(off, "size", g) for off, g in self.agent.replay_geometry()])
        # a size and a mark at one offset go in the order they happened
        tagged.sort(key=lambda t: (t[0], t[2].seq))
        # Each byte is read at the size the view had when it arrived (see
        # TerminalAgent.ScreenSize), then the view's own size comes back.
        # Without a recorded size (a restored snapshot) the view's size stands.
        own_size = (self.terminal.screen.lines, self.terminal.screen.columns)
        start = [g for off, kind, g in tagged if kind == "size" and off < skip]
        if start:
            self.terminal.project_size(start[-1].rows, start[-1].cols)
        pos = skip
        # an ED 3 or a reset inside the replayed stream wipes the view's
        # history again, and its historyCleared must not reach the agent's
        # marks: the live wipe already dropped the ones before it, and every
        # mark left is one this replay is placing (_on_history_cleared)
        held, self._reprojecting = self._reprojecting, True
        try:
            modes = self.agent.replay_modes(skip)
            if modes:
                self.terminal.feed(modes)
            for off, kind, mark in tagged:
                off = max(0, min(len(replay), off))
                if off < skip:
                    continue    # its bytes are outside the projected window
                if off > pos:
                    self.terminal.feed(replay[pos:off])
                    pos = off
                if kind == "size":
                    self.terminal.project_size(mark.rows, mark.cols)
                elif kind == "prompt":
                    self._mark_lines[mark.uid] = self._mark_anchor(mark)
                else:
                    line = self.terminal.reply_anchor_line()
                    if line is not None:
                        self._reply_mark_lines[mark.uid] = line
            if pos < len(replay):
                self.terminal.feed(replay[pos:])
        finally:
            self.terminal.project_size(*own_size)
            self._reprojecting = held
        if recover:
            rows = self._scrollback_rows()
            self._recover_marks(rows)
            self._recover_reply_marks(rows)
        self._refresh_marks()
        self._refresh_reply_marks()

    def _recover_marks(self, rows=None) -> None:
        """Find the user's earlier prompts in a scrollback we did not watch
        being typed, and mark those lines too.

        Milestones are minted from a keystroke, so they are only ever created
        while this process is watching. A conversation restored from disk (or
        one already going when the feature arrived) therefore has none, which
        is exactly the conversation long enough to want to jump around in.

        The prompt TEXTS come from the transcript, which is authoritative about
        what the user actually typed, so nothing here can invent a milestone --
        the worst case is failing to locate one. Matching is deliberately loose
        on the line side and strict on the prompt side: the classic renderer
        can drop the leading character of the echoed prompt (measured) and
        wraps long ones, so we look for a normalized HEAD of each prompt
        anywhere in a line, take the first hit, and carry on from the next line
        so prompts match in order and a repeated prompt cannot claim an earlier
        line twice.

        The prompt TEXTS are cached per conversation, and that is a correctness
        no-op as well as the difference between a smooth retile and a visible
        freeze. This runs on EVERY projection (card build, and every width
        change of a restored snapshot via _reproject_on_size), and the read
        is O(whole transcript): transcripts keeps an (mtime,size) cache, but
        a LIVE agent rewrites its transcript continuously, so that cache misses precisely for the agents
        being used -- MEASURED at 90-165ms on the user's real 50MB transcripts,
        on the GUI thread, per card. Re-reading inside one conversation can only
        turn up prompts typed since the card was built, and the card WATCHED
        those being typed, so they already have live marks that outrank a
        recovered one in _refresh_marks. A new conversation changes session_id
        (a pin change or /clear), which changes the key and re-reads."""
        self._recovered = []
        self._recovered_answers = []
        if not self.is_pty or self.agent.spec.provider not in _RECOVERABLE:
            return
        self._recover_answers(rows)
        self._load_recovery()
        prompts = self._recover_prompts
        reflowed = getattr(self.agent, "reflowed_at", 0)
        unplaced = [m for m in self.agent.prompt_marks()
                    if m.uid not in self._mark_lines and m.pos < reflowed
                    and m.kind == MARK_PROMPT]
        if not prompts and not unplaced:
            return
        oldest, raw = rows if rows is not None else self._scrollback_rows()
        if not raw:
            return
        lines = [_norm_line(t) for t in raw]
        heads = []
        for text in prompts:
            head = _norm_line(text)[:_MARK_MATCH_CHARS]
            if len(head) >= 6:      # too short to identify a line safely
                heads.append((head, text))
        at = 0
        for head, text in heads:
            for i in range(at, len(lines)):
                # the renderer can lose the first character of the echo, so a
                # match on the head MINUS its first char counts too
                if head in lines[i] or head[1:] in lines[i]:
                    self._recovered.append((oldest + i, text))
                    at = i + 1
                    break
        # A live milestone from before the newest reflow lost its line to it:
        # the reflow reprinted the scrollback it was anchored in. It is found
        # the same way, carrying on from the last prompt found, since it was
        # typed after everything the transcript read for this conversation.
        # Unless it was typed before that read (a card rebuilt since): then
        # it is one of the prompts just placed, and that line stands in for
        # it. Searching past them would land on a later line that quotes it.
        placed = {_norm_line(text)[:_MARK_MATCH_CHARS]
                  for _, text in self._recovered}
        for mark in unplaced:
            head = _norm_line(mark.text)[:_MARK_MATCH_CHARS]
            if len(head) < 6 or (mark.ts <= self._recover_prompts_ts
                                 and head in placed):
                continue
            for i in range(at, len(lines)):
                if head in lines[i] or head[1:] in lines[i]:
                    self._mark_lines[mark.uid] = oldest + i
                    at = i + 1
                    break

    def _recover_answers(self, rows=None) -> None:
        """Find the "User answered Claude's questions" rows in the
        scrollback, for the answer dots a live capture did not place: a
        restored conversation, or a reflow that reprinted the rows the live
        marks pointed at.

        Read off the SCREEN, not the transcript: the row is Claude's own
        record of the answer, it sits exactly where a live mark anchors
        (TerminalView.answer_echo_line), and the scan costs no file read.
        A live answer placed on the input box before its row printed moves
        onto a row within _STAMP_MERGE_SLACK of it. A live answer from
        before the newest reflow takes back one of these rows, newest with
        newest, so it keeps its tooltip of the chosen answers. Rows within _STAMP_MERGE_SLACK of a placed live answer are
        that answer's own and are left out."""
        if self.agent.spec.provider != "claude":
            return
        oldest, raw = rows if rows is not None else self._scrollback_rows()
        found = [oldest + i for i, text in enumerate(raw)
                 if is_answer_echo(text)]
        marks = [m for m in self.agent.prompt_marks() if m.kind == MARK_ANSWER]
        # a mark placed before its row printed sits near it, not on it
        echoes = set(found)
        for m in marks:
            line = self._mark_lines.get(m.uid)
            if line is None or line in echoes:
                continue
            near = [f for f in found if abs(f - line) <= _STAMP_MERGE_SLACK
                    and f not in self._mark_lines.values()]
            if near:
                self._mark_lines[m.uid] = min(near, key=lambda f: abs(f - line))
        held = [self._mark_lines[m.uid] for m in marks
                if m.uid in self._mark_lines]
        found = [line for line in found
                 if all(abs(line - h) > _STAMP_MERGE_SLACK for h in held)]
        reflowed = getattr(self.agent, "reflowed_at", 0)
        lost = [m for m in marks
                if m.uid not in self._mark_lines and m.pos < reflowed]
        while lost and found:
            self._mark_lines[lost.pop().uid] = found.pop()
        self._recovered_answers = found

    def _load_recovery(self, fresh_replies: bool = False) -> None:
        """Read this conversation's typed prompts and finished replies once
        per conversation (see _recover_marks for why once).

        The replies alone are read again, merged rather than replaced (see
        _merge_replies), when the cached list can lack one that matters: a
        real wipe dropped this run's live marks (_on_history_cleared), the
        last read ran while a turn was open and may hold its narration as a
        reply, or the caller asks (`fresh_replies`, see _rescan_recovery).
        Their reader is tail-bounded. The prompts are never read again
        within a conversation: that read covers the whole transcript, and a
        retile can wipe every card at once."""
        spec = self.agent.spec
        key = (spec.provider, spec.cwd, spec.session_id)
        if key == self._recover_key:
            if not (self._recover_stale or self._replies_mid_turn
                    or fresh_replies):
                return
            self._recover_stale = False
            self._recover_replies = _merge_replies(self._recover_replies,
                                                   self._read_replies())
        else:
            self._recover_key = key
            self._recover_stale = False
            self._recover_target = None
            self._recover_tries = _RECOVER_RESCAN_TRIES
            self._recover_prompts_ts = time.time()
            if spec.provider == "claude":
                self._recover_prompts = transcripts.typed_prompts(
                    spec.cwd, spec.session_id)
            elif spec.provider == "gemini":
                self._recover_prompts = transcripts.gemini_typed_prompts(
                    spec.session_id)
            else:   # openai: reply times only, there is no prompt reader
                self._recover_prompts = []
            self._recover_replies = self._read_replies()
        pending = getattr(self.agent, "turn_pending", None)
        self._replies_mid_turn = bool(pending and pending())

    def _read_replies(self) -> list[tuple[float, str]]:
        """Each provider's (epoch, final text) reader. All three are cached
        by the file's (mtime, size), so an unchanged transcript costs a stat."""
        spec = self.agent.spec
        if spec.provider == "claude":
            return transcripts.reply_times(spec.cwd, spec.session_id)
        if spec.provider == "gemini":
            return transcripts.gemini_reply_times(spec.session_id)
        return transcripts.codex_reply_times(spec.session_id)

    def _scrollback_rows(self) -> tuple[int, list[str]]:
        """(absolute id of the first row, raw text of every row) across history
        THEN the live screen. Their ids are contiguous (oldest + len(hist) ==
        pushed) and a short conversation may not have scrolled anything off
        yet, so history alone would find nothing. Shared by both recoveries so
        they can never disagree about which line is which."""
        view = self.terminal
        hist = list(view.screen.history.top)
        cols = view.screen.columns
        rows = hist + [view.screen.buffer[r] for r in range(view.screen.lines)]
        oldest = view.history_pushed() - len(hist)
        return oldest, ["".join(ln[c].data or " " for c in range(cols))
                        for ln in rows]

    def _recover_reply_marks(self, rows=None) -> None:
        """Find where each finished reply ENDED in a scrollback we did not
        watch, and stamp those lines with the time the transcript says that
        reply finished.

        The counterpart of _recover_marks, and it exists for a sharper reason:
        a reply mark is minted from a busy -> idle settle of a turn somebody
        submitted (TerminalAgent._note_submit), so a conversation restored from
        disk comes back with NONE and a reopened hive would show no reply time
        anywhere at all. The transcript is the only record of when those turns
        actually finished.

        MEASURED, and it shapes the anchor: Claude's own "<verb> for Ns" footer
        -- what the LIVE mark anchors to -- does NOT survive per turn into the
        scrollback. Across seven real captured screens at five widths, at most
        ONE footer was still present in 2000 lines of history and usually none:
        the renderer erases that region when the next turn starts. So a
        recovered stamp is anchored to the reply's own last line instead, which
        is committed output and stays put.

        Matching keeps _recover_marks' discipline -- loose on the line side,
        strict on the transcript side, first hit wins, the scan carries on
        below so replies match in file order -- and differs in two ways that
        _reply_end_row explains: it matches the TAIL of a reply's last line
        rather than its head, and markdown syntax is dropped from both sides,
        because the renderer restyles `code`/**bold** rather than printing the
        characters. The worst case is failing to LOCATE a reply, never
        inventing a time for one."""
        self._recovered_replies = []
        spec = self.agent.spec
        if not self.is_pty or spec.provider not in _RECOVERABLE:
            return
        if not self._recover_replies:
            return
        oldest, raw = rows if rows is not None else self._scrollback_rows()
        if not raw:
            return
        lines = [_norm_reply_line(t) for t in raw]
        at = 0
        for when, text in self._recover_replies:
            tail = _reply_tail(text)
            if not tail:        # too short to identify a line safely
                continue
            row = _reply_end_row(lines, tail, at)
            if row is None:
                continue
            self._recovered_replies.append((oldest + row, when))
            # carry on BELOW this reply, so replies match in file order and a
            # repeated closing line cannot claim an earlier reply's row
            at = row + 1

    def _refresh_marks(self) -> None:
        """Push the agent's milestones to the view in THIS view's coordinates.
        A mark with no line recorded for this card is skipped rather than
        guessed at."""
        if not self.is_pty:
            return
        live, answers = [], []
        for m in self.agent.prompt_marks():
            if m.uid in self._mark_lines:
                (answers if m.kind == MARK_ANSWER else live).append(
                    (self._mark_lines[m.uid], m.text))
        # A milestone captured live is exact; a recovered one was located by
        # matching text, so where both point at the same line the live one
        # wins and the recovered duplicate is dropped.
        taken = {line for line, _ in live}
        merged = live + [(line, text) for line, text in self._recovered
                         if line not in taken]
        self.terminal.set_marks(sorted(merged))
        # again here, not only in _recover_answers: a scan can find the row
        # in the poll between Claude printing it and the mark arriving
        held = [line for line, _ in answers]
        answers += [(line, ANSWER_TEXT)
                    for line in self._recovered_answers
                    if all(abs(line - h) > _STAMP_MERGE_SLACK for h in held)]
        self.terminal.set_answer_marks(sorted(answers))

    def _mark_anchor(self, mark, live: bool = False) -> int:
        """The line a mark goes on, at the stream position it was minted
        at: the input box for a typed prompt, the "User answered" row for
        an answer. Shared by the live capture and the replay, so both read
        the same screen state the same way. An answer row that can't be
        this answer's (_answer_row) is an older form's, and the input box
        stands in."""
        if mark.kind != MARK_ANSWER:
            return self.terminal.anchor_line()
        line = self._answer_row(mark, live)
        if line is None:
            # the hook edge beat the row to the screen: the input box is
            # where it is about to print, until _place_waiting_answer (live)
            # or _recover_answers (a replay) finds the row itself. Only a
            # live mark waits: a replayed one's row is never coming, and a
            # later form's row must not be taken for it.
            if live:
                self._answer_wait = (mark.uid,
                                     time.monotonic() + _ANSWER_WAIT_S)
            return self.terminal.anchor_line()
        return line

    def _answer_row(self, mark, live: bool) -> int | None:
        """The newest "User answered" row near the bottom if it can be
        `mark`'s, else None. Not one another answer holds, and not one above
        a reply that ended before `mark` was minted: that row is an older
        turn's, like a restored screen's, which no answer mark holds. Live,
        the replies recovered from the transcript count too; in a replay
        their lines are the old view's, and only the reply marks placed so
        far stand in."""
        line = self.terminal.answer_echo_line()
        if line is None or line in self._answer_lines(mark.uid):
            return None
        ends = [self._reply_mark_lines[m.uid] for m in self.agent.reply_marks()
                if m.seq < mark.seq and m.uid in self._reply_mark_lines]
        if live:
            ends += [ln for ln, when in self._recovered_replies
                     if when < mark.ts]
        if ends and line <= max(ends):
            return None
        return line

    def _answer_lines(self, but: int) -> set:
        """Lines the answer marks other than uid `but` sit on."""
        return {self._mark_lines[m.uid] for m in self.agent.prompt_marks()
                if m.kind == MARK_ANSWER and m.uid != but
                and m.uid in self._mark_lines}

    def _place_waiting_answer(self) -> None:
        """Output arrived while an answer mark waits for its "User
        answered" row: move the mark onto the row once it is drawn. Gives
        up after _ANSWER_WAIT_S, leaving it on the input box line."""
        uid, deadline = self._answer_wait
        mark = next((m for m in self.agent.prompt_marks() if m.uid == uid),
                    None)
        if (time.monotonic() > deadline or uid not in self._mark_lines
                or mark is None):
            self._answer_wait = None
            return
        line = self._answer_row(mark, live=True)
        if line is None:
            return      # not printed yet: the newest row is an older form's
        self._answer_wait = None
        self._mark_lines[uid] = line
        self._refresh_marks()

    def _on_prompt_marks_changed(self) -> None:
        """A milestone was added or the set cleared. A typed prompt's line
        comes from the Enter that made it (_on_prompt_submitted, right after
        this). An answer's is placed here: it is minted off a hook edge,
        with no keystroke to carry one, and only the newest mark can be
        new."""
        if not self.is_pty:
            return
        marks = self.agent.prompt_marks()
        if (marks and marks[-1].kind == MARK_ANSWER
                and marks[-1].uid not in self._mark_lines):
            self._mark_lines[marks[-1].uid] = self._mark_anchor(marks[-1],
                                                                live=True)
        self._refresh_marks()

    def _on_prompt_submitted(self, text: str, abs_line: int) -> None:
        """A bare Enter in the terminal. Record it as a milestone unless the
        agent is parked on a question, where an Enter is an ANSWER (a menu
        selection, a plan approval) rather than a prompt of the user's own.
        `agent.is_waiting()` is the authoritative half of that guard -- it is
        hook-driven and fires before the tool even renders -- and the view adds
        the numbered-option reject for the classic menus."""
        # before that guard: a /clear answers a question by dropping it
        self.agent.note_clear_submitted(text)
        if self.agent.is_waiting():
            return
        mark = self.agent.note_prompt_submitted(text)
        if mark is not None:
            self._mark_lines[mark.uid] = abs_line
            self._refresh_marks()

    def _on_history_cleared(self) -> None:
        """The scrollback was wiped under us (ED 3 / a reset), so every
        milestone anchored into it is meaningless.

        It also re-arms the stamp check. Whatever the child draws next (a
        reprint, or a projection of this same stream) has none of the old
        stamps, and a check that had already finished would never look again.
        A real wipe drops this run's live marks too, so the transcript is read
        again: it is the only record of those replies left."""
        self._forget_mark_lines()
        if self._reprojecting:
            return      # same conversation: the agent keeps its marks
        self._recover_stale = True
        self.agent.clear_prompt_marks()
        self.agent.clear_reply_marks()

    def _on_reflow_started(self) -> None:
        """The child is reprinting this same conversation at the card's new
        size (TerminalView.reflowStarted), so every line a milestone pointed
        at is gone. The milestones are not: unlike a real wipe the agent keeps
        its marks, and _on_reflow_ended finds them in the reprint. The replies
        are read again so this run's ones are there to place too."""
        self._forget_mark_lines()
        self._recover_stale = True

    def _forget_mark_lines(self) -> None:
        """Drop every line this card placed a milestone on, live or recovered,
        and re-arm the stamp check. The milestones themselves stay."""
        self._mark_lines = {}
        self._recovered = []
        self._recovered_answers = []
        self._reply_mark_lines = {}
        self._recovered_replies = []
        self._recover_target = None
        self._recover_tries = _RECOVER_RESCAN_TRIES

    def _on_duplicate_rows(self, info: dict) -> None:
        """Doubled rows reached the scrollback live
        (TerminalView.duplicateRowsSeen): the agent logs it and saves the
        stream. A projection replays bytes the live view already judged, and
        starts mid-stream, so it reports nothing."""
        if self._reprojecting:
            return
        self.agent.note_render_dup(info)

    def _on_reflow_ended(self) -> None:
        """The reprint is in: place the milestones on it, as a projection
        does at its end. A replay that meets the marker places them itself
        once it is done (_replay_with_marks)."""
        if self._reprojecting:
            return
        rows = self._scrollback_rows()
        self._recover_marks(rows)
        self._recover_reply_marks(rows)
        self._refresh_marks()
        self._refresh_reply_marks()

    def _refresh_reply_marks(self) -> None:
        """Push the agent's reply-finished milestones to the view, in THIS
        view's coordinates -- same shape as _refresh_marks. The stamp text is
        formatted at REFRESH time (not capture time), so a reply from
        yesterday keeps reading as date-prefixed today rather than freezing
        whatever "same day" looked like the moment it was captured.

        Live marks and recovered ones are merged by ROW, and where both are
        the same reply the split is deliberate: the live mark keeps the row
        (it anchored the screen it was looking at) and the TRANSCRIPT supplies
        the time. Claude stamps every record it writes, whereas a live mark
        reads the wall clock at the settle -- a couple of seconds late at best,
        and flatly wrong for any settle that was not a reply at all. That
        makes a stray live stamp self-correcting: the next projection recovers
        the same reply and the recorded time replaces the observed one.

        "The same reply" is NEAREST ROW WITHIN _STAMP_MERGE_SLACK, not an exact
        match, and the difference is a stamp that contradicts itself. The two
        anchors agree on the ordinary screen, but they fall back to DIFFERENT
        rows when the row under Claude's turn footer is not blank: recovery
        takes the blank row above the footer, the live path takes the footer
        row itself. Requiring equality left both in the merge, so one reply
        wore two stamps a couple of rows apart reading different times -- and
        the live one, the one whose time is only an observation, is the one
        that renders, since a footer row usually has room at its right edge.
        Matching is greedy over the live marks in row order and each recovered
        reply is claimed at most once, so a recovered stamp can never be
        counted twice or absorb a neighbouring turn's."""
        if not self.is_pty:
            return
        if self._stamps_on_screen():
            # the normal screen's marks stay for when Codex goes back to it
            self._place_screen_stamps()
            return
        self.terminal.set_screen_stamps(None)
        by_uid = {m.uid: m for m in self.agent.reply_marks()}
        recovered = dict(self._recovered_replies)
        claimed: set[int] = set()
        merged: list[tuple[int, float]] = []
        for line, uid in sorted((ln, u) for u, ln in
                                self._reply_mark_lines.items() if u in by_uid):
            near = [r for r in recovered if r not in claimed
                    and abs(r - line) <= _STAMP_MERGE_SLACK]
            if near:
                match = min(near, key=lambda r: (abs(r - line), r))
                claimed.add(match)
                merged.append((line, recovered[match]))
            else:
                merged.append((line, by_uid[uid].ts))
        merged += [(line, when) for line, when in recovered.items()
                   if line not in claimed]
        self.terminal.set_reply_marks(
            sorted((line, _format_reply_stamp(when)) for line, when in merged))

    def _stamps_on_screen(self) -> bool:
        """Codex on the alternate screen, which it uses unless told not to:
        it scrolls the conversation itself, so no line there keeps its id."""
        return (self.is_pty and self.agent.spec.provider == "openai"
                and self.terminal.on_alt_screen())

    def _place_screen_stamps(self) -> None:
        """Stamp the finished replies a Codex card shows right now.

        A live mark is no use here. Its row means nothing once Codex scrolls,
        and it is minted by any Enter that is followed by quiet, which the
        Enter that picks a model in a menu is too: one card wore three stamps
        around its input box before its first reply had ended. Codex prints
        "Worked for 1s • 2:49 AM" under each finished reply, and its rollout
        says when each one ended, so a stamp goes under a footer whose time
        is a recorded reply's. Two days can share a time of day; then the
        reply's own last words above the footer decide, and if they can't,
        there is no stamp."""
        if not self._stamps_on_screen():
            return
        rows = self.terminal.screen_rows()
        clocks = [(r, clock) for r, clock in
                  enumerate(map(reply_footer_clock, rows)) if clock]
        stamps = []
        replies = (transcripts.codex_reply_times(self.agent.spec.session_id)
                   if clocks else [])
        top = 0     # where this footer's own turn can start: under the last one
        for row, clock in clocks:
            start, top = max(top, row - _FOOTER_REPLY_ROWS), row + 1
            found = [(when, text) for when, text in replies
                     if clock in _clock_times(when)]
            if len({_format_reply_stamp(when) for when, _ in found}) > 1:
                above = [_norm_reply_line(t) for t in rows[start:row]]
                found = [(when, text) for when, text in found
                         if (tail := _reply_tail(text))
                         and any(tail in t for t in above)]
            texts = {_format_reply_stamp(when) for when, _ in found}
            if len(texts) != 1:
                continue
            under = row + 1 < len(rows) and not rows[row + 1]
            stamps.append((row, rows[row], row + under, texts.pop()))
        self.terminal.set_screen_stamps(stamps)

    def _on_reply_mark_added(self) -> None:
        """A reply-finished milestone was recorded on the agent (or the set
        was cleared, e.g. a restart). Only the newest mark can ever have moved
        here, so the CARD only has to re-read the tail; every older mark keeps
        whatever line _replay_with_marks (or an earlier call here) gave it.

        The newest one is re-anchored on EVERY signal rather than only the
        first time it is seen, because a turn that settles again moves its own
        mark forward (see TerminalAgent.note_reply_settled) and the stamp has
        to follow it to where the reply actually ended. When the anchor cannot
        be found the mark keeps the row it already had, so a settle on an
        awkward screen never costs a stamp that was already placed."""
        if not self.is_pty:
            return
        marks = self.agent.reply_marks()
        if not marks:
            self._reply_mark_lines = {}
            self._refresh_reply_marks()
            return
        line = self.terminal.reply_anchor_line()
        if line is not None:
            self._reply_mark_lines[marks[-1].uid] = line
        self._refresh_reply_marks()

    def _place_overlay(self) -> None:
        if not self.is_pty:
            return
        self.boot.setGeometry(self.terminal.rect())
        self.sleep_screen.setGeometry(self.terminal.rect())
        # pinned to the right edge, full height. Because it is a CHILD of the
        # terminal it costs no columns: _apply_resize still derives the child's
        # width from terminal.width(), so nothing re-wraps.
        sb_w = self.scroll_bar.width()      # fixed by the widget itself
        self.scroll_bar.setGeometry(max(0, self.terminal.width() - sb_w), 0,
                                    sb_w, self.terminal.height())
        self.find_bar.place()
        held = getattr(self, "_overlay_held", False)
        if self._overlay_compact:  # a full-width strip along the bottom edge,
            h = 24                 # so the conversation above stays readable
            if held:               # ...as tall as a hold's reason needs
                h = max(h, self.overlay.heightForWidth(self.terminal.width()))
            h = min(h, self.terminal.height())
            self.overlay.setGeometry(0, max(0, self.terminal.height() - h),
                                     self.terminal.width(), h)
            return
        w = min(480 if held else 320, max(220, self.terminal.width() - 40))
        h = 64
        if held:
            h = min(max(h, self.overlay.heightForWidth(w) + 8),
                    max(64, self.terminal.height() - 16))
        self.overlay.setGeometry((self.terminal.width() - w) // 2,
                                 (self.terminal.height() - h) // 2, w, h)

    def _open_find(self) -> None:
        """Ctrl+F in the terminal. Text selected there becomes the query."""
        self.find_bar.open(self.terminal.selected_text(unwrap=False))

    def _on_scroll_value(self, value: int) -> None:
        self._follow = value >= self.console.verticalScrollBar().maximum()

    def _on_scroll_range(self, _min: int, _max: int) -> None:
        # geometry changes (retile, resize, sidebar toggle) grow the range
        # without moving the value — keep following if we were following
        if self._follow:
            sb = self.console.verticalScrollBar()
            sb.setValue(sb.maximum())

    def set_focused(self, focused: bool) -> None:
        if self.property("focused") != focused:
            self.setProperty("focused", focused)
            repolish(self)

    def set_maximized(self, on: bool) -> None:
        # the SAME button toggles between Maximize and Restore down — the page
        # owns the actual solo state; this only reflects it in the icon/tooltip
        self.btn_max.set_restored(on)
        self.btn_max.setToolTip("Restore down" if on
                                else "Maximize (focus this agent)")
        self.btn_max.setAccessibleName("Restore down" if on else "Maximize")

    def _on_close_clicked(self) -> None:
        self.closeRequested.emit(self.agent.id)

    def _submit(self) -> None:
        text = self.input.text()
        if not text.strip():
            return
        self._history.append(text)
        self._hist_idx = len(self._history)
        self.input.clear()
        self.agent.send_command(text)

    def _history_step(self, delta: int) -> None:
        if not self._history:
            return
        if self._hist_idx == len(self._history) and delta < 0:
            self._draft = self.input.text()  # stash the in-progress command
        self._hist_idx = max(0, min(len(self._history), self._hist_idx + delta))
        self.input.setText(self._history[self._hist_idx]
                           if self._hist_idx < len(self._history)
                           else self._draft)

    # ------------------------------------------------------------- status ---

    def _on_activity(self, busy: bool) -> None:
        self._on_status(self.agent.status)
        if not busy:
            self._rescan_recovery()

    def _rescan_recovery(self) -> None:
        """Make sure the newest finished reply of this conversation has its
        stamp, once the terminal has gone quiet. The same scan finds the
        prompt dots of a conversation reprinted after the card was built.

        Milestone recovery normally rides a PROJECTION (_rerender_restored on a
        card build, _reproject_on_size when a snapshot changes width), which
        is the right place for it: the scan has to run against the screen the
        marks will be drawn on. The launch autostart has neither. `drop_restored_screen`
        cancels the settled-size projection for every agent it is about to
        start (that snapshot is the previous run's screen, hard-wrapped for a
        width nothing can reflow), and `_reproject_on_size` bails while the
        history is still empty -- which it is, because `settle_layout` sizes
        the card BEFORE the child is spawned. So the only projection a restored
        RUNNING card gets is the constructor's, and that runs before the child
        has printed a single byte.

        The conversation then arrives seconds later, reprinted by `--resume`,
        with nothing left to scan it. Every stamp and every prompt dot in a
        reopened hive was therefore missing -- which went unnoticed only
        because a phantom live mark used to appear on the last reply instead,
        stamped with the launch time (see TerminalAgent._note_submit). Fixing
        that revealed this.

        The newest reply of a reopened conversation still came back unstamped
        (live-reported on 0.38.1: a reply finished at 02:58, AI Hive restarted
        at 03:01, the reply sat there with no stamp), for three reasons:

        * This ran only on the agent's busy -> idle edge, and output that
          never lights the pulse never makes one: a redraw within
          RESIZE_REDRAW_S of a resize, or anything inside the INPUT_ECHO_S
          window of a keystroke. A reprint that arrived that way was never
          scanned. The card's own quiet timer (STAMP_CHECK_MS, restarted by
          every chunk) runs it now, and the busy edge still does too.
        * It stopped at the first scan that found ANYTHING, a prompt
          included. A reprint that pauses partway settles in between, the
          older turns are found, and the newest reply, the one the user
          looks at, landed after the check had closed for good. It now keeps
          going until THAT reply has its stamp.
        * A wipe dropped every stamp and nothing looked again. It re-arms
          the check now (_on_history_cleared).

        The replies are read again only when this run's newest live mark
        has no row on this card (its settle found no anchor), at most
        _RECOVER_RESCAN_TRIES times for that mark once its reply is placed,
        after a wipe, or when the last read ran mid-turn. Every other reply
        the card shows already came from the transcript, and a turn whose
        live mark anchored needs nothing more. Nothing is read or scanned
        while a submitted turn is open, since a reply that has not ended
        would be stamped at its last pause. The turn's end restarts the
        timer (TerminalAgent.turn_closed), and a turn that ends only by
        TURN_QUIET_S of quiet, which emits nothing, by _turn_wait_timer.

        The target is the newest reply whose last line is long enough to
        find on screen (_reply_tail). A reply ending on "Done." can never
        be placed, and aiming at it spent the whole budget on the first
        quiet spell, before a --resume reprint had even arrived.

        Bounded, because the scan is MEASURED at ~35 ms over a full 2000-row
        history: each newest reply gets _RECOVER_RESCAN_TRIES quiet spells.
        A reply that is still unplaced after them gets one STAMP-MISS line in
        session.log saying what the scan saw, so a missing stamp has a cause
        on record instead of a guess."""
        self._stamp_timer.stop()
        self._turn_wait_timer.stop()
        if not self.is_pty or self.agent.spec.provider not in _RECOVERABLE:
            return
        if self._stamps_on_screen():
            # the footer can be drawn before the rollout records the reply
            self._place_screen_stamps()
            return
        left = self.agent.turn_pending_left()
        if left > 0:
            self._turn_wait_timer.start(int(left * 1000) + STAMP_CHECK_MS)
            return
        marks = self.agent.reply_marks()
        uid = marks[-1].uid if marks else None
        fresh = uid is not None and uid not in self._reply_mark_lines
        if fresh:
            spent = self._fresh_reads[1] if self._fresh_reads[0] == uid else 0
            fresh = (self._recover_tries > 0
                     or spent < _RECOVER_RESCAN_TRIES)
            if fresh:
                self._fresh_reads = (uid, spent + 1)
        self._load_recovery(fresh_replies=fresh)
        replies = [r for r in self._recover_replies if _reply_tail(r[1])]
        if not replies and not self._recover_prompts:
            return
        target = replies[-1][0] if replies else None
        if target != self._recover_target:
            self._recover_target = target
            self._recover_tries = _RECOVER_RESCAN_TRIES
        if self._recover_tries <= 0:
            return
        if self._recovery_done(target):
            self._recover_tries = 0
            return
        self._recover_tries -= 1
        rows = self._scrollback_rows()
        self._recover_marks(rows)
        self._recover_reply_marks(rows)
        self._refresh_marks()
        self._refresh_reply_marks()
        if self._recovery_done(target):
            self._recover_tries = 0
        elif target is not None and self._recover_tries == 0:
            self._audit_stamp_miss(replies[-1], rows)

    def _recovery_done(self, target: float | None) -> bool:
        """Has the scan placed the newest reply? With no reply to place,
        finding the prompts is all there is."""
        if target is None:
            return bool(self._recovered)
        return any(when == target for _, when in self._recovered_replies)

    def _audit_stamp_miss(self, reply: tuple[float, str], rows) -> None:
        """One session.log line for a newest reply the checks could not place.
        `hits` is how many rows hold the reply's closing text: none means it
        is not on screen in that form, some means the rows around it are
        not the shape _reply_end_row accepts."""
        audit = getattr(self.agent, "audit", None)
        misses = getattr(self.agent, "stamp_misses", None)
        when, text = reply
        key = (self.agent.spec.session_id, when)
        if audit is None or misses is None or key in misses:
            return
        misses.add(key)
        tail = _reply_tail(text)
        _oldest, raw = rows
        hits = sum(1 for t in raw if tail and tail in _norm_reply_line(t))
        try:
            finished = datetime.datetime.fromtimestamp(when)
            audit(f"STAMP-MISS agent={self.agent.spec.name!r} "
                  f"reply={finished:%Y-%m-%d %H:%M:%S} tail={tail!a} "
                  f"hits={hits} rows={len(raw)}")
        except Exception:
            pass    # forensics must never break the view they observe

    def _on_status(self, status: AgentStatus) -> None:
        busy = bool(getattr(self.agent, "is_busy", lambda: False)())
        asleep = self.agent.is_asleep()
        state = "busy" if (busy and status is AgentStatus.RUNNING) else _GLYPH_STATE.get(status, "idle")
        if asleep:
            state = "asleep"
        self.glyph.setProperty("state", state)
        repolish(self.glyph)
        running = status in (AgentStatus.STARTING, AgentStatus.RUNNING)
        exit_info = self.agent.worker.exit_info
        tip = "working…" if (busy and status is AgentStatus.RUNNING) else f"{status.value}"
        if asleep:
            tip = "asleep to free memory, click the card to resume"
        elif exit_info and not running:
            tip += f" (code {exit_info[0]})"
        self.glyph.setToolTip(tip)
        if self.header_tools.is_open():
            self._refresh_actions()

        # A start that RESUMES a conversation reprints that whole conversation
        # itself, so the snapshot underneath it is a duplicate — and one
        # hard-wrapped for whatever width the card had in the PREVIOUS session,
        # which nothing downstream can reflow. That is the same half-width
        # scrollback `MainWindow.settle_layout` exists to prevent, arriving by
        # the one door the launch autostart does not cover: a stopped card the
        # user wakes with a keystroke. `spec.resume` is still readable here —
        # `start()` clears it just after the worker launches (see
        # `_begin_boot_veil`). A plain pty shell reprints nothing, so its
        # conversation is kept and scrolls up as a real terminal's would.
        if self.is_pty and running and (self._pending_replay
                                        or self.agent.spec.resume):
            self.drop_restored_screen()

        if self.is_pty:  # stopped terminal shows the wake banner, never black
            # a Restart passes through STOPPING, the exit and IDLE on its way
            # to the new child; the veil owns all of them (_on_restart_clicked)
            restarting = self._restarting and not running
            # a start held for the agent's new lane folder is a boot that has
            # not reached the child yet: same loader, never the banner
            awaiting = self._awaiting_start()
            # an agent asleep to free memory has its own screen instead
            self.overlay.setVisible(not running and not restarting
                                    and not awaiting and not asleep
                                    and status is not AgentStatus.STOPPING)
            if not running and not restarting and not awaiting \
                    and not asleep:
                self._refresh_overlay()
                self.overlay.raise_()
            self._refresh_sleep_screen()
            if self._wake_pending and not self.agent.is_running():
                # a wake asked for while the sleep's child was exiting
                self._wake_pending = False
                if self.agent.is_asleep():
                    QTimer.singleShot(0, self, self._resume_from_sleep)
            if not running:
                self._boot_lifted = False    # the next child boots veiled
            # a booting child and a stopped one are mutually exclusive states,
            # and the wake banner owns the stopped one
            if running and not self.agent.prompt_ready():
                if not self._boot_lifted:
                    self._begin_boot_veil()
            elif awaiting:
                self._begin_boot_veil()
            elif restarting:
                QTimer.singleShot(0, self, self._settle_restart)
            elif not running and not self._boot_seed:
                # a RESTORED card that stays stopped keeps the veil until its
                # settled-width projection lands (_rerender_restored); the
                # wake banner owns the state only once there is something
                # readable under it
                self._dismiss_boot_veil()

        if status is AgentStatus.STARTING:
            self._parsers = {}  # fresh session: never inherit stale carry
        elif status in _ENDED:
            for stream, parser in self._parsers.items():
                segments = parser.flush()  # render text held mid-escape
                if segments:
                    self._insert_segments(segments,
                                          stderr=(stream == "stderr"))

    # ---------------------------------------------------------- rendering ---

    def _replay_log(self) -> None:
        for stream, text in list(self.agent.log):
            self._on_segment(stream, text)

    def _on_segment(self, stream: str, text: str) -> None:
        if stream == STREAM_INPUT:
            segments = [(INPUT_STYLE, text)]
        elif stream == STREAM_SYSTEM:
            segments = [(SYSTEM_STYLE, text)]
        else:
            parser = self._parsers.setdefault(stream, AnsiSgrParser())
            segments = parser.feed(text)
        if segments:
            self._insert_segments(segments, stderr=(stream == "stderr"))

    def _fmt(self, style: CharStyle, stderr: bool) -> QTextCharFormat:
        key = (style, stderr)
        fmt = self._fmt_cache.get(key)
        if fmt is not None:
            return fmt
        fmt = QTextCharFormat()
        default_fg = Palette.RED if stderr else Palette.CONSOLE_FG
        fg = style.fg or default_fg
        bg = style.bg
        if style.reverse:
            fg, bg = (bg or Palette.BG_CONSOLE), (style.fg or default_fg)
        fmt.setForeground(QColor(fg))
        if bg:
            fmt.setBackground(QColor(bg))
        if style.bold:
            fmt.setFontWeight(700)
        if style.italic:
            fmt.setFontItalic(True)
        if style.underline:
            fmt.setFontUnderline(True)
        self._fmt_cache[key] = fmt
        return fmt

    def _insert_segments(self, segments, stderr: bool = False) -> None:
        cursor = QTextCursor(self.console.document())
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.beginEditBlock()
        try:
            newline_fmt = QTextCharFormat()
            for style, text in segments:
                fmt = self._fmt(style, stderr)
                pos = 0
                for m in _LINE_BREAKS.finditer(text):
                    chunk = text[pos:m.start()]
                    if chunk:
                        self._insert_chunk(cursor, chunk, fmt)
                    if m.group(0) == "\n":
                        self._cr_pending = False
                        cursor.insertText("\n", newline_fmt)
                    else:  # lone \r: next text overwrites the current line
                        self._cr_pending = True
                    pos = m.end()
                rest = text[pos:]
                if rest:
                    self._insert_chunk(cursor, rest, fmt)
        finally:
            cursor.endEditBlock()

        # log-viewer convention: follow output unless the user scrolled up
        if self._follow:
            sb = self.console.verticalScrollBar()
            sb.setValue(sb.maximum())

    def _insert_chunk(self, cursor: QTextCursor, chunk: str,
                      fmt: QTextCharFormat) -> None:
        if self._cr_pending:
            cursor.movePosition(QTextCursor.MoveOperation.End)
            cursor.movePosition(QTextCursor.MoveOperation.StartOfBlock,
                                QTextCursor.MoveMode.KeepAnchor)
            cursor.removeSelectedText()
            self._cr_pending = False
        cursor.insertText(chunk, fmt)
