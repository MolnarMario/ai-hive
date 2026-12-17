"""Small icons for the New Agent dialog's Type list, one per agent kind, so
the provider you want stands out in a list of look-alike names.

The five AI providers show their real marks: the SVGs in
`app/assets/icons/providers/`, copied from Lobe Icons (MIT, see the
LICENSE file there). OpenAI's and Grok's marks are single-colour
(`currentColor`), so they take the theme's text ink and read on a dark skin
and a light one alike. The other kinds (the shells, Python, Custom) are
drawn here as SVG on a 24px grid, like `header_icons`, with the terminals
in the same ink.

The ink is read from `Palette.TEXT` when the icon is built. The dialog is
modal and built fresh each time, so a skin change shows on the next open.
"""

import os
from functools import lru_cache

from PySide6.QtCore import QByteArray, QRectF, Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

from ..process_worker import AI_KINDS, AgentKind
from ..ui_theme import Palette

_SVG = ("<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24'>"
        "{body}</svg>")

# Qt picks the nearest of these for the combo's icon size times the screen's
# scale, so a 150% display gets a drawn 24px icon, not a blurred 16px one
_SIZES = (16, 20, 24, 32, 40, 48)

_PROVIDER_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "assets", "icons", "providers")


@lru_cache(maxsize=8)
def _provider_file(key: str) -> str:
    try:
        with open(os.path.join(_PROVIDER_DIR, key + ".svg"),
                  encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def _provider(key: str, ink: str) -> str:
    """The provider's own mark, its single-colour parts in `ink`. "" when
    the file is missing, so the Type list shows the name with no icon."""
    return _provider_file(key).replace("currentColor", ink)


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
    provider = AI_KINDS.get(kind)
    if provider:
        return _provider(provider, ink)
    bodies = {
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
