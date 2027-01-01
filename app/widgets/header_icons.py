"""Line icons for the workspace header: the folder, terminal and trash beside
the path,
and Layout, Map, Activity and Lanes, plus the card header's lane chip and
prompt cache icon, the
terminal find bar's arrows and close button, and the sidebar header's
search, add category, sync and add workspace buttons.

Font glyphs (the old "▦", "◆", "❦", "⎇") render as colour emoji on some
systems and never match the text weight. These are stroked SVG paths (the
Lucide set, 24px grid) painted in the same ink the stylesheet gives the
button's text, so a hover, checked or dimmed state recolours both together.
Beside text, a header button's icon goes in the room the stylesheet reserves
with `padding-left`. A button with no text gets it centred. The lane chip
lays out its own icon and text (`LaneChip`).

The sidebar's sync button is the one filled icon (`CloudSyncButton`): a
cloud in the theme's accent with two arrows cut out of it, so whatever is
behind the button (its hover wash) shows through them. The arrows turn
while a sync runs.
"""

import math
from functools import lru_cache

from PySide6.QtCore import (QByteArray, QPointF, QRect, QRectF, QSize, Qt,
                            QVariantAnimation)
from PySide6.QtGui import (QColor, QImage, QPainter, QPainterPath, QPalette,
                           QPen, QPolygonF)
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (QLabel, QStyle, QStyleOptionToolButton,
                               QStylePainter, QToolButton, QWidget)

from .. import prompt_cache, ui_theme
from ..ui_theme import Palette

ICON_SIZE = 14   # px, square
ICON_GAP = 6     # px between the icon and the text
# the textless folder, terminal and trash beside the workspace path: at 14px
# they read small next to the 28px header buttons around them
PATH_ICON_SIZE = 18
# a labelled header button's left padding (ui_theme), full and tight: the
# icon sits that far in plus the 1px border
ICON_PAD = 8
ICON_PAD_TIGHT = 4

_SVG = ("<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' "
        "fill='none' stroke='{ink}' stroke-width='2' stroke-linecap='round' "
        "stroke-linejoin='round'>{body}</svg>")

