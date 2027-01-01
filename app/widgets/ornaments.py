"""Manuscript ornaments, painted with QPainter + QSvgRenderer (no raster
assets). The elaborate illuminated pieces (gilt drop-cap, logo roundel, the
foliate page border with gilt corner medallions) render only when the active
theme sets `illuminated`; otherwise the simple gold-on-dark versions are used,
so the other skins stay clean and light. Most SVG geometry and colours are
lifted from the design handoff's inline data-URIs. The Mechanicus aquila is
drawn by hand.
"""

import os
import math
import time
from functools import lru_cache

from PySide6.QtCore import (QAbstractAnimation, QByteArray, QEasingCurve,
                            QEvent, QObject, QPoint, QPointF, QRect, QRectF,
                            Qt, QTimer,
                            QVariantAnimation, Signal)
from PySide6.QtGui import (QBrush, QColor, QFont, QFontMetrics, QGradient,
                           QImage, QLinearGradient, QPainter, QPainterPath,
                           QPen, QPixmap, QRadialGradient)
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (QApplication, QComboBox, QLabel, QSizePolicy,
                               QToolButton, QWidget)

from .. import ui_theme, usage_poll
from ..ui_theme import Palette


def _mix(a: str, b: str, t: float) -> str:
    """The colour `t` of the way from `a` to `b` (0 is a, 1 is b), as #rrggbb."""
    ca, cb = QColor(a), QColor(b)
    return QColor(round(ca.red() + (cb.red() - ca.red()) * t),
                  round(ca.green() + (cb.green() - ca.green()) * t),
                  round(ca.blue() + (cb.blue() - ca.blue()) * t)).name()


# HSL saturation cap (of 255) that keeps the stopped badge grey
_STOPPED_MAX_SAT = 40


def _stopped_grey() -> str:
    """The count badge of a workspace with no live agent: 40% of the way
    from the empty grey toward body text, a step past an empty row (brighter
    on a dark skin, darker ink on a light one), then drained of colour.
    Adeptus Mechanicus draws its text in green, so the mix alone came out
    mint and read as the idle green."""
    h, s, l, _ = QColor(_mix(Palette.TEXT_DIM, Palette.TEXT, 0.4)).getHsl()
    return QColor.fromHsl(max(h, 0), min(s, _STOPPED_MAX_SAT), l).name()

# --- lifted SVG ornament tiles (transparent grounds; colours are the design's) ---

_BORDER_H = """<svg xmlns='http://www.w3.org/2000/svg' width='220' height='32'>
<line x1='0' y1='3' x2='220' y2='3' stroke='rgb(224,188,86)' stroke-width='1'/>
<line x1='0' y1='29' x2='220' y2='29' stroke='rgb(224,188,86)' stroke-width='1'/>
<path d='M0 16 Q27.5 5 55 16 Q82.5 27 110 16 Q137.5 5 165 16 Q192.5 27 220 16' fill='none' stroke='rgb(122,86,20)' stroke-width='2.8'/>
<path d='M0 16 Q27.5 5 55 16 Q82.5 27 110 16 Q137.5 5 165 16 Q192.5 27 220 16' fill='none' stroke='rgb(232,196,96)' stroke-width='1.4'/>
<g fill='rgb(230,193,90)' stroke='rgb(122,86,20)' stroke-width='0.7'>
<circle cx='27.5' cy='6' r='3.2'/><circle cx='137.5' cy='6' r='3.2'/>
<circle cx='82.5' cy='26' r='3.2'/><circle cx='192.5' cy='26' r='3.2'/></g>
<g fill='rgb(182,46,44)'>
<circle cx='21.5' cy='6' r='1.6'/><circle cx='33.5' cy='6' r='1.6'/>
<circle cx='131.5' cy='6' r='1.6'/><circle cx='143.5' cy='6' r='1.6'/>
<circle cx='76.5' cy='26' r='1.6'/><circle cx='88.5' cy='26' r='1.6'/>
<circle cx='186.5' cy='26' r='1.6'/><circle cx='198.5' cy='26' r='1.6'/></g>
<g fill='rgb(96,156,86)' stroke='rgb(52,104,58)' stroke-width='0.5'>
<circle cx='110' cy='10.5' r='3.1'/><circle cx='105.8' cy='17.5' r='3.1'/>
<circle cx='114.2' cy='17.5' r='3.1'/></g>
<g>
<circle cx='60' cy='16' r='2.7' fill='rgb(40,86,172)'/><circle cx='57.5' cy='11.5' r='2.7' fill='rgb(230,193,90)'/>
<circle cx='52.5' cy='11.5' r='2.7' fill='rgb(40,86,172)'/><circle cx='50' cy='16' r='2.7' fill='rgb(230,193,90)'/>
<circle cx='52.5' cy='20.5' r='2.7' fill='rgb(40,86,172)'/><circle cx='57.5' cy='20.5' r='2.7' fill='rgb(230,193,90)'/>
<circle cx='55' cy='16' r='2.5' fill='rgb(182,46,44)'/>
<circle cx='170' cy='16' r='2.7' fill='rgb(230,193,90)'/><circle cx='167.5' cy='11.5' r='2.7' fill='rgb(40,86,172)'/>
<circle cx='162.5' cy='11.5' r='2.7' fill='rgb(230,193,90)'/><circle cx='160' cy='16' r='2.7' fill='rgb(40,86,172)'/>
<circle cx='162.5' cy='20.5' r='2.7' fill='rgb(230,193,90)'/><circle cx='167.5' cy='20.5' r='2.7' fill='rgb(40,86,172)'/>
<circle cx='165' cy='16' r='2.5' fill='rgb(182,46,44)'/></g></svg>"""

_BORDER_V = """<svg xmlns='http://www.w3.org/2000/svg' width='32' height='220'>
<line x1='3' y1='0' x2='3' y2='220' stroke='rgb(224,188,86)' stroke-width='1'/>
<line x1='29' y1='0' x2='29' y2='220' stroke='rgb(224,188,86)' stroke-width='1'/>
<path d='M16 0 Q5 27.5 16 55 Q27 82.5 16 110 Q5 137.5 16 165 Q27 192.5 16 220' fill='none' stroke='rgb(122,86,20)' stroke-width='2.8'/>
<path d='M16 0 Q5 27.5 16 55 Q27 82.5 16 110 Q5 137.5 16 165 Q27 192.5 16 220' fill='none' stroke='rgb(232,196,96)' stroke-width='1.4'/>
<g fill='rgb(230,193,90)' stroke='rgb(122,86,20)' stroke-width='0.7'>
<circle cx='6' cy='27.5' r='3.2'/><circle cx='6' cy='137.5' r='3.2'/>
<circle cx='26' cy='82.5' r='3.2'/><circle cx='26' cy='192.5' r='3.2'/></g>
<g fill='rgb(182,46,44)'>
<circle cx='6' cy='21.5' r='1.6'/><circle cx='6' cy='33.5' r='1.6'/>
<circle cx='6' cy='131.5' r='1.6'/><circle cx='6' cy='143.5' r='1.6'/>
<circle cx='26' cy='76.5' r='1.6'/><circle cx='26' cy='88.5' r='1.6'/>
<circle cx='26' cy='186.5' r='1.6'/><circle cx='26' cy='198.5' r='1.6'/></g>
<g fill='rgb(96,156,86)' stroke='rgb(52,104,58)' stroke-width='0.5'>
<circle cx='10.5' cy='110' r='3.1'/><circle cx='17.5' cy='105.8' r='3.1'/>
<circle cx='17.5' cy='114.2' r='3.1'/></g>
<g>
<circle cx='16' cy='60' r='2.7' fill='rgb(40,86,172)'/><circle cx='11.5' cy='57.5' r='2.7' fill='rgb(230,193,90)'/>
<circle cx='11.5' cy='52.5' r='2.7' fill='rgb(40,86,172)'/><circle cx='16' cy='50' r='2.7' fill='rgb(230,193,90)'/>
<circle cx='20.5' cy='52.5' r='2.7' fill='rgb(40,86,172)'/><circle cx='20.5' cy='57.5' r='2.7' fill='rgb(230,193,90)'/>
<circle cx='16' cy='55' r='2.5' fill='rgb(182,46,44)'/>
<circle cx='16' cy='170' r='2.7' fill='rgb(230,193,90)'/><circle cx='11.5' cy='167.5' r='2.7' fill='rgb(40,86,172)'/>
<circle cx='11.5' cy='162.5' r='2.7' fill='rgb(230,193,90)'/><circle cx='16' cy='160' r='2.7' fill='rgb(40,86,172)'/>
<circle cx='20.5' cy='162.5' r='2.7' fill='rgb(230,193,90)'/><circle cx='20.5' cy='167.5' r='2.7' fill='rgb(40,86,172)'/>
<circle cx='16' cy='165' r='2.5' fill='rgb(182,46,44)'/></g></svg>"""

_MEDALLION = """<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 46 46'>
<ellipse cx='23' cy='8' rx='3.6' ry='7' fill='rgb(40,86,172)'/>
<ellipse cx='23' cy='38' rx='3.6' ry='7' fill='rgb(40,86,172)'/>
<ellipse cx='8' cy='23' rx='7' ry='3.6' fill='rgb(40,86,172)'/>
<ellipse cx='38' cy='23' rx='7' ry='3.6' fill='rgb(40,86,172)'/>
<ellipse cx='12.4' cy='12.4' rx='5.6' ry='3' fill='rgb(182,46,44)' transform='rotate(45 12.4 12.4)'/>
<ellipse cx='33.6' cy='12.4' rx='5.6' ry='3' fill='rgb(182,46,44)' transform='rotate(-45 33.6 12.4)'/>
<ellipse cx='12.4' cy='33.6' rx='5.6' ry='3' fill='rgb(182,46,44)' transform='rotate(-45 12.4 33.6)'/>
<ellipse cx='33.6' cy='33.6' rx='5.6' ry='3' fill='rgb(182,46,44)' transform='rotate(45 33.6 33.6)'/>
<circle cx='23' cy='23' r='6.6' fill='rgb(230,193,90)' stroke='rgb(122,86,20)' stroke-width='1'/>
<circle cx='23' cy='23' r='2.8' fill='rgb(182,46,44)'/></svg>"""

_DROPCAP_VINE = """<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 56 56'>
<g stroke='rgba(255,255,255,0.78)' stroke-width='1.3' fill='none'>
<path d='M6 6 Q17 9 14 20'/><path d='M50 6 Q39 9 42 20'/>
<path d='M6 50 Q17 47 14 36'/><path d='M50 50 Q39 47 42 36'/></g>
<g fill='rgba(255,255,255,0.72)'>
<circle cx='15' cy='20' r='1.8'/><circle cx='41' cy='20' r='1.8'/>
<circle cx='15' cy='36' r='1.8'/><circle cx='41' cy='36' r='1.8'/></g></svg>"""

_ROUNDEL_VINE = """<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 48 48'>
<g stroke='rgba(255,255,255,0.8)' stroke-width='1.4' fill='none'>
<path d='M8 8 Q18 12 15 22'/><path d='M40 8 Q30 12 33 22'/>
<path d='M8 40 Q18 36 15 26'/><path d='M40 40 Q30 36 33 26'/></g></svg>"""

# --- Adeptus Mechanicus SVG ornaments ---
# The cog and circuit come from the cogitator handoff. The aquila is redrawn.

# The crest plaque's glass. The aquila's cut lines are strokes in this colour,
# so they read as gaps in the glass. The bloom lifts the glass a little around
# the crest, which leaves the heads a faint dark outline.
_MECH_GLASS = "#05140d"

