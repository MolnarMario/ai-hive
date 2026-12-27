"""Holding Esc does what one tap does, however long it is held.

Windows repeats a held key about 30 times a second. Esc closes the window in
front, the keyboard goes back to the window behind, and the rest of the hold
lands there: it interrupted the agent in the focused terminal, or closed a
second dialog. One application-wide filter drops every Esc press but the
first, so no window, menu or terminal has to think about it.

Qt marks the repeats (`isAutoRepeat`) only when it saw the first press. It
doesn't when that press closed a native dialog (the folder picker), the Start
menu or another program: the first repeat then reaches AI Hive as a new
press. So when one of our windows becomes active with Esc already down, the
hold belongs to whatever closed, and nothing of it counts until the key is up.
That key-up is polled, since Qt doesn't report the release of a key it never
saw go down.
"""
from __future__ import annotations

import sys

from PySide6.QtCore import QEvent, QObject, Qt, QTimer
from PySide6.QtWidgets import QApplication

_VK_ESCAPE = 0x1B
_POLL_MS = 15       # well under the gap between two taps


def _esc_down() -> bool:
    """Is the Esc key physically down right now?"""
    if sys.platform != "win32" or QApplication.platformName() != "windows":
        return False        # the headless suite must not see the real keyboard
    import ctypes
    return bool(ctypes.windll.user32.GetAsyncKeyState(_VK_ESCAPE) & 0x8000)


class EscHoldFilter(QObject):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._foreign = False       # the hold began in a window now gone
        self._poll = QTimer(self)
        self._poll.setInterval(_POLL_MS)
        self._poll.timeout.connect(self._check_released)

    def _set_foreign(self, on: bool) -> None:
        self._foreign = on
        if on:
            self._poll.start()
        else:
            self._poll.stop()

    def _check_released(self) -> None:
        if not _esc_down():
            self._set_foreign(False)

    def eventFilter(self, obj, event) -> bool:
        kind = event.type()
        if kind == QEvent.Type.WindowActivate:
            if not self._foreign and _esc_down():
                self._set_foreign(True)
        elif kind in (QEvent.Type.KeyPress, QEvent.Type.ShortcutOverride):
            if event.key() == Qt.Key.Key_Escape \
                    and (self._foreign or event.isAutoRepeat()):
                # an accepted ShortcutOverride also keeps Esc shortcuts quiet
                event.accept()
                return True
        elif kind == QEvent.Type.KeyRelease:
            if self._foreign and event.key() == Qt.Key.Key_Escape \
                    and not event.isAutoRepeat():
                self._set_foreign(False)
        return False


def install(app: QApplication | None = None) -> None:
    """Install the filter once per QApplication, later calls do nothing.
    After the window build, for the cost `tooltips.install` explains."""
    app = app or QApplication.instance()
    if app is None or app.property("aihiveEscHoldFilter"):
        return
    app.installEventFilter(EscHoldFilter(app))
    app.setProperty("aihiveEscHoldFilter", True)