_BODIES = {
    "layout": ("<rect x='3' y='3' width='7' height='7' rx='1'/>"
               "<rect x='14' y='3' width='7' height='7' rx='1'/>"
               "<rect x='14' y='14' width='7' height='7' rx='1'/>"
               "<rect x='3' y='14' width='7' height='7' rx='1'/>"),
    "map": ("<polygon points='3 6 9 3 15 6 21 3 21 18 15 21 9 18 3 21'/>"
            "<line x1='9' x2='9' y1='3' y2='18'/>"
            "<line x1='15' x2='15' y1='6' y2='21'/>"),
    "activity": "<path d='M22 12h-4l-3 9L9 3l-3 9H2'/>",
    "lanes": ("<line x1='6' x2='6' y1='3' y2='15'/>"
              "<circle cx='18' cy='6' r='3'/><circle cx='6' cy='18' r='3'/>"
              "<path d='M18 9a9 9 0 0 1-9 9'/>"),
    # where finished work is tested: a screen with a check mark in it
    "tests": ("<rect x='2.5' y='3.5' width='19' height='13.5' rx='2'/>"
              "<path d='M8 21h8'/><path d='M12 17v4'/>"
              "<path d='m8.5 10.2 2.5 2.5 4.5-4.7'/>"),
    # two lanes meeting in one: the integrator's chip (the lane chip's own
    # "lanes" icon, one line splitting in two, is every other agent's)
    "merge": ("<circle cx='6' cy='5' r='2.5'/><circle cx='18' cy='5' r='2.5'/>"
              "<circle cx='12' cy='19' r='2.5'/>"
              "<path d='M6 7.5c0 5 6 4 6 9'/><path d='M18 7.5c0 5-6 4-6 9'/>"),
    # Hive Plans: the board's stage columns, each with its task cards
    "plans": ("<rect x='3' y='4' width='5' height='16' rx='1.5'/>"
              "<rect x='10' y='4' width='5' height='11' rx='1.5'/>"
              "<rect x='17' y='4' width='4' height='7' rx='1.5'/>"),
    # the sidebar toggle: a window with its left panel divided off, and a
    # chevron inside that panel pointing where the click sends it (left to
    # fold it away, right to bring it back)
    "sidebar_close": ("<rect x='2.5' y='4.5' width='19' height='15' rx='3'/>"
                      "<path d='M10 4.5v15'/><path d='M7.8 9.2 5 12l2.8 2.8'/>"),
    "sidebar_open": ("<rect x='2.5' y='4.5' width='19' height='15' rx='3'/>"
                     "<path d='M10 4.5v15'/><path d='M5.2 9.2 8 12l-2.8 2.8'/>"),
    # the terminal find bar's previous / next / close
    "chevron_up": "<path d='m18 15-6-6-6 6'/>",
    "chevron_down": "<path d='m6 9 6 6 6-6'/>",
    "close": "<path d='M18 6 6 18'/><path d='m6 6 12 12'/>",
    # the workspace header's Windows Terminal button: a prompt in a window
    "terminal": ("<rect x='3' y='3' width='18' height='18' rx='2'/>"
                 "<path d='m7 11 2-2-2-2'/><path d='M11 13h4'/>"),
    "folder": ("<path d='M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 "
               "1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 "
               "0 0 2 2Z'/>"),
    # the sidebar header: search workspaces, add a category. A category is
    # a group of workspaces, and a workspace is a folder, so: a stack of
    # folders (the 3D box it replaced read as shipping, and was the busiest
    # icon in the row)
    "search": "<circle cx='11' cy='11' r='7'/><path d='m20 20-4.2-4.2'/>",
    "folders": ("<path d='M20 17a2 2 0 0 0 2-2V9a2 2 0 0 0-2-2h-3.9a2 2 0 0 "
                "1-1.69-.9l-.81-1.2a2 2 0 0 0-1.67-.9H8a2 2 0 0 0-2 2v9a2 2 "
                "0 0 0 2 2Z'/><path d='M2 8v11a2 2 0 0 0 2 2h14'/>"),
    "trash": ("<path d='M3 6h18'/>"
              "<path d='M19 6v14c0 1-1 2-2 2H7c-1 0-2-1-2-2V6'/>"
              "<path d='M8 6V4c0-1 1-2 2-2h4c1 0 2 1 2 2v2'/>"
              "<line x1='10' x2='10' y1='11' y2='17'/>"
              "<line x1='14' x2='14' y1='11' y2='17'/>"),
    # the card's prompt cache icon (CacheMark): Lucide's archive box, whose
    # own marks are redrawn. At 16px its dash and its X were a few pixels
    # each and the two boxes looked alike, so the dash is faint, and the X
    # is larger, heavier and painted on its own in a brighter ink
    "cached": ("<rect width='20' height='5' x='2' y='3' rx='1'/>"
               "<path d='M4 8v11a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8'/>"
               "<path d='M10 12h4' stroke-opacity='.4'/>"),
    "uncached": ("<rect width='20' height='5' x='2' y='3' rx='1'/>"
                 "<path d='M4 8v11a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8'/>"),
    "uncached_x": ("<path stroke-width='2.5' d='M8.6 11.1l6.8 6.8"
                   "M15.4 11.1l-6.8 6.8'/>"),
}


@lru_cache(maxsize=64)
def _renderer(name: str, ink: str) -> QSvgRenderer:
    svg = _SVG.format(ink=ink, body=_BODIES[name])
    return QSvgRenderer(QByteArray(svg.encode()))


