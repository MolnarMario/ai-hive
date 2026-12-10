"""Tooltips: one width cap for every tip, and the Options switch that turns
them all off."""

import shutil
import tempfile
from pathlib import Path

from .harness import check

LONG_TIP = (
    "Lanes: ON. A new Claude agent in this workspace gets its own git "
    "worktree and branch (the New Agent dialog ticks Own lane). Agents that "
    "are already here stay where they are; each card offers Restart in own "
    "lane.\nClick to turn off. Existing lanes are never touched.")


def _tip_label():
    """The live QTipLabel, or None while no tooltip is showing."""
    from PySide6.QtWidgets import QApplication
    for w in QApplication.topLevelWidgets():
        if w.metaObject().className() == "QTipLabel" and w.isVisible():
            return w
    return None


def _gone() -> bool:
    """True once no tip shows. Qt hides a visible tip on a 300 ms timer, so
    give it a moment before judging."""
    import time

    from PySide6.QtWidgets import QApplication
    end = time.monotonic() + 0.6
    while time.monotonic() < end:
        QApplication.processEvents()
        if _tip_label() is None:
            return True
        time.sleep(0.02)
    return False


def _hover(widget, pos=None):
    """Send the ToolTip event Qt sends after the mouse rests on `widget`."""
    from PySide6.QtCore import QEvent, QPoint
    from PySide6.QtGui import QHelpEvent
    from PySide6.QtWidgets import QApplication
    pos = pos if pos is not None else QPoint(3, 3)
    ev = QHelpEvent(QEvent.Type.ToolTip, pos, widget.mapToGlobal(pos))
    QApplication.sendEvent(widget, ev)
    QApplication.processEvents()


def _shown_tip() -> str:
    """The text of the tip showing now, "" when none shows."""
    tip = _tip_label()
    return tip.text() if tip is not None else ""


def test_tooltip_wrap_caps_the_width():
    """Every tooltip is held to one pixel width: a long tip wraps into a
    table of that width, keeps its indents, and is measured in the window's
    font (a tip judged in a 40 pt terminal font wrapped a one-liner). The
    Options switch's OFF hides a showing tip and silences every later one,
    including tips a widget draws itself."""
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QFont
    from PySide6.QtWidgets import QApplication, QLabel, QWidget

    from app import tooltips

    app = QApplication.instance() or QApplication([])
    limit = tooltips.max_width()
    check("tooltip: the cap is a fixed pixel width, never over 360",
          200 <= limit <= tooltips.MAX_WIDTH, limit)
    check("tooltip: a short tip is left alone",
          tooltips.wrap("Theme") == "Theme")
    check("tooltip: nothing in, nothing out", tooltips.wrap("") == "")
    wrapped = tooltips.wrap(LONG_TIP)
    check("tooltip: a long tip goes into a table of the capped width",
          f'width="{limit}"' in wrapped and "<br>" in wrapped, wrapped[:80])
    check("tooltip: wrapping escapes plain text",
          "x &lt; y &amp;" in tooltips.wrap("x < y & " + "word " * 80))
    indented = tooltips.wrap("Overlaps:\n    app/lanes.py with Agent 2\n"
                             + "word " * 80)
    check("tooltip: a wrapped plain tip keeps a line's indent",
          "<br>&nbsp;&nbsp;&nbsp;&nbsp;app/lanes.py" in indented,
          indented[:160])
    win = QWidget()
    win.setFont(QFont("Segoe UI", 8))
    child = QLabel("x", win)
    child.setFont(QFont("Consolas", 40))
    narrow = "word " * 5       # narrow in the window's font, wide at 40pt
    check("tooltip: the width is measured in the window's font",
          tooltips.wrap(narrow, child) == narrow,
          tooltips.wrap(narrow, child)[:60])
    win.deleteLater()

    tooltips.install(app)
    tooltips.set_enabled(True)
    host = QLabel("host")
    host.setToolTip(LONG_TIP)
    # an offscreen window is never the active one, and Qt drops tips for those
    host.setAttribute(Qt.WidgetAttribute.WA_AlwaysShowToolTips)
    host.show()
    app.processEvents()      # let the window expose before hovering
    try:
        _hover(host)
        tip = _tip_label()
        check("tooltip: a default setToolTip tip appears", tip is not None)
        if tip is not None:
            check("tooltip: the shown tip is no wider than the cap + padding",
                  tip.width() <= limit + 40, (tip.width(), limit))
            check("tooltip: ...and wraps onto several lines",
                  tip.height() > 3 * tip.fontMetrics().height(), tip.height())
        tooltips.set_enabled(False)
        check("tooltip: switching off hides a tip that is showing",
              _gone())
        _hover(host)
        check("tooltip: OFF swallows the hover event", _gone())
        tooltips.show_text(host.mapToGlobal(host.rect().center()), "custom", host)
        QApplication.processEvents()
        check("tooltip: OFF also silences widgets that draw their own tips",
              _gone())
        tooltips.set_enabled(True)
        tooltips.show_text(host.mapToGlobal(host.rect().center()), "custom", host)
        QApplication.processEvents()
        check("tooltip: show_text works again once ON", _tip_label() is not None)
    finally:
        tooltips.set_enabled(True)
        from PySide6.QtWidgets import QToolTip
        QToolTip.hideText()
        host.deleteLater()


