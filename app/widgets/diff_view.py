"""The lane chip's View changes window: what a laned agent's work changed,
laid out like GitHub's "Files changed".

Shows `lanes.lane_diff`: the lane's commits over its base (the same
`<base>...HEAD` range `aihive-review --base` reviews, so the user reads what
was reviewed and what would ship), then anything not committed yet, then
files not added to git. Read-only on purpose: it is for looking, the agent
and the integrator do the changing.

A folder tree on the left (`DiffTree`), every file's diff stacked on the
right (`DiffCanvas`), one card per file: line numbers, tinted lines with the
changed words stronger, syntax colours, a header that stays on top while its
file is read, collapses it, and marks it viewed. Unified or side by side.

THE CANVAS paints itself and draws only the rows on screen, so a diff of
100,000 lines scrolls like a small one. Text sits on a cell grid (a wide
character takes two, as in the terminal cards), which is what wrapping,
selecting and highlighting all count in. It takes its font in code: the app
stylesheet's `*` rule overrides a widget's own font, and the text box that
was here before showed code in Segoe UI because of it. Files past
AUTO_LOAD_CHARS wait behind a click.

"Viewed" is kept with the patch it was ticked on, in a dict MainWindow
holds per agent: it survives closing the window and reading the lane again,
and clears itself when that file changes. It is not saved in the session.

MainWindow opens the window at once in its loading state and fills it when
the LaneOps job that reads the diff comes back (`set_diff` / `set_error`).
One window per agent, reused: opening it again reads the lane again and
keeps the place.
"""

from __future__ import annotations

import html
from bisect import bisect_right
from itertools import accumulate

from PySide6.QtCore import (QEvent, QPointF, QRect, QRectF, QSize, Qt, QTimer,
                            Signal)
from PySide6.QtGui import (QColor, QFont, QFontMetrics, QFontMetricsF,
                           QGuiApplication, QKeySequence, QPainter,
                           QPainterPath, QPen, QShortcut)
from PySide6.QtWidgets import (QAbstractItemView, QAbstractScrollArea, QFrame,
                               QHBoxLayout, QLabel, QLineEdit, QMenu,
                               QPushButton, QSplitter, QStyle,
                               QStyledItemDelegate, QToolButton, QTreeWidget,
                               QTreeWidgetItem, QVBoxLayout, QWidget)

from .. import code_lexer, diff_model, grapheme_cells, ui_theme
from ..ui_theme import Palette
from .usage_history_dialog import Segmented

# what is laid out by itself: one file, and all of them together
AUTO_LOAD_CHARS = 1_500_000
AUTO_LOAD_TOTAL = 8_000_000
FIND_MAX = 5000

SectionRole = Qt.ItemDataRole.UserRole + 1     # a file's index in sections

MARGIN, GAP, HEAD_H, TITLE_H, HUNK_PAD, NOTE_H = 12, 14, 38, 34, 8, 44
STATUS_WORD = {"A": "Added", "D": "Deleted", "R": "Renamed", "M": "Modified"}


def _mix(back: str, ink: str, alpha: float) -> QColor:
    b, i = QColor(back), QColor(ink)
    return QColor(*(round(x + (y - x) * alpha) for x, y in (
        (b.red(), i.red()), (b.green(), i.green()), (b.blue(), i.blue()))))


class Colors:
    """Every colour of the canvas, from the active skin. Built again when
    the stylesheet changes."""

    def __init__(self):
        p, bg = Palette, Palette.BG_CONSOLE
        ansi = ui_theme.ANSI_16
        self.page = QColor(p.BG_ROOT)
        self.code = QColor(bg)
        self.head = QColor(p.BG_PANEL)
        self.head_hover = QColor(p.BG_HOVER)
        self.border = QColor(p.BORDER)
        self.text = QColor(p.TEXT)
        self.dim = QColor(p.TEXT_DIM)
        self.faint = QColor(p.TEXT_FAINT)
        self.ink = QColor(p.CONSOLE_FG)
        self.accent = QColor(p.ACCENT_GOLD)
        self.green, self.red = QColor(p.GREEN), QColor(p.RED)
        self.line = {"+": _mix(bg, p.GREEN, .15), "-": _mix(bg, p.RED, .15)}
        self.gutter = {"+": _mix(bg, p.GREEN, .28), "-": _mix(bg, p.RED, .28)}
        self.word = {"+": _mix(bg, p.GREEN, .42), "-": _mix(bg, p.RED, .45)}
        self.empty = _mix(bg, p.TEXT_DIM, .07)
        self.hunk = _mix(bg, p.ACCENT_GOLD, .10)
        self.find = QColor(p.YELLOW)
        self.find.setAlphaF(.24)
        self.find_now = QColor(p.YELLOW)
        self.find_now.setAlphaF(.38)
        self.find_edge = QColor(p.ACCENT_ORANGE)
        self.select = QColor(p.SELECTION)
        self.select.setAlphaF(.45)
        self.status = {"A": self.green, "D": self.red, "M": QColor(p.YELLOW),
                       "R": QColor(ansi[4])}
        self.syntax = {
            code_lexer.KEYWORD: QColor(ansi[5]),
            code_lexer.STRING: QColor(ansi[3]),
            code_lexer.COMMENT: QColor(p.TEXT_DIM),
            code_lexer.NUMBER: QColor(ansi[4]),
            code_lexer.CALL: QColor(ansi[6]),
            code_lexer.NAME: QColor(ansi[12]),
        }


# ---------------------------------------------------------- the cell grid ---

def cell_map(text: str) -> tuple:
    """For text with more than ASCII in it: the cell each character starts
    at (one more entry for the end), and where each cluster starts."""
    cells, starts, at = [], [], 0
    start = 0
    for i, ch in enumerate(text):
        if i and (ord(ch) >= 0x300
                  and grapheme_cells.joins(text[start:i], ch)):
            cells.append(cells[start])
            at = cells[start] + grapheme_cells.cluster_width(
                text[start:i + 1])
            continue
        start = i
        starts.append(i)
        cells.append(at)
        at += 1 if ord(ch) < 0x300 else grapheme_cells.cluster_width(ch)
    cells.append(at)
    return cells, starts