def _paint(widget, name: str, ink: str, left: float,
           size: int = ICON_SIZE, down: int = 0) -> None:
    # a whole-pixel top: a half-pixel one (a 27px button, a 14px icon) blurs
    # the strokes and sits the icon visibly off its neighbours' centre line
    box = QRectF(left, (widget.height() - size) // 2 + down, size, size)
    p = QPainter(widget)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    _renderer(name, ink).render(p, box)
    p.end()


class IconToolButton(QToolButton):
    """A header button with a line icon left of its text, or centred when it
    has no text. The icon is blue while the button is checked, like the text,
    else the normal ink. `hover_ink` names the Palette colour the stylesheet's
    :hover rule gives the button (the trash turns RED): a painted icon can't
    read a pseudo-state's colour. Beside text the icon sits in the room the
    stylesheet's padding-left reserves, which the workspace header narrows
    on a tight row (its `tight` property, `WorkspacePage._fit_header`).
    `text_height`: without text the button stays one line of text tall,
    like the labelled buttons in its row, so all of them share one centre
    line. An empty QToolButton came out a pixel shorter than one with text
    and put its icon half a pixel off."""

    ICON = ICON_SIZE

    def __init__(self, icon_name: str, parent=None, hover_ink: str = "",
                 text_height: bool = False):
        super().__init__(parent)
        self._icon_name = icon_name
        self._hover_ink = hover_ink
        self._text_height = text_height

    def sizeHint(self):
        if self.text() or not self._text_height:
            return super().sizeHint()
        # QToolButton.sizeHint polishes first: a never-shown workspace page
        # measured its header without the stylesheet's padding, and then
        # moved its cards' width once it was polished
        self.ensurePolished()
        opt = QStyleOptionToolButton()
        self.initStyleOption(opt)
        opt.text = "X"
        opt.toolButtonStyle = Qt.ToolButtonStyle.ToolButtonTextOnly
        text_h = self.fontMetrics().size(Qt.TextFlag.TextShowMnemonic,
                                         "X").height()
        # the style's own margins leave the icon room: an icon-tall content
        # box came out a pixel taller than the labelled buttons
        return self.style().sizeFromContents(
            QStyle.ContentsType.CT_ToolButton, opt,
            QSize(self.ICON, text_h), self)

    def minimumSizeHint(self):
        if self.text() or not self._text_height:
            return super().minimumSizeHint()
        return self.sizeHint()

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.isChecked():
            ink = Palette.ACCENT_BLUE
        elif not self.isEnabled():
            ink = Palette.TEXT_FAINT
        elif self._hover_ink and self.underMouse():
            ink = getattr(Palette, self._hover_ink)
        else:
            ink = Palette.TEXT
        if self.text():
            pad = ICON_PAD_TIGHT if self.property("tight") else ICON_PAD
            left = 1 + pad      # the padding plus the 1px border
        else:
            left = (self.width() - self.ICON) // 2
        _paint(self, self._icon_name, ink, left, self.ICON)


class PathIconButton(IconToolButton):
    """The textless terminal and trash beside the workspace path: a larger
    icon, as tall as the labelled header buttons."""

    ICON = PATH_ICON_SIZE

    def __init__(self, icon_name: str, parent=None, hover_ink: str = ""):
        super().__init__(icon_name, parent, hover_ink, text_height=True)


class SidebarToggleButton(QToolButton):
    """The top bar's sidebar toggle. Its icon says what a click does: a
    collapse icon while the sidebar is open, an expand icon while it is
    folded away. `MainWindow._sync_ws_rail` feeds it the state, so a drag, a
    restore and Ctrl+Shift+B all move it. Dim ink, full ink on hover, like
    the bar's other glyph buttons."""

    # 18px read as a smudge at a glance; 22px shows the panel and chevron
    ICON_SIZE = 22
    SIZE = (34, 32)
    TIP_COLLAPSE = "Collapse sidebar (Ctrl+Shift+B)"
    TIP_EXPAND = "Expand sidebar (Ctrl+Shift+B)"

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(*self.SIZE)
        self._open = True
        self.set_sidebar_open(True)

    def sidebar_open(self) -> bool:
        return self._open

    def set_sidebar_open(self, is_open: bool) -> None:
        self._open = is_open
        tip = self.TIP_COLLAPSE if is_open else self.TIP_EXPAND
        self.setToolTip(tip)
        self.setAccessibleName(tip.split(" (")[0])
        self.update()

    def icon_name(self) -> str:
        return "sidebar_close" if self._open else "sidebar_open"

    def paintEvent(self, event):
        super().paintEvent(event)
        ink = Palette.TEXT if self.underMouse() else Palette.TEXT_DIM
        _paint(self, self.icon_name(), ink,
               (self.width() - self.ICON_SIZE) / 2, self.ICON_SIZE)


class SidebarIconButton(QToolButton):
    """A square, textless sidebar header button with a centred line icon:
    dim ink, the accent on hover, like the glyphs it replaced. The emoji
    those were drew at their own sizes and baselines, so no two lined up.
    The icon is ICON px, less when `Sidebar._fit_header` shrinks the button
    on a narrow rail, so it keeps a 4px margin to the hover frame."""

    ICON = 20

    def __init__(self, icon_name: str, parent=None):
        super().__init__(parent)
        self._icon_name = icon_name

    def icon_px(self) -> int:
        return max(8, min(self.ICON, self.width() - 8, self.height() - 8))

    def paintEvent(self, event):
        super().paintEvent(event)
        ink = Palette.ACCENT_GOLD if self.underMouse() else Palette.TEXT_DIM
        px = self.icon_px()
        _paint(self, self._icon_name, ink, (self.width() - px) / 2, px)


@lru_cache(maxsize=1)
def _cloud_path() -> QPainterPath:
    """The cloud on the 24px grid: three circles and a flat base, centred.
    Built once: the spinning button paints it about 60 times a second."""
    path = QPainterPath()
    for cx, cy, r in ((12.2, 10.9, 6.6), (5.9, 14.9, 4.2),
                      (17.7, 14.4, 4.7)):
        circle = QPainterPath()
        circle.addEllipse(QPointF(cx, cy), r, r)
        path = path.united(circle)
    base = QPainterPath()
    base.addRect(QRectF(5.9, 13.0, 11.8, 6.1))
    return path.united(base).simplified()


# the arrows' circle, inside the cloud's body
_ARROW_CENTER = (12.0, 13.3)
_ARROW_R = 3.7
_ARROW_PEN = 1.9


def _arrow_head(p: QPainter, center: QPointF, r: float, deg: float,
                sign: int) -> None:
    """A filled head at `deg` on the circle, pointing the way the arc
    runs (sign -1: clockwise on screen)."""
    a = math.radians(deg)
    tip_at = QPointF(center.x() + r * math.cos(a),
                     center.y() - r * math.sin(a))
    # the tangent, clockwise on screen when sign is -1
    tx, ty = -sign * math.sin(a), -sign * math.cos(a)
    nx, ny = math.cos(a), -math.sin(a)          # outward
    size = 2.6
    tip = QPointF(tip_at.x() + tx * size * 0.9, tip_at.y() + ty * size * 0.9)
    left = QPointF(tip_at.x() + nx * size * 0.75, tip_at.y() + ny * size * 0.75)
    right = QPointF(tip_at.x() - nx * size * 0.75,
                    tip_at.y() - ny * size * 0.75)
    p.drawPolygon(QPolygonF([tip, left, right]))


class CloudSyncButton(QToolButton):
    """The sidebar's Sync with GitHub: a filled cloud with two turning
    arrows cut out of it. `set_spinning` turns the arrows while a sync
    runs; the button is disabled then, and the cloud stays in the accent so
    it reads as working, not as off."""

    ICON = 26       # px, less on a button too small for it (icon_px)
    SPIN_MS = 1100

    def __init__(self, parent=None):
        super().__init__(parent)
        self._angle = 0.0
        self._spin = QVariantAnimation(self)
        self._spin.setStartValue(0.0)
        self._spin.setEndValue(360.0)
        self._spin.setDuration(self.SPIN_MS)
        self._spin.setLoopCount(-1)
        self._spin.valueChanged.connect(self._turn)

    def _turn(self, value) -> None:
        self._angle = float(value)
        self.update()

    def set_spinning(self, on: bool) -> None:
        if on:
            self._spin.start()
        else:
            self._spin.stop()
            self._angle = 0.0
            self.update()

    def spinning(self) -> bool:
        return self._spin.state() == QVariantAnimation.State.Running

    def icon_px(self) -> int:
        return max(8, min(self.ICON, self.width() - 4, self.height() - 4))

    def paintEvent(self, event):
        super().paintEvent(event)
        dpr = self.devicePixelRatioF() or 1.0
        px = self.icon_px()
        img = QImage(int(px * dpr), int(px * dpr),
                     QImage.Format.Format_ARGB32_Premultiplied)
        img.setDevicePixelRatio(dpr)
        img.fill(Qt.GlobalColor.transparent)
        p = QPainter(img)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.scale(px / 24.0, px / 24.0)
        ink = QColor(Palette.ACCENT_GOLD)
        if self.underMouse() and self.isEnabled():
            ink = ink.lighter(118)
        p.fillPath(_cloud_path(), ink)
        # the arrows are cut out: whatever is behind the button shows
        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Clear)
        center = QPointF(*_ARROW_CENTER)
        r = _ARROW_R
        p.translate(center)
        p.rotate(-self._angle)
        p.translate(-center)
        pen = QPen(Qt.GlobalColor.black, _ARROW_PEN)
        pen.setCapStyle(Qt.PenCapStyle.FlatCap)
        p.setPen(pen)
        box = QRectF(center.x() - r, center.y() - r, 2 * r, 2 * r)
        for start in (160.0, -20.0):
            arc = QPainterPath()
            arc.arcMoveTo(box, start)
            arc.arcTo(box, start, -110.0)
            p.drawPath(arc)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(Qt.GlobalColor.black)
        _arrow_head(p, center, r, 50.0, -1)
        _arrow_head(p, center, r, -130.0, -1)
        p.end()
        out = QPainter(self)
        out.drawImage(QRectF((self.width() - px) / 2,
                             (self.height() - px) / 2, px, px), img)
        out.end()