# The double-headed aquila, phosphor green. Only the right half is drawn; <use>
# mirrors it about x=120. The wings go first: seven fanned feathers on a solid
# root, under a curved arm. The head, breast, talons and tail go on top with a
# glass-coloured stroke. At 32px tall that stroke is the only thing keeping the
# heads and breast from melting into the wing roots. It also runs down x=120,
# which splits the breast and tail in two.
_AQUILA = f"""<svg xmlns='http://www.w3.org/2000/svg' xmlns:xlink='http://www.w3.org/1999/xlink' viewBox='0 0 240 72'>
<defs><linearGradient id='g' gradientUnits='userSpaceOnUse' x1='0' y1='0' x2='0' y2='72'>
<stop offset='0' stop-color='#b4ffd9'/><stop offset='0.55' stop-color='#5fe8ac'/>
<stop offset='1' stop-color='#2f9a76'/></linearGradient>
<g id='wing'>
<polygon points='147.2,30.6 231.5,10.6 223.1,19.2 147.8,33.4'/>
<polygon points='147.8,33.6 216.5,26.1 210.2,32.6 148,36.4'/>
<polygon points='148,36.6 205.5,37.5 200.4,42.8 147.9,39.4'/>
<polygon points='147.9,39.6 196.8,46.6 192.5,51 147.4,42.3'/>
<polygon points='147.4,42.5 189.5,54.1 185.7,58 146.6,45.2'/>
<polygon points='146.5,45.4 183.2,60.6 179.8,64.2 145.4,48'/>
<polygon points='145.3,48.2 177.5,66.5 174.3,69.9 143.9,50.6'/>
<polygon points='124,37 150.3,27.4 151.5,31.7 152,36 151.8,40.4 150.9,44.7 149.4,48.8'/>
<path d='M130 26 C146 15 176 7 238 1 C206 11 178 18 152 28 C145 30 140 33 136 35 Z'/></g>
<g id='body'>
<path d='M120 31 L120 13 C120 6 124.5 2 130.5 2 C135.5 2 138.5 3.8 140.5 6 L144 6.3 C149.5 6.8 152.5 10 152.5 14.5 C152.5 17.5 151 20 148.5 22 C148.5 19 147.5 17 145 16.3 L141 16 C139 18 137 20 135.5 22.5 L134.5 25 L138 26 L142 32 L120 61 Z'/>
<path d='M126 45 L136 53.5 L145 56.5 L143.5 61 L138.5 60 L142 66 L138 68 L134.5 62.5 L134 69.5 L129.5 69.5 L129.5 59.5 L122.5 51 Z'/>
<polygon points='120,59 126,54.5 123.5,71.5 120,72'/></g></defs>
<g fill='url(#g)'><use xlink:href='#wing'/><use xlink:href='#wing' transform='matrix(-1 0 0 1 240 0)'/></g>
<g fill='url(#g)' stroke='{_MECH_GLASS}' stroke-width='2' stroke-linejoin='round'>
<use xlink:href='#body'/><use xlink:href='#body' transform='matrix(-1 0 0 1 240 0)'/></g>
<g fill='{_MECH_GLASS}'><circle cx='135' cy='8.4' r='1.7'/><circle cx='105' cy='8.4' r='1.7'/></g></svg>"""

_COG = """<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 48 48'>
<polygon points='46,24 39.9,28.3 43,35 35.7,35.7 35,43 28.3,39.9 24,46 19.7,39.9 13,43 12.3,35.7 5,35 8.1,28.3 2,24 8.1,19.7 5,13 12.3,12.3 13,5 19.7,8.1 24,2 28.3,8.1 35,5 35.7,12.3 43,13 39.9,19.7' fill='none' stroke='#5fe8ac' stroke-width='2.2'/>
<g stroke='#5fe8ac' stroke-width='1.3'>
<line x1='24' y1='11' x2='24' y2='37'/><line x1='11' y1='24' x2='37' y2='24'/>
<line x1='15' y1='15' x2='33' y2='33'/><line x1='33' y1='15' x2='15' y2='33'/></g></svg>"""

_SERVO_CIRCUIT = """<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 54 54'>
<g stroke='rgba(90,232,172,0.55)' stroke-width='1' fill='none'>
<path d='M8 8 h9 v-3'/><path d='M46 8 h-9 v-3'/>
<path d='M8 46 h9 v3'/><path d='M46 46 h-9 v3'/></g></svg>"""


def _since(seconds: float) -> str:
    """A compact duration for the usage pills' tooltips: "42s", "4m", "1h05m"."""
    total = int(max(0, seconds))
    if total < 60:
        return f"{total}s"
    if total < 3600:
        return f"{total // 60}m"
    h, m = divmod(total // 60, 60)
    return f"{h}h{m:02d}m"


def _pixmap(svg: str, w: int, h: int) -> QPixmap:
    pm = QPixmap(w, h)
    pm.fill(Qt.GlobalColor.transparent)
    r = QSvgRenderer(QByteArray(svg.encode("utf-8")))
    p = QPainter(pm)
    r.render(p, QRectF(0, 0, w, h))
    p.end()
    return pm


_LOGO_PATH = os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "assets", "icons", "app_logo.png")


@lru_cache(maxsize=None)
def _logo_pixmap(size: int) -> QPixmap:
    """The bundled hexagon/hive artwork (same source as the window icon,
    see generate_app_icon.py), rasterised once per requested size."""
    src = QPixmap(_LOGO_PATH)
    if src.isNull():
        return src
    return src.scaled(size, size, Qt.AspectRatioMode.KeepAspectRatio,
                      Qt.TransformationMode.SmoothTransformation)


def _gilt(rect: QRectF) -> QRadialGradient:
    """The gold-leaf boss gradient (light at ~32%/26%, deep at the rim)."""
    g = QRadialGradient(rect.left() + rect.width() * 0.32,
                        rect.top() + rect.height() * 0.26,
                        max(rect.width(), rect.height()) * 0.85)
    g.setColorAt(0.0, QColor("#f7e18c"))
    g.setColorAt(0.6, QColor("#c39430"))
    g.setColorAt(1.0, QColor("#8a6218"))
    return g


def _ornament() -> str:
    """Active theme's ornament set: 'manuscript' | 'mechanicus' | ''."""
    return getattr(ui_theme.ACTIVE_THEME, "ornament", "") or ""


def _gunmetal(rect: QRectF) -> QLinearGradient:
    """Brushed-steel casing gradient (top-light → bottom-dark)."""
    g = QLinearGradient(rect.topLeft(), rect.bottomLeft())
    g.setColorAt(0.0, QColor("#414c56"))
    g.setColorAt(0.38, QColor("#2b333a"))
    g.setColorAt(0.72, QColor("#1b2126"))
    g.setColorAt(1.0, QColor("#141a1e"))
    return g


def _chamfered(rect: QRectF, cut: float) -> QPainterPath:
    """`rect` with its four corners cut off at 45 degrees, `cut` px deep."""
    l, t, r, b = rect.left(), rect.top(), rect.right(), rect.bottom()
    path = QPainterPath()
    path.moveTo(l + cut, t)
    for x, y in [(r - cut, t), (r, t + cut), (r, b - cut), (r - cut, b),
                 (l + cut, b), (l, b - cut), (l, t + cut)]:
        path.lineTo(x, y)
    path.closeSubpath()
    return path


class DropCap(QWidget):
    """An illuminated initial. In an illuminated theme it's a gilt tile with a
    painted field, white vine tendrils and a Cinzel capital; otherwise a
    simple gold letter in a thin frame."""

    def __init__(self, text: str = "", parent=None):
        super().__init__(parent)
        self._letter = (text.strip()[:1] or "·").upper()
        self.setFixedSize(30, 34)

    def set_text(self, text: str) -> None:
        letter = (text.strip()[:1] or "·").upper()
        if letter != self._letter:
            self._letter = letter
            self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(1, 1, self.width() - 2, self.height() - 2)
        orn = _ornament()
        odd = ord(self._letter[0]) % 2
        if orn == "manuscript":
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(_gilt(rect))
            p.drawRoundedRect(rect, 4, 4)          # gilt boss
            field = rect.adjusted(3, 3, -3, -3)
            # alternate the painted ground per initial (vermillion / ultramarine)
            p.setBrush(QColor("#8a1f22" if odd else "#173571"))
            p.drawRoundedRect(field, 3, 3)
            p.drawPixmap(field.toRect(), _pixmap(_DROPCAP_VINE, 56, 56))
            self._letter_glyph(p, rect, "Cinzel Decorative", "#f6de86")
        elif orn == "mechanicus":
            # servo-initial: dark green/steel field, phosphor border + circuit
            field = rect.adjusted(1, 1, -1, -1)
            p.setBrush(QColor("#0c3a2a" if odd else "#123138"))
            pen = QPen(QColor("#2f9a76"))
            pen.setWidthF(1.1)
            p.setPen(pen)
            p.drawRoundedRect(field, 4, 4)
            p.drawPixmap(field.toRect(), _pixmap(_SERVO_CIRCUIT, 54, 54))
            self._letter_glyph(p, rect, "Cinzel Decorative", "#9dffcf")
        else:
            p.setBrush(QColor(Palette.BG_ACTIVE))
            pen = QPen(QColor(Palette.ACCENT_GOLD_DIM))
            pen.setWidthF(1.2)
            p.setPen(pen)
            p.drawRoundedRect(rect, 4, 4)
            self._letter_glyph(p, rect, "Constantia", Palette.ACCENT_GOLD)
        p.end()

    def _letter_glyph(self, p, rect, family, color):
        f = QFont(family)
        if not f.exactMatch():
            f = QFont("Cambria")
        f.setPixelSize(18)
        f.setBold(True)
        p.setFont(f)
        p.setPen(QColor(color))
        p.drawText(rect, Qt.AlignmentFlag.AlignCenter, self._letter)


PULSE_PERIOD_S = 1.1


def pulse_phase(now: float | None = None) -> float:
    """The amber "working" breath at `now`: 0 to 1 to 0 every PULSE_PERIOD_S,
    eased like a sine. It reads the monotonic clock, not an animation's own
    start time, so every pulse in the app is at the same point of the breath
    whenever it started."""
    t = time.monotonic() if now is None else now
    return 0.5 - 0.5 * math.cos(2 * math.pi * (t % PULSE_PERIOD_S)
                                / PULSE_PERIOD_S)


def working_pulse(owner: QObject, on_value) -> QVariantAnimation:
    """A looping frame clock that hands `on_value` the shared `pulse_phase`.
    The count badge and the collapsed sidebar rail both use it, so they
    breathe in step. Not started: the owner starts and stops it."""
    anim = QVariantAnimation(owner)
    anim.setStartValue(0.0)
    anim.setEndValue(1.0)
    anim.setDuration(int(PULSE_PERIOD_S * 1000))
    anim.setLoopCount(-1)
    anim.valueChanged.connect(lambda _v: on_value(pulse_phase()))
    return anim


class AgentCountBadge(QWidget):
    """A workspace's agent tally: a rounded badge showing how many agents are
    open, colour-coded by state — pulsing amber while any agent is working,
    green when agents run with no errors, red on error, grey when no agent
    has a live process (asleep, stopped or not started), and a fainter grey
    when empty.
    Colours are read from the live `Palette` at paint time so the badge tracks
    every skin (no per-skin QSS needed). The pulse runs ONLY in the working
    state; every other state is static, so idle rows cost nothing. Clicking it
    emits `clicked` (the row opens its agent dropdown; the click is consumed so
    it never bubbles up to select/switch the workspace)."""

    clicked = Signal()

    # resolved per-paint — Palette attrs are rewritten in place on skin switch
    _STATE_COLOR = {
        "working": lambda: Palette.YELLOW,
        "idle": lambda: Palette.GREEN,
        "error": lambda: Palette.RED,
        "stopped": _stopped_grey,
        "empty": lambda: Palette.TEXT_DIM,
    }

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(30, 30)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("Show this workspace's agents")
        self._count = 0
        self._state = "empty"
        self._pulse = 0.0  # 0..1 breathing factor while working
        self._anim = working_pulse(self, self._on_pulse)

    def set_state(self, count: int, state: str) -> None:
        if state not in self._STATE_COLOR:
            state = "empty"
        changed = count != self._count or state != self._state
        self._count, self._state = count, state
        if state == "working":
            if self._anim.state() != QAbstractAnimation.State.Running:
                self._anim.start()
        else:
            self._anim.stop()
            self._pulse = 0.0
        if changed:
            self.update()

    def _on_pulse(self, value):
        self._pulse = float(value or 0.0)
        self.update()

    def mousePressEvent(self, event):
        # consume the press so it never reaches the row (which would select /
        # switch the workspace); a bare click opens the agent dropdown instead
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
            event.accept()
            return
        super().mousePressEvent(event)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(1, 1, self.width() - 2, self.height() - 2)
        color = QColor(self._STATE_COLOR[self._state]())
        fill = QColor(color)
        fill.setAlpha(38)
        p.setBrush(fill)
        border = QColor(color)
        border.setAlpha(150 + int(90 * self._pulse))  # 150..240, breathes
        pen = QPen(border)
        pen.setWidthF(1.4 + 0.8 * self._pulse)
        p.setPen(pen)
        p.drawRoundedRect(rect, 8, 8)
        f = QFont()
        f.setPixelSize(13)
        f.setBold(True)
        p.setFont(f)
        p.setPen(color)
        p.drawText(rect, Qt.AlignmentFlag.AlignCenter, str(self._count))
        p.end()


