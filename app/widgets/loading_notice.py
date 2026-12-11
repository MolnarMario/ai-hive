"""A "still reading, numbers on the way" notice for a window whose figures
come from a slow read off the GUI thread.

Token usage (widgets/usage_history_dialog.py) reads every transcript on the
computer, which can take ten seconds or more, and Accounts and Integrations
(widgets/accounts_dialog.py) asks each CLI and each usage endpoint in turn.
Until the answers came back both showed zeros and blanks, which a first-time
user read as "nothing was ever logged". The notice says, in words, that the
read is under way and that the page fills in by itself.

`BusyBar` is a thin indeterminate bar painted here rather than a styled
QProgressBar: whether a stylesheet keeps a busy QProgressBar animating
depends on the platform style, and this one must move on every theme. Its
timer runs only while the bar is shown, so a hidden notice costs nothing.

No em dash in any string below: this is all read by the user.
"""

from __future__ import annotations

from PySide6.QtCore import QRectF, QTimer, Qt
from PySide6.QtGui import QColor, QPainter, QPainterPath
from PySide6.QtWidgets import QFrame, QLabel, QVBoxLayout, QWidget

from ..ui_theme import Palette

FRAME_MS = 30
# the moving segment's share of the bar, and how far it moves per frame
SEGMENT = 0.3
STEP = 0.012


class BusyBar(QWidget):
    """A track with a segment sliding across it, left to right, again."""

    def __init__(self, parent=None, height: int = 4):
        super().__init__(parent)
        self.setFixedHeight(height)
        self.pos = 0.0
        self._timer = QTimer(self)
        self._timer.setInterval(FRAME_MS)
        self._timer.timeout.connect(self._advance)

    def running(self) -> bool:
        return self._timer.isActive()

    def _advance(self) -> None:
        self.pos = (self.pos + STEP) % (1.0 + SEGMENT)
        self.update()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._timer.start()

    def hideEvent(self, event) -> None:
        self._timer.stop()
        super().hideEvent(event)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect())
        radius = r.height() / 2
        track = QPainterPath()
        track.addRoundedRect(r, radius, radius)
        p.fillPath(track, QColor(Palette.BG_INPUT))
        # the segment enters from the left edge and leaves past the right
        left = r.left() + r.width() * (self.pos - SEGMENT)
        seg = QRectF(left, r.top(), r.width() * SEGMENT, r.height())
        p.setClipPath(track)
        path = QPainterPath()
        path.addRoundedRect(seg, radius, radius)
        p.fillPath(path, QColor(Palette.ACCENT_GOLD))
        p.end()


class LoadingNotice(QFrame):
    """A title, a sentence of detail and a busy bar. `set_text` changes the
    words; `set_busy(False)` stops and hides the bar for a notice that is
    no longer waiting (a failed read)."""

    def __init__(self, title: str = "", detail: str = "", parent=None,
                 compact: bool = False):
        super().__init__(parent)
        self.setObjectName("LoadingNotice")
        self.setProperty("compact", compact)
        lay = QVBoxLayout(self)
        if compact:
            lay.setContentsMargins(12, 8, 12, 10)
            lay.setSpacing(4)
        else:
            lay.setContentsMargins(24, 20, 24, 24)
            lay.setSpacing(8)
        self.title = QLabel(title, self)
        self.title.setObjectName("LoadingTitle")
        self.title.setWordWrap(True)
        self.detail = QLabel(detail, self)
        self.detail.setObjectName("LoadingDetail")
        self.detail.setWordWrap(True)
        self.bar = BusyBar(self)
        if not compact:
            for w in (self.title, self.detail):
                w.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        lay.addWidget(self.title)
        lay.addWidget(self.detail)
        lay.addSpacing(4)
        lay.addWidget(self.bar)

    def set_text(self, title: str, detail: str = "") -> None:
        self.title.setText(title)
        self.detail.setText(detail)
        self.detail.setVisible(bool(detail))

    def set_busy(self, on: bool) -> None:
        self.bar.setVisible(on)