def test_tooltips_option_toggle():
    """The "Tooltips" switch in the Options panel defaults ON, flips the
    app-wide flag, marks the session for saving, and comes back from the
    session file, OFF included."""
    from PySide6.QtWidgets import QApplication

    from app import tooltips
    from app.session_store import SessionStore
    from app.widgets.main_window import TopBar
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-tiptoggle-"))
    try:
        bar = TopBar()
        check("tooltips toggle: defaults to ON",
              bar.tooltips_btn.isChecked())
        emitted = []
        bar.tooltipsToggled.connect(emitted.append)
        bar.tooltips_btn.click()
        check("tooltips toggle: a click turns it off and emits False",
              emitted == [False] and not bar.tooltips_btn.isChecked(),
              emitted)
        bar.set_tooltips(True)
        check("tooltips toggle: set_tooltips does not re-emit",
              bar.tooltips_btn.isChecked() and emitted == [False])
        check("tooltips toggle: the switch has a row in the Options panel",
              bar.options_panel.isAncestorOf(bar.tooltips_btn))
        bar.deleteLater()

        store = SessionStore(path=tmp / "session.json")
        win = create_main_window(store)
        switch = win.top_bar.tooltips_btn
        check("tooltips toggle: a fresh window has tooltips on",
              switch.isChecked() and tooltips.enabled())
        win._save_timer.stop()
        switch.click()
        check("tooltips toggle: OFF flips the app-wide flag",
              not switch.isChecked() and not tooltips.enabled())
        check("tooltips toggle: flipping it marks the session for saving",
              win._save_timer.isActive())
        check("tooltips toggle: the preference is persisted under ui",
              win._session_payload()["ui"]["tooltips"] is False)
        win._save_session()
        win.close()
        app.processEvents()
        tooltips.set_enabled(True)    # only the reopen may turn it off

        again = create_main_window(SessionStore(path=tmp / "session.json"))
        again._save_timer.stop()
        check("tooltips toggle: OFF survives a close and reopen, onto the "
              "switch and the flag",
              not again.top_bar.tooltips_btn.isChecked()
              and not tooltips.enabled())
        again.close()
        app.processEvents()

        older = SessionStore(path=tmp / "older.json")
        older.save({"ui": {}})
        old_win = create_main_window(older)
        old_win._save_timer.stop()
        check("tooltips toggle: a session that predates it defaults ON",
              old_win.top_bar.tooltips_btn.isChecked() and tooltips.enabled())
        old_win.close()
        app.processEvents()
    finally:
        tooltips.set_enabled(True)   # the flag is global
        shutil.rmtree(tmp, ignore_errors=True)


def test_tooltip_filter_after_the_build():
    """The window build passes no event to the tooltip filter: an
    application filter sees every event in the app, and handing each one to
    Python cost 1 to 4 s of the build. The main window installs it once it
    shows. It stays app-wide, so every kind of tip still comes out wrapped:
    a widget given its tip after it was built, a menu action and an
    item-view row, while a menu action with no tip of its own shows none.
    The off switch still silences all three."""
    from PySide6.QtWidgets import (QApplication, QLabel, QListWidget,
                                   QListWidgetItem, QMenu, QToolTip,
                                   QVBoxLayout, QWidget)

    from app import tooltips
    from app.session_store import SessionStore
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-tipfilter-"))
    installs = []
    real_install = tooltips.install
    tooltips.install = lambda app=None: installs.append(app)
    win = None
    try:
        win = create_main_window(SessionStore(path=tmp / "session.json"))
        win._save_timer.stop()
        check("tooltip filter: building the window installs no filter",
              installs == [], installs)
        win.show()
        check("tooltip filter: ...nor does the show itself",
              installs == [], installs)
        app.processEvents()
        check("tooltip filter: ...one pass of the event loop later it goes on",
              len(installs) == 1, installs)
    finally:
        tooltips.install = real_install
        if win is not None:
            win.close()
            app.processEvents()
        shutil.rmtree(tmp, ignore_errors=True)

    tooltips.install(app)
    tooltips.set_enabled(True)
    wrapped = tooltips.wrap(LONG_TIP)
    host = QWidget()
    lay = QVBoxLayout(host)
    late = QLabel("late", host)
    view = QListWidget(host)
    row = QListWidgetItem("row")
    row.setToolTip(LONG_TIP)
    view.addItem(row)
    lay.addWidget(late)
    lay.addWidget(view)
    host.show()
    app.processEvents()
    late.setToolTip(LONG_TIP)        # after the widget was built and shown
    menu = QMenu(host)
    menu.setToolTipsVisible(True)
    action = menu.addAction("Update lane")
    action.setToolTip(LONG_TIP)
    # Qt gives an action with no tip its text as toolTip(); a menu shows
    # nothing for that, so neither may AI Hive
    untipped = menu.addAction("&Open lane folder...")
    menu.popup(host.mapToGlobal(host.rect().center()))
    app.processEvents()
    hovers = (
        ("a widget given its tip after it was built", lambda: _hover(late)),
        ("a menu action", lambda: _hover(
            menu, menu.actionGeometry(action).center())),
        ("an item-view row", lambda: _hover(
            view.viewport(), view.visualItemRect(row).center())),
    )

    def fresh():
        QToolTip.hideText()
        _gone()

    try:
        for label, hover in hovers:
            fresh()
            hover()
            check(f"tooltip filter: {label} shows the wrapped tip",
                  _shown_tip() == wrapped, _shown_tip()[:80])
        fresh()
        _hover(menu, menu.actionGeometry(untipped).center())
        check("tooltip filter: a menu action without a tip of its own "
              "shows none", _gone(), _shown_tip()[:80])
        tooltips.set_enabled(False)
        for label, hover in hovers:
            fresh()
            hover()
            check(f"tooltip filter: OFF silences {label}", _gone())
    finally:
        tooltips.set_enabled(True)
        menu.close()
        QToolTip.hideText()
        host.deleteLater()
        app.processEvents()