# The two states the Windows taskbar overlay can be in. These are FIXED
# constants rather than `Palette` reads, unlike every other badge in this file,
# and deliberately so: the overlay is painted onto the OS taskbar, over whatever
# accent colour the user has chosen there, not onto our own chrome. Following
# the active skin would buy no visual coherence (nothing of ours is next to it)
# while risking a disc that vanishes into the taskbar on a light theme.
# Amber is the app's "working" hue so the two surfaces still read as related;
# blue is a hue nothing else in AI Hive uses, because at 16 pixels colour is the
# only channel that reliably carries a second meaning.
TASKBAR_WORKING = "#d9b24a"   # agents working, none of them asking
TASKBAR_ASKING = "#3b82f6"    # at least one agent is waiting on the user
# no agent is busy or asking, but one or more are idle with a background
# command still running (see TerminalAgent.poll_bg_shell) -- the case that
# used to leave the taskbar silent even though real work was still in
# flight. Violet, not a warm amber/orange shade: WORKING is already warm and
# ASKING is cool blue, and an orange tried here first read as too close to
# WORKING at 16px. Violet sits apart from both on the wheel (roughly equal
# hue distance from amber and blue) and isn't otherwise a "meaning" color in
# this app (no green-for-fine or red-for-error overtone), so it reads as its
# own distinct third signal rather than a shade of either existing one.
TASKBAR_BG_SHELL = "#a855f7"


def taskbar_badge_bgra(text: str, fill: str, size: int):
    """Paint the taskbar overlay disc and return `(w, h, premultiplied BGRA)`.

    Returns exactly what `taskbar_overlay.set_overlay` wants, so the Qt half of
    this feature stops here and the ctypes half never imports Qt.

    Everything about the drawing is in service of legibility at 16 pixels: a
    filled disc rather than an outline (an outline's interior shows the taskbar
    through it), a dark rim so the disc still has an edge when the user's
    taskbar happens to be the same hue, contrast-picked text, and a glyph
    scaled by how many characters it has, since "9+" needs materially more room
    than "3".
    """
    from .terminal_view import contrast_ratio

    size = max(8, int(size))
    img = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(Qt.GlobalColor.transparent)
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setRenderHint(QPainter.RenderHint.TextAntialiasing)

    body = QColor(fill)
    rim = QColor(body.darker(190))
    rim.setAlpha(215)
    inset = max(0.5, size * 0.045)
    disc = QRectF(inset, inset, size - 2 * inset, size - 2 * inset)
    pen = QPen(rim)
    pen.setWidthF(max(1.0, size * 0.07))
    p.setPen(pen)
    p.setBrush(body)
    p.drawEllipse(disc)

    text = str(text or "")
    if text:
        ink = QColor("#101010")
        if contrast_ratio(ink, body) < contrast_ratio(QColor("#ffffff"), body):
            ink = QColor("#ffffff")
        # Segoe UI, not the skin's body font, for the same reason the colours
        # are fixed: this glyph is drawn into Windows' furniture, not ours.
        f = QFont("Segoe UI")
        f.setPixelSize(max(6, int(size * (0.70 if len(text) == 1 else 0.52))))
        f.setBold(True)
        p.setFont(f)
        p.setPen(ink)
        # Centre on the glyph's own INK, not the font's line box: at this size
        # the box's ascent/descent padding visibly drops a digit off-centre.
        # tightBoundingRect is relative to the baseline origin, so the ink runs
        # from baseline+top to baseline+top+height.
        box = QFontMetrics(f).tightBoundingRect(text)
        p.drawText(round(disc.center().x() - box.left() - box.width() / 2.0),
                   round(disc.center().y() - box.top() - box.height() / 2.0),
                   text)
    p.end()

    stride = img.bytesPerLine()
    raw = bytes(img.constBits())
    want = size * 4
    if stride != want:   # 32bpp is already 4-byte aligned, but never assume it
        raw = b"".join(raw[y * stride:y * stride + want] for y in range(size))
    return (size, size, raw)


class BootVeil(QWidget):
    """A quiet cover over a terminal while its child TUI is booting.

    A launching agent is not a blank terminal for the second or two before its
    prompt is live: it paints a half-drawn frame, and at app launch it paints
    that frame at the pre-layout width (the tiling grid sizes the card AFTER
    the child is started, and pyte cannot reflow), so what the user actually
    saw on every reopen was a mangled narrow fragment in the top-left corner
    until the conversation finished replaying. The veil covers exactly that
    window, from the (re)start to `prompt_ready`, and then dissolves.

    It is deliberately the app's existing throbber motif (the sidebar's
    sweeping arc) rather than a new one, colours read from the live `Palette`
    at paint time so it follows every skin. It never takes focus and is
    transparent to the mouse, so the terminal underneath keeps every
    keystroke, and the animation runs ONLY while the veil is up.
    """

    _SPAN = 270 * 16   # arc sweep, in 1/16-degree units (QPainter.drawArc)
    _RING = 30         # ring diameter, px
    _FADE_MS = 260

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setVisible(False)
        self._caption = ""
        self._angle = 0.0
        self._fade = 1.0
        # whether the veil is UP, which is not the same question as
        # `isVisible()`: a card in a hidden workspace is not on screen, yet its
        # launching agent is still booting and must be covered when the user
        # switches to it
        self._up = False
        self._spin = QVariantAnimation(self)
        self._spin.setStartValue(0.0)
        self._spin.setEndValue(360.0)
        self._spin.setDuration(1100)
        self._spin.setLoopCount(-1)
        self._spin.setEasingCurve(QEasingCurve.Type.Linear)
        self._spin.valueChanged.connect(self._on_spin)
        # revealing the conversation is a fade, never a cut: the terminal is
        # already correct underneath by the time this runs
        self._fader = QVariantAnimation(self)
        self._fader.setStartValue(1.0)
        self._fader.setEndValue(0.0)
        self._fader.setDuration(self._FADE_MS)
        self._fader.setEasingCurve(QEasingCurve.Type.InOutQuad)
        self._fader.valueChanged.connect(self._on_fade)
        self._fader.finished.connect(self.dismiss)

    # ------------------------------------------------------------- control ---

    def begin(self, caption: str = "") -> None:
        """Cover the terminal now. Instant, never a fade in: the whole point is
        that the child's first frame is never seen."""
        self._caption = caption
        self._fader.stop()
        self._fade = 1.0
        self._up = True
        # cover the parent NOW rather than trusting a resize to have arrived:
        # a veil that comes up an inch too small leaves the child's fragment
        # showing round its edges, which is the whole thing it exists to hide
        parent = self.parentWidget()
        if parent is not None:
            self.setGeometry(parent.rect())
        self.setVisible(True)
        self.raise_()
        if self._spin.state() != QAbstractAnimation.State.Running:
            self._spin.start()
        self.update()

    def set_caption(self, caption: str) -> None:
        """Other words on a veil that is up."""
        self._caption = caption
        self.update()

    def finish(self) -> None:
        """The conversation is ready: dissolve."""
        if not self._up or self._fader.state() == \
                QAbstractAnimation.State.Running:
            return
        self._fader.start()

    def dismiss(self) -> None:
        """Drop the veil at once (the agent stopped, the user typed, or the
        fade finished). Stopping the spin here is what keeps a card that is
        merely sitting there from animating forever."""
        self._fader.stop()
        self._spin.stop()
        self._fade = 1.0
        self._up = False
        self.setVisible(False)

    def is_active(self) -> bool:
        """Is the veil up? (See `_up`: not the same as being on screen.)"""
        return self._up

    def is_leaving(self) -> bool:
        """Is the veil dissolving after a finish()? It still counts as up."""
        return self._fader.state() == QAbstractAnimation.State.Running

    # ------------------------------------------------------------- painting ---

    def _on_spin(self, value):
        self._angle = float(value or 0.0)
        self.update()

    def _on_fade(self, value):
        self._fade = float(value if value is not None else 1.0)
        self.update()

    def paintEvent(self, event):
        from .terminal_view import legible_color  # avoids an import cycle
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setOpacity(max(0.0, min(1.0, self._fade)))
        bg = QColor(Palette.BG_CONSOLE)
        p.fillRect(self.rect(), bg)
        color = QColor(Palette.ACCENT_GOLD)
        cx = self.width() / 2.0
        cy = self.height() / 2.0 - (9 if self._caption else 0)
        rect = QRectF(cx - self._RING / 2.0, cy - self._RING / 2.0,
                      self._RING, self._RING)
        track = QColor(color)
        track.setAlpha(46)          # faint full ring, so the sweep reads as motion
        pen = QPen(track)
        pen.setWidthF(2.0)
        p.setPen(pen)
        p.drawArc(rect, 0, 360 * 16)
        arc = QPen(color)
        arc.setWidthF(2.4)
        arc.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(arc)
        p.drawArc(rect, int(-self._angle * 16), -self._SPAN)
        if self._caption:
            f = QFont()
            f.setPixelSize(12)
            f.setItalic(True)
            p.setFont(f)
            p.setPen(legible_color(QColor(Palette.TEXT_DIM), bg))
            p.drawText(QRectF(0, cy + self._RING / 2.0 + 10,
                              self.width(), 20),
                       Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop,
                       self._caption)
        p.end()


class WorkspaceSpinner(QWidget):
    """A sweeping-arc throbber with the live WORKING (busy) count at its centre,
    pinned to the right edge of a workspace row. Hidden whenever nothing is
    working (count 0) so the row's right edge stays clear for the hover
    folder/delete buttons; while working it spins in the amber 'working' colour.
    Colour is read from the live `Palette` at paint time, so it tracks every
    skin, and the animation runs ONLY while count > 0 — a resting row is free."""

    _SPAN = 270 * 16  # arc sweep, in 1/16-degree units (QPainter.drawArc)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(26, 26)
        self.setVisible(False)
        self._count = 0
        self._angle = 0.0  # rotating arc start angle (degrees)
        self._anim = QVariantAnimation(self)
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(360.0)
        self._anim.setDuration(1000)
        self._anim.setLoopCount(-1)
        self._anim.setEasingCurve(QEasingCurve.Type.Linear)
        self._anim.valueChanged.connect(self._on_spin)

    def set_count(self, count: int) -> None:
        count = max(0, int(count))
        if count == self._count:
            return
        self._count = count
        if count > 0:
            self.setVisible(True)
            if self._anim.state() != QAbstractAnimation.State.Running:
                self._anim.start()
        else:
            self._anim.stop()
            self.setVisible(False)
        self.update()

    def _on_spin(self, value):
        self._angle = float(value or 0.0)
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        color = QColor(Palette.YELLOW)
        rect = QRectF(3, 3, self.width() - 6, self.height() - 6)
        # faint full-ring track so the sweep reads as motion against it
        track = QColor(color)
        track.setAlpha(48)
        pen = QPen(track)
        pen.setWidthF(2.0)
        p.setPen(pen)
        p.drawArc(rect, 0, 360 * 16)
        # the sweeping arc, rotating clockwise from -_angle
        arc = QPen(color)
        arc.setWidthF(2.4)
        arc.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(arc)
        p.drawArc(rect, int(-self._angle * 16), -self._SPAN)
        # working count, bold, centred
        f = QFont()
        f.setPixelSize(11)
        f.setBold(True)
        p.setFont(f)
        p.setPen(color)
        p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, str(self._count))
        p.end()


