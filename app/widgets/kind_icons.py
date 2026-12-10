"""Small icons for the New Agent dialog's Type list, one per agent kind, so
the provider you want stands out in a list of look-alike names.

They are drawn here as SVG (24px grid, like `header_icons`), not shipped as
image files: simplified marks in each provider's colour (Claude's orange
burst, Gemini's gradient star, Meta's blue loop, PowerShell's blue tile,
Python's blue and yellow), and shapes in the theme's text ink where the
provider's own mark is black or white (OpenAI, Grok, the terminals), so
those read on a dark skin and a light one alike.

The ink is read from `Palette.TEXT` when the icon is built. The dialog is
modal and built fresh each time, so a skin change shows on the next open.
"""

import math
from functools import lru_cache

from PySide6.QtCore import QByteArray, QRectF, Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

from ..process_worker import AgentKind
from ..ui_theme import Palette

_SVG = ("<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24'>"
        "{body}</svg>")

# Qt picks the nearest of these for the combo's icon size times the screen's
# scale, so a 150% display gets a drawn 24px icon, not a blurred 16px one
_SIZES = (16, 20, 24, 32, 40, 48)


def _claude() -> str:
    # a burst of uneven rounded spokes, Claude's spark
    spokes = []
    for i in range(12):
        a = math.radians(i * 30 + 8)
        outer = 10.5 if i % 2 == 0 else 8.0
        x1, y1 = 12 + 2.2 * math.cos(a), 12 + 2.2 * math.sin(a)
        x2, y2 = 12 + outer * math.cos(a), 12 + outer * math.sin(a)
        spokes.append(f"M{x1:.2f} {y1:.2f}L{x2:.2f} {y2:.2f}")
    return ("<path fill='none' stroke='#D97757' stroke-width='2.6' "
            f"stroke-linecap='round' d='{''.join(spokes)}'/>")


def _openai(ink: str) -> str:
    # six interlocking capsules, the OpenAI blossom
    petals = "".join(
        f"<rect x='9' y='3' width='6' height='11.5' rx='3' "
        f"transform='rotate({k * 60} 12 12)'/>" for k in range(6))
    return (f"<g fill='none' stroke='{ink}' stroke-width='1.6'>"
            f"{petals}</g>")


_GEMINI = (
    "<defs><linearGradient id='g' x1='0' y1='0' x2='1' y2='1'>"
    "<stop offset='0' stop-color='#4796E3'/>"
    "<stop offset='0.55' stop-color='#9177C7'/>"
    "<stop offset='1' stop-color='#D96570'/></linearGradient></defs>"
    "<path fill='url(#g)' d='M12 1.5C12 7.3 16.7 12 22.5 12 16.7 12 12 "
    "16.7 12 22.5 12 16.7 7.3 12 1.5 12 7.3 12 12 7.3 12 1.5z'/>")


def _grok(ink: str) -> str:
    # an open ring cut by a slash
    return (f"<g fill='none' stroke='{ink}' stroke-width='2.2' "
            "stroke-linecap='round'>"
            "<path d='M16.9 7.1A7 7 0 1 0 18.6 14.4'/>"
            "<path d='M4.5 19.5 20 4'/></g>")


_MUSE = (
    "<path fill='none' stroke='#0866FF' stroke-width='2.6' "
    "stroke-linejoin='round' d='M12 12C10 9 8.5 7 6.5 7S3 9 3 12s1.5 5 "
    "3.5 5 3.5-2 5.5-5 3.5-5 5.5-5S21 9 21 12s-1.5 5-3.5 5-3.5-2-5.5-5z'/>")


def _terminal(ink: str, admin: bool = False) -> str:
    body = (f"<g fill='none' stroke='{ink}' stroke-width='2' "
            "stroke-linecap='round' stroke-linejoin='round'>"
            "<rect x='3' y='3' width='18' height='18' rx='2'/>"
            "<path d='m7 11 2-2-2-2'/><path d='M11 13h4'/></g>")
    if admin:
        # the elevation shield, over the window's corner
        body += ("<path fill='#E8A33D' d='M18 12.5l4.5 1.6v3.2c0 2.6-2 "
                 "4.3-4.5 5.2-2.5-.9-4.5-2.6-4.5-5.2v-3.2z'/>")
    return body


