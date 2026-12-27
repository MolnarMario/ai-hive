"""Holding Esc does what one tap does, however long it is held.

Windows repeats a held key about 30 times a second. Esc closes the window in
front, the keyboard goes back to the window behind, and the rest of the hold
lands there: it interrupted the agent in the focused terminal, or closed a
second dialog. This filter drops every Esc key-down but the first before Qt
sees it, so no window, menu or terminal has to think about it.

It reads the Windows message itself, whose lParam says whether the key was
already down. Two other sources look usable and are not:

* `QKeyEvent.isAutoRepeat()` is Qt's own guess. When the first press closed
  something Qt never saw (the folder picker, another program), the first
  repeat arrives as a new press.
* `GetAsyncKeyState` tells about now, not about the message. On a busy UI
  thread the two differ, and a real tap meant to stop an agent got dropped.
"""
from __future__ import annotations

import ctypes
import sys

from PySide6.QtCore import QAbstractNativeEventFilter
from PySide6.QtWidgets import QApplication

WM_KEYDOWN = 0x0100
VK_ESCAPE = 0x1B
WAS_DOWN = 1 << 30      # lParam: the key was down before this message


class MSG(ctypes.Structure):
    """The start of the Win32 MSG, as far as the filter reads it."""
    _fields_ = [("hwnd", ctypes.c_void_p), ("message", ctypes.c_uint),
                ("wParam", ctypes.c_size_t), ("lParam", ctypes.c_ssize_t)]


class EscHoldFilter(QAbstractNativeEventFilter):
    def nativeEventFilter(self, _kind, message):
        msg = MSG.from_address(int(message))
        return (msg.message == WM_KEYDOWN and msg.wParam == VK_ESCAPE
                and bool(msg.lParam & WAS_DOWN)), 0


_installed: EscHoldFilter | None = None     # Qt keeps no reference of its own


def install() -> None:
    """Install the filter once, later calls do nothing. After the window
    build, like `tooltips.install`: every native message goes through it."""
    global _installed
    app = QApplication.instance()
    if app is None or _installed is not None or sys.platform != "win32":
        return
    _installed = EscHoldFilter()
    app.installNativeEventFilter(_installed)