class UsagePillBadge(QWidget):
    """The shared body of every top-bar usage readout (Claude plan, Gemini
    5-hour, Gemini weekly): a percent ring, one line of text, and an X that
    appears on hover to close the pill.

    Painted rather than styled, for the same reason as `AgentCountBadge`: the
    colour has to switch on utilization (provider ink -> red at 85%) AND track
    the active skin, and per-state QSS would fight the theme registry. Reading
    `Palette` at paint time gives both for free.

    THE WIDTH IS THE TEXT'S WIDTH, measured with the font `paintEvent` actually
    draws with - the widget's own font at the pill's size, never a bare
    `QFont()`, whose unset family the metrics and the painter resolve to
    DIFFERENT faces (`_measure_width` carries the whole story). One formula, in
    `_measure_width`, for every pill: the Gemini readout used to carry a
    hardcoded `_FIXED_WIDTH = 315` and elide into it, which reserved 630px of
    the bar for two pills whose real content is ~215px each, and which
    truncated anything longer. The two pills sit side by side, so a second
    hand-copy of the formula is the same bug waiting to happen; subclasses
    supply only the TEXT.

    A measurement has TWO inputs, so re-measuring is not a `_set_text` concern
    alone: `changeEvent` re-measures whenever the font moves under a line that
    has not changed, and `_heal_width` widens the pill when painting finds it
    narrower than its own text for any other reason (a screen at another
    scale, a face substituted under the one we asked for). The elide in
    `paintEvent` stays as the last resort it was always meant to be, but it is
    no longer the END of the story: a truncated readout now repairs itself
    instead of sitting there.

    The X costs NO layout width: it FLOATS over the tail of the text, which
    fades out under it for the moment the pointer is inside the pill. Reserving
    a permanent slot for it (the first cut of this) left ~20px of every pill
    blank for the 99% of the time nobody is hovering. What must NOT change is
    the width: the pills sit after the layout's stretch, so a pill that grew on
    hover would shove the whole right-hand cluster (recovery caption, LED
    toggles, theme combo, font steppers, Options) sideways as the pointer
    crossed it. Overlaying keeps that property for free - `_measure_width`
    depends on the text alone, and hovering paints, it never re-measures.

    The widget is a pure VIEW - it never fetches, and it never decides its own
    visibility. A `usage_poll.UsagePoller` fetches off-thread and pushes
    readings and poll health in (`set_usage`, `note_poll_failed`,
    `set_stale_after`), and `is_stale` decides the grey from those; a click on
    the body emits `refreshRequested`, a click on the X emits `closeRequested`,
    a right-click emits `accountMenuRequested` (the login new agents use,
    widgets/pill_account_menu.py) instead of falling through to the top bar's
    own menu, and `TopBar._sync_usage_pills` is the ONE place `setVisible` is
    called (see the two-axis rule there).
    """

    refreshRequested = Signal()
    closeRequested = Signal()
    accountMenuRequested = Signal(object)   # global QPoint
    # the last tooltip line, after the subclass's own "Click to refresh"
    MENU_HINT = "Right-click for accounts"

    _RING = 15          # ring diameter
    _PAD = 8            # horizontal padding inside the pill
    _GAP = 7            # ring -> text gap
    _TEXT_PX = 11       # the pill's text size (the family follows the chrome)
    _TEXT_SLACK = 2     # integer-metrics cushion (see `_measure_width`)
    _CLOSE_W = 14       # the hover X, OVERLAID (see the class docstring)
    _FADE_W = 14        # how far the text fades out ahead of the hovered X
    _RADIUS = 6         # pill corner radius
    _BORDER_W = 1.2
    _FILL_ALPHA, _BORDER_ALPHA = 30, 140          # a live reading
    _FILL_ALPHA_DIM, _BORDER_ALPHA_DIM = 18, 90   # loading or stale

    # COMPACT mode (Options > "Compact usage pills"), for a bar that has no
    # room for six sentences. The pill becomes a capsule: a bigger ring with
    # the percent INSIDE it, then the window ("5h", dimmer) and the countdown.
    # The provider is the colour alone, and "resets in" / the wall clock move
    # to the tooltip, which keeps the full line. The ring sits concentric
    # with the capsule's left cap, so the left padding is what centres it.
    _C_RING = 20        # compact ring diameter (holds a 3-digit number)
    _C_PAD_R = 8        # compact right padding
    _C_GAP = 5          # compact ring -> text gap
    _C_NUM_PX = 12      # the number inside the ring, at most (the
                        # reading that matters most: see `_ring_number_font`)
    _C_NUM_MIN_PX = 7   # floor for the shrink-to-fit
    _C_NUM_AIR = 2.0    # px between the digits and the stroke, each side
    _RING_PEN = 2.2     # ring track and sweep stroke width
    _C_DIM_TEXT_ALPHA = 120  # compact ring when stale, text while loading

    # At or above this the pill turns red whatever the provider: "wrap up",
    # because being cut off mid-task is the thing we're avoiding. Below it a
    # pill wears its provider's ink (`ui_theme.usage_pill_ink`), so three
    # agents' pills stay tellable apart and only the one near its limit
    # changes colour. There is no amber step any more; it would read as a
    # fourth provider.
    _RED = 85.0

    # whose pill this is: "claude", "gemini" or "codex". None keeps the
    # generic green, for a pill with no provider ink.
    _PROVIDER: str | None = None

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(24)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._usage = None          # the provider's Usage reading | None
        self._limit = None          # the headline Limit
        self._text = ""
        self._sized_for = None      # the text the current width was measured for
        # the poll health `usage_poll.UsagePoller` reports, which is what
        # `is_stale` decides from: the error of the current failing streak
        # ("" while healthy), when it started, when the poller tries again,
        # and how old the reading may get before the pill greys
        self._fail_error = ""
        self._fail_at = 0.0
        self._retry_at = 0.0
        self._stale_after = usage_poll.STALE_FLOOR_S
        self._painted_stale = False  # so a tick repaints only on a change
        self._label = False         # prefix the window name (multi-limit plans)
        self._show_left = False     # "79% left" instead of "21% used"
        self._compact = False       # Options > "Compact usage pills"
        # compact mode's two runs of text and the ring's number; `_text` stays
        # the joined line, so every width rule below measures it unchanged
        self._c_label = ""
        self._c_value = ""
        self._c_num = ""
        self._c_pct = None          # the raw percent the ring was drawn for
        self._unreadable = ""     # last error, when we have NO reading at all
        self._loading = False       # a fetch is in flight and we have nothing yet
        # the error of the last failed try, while the poller is still retrying
        # at startup: the pill keeps its "checking..." line and only the
        # tooltip names the error
        self._load_error = ""
        self._hovering = False      # paint the X's scrim over the text tail
        # (text, width) a repair has already been tried for, so a pill that
        # cannot be helped asks exactly once, plus the advance the painter
        # last measured for the text it could not fit (see `_heal_width`)
        self._heal_key = None
        self._painted_advance = 0
        # A child QToolButton rather than a rect hit-tested in mousePressEvent:
        # it consumes its own press, so closing can never be mistaken for the
        # click-to-refresh affordance, and it gets the hover cursor, hover
        # colour and QSS treatment of the other close buttons for free.
        self.close_btn = QToolButton(self)
        self.close_btn.setObjectName("UsagePillClose")
        self.close_btn.setText("✕")
        self.close_btn.setFixedSize(self._CLOSE_W, self._CLOSE_W)
        self.close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.close_btn.setToolTip(
            "Hide this usage readout. The + button beside the auto-restart "
            "label brings it back.")
        self.close_btn.hide()
        self.close_btn.clicked.connect(self.closeRequested)
        self._refresh_text()

    # -- state -----------------------------------------------------------
    def has_reading(self) -> bool:
        """True once a usable reading has arrived."""
        return self._limit is not None

    def has_content(self) -> bool:
        """True when there is anything worth showing - a reading, the can't-read
        pill, OR the loading state. This is one of the TWO factors that decide
        visibility (the other is the user's per-pill preference); the error
        state is content too, and hiding it is what made the readout look
        deleted."""
        return self._limit is not None or bool(self._unreadable) or self._loading

    def mark_loading(self) -> None:
        """A fetch is in flight: say so in place of a number. This is what fills
        the bar at startup, where there is deliberately no cached figure to
        paint (a stored reading goes stale exactly where it matters most)."""
        self._loading = True
        self._load_error = ""
        self._unreadable = ""
        self._fail_error = ""
        self._refresh_text()

    def mark_retrying(self, error: str = "") -> None:
        """The first reads of this run failed and the poller is trying again
        on its fast startup schedule. The line stays "checking...", the same
        as the first fetch: a launch that has not read its number yet is not
        an error, and saying "retrying" on the bar made it look like one. The
        error goes in the tooltip. The can't-read pill is for a source that
        kept failing past the startup window."""
        self._loading = True
        self._load_error = str(error) or "unknown"
        self._unreadable = ""
        self._fail_error = ""
        self._refresh_text()

    def set_usage(self, usage) -> None:
        """Adopt a reading. The poller only calls this with a reading that has
        a number in it, so it also ends any failing streak.

        Never calls `setVisible`: which pills are on the bar is the product of
        a reading AND the user's per-pill preference, and only `TopBar` knows
        both. A reading with no window for THIS pill leaves it without content,
        and `TopBar._sync_usage_pills` hides it for that reason."""
        self._usage = usage
        self._limit = self._pick_limit(usage) if usage is not None else None
        self._unreadable = ""       # a real number supersedes the error pill
        self._loading = False
        self._load_error = ""
        self._fail_error = ""
        self._retry_at = 0.0
        self._refresh_text()

    def mark_unreadable(self, error: str = "") -> None:
        """No reading at all and the last poll failed: say so, in place, rather
        than leave a gap in the bar."""
        self._loading = False
        self._load_error = ""
        self._unreadable = str(error) or "unavailable"
        self._refresh_text()

    def note_poll_failed(self, error: str, at: float, retry_at: float,
                         stale_after: float) -> None:
        """A poll failed while this pill shows a reading. Keep the number. It
        greys only once `is_stale` says so, and the tooltip names the error.
        `at` is kept from the FIRST failure of the streak, so "failing for
        4m" means four minutes, not the time since the latest retry."""
        if not self._fail_error:
            self._fail_at = at
        self._fail_error = str(error) or "unknown"
        self._retry_at = retry_at
        self._stale_after = stale_after
        self._refresh_text()
        self._repaint_if_stale_changed()

    def set_stale_after(self, seconds: float) -> None:
        """How old the reading may get, while polls fail, before it greys. The
        poller moves it with the cadence (6-minute idle polls tolerate an older
        number than 30-second urgent ones)."""
        self._stale_after = float(seconds)
        self._repaint_if_stale_changed()

    def is_stale(self, now: float | None = None) -> bool:
        """True when the number on the pill should not be trusted: polls have
        been failing and the reading is older than `_stale_after`, or a reset
        has passed since the reading was taken (the percent then belongs to a
        window that is over). One failed poll is NOT stale. The number it
        leaves up is a cadence old at most, and was right when read."""
        if self._loading or self._limit is None:
            return False
        now = time.time() if now is None else now
        fetched = float(getattr(self._usage, "fetched_at", 0.0) or 0.0)
        resets_at = getattr(self._limit, "resets_at", None)
        if resets_at is not None and fetched < resets_at <= now:
            return True
        return bool(self._fail_error) and now - fetched > self._stale_after

    def _repaint_if_stale_changed(self) -> None:
        stale = self.is_stale()
        if stale != self._painted_stale:
            self._painted_stale = stale
            self.update()

    def mark_absent(self) -> None:
        """This readout has nothing to show and never will this run (no login).
        Clears every kind of content, so no later re-sync can resurrect it."""
        self._loading = False
        self._load_error = ""
        self._unreadable = ""
        self._fail_error = ""
        self._limit = None
        self._usage = None
        self._refresh_text()

    def set_show_left(self, on: bool) -> None:
        """Word the number as what remains ("79% left") or what is spent
        ("21% used"), the Options switch "Show usage left". The ring follows
        the number on the text, so a full ring means a full allowance when
        this is on. The red warning still keys on USED percent: 85% used is
        15% left, and the colour means the same thing either way."""
        on = bool(on)
        if on == self._show_left:
            return
        self._show_left = on
        self._refresh_text()
        self.update()     # the ring sweep changes even if the text width doesn't

    def set_compact(self, on: bool) -> None:
        """Options > "Compact usage pills": the short capsule instead of the
        sentence (see `_C_RING`). Only the bar line changes; the tooltip keeps
        the full wording, so nothing is lost, only moved under the pointer."""
        on = bool(on)
        if on == self._compact:
            return
        self._compact = on
        self._sized_for = None      # same data, new geometry: re-measure
        self._heal_key = None
        self._refresh_text()
        self._place_close_btn()
        self.update()

    def tick(self) -> None:
        """Re-render the countdown from the clock alone (no network). Repaints
        only when the visible string or the stale state actually changes, so
        the tick costs nothing while the minute digit is unchanged."""
        self._refresh_text()
        self._repaint_if_stale_changed()

    def _failure_lines(self) -> list[str]:
        """The tooltip's account of a failing streak: what failed, for how
        long, and when the next try is. Empty while polls are healthy."""
        if not self._fail_error:
            return []
        now = time.time()
        lines = [f"Refresh failing for {_since(now - self._fail_at)}: "
                 f"{self._fail_error}"]
        if self._retry_at > now:
            lines.append(f"Next try in {_since(self._retry_at - now)}")
        return lines

    # -- rendering -------------------------------------------------------
    def _refresh_text(self) -> None:
        if self._compact:
            self._refresh_compact_text()
            return
        if self._loading:
            text = self._loading_text()
        elif self._limit is not None:
            text = self._format_limit()
        elif self._unreadable:
            text = self._unreadable_text()
        else:
            text = ""
        self._set_text(text)

    def _refresh_compact_text(self) -> None:
        """Compact mode's line: window label + countdown, with the percent in
        the ring. The number is NOT part of `_text`, so a percent that moves
        under an unchanged countdown repaints here; `_set_text` alone would
        see the same line and skip it."""
        label = value = num = ""
        if self._loading:
            label, value = self._compact_label(), "…"
        elif self._limit is not None:
            label, value = self._compact_label(), self._compact_countdown()
            num = self._compact_number()
        elif self._unreadable:
            label = self._compact_label()
        # the raw percent, not the rounded number: 84.9 -> 85.1 is the same
        # "85" but crosses into red, and the ring's sweep moves with it too
        pct = self._limit.percent if self._limit is not None else None
        moved = num != self._c_num or pct != self._c_pct
        self._c_label, self._c_value, self._c_num = label, value, num
        self._c_pct = pct
        self._set_text(" ".join(t for t in (label, value) if t))
        if moved:
            self.update()

    def _compact_number(self) -> str:
        """The ring's number, used or left. Never rounded onto the end of the
        scale: "100" used (or "0" left) means the window IS spent, the state
        the full pill spells "limit reached", so 99.8% reads 99 (1 left)."""
        used = max(0.0, min(100.0, self._limit.percent))
        n = round(100.0 - used if self._show_left else used)
        if 0.0 < used < 100.0:
            n = min(max(n, 1), 99)
        return str(n)

    # the provider's name, for a compact pill that has no window to name
    _COMPACT_NAMES = {"claude": "Claude", "gemini": "Gemini", "codex": "GPT",
                      "grok": "Grok", "muse": "Muse"}

    def _compact_label(self) -> str:
        """The window this pill tracks, as short as it goes: "5h", "7d",
        "mo". A pill that cannot name its window (no reading yet, or a
        provider that did not say) names its provider instead, so a grey
        loading or can't-read capsule is never an anonymous blank."""
        lim = self._limit
        short = ""
        if lim is not None:
            short = getattr(lim, "short", "") or ""
            if not short and hasattr(lim, "window_labels"):
                short = lim.window_labels()[0]
        if short == "Monthly":
            short = "mo"
        if short:
            return short
        window = getattr(self, "window", None)
        if window == "weekly":
            return "7d"
        if window == "five_hour":
            return "5h"
        return self._COMPACT_NAMES.get(self._PROVIDER or "", "")

    def _compact_countdown(self) -> str:
        """Time to the reset, minutes only where they matter: "18m",
        "1h26m", then "22h" and "6d23h" past ten hours, where a minute digit
        is noise that only widens the pill."""
        from .. import claude_usage

        resets_at = getattr(self._limit, "resets_at", None)
        if resets_at is None:
            return ""
        left = resets_at - time.time()
        if left <= 0:
            return "now"
        if left >= 10 * 3600:
            return claude_usage.format_countdown_dh(left)
        return claude_usage.format_countdown(left)

    def _loading_tip(self, reading: str) -> str:
        """The loading tooltip, plus the failure a startup retry is working
        through."""
        if not self._load_error:
            return reading
        return "\n".join((reading,
                          f"The last try failed: {self._load_error}.",
                          "Trying again shortly, no need to click."))

    def _set_text(self, text: str) -> None:
        tip = self._build_tooltip()
        if tip:
            tip = f"{tip}\n{self.MENU_HINT}"
        if text == self._text and self._sized_for == text:
            self.setToolTip(tip)   # age keeps moving even when the line doesn't
            return
        self._text = text
        self.setToolTip(tip)
        self._resize_to_text()
        self.update()

    def _resize_to_text(self) -> None:
        """Re-assert the width the CURRENT text needs with the CURRENT font.

        Separate from `_set_text` because the text is only one of the two
        inputs to the measurement: the FONT is the other, and it changes
        underneath a pill whose line has not moved (a QSS re-apply, a theme
        swap, the widget landing on a screen at another scale). Everything
        that can invalidate a measurement calls this, so there is exactly one
        place the width is set."""
        self._sized_for = self._text
        self.setFixedWidth(self._measure_width(self._text))

    def _measure_width(self, text: str) -> int:
        """[pad][ring][gap][text][pad]. The one width formula, for every pill.

        The X is deliberately NOT a term here: it floats over the text's tail,
        so it costs no width and hovering can never resize the pill.

        THE FONT MEASURED HERE MUST BE THE FONT `paintEvent` DRAWS WITH, and
        making that true takes both halves of `_text_font`:

        * the FAMILY comes from `self.font()`. A bare `QFont()` leaves the
          family unset, and the two consumers resolve an unset family
          DIFFERENTLY - `QFontMetrics` falls back to the application font,
          while `QPainter.setFont` resolves it against the widget's own font
          (what QSS put there). Those agree only while the chrome family IS
          the application default, which is exactly the machine this was
          written on; `setup_application` deliberately picks "Inter" over
          "Segoe UI" whenever Inter is installed, and on that machine every
          pill measured Segoe UI and painted Inter, so `paintEvent`'s
          `elidedText` - insurance only - truncated a pill that had been
          sized "correctly" (reported live, with a pill reading
          "5h 86% used, resets n..." beside 70px of unused width).
        * the metrics are bound to this widget (`self` as the paint device),
          never a bare `QFontMetrics(font)`: unbound, Qt resolves against the
          PRIMARY screen's DPI while painting uses whatever screen the widget
          is actually on, which diverges on a mixed-DPI multi-monitor setup.

        `_TEXT_SLACK` is a rounding cushion, not a design margin: the metrics
        are integers and a fractional device pixel ratio can make the run laid
        out at paint time a hair wider than the advance measured here, which
        would elide a pill sized to the exact pixel.
        """
        fm = QFontMetrics(self._text_font(), self)
        return self._chrome_width() + fm.horizontalAdvance(text)

    def _chrome_width(self) -> int:
        """Everything in the width that is not the text itself."""
        pad_l, ring, gap, pad_r, _radius = self._geom()
        if self._compact and not self._text:
            # a bare ring (a reading with no window and no reset): no gap,
            # and the right cap mirrors the left so the ring sits centred
            return pad_l * 2 + ring
        return pad_l + ring + gap + pad_r + self._TEXT_SLACK

    def _geom(self) -> tuple[float, int, int, int, float]:
        """(left pad, ring, ring->text gap, right pad, corner radius) for the
        current mode. Compact is a capsule whose ring is concentric with its
        left cap."""
        if not self._compact:
            return self._PAD, self._RING, self._GAP, self._PAD, self._RADIUS
        h = self.height()
        return ((h - self._C_RING) / 2.0, self._C_RING, self._C_GAP,
                self._C_PAD_R, h / 2.0)

    def _text_font(self) -> QFont:
        """The pill's text font: the widget's own family (so it follows the
        chrome the QSS gives everything else) at the pill's own size. NOT a
        bare `QFont()` - see `_measure_width` for what that costs."""
        f = QFont(self.font())
        f.setPixelSize(self._TEXT_PX)
        return f

    def _ring_number_font(self, text: str, ring_d: float) -> QFont:
        """The compact ring's number font: bold, as big as `_C_NUM_PX` and
        shrunk a pixel at a time until the digits fit inside the stroke.
        The number is the reading people look at the bar for, so one and two
        digits get the full size; only "100" steps down. Measured, not a
        table, because the family follows the chrome. The room is the chord
        at the digits' top and bottom edge, since a circle narrows away from
        its middle, less `_C_NUM_AIR` either side so no digit touches it."""
        f = self._text_font()
        f.setBold(True)
        r = (ring_d - self._RING_PEN) / 2.0    # the stroke's inner edge
        for px in range(self._C_NUM_PX, self._C_NUM_MIN_PX - 1, -1):
            f.setPixelSize(px)
            box = QFontMetrics(f, self).tightBoundingRect(text)
            half_h = min(box.height() / 2.0, r)
            chord = 2.0 * math.sqrt(r * r - half_h * half_h)
            if box.width() <= chord - 2 * self._C_NUM_AIR:
                break
        return f

    def changeEvent(self, event):
        """A font the pill did not choose can still change under it (QSS
        re-applied on a theme swap, the application font changing, a style
        change). The line is unchanged, so `_set_text` would early-return and
        leave the pill at a width measured for the OLD face - which paints as
        a truncated readout in a pill with room to spare."""
        super().changeEvent(event)
        # `getattr`, not `self._text`: Qt polishes the widget from inside
        # QWidget.__init__, so a style/font change can land before this
        # class's own state exists
        if event.type() in (QEvent.Type.FontChange,
                            QEvent.Type.ApplicationFontChange,
                            QEvent.Type.StyleChange) and getattr(
                                self, "_text", ""):
            self._heal_key = None
            self._resize_to_text()
            self.update()

    # -- subclass hooks --------------------------------------------------
    def _loading_text(self) -> str:
        return "usage, checking..."

    def _pick_limit(self, usage):
        """Which of the reading's windows this pill shows."""
        raise NotImplementedError

    def _format_limit(self) -> str:
        raise NotImplementedError

    def _unreadable_text(self) -> str:
        return "usage limit unreadable, click to refresh"

    def _build_tooltip(self) -> str:
        return ""

    # -- interaction -----------------------------------------------------
    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._place_close_btn()

    def _place_close_btn(self) -> None:
        pad_r = self._geom()[3]
        self.close_btn.move(int(self.width() - pad_r - self._CLOSE_W),
                            int((self.height() - self._CLOSE_W) / 2))

    def enterEvent(self, event):
        self._hovering = True
        self.close_btn.setVisible(True)
        self.update()          # repaint so the text fades under the X
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovering = False
        self.close_btn.setVisible(False)
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            # show the fetch immediately: a click with no visible response reads
            # as a dead pill, and the Gemini fetch takes ~3s
            self.mark_loading()
            self.refreshRequested.emit()
            event.accept()
            return
        super().mousePressEvent(event)

    def contextMenuEvent(self, event):
        # accepted, so the top bar's own right-click menu stays closed
        self.accountMenuRequested.emit(event.globalPos())
        event.accept()

    def _color(self) -> QColor:
        ink = ui_theme.usage_pill_ink(self._PROVIDER) if self._PROVIDER else None
        if self._loading or self._limit is None or self.is_stale():
            # a compact pill has no name on it, so its colour IS its name:
            # it stays in its provider's ink and `paintEvent` fades it
            # instead of greying it out
            if self._compact and ink:
                return QColor(ink)
            return QColor(Palette.TEXT_DIM)
        if self._limit.percent >= self._RED:
            return QColor(Palette.RED)
        return QColor(ink or Palette.GREEN)

    def paintEvent(self, event):
        if self._limit is None and not self._unreadable and not self._loading:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        color = self._color()
        self._painted_stale = self.is_stale()
        dim = self._loading or self._limit is None or self._painted_stale
        # a compact pill's colour is its provider's name, so at 85% only the
        # RING turns red: two providers' "5h" pills in the red must still be
        # tellable apart (the full pill has its name written on it)
        ring_color = color
        ink_name = (ui_theme.usage_pill_ink(self._PROVIDER)
                    if self._PROVIDER else None)
        if (self._compact and ink_name and not dim
                and self._limit.percent >= self._RED):
            color = QColor(ink_name)
        rect = QRectF(0.5, 0.5, self.width() - 1, self.height() - 1)
        fill = QColor(color)
        fill.setAlpha(self._FILL_ALPHA_DIM if dim else self._FILL_ALPHA)
        p.setBrush(fill)
        border = QColor(color)
        border.setAlpha(self._BORDER_ALPHA_DIM if dim else self._BORDER_ALPHA)
        pen = QPen(border)
        pen.setWidthF(self._BORDER_W)
        p.setPen(pen)
        pad_l, ring_d, gap, pad_r, radius = self._geom()
        p.drawRoundedRect(rect, radius, radius)
        # compact keeps the provider's ink in every state (see `_color`), so
        # a reading that cannot be trusted fades instead of going grey
        ink = QColor(color)
        ring_ink = QColor(ring_color)
        if self._compact and dim:
            # stale fades the ring alone: the numbers it still shows must
            # stay readable (a faded ink drops to ~2:1 on the light themes).
            # Loading and can't-read have no number, so their text fades too.
            ring_ink.setAlpha(self._C_DIM_TEXT_ALPHA)
            if self._limit is None:
                ink.setAlpha(self._C_DIM_TEXT_ALPHA)
        # percent ring: faint full track + a filled sweep from 12 o'clock
        top = (self.height() - ring_d) / 2.0
        ring = QRectF(pad_l, top, ring_d, ring_d)
        track = QColor(ring_color)
        track.setAlpha(55)
        tp = QPen(track)
        tp.setWidthF(self._RING_PEN)
        p.setPen(tp)
        p.drawArc(ring, 0, 360 * 16)
        span = 0
        if self._loading:
            # a bare track already reads as "waiting"; drawing a sweep here
            # would be a number, and there is deliberately no number yet
            pass
        elif self._limit is None:
            # can't-read state: an empty track with a "!" where the sweep goes,
            # so the pill reads as a warning at a glance and not as 0% used.
            bang = self._text_font()
            bang.setBold(True)
            p.setFont(bang)
            p.setPen(ink)
            p.drawText(ring, int(Qt.AlignmentFlag.AlignCenter), "!")
        else:
            span = int(self._ring_percent() / 100.0 * 360 * 16)
        if span:
            ap = QPen(ring_ink)
            ap.setWidthF(self._RING_PEN)
            ap.setCapStyle(Qt.PenCapStyle.RoundCap)
            p.setPen(ap)
            p.drawArc(ring, 90 * 16, -span)   # clockwise from 12 o'clock
        if self._compact and self._c_num:
            num = self._ring_number_font(self._c_num, ring_d)
            p.setFont(num)
            # opaque even when stale: the arc fades, the reading must not
            p.setPen(QColor(ring_color))
            # centred on the digits' own box, not the font's line box: at
            # this size AlignCenter sat the digits a pixel high, off the
            # ring's centre, because the line box counts descender room
            box = QFontMetrics(num, self).tightBoundingRect(self._c_num)
            p.drawText(QPointF(ring.center().x() - box.width() / 2.0 - box.left(),
                               ring.center().y() - box.height() / 2.0 - box.top()),
                       self._c_num)
        p.setFont(self._text_font())
        p.setPen(ink)
        text_x = pad_l + ring_d + gap
        # the pill is sized for this exact string, so the elide is insurance
        # only (a subclass could yet hand us something longer than it measured)
        avail = self.width() - text_x - pad_r
        fm = p.fontMetrics()
        advance = fm.horizontalAdvance(self._text)
        if advance > avail:
            self._heal_width(advance)
        align = int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        if self._compact and self._c_label and advance <= avail:
            # two runs: the window label a step quieter than the countdown,
            # which is what tells "5h" (the window) from "18m" (the time left)
            # without a word or a glyph between them
            # the theme's own dim text, not a faded ink: a faded ink loses
            # its contrast on the light themes
            quiet = QColor(Palette.TEXT_DIM)
            quiet.setAlpha(ink.alpha())
            p.setPen(quiet)
            p.drawText(QRectF(text_x, 0, max(0, avail), self.height()), align,
                       self._c_label)
            if self._c_value:
                vx = text_x + fm.horizontalAdvance(self._c_label + " ")
                p.setPen(ink)
                p.drawText(QRectF(vx, 0, max(0, text_x + avail - vx),
                                  self.height()), align, self._c_value)
        else:
            elided = fm.elidedText(self._text, Qt.TextElideMode.ElideRight,
                                   int(max(0, avail)))
            p.drawText(QRectF(text_x, 0, max(0, avail), self.height()), align,
                       elided)
        if self._hovering:
            self._paint_close_scrim(p, color, dim)
        p.end()

    def _ring_percent(self) -> float:
        """How much of the ring the sweep fills: the same number the text
        states, used or left (see `set_show_left`)."""
        used = max(0.0, min(100.0, self._limit.percent))
        return 100.0 - used if self._show_left else used

    def _heal_width(self, advance: int) -> None:
        """Painting found the pill narrower than its own text: widen it,
        instead of quietly truncating a readout.

        The elide inside `paintEvent` is insurance, and insurance firing means
        the width is wrong - from a font that moved under us, a screen at
        another scale, or anything else that leaves the measurement and the
        painting disagreeing. Whatever the cause, the reading is what the user
        came for, so the pill asks for the room again on the next turn of the
        event loop rather than at paint time (resizing inside `paintEvent` is
        how you get a repaint loop).

        CRITICAL: the repair is driven by the ADVANCE THE PAINTER JUST
        MEASURED, not by `_measure_width` alone. Re-running the measurement is
        no repair at all when the measurement is the thing that was wrong -
        it returns the same too-small number and the pill stays truncated
        forever. `p.fontMetrics()` is the one authority that cannot disagree
        with what was drawn, because it IS what drew it.

        `_heal_key` bounds this to ONE attempt per (text, width) state, so a
        pill that cannot be helped asks once rather than spinning. A new
        reading, a new font or a new width all move the key, so a repairable
        state is always retried.
        """
        key = (self._text, self.width())
        if self._heal_key == key:
            return
        self._heal_key = key
        self._painted_advance = int(advance)
        # the context overload, so a pill deleted before the turn comes round
        # cancels the call rather than firing into a dead C++ object
        QTimer.singleShot(0, self, self._reassert_width)

    def _reassert_width(self) -> None:
        want = max(self._measure_width(self._text),
                   self._chrome_width() + self._painted_advance)
        if self.width() != want or self.minimumWidth() != want:
            self._sized_for = self._text
            self.setFixedWidth(want)
            self.update()

    def _paint_close_scrim(self, p, color, dim) -> None:
        """Fade the text out under the hovered X.

        The X owns no layout width, so without this it would sit on top of live
        glyphs and neither would be readable. The scrim is the pill's OWN
        background rebuilt opaque - the flat bar colour with the same tint the
        fill uses - so the covered tail reads as empty pill rather than as a
        patch of some other colour. It is clipped to the rounded outline, or it
        would square off the right-hand corners it paints over.
        """
        ground = QColor(Palette.BG_PANEL)
        a = (self._FILL_ALPHA_DIM if dim else self._FILL_ALPHA) / 255.0
        blend = QColor(
            int(round(ground.red() * (1 - a) + color.red() * a)),
            int(round(ground.green() * (1 - a) + color.green() * a)),
            int(round(ground.blue() * (1 - a) + color.blue() * a)))
        _pad_l, _ring, _gap, pad_r, radius = self._geom()
        x1 = self.width() - pad_r - self._CLOSE_W
        x0 = max(0.0, x1 - self._FADE_W)
        clear = QColor(blend)
        clear.setAlpha(0)
        grad = QLinearGradient(x0, 0.0, float(x1), 0.0)
        grad.setColorAt(0.0, clear)
        grad.setColorAt(1.0, blend)     # PadSpread keeps it solid past x1
        outline = QPainterPath()
        outline.addRoundedRect(QRectF(0.5, 0.5, self.width() - 1,
                                      self.height() - 1),
                               radius, radius)
        p.save()
        p.setClipPath(outline)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(grad)
        p.drawRect(QRectF(x0, 0.0, self.width() - x0, self.height()))
        p.restore()


