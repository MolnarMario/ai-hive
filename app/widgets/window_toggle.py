"""Close a window from the button that opened it, or with Esc.

AI Hive's non-modal windows (event log, agent map, accounts, shortcuts,
lanes explainer) stay up beside the main window, so their button can still be
clicked while they are open. That second click closes them. They are owned by
the main window, which Windows keeps below them, so an open one is never
hidden behind it and "bring it forward" would look like nothing happened. The
exception is a minimized one: the click brings that back.

A modal dialog needs none of this. Qt drops every click on the window behind
it, and QDialog closes on Esc by itself.
"""

from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence, QShortcut


def close_if_open(window) -> bool:
    """Close `window` if the user can see it. False when there is nothing to
    close (None, hidden, minimized or already freed): open it instead."""
    try:
        if window is None or not window.isVisible() or window.isMinimized():
            return False
        window.close()
    except RuntimeError:        # WA_DeleteOnClose freed the C++ side
        return False
    return True


def bring_up(window) -> None:
    """Show `window` in front with the keyboard, restored if minimized."""
    window.setWindowState(
        window.windowState() & ~Qt.WindowState.WindowMinimized)
    window.show()
    window.raise_()
    window.activateWindow()


def close_on_keys(window, *keys, run=None) -> None:
    """Close `window` (or call `run`) on any of `keys`, once per press. What
    a held Esc does to the window behind is `app/esc_hold.py`'s job."""
    for key in keys:
        QShortcut(QKeySequence(key), window,
                  activated=run or window.close).setAutoRepeat(False)