class PlusButton(QToolButton):
    """The usage pill picker's "+". The stylesheet draws the frame and the
    button paints the cross itself as two filled bars: the font's "+" sits
    off centre (its side bearings and baseline put it a pixel or two right
    and low), and which way depends on the font. Integer bars of even
    thickness in an even-sided button land on whole pixels, so both arms
    are crisp and the cross is centred both ways. Dim ink, full ink on
    hover, the colours `#UsageTrackerAdd` gives its text."""

    ARM = 10    # px, the length of each bar
    THICK = 2   # px

    def paintEvent(self, event):
        opt = QStyleOptionToolButton()
        self.initStyleOption(opt)
        opt.text = ""
        p = QStylePainter(self)
        p.drawComplexControl(QStyle.ComplexControl.CC_ToolButton, opt)
        ink = self.ink()
        x = (self.width() - self.ARM) // 2
        y = (self.height() - self.ARM) // 2
        mid_x = (self.width() - self.THICK) // 2
        mid_y = (self.height() - self.THICK) // 2
        p.fillRect(QRect(x, mid_y, self.ARM, self.THICK), QColor(ink))
        p.fillRect(QRect(mid_x, y, self.THICK, self.ARM), QColor(ink))
        p.end()

    def ink(self) -> str:
        return Palette.TEXT if self.underMouse() else Palette.TEXT_DIM