class PlanUsageBadge(UsagePillBadge):
    """The top-bar readout of one Claude account plan-usage window (5-hour
    session, or 7-day):

        (o) 5h Claude 21% used, resets in 1h20m at 14:49
        (o) 7d Claude 40% used, resets in 3d14h at 09:00

    A percent ring plus one line, in the order the user asked for — countdown
    first ("how long have I got"), wall-clock second, both in LOCAL time. The
    7-day pill's countdown is DAYS+HOURS only (no minutes,
    `claude_usage.format_countdown_dh`) — a week-long window doesn't need
    to-the-minute precision, and "167h23m" (what the ordinary countdown gives a
    multi-day duration) is unreadable at a glance.

    Painted rather than styled, for the same reason as `AgentCountBadge`: the
    colour has to switch on utilization (provider ink -> red at 85%) AND track
    the active skin, and per-state QSS would fight the theme registry. Reading
    `Palette` at paint time gives both for free.

    The widget is a pure VIEW — it never fetches. Its `usage_poll.UsagePoller`
    polls off-thread and pushes readings in via `set_usage`; a click emits `refreshRequested`,
    which is the whole refresh affordance (no extra button in the chrome).

    When a poll fails and there is NO earlier number to grey out, the pill says
    so (`mark_unreadable`) instead of vanishing. Disappearing silently reads as
    "the feature was removed" — it was reported as exactly that after a restart
    that hit an `http 429` with no seed on disk to fall back on. There is now
    NO on-disk seed at all, by design (see `start_usage_polling`): a stored
    number goes stale exactly where it matters most, so the pill opens in the
    LOADING state instead and only ever shows a figure fetched this run. A
    failed first read keeps it loading ("checking...", `mark_retrying`) while
    the poller retries fast; the error pill is for a read that kept failing
    past the startup window, and keeps the click-to-refresh affordance, which
    is the one useful thing a user can do about it.
    """

    _PROVIDER = "claude"

    def __init__(self, parent=None, window: str = "five_hour"):
        super().__init__(parent)
        self.window = window
        # always name the window: two Claude pills (5h and 7d) sit side by
        # side on the bar now, and "which one is this" is the whole point of
        # the label, exactly like the two Gemini pills beside them
        self._label = True

    # -- data in ---------------------------------------------------------
    def _pick_limit(self, usage):
        """This pill's window, never another's: the 5h and 7d pills sit side
        by side, and a fallback would let one silently show the other's
        number. A reading with no such window leaves the pill with no content
        (an API-key user has nothing to show here)."""
        from .. import claude_usage

        return (claude_usage.weekly(usage) if self.window == "weekly"
                else claude_usage.five_hour(usage))

    def _loading_text(self) -> str:
        # deliberately SHORTER than the finished line, so the pill only ever
        # grows when the reading lands (a long loading string makes it snap
        # narrower, which reads as a glitch), and it names its own tracker so
        # four grey pills side by side are still tellable apart
        return ("Claude 7d usage, checking..." if self.window == "weekly"
                else "Claude 5h usage, checking...")

    def _format_limit(self) -> str:
        from .. import claude_usage

        return claude_usage.format_limit(self._limit, with_label=self._label,
                                         days_only=self.window == "weekly",
                                         left=self._show_left)

    def _unreadable_text(self) -> str:
        return ("Claude 7d usage unreadable, click to refresh"
                if self.window == "weekly" else
                "Claude 5h usage unreadable, click to refresh")

    def _build_tooltip(self) -> str:
        from .. import claude_usage
        import time as _time

        if self._loading and self._load_error == "expired":
            return ("Reading the Claude plan usage...\n"
                    "The Claude login has expired. The first Claude agent "
                    "that talks to the API renews it, and the number shows "
                    "up within seconds of that.")
        if self._loading:
            return self._loading_tip("Reading the Claude plan usage...")
        if self._limit is None and self._unreadable == "expired":
            return ("Claude plan usage could not be read.\n"
                    "The Claude login has expired. Starting any Claude agent "
                    "renews it, and this picks it up within seconds.\n"
                    "Click to try again now.")
        if self._limit is None and self._unreadable:
            return ("Claude plan usage could not be read.\n"
                    f"Last attempt failed: {self._unreadable}\n"
                    "The endpoint rate-limits; retries back off automatically.\n"
                    "Click to try again now.")
        if self._usage is None or self._limit is None:
            return "Claude plan usage"
        lines = []
        if self._usage.plan:
            lines.append(f"Claude {self._usage.plan.capitalize()} plan")
        for lim in self._usage.limits:
            lines.append(f"{lim.label}: "
                         + claude_usage.format_limit(
                             lim, days_only=lim.key.startswith("seven_day"),
                             left=self._show_left))
        if self._usage.fetched_at:
            age = claude_usage.format_since(_time.time() - self._usage.fetched_at)
            src = " (cached by Claude)" if self._usage.source == "cache" else ""
            lines.append(f"Updated {age}{src}")
        lines.extend(self._failure_lines())
        lines.append("Click to refresh")
        return "\n".join(lines)