_POWERSHELL = (
    "<path fill='#2671BE' d='M6.2 4h15.3c.7 0 1.1.6 1 1.2l-3.3 13.6c-.2.7"
    "-.8 1.2-1.5 1.2H2.5c-.7 0-1.1-.6-1-1.2L4.8 5.2C5 4.5 5.5 4 6.2 4z'/>"
    "<g fill='none' stroke='#FFFFFF' stroke-width='1.9' "
    "stroke-linecap='round' stroke-linejoin='round'>"
    "<path d='m7.5 8 4.5 4-6 4'/><path d='M12 16h4'/></g>")


def _cmd(ink: str) -> str:
    return ("<rect x='2.5' y='3.5' width='19' height='17' rx='2' "
            f"fill='#1E1E1E' stroke='{ink}' stroke-width='1.2'/>"
            "<g fill='none' stroke='#E6E6E6' stroke-width='1.8' "
            "stroke-linecap='round' stroke-linejoin='round'>"
            "<path d='m6.5 9 3 3-3 3'/><path d='M11 15h5.5'/></g>")


# two interlocking halves, the blue one turned about the centre for yellow.
# The yellow half's darker gold edge keeps it from fading into a light skin's
# pale list background
_PY_HALF = ("M11.6 2.5C8.6 2.5 7 3.5 7 5.5V8h5v1H5.5C3.5 9 2.5 10.5 2.5 "
            "12.5S3.5 16 5.5 16H7v-2.5C7 12 8 11 9.5 11h5C16 11 17 10 17 "
            "8.5v-3c0-2-1.8-3-5.4-3z")
_PYTHON = (
    f"<path fill='#3776AB' d='{_PY_HALF}'/>"
    f"<path fill='#FFD43B' stroke='#B08A00' stroke-width='1' "
    f"transform='rotate(180 12 12)' d='{_PY_HALF}'/>"
    "<circle cx='9.6' cy='5.2' r='1' fill='#FFFFFF'/>"
    "<circle cx='14.4' cy='18.8' r='1' fill='#FFFFFF'/>")


def _custom(ink: str) -> str:
    return (f"<g fill='none' stroke='{ink}' stroke-width='2' "
            "stroke-linecap='round' stroke-linejoin='round'>"
            "<path d='M16 18l6-6-6-6'/><path d='M8 6l-6 6 6 6'/></g>")


def kind_svg(kind, ink: str) -> str:
    """The icon's SVG for `kind`, or "" for a kind with no icon."""
    kind = AgentKind(kind)
    bodies = {
        AgentKind.CLAUDE: _claude,
        AgentKind.OPENAI: lambda: _openai(ink),
        AgentKind.GEMINI: lambda: _GEMINI,
        AgentKind.GROK: lambda: _grok(ink),
        AgentKind.MUSE: lambda: _MUSE,
        AgentKind.TERMINAL: lambda: _terminal(ink),
        AgentKind.TERMINAL_ADMIN: lambda: _terminal(ink, admin=True),
        AgentKind.POWERSHELL: lambda: _POWERSHELL,
        AgentKind.PWSH: lambda: _POWERSHELL,
        AgentKind.CMD: lambda: _cmd(ink),
        AgentKind.PYTHON_SCRIPT: lambda: _PYTHON,
        AgentKind.CUSTOM: lambda: _custom(ink),
    }
    body = bodies.get(kind)
    return _SVG.format(body=body()) if body else ""


@lru_cache(maxsize=64)
def _icon(kind: AgentKind, ink: str) -> QIcon:
    svg = kind_svg(kind, ink)
    if not svg:
        return QIcon()
    renderer = QSvgRenderer(QByteArray(svg.encode()))
    icon = QIcon()
    for px in _SIZES:
        pm = QPixmap(px, px)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        renderer.render(p, QRectF(0, 0, px, px))
        p.end()
        icon.addPixmap(pm)
    return icon


def kind_icon(kind) -> QIcon:
    """The Type list's icon for `kind`, in the current skin's text ink. A
    null QIcon for a kind with none."""
    return _icon(AgentKind(kind), Palette.TEXT)