class AddWorkspaceButton(PlusButton):
    """The sidebar's add workspace: the same crisp painted cross, larger,
    in the accent `#AddWsBtn` gives it."""

    ARM = 14

    def ink(self) -> str:
        return Palette.ACCENT_GOLD


class LaneChip(QToolButton):
    """The agent card header's lane chip: a line icon, then the lane's status
    text ("↑2 ±3 ✓", "integrator ↑1"). The icon is the lanes branch, or the
    merge for the workspace's integrator.

    The chip paints its own text, because a crowded header squeezes it below
    its sizeHint (see terminal_card._HeaderTools: an over-subscribed layout
    shrinks every item, minimums included) and QToolButton then elides the
    text in the middle, "int...tor". Instead the chip drops whole words from
    the front until the rest fits: "integrator" goes first, since the merge
    icon already says it, then the counts, down to the icon alone. `text()`
    stays the full text, and the tooltip spells out the role and every count
    in words (`TerminalCard._lane_tooltip`).

    The card header asks the chip to give up words before any squeeze
    (`set_level`, from `TerminalCard._fit_header`). Level n leaves the first
    n words out of the size hint, so the layout is never asked for room it
    doesn't have, and the chip's neighbours don't get clipped either.

    The old chip led with the font glyph "⎇", which has wide side bearings
    (the gap left of it) and is small at 11px."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._icon_name = "lanes"
        self._level = 0     # words left out of the front of the size hint

    def set_icon_name(self, name: str) -> None:
        if name != self._icon_name:
            self._icon_name = name
            self.update()

    def _width_for(self, text: str) -> int:
        w = 2 * (1 + ui_theme.LANE_PAD_PX) + ui_theme.LANE_ICON_PX
        if text:
            w += (ui_theme.LANE_ICON_GAP_PX
                  + self.fontMetrics().horizontalAdvance(text))
        return w

    def levels(self) -> int:
        """How many forms the chip has: each tail of its words, then the icon
        alone."""
        return len(self.text().split()) + 1

    def level(self) -> int:
        return self._level

    def width_at(self, level: int) -> int:
        return self._width_for(" ".join(self.text().split()[level:]))

    def set_level(self, level: int) -> None:
        if level != self._level:
            self._level = level
            self.updateGeometry()
            self.update()

    def shown_text(self) -> str:
        """The longest tail of the text's words that fits the chip's width."""
        words = self.text().split()
        for i in range(len(words)):
            tail = " ".join(words[i:])
            if self._width_for(tail) <= self.width():
                return tail
        return ""

    def sizeHint(self):
        # exact, because QToolButton adds ~10px of its own around the text and
        # that shows as a gap between the icon and the text
        w = self.width_at(self._level)
        # the height of one line of text, with or without text: a bare chip
        # is icon-only to QToolButton and came out 1px taller, so the chip
        # shifted when a quiet lane made its first commit
        opt = QStyleOptionToolButton()
        self.initStyleOption(opt)
        opt.toolButtonStyle = Qt.ToolButtonStyle.ToolButtonTextOnly
        h = self.style().sizeFromContents(
            QStyle.ContentsType.CT_ToolButton, opt,
            QSize(0, self.fontMetrics().height()), self).height()
        return QSize(w, h)

    def paintEvent(self, event):
        # the frame from the stylesheet (#CardLane[lane=...]), then the text
        # left-aligned after the icon, so a chip wider than its shown text
        # keeps the slack at the right instead of between icon and text
        shown = self.shown_text()
        opt = QStyleOptionToolButton()
        self.initStyleOption(opt)
        opt.text = ""
        p = QStylePainter(self)
        p.drawComplexControl(QStyle.ComplexControl.CC_ToolButton, opt)
        size = ui_theme.LANE_ICON_PX
        left = (1 + ui_theme.LANE_PAD_PX if shown
                else (self.width() - size) / 2)
        if shown:
            x = int(left) + size + ui_theme.LANE_ICON_GAP_PX
            p.drawItemText(QRect(x, 0, self.width() - x, self.height()),
                           Qt.AlignmentFlag.AlignLeft
                           | Qt.AlignmentFlag.AlignVCenter,
                           opt.palette, self.isEnabled(), shown,
                           QPalette.ColorRole.ButtonText)
        p.end()
        # the stylesheet's own text ink for this state (#CardLane[lane=...])
        state = self.property("lane")
        ink = (Palette.CARDHEAD_SUB if state == "clean"
               else Palette.CARDHEAD_FG if state == "merged"
               else Palette.TEXT)
        _paint(self, self._icon_name, ink, left, size)


class CacheMark(QWidget):
    """Whether the card's conversation is still in Claude's prompt cache
    (app/prompt_cache.py), beside the context badge. A plain box while it
    is, a box with a bright X once it is not. Hidden when nothing says.

    The tooltip counts minutes, so it is asked for (`tip`) as the pointer
    arrives instead of being kept up to date while nobody looks."""

    SIZE = 16   # px, the smallest the X reads at

    def __init__(self, tip, parent=None):
        super().__init__(parent)
        self._tip = tip
        self._state = ""
        self.setFixedSize(self.SIZE + 4, 24)
        self.hide()

    def state(self) -> str:
        return self._state

    def set_state(self, state: str) -> None:
        """"" hides it. The caller tells the header its width changed."""
        self._state = state
        self.refresh_tip()
        self.setVisible(bool(state))
        self.update()

    def refresh_tip(self) -> None:
        text = self._tip() if self._state else ""
        self.setToolTip(text)
        self.setAccessibleName(text.split(":")[0])

    def enterEvent(self, event):
        self.refresh_tip()
        super().enterEvent(event)

    def paintEvent(self, event):
        if not self._state:
            return
        layers = ([("cached", Palette.CARDHEAD_SUB)]
                  if self._state == prompt_cache.CACHED else
                  [("uncached", Palette.CARDHEAD_SUB),
                   ("uncached_x", Palette.CARDHEAD_FG)])
        for name, ink in layers:
            # a pixel down: text sits below the middle of its line, and the
            # box read as floating above the percentage
            _paint(self, name, ink, (self.width() - self.SIZE) // 2,
                   self.SIZE, down=1)


class IconLabel(QLabel):
    """The Lanes label, and the textless folder icon before the path. Its
    `forced` property dims the text, so the icon dims with it."""

    def __init__(self, icon_name: str, text: str, parent=None,
                 icon_px: int = ICON_SIZE):
        super().__init__(text, parent)
        self._icon_name = icon_name
        self._icon_px = icon_px

    def paintEvent(self, event):
        super().paintEvent(event)
        ink = Palette.TEXT_DIM if self.property("forced") else Palette.TEXT
        _paint(self, self._icon_name, ink, 0, self._icon_px)