class LogoRoundel(QWidget):
    """The gilt logo roundel: gold-leaf boss, ultramarine inner disc, white
    vine tendrils, gold 'A'. Falls back to the bundled hive-hexagon artwork
    (app/assets/icons/app_logo.png, same source as the window icon) off the
    illuminated theme."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(30, 30)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(1, 1, self.width() - 2, self.height() - 2)
        orn = _ornament()
        if orn == "manuscript":
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(_gilt(rect))
            p.drawEllipse(rect)                         # gilt boss
            disc = rect.adjusted(4, 4, -4, -4)
            dg = QRadialGradient(disc.left() + disc.width() * 0.34,
                                 disc.top() + disc.height() * 0.28,
                                 disc.width() * 0.8)
            dg.setColorAt(0.0, QColor("#2a56b0"))
            dg.setColorAt(1.0, QColor("#163471"))
            p.setBrush(dg)
            p.drawEllipse(disc)                          # ultramarine disc
            p.drawPixmap(disc.toRect(), _pixmap(_ROUNDEL_VINE, 48, 48))
            f = QFont("Cinzel Decorative")
            if not f.exactMatch():
                f = QFont("Cinzel")
            f.setPixelSize(16)
            f.setBold(True)
            p.setFont(f)
            p.setPen(QColor("#f6de86"))
            p.drawText(rect, Qt.AlignmentFlag.AlignCenter, "A")
        elif orn == "mechanicus":
            # radiant green cog with a bright pulsing-looking core
            p.drawPixmap(rect.toRect(), _pixmap(_COG, 48, 48))
            core = rect.center()
            r = rect.width() * 0.16
            cg = QRadialGradient(core, r)
            cg.setColorAt(0.0, QColor("#d6ffe9"))
            cg.setColorAt(0.55, QColor("#4fffc0"))
            cg.setColorAt(1.0, QColor(79, 255, 192, 0))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(cg)
            p.drawEllipse(core, r, r)
        else:
            side = round(rect.width())
            logo = _logo_pixmap(side)
            if logo.isNull():
                f = QFont("Segoe UI Symbol")
                f.setPixelSize(17)
                f.setBold(True)
                p.setFont(f)
                p.setPen(QColor(Palette.ACCENT_GOLD))
                p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "⬡")
            else:
                x = rect.left() + (rect.width() - logo.width()) / 2
                y = rect.top() + (rect.height() - logo.height()) / 2
                p.drawPixmap(round(x), round(y), logo)
        p.end()


# Two open-ended arcs chasing each other, each tipped with a square chevron
# (24-unit grid, round caps). Stroke colour is substituted at paint time.
_REFRESH_GLYPH = """<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24'
 fill='none' stroke='{ink}' stroke-width='1.9' stroke-linecap='round'
 stroke-linejoin='round'>