def wrap_points(text: str, cols: int, cells=None) -> tuple:
    """Where each screen row of `text` starts, broken after a space when
    one is in the row's second half."""
    n = len(text)
    if (cells[-1] if cells else n) <= cols:
        return (0,)
    out, at = [0], 0
    while True:
        if cells is None:
            stop = at + cols
        else:
            stop = bisect_right(cells, cells[at] + cols) - 1
            # never between the characters of one cluster
            while stop > at + 1 and stop < n and cells[stop] == cells[stop - 1]:
                stop -= 1
            stop = max(stop, at + 1)
        if stop >= n:
            return tuple(out)
        space = text.rfind(" ", at + (stop - at) // 2, stop)
        at = space + 1 if space > at else stop
        out.append(at)


class Section:
    """One file's card."""

    def __init__(self, file, group: str, budget: int):
        self.file = file
        self.group = group
        self.key = (group, file.path)
        self.lang = code_lexer.language(file.path)
        self.status = "A" if group == "new" else diff_model.patch_status(
            file.patch, file.old_path)
        self.diff = None
        self.viewed = False
        self.collapsed = False
        self.rows: list = []        # (kind, hunk, left, right)
        self.tops = [0]             # each row's top, and the body's height
        self.laid = None            # the layout the rows are for
        self.top = 0                # the header's top on the canvas
        if file.patch and len(file.patch) <= min(AUTO_LOAD_CHARS, budget):
            self.load()

    def load(self) -> None:
        if self.diff is None and self.file.patch:
            self.diff = diff_model.parse_patch(self.file.patch,
                                               self.file.old_path)

    @property
    def note(self) -> str:
        """What the body says when there are no lines to show."""
        if not self.file.patch:
            return ("This file's changes are too large to show, or could "
                    "not be read.")
        if self.diff is None:
            f = self.file
            return (f"Large diff ({(f.added or 0) + (f.removed or 0):,} "
                    f"changed lines). Click to show it.")
        return self.diff.note

    @property
    def body_height(self) -> int:
        return 0 if self.collapsed else self.tops[-1]

    @property
    def bottom(self) -> int:
        return self.top + HEAD_H + self.body_height


class DiffCanvas(QAbstractScrollArea):
    """Every file's diff, stacked and painted. Positions in the text are
    (section, row, side, column): `side` is 0 for the left half and 1 for
    the right (always 1 in the unified view), `column` counts characters of
    the shown text."""

    currentChanged = Signal(int)        # the section at the top of the view
    viewedChanged = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("DiffCanvas")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.viewport().setMouseTracking(True)
        self.sections: list = []
        self.titles: dict = {}          # section index -> its group's title
        self.message = ""
        self.split = False
        self.anchor = self.caret = None         # the selection
        self.matches: list = []         # (section, hunk, line, start, end)
        self.match_at = -1
        self._found: dict = {}          # (section, hunk, line) -> [(s, e)]
        self._cells: dict = {}
        self._current = -1
        self._hover = None
        self._drag_pos = None
        self._drag = QTimer(self)
        self._drag.setInterval(40)
        self._drag.timeout.connect(self._drag_scroll)
        self.colors = Colors()
        self._measure()
        self.verticalScrollBar().valueChanged.connect(self._scrolled)

    # ----------------------------------------------------------- content ---

    def set_sections(self, sections: list, titles: dict,
                     message: str = "") -> None:
        self.sections, self.titles, self.message = sections, titles, message
        self.anchor = self.caret = None
        self._cells.clear()
        self._hover = None
        self._current = -1
        self.set_matches([])
        self.relayout()
        self.verticalScrollBar().setValue(0)
        self._scrolled()

    def set_split(self, on: bool) -> None:
        if on == self.split:
            return
        place = self.place()
        self.split = on
        self.anchor = self.caret = None
        self.relayout()
        self.go_to(place)

    def place(self):
        """The spot at the top of the view, for `go_to` after the layout
        changed: (section key, hunk, line) or None."""
        y = self.verticalScrollBar().value()
        i = self._section_at(y + HEAD_H)
        if i is None or y <= 0:
            return None
        s = self.sections[i]
        if s.collapsed or y <= s.top:
            return s.key, None, None
        r = self._row_at(s, y + HEAD_H - s.top - HEAD_H)
        _kind, hunk, left, right = s.rows[r]
        return s.key, hunk, right if right is not None else left

    def go_to(self, place) -> None:
        if place is None:
            return
        key, hunk, line = place
        for i, s in enumerate(self.sections):
            if s.key != key:
                continue
            y = s.top
            if hunk is not None and not s.collapsed:
                r = self._row_of(s, hunk, line)
                if r is not None:
                    y = s.top + s.tops[r]
            self.verticalScrollBar().setValue(y)
            return

    def jump(self, index: int) -> None:
        """Put a file's header at the top of the view."""
        if 0 <= index < len(self.sections):
            s = self.sections[index]
            self.verticalScrollBar().setValue(s.top)
            # near the end the file can't reach the top; it is still the
            # one the user picked
            self._set_current(index)

    def load(self, index: int) -> None:
        s = self.sections[index]
        s.load()
        s.laid = None
        self.relayout()

    def set_collapsed(self, index: int, on: bool) -> None:
        s = self.sections[index]
        if s.collapsed == on:
            return
        bar = self.verticalScrollBar()
        pinned = bar.value() > s.top
        s.collapsed = on
        self.relayout()
        if on and pinned:
            bar.setValue(s.top)     # else the view lands in a later file

    def set_all_collapsed(self, on: bool) -> None:
        index = max(self._current, 0)
        for s in self.sections:
            s.collapsed = on
        self.relayout()
        self.jump(index)

    def set_viewed(self, index: int, on: bool) -> None:
        self.sections[index].viewed = on
        self.set_collapsed(index, on)
        self.viewport().update()
        self.viewedChanged.emit()

    # ------------------------------------------------------------ layout ---

    def _measure(self) -> None:
        font = QFont()
        font.setFamilies(ui_theme.terminal_font_families())
        font.setStyleHint(QFont.StyleHint.Monospace)
        font.setPixelSize(ui_theme.CONSOLE_FONT_PX)
        self.code_font = font
        fm = QFontMetricsF(font)
        self.cw = fm.horizontalAdvance("0" * 100) / 100 or 1.0
        self.lh = int(fm.height() * 1.25 + 0.5)
        self.base = (self.lh - fm.height()) / 2 + fm.ascent()

    def _digits(self, s: Section) -> int:
        return max(4, len(str(s.diff.max_line if s.diff else 0)))

    def _columns(self, s: Section) -> tuple:
        """((number x's, text x, right edge) of the left half or None, the
        same of the right half). Text starts after the +/- sign."""
        left, right = MARGIN, max(self.viewport().width() - MARGIN,
                                  MARGIN + 200)
        num = int((self._digits(s) + 2) * self.cw)
        sign = int(2 * self.cw)
        if not self.split:
            return None, ((left, left + num), left + 2 * num + sign, right)
        mid = (left + right) // 2
        return (((left,), left + num + sign, mid),
                ((mid,), mid + num + sign, right))

    def _num_w(self, s: Section) -> int:
        return int((self._digits(s) + 2) * self.cw)

    def _cols(self, s: Section) -> int:
        _l, (_n, x, edge) = self._columns(s)
        return max(10, int((edge - x - 6) / self.cw))

    def _cell_map(self, text: str):
        """None for ASCII, whose cells are its characters."""
        if text.isascii():
            return None
        got = self._cells.get(text)
        if got is None:
            if len(self._cells) > 20000:
                self._cells.clear()
            got = self._cells[text] = cell_map(text)
        return got

    def _wraps(self, text: str, cols: int) -> tuple:
        if len(text) <= cols and text.isascii():
            return (0,)
        cmap = self._cell_map(text)
        return wrap_points(text, cols, cmap[0] if cmap else None)

    def _lay_section(self, s: Section) -> None:
        cols = self._cols(s)
        want = (self.split, cols, self.lh)
        if s.laid == want:
            return
        s.laid = want
        rows, heights, lh = [], [], self.lh
        if s.note:
            rows.append(("note", 0, None, None))
            heights.append(NOTE_H)
        else:
            for h, hunk in enumerate(s.diff.hunks):
                rows.append(("hunk", h, None, None))
                heights.append(lh + HUNK_PAD)
                lines = hunk.lines
                tall = [1 if len(x.text) <= cols and x.text.isascii()
                        else len(self._wraps(x.text, cols)) for x in lines]
                if self.split:
                    for a, b in hunk.split_rows():
                        rows.append(("line", h, a, b))
                        heights.append(lh * max(
                            tall[a] if a is not None else 1,
                            tall[b] if b is not None else 1))
                else:
                    rows += [("line", h, None, i) for i in range(len(lines))]
                    heights += [lh * t for t in tall]
        s.rows = rows
        s.tops = [0, *accumulate(heights)]

    def relayout(self) -> None:
        y = 0
        for i, s in enumerate(self.sections):
            self._lay_section(s)
            y += TITLE_H if i in self.titles else GAP
            s.top = y
            y = s.bottom
        self._tops = [s.top for s in self.sections]
        page = self.viewport().height()
        bar = self.verticalScrollBar()
        bar.setPageStep(page)
        bar.setSingleStep(self.lh * 3)
        bar.setRange(0, max(0, y + GAP - page) if self.sections else 0)
        self.viewport().update()

    def _section_at(self, y: int):
        """The section whose header or body is at canvas `y`, or the one
        before the gap there. None above the first."""
        i = bisect_right(self._tops, y) - 1 if self.sections else -1
        return i if i >= 0 else (0 if self.sections else None)

    @staticmethod
    def _row_at(s: Section, y: float) -> int:
        """The row at `y` of the section's body, clamped to its rows."""
        return min(max(bisect_right(s.tops, y) - 1, 0), len(s.rows) - 1)

    @staticmethod
    def _row_of(s: Section, hunk: int, line):
        for r, (kind, h, left, right) in enumerate(s.rows):
            if h == hunk and (line is None if kind == "hunk" else
                              line is not None and line in (left, right)):
                return r
        return None

    def resizeEvent(self, event) -> None:
        place = self.place()
        self.relayout()
        self.go_to(place)
        super().resizeEvent(event)

    def changeEvent(self, event) -> None:
        if event.type() in (QEvent.Type.StyleChange, QEvent.Type.FontChange) \
                and hasattr(self, "colors"):
            self.colors = Colors()
            place = self.place()
            self._measure()
            self.relayout()
            self.go_to(place)
        super().changeEvent(event)

    def _scrolled(self, _value: int = 0) -> None:
        self.viewport().update()
        i = self._section_at(self.verticalScrollBar().value() + HEAD_H)
        self._set_current(-1 if i is None else i)

    def _set_current(self, index: int) -> None:
        if index != self._current:
            self._current = index
            self.currentChanged.emit(index)

    # ---------------------------------------------------------- painting ---

    def paintEvent(self, _event) -> None:
        p = QPainter(self.viewport())
        c = self.colors
        vw, vh = self.viewport().width(), self.viewport().height()
        p.fillRect(0, 0, vw, vh, c.page)
        if not self.sections:
            p.setPen(c.dim)
            p.drawText(QRect(24, 0, vw - 48, vh),
                       Qt.AlignmentFlag.AlignCenter
                       | Qt.TextFlag.TextWordWrap, self.message)
            return
        off = self.verticalScrollBar().value()
        first = self._section_at(off)
        for i in range(first, len(self.sections)):
            s = self.sections[i]
            if s.top - TITLE_H > off + vh:
                break
            if i in self.titles:
                self._paint_title(p, i, s.top - TITLE_H - off, vw)
            if s.bottom < off:
                continue
            if not s.collapsed:
                self._paint_body(p, i, s, off, vh)
            p.setPen(c.border)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRect(MARGIN, s.top - off, vw - 2 * MARGIN - 1,
                       s.bottom - s.top - 1)
        # headers last: the one being read stays on top of its lines
        for i in range(first, len(self.sections)):
            if self.sections[i].top > off + vh:
                break
            self._paint_header(p, i, self._head_y(i, off), vw)

    def _head_y(self, i: int, off: int) -> int:
        """A header's y in the view: pinned to the top while its body
        scrolls under it, pushed out by the body's end."""
        s = self.sections[i]
        y = s.top - off
        return y if y >= 0 else min(0, s.bottom - HEAD_H - off)

    def _paint_title(self, p, i: int, y: int, vw: int) -> None:
        font = QFont(self.font())
        font.setBold(True)
        p.setFont(font)
        p.setPen(self.colors.accent)
        p.drawText(QRect(MARGIN, y, vw - 2 * MARGIN, TITLE_H),
                   Qt.AlignmentFlag.AlignVCenter, self.titles[i])

    def _head_parts(self, i: int, y: int) -> dict:
        """Where a header's clickable parts are, for painting and clicks."""
        right = self.viewport().width() - MARGIN - 12
        text_w = QFontMetrics(self.font()).horizontalAdvance("Viewed")
        viewed = QRect(right - text_w - 22, y, text_w + 22, HEAD_H)
        return {"viewed": viewed,
                "head": QRect(MARGIN, y, right + 12 - MARGIN, HEAD_H)}

    def _paint_header(self, p, i: int, y: int, vw: int) -> None:
        c, s = self.colors, self.sections[i]
        f = s.file
        parts = self._head_parts(i, y)
        head = parts["head"]
        if y + HEAD_H <= 0:
            return
        hover = self._hover == ("head", i)
        p.fillRect(head, c.head_hover if hover else c.head)
        p.setPen(c.border)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRect(head.adjusted(0, 0, -1, -1))
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        mid = y + HEAD_H / 2
        # chevron
        x = MARGIN + 12
        p.setPen(QPen(c.dim, 1.6))
        arrow = QPainterPath()
        if s.collapsed:
            arrow.moveTo(x + 2, mid - 4)
            arrow.lineTo(x + 6, mid)
            arrow.lineTo(x + 2, mid + 4)
        else:
            arrow.moveTo(x, mid - 2)
            arrow.lineTo(x + 4, mid + 2)
            arrow.lineTo(x + 8, mid - 2)
        p.drawPath(arrow)
        # viewed
        box = QRectF(parts["viewed"].x(), mid - 7, 14, 14)
        p.setPen(QPen(c.accent if s.viewed else c.dim, 1))
        p.setBrush(c.accent if s.viewed else c.code)
        p.drawRoundedRect(box, 3, 3)
        if s.viewed:
            p.setPen(QPen(c.head, 2))
            tick = QPainterPath(QPointF(box.x() + 3, mid))
            tick.lineTo(box.x() + 6, mid + 3)
            tick.lineTo(box.x() + 11, mid - 4)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawPath(tick)
        p.setFont(self.font())
        fm = QFontMetrics(self.font())
        p.setPen(c.text if self._hover == ("viewed", i) else c.dim)
        p.drawText(parts["viewed"].adjusted(20, 0, 4, 0),
                   Qt.AlignmentFlag.AlignVCenter, "Viewed")
        # five squares, then the counts, right to left
        right = parts["viewed"].x() - 16
        if f.added is not None:
            total = (f.added + f.removed) or 1
            plus = round(5 * f.added / total)
            minus = round(5 * f.removed / total)
            if f.added and not plus:
                plus, minus = 1, 4
            if f.removed and not minus:
                plus, minus = 4, 1
            p.setPen(Qt.PenStyle.NoPen)
            for k in range(5):
                p.setBrush(c.green if k < plus else
                           c.red if k < min(plus + minus, 5) else c.border)
                p.drawRect(QRectF(right - 49 + k * 10, mid - 4, 8, 8))
            right -= 58
            for text, ink in ((f"-{f.removed:,}", c.red),
                              (f"+{f.added:,}", c.green)):
                w = fm.horizontalAdvance(text)
                p.setPen(ink)
                p.drawText(QRect(right - w, y, w + 2, HEAD_H),
                           Qt.AlignmentFlag.AlignVCenter, text)
                right -= w + 8
        # status letter and path, the folder dim and the name bold
        x += 20
        chip = QRectF(x, mid - 9, 18, 18)
        ink = c.status[s.status]
        wash = QColor(ink)
        wash.setAlphaF(.18)
        p.setPen(QPen(ink, 1))
        p.setBrush(wash)
        p.drawRoundedRect(chip, 4, 4)
        bold = QFont(self.font())
        bold.setBold(True)
        p.setFont(bold)
        p.drawText(chip, Qt.AlignmentFlag.AlignCenter, s.status)
        x += 28
        bm = QFontMetrics(bold)
        folder, _slash, name = f.path.rpartition("/")
        lead = f"{f.old_path}  \u2192  " if f.old_path else ""
        lead += folder + "/" if folder else ""
        name = bm.elidedText(name, Qt.TextElideMode.ElideMiddle,
                             max(40, right - x))
        room = right - x - bm.horizontalAdvance(name)
        if lead and room > 30:
            lead = fm.elidedText(lead, Qt.TextElideMode.ElideMiddle, room)
            p.setFont(self.font())
            p.setPen(c.dim)
            p.drawText(QRect(x, y, room + 2, HEAD_H),
                       Qt.AlignmentFlag.AlignVCenter, lead)
            x += fm.horizontalAdvance(lead)
        p.setFont(bold)
        p.setPen(c.dim if s.viewed else c.text)
        p.drawText(QRect(x, y, bm.horizontalAdvance(name) + 4, HEAD_H),
                   Qt.AlignmentFlag.AlignVCenter, name)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)

    def _paint_body(self, p, i: int, s: Section, off: int, vh: int) -> None:
        c = self.colors
        body = s.top + HEAD_H - off
        cols = self._columns(s)
        edge = cols[1][2]
        r = self._row_at(s, -body)
        sel = self._selection()
        while r < len(s.rows) and body + s.tops[r] < vh:
            kind, h, left, right = s.rows[r]
            y, tall = body + s.tops[r], s.tops[r + 1] - s.tops[r]
            if kind == "note":
                p.fillRect(MARGIN, y, edge - MARGIN, tall, c.code)
                p.setFont(self.font())
                waits = s.diff is None and s.file.patch
                p.setPen(c.accent if waits else c.dim)
                p.drawText(QRect(MARGIN, y, edge - MARGIN, tall),
                           Qt.AlignmentFlag.AlignCenter, s.note)
            elif kind == "hunk":
                p.fillRect(MARGIN, y, edge - MARGIN, tall, c.hunk)
                hunk = s.diff.hunks[h]
                p.setFont(self.code_font)
                x = cols[1][1] if not self.split else cols[0][1]
                base = y + HUNK_PAD / 2 + self.base
                p.setPen(c.dim)
                p.drawText(QPointF(x, base), hunk.header)
                if hunk.context:
                    x += (len(hunk.header) + 2) * self.cw
                    p.setPen(c.text)
                    p.drawText(QPointF(x, base), QFontMetricsF(
                        self.code_font).elidedText(
                            hunk.context, Qt.TextElideMode.ElideRight,
                            max(0, edge - x - 8)))
            else:
                sides = ((0, left), (1, right)) if self.split \
                    else ((1, right),)
                for side, n in sides:
                    self._paint_line(p, i, s, r, h, side, n, cols[side], y,
                                     tall, sel)
                if self.split:
                    p.fillRect(cols[1][0][0], y, 1, tall, c.border)
            r += 1

    def _paint_line(self, p, i, s, r, h, side, n, column, y, tall,
                    sel) -> None:
        c = self.colors
        nums, x0, edge = column
        x_num = nums[0]
        if n is None:
            p.fillRect(x_num, y, edge - x_num, tall, c.empty)
            return
        hunk = s.diff.hunks[h]
        line = hunk.lines[n]
        kind = line.kind
        num_w = self._num_w(s)
        gutter = num_w * len(nums)
        p.fillRect(x_num, y, edge - x_num, tall, c.line.get(kind, c.code))
        p.fillRect(x_num, y, gutter, tall, c.gutter.get(kind, c.code))
        p.setFont(self.code_font)
        shown = (line.old, line.new) if len(nums) == 2 else (
            (line.old,) if side == 0 else (line.new,))
        p.setPen(c.faint if kind == " " else c.text)
        for x, num in zip(nums, shown):
            if num is not None:
                text = str(num)
                p.drawText(QPointF(x + num_w - (len(text) + 1) * self.cw,
                                   y + self.base), text)
        if kind == "\\":
            p.setPen(c.faint)
            p.drawText(QPointF(x0, y + self.base), line.text)
            return
        if kind != " ":
            p.setPen(c.green if kind == "+" else c.red)
            p.drawText(QPointF(x0 - 1.5 * self.cw, y + self.base), kind)

        text = line.text
        cmap = self._cell_map(text)
        cells = cmap[0] if cmap else None
        marks = [(a, b, c.word[kind]) for a, b in hunk.words(n)]
        for a, b in self._found.get((i, h, n), ()):
            now = (0 <= self.match_at < len(self.matches)
                   and self.matches[self.match_at] == (i, h, n, a, b))
            marks.append((a, b, c.find_now if now else c.find))
        chosen = self._selected_part(sel, i, r, side, len(text))
        if chosen:
            marks.append((*chosen, c.select))
        spans = hunk.spans(n, s.lang)
        wraps = self._wraps(text, self._cols(s))
        for k, start in enumerate(wraps):
            end = wraps[k + 1] if k + 1 < len(wraps) else len(text)
            top = y + k * self.lh
            if top + self.lh < 0:
                continue
            if top > self.viewport().height():
                break
            zero = cells[start] if cells else start

            def at(pos, zero=zero):
                return x0 + ((cells[pos] if cells else pos) - zero) * self.cw
            for a, b, ink in marks:
                a, b = max(a, start), min(b, end)
                if a < b or (chosen and a == b == start and not text):
                    w = max(at(b) - at(a), self.cw / 2)
                    box = QRectF(at(a), top, w, self.lh)
                    p.fillRect(box, ink)
                    if ink is c.find_now:
                        p.setPen(c.find_edge)
                        p.setBrush(Qt.BrushStyle.NoBrush)
                        p.drawRect(box.adjusted(0, 0, -1, -1))
            pos = start
            for a, b, name in spans:
                if b <= pos:
                    continue
                if a >= end:
                    break
                a = max(a, pos)
                self._draw_run(p, text, pos, a, at, top, c.ink, cmap)
                pos = min(b, end)
                self._draw_run(p, text, a, pos, at, top, c.syntax[name],
                               cmap)
            self._draw_run(p, text, pos, end, at, top, c.ink, cmap)

    def _draw_run(self, p, text, a, b, at, top, ink, cmap) -> None:
        if a >= b or text[a:b].isspace():
            return
        p.setPen(ink)
        base = top + self.base
        if cmap is None or text[a:b].isascii():
            p.drawText(QPointF(at(a), base), text[a:b])
            return
        # a glyph from a fallback font is rarely a whole number of cells
        # wide, so each cluster outside ASCII is placed on its own
        starts = cmap[1]
        k = bisect_right(starts, a) - 1
        run = None
        while k < len(starts) and starts[k] < b:
            s = max(starts[k], a)
            e = min(starts[k + 1] if k + 1 < len(starts) else len(text), b)
            if text[s:e].isascii():
                run = s if run is None else run
            else:
                if run is not None:
                    p.drawText(QPointF(at(run), base), text[run:s])
                    run = None
                p.drawText(QPointF(at(s), base), text[s:e])
            k += 1
        if run is not None:
            p.drawText(QPointF(at(run), base), text[run:b])

    # --------------------------------------------------------- selection ---

    def _selection(self):
        """(first, last) position in order, or None."""
        if self.anchor is None or self.caret is None \
                or self.anchor == self.caret:
            return None
        a, b = self.anchor, self.caret
        # both on the anchor's side: a selection never spans the halves
        return (a, b) if (a[0], a[1], a[3]) <= (b[0], b[1], b[3]) else (b, a)

    @staticmethod
    def _selected_part(sel, i, r, side, n):
        if sel is None or side != sel[0][2]:
            return None
        (s1, r1, _a, c1), (s2, r2, _b, c2) = sel
        if not (s1, r1) <= (i, r) <= (s2, r2):
            return None
        start = c1 if (i, r) == (s1, r1) else 0
        end = c2 if (i, r) == (s2, r2) else n
        return (start, end) if start < end or n == 0 else None

    def selected_text(self) -> str:
        """The selected code as it is in the file: no signs, no numbers."""
        sel = self._selection()
        if sel is None:
            return ""
        (s1, r1, side, c1), (s2, r2, _b, c2) = sel
        out = []
        for i in range(s1, s2 + 1):
            s = self.sections[i]
            if s.collapsed or s.note:
                continue
            lo = r1 if i == s1 else 0
            hi = r2 if i == s2 else len(s.rows) - 1
            for r in range(lo, hi + 1):
                kind, h, left, right = s.rows[r]
                n = left if side == 0 else right
                if kind != "line" or n is None:
                    continue
                line = s.diff.hunks[h].lines[n]
                if line.kind == "\\":
                    continue
                out.append(diff_model.raw_slice(
                    line.raw, c1 if (i, r) == (s1, r1) else 0,
                    c2 if (i, r) == (s2, r2) else None))
        return "\n".join(out)

    def copy(self) -> None:
        text = self.selected_text()
        if text:
            QGuiApplication.clipboard().setText(text)

    def _hit(self, pos, side=None):
        """The text position nearest to a point of the view. `side` keeps a
        drag in the half it began in."""
        if not self.sections:
            return None
        y = pos.y() + self.verticalScrollBar().value()
        i = self._section_at(y)
        s = self.sections[i]
        if s.collapsed:
            return i, 0, 1 if side is None else side, 0
        r = self._row_at(s, y - s.top - HEAD_H)
        cols = self._columns(s)
        if side is None:
            side = 0 if self.split and pos.x() < cols[1][0][0] else 1
        kind, h, left, right = s.rows[r]
        n = left if side == 0 else right
        if kind != "line" or n is None:
            return i, r, side, 0
        text = s.diff.hunks[h].lines[n].text
        if y >= s.bottom:
            return i, r, side, len(text)
        wraps = self._wraps(text, self._cols(s))
        k = min(max(int((y - s.top - HEAD_H - s.tops[r]) // self.lh), 0),
                len(wraps) - 1)
        end = wraps[k + 1] if k + 1 < len(wraps) else len(text)
        cell = max(0.0, (pos.x() - cols[side][1]) / self.cw)
        cmap = self._cell_map(text)
        if cmap is None:
            col = wraps[k] + int(cell + .5)
        else:
            want = cmap[0][wraps[k]] + cell + .5
            starts = cmap[1]
            col = starts[bisect_right([cmap[0][x] for x in starts], want) - 1]
            if want >= cmap[0][-1]:
                col = len(text)
        return i, r, side, min(max(col, wraps[k]), end)

    # ------------------------------------------------------------- mouse ---

    def _target(self, pos):
        """What a click at `pos` acts on: ("viewed" | "head" | "load" |
        "text", section) or None."""
        if not self.sections:
            return None
        off = self.verticalScrollBar().value()
        i = self._section_at(pos.y() + off)
        # a pinned header covers the lines under it
        for k in (self._section_at(off), i):
            parts = self._head_parts(k, self._head_y(k, off))
            if parts["viewed"].contains(pos):
                return "viewed", k
            if parts["head"].contains(pos):
                return "head", k
        s = self.sections[i]
        if s.collapsed or not (s.top + HEAD_H <= pos.y() + off < s.bottom) \
                or not MARGIN <= pos.x() < self.viewport().width() - MARGIN:
            return None
        if s.note:
            return ("load", i) if s.diff is None and s.file.patch else None
        return "text", i

    def mousePressEvent(self, event) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            return
        pos = event.position().toPoint()
        target = self._target(pos)
        kind, i = target or (None, -1)
        if kind == "viewed":
            self.set_viewed(i, not self.sections[i].viewed)
        elif kind == "head":
            self.set_collapsed(i, not self.sections[i].collapsed)
        elif kind == "load":
            self.load(i)
        elif kind == "text" and self.anchor is not None and (
                event.modifiers() & Qt.KeyboardModifier.ShiftModifier):
            self.caret = self._hit(pos, self.anchor[2])
            self._drag_pos = pos
        else:
            self.anchor = self.caret = \
                self._hit(pos) if kind == "text" else None
            self._drag_pos = pos if kind == "text" else None
        self.viewport().update()

    def mouseDoubleClickEvent(self, event) -> None:
        pos = event.position().toPoint()
        target = self._target(pos)
        if target is None or target[0] != "text":
            self.mousePressEvent(event)     # two quick clicks on a header
            return
        i, r, side, col = self._hit(pos)
        kind, h, left, right = self.sections[i].rows[r]
        n = left if side == 0 else right
        if kind != "line" or n is None:
            return
        text = self.sections[i].diff.hunks[h].lines[n].text
        a = b = col
        while a > 0 and (text[a - 1].isalnum() or text[a - 1] == "_"):
            a -= 1
        while b < len(text) and (text[b].isalnum() or text[b] == "_"):
            b += 1
        self.anchor, self.caret = (i, r, side, a), (i, r, side, b)
        self.viewport().update()

    def mouseMoveEvent(self, event) -> None:
        pos = event.position().toPoint()
        if self._drag_pos is not None:
            self._drag_pos = pos
            self.caret = self._hit(pos, self.anchor[2])
            inside = 0 <= pos.y() < self.viewport().height()
            if inside:
                self._drag.stop()
            elif not self._drag.isActive():
                self._drag.start()
            self.viewport().update()
            return
        target = self._target(pos)
        kind = target[0] if target else None
        self.viewport().setCursor(
            Qt.CursorShape.IBeamCursor if kind == "text" else
            Qt.CursorShape.PointingHandCursor if kind else
            Qt.CursorShape.ArrowCursor)
        hover = target if kind in ("head", "viewed") else None
        if hover != self._hover:
            self._hover = hover
            self.viewport().update()

    def _drag_scroll(self) -> None:
        if self._drag_pos is None or self.anchor is None:
            self._drag.stop()
            return
        y, h = self._drag_pos.y(), self.viewport().height()
        over = y if y < 0 else y - h
        bar = self.verticalScrollBar()
        bar.setValue(bar.value() + int(over / 2) + (1 if over > 0 else -1))
        self.caret = self._hit(self._drag_pos, self.anchor[2])
        self.viewport().update()

    def mouseReleaseEvent(self, _event) -> None:
        self._drag_pos = None
        self._drag.stop()

    def leaveEvent(self, event) -> None:
        self._hover = None
        self.viewport().update()
        super().leaveEvent(event)

    def contextMenuEvent(self, event) -> None:
        menu = self.build_menu(event.pos())
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        menu.popup(event.globalPos())

    def build_menu(self, pos) -> QMenu:
        menu = QMenu(self)
        act = menu.addAction("Copy", self.copy)
        act.setEnabled(self._selection() is not None)
        target = self._target(pos)
        if target is not None:
            f = self.sections[target[1]].file
            board = QGuiApplication.clipboard()
            menu.addAction("Copy file path", lambda: board.setText(f.path))
            act = menu.addAction("Copy this file's diff",
                                 lambda: board.setText(f.patch))
            act.setEnabled(bool(f.patch))
        menu.addSeparator()
        menu.addAction("Collapse all files",
                       lambda: self.set_all_collapsed(True))
        menu.addAction("Expand all files",
                       lambda: self.set_all_collapsed(False))
        return menu

    def keyPressEvent(self, event) -> None:
        bar = self.verticalScrollBar()
        key = event.key()
        page = max(self.lh, self.viewport().height() - HEAD_H - self.lh)
        steps = {Qt.Key.Key_Up: -3 * self.lh, Qt.Key.Key_Down: 3 * self.lh,
                 Qt.Key.Key_PageUp: -page, Qt.Key.Key_PageDown: page,
                 Qt.Key.Key_Space: page}
        if event.matches(QKeySequence.StandardKey.Copy):
            self.copy()
        elif event.modifiers() & Qt.KeyboardModifier.AltModifier \
                and key in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            self.jump(self._current + (1 if key == Qt.Key.Key_Down else -1))
        elif key in steps:
            bar.setValue(bar.value() + steps[key])
        elif key == Qt.Key.Key_Home:
            bar.setValue(0)
        elif key == Qt.Key.Key_End:
            bar.setValue(bar.maximum())
        else:
            super().keyPressEvent(event)

    # -------------------------------------------------------------- find ---

    def find(self, needle: str, show: bool = True) -> None:
        """Mark every place the loaded files have `needle`, any case, and
        go to the first from here on, unless `show` is off."""
        needle, out = needle.lower(), []
        if needle:
            for i, s in enumerate(self.sections):
                for h, hunk in enumerate(s.diff.hunks if s.diff else ()):
                    for n, line in enumerate(hunk.lines):
                        low = line.text.lower()
                        # a few characters change length in lower case,
                        # which would shift every match after them
                        if len(low) != len(line.text):
                            low = line.text
                        at = low.find(needle)
                        while at >= 0 and len(out) < FIND_MAX:
                            out.append((i, h, n, at, at + len(needle)))
                            at = low.find(needle, at + len(needle))
        self.set_matches(out)
        if out:
            # the first one from the file being read on
            here = max(self._current, 0)
            self.match_at = next((k for k, m in enumerate(out)
                                  if m[0] >= here), 0)
            if show:
                self.show_match(self.match_at)

    def set_matches(self, matches: list) -> None:
        self.matches, self.match_at, self._found = matches, -1, {}
        for i, h, n, a, b in matches:
            self._found.setdefault((i, h, n), []).append((a, b))
        self.viewport().update()

    def show_match(self, k: int) -> None:
        if not self.matches:
            return
        self.match_at = k % len(self.matches)
        i, h, n, a, _b = self.matches[self.match_at]
        self.set_collapsed(i, False)
        s = self.sections[i]
        r = self._row_of(s, h, n)
        wraps = self._wraps(s.diff.hunks[h].lines[n].text, self._cols(s))
        y = s.top + HEAD_H + s.tops[r] \
            + (bisect_right(wraps, a) - 1) * self.lh
        bar = self.verticalScrollBar()
        page = self.viewport().height()
        if not bar.value() + HEAD_H <= y <= bar.value() + page - 2 * self.lh:
            bar.setValue(y - page // 3)
        self.viewport().update()


# --------------------------------------------------------------- the tree ---

class _TreeDelegate(QStyledItemDelegate):
    """A file's row: status letter, name, counts at the right edge."""

    def __init__(self, tree):
        super().__init__(tree)
        self.tree = tree

    def sizeHint(self, option, index) -> QSize:
        return QSize(super().sizeHint(option, index).width(), 26)

    def paint(self, p, option, index) -> None:
        n = index.data(SectionRole)
        if n is None:
            super().paint(p, option, index)
            return
        s, c = self.tree.sections[n], self.tree.colors
        r = option.rect
        p.save()
        if option.state & QStyle.StateFlag.State_Selected:
            p.fillRect(r, QColor(Palette.BG_ACTIVE))
        elif option.state & QStyle.StateFlag.State_MouseOver:
            p.fillRect(r, QColor(Palette.BG_HOVER))
        fm = option.fontMetrics
        p.setFont(option.font)
        right = r.right() - 6
        v = Qt.AlignmentFlag.AlignVCenter
        if s.file.added is None:
            counts = [("binary" if s.file.patch else "", c.faint)]
        else:
            counts = [(f"{sign}{n:,}", ink) for sign, n, ink in (
                ("-", s.file.removed, c.red),
                ("+", s.file.added, c.green)) if n]
        for text, ink in counts:
            w = fm.horizontalAdvance(text)
            p.setPen(c.faint if s.viewed else ink)
            p.drawText(QRect(right - w, r.y(), w + 2, r.height()), v, text)
            right -= w + 6
        p.setPen(c.status[s.status])
        p.drawText(QRect(r.x() + 2, r.y(), 16, r.height()),
                   Qt.AlignmentFlag.AlignCenter, s.status)
        p.setPen(c.faint if s.viewed else c.text)
        x = r.x() + 22
        p.drawText(QRect(x, r.y(), max(0, right - x), r.height()), v,
                   fm.elidedText(index.data(), Qt.TextElideMode.ElideMiddle,
                                 max(0, right - x)))
        p.restore()


class DiffTree(QTreeWidget):
    """The changed files by folder, a chain of single folders on one row."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("DiffFiles")
        self.setHeaderHidden(True)
        self.setIndentation(14)
        self.setUniformRowHeights(True)
        self.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollMode(
            QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setItemDelegate(_TreeDelegate(self))
        self.sections: list = []
        self.items: list = []           # a section's row, by its index
        self.colors = Colors()

    def changeEvent(self, event) -> None:
        if event.type() == QEvent.Type.StyleChange \
                and hasattr(self, "colors"):
            self.colors = Colors()
        super().changeEvent(event)

    def drawBranches(self, p, rect, index) -> None:
        """The folder arrow. The style's own paints the selection colour
        over the indent, and a stylesheet branch rule drops its arrows."""
        if index.data(SectionRole) is not None:
            if self.selectionModel().isSelected(index):
                p.fillRect(rect, QColor(Palette.BG_ACTIVE))
            return
        x, y = rect.right() - 8, rect.center().y() + 1
        arrow = QPainterPath()
        if self.isExpanded(index):
            arrow.moveTo(x - 3, y - 2)
            arrow.lineTo(x, y + 2)
            arrow.lineTo(x + 3, y - 2)
        else:
            arrow.moveTo(x - 1, y - 4)
            arrow.lineTo(x + 2, y)
            arrow.lineTo(x - 1, y + 4)
        p.save()
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(QPen(self.colors.dim, 1.4))
        p.drawPath(arrow)
        p.restore()

    def fill(self, sections: list, groups: list) -> None:
        """`groups`: (key, title) in order."""
        self.clear()
        self.sections = sections
        self.items = [None] * len(sections)
        for key, title in groups:
            top: dict = {}
            count = 0
            for i, s in enumerate(sections):
                if s.group != key:
                    continue
                count += 1
                node = top
                *folders, name = s.file.path.split("/")
                for part in folders:
                    node = node.setdefault(part + "/", {})
                node[name] = i
            head = QTreeWidgetItem([f"{title} ({count})"])
            font = QFont(self.font())
            font.setBold(True)
            head.setFont(0, font)
            head.setFlags(Qt.ItemFlag.ItemIsEnabled)
            self.addTopLevelItem(head)
            self._add(head, top)
        self.expandAll()

    def _add(self, parent, node: dict) -> None:
        # folders first, then files, each by name
        for name in sorted(node, key=lambda k: (
                not isinstance(node[k], dict), k.lower())):
            what = node[name]
            if isinstance(what, dict):
                while len(what) == 1:
                    (sub, inner), = what.items()
                    if not isinstance(inner, dict):
                        break
                    name, what = name + sub, inner
                item = QTreeWidgetItem([name.rstrip("/")])
                item.setFlags(Qt.ItemFlag.ItemIsEnabled)
                parent.addChild(item)
                self._add(item, what)
            else:
                f = self.sections[what].file
                item = QTreeWidgetItem([name])
                item.setData(0, SectionRole, what)
                item.setToolTip(0, f"{f.old_path} \u2192 {f.path}"
                                if f.old_path else f.path)
                parent.addChild(item)
                self.items[what] = item

    def filter(self, text: str) -> None:
        """Show the files whose path has every word of `text`."""
        words = text.lower().split()

        def walk(item) -> bool:
            n = item.data(0, SectionRole)
            if n is not None:
                path = self.sections[n].file.path.lower()
                show = all(w in path for w in words)
            else:
                show = any([walk(item.child(k))
                            for k in range(item.childCount())])
            item.setHidden(not show)
            return show
        for k in range(self.topLevelItemCount()):
            walk(self.topLevelItem(k))

    def show_current(self, index: int) -> None:
        item = self.items[index] if 0 <= index < len(self.items) else None
        self.blockSignals(True)
        self.setCurrentItem(item)
        self.blockSignals(False)
        if item is not None and not item.isHidden():
            self.scrollToItem(item)


# ------------------------------------------------------------- the window ---

class DiffWindow(QWidget):
    """`open_folder`: callable() that opens the lane folder. `reload`:
    callable() that reads the lane again. `viewed`: the dict that remembers
    the files ticked as viewed. `split` and `on_split`: the layout to start
    in, and callable(bool) for a change of it."""

    def __init__(self, agent_name: str, parent=None, open_folder=None,
                 reload=None, viewed=None, split=False, on_split=None):
        super().__init__(parent, Qt.WindowType.Window)
        self.setObjectName("DiffWindow")
        # or a plain QWidget ignores the stylesheet's background
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.setWindowTitle(f"Changes: {agent_name}")
        self.resize(1280, 820)
        self._text = ""
        self._viewed = viewed if viewed is not None else {}
        self._place = None
        self._on_split = on_split
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(8)

        top = QHBoxLayout()
        top.setSpacing(10)
        self.summary = QLabel(self)
        self.summary.setObjectName("DiffSummary")
        self.summary.setWordWrap(True)
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.summary.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        top.addWidget(self.summary, 1)
        self.progress = QLabel(self)
        self.progress.setObjectName("DiffProgress")
        top.addWidget(self.progress)
        self.mode = Segmented(((False, "Unified"), (True, "Split")),
                              bool(split), self)
        self.mode.changed.connect(self._set_split)
        top.addWidget(self.mode)
        lay.addLayout(top)

        body = QSplitter(Qt.Orientation.Horizontal, self)
        side = QWidget(body)
        col = QVBoxLayout(side)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(6)
        self.filter_edit = QLineEdit(side)
        self.filter_edit.setPlaceholderText("Filter files")
        self.filter_edit.setClearButtonEnabled(True)
        col.addWidget(self.filter_edit)
        self.files = DiffTree(side)
        self.files.currentItemChanged.connect(self._jump)
        # a click on the file that is current already goes back to its top
        self.files.itemClicked.connect(lambda item, _c: self._jump(item))
        self.filter_edit.textChanged.connect(self.files.filter)
        col.addWidget(self.files, 1)

        main = QWidget(body)
        col = QVBoxLayout(main)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(6)
        bar = QHBoxLayout()
        bar.setSpacing(6)
        self.find_edit = QLineEdit(main)
        self.find_edit.setPlaceholderText("Find in the changes (Ctrl+F)")
        self.find_edit.setClearButtonEnabled(True)
        bar.addWidget(self.find_edit, 1)
        self.find_count = QLabel(main)
        self.find_count.setObjectName("DiffProgress")
        bar.addWidget(self.find_count)
        self.find_btns = []
        for text, tip, step in (("\u2191", "Previous match (Shift+F3)", -1),
                                ("\u2193", "Next match (F3)", 1)):
            btn = QToolButton(main)
            btn.setText(text)
            btn.setToolTip(tip)
            btn.clicked.connect(lambda _c=False, d=step: self._step(d))
            bar.addWidget(btn)
            self.find_btns.append(btn)
        col.addLayout(bar)
        self.view = DiffCanvas(main)
        self.view.split = bool(split)
        self.view.currentChanged.connect(self.files.show_current)
        self.view.viewedChanged.connect(self._note_viewed)
        col.addWidget(self.view, 1)
        body.addWidget(side)
        body.addWidget(main)
        body.setStretchFactor(1, 1)
        body.setSizes([300, 960])
        lay.addWidget(body, 1)

        row = QHBoxLayout()
        self.copy_btn = QPushButton("Copy diff", self)
        self.copy_btn.setToolTip("Copy the committed and uncommitted changes "
                                 "as a patch. Files not added to git are not "
                                 "in it.")
        self.copy_btn.clicked.connect(
            lambda: QGuiApplication.clipboard().setText(self._text))
        row.addWidget(self.copy_btn)
        if open_folder is not None:
            folder = QPushButton("Open lane folder", self)
            folder.clicked.connect(lambda: open_folder())
            row.addWidget(folder)
        if reload is not None:
            again = QPushButton("Refresh", self)
            again.setToolTip("Read the lane's changes again")
            again.clicked.connect(lambda: reload())
            row.addWidget(again)
        row.addStretch(1)
        close = QPushButton("Close", self)
        close.clicked.connect(self.close)
        row.addWidget(close)
        lay.addLayout(row)

        self._find_timer = QTimer(self)
        self._find_timer.setSingleShot(True)
        self._find_timer.setInterval(180)
        self._find_timer.timeout.connect(self._find)
        self.find_edit.textChanged.connect(
            lambda _t: self._find_timer.start())
        self.find_edit.returnPressed.connect(lambda: self._step(1))
        for keys, run in (("Ctrl+F", self._focus_find),
                          ("F3", lambda: self._step(1)),
                          ("Shift+F3", lambda: self._step(-1)),
                          ("Escape", self._escape)):
            QShortcut(QKeySequence(keys), self, activated=run)
        self.set_loading()
        self.view.setFocus()

    # ------------------------------------------------------------ states ---

    def set_loading(self) -> None:
        self._place = self.view.place() or self._place
        self._show("Reading the lane's changes...", [], [], "")

    def set_error(self, message: str) -> None:
        self._show(f"Could not read the lane's changes: {message}", [], [],
                   "")

    def set_diff(self, diff) -> None:
        """Show a `lanes.LaneDiff`."""
        base = diff.base_ref or "the base branch"
        parts, groups = [], []
        if diff.base_missing:
            parts.append(f"The base branch ({diff.base or 'unknown'}) "
                         f"could not be found, so the lane's commits are "
                         f"not shown")
        elif diff.empty:
            self._show(f"Nothing changed yet: no commits over {base} and "
                       f"no uncommitted files.", [], [], "")
            return
        if diff.committed:
            parts.append(f"{_files(len(diff.committed))} committed since "
                         f"{base}, at {diff.head[:7]}")
            groups.append(("committed", "Committed", diff.committed))
        if diff.uncommitted:
            parts.append(f"{_files(len(diff.uncommitted))} changed but not "
                         f"committed")
            groups.append(("uncommitted", "Not committed yet",
                           diff.uncommitted))
        if diff.new_files:
            parts.append(f"{_files(len(diff.new_files))} new and not added "
                         f"to git")
            groups.append(("new", "New, not added to git", diff.new_files))
        if diff.truncated:
            parts.append("The diff is too large to show in full: the last "
                         "files are listed without their changes, and Copy "
                         "diff leaves them out")
        sections, budget = [], AUTO_LOAD_TOTAL
        for key, _title, files in groups:
            for f in files:
                s = Section(f, key, budget)
                if s.diff is not None:
                    budget -= len(f.patch)
                s.viewed = s.collapsed = bool(f.patch) and \
                    self._viewed.get(s.key) == hash(f.patch)
                sections.append(s)
        self._show(". ".join(parts) + ".", sections,
                   [(key, title) for key, title, _f in groups],
                   diff.committed_text + diff.uncommitted_text)
        place, self._place = self._place, None
        self.view.go_to(place)

    def _show(self, summary: str, sections: list, groups: list,
              text: str) -> None:
        self.summary.setText(summary)
        self._text = text
        self.copy_btn.setEnabled(bool(text))
        self.files.blockSignals(True)
        self.files.fill(sections, groups)
        self.files.filter(self.filter_edit.text())
        self.files.blockSignals(False)
        titles = {}
        if len(groups) > 1:
            for key, title in groups:
                titles[next(i for i, s in enumerate(sections)
                            if s.group == key)] = title
        self.view.set_sections(sections, titles, summary)
        self._sync_progress()
        self._find(jump=False)

    # ----------------------------------------------------------- actions ---

    def _set_split(self, on: bool) -> None:
        self.view.set_split(on)
        if self._on_split is not None:
            self._on_split(on)

    def _note_viewed(self) -> None:
        for s in self.view.sections:
            if s.viewed:
                self._viewed[s.key] = hash(s.file.patch)
            else:
                self._viewed.pop(s.key, None)
        self._sync_progress()
        self.files.viewport().update()

    def _sync_progress(self) -> None:
        sections = self.view.sections
        self.progress.setVisible(bool(sections))
        add = sum(s.file.added or 0 for s in sections)
        rem = sum(s.file.removed or 0 for s in sections)
        seen = sum(s.viewed for s in sections)
        self.progress.setText(
            f'<b><span style="color:{Palette.GREEN}">+{add:,}</span> '
            f'<span style="color:{Palette.RED}">-{rem:,}</span></b>'
            f'&nbsp;&nbsp; {html.escape(f"{seen} / {len(sections)}")} viewed')

    def changeEvent(self, event) -> None:
        if event.type() == QEvent.Type.StyleChange and hasattr(self, "view"):
            self._sync_progress()
        super().changeEvent(event)

    def _jump(self, item, _prev=None) -> None:
        n = item.data(0, SectionRole) if item is not None else None
        if n is not None:
            self.view.jump(n)

    def _focus_find(self) -> None:
        picked = self.view.selected_text()
        if picked and "\n" not in picked:
            self.find_edit.setText(picked)
        self.find_edit.setFocus()
        self.find_edit.selectAll()

    def _escape(self) -> None:
        if self.find_edit.text():
            self.find_edit.clear()
            self.view.setFocus()
        else:
            self.close()

    def _find(self, jump: bool = True) -> None:
        self._find_timer.stop()
        self.view.find(self.find_edit.text(), jump)
        self._sync_find()

    def _step(self, by: int) -> None:
        if self._find_timer.isActive():
            self._find()
            return
        self.view.show_match(self.view.match_at + by)
        self._sync_find()

    def _sync_find(self) -> None:
        n = len(self.view.matches)
        more = "+" if n >= FIND_MAX else ""
        self.find_count.setText(
            "" if not self.find_edit.text() else
            f"{self.view.match_at + 1} of {n:,}{more}" if n else "No matches")
        for btn in self.find_btns:
            btn.setEnabled(n > 0)


def _files(n: int) -> str:
    return f"{n} file{'' if n == 1 else 's'}"