<path d='M3 12a9 9 0 0 1 9-9 9.75 9.75 0 0 1 6.74 2.74L21 8'/>
<path d='M21 3v5h-5'/>
<path d='M21 12a9 9 0 0 1-9 9 9.75 9.75 0 0 1-6.74-2.74L3 16'/>
<path d='M8 16H3v5'/>
</svg>"""


@lru_cache(maxsize=16)
def _refresh_renderer(ink: str) -> QSvgRenderer:
    return QSvgRenderer(QByteArray(_REFRESH_GLYPH.format(ink=ink).encode()))


class RefreshGlyphButton(QToolButton):
    """The "check for an AI Hive update" button. With no text it paints the
    refresh glyph itself, in the theme's ink: a font glyph (the old "↻") is
    drawn at the chrome's 11px and comes out thin and off-style. With text
    ("Checking...", "Up to date") the stylesheet draws it like any button."""

    GLYPH_INSET = 2   # px between the hover frame and the glyph's box
    # The glyph fills 70% of that box. At full size it dwarfed the header's
    # text; the button (hover frame, click target) stays header-sized.
    GLYPH_SCALE = 0.7

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.text():
            return
        if self.property("attention"):
            ink = Palette.ACCENT_GOLD
        elif self.isEnabled() and self.underMouse():
            ink = Palette.TEXT
        else:
            ink = Palette.TEXT_DIM
        side = ((min(self.width(), self.height()) - 2 * self.GLYPH_INSET)
                * self.GLYPH_SCALE)
        box = QRectF((self.width() - side) / 2, (self.height() - side) / 2,
                     side, side)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        _refresh_renderer(ink).render(p, box)
        p.end()


class PageBorder(QWidget):
    """A mouse-transparent overlay that frames the whole page with the active
    theme's ornament: the manuscript's foliate vine strips + gilt corner
    medallions, or the Mechanicus brushed-steel casing + corner bolts + aquila
    crest. Paints nothing for skins with no ornament."""

    INSET = 6
    THICK = 32
    MED = 46

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._h_tile = None
        self._v_tile = None
        self._medallion = None
        self._aquila = None

    def _tiles(self):
        if self._h_tile is None:      # built lazily, reused across repaints
            self._h_tile = _pixmap(_BORDER_H, 220, 32)
            self._v_tile = _pixmap(_BORDER_V, 32, 220)
            self._medallion = _pixmap(_MEDALLION, self.MED, self.MED)
        return self._h_tile, self._v_tile, self._medallion

    def paintEvent(self, event):
        orn = _ornament()
        if orn == "manuscript":
            self._paint_manuscript()
        elif orn == "mechanicus":
            self._paint_mechanicus()

    def _paint_manuscript(self):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h, ins, t = self.width(), self.height(), self.INSET, self.THICK
        h_tile, v_tile, med = self._tiles()
        strips = [
            (QRectF(ins, ins, w - 2 * ins, t), "h", False),               # top
            (QRectF(ins, h - ins - t, w - 2 * ins, t), "h", False),       # bottom
            (QRectF(ins, ins, t, h - 2 * ins), "v", False),               # left
            (QRectF(w - ins - t, ins, t, h - 2 * ins), "v", True),        # right
        ]
        for rect, orient, flip in strips:
            grad = QLinearGradient(rect.topLeft(),
                                   rect.bottomLeft() if orient == "h"
                                   else rect.topRight())
            grad.setColorAt(0.0, QColor("#22539c" if not flip else "#12305f"))
            grad.setColorAt(1.0, QColor("#12305f" if not flip else "#22539c"))
            p.fillRect(rect, grad)
            p.save()
            p.setClipRect(rect)
            p.drawTiledPixmap(rect, h_tile if orient == "h" else v_tile)
            p.restore()
            pen = QPen(QColor(232, 196, 96, 140))   # gilt keyline
            pen.setWidthF(1.0)
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRect(rect)
        # gilt corner medallions over the strip joints
        m, off = self.MED, 1
        for cx, cy in [(off, off), (w - m - off, off),
                       (off, h - m - off), (w - m - off, h - m - off)]:
            boss = QRectF(cx, cy, m, m)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(_gilt(boss))
            p.drawEllipse(boss)
            p.drawPixmap(boss.toRect(), med)
        p.end()

    def _paint_mechanicus(self):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h, ins, t = self.width(), self.height(), self.INSET, self.THICK
        strips = [
            QRectF(ins, ins, w - 2 * ins, t),               # top
            QRectF(ins, h - ins - t, w - 2 * ins, t),       # bottom
            QRectF(ins, ins, t, h - 2 * ins),               # left
            QRectF(w - ins - t, ins, t, h - 2 * ins),       # right
        ]
        for rect in strips:                                  # brushed gunmetal
            p.fillRect(rect, _gunmetal(rect))
            p.setPen(QPen(QColor(255, 255, 255, 40)))        # top bevel light
            p.drawLine(rect.topLeft(), rect.topRight())
        # green CRT bezel keyline just inside the casing
        bezel = QRectF(ins + t, ins + t, w - 2 * (ins + t), h - 2 * (ins + t))
        pen = QPen(QColor("#2f9a76"))
        pen.setWidthF(1.4)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(bezel, 8, 8)
        # four gunmetal corner bolts
        b = 16
        for bx, by in [(ins + 6, ins + 6), (w - ins - 6 - b, ins + 6),
                       (ins + 6, h - ins - 6 - b), (w - ins - 6 - b, h - ins - 6 - b)]:
            bolt = QRectF(bx, by, b, b)
            bg = QRadialGradient(bolt.left() + b * 0.34, bolt.top() + b * 0.30, b)
            bg.setColorAt(0.0, QColor("#6a747c"))
            bg.setColorAt(1.0, QColor("#1b2024"))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(bg)
            p.drawEllipse(bolt)
        # aquila crest plaque, centered on the top strip. It stays within the
        # strip (2px proud each side): taller, it hung into the top bar and
        # pushed the eye down onto the usage pills under it.
        pw, ph = 146, t + 4
        plaque = QRectF((w - pw) / 2, ins - 2, pw, ph)
        pg = QLinearGradient(plaque.topLeft(), plaque.bottomLeft())
        pg.setColorAt(0.0, QColor("#4a555f"))
        pg.setColorAt(1.0, QColor("#232a30"))
        p.setBrush(pg)
        p.setPen(QPen(QColor("#5a656f")))
        p.drawPath(_chamfered(plaque, 9))
        # dark glass inset with a faint phosphor bloom behind the crest
        glass = _chamfered(plaque.adjusted(1.5, 1.5, -1.5, -1.5), 8)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(_MECH_GLASS))
        p.drawPath(glass)
        # ObjectMode stretches the gradient's unit circle over the glass, so
        # the bloom is an ellipse as wide and tall as the plaque
        bloom = QRadialGradient(0.5, 0.5, 0.5)
        bloom.setCoordinateMode(QGradient.CoordinateMode.ObjectMode)
        bloom.setColorAt(0.0, QColor(95, 232, 172, 60))
        bloom.setColorAt(1.0, QColor(95, 232, 172, 0))
        p.setBrush(bloom)
        p.drawPath(glass)
        p.setPen(QPen(QColor("#2f9a76")))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(glass)
        # drawn as vectors, not a 1x pixmap, so it stays sharp at 150%
        c = plaque.center()
        ah = ph - 4
        aw = ah * 240 / 72
        if self._aquila is None:
            self._aquila = QSvgRenderer(QByteArray(_AQUILA.encode("utf-8")))
        self._aquila.render(p, QRectF(c.x() - aw / 2, plaque.top() + 2, aw, ah))
        p.end()


class ElidingLabel(QLabel):
    """A one-line label that always shows as much of its text as the space it
    was actually given allows, and keeps the whole text in its tooltip.

    Two things make it reliable where hand-rolled elision was not. It re-fits in
    its OWN resizeEvent, so it never has to guess whether the parent has laid
    out yet: setting the text before the first layout used to leave a card
    stranded on a short character-count fallback for the rest of its life, in a
    header with hundreds of free pixels. And it reports a minimal width hint
    (the policy below), so its own natural width can never push its neighbours
    around: with a layout stretch it simply receives every pixel the fixed
    chrome beside it did not take."""

    def __init__(self, parent=None, min_chars: int = 0):
        super().__init__(parent)
        self._full = ""
        self._min_chars = min_chars   # >0 keeps a floor under the shrink
        self.setSizePolicy(QSizePolicy.Policy.Ignored,
                           QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(0)

    def full_text(self) -> str:
        return self._full

    def set_full_text(self, text: str) -> None:
        """Set the text to display and elide it to the current width. The
        tooltip carries the untruncated string."""
        text = " ".join((text or "").split())   # a newline would grow the row
        self._full = text
        self.setToolTip(text)
        self._refit()
        if text:
            # width may still be settling (first layout, a retile in flight):
            # re-fit once the event loop has caught up, which is cheap and
            # makes the truncation match the final geometry
            QTimer.singleShot(0, self, self._refit)  # dies with the label

    def minimumSizeHint(self):
        hint = super().minimumSizeHint()
        if self._min_chars:
            fm = QFontMetrics(self.font())
            hint.setWidth(min(hint.width(), fm.averageCharWidth() * self._min_chars))
        else:
            hint.setWidth(0)
        return hint

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._refit()

    def _refit(self) -> None:
        if not self._full:
            self.clear()
            return
        avail = self.contentsRect().width()
        if avail <= 8:
            self.setText("")   # no room at all; the tooltip still has the text
            return
        fm = QFontMetrics(self.font())
        self.setText(fm.elidedText(self._full, Qt.TextElideMode.ElideRight,
                                   avail))


class FadingLabel(QLabel):
    """A label whose text DISSOLVES where something else is painted on top of
    it, instead of running its glyphs straight through it.

    The sidebar workspace row is the case this exists for. Its status badges
    are positioned by hand over the row's right end and raised above the name,
    because sharing a layout with the name lets Qt crush them into slivers
    (see WorkspaceRow._icon_stack). The name underneath had nothing telling it
    to stop, so a long name painted through the icons and neither the word nor
    the glyph was readable - reported live, with "Video Production" wearing a
    gear and a spinner in the middle of it.

    Eliding to a "..." was rejected: the name is the row's identity, and there
    is no reason to truncate it on the rows where nothing is lit. So the row
    hands this label the left edge of whatever covers it (`set_fade_x`) and
    the text ramps to transparent over the last pixels before that edge.
    Nothing is truncated, no layout width is reserved, and a row with no
    badges lit paints through `QLabel.paintEvent` exactly as before.

    The ramp is a GRADIENT PEN, not a masked image: text drawn with a brush
    pen picks the alpha up per pixel for free. The obvious alternative -
    render the label into an image and mask it with a DestinationIn gradient -
    was written first and does NOT work here, because `QWidget.render` is
    guarded against re-entrancy and a render already in flight (a drag
    pixmap, `grab()`, any outer `render()`) makes the nested one paint
    nothing at all, blanking the name. Hand-drawing means this class owns the
    text layout, so it copies the three things QLabel would have used: the
    contents rect, the alignment, and the palette's foreground colour (which
    is where the QSS `#WsName { color }` rule lands).
    """

    _FADE_W = 24        # px the text takes to disappear

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._fade_x = None

    def fade_x(self):
        return self._fade_x

    def set_fade_x(self, x) -> None:
        """Set the left edge, IN THIS LABEL'S COORDINATES, of what is covering
        it. None means nothing is: paint the whole text."""
        x = None if x is None else max(0, int(x))
        if x == self._fade_x:
            return
        self._fade_x = x
        self.update()

    def _fades(self) -> bool:
        """True when the text genuinely reaches under the cover. A name that
        stops short of the icons is left completely alone, so the fade only
        ever shows where there would otherwise be a collision.

        A cover that starts at or before this label (`fade_x` 0, which is what
        every badge lighting up at once in a 230px sidebar produces) still
        fades - to nothing. Treating that as "no fade" is what the row was
        doing wrong in the first place: it puts the whole name back under the
        icons, exactly where it cannot be read."""
        if self._fade_x is None or not self.text():
            return False
        if self._fade_x >= self.width():
            return False
        return (QFontMetrics(self.font()).horizontalAdvance(self.text())
                > self._fade_x)

    def paintEvent(self, event):
        if not self._fades():
            super().paintEvent(event)
            return
        if self._fade_x <= 0:
            return          # the cover starts at our left edge: no ink at all
        x1 = float(self._fade_x)
        x0 = max(0.0, x1 - self._FADE_W)
        ink = self.palette().color(self.foregroundRole())
        gone = QColor(ink)
        gone.setAlpha(0)
        grad = QLinearGradient(x0, 0.0, x1, 0.0)
        grad.setColorAt(0.0, ink)
        grad.setColorAt(1.0, gone)   # PadSpread: solid left of x0, gone right of x1
        p = QPainter(self)
        p.setFont(self.font())
        p.setPen(QPen(QBrush(grad), 1))
        p.drawText(self.contentsRect(),
                   int(self.alignment() | Qt.TextFlag.TextSingleLine),
                   self.text())
        p.end()


class ToggleSwitch(QWidget):
    """A track-and-thumb switch for the Options panel: green track with the
    thumb slid right when armed, grey track with the thumb at the left when
    off — the ordinary mobile-settings convention. Replaces the older
    "whole-row button with an LED glyph" rows, which read as a clickable link
    rather than a switch (reported live). `isChecked`/`setChecked`/`click`
    mirror `QAbstractButton`'s so every existing caller (`.click()` in tests,
    `setChecked` in `_refresh_*`) needed no change beyond the type; `clicked`
    (no args) and `toggled(bool)` both fire on every click, matching
    `QAbstractButton.clicked` and `.toggled` respectively."""

    toggled = Signal(bool)
    clicked = Signal()

    _W, _H, _PAD = 34, 18, 2

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(self._W, self._H)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._checked = False
        self._pos = 0.0  # 0..1 thumb travel, animated toward `_checked`
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(140)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._anim.valueChanged.connect(self._on_anim)

    def isChecked(self) -> bool:
        return self._checked

    def setChecked(self, on: bool) -> None:
        on = bool(on)
        if on == self._checked:
            return
        self._checked = on
        self._anim.stop()
        self._anim.setStartValue(self._pos)
        self._anim.setEndValue(1.0 if on else 0.0)
        self._anim.start()

    def _on_anim(self, value) -> None:
        self._pos = float(value or 0.0)
        self.update()

    def click(self) -> None:
        self.setChecked(not self._checked)
        self.clicked.emit()
        self.toggled.emit(self._checked)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.click()
            event.accept()
            return
        super().mousePressEvent(event)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if not self.isEnabled():
            p.setOpacity(0.5)   # locked by another setting
        off = QColor(Palette.BORDER)
        on = QColor(Palette.GREEN)
        t = self._pos
        track = QColor(
            int(off.red() + (on.red() - off.red()) * t),
            int(off.green() + (on.green() - off.green()) * t),
            int(off.blue() + (on.blue() - off.blue()) * t),
        )
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(track)
        rect = QRectF(0, 0, self.width(), self.height())
        radius = rect.height() / 2
        p.drawRoundedRect(rect, radius, radius)
        d = self.height() - self._PAD * 2
        x = self._PAD + (self.width() - d - self._PAD * 2) * t
        p.setBrush(QColor("#ffffff"))
        p.drawEllipse(QRectF(x, self._PAD, d, d))
        p.end()


class OrnamentDivider(QWidget):
    """A thin gilt rule with a centered fleuron — a manuscript section break."""

    def __init__(self, glyph: str = "❧", parent=None):
        super().__init__(parent)
        self._glyph = glyph
        self.setFixedHeight(16)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        mid = self.height() / 2
        w = self.width()
        gap = 16
        pen = QPen(QColor(Palette.ACCENT_GOLD_DIM))
        pen.setWidthF(1.0)
        p.setPen(pen)
        p.drawLine(10, int(mid), int(w / 2 - gap), int(mid))
        p.drawLine(int(w / 2 + gap), int(mid), w - 10, int(mid))
        f = QFont("Segoe UI Symbol")
        f.setPixelSize(11)
        p.setFont(f)
        p.setPen(QColor(Palette.ACCENT_GOLD))
        p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, self._glyph)
        p.end()


def popup_bounds(anchor):
    """`(left, top, right, bottom)`, right and bottom exclusive, that a popup
    under `anchor` stays inside: the window intersected with the screen's
    available geometry. `anchored_popup_pos` places in it and the Options
    panel caps its height to it, so the two can't disagree."""
    from PySide6.QtWidgets import QApplication

    screen = anchor.screen() or QApplication.primaryScreen()
    avail = screen.availableGeometry()
    win = anchor.window().geometry()  # client area in global coords
    return (max(avail.x(), win.x()), max(avail.y(), win.y()),
            min(avail.x() + avail.width(), win.x() + win.width()),
            min(avail.y() + avail.height(), win.y() + win.height()))


def anchored_popup_pos(anchor, size, align_right=False):
    """Where to put a popup dropped under `anchor`, kept inside the app window
    AND the screen.

    Extracted from `GridButton._popup_position` so the top bar's Options panel
    reuses the same rules rather than growing a second, subtly different copy.
    Both callers share the shape of the problem: the button sits at the RIGHT
    end of a wide strip, so left-anchoring a panel under it spills past the
    window's right edge on a narrow window and off the display on a wide one.

    `align_right` keeps a dropdown's right edge attached to the button even
    when it would otherwise fit to the button's right. Overflow right ->
    right-align to the button (the panel grows leftward, back into the window);
    overflow bottom -> flip above it. The bound is the
    INTERSECTION of the window and the screen's available geometry, so neither
    a window pushed off-screen nor a taskbar can strand the panel.
    """
    from PySide6.QtCore import QPoint

    w, h = size.width(), size.height()
    bl = anchor.mapToGlobal(anchor.rect().bottomLeft())
    br = anchor.mapToGlobal(anchor.rect().bottomRight())
    tl = anchor.mapToGlobal(anchor.rect().topLeft())
    left, top, right, bottom = popup_bounds(anchor)
    x = bl.x()
    if align_right or x + w > right:
        x = br.x() - w                        # right-align under the button
    x = max(left, min(x, right - w))
    y = bl.y()
    if y + h > bottom:
        y = tl.y() - h                        # flip above the button
    y = max(top, min(y, bottom - h))
    return QPoint(x, y)


class _AnchorPressCloses(QObject):
    """Event filter behind `close_on_anchor_press`."""

    def __init__(self, popup, anchor):
        super().__init__(popup)
        self._anchor = anchor

    def eventFilter(self, obj, event):
        no_replay = Qt.WidgetAttribute.WA_NoMouseReplay
        if event.type() == QEvent.Type.Show:
            # a close by an anchor press left this set; any other outside
            # press must still reach whatever it landed on
            obj.setAttribute(no_replay, False)
        elif event.type() == QEvent.Type.MouseButtonPress:
            try:
                anchor = self._anchor
                hit = anchor.isVisible() and QRect(
                    anchor.mapToGlobal(QPoint(0, 0)), anchor.size()).contains(
                        event.globalPosition().toPoint())
            except RuntimeError:  # the anchor's C++ side is gone
                hit = False
            if hit:
                obj.setAttribute(no_replay, True)
        return False


def close_on_anchor_press(popup, anchor) -> None:
    """Make a press on `anchor` close `popup` and stop there.

    A button whose `clicked` opens a menu could never close it. The popup
    grab hands the second press to the menu, the menu closes as for any
    outside click, and then Qt REPLAYS the press to the button, whose click
    opened the menu again. `WA_NoMouseReplay` drops the replay, set only for
    presses on the anchor. QToolButton.setMenu does the same internally, and
    `OptionsPanel.mousePressEvent` does it for the Options panel.
    """
    popup.installEventFilter(_AnchorPressCloses(popup, anchor))


class DropDownComboBox(QComboBox):
    """Use Qt's native popup placement, which clamps before first paint.

    Moving the native popup after ``super().showPopup()`` produced a visible
    slide when the combo sat near the right edge. Qt already positions the
    popup within the available screen geometry, so leave its initial placement
    intact and avoid a second post-show correction.
    """
