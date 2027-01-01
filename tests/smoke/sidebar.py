"""Sidebar, workspace page and agent-card layout: tiling, badges,
reordering, categories, the file tree and search."""

import os
import shutil
import tempfile
from pathlib import Path

from .harness import SCRATCH_CWD, check, pump, resume_list_loaded


# ---------------------------------------------------------------- tiling ----

def test_tiling():
    """compute_grid tiles n cards into rows that each fill the grid's width,
    with the shape table below for 1 to 9 cards. Three cards in an auto
    workspace sit in one row, like a fixed grid's overflow: they once left
    a full-width straggler under a row of two."""
    from app.tiling import Cell, compute_grid, explicit_grid

    expected = {
        1: [(0, 0, 1, 1)],
        2: [(0, 0, 1, 1), (0, 1, 1, 1)],
        3: [(0, 0, 1, 1), (0, 1, 1, 1), (0, 2, 1, 1)],
        4: [(0, 0, 1, 1), (0, 1, 1, 1), (1, 0, 1, 1), (1, 1, 1, 1)],
        5: [(0, 0, 1, 2), (0, 2, 1, 2), (0, 4, 1, 2), (1, 0, 1, 3), (1, 3, 1, 3)],
        6: [(0, 0, 1, 1), (0, 1, 1, 1), (0, 2, 1, 1),
            (1, 0, 1, 1), (1, 1, 1, 1), (1, 2, 1, 1)],
        7: [(0, 0, 1, 1), (0, 1, 1, 1), (0, 2, 1, 1),
            (1, 0, 1, 1), (1, 1, 1, 1), (1, 2, 1, 1), (2, 0, 1, 3)],
        8: [(0, 0, 1, 2), (0, 2, 1, 2), (0, 4, 1, 2),
            (1, 0, 1, 2), (1, 2, 1, 2), (1, 4, 1, 2), (2, 0, 1, 3), (2, 3, 1, 3)],
        9: [(0, 0, 1, 1), (0, 1, 1, 1), (0, 2, 1, 1),
            (1, 0, 1, 1), (1, 1, 1, 1), (1, 2, 1, 1),
            (2, 0, 1, 1), (2, 1, 1, 1), (2, 2, 1, 1)],
    }
    expected_dims = {  # n: (rows, vcols)
        1: (1, 1), 2: (1, 2), 3: (1, 3), 4: (2, 2), 5: (2, 6),
        6: (2, 3), 7: (3, 3), 8: (3, 6), 9: (3, 3),
    }

    check("tiling: n=0 is empty", compute_grid(0) == ([], 0, 0))
    for n, cells in expected.items():
        plan = compute_grid(n)
        want = [Cell(*c) for c in cells]
        check(f"tiling: n={n} cells", plan.cells == want, f"got {plan.cells}")
        check(f"tiling: n={n} dims", (plan.rows, plan.vcols) == expected_dims[n],
              f"got rows={plan.rows} vcols={plan.vcols}")
    for n in range(1, 13):
        plan = compute_grid(n)
        by_row = {}
        for c in plan.cells:
            by_row[c.row] = by_row.get(c.row, 0) + c.col_span
        check(f"tiling: n={n} rows fully covered",
              all(v == plan.vcols for v in by_row.values()),
              f"row spans {by_row}, vcols={plan.vcols}")

    p3, fixed = compute_grid(3), explicit_grid(1, 2, 3)
    check("tiling: auto n=3 matches the fixed-grid overflow shape",
          (p3.rows, p3.vcols) == (fixed.rows, fixed.cols),
          f"auto {(p3.rows, p3.vcols)} vs fixed {fixed[2:]}")


def test_layout_popup_placement():
    """The Layout button sits at the right end of the header, so left-anchoring
    its wide palette spills past the app window's right edge (the reported bug:
    the popup overflows the window even when there's screen to the right). The
    popup must stay inside the window AND on-screen — right-aligning under the
    button so it grows leftward into the window."""
    from PySide6.QtCore import QSize
    from PySide6.QtWidgets import QApplication, QWidget
    from app.widgets.grid_selector import GridButton

    app = QApplication.instance() or QApplication([])
    avail = app.primaryScreen().availableGeometry()

    # a normal window well away from the screen edges, Layout button at its
    # right end: a screen-only clamp misses this case
    win = QWidget()
    win.setGeometry(avail.x() + 40, avail.y() + 40, 700, 500)
    btn = GridButton(win)
    btn.resize(96, 28)
    btn.move(700 - btn.width() - 8, 8)
    win.show(); app.processEvents()

    size = QSize(360, 260)  # wider than the gap from the button to window-right
    p = btn._popup_position(size)
    wg = win.geometry()
    win_right = wg.x() + wg.width()
    check("layout popup: stays within the app window's right edge",
          wg.x() <= p.x() and p.x() + size.width() <= win_right,
          (p.x(), size.width(), win_right))
    check("layout popup: also stays on-screen",
          avail.y() <= p.y() and p.y() + size.height() <= avail.y() + avail.height(),
          (p.y(), size.height()))
    win.deleteLater()


def test_sidebar_count_badge():
    """The workspace row leads with an agent-count badge that also signals
    status by colour: green when agents are alive but idle, pulsing amber when
    any agent works (amber wins if something also errors), red on error, dim
    when empty, grey when no agent has a live process. A right-edge spinner
    mirrors the working count (hidden at 0), and no badge is ever squeezed
    or elided to make room for the name."""
    from PySide6.QtCore import QAbstractAnimation
    from PySide6.QtGui import QColor
    from PySide6.QtWidgets import QApplication
    from app import ui_theme
    from app.widgets.ornaments import AgentCountBadge
    from app.ui_theme import Palette
    from app.widgets.sidebar import (WorkspaceRow, SIDEBAR_WIDTH, ROW_HEIGHT,
                                     ws_state)

    QApplication.instance() or QApplication([])
    row = WorkspaceRow("w1", "Alpha", "C:/proj")

    def badge(total, running, busy, error):
        row.set_stats({"total": total, "active": running, "busy": busy,
                       "error": error, "idle": total - running})
        return row.count_badge

    b = badge(0, 0, 0, 0)
    check("badge: empty workspace -> empty state, count 0",
          b._state == "empty" and b._count == 0, (b._state, b._count))
    # 3 agents running but none producing output => idle/standby (now GREEN)
    b = badge(3, 3, 0, 0)
    check("badge: running but not busy -> idle (green), count 3",
          b._state == "idle" and b._count == 3, (b._state, b._count))
    b = badge(3, 3, 1, 0)
    check("badge: one busy -> working (amber), pulsing",
          b._state == "working"
          and b._anim.state() == QAbstractAnimation.State.Running,
          (b._state, b._anim.state()))
    b = badge(1, 0, 0, 1)
    check("badge: idle with an error -> error (red), not pulsing",
          b._state == "error"
          and b._anim.state() != QAbstractAnimation.State.Running,
          (b._state, b._anim.state()))
    b = badge(2, 2, 1, 1)
    check("badge: busy + error -> working wins (amber)",
          b._state == "working", b._state)

    # lock the flipped colour mapping: idle=green, working=amber/yellow
    check("badge: idle maps to GREEN, working maps to YELLOW (amber)",
          AgentCountBadge._STATE_COLOR["idle"]() == Palette.GREEN
          and AgentCountBadge._STATE_COLOR["working"]() == Palette.YELLOW,
          (AgentCountBadge._STATE_COLOR["idle"](),
           AgentCountBadge._STATE_COLOR["working"]()))
    # the Agent / File Map hubs use the sidebar's colours (they were swapped)
    from app.widgets import agent_file_map as afm
    check("map: hub idle/working colours match the sidebar badge",
          all(afm._STATE_COLOR[s]() == AgentCountBadge._STATE_COLOR[s]()
              for s in ("idle", "working")),
          {s: afm._STATE_COLOR[s]() for s in ("idle", "working")})

    # right-edge spinner: hidden + stopped at 0 working, shown + spinning + count
    # when working (isHidden() reflects explicit show/hide intent, ancestor-free)
    badge(3, 3, 0, 0)
    check("spinner: no agents working -> hidden, animation stopped",
          row.work_spinner.isHidden() and row.work_spinner._count == 0
          and row.work_spinner._anim.state()
          != QAbstractAnimation.State.Running,
          (row.work_spinner.isHidden(), row.work_spinner._count))
    badge(3, 3, 2, 0)
    check("spinner: 2 agents working -> shown, count 2, spinning",
          not row.work_spinner.isHidden() and row.work_spinner._count == 2
          and row.work_spinner._anim.state()
          == QAbstractAnimation.State.Running,
          (row.work_spinner.isHidden(), row.work_spinner._count))

    # even with every status badge lit at once, none of them may be hidden to
    # make room — only the name label may shrink (down to 0 width; it has no
    # minimum), so icons are never squeezed out or collapsed behind a "..."
    # overflow.
    row.set_active(True)
    row.set_stats({"total": 3, "active": 3, "busy": 2, "error": 0,
                   "waiting": 1, "idle": 0, "limit_blocked": 1,
                   "scheduled": 1, "bg_shell": 1})
    check("row: name label has no minimum width (can shrink to 0 for icons)",
          row.name_label.minimumWidth() == 0, row.name_label.minimumWidth())
    check("row: every badge stays visible",
          not row.q_badge.isHidden() and not row.limit_badge.isHidden()
          and not row.sched_badge.isHidden() and not row.bg_badge.isHidden()
          and not row.work_spinner.isHidden(),
          (row.q_badge.isHidden(), row.limit_badge.isHidden(),
           row.sched_badge.isHidden(), row.bg_badge.isHidden(),
           row.work_spinner.isHidden()))

    # the actual regression: forced into the real (narrow) sidebar column via
    # setGeometry -- exactly what QTreeWidget.setItemWidget does -- a shared
    # QHBoxLayout crushes every fixed-size icon down toward its floor, and a
    # QToolButton whose ALLOCATED width lands below its text's natural width
    # gets its own label auto-elided by Qt's style into a bare "...". Living
    # in their own untouched layout (_icon_stack), each badge's width must be
    # INDEPENDENT of the row's width -- squeezing the row into the real
    # sidebar column must not change it at all. Compare against the same
    # badges laid out with the row given plenty of room, rather than against
    # sizeHint() directly, since sizeHint() and the post-layout width are not
    # bit-identical on every platform/DPI -- what must hold is that the row
    # being narrow changes nothing.
    badges = (row.sched_badge, row.limit_badge, row.bg_badge)
    row.setGeometry(0, 0, 2000, ROW_HEIGHT)
    row.layout().activate()
    row._position_icon_stack()
    row._icon_stack.layout().activate()
    roomy_widths = {b.objectName(): b.width() for b in badges}

    row.setGeometry(0, 0, SIDEBAR_WIDTH, ROW_HEIGHT)
    row.layout().activate()
    row._position_icon_stack()
    row._icon_stack.layout().activate()
    for btn in badges:
        roomy_w = roomy_widths[btn.objectName()]
        check(f"row: {btn.objectName()} keeps its full width when the row "
              "is squeezed to the real sidebar width (never elided to '...')",
              btn.width() == roomy_w, (btn.objectName(), btn.width(), roomy_w))

    # "?" waiting indicator: hidden when nobody waits, shown otherwise; clicking
    # it opens the agent dropdown (agentsRequested)
    row.set_stats({"total": 3, "active": 3, "busy": 1, "error": 0,
                   "waiting": 0, "idle": 2})
    check("q-badge: nobody waiting -> hidden", row.q_badge.isHidden())
    row.set_stats({"total": 3, "active": 3, "busy": 1, "error": 0,
                   "waiting": 2, "idle": 2})
    check("q-badge: an agent waiting -> shown", not row.q_badge.isHidden())
    asked = []
    row.agentsRequested.connect(asked.append)
    row.q_badge.click()
    check("q-badge: click asks for the agent list (open dropdown)",
          asked == ["w1"], asked)

    # hourglass + count: agent(s) stopped by the plan usage limit, not yet
    # resumed. Hidden at 0 (mirrors "?"); shown with the count once positive,
    # and must disappear again the instant the count drops back to 0 (a
    # resume, manual or auto-continue) -- this is signal-driven, not polled.
    row.set_stats({"total": 3, "active": 3, "busy": 1, "error": 0,
                   "waiting": 0, "limit_blocked": 0, "idle": 2})
    check("limit-badge: nobody blocked -> hidden", row.limit_badge.isHidden())
    row.set_stats({"total": 3, "active": 3, "busy": 1, "error": 0,
                   "waiting": 0, "limit_blocked": 2, "idle": 2})
    check("limit-badge: 2 agents blocked -> shown with the count",
          not row.limit_badge.isHidden()
          and row.limit_badge.text() == "⏳2", row.limit_badge.text())
    row.set_stats({"total": 3, "active": 3, "busy": 1, "error": 0,
                   "waiting": 0, "limit_blocked": 0, "idle": 2})
    check("limit-badge: back to 0 -> hidden again (live, not stuck on)",
          row.limit_badge.isHidden())
    asked2 = []
    row.agentsRequested.connect(asked2.append)
    row.set_stats({"total": 1, "active": 1, "busy": 0, "error": 0,
                   "waiting": 0, "limit_blocked": 1, "idle": 1})
    row.limit_badge.click()
    check("limit-badge: click asks for the agent list (open dropdown)",
          asked2 == ["w1"], asked2)
    row.deleteLater()

    # no agent with a live process (asleep, stopped, not started): grey
    check("badge: no running agent reads stopped, not idle or empty",
          ws_state({"total": 2, "active": 0, "asleep": 2}) == "stopped"
          and ws_state({"total": 2, "active": 0, "asleep": 0}) == "stopped"
          and ws_state({"total": 2, "active": 1, "asleep": 1}) == "idle"
          and ws_state({"total": 0, "active": 0}) == "empty")
    check("badge: a working or errored agent still wins over the stopped",
          ws_state({"total": 2, "active": 1, "asleep": 1, "busy": 1})
          == "working"
          and ws_state({"total": 2, "active": 0, "asleep": 1, "error": 1})
          == "error")
    colors = AgentCountBadge._STATE_COLOR
    was = ui_theme.ACTIVE_THEME.id
    off = []
    try:
        for tid, t in ui_theme.THEMES.items():
            ui_theme.apply_theme(tid)
            stopped_c = QColor(colors["stopped"]())
            empty_c = QColor(colors["empty"]())
            idle_c = QColor(colors["idle"]())
            bg_l = QColor(t.bg_panel).lightness()
            if (stopped_c.hslSaturation() > 48
                    or stopped_c.name() in (empty_c.name(), idle_c.name())
                    or abs(stopped_c.lightness() - bg_l)
                    <= abs(empty_c.lightness() - bg_l)):
                off.append((tid, stopped_c.name(), empty_c.name(),
                            idle_c.name()))
    finally:
        ui_theme.apply_theme(was)
    check("badge: on every skin the stopped badge is a grey a step past the "
          "empty one, apart from the idle green", not off, off)


def test_row_name_fades_under_badges():
    """The badge stack is painted OVER the name (it owns no layout width, so
    it can never be squeezed), which used to leave a long workspace name
    printing its letters through the icons - reported live as a gear and a
    spinner sitting inside "Video Production", unreadable either way.

    The name now fades out just before the badges: no elision, no reserved
    width, and nothing at all changes on a row with no badges lit."""
    from PySide6.QtGui import QImage, QPainter, QColor
    from PySide6.QtCore import QPoint
    from PySide6.QtWidgets import QApplication
    from app.widgets.ornaments import FadingLabel
    from app.widgets.sidebar import WorkspaceRow, SIDEBAR_WIDTH, ROW_HEIGHT

    QApplication.instance() or QApplication([])
    row = WorkspaceRow("w1", "Video Production", "C:/proj")
    row.setGeometry(0, 0, SIDEBAR_WIDTH, ROW_HEIGHT)

    quiet = {"total": 2, "active": 2, "busy": 0, "error": 0, "waiting": 0,
             "idle": 2, "limit_blocked": 0, "scheduled": 0, "bg_shell": 0}
    row.set_stats(quiet)
    row.layout().activate()
    row._position_icon_stack()
    check("row name: nothing lit -> no fade at all (plain label, full name)",
          row.name_label.fade_x() is None, row.name_label.fade_x())

    lit = dict(quiet, busy=1, bg_shell=1)
    row.set_stats(lit)
    row.layout().activate()
    row._icon_stack.layout().activate()
    row._position_icon_stack()
    want = max(0, row._icon_stack.x() - row.name_label.x()
               - WorkspaceRow._ICON_TEXT_GAP)
    check("row name: badges lit -> fade starts just before the badge stack",
          row.name_label.fade_x() == want,
          (row.name_label.fade_x(), want, row._icon_stack.x(),
           row.name_label.x()))
    check("row name: the name itself is never truncated to fit the badges",
          row.name_label.text() == "Video Production", row.name_label.text())

    # ...and the fade is real ink, not just bookkeeping: paint the label at a
    # width its text overflows and measure how far right the ink reaches.
    def ink_extent(fade_x):
        lab = FadingLabel("Video Production Workspace Folder")
        lab.setStyleSheet("color: rgb(240,240,240); background: transparent;")
        lab.resize(240, 30)
        lab.set_fade_x(fade_x)
        img = QImage(240, 30, QImage.Format.Format_ARGB32)
        img.fill(QColor(0, 0, 0, 0))
        p = QPainter(img)
        lab.render(p, QPoint())
        p.end()
        cols = [x for x in range(240)
                if max(img.pixelColor(x, y).alpha() for y in range(30)) > 30]
        lab.deleteLater()
        return cols[-1] if cols else -1

    # the cover point is taken from the measured ink, never a pixel constant:
    # how long the text paints depends on the installed fonts
    full = ink_extent(None)
    cover = full // 2
    faded = ink_extent(cover)
    check("row name: with no fade the text paints (some ink at all)",
          full > 40, full)
    check("row name: with a fade the ink stops at the badge edge",
          0 < faded <= cover, (faded, cover, full))
    check("row name: a cover at the label's own edge leaves no ink at all",
          ink_extent(0) == -1, ink_extent(0))
    row.deleteLater()


def test_row_name_color_follows_active():
    """The gold bold name comes from `WorkspaceRow[active] #WsName`. Qt does
    not re-evaluate a child's rules when the parent's property flips, so
    after a selection change the old row kept its gold name while the new
    row got the bar and tint but a plain name (reported live)."""
    from PySide6.QtWidgets import QApplication, QWidget, QVBoxLayout
    from app import ui_theme
    from app.widgets.sidebar import WorkspaceRow

    app = QApplication.instance() or QApplication([])
    old_qss = app.styleSheet()
    app.setStyleSheet(ui_theme.build_qss())
    host = QWidget()
    lay = QVBoxLayout(host)
    a = WorkspaceRow("a", "AI Hive", "C:/x")
    b = WorkspaceRow("b", "HiraKata", "C:/y")
    lay.addWidget(a)
    lay.addWidget(b)
    host.show()
    app.processEvents()

    def ink(row):
        lab = row.name_label
        return lab.palette().color(lab.foregroundRole()).name()

    plain = ink(b)
    a.set_active(True)
    app.processEvents()
    gold = ink(a)
    check("row name: the active row's name leaves the plain color",
          gold != plain, (gold, plain))
    a.set_active(False)
    b.set_active(True)
    app.processEvents()
    check("row name: the new active row's name turns gold",
          ink(b) == gold, (ink(b), gold))
    check("row name: the row that lost the selection drops its gold",
          ink(a) == plain, (ink(a), plain))
    host.close()
    host.deleteLater()
    app.setStyleSheet(old_qss)


def test_working_pulses_share_one_phase():
    """The count badges and the collapsed rail each run their own frame clock,
    but the breath they paint comes from one shared clock. Two pulses started
    0.4 s apart (one workspace starts working later than another) must still
    be at the same point of the breath."""
    from PySide6.QtCore import QObject
    from PySide6.QtWidgets import QApplication

    from app.widgets import ornaments

    QApplication.instance() or QApplication([])

    period = ornaments.PULSE_PERIOD_S
    check("pulse: the breath runs 0 -> 1 -> 0 over one period",
          abs(ornaments.pulse_phase(0.0)) < 1e-9
          and abs(ornaments.pulse_phase(period / 2) - 1.0) < 1e-9
          and abs(ornaments.pulse_phase(period)) < 1e-9)
    owner = QObject()
    got = {"a": [], "b": []}
    a = ornaments.working_pulse(owner, lambda v: got["a"].append(v))
    a.start()
    pump(400)
    b = ornaments.working_pulse(owner, lambda v: got["b"].append(v))
    b.start()
    pump(150)
    a.stop(); b.stop()
    now = ornaments.pulse_phase()
    check("pulse: a pulse started later is in step with an earlier one",
          got["a"] and got["b"] and abs(got["a"][-1] - got["b"][-1]) < 0.15
          and abs(got["b"][-1] - now) < 0.25,
          (got["a"][-1:], got["b"][-1:], now))
    owner.deleteLater()


def test_collapsed_sidebar_rail():
    """A collapsed sidebar leaves a thin rail of per-workspace strips in
    sidebar order, coloured like each row's count badge. A click opens that
    workspace, and the rail shows exactly while the sidebar is at width 0,
    including after a restart with the sidebar saved collapsed."""
    from PySide6.QtCore import QAbstractAnimation, QPoint, Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    from app.session_store import SessionStore
    from app.widgets.sidebar import Sidebar, WorkspaceRail, ws_state
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)

    sb = Sidebar()
    rail = WorkspaceRail()
    rail.resize(WorkspaceRail.WIDTH, 400)
    sb.add_row("a", "Alpha", "")
    sb.add_row("b", "Bravo", "")
    sb.add_row("c", "Charlie", "")
    sb.set_rail(rail)
    sb.set_active_row("b")
    sb.set_stats("a", {"total": 2, "active": 2, "busy": 1, "error": 0})
    sb.set_stats("b", {"total": 1, "active": 1, "busy": 0, "error": 0,
                       "waiting": 1})
    sb.set_stats("c", {"total": 1, "active": 0, "busy": 0, "error": 1})

    check("rail: one entry per workspace, in sidebar order",
          [e[0] for e in rail._entries] == ["a", "b", "c"], rail._entries)
    check("rail: strips share the count badge's states",
          [ws_state(e[2]) for e in rail._entries]
          == ["working", "idle", "error"],
          [ws_state(e[2]) for e in rail._entries])
    check("rail: the active workspace's strip is the wide one",
          rail.strip_rect(1).width() > rail.strip_rect(0).width()
          and rail.strip_rect(0).width() == rail.strip_rect(2).width(),
          [rail.strip_rect(i).width() for i in range(3)])
    check("rail: tooltip names the workspace and how many are waiting",
          rail.tooltip_for(1).startswith("Bravo")
          and "1 waiting" in rail.tooltip_for(1), rail.tooltip_for(1))
    check("rail: no pulse while the rail is hidden",
          rail._anim.state() != QAbstractAnimation.State.Running)

    picked = []
    rail.workspaceSelected.connect(picked.append)
    mid = rail.strip_rect(2).center()
    QTest.mouseClick(rail, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                     QPoint(mid.x(), mid.y()))
    QTest.mouseClick(rail, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                     QPoint(5, 395))
    check("rail: a strip click selects its workspace, empty rail does not",
          picked == ["c"], picked)

    sb.apply_layout([{"type": "category", "id": "k", "name": "K",
                      "collapsed": True, "children": ["c"]},
                     {"type": "workspace", "id": "a"},
                     {"type": "workspace", "id": "b"}])
    sb.set_row_name("a", "Alpha 2")
    check("rail: follows reorders (collapsed categories included) and renames",
          [(e[0], e[1]) for e in rail._entries]
          == [("c", "Charlie"), ("a", "Alpha 2"), ("b", "Bravo")],
          rail._entries)
    rail.resize(WorkspaceRail.WIDTH, 40)
    check("rail: a short rail squeezes strips so every workspace keeps one",
          rail.strip_rect(2).bottom() < 40 and rail.strip_rect(2).height() >= 3,
          rail.strip_rect(2))
    sb.remove_row("c")
    check("rail: a removed workspace loses its strip",
          [e[0] for e in rail._entries] == ["a", "b"], rail._entries)

    # --- in the window: visibility follows the collapse, clicks switch ---
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-rail-"))
    store = SessionStore(path=tmp / "s.json")
    win = create_main_window(store)
    win.resize(1200, 700)
    win.show()
    pump(100)
    mgr = win.manager
    wa = mgr.workspaces[0]
    wb = mgr.create_workspace("Bravo")
    mgr.set_active(wa.id)
    check("rail: hidden while the sidebar is open", win.ws_rail.isHidden())
    tb = win.top_bar.toggle_btn
    check("toggle icon: an open sidebar shows the collapse icon",
          tb.icon_name() == "sidebar_close", tb.icon_name())
    win._toggle_sidebar()
    pump(50)
    check("rail: shown once the sidebar collapses",
          win.body_split.sizes()[0] == 0 and win.ws_rail.isVisible(),
          win.body_split.sizes())
    check("toggle icon: a collapsed sidebar shows the expand icon",
          tb.icon_name() == "sidebar_open", tb.icon_name())
    # the icon is painted, so make sure both states actually render ink
    pix = tb.grab().toImage()
    check("toggle icon: the expand icon paints ink",
          any(pix.pixelColor(x, y) != pix.pixelColor(0, 0)
              for x in range(pix.width()) for y in range(pix.height())))
    i = [e[0] for e in win.ws_rail._entries].index(wb.id)
    mid = win.ws_rail.strip_rect(i).center()
    QTest.mouseClick(win.ws_rail, Qt.MouseButton.LeftButton,
                     Qt.KeyboardModifier.NoModifier, QPoint(mid.x(), mid.y()))
    check("rail: clicking a strip opens that workspace, sidebar stays shut",
          mgr.active_id == wb.id and win.body_split.sizes()[0] == 0,
          (mgr.active_id, win.body_split.sizes()))
    win._save_now()
    win.close()
    pump(100)

    win2 = create_main_window(store)
    check("rail: a sidebar saved collapsed restores with the rail showing",
          not win2.ws_rail.isHidden() and win2.body_split.sizes()[0] == 0,
          win2.body_split.sizes())
    check("toggle icon: a sidebar restored collapsed shows the expand icon",
          win2.top_bar.toggle_btn.icon_name() == "sidebar_open")
    win2._toggle_sidebar()
    check("rail: reopening the sidebar hides the rail",
          win2.ws_rail.isHidden(), win2.body_split.sizes())
    check("toggle icon: reopening flips it back to the collapse icon",
          win2.top_bar.toggle_btn.icon_name() == "sidebar_close")
    win2.close()
    pump(100)
    shutil.rmtree(tmp, ignore_errors=True)


def test_workspace_reorder():
    """Workspace order: a drop in the sidebar re-sequences its rows and
    emits the new top-to-bottom order (a drop on itself emits nothing), and
    WorkspaceManager.reorder_workspaces re-sequences the model, fires
    sidebarLayoutChanged, and the order survives a session round trip."""
    from PySide6.QtWidgets import QApplication
    from app.widgets.sidebar import Sidebar
    from app.workspace_manager import WorkspaceManager

    QApplication.instance() or QApplication([])
    sb = Sidebar()
    sb.add_row("a", "Alpha", "A")
    sb.add_row("b", "Bravo", "B")
    sb.add_row("c", "Charlie", "C")
    seen = []
    sb.reordered.connect(lambda ids: seen.append(list(ids)))
    sb._on_node_dropped("workspace", "c", "a", "above")   # c above a
    check("reorder: c dropped above a emits c,a,b",
          seen == [["c", "a", "b"]], seen)
    sb._on_node_dropped("workspace", "c", "b", "below")   # c below b
    check("reorder: c dropped below b emits a,b,c",
          seen[-1:] == [["a", "b", "c"]], seen)
    check("reorder: the rebuild kept all three rows",
          set(sb._ws_widgets) == {"a", "b", "c"}, set(sb._ws_widgets))
    sb._on_node_dropped("workspace", "b", "b", "below")   # dropped on itself
    check("reorder: dropping a row on itself emits nothing",
          len(seen) == 2, seen)
    sb.deleteLater()

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-reorder-"))
    mgr = WorkspaceManager()
    a = mgr.create_workspace("Alpha", str(tmp))
    b = mgr.create_workspace("Bravo", str(tmp))
    c = mgr.create_workspace("Charlie", str(tmp))
    fired = []
    mgr.sidebarLayoutChanged.connect(lambda: fired.append(True))
    mgr.reorder_workspaces([c.id, a.id, b.id])
    check("mgr reorder: workspaces now c,a,b",
          [w.id for w in mgr.workspaces] == [c.id, a.id, b.id])
    check("mgr reorder: sidebarLayoutChanged fired", bool(fired))
    data = mgr.to_session_dict()
    check("mgr reorder: session persists the new order",
          [w["id"] for w in data["workspaces"]] == [c.id, a.id, b.id])
    mgr2 = WorkspaceManager()
    mgr2.load_session_dict(data)
    check("mgr reorder: reload keeps c,a,b order",
          [w.id for w in mgr2.workspaces] == [c.id, a.id, b.id])


def test_agent_card_reorder():
    """Drag-to-reorder agent cards within a workspace: WorkspacePage._reorder_to
    re-sequences cards + emits reorderCommitted, _drop_index maps a cursor to an
    insertion index, the header gesture starts a drag only past a threshold, the
    drag is gated off in solo / single-card, and WorkspaceManager.reorder_agents
    re-sequences + persists the agent order."""
    from PySide6.QtCore import QEvent, QPointF, QRect, Qt
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtWidgets import QApplication
    from app.widgets.workspace_page import WorkspacePage
    from app.widgets.terminal_card import CARD_REORDER_MIME
    from app.workspace_manager import WorkspaceManager, Workspace
    from app.terminal_agent import TerminalAgent
    from app.process_worker import AgentKind, build_spec
    QApplication.instance() or QApplication([])

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-cardreorder-"))
    ws = Workspace(id="w1", name="WS", project_path=str(tmp))
    for nm in ("A", "B", "C"):
        ws.agents.append(TerminalAgent(build_spec(AgentKind.CLAUDE, nm,
                                                  cwd=str(tmp))))
    page = WorkspacePage(ws)
    for a in ws.agents:
        page.add_agent(a)
    names = lambda: [c.agent.spec.name for c in page.cards]
    check("reorder: cards start in A,B,C order", names() == ["A", "B", "C"])

    committed = []
    page.reorderCommitted.connect(lambda wid, ids: committed.append((wid, ids)))
    page._reorder_to(page.cards[0], 2)   # move A to the end
    check("reorder: moving A to index 2 yields B,C,A", names() == ["B", "C", "A"])
    check("reorder: reorderCommitted emits (ws_id, new id order)",
          committed and committed[0][0] == "w1"
          and committed[0][1] == [c.agent.id for c in page.cards])

    committed.clear()
    page._reorder_to(page.cards[1], 1)   # already at index 1 → no change
    check("reorder: a no-op move does not re-emit", committed == [])

    # _drop_index maps a cursor (grid-host coords) to an insertion index in
    # reading order; drive it with hand-set geometries (headless has no layout)
    page._drag_card = None
    # cards clamp to a 300x180 minimum, so lay the synthetic row out above that
    for i, c in enumerate(page.cards):
        c.setGeometry(QRect(i * 300, 0, 300, 180))   # centers at 150, 450, 750
    check("reorder: cursor before the first card -> index 0",
          page._drop_index(QPointF(20, 90).toPoint()) == 0)
    check("reorder: cursor over the 2nd card's right half -> index 2",
          page._drop_index(QPointF(500, 90).toPoint()) == 2)
    check("reorder: cursor past the last card -> index 3 (append)",
          page._drop_index(QPointF(900, 90).toPoint()) == 3)

    # gating: not our mime / solo / single card must be rejected
    class _Mime:
        def __init__(self, ok): self._ok = ok
        def hasFormat(self, f): return self._ok and f == CARD_REORDER_MIME
    class _Evt:
        def __init__(self, ok): self._m = _Mime(ok)
        def mimeData(self): return self._m
    check("reorder: a foreign drag is not reorderable",
          not page._reorderable(_Evt(False)))
    check("reorder: reorderable with 2+ cards, not soloed",
          page._reorderable(_Evt(True)))
    page._solo_card = page.cards[0]
    check("reorder: disabled while a card is maximized (solo)",
          not page._reorderable(_Evt(True)))
    page._solo_card = None

    # header gesture: a drag past the slop starts a reorder; a tiny move doesn't
    card = page.cards[0]
    fired = []
    card._begin_reorder_drag = lambda: fired.append(1)   # avoid blocking QDrag
    hdr = card.header
    press = QMouseEvent(QEvent.Type.MouseButtonPress, QPointF(40, 10),
                        Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
                        Qt.KeyboardModifier.NoModifier)
    move_big = QMouseEvent(QEvent.Type.MouseMove, QPointF(80, 12),
                           Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton,
                           Qt.KeyboardModifier.NoModifier)
    hdr.mousePressEvent(press)
    hdr.mouseMoveEvent(move_big)
    check("reorder: header drag past threshold starts the reorder drag",
          fired == [1])
    fired.clear()
    move_tiny = QMouseEvent(QEvent.Type.MouseMove, QPointF(43, 11),
                            Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton,
                            Qt.KeyboardModifier.NoModifier)
    hdr.mousePressEvent(press)
    hdr.mouseMoveEvent(move_tiny)
    check("reorder: a sub-threshold move does NOT drag (click/rename safe)",
          fired == [])

    # manager side: reorder_agents re-sequences ws.agents + marks dirty, and the
    # new order is what serializes (persistence is by list position)
    mgr = WorkspaceManager()
    w = mgr.create_workspace("WS", str(tmp))
    ags = [TerminalAgent(build_spec(AgentKind.CLAUDE, n, cwd=str(tmp)))
           for n in ("A", "B", "C")]
    w.agents.extend(ags)
    dirty = []
    mgr.dirty.connect(lambda: dirty.append(1))
    mgr.reorder_agents(w.id, [ags[2].id, ags[0].id, ags[1].id])
    check("mgr reorder_agents: ws.agents now C,A,B",
          [a.spec.name for a in w.agents] == ["C", "A", "B"])
    check("mgr reorder_agents: marked the session dirty", bool(dirty))
    data = mgr.to_session_dict()
    terms = data["workspaces"][0]["terminals"]
    check("mgr reorder_agents: serialized order matches (persist by position)",
          [t["name"] for t in terms] == ["C", "A", "B"])
    dirty.clear()
    mgr.reorder_agents(w.id, [ags[2].id, ags[0].id, ags[1].id])  # same order
    check("mgr reorder_agents: an unchanged order does not re-dirty",
          dirty == [])


def test_workspace_header():
    """The workspace header: Delete sits left of Open folder, Open left of
    Change, one layout spacing between every button, and the terminal
    button right after the path. The path shows in full whenever it fits
    and elides only what the buttons would otherwise be squeezed by. Too
    narrow, the buttons first trim their padding, then drop the Map,
    Activity and New Agent labels, and the header's minimum is that compact
    row, so the splitter narrows the page instead of pushing the sidebar
    off a laptop screen."""
    from PySide6.QtGui import QFontMetrics
    from PySide6.QtWidgets import QApplication
    from app.widgets.workspace_page import PATH_MIN_W, WorkspacePage
    from app.workspace_manager import Workspace
    from main import setup_application

    app = QApplication.instance() or QApplication([])
    # the stylesheet: the tight padding step lives in it
    setup_application(app)
    long_path = "C:/Users/someone/Documents/Really/Deeply/Nested/Project/ai-hive"
    ws = Workspace(id="w1", name="WS", project_path=long_path)
    page = WorkspacePage(ws)

    order = [page._header_lay.itemAt(i).widget()
             for i in range(page._header_lay.count())]
    order = [w for w in order if w is not None]
    idx_delete = order.index(page.delete_btn)
    idx_open = order.index(page.open_btn)
    idx_change = order.index(page.change_btn)
    check("workspace header: delete sits left of open folder, open left of "
          "change",
          idx_delete < idx_open < idx_change,
          (idx_delete, idx_open, idx_change))

    # one gap between every header button: a spacer item between Change and
    # Layout once made that gap 20px against the 6px everywhere else. The
    # lanes box is shown so its two gaps are measured too.
    page.set_lanes_state(False, available=True)
    page.resize(1400, 600)
    page.show()
    app.processEvents()
    row = order[order.index(page.delete_btn):]
    gaps = [b.geometry().left() - a.geometry().right() - 1
            for a, b in zip(row, row[1:])]
    spacing = page._header_lay.spacing()
    check("workspace header: every button from Delete to New Agent sits one "
          "layout spacing from the next",
          len(row) == 9 and row[-1] is page.add_agent_btn
          and all(w.isVisible() for w in row)
          and gaps == [spacing] * (len(row) - 1),
          (spacing, gaps, [w.isVisible() for w in row]))
    page.set_lanes_state(False, available=False)
    app.processEvents()
    check("workspace header: the path stays within the width the row leaves "
          "it when the lanes box is hidden",
          page.path_label.width() <= page._path_budget(),
          (page.path_label.width(), page._path_budget()))
    # the terminal button follows the path's text, not the far side of the
    # gap between the path and the other buttons
    gap = (page.terminal_btn.geometry().left()
           - page.path_label.geometry().right() - 1)
    check("workspace header: the terminal button sits right after the path",
          order.index(page.terminal_btn) == order.index(page.path_label) + 1
          and gap == spacing
          and page.terminal_btn.geometry().right()
          < page.delete_btn.geometry().left(),
          (gap, spacing))
    page.hide()

    deleted = []
    page.deleteRequested.connect(deleted.append)
    page.delete_btn.click()
    check("workspace header: delete button emits deleteRequested(ws_id)",
          deleted == ["w1"], deleted)
    opened, added = [], []
    page.terminalRequested.connect(opened.append)
    page.addRequested.connect(added.append)
    page.terminal_btn.click()
    page.add_agent_btn.click()
    check("workspace header: the terminal button emits terminalRequested "
          "and New Agent emits addRequested, both with the ws_id",
          opened == ["w1"] and added == ["w1"], (opened, added))

    # a wide window has room for the full path plus every button
    page.resize(1600, 200)
    page.show()
    app.processEvents()
    check("workspace header: a wide window shows the FULL path, not "
          "truncated to a stub with empty space beside it",
          page.path_label.text() == long_path, page.path_label.text())

    # a narrow window does not have room for the buttons AND the full path;
    # the path must give way rather than overlap/squeeze the buttons
    page.resize(260, 200)
    app.processEvents()
    check("workspace header: a narrow window elides the path instead of "
          "overlapping the buttons",
          page.path_label.text() != long_path, page.path_label.text())
    shown = QFontMetrics(page.path_label.font()).horizontalAdvance(
        page.path_label.text())
    check("workspace header: the elided path fits the label it sits in",
          shown <= page.path_label.width(),
          (shown, page.path_label.width()))

    # growing back out restores the full path (not stuck at the smaller
    # elision like the old self-referential width computation)
    page.resize(1600, 200)
    app.processEvents()
    check("workspace header: the full path comes back once there is room "
          "again",
          page.path_label.text() == long_path, page.path_label.text())

    # New Agent and the terminal button made the row wider: a header too
    # narrow for every label shows Map, Activity and New Agent as icons, and
    # its minimum is that compact row, so the splitter narrows the page
    # instead of squeezing the sidebar off a laptop screen
    labels = [b.text() for b, _, _ in page._compact_labels]
    full_need = page._header_used() + PATH_MIN_W
    tight_need = page._header_need(1)
    widths = {b: b.sizeHint().width() for b in page._tight_buttons}
    # a little too narrow: the buttons trim their side padding first and
    # keep every label (a smaller screen still reads Map, Activity, ...)
    page.resize(full_need - 10, 200)
    app.processEvents()
    check("workspace header: a slightly narrow header trims the buttons' "
          "padding before dropping any label",
          tight_need < full_need - 10
          and [b.text() for b, _, _ in page._compact_labels] == labels
          and all(b.sizeHint().width() < widths[b]
                  for b in page._tight_buttons
                  if b is not page.tests_label)     # no padding to trim
          and page._header_used() + PATH_MIN_W <= page.header.width(),
          (tight_need, full_need,
           [(b.objectName(), widths[b], b.sizeHint().width())
            for b in page._tight_buttons]))
    page.resize(tight_need - 10, 200)
    app.processEvents()
    check("workspace header: a narrow header drops the Map, Activity, "
          "New Agent, Plans and GitHub tests labels",
          [b.text() for b, _, _ in page._compact_labels]
          == ["", "", "＋", "", ""]
          and page.header.minimumWidth() == page._header_need(2)
          < tight_need,
          ([b.text() for b, _, _ in page._compact_labels],
           page.header.minimumWidth(), tight_need, full_need))
    check("workspace header: the compact row still fits its header",
          page._header_used() + PATH_MIN_W <= page.header.width(),
          (page._header_used(), page.header.width()))
    page.resize(full_need + 10, 200)
    app.processEvents()
    check("workspace header: the labels come back once they fit",
          [b.text() for b, _, _ in page._compact_labels] == labels
          and all(b.sizeHint().width() == widths[b]
                  for b in page._tight_buttons),
          [b.text() for b, _, _ in page._compact_labels])
    page.deleteLater()


def test_workspace_header_trash_and_repo_seam():
    """The folder and delete button left of Open repo are painted line icons
    at the same weight as Layout/Map (the 🗀/🗑 font glyphs drew too thin),
    the trash still turns red on hover, the path matches the buttons' text,
    and hovering Open
    repo lights the shared edge on the dropdown half, or its hover box had
    no right side."""
    from PySide6.QtCore import QCoreApplication, QEvent, Qt
    from PySide6.QtWidgets import QApplication
    from app.widgets.workspace_page import WorkspacePage
    from app.workspace_manager import Workspace
    from main import setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)
    page = WorkspacePage(Workspace(id="w1", name="WS",
                                   project_path="C:/proj/ai-hive"))
    page.resize(1300, 200)
    page.show()
    app.processEvents()

    from app.widgets.header_icons import IconLabel, IconToolButton
    trash = page.delete_btn
    check("header trash: a painted line icon like Layout/Map, no glyph text",
          isinstance(trash, IconToolButton)
          and trash._icon_name == "trash" and trash.text() == "",
          (type(trash).__name__, trash.text()))

    def reddish(widget):
        img = widget.grab().toImage()
        return sum(1 for x in range(img.width()) for y in range(img.height())
                   if (c := img.pixelColor(x, y)).red() > c.green() + 60
                   and c.red() > c.blue() + 60)

    rest_red = reddish(trash)
    trash.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, True)
    QCoreApplication.sendEvent(trash, QEvent(QEvent.Type.Enter))
    app.processEvents()
    hover_red = reddish(trash)
    trash.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, False)
    QCoreApplication.sendEvent(trash, QEvent(QEvent.Type.Leave))
    app.processEvents()
    check("header trash: hovering turns the painted icon red",
          rest_red == 0 and hover_red > 10, (rest_red, hover_red))

    folder = page.header.findChildren(IconLabel)
    check("header path: the folder is the painted line icon",
          any(w._icon_name == "folder" for w in folder),
          [w._icon_name for w in folder])
    path, repo = page.path_label, page.repo_btn
    check("header path: same font size and ink as the buttons",
          path.font().pointSizeF() == repo.font().pointSizeF()
          and path.font().pixelSize() == repo.font().pixelSize()
          and path.palette().windowText().color()
          == repo.palette().buttonText().color(),
          (path.font().pixelSize(), repo.font().pixelSize(),
           path.palette().windowText().color().name(),
           repo.palette().buttonText().color().name()))
    # the folder, terminal and trash beside the path read in proportion to
    # the labelled buttons: larger icons, the same height and centre line
    from app.widgets.header_icons import ICON_SIZE, PATH_ICON_SIZE
    term = page.terminal_btn
    centre = page.repo_btn.geometry().center().y()
    check("header path icons: the folder, terminal and trash draw larger "
          "than the labelled buttons' icons",
          PATH_ICON_SIZE > ICON_SIZE and trash.ICON == PATH_ICON_SIZE
          and term.ICON == PATH_ICON_SIZE
          and any(w._icon_px == PATH_ICON_SIZE for w in folder
                  if w._icon_name == "folder"),
          (PATH_ICON_SIZE, trash.ICON, term.ICON))
    check("header path icons: terminal and trash are as tall as Open repo "
          "and share its centre line",
          trash.height() == term.height() == page.repo_btn.height()
          and trash.geometry().center().y() == centre
          and term.geometry().center().y() == centre,
          (trash.geometry().getRect(), term.geometry().getRect(),
           page.repo_btn.geometry().getRect()))

    def ink_rows(widget):
        img = widget.grab().toImage()
        bg = img.pixelColor(1, img.height() // 2)
        rows = [y for y in range(img.height())
                if any(abs(img.pixelColor(x, y).lightness() - bg.lightness())
                       > 60 for x in range(3, img.width() - 3))]
        return rows[0], rows[-1], img.height()

    top, bottom, h = ink_rows(trash)
    check("header path icons: the trash icon is vertically centred in its "
          "button",
          abs(top - (h - 1 - bottom)) <= 1, (top, bottom, h))

    repo, drop = page.repo_btn, page.repo_activity_btn
    seam = drop.mapTo(page, drop.rect().topLeft())
    top = repo.mapTo(page, repo.rect().topLeft())

    def pixel(x, y):
        return page.grab().toImage().pixelColor(x, y).name()

    mid_y = seam.y() + drop.height() // 2
    rest = pixel(seam.x(), mid_y)
    repo.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, True)
    QCoreApplication.sendEvent(repo, QEvent(QEvent.Type.Enter))
    app.processEvents()
    lit = pixel(seam.x(), mid_y)
    edge = pixel(top.x() + repo.width() // 2, top.y())
    check("repo seam: hovering Open repo lights the dropdown's left edge",
          drop.property("seamLit") is True and lit != rest,
          (drop.property("seamLit"), rest, lit))
    check("repo seam: the lit edge matches Open repo's hover border",
          lit == edge, (lit, edge))
    repo.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, False)
    QCoreApplication.sendEvent(repo, QEvent(QEvent.Type.Leave))
    app.processEvents()
    check("repo seam: leaving Open repo puts the edge back",
          drop.property("seamLit") is False
          and pixel(seam.x(), mid_y) == rest,
          (drop.property("seamLit"), pixel(seam.x(), mid_y), rest))
    page.deleteLater()


def test_repo_dropdown_second_click_closes():
    """A second click on the dropdown arrow beside Open repo closes the
    activity menu. The popup grab hands that press to the menu, which closes
    as for any outside click, and Qt then replayed the press to the arrow,
    whose click opened the menu again. QTest clicks bypass the grab, so the
    check feeds the menu the press it would get."""
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtWidgets import QApplication
    from app.widgets.workspace_page import WorkspacePage
    from app.workspace_manager import Workspace
    from main import setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)
    page = WorkspacePage(Workspace(id="w1", name="WS",
                                   project_path="C:/proj/ai-hive"))
    page.resize(1300, 200)
    page.show()
    app.processEvents()
    drop, menu = page.repo_activity_btn, page.repo_activity_menu
    no_replay = Qt.WidgetAttribute.WA_NoMouseReplay

    def press_at(widget):
        g = widget.mapToGlobal(widget.rect().center())
        ev = QMouseEvent(QEvent.Type.MouseButtonPress,
                         QPointF(menu.mapFromGlobal(g)), QPointF(g),
                         Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
                         Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(menu, ev)
        app.processEvents()

    drop.click()
    app.processEvents()
    check("repo dropdown: clicking the arrow opens the menu",
          menu.isVisible())
    press_at(drop)
    check("repo dropdown: a press on the arrow closes the open menu",
          not menu.isVisible())
    check("repo dropdown: ...and is not replayed to the arrow to reopen it",
          menu.testAttribute(no_replay))
    drop.click()
    app.processEvents()
    check("repo dropdown: opening again re-arms the replay for other clicks",
          menu.isVisible() and not menu.testAttribute(no_replay))
    press_at(page.repo_btn)
    check("repo dropdown: a press elsewhere closes it and still replays there",
          not menu.isVisible() and not menu.testAttribute(no_replay))
    menu.hide()
    page.deleteLater()


def test_sidebar_categories():
    """Categories: create one, drag workspaces into and out of it, collapse
    it, delete it (its workspaces spill back out in place). The tinted group
    box behind a category covers its header and its members, never a
    top-level workspace. The layout (membership, order, collapse) survives
    a session round trip, and a v3 session without one loads with every
    workspace uncategorized in load order."""
    from PySide6.QtGui import QPixmap
    from PySide6.QtWidgets import QApplication
    from app.widgets.sidebar import Sidebar
    from app.workspace_manager import WorkspaceManager, SESSION_VERSION

    QApplication.instance() or QApplication([])
    sb = Sidebar()
    for i in ("a", "b", "c"):
        sb.add_row(i, i.upper(), i)
    emits = []
    sb.layoutChanged.connect(lambda nodes: emits.append(nodes))

    cid = sb._add_category("Work")
    check("cat: category node created", sb._cat_node(cid) is not None)
    sb._on_node_dropped("workspace", "a", cid, "on")
    sb._on_node_dropped("workspace", "b", cid, "on")
    check("cat: a,b are children of the category",
          sb._cat_node(cid)["children"] == ["a", "b"],
          sb._cat_node(cid)["children"])
    check("cat: c stays top-level; all three still present",
          sb._ws_node_ids() == ["c", "a", "b"], sb._ws_node_ids())

    tree = sb.tree
    cat_idx = tree.indexFromItem(sb._cat_items[cid])
    check("cat container: the header is its own group's header, a member "
          "joins the group, a top-level workspace is in none",
          tree._row_category(cat_idx) == cid
          and tree._is_category_header(cat_idx)
          and tree._row_category(tree.indexFromItem(sb._ws_items["a"])) == cid
          and tree._row_category(tree.indexFromItem(sb._ws_items["c"])) == "")
    sb.resize(240, 220)
    sb.show()
    QApplication.processEvents()
    pm = QPixmap(sb.size())
    sb.render(pm)   # the group box paints headlessly without raising
    sb.hide()

    sb._on_node_dropped("workspace", "a", "c", "above")  # a back out
    check("cat: a moved out; category keeps only b",
          sb._cat_node(cid)["children"] == ["b"],
          sb._cat_node(cid)["children"])
    sb._on_cat_toggled(cid)
    check("cat: toggle collapses the category",
          sb._cat_node(cid)["collapsed"] is True)
    sb._on_cat_deleted(cid)
    check("cat: delete removes category; child b spills back out",
          sb._cat_node(cid) is None
          and set(sb._ws_node_ids()) == {"a", "b", "c"}, sb._ws_node_ids())
    check("cat: layoutChanged fired on each structural change",
          len(emits) >= 5)
    sb.deleteLater()

    # --- the manager's layout and its persistence ---
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-cat-"))
    mgr = WorkspaceManager()
    a = mgr.create_workspace("Alpha", str(tmp))
    b = mgr.create_workspace("Bravo", str(tmp))
    c = mgr.create_workspace("Charlie", str(tmp))
    mgr.apply_sidebar_layout([
        {"type": "workspace", "id": a.id},
        {"type": "category", "id": "cat1", "name": "Work",
         "collapsed": True, "children": [c.id, b.id]},
    ])
    check("cat persist: flattened order is a, c, b",
          [w.id for w in mgr.workspaces] == [a.id, c.id, b.id])
    data = mgr.to_session_dict()
    check("cat persist: saved under the current SESSION_VERSION",
          data["version"] == SESSION_VERSION)
    mgr2 = WorkspaceManager()
    mgr2.load_session_dict(data)
    cat = next((n for n in mgr2.sidebar_layout() if n["type"] == "category"),
               None)
    check("cat persist: reload restores the category + collapse + children",
          cat is not None and cat["collapsed"] is True
          and cat["children"] == [c.id, b.id], cat)
    check("cat persist: reload keeps flattened order a, c, b",
          [w.id for w in mgr2.workspaces] == [a.id, c.id, b.id])

    v3 = {"version": 3, "active": "",
          "workspaces": [{"id": "x", "name": "X", "project_path": str(tmp),
                          "layout": "auto", "terminals": []},
                         {"id": "y", "name": "Y", "project_path": str(tmp),
                          "layout": "auto", "terminals": []}]}
    mgr3 = WorkspaceManager()
    mgr3.load_session_dict(v3)
    check("cat persist: v3 migrates to uncategorized in load order",
          [n["id"] for n in mgr3.sidebar_layout()] == ["x", "y"]
          and all(n["type"] == "workspace" for n in mgr3.sidebar_layout()))


def test_restore_and_add_layout_work():
    """Only the changed hidden page needs layout. During a restore the
    final grid is the only one needed, even for a fixed-size layout."""
    from unittest.mock import patch
    from PySide6.QtWidgets import QApplication
    from app import providers
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from app.widgets.workspace_page import WorkspacePage
    from app.workspace_manager import WorkspaceManager
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)
    src = WorkspaceManager()
    for i in range(3):
        ws = src.create_workspace(str(i), SCRATCH_CWD)
        for k in range(3):
            src.add_terminal(ws.id, build_spec(AgentKind.CMD, str(k)),
                             autostart=False)
    data = src.to_session_dict()
    for record in data["workspaces"]:
        record["layout"] = "2x2"
        for agent in record["terminals"]:
            agent["kind"] = "openai"
    tiles = []
    retile = WorkspacePage._retile

    def track(page):
        if page.cards:
            tiles.append(len(page.cards))
        retile(page)

    store = SessionStore(path=Path(tempfile.mkdtemp()) / "session.json")
    with patch.object(WorkspacePage, "_retile", track), patch.object(
            providers, "resolve_program", return_value="codex") as find:
        win = create_main_window(store, data)
        check("restore: look up the CLI once across three workspaces",
              find.call_count == 1 and len(win.manager.all_agents()) == 9,
              find.call_count)
        check("restore: tile each populated page once",
              tiles == [3, 3, 3] and all(len(p._empty_slots) == 1
                                          for p in win._pages.values()), tiles)
    win.show()
    win.settle_layout()
    stack = win.stack
    stack._hidden_layout_timer.start()
    with patch.object(stack, "layout_hidden_page",
                      wraps=stack.layout_hidden_page) as layout:
        ws = win.manager.create_workspace("New", SCRATCH_CWD)
        agent = win.manager.add_terminal(ws.id, build_spec(AgentKind.CMD, "A"),
                                         autostart=False)
        win.manager.remove_terminal(ws.id, agent.id)
        check("add: each edit lays out just its own hidden page",
              [c.args[0] for c in layout.call_args_list] == [win._pages[ws.id]] * 3)
        check("add: a pending stack resize is still armed", stack.layout_pending())
    win.close()


def test_restore_builds_rows_once():
    """A restored session builds the sidebar once and lays the hidden pages out
    once (MainWindow._adopt_existing_model). Adding the workspaces one at a
    time rebuilt the sidebar per workspace and laid out every page added so
    far each time: 17 rebuilds, 150 rows and 15 passes for 15 workspaces.
    The batched rows must match the one-at-a-time ones, the one pass must
    come after the last card is added (in a window shown before adoption,
    every card on a hidden page has its laid-out size when adoption ends),
    and a workspace added later still gets its row and its layout at once."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from app.widgets import main_window as mw
    from app.widgets.sidebar import Sidebar, WorkspaceRow
    from app.workspace_manager import WorkspaceManager
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-batch-"))
    src = WorkspaceManager()
    wss = []
    for i in range(15):
        folder = tmp / f"ws{i}"
        (folder / "pkg").mkdir(parents=True)
        (folder / "readme.md").write_text("x", encoding="utf-8")
        wss.append(src.create_workspace(f"W{i}", str(folder)))
    # cards on the first page in sidebar order (ws6: the stack's current page
    # while the pages are added), the last one (ws14: added after every
    # earlier pass), one in between and the active one
    for i, n in ((6, 2), (5, 1), (7, 1), (14, 1)):
        for k in range(n):
            src.add_terminal(wss[i].id, build_spec(
                AgentKind.CMD, f"A{i}{k}", cwd=wss[i].project_path),
                autostart=False)
    ids = [w.id for w in wss]
    src.apply_sidebar_layout([
        {"type": "workspace", "id": ids[6]},
        {"type": "category", "id": "cw", "name": "Work", "collapsed": True,
         "children": [ids[3], ids[4]]},
        {"type": "category", "id": "cp", "name": "Play", "collapsed": False,
         "children": [ids[10], ids[2]]},
    ])
    src.set_active(ids[7])
    data = src.to_session_dict()
    open_trees = [ids[2], ids[3], ids[9]]
    data["ui"] = {"file_trees_open": open_trees}
    store = SessionStore(path=tmp / "session.json")
    store.save(data)

    orig = (Sidebar.rebuild, Sidebar._add_ws_item,
            mw.PageStack.layout_hidden_pages, mw.MainWindow._adopt_existing_model)

    def build(show_first=False):
        """create_main_window, counting the work, and with show_first the
        hidden cards a fresh pass right after adoption would still move."""
        counts = {"rebuild": 0, "rows": 0, "pass": 0}

        def rebuild(self):
            counts["rebuild"] += not self._batching
            orig[0](self)

        def add_ws_item(self, *a):
            counts["rows"] += 1
            orig[1](self, *a)

        def layout_hidden_pages(self):
            counts["pass"] += not self._batching
            orig[2](self)

        def adopt(self, *a):
            if show_first:
                # at launch the window shows after adoption, and a page shown
                # inside a hidden stack lays out only its own top level, so
                # no card can have its width yet. Shown first, the pass
                # reaches the cards.
                self.resize(1200, 700)
                self.show()
            orig[3](self, *a)
            if show_first:
                hidden = [c for p in self._pages.values()
                          if p is not self.stack.currentWidget()
                          for c in p.cards]
                was = {c: c.geometry() for c in hidden}
                orig[2](self.stack)
                counts["hidden"] = [c.agent.spec.name for c in hidden]
                counts["moved"] = {c.agent.spec.name: (g, c.geometry())
                                   for c, g in was.items()
                                   if g != c.geometry()}

        Sidebar.rebuild = rebuild
        Sidebar._add_ws_item = add_ws_item
        mw.PageStack.layout_hidden_pages = layout_hidden_pages
        mw.MainWindow._adopt_existing_model = adopt
        try:
            return create_main_window(store), counts
        finally:
            (Sidebar.rebuild, Sidebar._add_ws_item,
             mw.PageStack.layout_hidden_pages,
             mw.MainWindow._adopt_existing_model) = orig

    win, built = build()
    sb = win.sidebar
    mgr = win.manager
    check("batch: the window build rebuilds the sidebar once",
          built["rebuild"] == 1, built)
    check("batch: one row built per workspace", built["rows"] == 15, built)
    check("batch: one hidden-page layout pass", built["pass"] == 1, built)
    # a rebuild's old rows go by deleteLater, and no event loop runs during
    # the build: every row still alive got re-polished by both stylesheet
    # applications in _restore_ui_state
    alive = [w for w in QApplication.allWidgets()
             if isinstance(w, WorkspaceRow) and win.isAncestorOf(w)]
    check("batch: no discarded rows outlive the build",
          len(alive) == 15, len(alive))
    check("batch: restoring the rows schedules no save",
          not win._save_timer.isActive())

    # the same rows the one-at-a-time path builds
    ref = Sidebar()
    ref.files_root_provider = sb.files_root_provider
    ref.agents_provider = sb.agents_provider
    for ws in mgr.workspaces:
        ref.add_row(ws.id, ws.name, os.path.basename(ws.project_path))
        ref.set_stats(ws.id, mgr.workspace_stats(ws.id))
    ref.apply_layout(mgr.sidebar_layout())
    ref.set_open_file_trees(open_trees)
    ref.set_active_row(mgr.active_id)

    def shape(bar):
        def walk(item):
            data = item.data(0, Qt.ItemDataRole.UserRole) or {}
            node = [data.get("type"), data.get("id") or data.get("path"),
                    item.isExpanded()]
            row = bar.tree.itemWidget(item, 0)
            if isinstance(row, WorkspaceRow):
                node += [row.name_label.text(), row._folder, row._last_stats,
                         bool(row.property("active"))]
            return node + [[walk(item.child(i))
                            for i in range(item.childCount())]]
        top = bar.tree.invisibleRootItem()
        return [walk(top.child(i)) for i in range(top.childCount())]

    got = shape(sb)
    check("batch: rows, order, categories, stats and trees match",
          got == shape(ref), got)
    check("batch: categories and order restored",
          sb._snapshot() == ref._snapshot() and ref._ws_node_ids()[:5]
          == [ids[6], ids[3], ids[4], ids[10], ids[2]], sb._snapshot())
    check("batch: the open file trees came back with their files",
          sb.open_file_trees() == sorted(open_trees)
          and {k[0] for k in sb._file_rows} == {ids[2], ids[3], ids[9]},
          (sb.open_file_trees(), {k[0] for k in sb._file_rows}))
    check("batch: the active row is lit",
          [w for w, r in sb._ws_widgets.items() if r.property("active")]
          == [ids[7]] and mgr.active_id == ids[7])
    ref.deleteLater()
    win.close()
    pump(50)

    # every card on a hidden page has its laid-out size once adoption ends
    win, built = build(show_first=True)
    check("batch: the first, last and middle hidden pages have cards",
          sorted(built.get("hidden", [])) == ["A140", "A50", "A60", "A61"],
          built.get("hidden"))
    first = win._pages[ids[6]].cards
    check("batch: the cards on the first page were tiled",
          len(first) == 2 and first[0].geometry() != first[1].geometry(),
          [c.geometry() for c in first])
    check("batch: every hidden card was laid out when adoption ended",
          not built.get("moved", True), built.get("moved"))

    # a workspace added at runtime: its row and its layout come at once
    pump(200)
    late_dir = tmp / "late"
    late_dir.mkdir()
    rows = len(win.sidebar._ws_widgets)
    late = win.manager.create_workspace("Late", str(late_dir))
    page = win._pages.get(late.id)
    check("batch: a runtime workspace gets its row at once",
          late.id in win.sidebar._ws_widgets
          and len(win.sidebar._ws_widgets) == rows + 1
          and win.sidebar._ws_node_ids()[-1] == late.id)
    check("batch: a runtime workspace's hidden page is laid out at once",
          page is not None and not page.isVisible()
          and page.geometry() == win.stack.contentsRect(),
          (page.geometry() if page else None, win.stack.contentsRect()))
    win.close()
    pump(50)
    shutil.rmtree(tmp, ignore_errors=True)


def test_category_row_hover():
    """Hovering a category header tints it, shows its delete button and
    brightens its caret and count, and leaving undoes all of it. The tint is
    translucent: an opaque one covered the group box drawn under the
    header. A drag clears the look up front, since it swallows the Leave."""
    import re

    from PySide6.QtCore import QEvent, QPointF
    from PySide6.QtGui import QEnterEvent
    from PySide6.QtWidgets import QApplication
    from app import ui_theme
    from app.widgets.sidebar import Sidebar

    qss = ui_theme.build_qss()
    m = re.search(r'#WsCategory\[hover="true"\]\s*\{\s*background:'
                  r'\s*rgba\(([^)]*)\)', qss)
    alpha = float(m.group(1).split(",")[3]) if m else 1.0
    check("cat hover: the header's hover fill is translucent",
          alpha < 1.0, m.group(0) if m else "no rule")

    QApplication.instance() or QApplication([])
    sb = Sidebar()
    sb.setStyleSheet(qss)   # on the widget, so no other test inherits it
    sb.resize(240, 220)
    cid = sb._add_category("Work")
    row = sb._cat_widgets[cid]
    row._end_rename()
    sb.show()
    QApplication.processEvents()
    ink = lambda w: w.palette().color(w.foregroundRole()).name()  # noqa: E731
    rest = (ink(row.caret), ink(row.count_label))
    p = QPointF(5, 5)
    QApplication.sendEvent(row, QEnterEvent(p, p, row.mapToGlobal(p)))
    hovered = (ink(row.caret), ink(row.count_label))
    check("cat hover: enter flags the row and shows delete",
          row.property("hover") is True and row.delete_btn.isVisibleTo(row))
    check("cat hover: the caret turns accent and the count brightens",
          hovered == (ui_theme.Palette.ACCENT_GOLD.lower(),
                      ui_theme.Palette.TEXT_DIM.lower())
          and hovered[0] != rest[0] and hovered[1] != rest[1],
          f"{rest} -> {hovered}")
    QApplication.sendEvent(row, QEvent(QEvent.Type.Leave))
    check("cat hover: leave clears the flag, delete and colours",
          row.property("hover") is False
          and not row.delete_btn.isVisibleTo(row)
          and (ink(row.caret), ink(row.count_label)) == rest)

    import app.widgets.sidebar as sidebar_mod
    started = []
    real_drag = sidebar_mod.start_node_drag
    sidebar_mod.start_node_drag = lambda w, k, i: started.append(
        w.property("hover"))
    try:
        from PySide6.QtCore import QPoint, Qt
        from PySide6.QtTest import QTest
        QApplication.sendEvent(row, QEnterEvent(p, p, row.mapToGlobal(p)))
        left = Qt.MouseButton.LeftButton
        QTest.mousePress(row, left, pos=QPoint(5, 5))
        QTest.mouseMove(row, QPoint(5 + 3 * QApplication.startDragDistance(),
                                    5))
    finally:
        sidebar_mod.start_node_drag = real_drag
    check("cat hover: a drag clears the hover look before it starts",
          started == [False], started)
    sb.deleteLater()


def test_category_row_click_toggles():
    """A click anywhere on a category row toggles it, not only the caret. A
    click on the name text toggles after the double-click interval, and a
    double-click there renames without toggling. A drag never toggles."""
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    from app.widgets.sidebar import Sidebar

    QApplication.instance() or QApplication([])
    sb = Sidebar()
    sb.resize(240, 220)
    sb.add_row("w", "Web", "p")
    cid = sb._add_category("Work")
    row = sb._cat_widgets[cid]
    row._end_rename()
    sb.show()
    QApplication.processEvents()
    collapsed = lambda: sb._cat_node(cid)["collapsed"]  # noqa: E731
    left = Qt.MouseButton.LeftButton

    # the empty stretch between the name text and the count chip
    blank = QPoint(row.count_label.geometry().left() - 4, row.height() // 2)
    check("cat click: test point is off the name text",
          not row._on_name_text(blank))
    QTest.mouseClick(row, left, pos=blank)
    check("cat click: a click on the row body collapses it", collapsed())
    QTest.mouseClick(row, left, pos=blank)
    check("cat click: a second click expands it again", not collapsed())

    name_pt = row.name_label.geometry().topLeft() + QPoint(3, 6)
    check("cat click: test point is on the name text",
          row._on_name_text(name_pt))
    QTest.mouseClick(row, left, pos=name_pt)
    check("cat click: a name click waits for a possible double-click",
          not collapsed() and row._name_click.isActive())
    QTest.qWait(QApplication.doubleClickInterval() + 150)
    check("cat click: the name click toggles once the interval passes",
          collapsed())
    sb._on_cat_toggled(cid)  # back to expanded
    row = sb._cat_widgets[cid]

    QTest.mouseClick(row, left, pos=name_pt)
    QTest.mouseDClick(row, left, pos=name_pt)
    check("cat click: a double-click on the name renames",
          row._renaming and not row._name_click.isActive())
    QTest.qWait(QApplication.doubleClickInterval() + 150)
    check("cat click: the rename double-click never toggles", not collapsed())
    row._end_rename()

    QTest.mousePress(row, left, pos=blank)
    row._press_pos = None  # what mouseMoveEvent does when a drag starts
    QTest.mouseRelease(row, left, pos=blank)
    check("cat click: a press that became a drag does not toggle",
          not collapsed())

    # a fast pair whose first click is on the name and second is off it:
    # Qt delivers press, release, double-click, release. The release toggles
    # once; the name click's pending toggle must not fire on top of it
    from PySide6.QtCore import QEvent, QPointF
    from PySide6.QtGui import QMouseEvent

    def send(kind, pos, buttons):
        QApplication.sendEvent(row, QMouseEvent(
            kind, QPointF(pos), QPointF(row.mapToGlobal(pos)), left,
            buttons, Qt.KeyboardModifier.NoModifier))

    flips = []
    row.toggled.connect(flips.append)
    none = Qt.MouseButton.NoButton
    send(QEvent.Type.MouseButtonPress, name_pt, left)
    send(QEvent.Type.MouseButtonRelease, name_pt, none)
    send(QEvent.Type.MouseButtonDblClick, blank, left)
    send(QEvent.Type.MouseButtonRelease, blank, none)
    QTest.qWait(QApplication.doubleClickInterval() + 150)
    check("cat click: name then off-name double-click toggles exactly once",
          len(flips) == 1 and collapsed(), flips)
    sb.deleteLater()


def test_agent_inline_expansion():
    """Clicking a workspace's count badge expands its agents INLINE in the
    sidebar (folder-tree style, not a popup): each agent shows its name on the
    left with the task summary beside it and a "?" when waiting; clicking an
    agent relays (ws_id, agent_id) to reveal it; clicking the badge again
    collapses. Expanding must not select/switch the workspace."""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    from app.widgets.sidebar import Sidebar
    from app.terminal_agent import TerminalAgent, AgentStatus
    from app.process_worker import AgentKind, build_spec

    QApplication.instance() or QApplication([])
    a1 = TerminalAgent(build_spec(AgentKind.CLAUDE, "Backend", cwd=SCRATCH_CWD))
    a2 = TerminalAgent(build_spec(AgentKind.CLAUDE, "Frontend", cwd=SCRATCH_CWD))
    a1.status = AgentStatus.RUNNING
    a1.current_task = "implementing the payments webhook"
    sb = Sidebar()
    sb.resize(230, 300)
    roster = {"w1": [a1, a2]}
    sb.agents_provider = lambda ws_id: roster.get(ws_id, [])
    sb.add_row("w1", "Alpha", "p")

    asked, selected = [], []
    sb.agentsRequested.connect(asked.append)
    sb._ws_widgets["w1"].selected.connect(selected.append)
    sb._ws_widgets["w1"].count_badge.clicked.emit()      # expand
    check("inline: badge click asks for the agent list", asked == ["w1"], asked)
    check("inline: badge click did NOT select/switch the workspace",
          selected == [], selected)
    check("inline: workspace expanded", "w1" in sb._expanded_ws)
    check("inline: one inline agent row per agent (keyed by id)",
          set(sb._agent_rows) == {a1.id, a2.id}, set(sb._agent_rows))
    check("inline: agent name shown on the left",
          sb._agent_rows[a1.id].name.text() == "Backend",
          sb._agent_rows[a1.id].name.text())
    check("inline: task summary shown beside the name when present",
          sb._agent_rows[a1.id].summary.text() != ""
          and sb._agent_rows[a2.id].summary.text() == "",
          (sb._agent_rows[a1.id].summary.text(),
           sb._agent_rows[a2.id].summary.text()))

    # the row's status dot shows WORK, not liveness (mirrors the workspace
    # badge): a RUNNING-but-quiet agent is green; actively producing output
    # flips it amber; exit clears amber regardless of busy.
    check("inline: RUNNING-but-quiet agent dot is green",
          sb._agent_rows[a1.id].dot.text() == "🟢",
          sb._agent_rows[a1.id].dot.text())
    a1._busy = True
    sb._agent_rows[a1.id].refresh(a1)
    check("inline: a busy (working) agent dot is amber",
          sb._agent_rows[a1.id].dot.text() == "🟡",
          sb._agent_rows[a1.id].dot.text())
    a1.status = AgentStatus.EXITED_OK
    sb._agent_rows[a1.id].refresh(a1)
    check("inline: busy flag never overrides a non-RUNNING status",
          sb._agent_rows[a1.id].dot.text() == "⚪",
          sb._agent_rows[a1.id].dot.text())
    a1.status = AgentStatus.RUNNING
    a1._busy = False
    sb._agent_rows[a1.id].refresh(a1)

    relayed = []
    sb.agentActivated.connect(lambda w, ag: relayed.append((w, ag)))
    QTest.mouseClick(sb._agent_rows[a1.id], Qt.MouseButton.LeftButton)
    check("inline: clicking an agent relays (ws_id, agent_id)",
          relayed == [("w1", a1.id)], relayed)

    # closing an agent must update the inline list (the earlier check missed
    # removals). set_stats fires on terminal add/remove -> immediate sync.
    roster["w1"] = [a2]
    sb.set_stats("w1", {"total": 1, "active": 1, "busy": 0, "error": 0,
                        "waiting": 0, "idle": 1})
    check("inline: removing an agent drops its row immediately",
          set(sb._agent_rows) == {a2.id}, set(sb._agent_rows))
    # adding one back is reflected too (via the live timer sync)
    roster["w1"] = [a2, a1]
    sb._sync_expanded()
    check("inline: adding an agent re-shows it",
          set(sb._agent_rows) == {a1.id, a2.id}, set(sb._agent_rows))

    sb._ws_widgets["w1"].count_badge.clicked.emit()      # collapse
    check("inline: badge click again collapses the agent list",
          "w1" not in sb._expanded_ws and not sb._agent_rows,
          (sb._expanded_ws, list(sb._agent_rows)))
    sb.deleteLater()
    a1.deleteLater()
    a2.deleteLater()


def test_fsopen_helpers():
    """The shared OS-open helpers must no-op safely on a missing path (never
    raise, never launch anything)."""
    import os
    import tempfile
    import app.fsopen as fsopen
    missing = os.path.join(tempfile.gettempdir(), "aihive_no_such_file_9271.xyz")
    check("fsopen: open_path on a missing file no-ops (False)",
          fsopen.open_path(missing) is False)
    check("fsopen: open_path on empty path no-ops (False)",
          fsopen.open_path("") is False)
    fsopen.open_with(missing)          # must not raise
    fsopen.reveal_in_folder(missing)   # must not raise
    # Regression: an argv list made subprocess quote the WHOLE
    # "/select,<path>" token whenever the path had a space, Explorer ignored
    # the quoted switch and opened Documents instead of the file's folder.
    spaced = os.path.join(tempfile.gettempdir(), "AI Projects", "a b.txt")
    cmd = fsopen.explorer_select_cmdline(spaced)
    check("fsopen: reveal cmdline leaves /select, unquoted",
          cmd.startswith('explorer /select,"') and '"/select' not in cmd)
    check("fsopen: reveal cmdline quotes the full spaced path",
          cmd.endswith(f'"{os.path.normpath(spaced)}"'))


def test_open_workspace_terminal():
    """The workspace header's terminal button opens a plain Windows Terminal
    in the folder: `wt -d <folder>` when wt is installed, else a PowerShell
    console there. It never starts with CREATE_NEW_PROCESS_GROUP (that makes
    everything in it ignore Ctrl+C), leaves AI Hive's job when it may, and
    gets the agents' environment, without Claude Code's nested markers."""
    import os
    import subprocess
    import tempfile
    import types
    import app.fsopen as fsopen
    from app.widgets import main_window as mw

    folder = tempfile.mkdtemp(prefix="aihive_wt_")
    wt_which = {"wt.exe": "C:/Apps/wt.exe"}.get
    cmds = fsopen.terminal_commands(folder, wt_which)
    (argv, flags), (shell, shell_flags) = cmds
    check("terminal: Windows Terminal opens with -d on the folder, a "
          "PowerShell console after it",
          argv == ["C:/Apps/wt.exe", "-d", os.path.normpath(folder)]
          and flags == fsopen.DETACHED_PROCESS
          and shell[0].lower().endswith("powershell.exe")
          and shell_flags == fsopen.CREATE_NEW_CONSOLE, cmds)
    (argv, _), _ = fsopen.terminal_commands("C:/a;b", wt_which)
    check("terminal: a ';' in the folder is escaped for wt",
          argv[-1] == os.path.normpath("C:/a;b").replace(";", r"\;"), argv)
    cmds = fsopen.terminal_commands(folder, lambda name: None)
    check("terminal: without wt, a PowerShell console opens instead",
          len(cmds) == 1 and cmds[0][0][0].lower().endswith("powershell.exe"),
          cmds)
    cmds = fsopen.terminal_commands(
        folder, {"wt.exe": "C:/shims/wt.cmd"}.get)
    check("terminal: a wt.cmd shim is never run (cmd.exe parses its args)",
          len(cmds) == 1 and "wt" not in cmds[0][0][0].lower(), cmds)

    calls = []

    def popen(argv, **kw):
        calls.append(dict(kw, argv=argv))
        if kw["creationflags"] & fsopen.CREATE_BREAKAWAY_FROM_JOB:
            raise PermissionError("Access is denied")

    why = fsopen.open_terminal(folder, env={"X": "1"}, popen=popen,
                               which=wt_which)
    group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)
    check("terminal: breakaway first, a plain start when the job refuses",
          why == "" and len(calls) == 2
          and calls[0]["creationflags"] & fsopen.CREATE_BREAKAWAY_FROM_JOB
          and not calls[1]["creationflags"] & fsopen.CREATE_BREAKAWAY_FROM_JOB,
          (why, calls))
    check("terminal: started in the folder with the given env, no new "
          "process group and no std handles",
          all(c["cwd"] == folder and c["env"] == {"X": "1"}
              and not c["creationflags"] & group
              and "stdin" not in c for c in calls), calls)
    calls.clear()

    def wt_refused(argv, **kw):
        calls.append(argv)
        if "wt" in argv[0]:
            raise OSError("The file cannot be accessed by the system")

    why = fsopen.open_terminal(folder, popen=wt_refused, which=wt_which)
    check("terminal: a wt Windows refuses to start falls back to PowerShell",
          why == "" and "wt" in calls[0][0]
          and calls[-1][0].lower().endswith("powershell.exe"), (why, calls))
    calls.clear()
    # relative to the folder's parent, so a checkout on another drive than
    # the temp folder still has a relative path to test
    here = os.getcwd()
    os.chdir(os.path.dirname(folder))
    try:
        fsopen.open_terminal(os.path.basename(folder),
                             popen=lambda argv, **kw: calls.append(
                                 (argv, kw["cwd"])), which=wt_which)
    finally:
        os.chdir(here)
    check("terminal: a relative folder reaches wt as an absolute path",
          calls and calls[0][0][-1] == os.path.normpath(folder)
          and calls[0][1] == os.path.normpath(folder), calls)
    calls.clear()
    check("terminal: a missing folder starts nothing",
          fsopen.open_terminal(os.path.join(folder, "gone"), popen=popen)
          and not calls)

    # MainWindow's handler: the agents' env, Ctrl+C re-enabled first
    seen, order = [], []
    ws = types.SimpleNamespace(project_path=folder)
    fake = types.SimpleNamespace(manager=types.SimpleNamespace(
        workspace=lambda ws_id: ws if ws_id == "w1" else None))
    orig_open, orig_ctrl = mw.fsopen.open_terminal, mw.enable_ctrl_c_for_children
    os.environ["CLAUDECODE"] = "1"
    try:
        mw.fsopen.open_terminal = lambda path, env=None: (
            order.append("open"), seen.append((path, env)), "")[-1]
        mw.enable_ctrl_c_for_children = lambda: order.append("ctrl")
        mw.MainWindow._open_workspace_terminal(fake, "w1")
        mw.MainWindow._open_workspace_terminal(fake, "nope")
    finally:
        mw.fsopen.open_terminal = orig_open
        mw.enable_ctrl_c_for_children = orig_ctrl
        os.environ.pop("CLAUDECODE", None)
    check("terminal: MainWindow opens it in the workspace folder, with "
          "Ctrl+C re-enabled first and no CLAUDECODE in its env",
          order == ["ctrl", "open"] and len(seen) == 1
          and seen[0][0] == folder and "CLAUDECODE" not in seen[0][1],
          (order, [p for p, _ in seen]))


def test_filetypes_icons():
    """File-type icons (the sidebar tree and the Agent/File Map) map by
    extension, case-blind; the folder icon is distinct; an unknown or
    missing extension falls back to the generic document icon."""
    from app import filetypes as ft
    check("filetypes: image extensions share one icon",
          ft.file_icon("a.PNG") == ft.file_icon("b.jpg") != ft.DEFAULT_ICON)
    check("filetypes: code extensions share the code icon",
          ft.file_icon("a.js") == ft.file_icon("b.rs") != ft.DEFAULT_ICON)
    check("filetypes: python has its own icon (not generic code)",
          ft.file_icon("m.py") not in (ft.DEFAULT_ICON, ft.file_icon("x.js")))
    check("filetypes: config, doc, image and style icons are four kinds",
          len({ft.file_icon("c.json"), ft.file_icon("d.md"),
               ft.file_icon("i.png"), ft.file_icon("s.css")}) == 4)
    check("filetypes: unknown / no extension -> generic icon",
          ft.file_icon("weird.zzz") == ft.DEFAULT_ICON
          and ft.file_icon("Makefile") == ft.DEFAULT_ICON)
    check("filetypes: folder icon is distinct from any file icon",
          ft.FOLDER_ICON not in ft.FILE_ICONS.values()
          and ft.FOLDER_ICON != ft.DEFAULT_ICON)


def test_sidebar_file_tree():
    """The sidebar's inline file explorer: the ▸ toggle expands a lazily-built
    file/folder tree under the workspace row; clicking a folder expands it;
    clicking a file emits fileActivated; reveal_file scrolls to + highlights a
    file (and no-ops when the tree is closed); the open/closed set round-trips
    for persistence. All of it is transient except the open/closed set."""
    import os
    import tempfile
    from PySide6.QtWidgets import QApplication
    from app.widgets.sidebar import Sidebar
    QApplication.instance() or QApplication([])

    root = tempfile.mkdtemp(prefix="aihive_tree_")
    os.makedirs(os.path.join(root, "pkg", "sub"), exist_ok=True)
    open(os.path.join(root, "readme.md"), "w").close()
    open(os.path.join(root, "pkg", "mod.py"), "w").close()
    deep = os.path.join(root, "pkg", "sub", "deep.py")
    open(deep, "w").close()

    sb = Sidebar()
    sb.resize(230, 400)
    sb.files_root_provider = lambda ws_id: root if ws_id == "w1" else ""
    sb.add_row("w1", "Alpha", "p")

    def tree_rows():
        return [r for r in sb._file_rows.values()]

    check("tree: closed by default (no file rows)", not tree_rows())
    toggled = []
    sb.filesToggled.connect(lambda: toggled.append(1))
    sb._ws_widgets["w1"].tree_btn.clicked.emit()      # open
    check("tree: toggle opens the file tree", "w1" in sb._expanded_files)
    check("tree: open emits filesToggled (persist trigger)", toggled == [1])
    check("tree: top-level entries are listed (dirs + files)",
          any(r.is_dir and r._full == "pkg" for r in sb._file_rows.values())
          and any(not r.is_dir and r._full == "readme.md"
                  for r in sb._file_rows.values()))
    check("tree: nested dir NOT populated until expanded",
          not any(r._full == "mod.py" for r in sb._file_rows.values()))

    # expand the "pkg" directory
    sb._on_dir_toggled("w1", "pkg")
    check("tree: expanding a dir lists its children",
          any(r._full == "mod.py" for r in sb._file_rows.values()))
    check("tree: grandchild still hidden (lazy)",
          not any(r._full == "deep.py" for r in sb._file_rows.values()))

    # clicking a file row emits fileActivated(ws_id, abspath)
    fired = []
    sb.fileActivated.connect(lambda w, p: fired.append((w, p)))
    modrow = next(r for r in sb._file_rows.values() if r._full == "mod.py")
    from PySide6.QtTest import QTest
    from PySide6.QtCore import Qt as _Qt
    QTest.mouseClick(modrow, _Qt.MouseButton.LeftButton)
    check("tree: clicking a file emits fileActivated(ws_id, abspath)",
          fired == [("w1", os.path.abspath(os.path.join(root, "pkg", "mod.py")))],
          fired)

    # reveal_file expands ancestors + highlights, even a deep file
    sb.reveal_file("w1", deep)
    drow = next((r for r in sb._file_rows.values() if r._full == "deep.py"), None)
    check("tree: reveal_file expands ancestors to show the file", drow is not None)
    check("tree: revealed row is highlighted",
          drow is not None and bool(drow.property("revealed")))

    # persistence round-trip
    check("tree: open_file_trees reports the open set",
          sb.open_file_trees() == ["w1"])
    sb.set_open_file_trees([])
    check("tree: set_open_file_trees([]) closes it",
          "w1" not in sb._expanded_files and not sb._file_rows)
    sb.set_open_file_trees(["w1", "ghost"])   # unknown id dropped
    check("tree: set_open_file_trees restores known ids, drops unknown",
          sb._expanded_files == {"w1"})

    # closing drops the per-directory expansion (transient)
    sb._ws_widgets["w1"].tree_btn.clicked.emit()      # close
    check("tree: closing clears expansion + rows",
          "w1" not in sb._expanded_files
          and not sb._expanded_dirs.get("w1")
          and not sb._file_rows)
    check("tree: reveal_file no-ops when the tree is closed (no raise)",
          sb.reveal_file("w1", deep) is None)
    sb.deleteLater()


def test_sidebar_search():
    """The header search: the magnifier reveals an overlay field over the
    title+count; typing highlights matching workspaces, agents, and agent
    summaries (auto-expanding a workspace to reveal a matching agent); Esc /
    toggling closes it and restores the pre-search expansion. All transient."""
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QKeyEvent
    from PySide6.QtWidgets import QApplication
    from app.widgets.sidebar import Sidebar
    from app.terminal_agent import TerminalAgent, AgentStatus
    from app.process_worker import AgentKind, build_spec
    QApplication.instance() or QApplication([])
    a1 = TerminalAgent(build_spec(AgentKind.CLAUDE, "Backend", cwd=SCRATCH_CWD))
    a1.status = AgentStatus.RUNNING
    a1.current_task = "implement the payments webhook"
    a2 = TerminalAgent(build_spec(AgentKind.CLAUDE, "Frontend", cwd=SCRATCH_CWD))
    sb = Sidebar()
    sb.resize(230, 400)
    sb.agents_provider = lambda w: {"w1": [a1, a2]}.get(w, [])
    sb.add_row("w1", "Alpha Project", "p")
    sb.add_row("w2", "Beta", "p")

    check("search: hidden until toggled",
          sb.search_edit.isHidden() and not sb._search_active)
    sb._toggle_search()
    check("search: toggle opens the field + hides the title/count",
          sb._search_active and not sb.search_edit.isHidden()
          and sb.title.isHidden() and sb.count_label.isHidden())

    sb.search_edit.setText("alpha")
    check("search: workspace NAME match highlights that workspace",
          sb._search_ws_hits == {"w1"}
          and bool(sb._ws_widgets["w1"].property("search_hit"))
          and not bool(sb._ws_widgets["w2"].property("search_hit")))

    sb.search_edit.setText("webhook")   # matches a1's summary only
    check("search: agent SUMMARY match highlights the agent + expands its ws",
          sb._search_agent_hits == {a1.id} and "w1" in sb._expanded_ws
          and bool(sb._agent_rows[a1.id].property("search_hit"))
          and not bool(sb._agent_rows[a2.id].property("search_hit")))
    check("search: the matching agent's workspace is highlighted too",
          bool(sb._ws_widgets["w1"].property("search_hit")))

    sb.search_edit.setText("Frontend")  # matches a2 by name
    check("search: agent NAME match highlights the right agent",
          sb._search_agent_hits == {a2.id})

    sb.search_edit.setText("zzz-no-match")
    check("search: no match clears all highlights",
          sb._search_ws_hits == set() and sb._search_agent_hits == set())

    esc = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape,
                    Qt.KeyboardModifier.NoModifier)
    sb.eventFilter(sb.search_edit, esc)
    check("search: Esc closes the field + restores the header",
          not sb._search_active and sb.search_edit.isHidden()
          and not sb.title.isHidden() and sb._expanded_ws == set())

    # a pre-search expansion is preserved across a whole search session
    sb._expanded_ws = {"w1"}
    sb._toggle_search()
    sb.search_edit.setText("beta")       # matches w2 by name, no agent match
    check("search: does not collapse a pre-expanded workspace",
          "w1" in sb._expanded_ws)
    sb._toggle_search()                  # close
    check("search: closing restores exactly the pre-search expansion",
          sb._expanded_ws == {"w1"})
    sb.deleteLater()


def test_sidebar_header_fit():
    """The header's buttons: one square size, centred on the title's line,
    painted icons (the emoji drew at their own sizes and baselines, so the
    row looked off centre). On a wide rail the gaps grow; on the narrowest
    the count gives way before the WORKSPACES title clips. The sync button
    is the cloud, its arrows turning while a sync runs."""
    from PySide6.QtWidgets import QApplication
    from app import ui_theme
    from app.widgets.header_icons import CloudSyncButton
    from app.widgets.sidebar import SIDEBAR_WIDTH, Sidebar
    QApplication.instance() or QApplication([])

    sb = Sidebar()
    # the theme's title font and letter spacing, on this widget only
    sb.setStyleSheet(ui_theme.build_qss())
    sb.setMaximumWidth(10_000)
    sb.add_row("w1", "Alpha", "p")
    sb.show()
    btns = sb._header_buttons
    shapes = {}
    for width in (190, SIDEBAR_WIDTH, 300, 430):
        sb.resize(width, 400)
        pump(30)
        title = sb.title.geometry()
        mid = title.center().y()
        gaps = [b.geometry().left() - a.geometry().right()
                for a, b in zip(btns, btns[1:])]
        shapes[width] = (
            {(b.width(), b.height()) for b in btns},
            all(abs(b.geometry().center().y() - mid) <= 1 for b in btns),
            title.width() >= sb.title.sizeHint().width(),
            sb.count_label.isVisible(), gaps,
            btns[-1].geometry().right() < sb.header.width())
    narrow, wide = shapes[190], shapes[430]
    check("sidebar header: every button is one square size, centred on the "
          "title's line, at every width",
          all(len(s[0]) == 1 and next(iter(s[0]))[0] == next(iter(s[0]))[1]
              and s[1] and s[5] for s in shapes.values()), shapes)
    check("sidebar header: the WORKSPACES title is never clipped",
          all(s[2] for s in shapes.values()), shapes)
    check("sidebar header: a wide rail spends its room on bigger buttons "
          "and gaps and shows the count; the narrowest drops the count",
          wide[3] and not narrow[3] and min(wide[4]) > max(narrow[4])
          and next(iter(wide[0]))[0] >= next(iter(narrow[0]))[0], shapes)
    # the count going from 9 to 10 is wider: the header refits then, not
    # only on the next resize
    for i in range(2, 10):
        sb.add_row(f"w{i}", f"W{i}", "p")
    stale = []
    for width in range(190, 260, 2):
        sb.remove_row("w10")
        sb.resize(width, 400)
        pump(5)
        sb.add_row("w10", "W10", "p")
        after = sb._header_fit
        sb._header_fit = None
        sb._fit_header()
        if sb._header_fit != after:
            stale.append((width, after, sb._header_fit))
    check("sidebar header: a wider workspace count refits the header at "
          "once", not stale and sb.count_label.text() == "10", stale)
    sb.resize(430, 400)
    pump(30)
    sb._toggle_search()
    hidden_in_search = sb.count_label.isHidden()
    sb._close_search()
    check("sidebar header: search hides the count, and closing it shows "
          "it again on a wide rail",
          hidden_in_search and sb.count_label.isVisible())
    check("sidebar header: the buttons paint their icons, no emoji text",
          isinstance(sb.sync_btn, CloudSyncButton)
          and not any(b.text() for b in btns))
    # a wide rail uses the 38px header's height: 32px buttons with 20px
    # line icons, centred top to bottom; a narrow rail shrinks the icons
    # with the buttons instead of filling them edge to edge
    hh = sb.header.height()
    tall = [(b.height(), b.geometry().top(), hh - b.geometry().bottom() - 1)
            for b in btns]
    wide_px = (sb.search_btn.icon_px(), sb.add_cat_btn.icon_px(),
               sb.sync_btn.icon_px())
    sb.resize(190, 400)
    pump(30)
    narrow_px = (sb.search_btn.width(), sb.search_btn.icon_px(),
                 sb.sync_btn.icon_px())
    sb.resize(430, 400)
    pump(30)
    check("sidebar header: big buttons and icons on a wide rail, centred "
          "vertically, smaller icons in a narrow rail's smaller buttons",
          all(h == 32 and abs(top - below) <= 1 for h, top, below in tall)
          and wide_px == (20, 20, 26)
          and narrow_px[1] <= narrow_px[0] - 8
          and narrow_px[2] <= narrow_px[0] - 4,
          (hh, tall, wide_px, narrow_px))
    check("sidebar header: add category is the stacked folders icon",
          sb.add_cat_btn._icon_name == "folders")
    sb.set_sync_busy(True)
    turning = sb.sync_btn.spinning() and not sb.sync_btn.isEnabled()
    sb.set_sync_busy(False)
    check("sidebar header: the cloud's arrows turn while a sync runs, and "
          "stop after", turning and not sb.sync_btn.spinning()
          and sb.sync_btn.isEnabled()
          and "connected" in sb.sync_btn.toolTip())
    sb.deleteLater()


def test_workspace_switch_keeps_selected_agent():
    """Opening a workspace (a click on its row, Ctrl+Shift+Tab, the event log)
    puts keyboard focus in the agent the user was last on there, in its
    top-left one the first time or once that agent is closed, or in the
    maximized one while a card is soloed, so typing needs no second click. Revealing an agent (the map, the dropdown) switches to its
    workspace and focuses its card. A double-click still renames: the rename
    box keeps focus."""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    from app.session_store import SessionStore
    from app.process_worker import AgentKind, build_spec
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-wsfocus-"))
    store = SessionStore(path=tmp / "session.json")
    win = create_main_window(store)
    win.show()
    pump(150)
    mgr = win.manager
    ws1 = mgr.create_workspace("One", str(tmp))  # the default one has an agent
    ws2 = mgr.create_workspace("Two", str(tmp))
    spec = lambda name: build_spec(AgentKind.CMD, name,  # noqa: E731
                                   cwd=SCRATCH_CWD, pty=True)
    a1 = mgr.add_terminal(ws1.id, spec("One"), autostart=False)
    first = mgr.add_terminal(ws2.id, spec("First"), autostart=False)
    second = mgr.add_terminal(ws2.id, spec("Second"), autostart=False)
    pump(120)
    page2 = win._pages[ws2.id]

    def in_card(ws, agent):
        card = win._pages[ws.id].card_for(agent.id)
        focus = win.focusWidget()
        return (card is not None and focus is not None
                and (focus is card or card.isAncestorOf(focus)))

    def click_row(ws_id):
        row = win.sidebar._ws_widgets[ws_id]
        QTest.mouseClick(row, Qt.MouseButton.LeftButton,
                         pos=row.name_label.geometry().center())
        pump(60)

    mgr.set_active(ws1.id)
    win._reveal_agent(ws1.id, a1.id)
    pump(60)
    check("ws focus: precondition focus sits in ws1's agent", in_card(ws1, a1))

    click_row(ws2.id)
    check("ws focus: the click switched workspaces", mgr.active_id == ws2.id)
    check("ws focus: focus landed in the top-left agent", in_card(ws2, first),
          win.focusWidget())

    click_row(ws1.id)
    check("ws focus: clicking back focuses ws1's agent", in_card(ws1, a1))

    # the map and the dropdown reveal an agent in another workspace
    win._reveal_agent(ws2.id, second.id)
    pump(60)
    check("ws focus: revealing an agent elsewhere switches to its workspace "
          "and focuses its card",
          mgr.active_id == ws2.id and in_card(ws2, second), win.focusWidget())
    win._reveal_agent(ws1.id, a1.id)
    pump(60)

    # coming back returns to the agent the user was on, not the top-left one
    click_row(ws2.id)
    check("ws focus: clicking back returns to the agent last used there",
          in_card(ws2, second), win.focusWidget())
    # no reveal: the user's own click into a terminal is what is remembered
    page2.card_for(first.id).terminal.setFocus()
    pump(30)
    page2.card_for(second.id).terminal.setFocus()
    pump(30)
    ids = [w.id for w in mgr.workspaces]
    for _ in ids:
        win._cycle_workspace()
        pump(30)
    check("ws focus: Ctrl+Shift+Tab all the way round returns to it too",
          mgr.active_id == ws2.id and in_card(ws2, second), win.focusWidget())
    click_row(ws1.id)
    win._reveal_workspace(ws2.id)
    pump(60)
    check("ws focus: opening it from the event log returns to it too",
          in_card(ws2, second), win.focusWidget())
    click_row(ws1.id)

    # only the clicked row's own rename box keeps focus, not any sidebar edit
    search = win.sidebar.search_edit
    search.show()
    search.setFocus()
    pump(30)
    click_row(ws2.id)
    check("ws focus: a click leaves the sidebar search for the agent",
          in_card(ws2, second), win.focusWidget())
    search.hide()

    win._reveal_agent(ws2.id, first.id)
    click_row(ws1.id)
    page2.toggle_solo(page2.card_for(second.id))
    click_row(ws2.id)
    check("ws focus: a soloed workspace focuses its maximized agent",
          in_card(ws2, second), win.focusWidget())
    page2.toggle_solo(page2.card_for(second.id))

    row = win.sidebar._ws_widgets[ws2.id]
    name_pt = row.name_label.geometry().center()
    QTest.mouseClick(row, Qt.MouseButton.LeftButton, pos=name_pt)
    QTest.mouseDClick(row, Qt.MouseButton.LeftButton, pos=name_pt)
    pump(60)
    check("ws focus: a double-click still opens the inline rename",
          row._renaming)
    check("ws focus: the rename box keeps focus",
          win.focusWidget() is row.rename_edit, win.focusWidget())
    row._end_rename()

    # the agent last used there is closed while another workspace is open
    win._reveal_agent(ws2.id, second.id)
    click_row(ws1.id)
    mgr.remove_terminal(ws2.id, second.id)
    pump(60)
    click_row(ws2.id)
    check("ws focus: with that agent closed, the top-left one gets focus",
          in_card(ws2, first), win.focusWidget())
    win.close()


def test_new_agent_count():
    """The New Agent dialog's [-] n [+] stepper opens n agents at once: it
    starts at 1 with minus disabled, caps at the workspace's free slots, is
    pinned to 1 while a past conversation is being resumed (two agents on one
    transcript destroy it), and Enter still means OK, not a step. The window
    opens every requested agent and reveals the first: its workspace becomes
    active and keyboard focus lands in its terminal, so the user can type
    without another click."""
    from PySide6.QtWidgets import QApplication, QDialog
    from app.session_store import SessionStore
    from app.process_worker import AgentKind, build_spec
    from app.widgets.main_window import AddTerminalDialog
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)

    dlg = AddTerminalDialog("Agent 4", cwd=str(SCRATCH_CWD), max_count=3)
    check("count: defaults to 1", dlg.count() == 1
          and dlg.count_value.text() == "1")
    check("count: minus is disabled at 1", not dlg.count_minus.isEnabled())
    check("count: plus is enabled at 1", dlg.count_plus.isEnabled())
    check("count: minus never goes below 1", (dlg._set_count(0),
                                              dlg.count())[1] == 1)
    dlg.count_plus.click()
    dlg.count_plus.click()
    check("count: plus steps the value", dlg.count() == 3
          and dlg.count_value.text() == "3")
    check("count: minus is enabled above 1", dlg.count_minus.isEnabled())
    check("count: plus is disabled at the free-slot cap",
          not dlg.count_plus.isEnabled())
    dlg.count_plus.click()
    check("count: plus can't pass the cap", dlg.count() == 3)
    check("count: stepper buttons are not autoDefault (Enter = OK)",
          not dlg.count_minus.autoDefault() and not dlg.count_plus.autoDefault())

    from unittest.mock import patch
    from app import providers
    with patch.object(providers, "resolve_program", return_value="first") as find:
        specs = dlg.result_specs(cwd=str(SCRATCH_CWD))
        check("count: three agents share one provider lookup",
              find.call_count == 1 and all(s.program == "first" for s in specs))
        find.return_value = "updated"
        again = dlg.result_specs(cwd=str(SCRATCH_CWD))
        check("count: the next add picks up an updated CLI",
              find.call_count == 2 and all(s.program == "updated" for s in again))
    check("count: one spec per agent", len(specs) == 3, len(specs))
    check("count: names count on from the default",
          [s.name for s in specs] == ["Agent 4", "Agent 5", "Agent 6"],
          [s.name for s in specs])
    check("count: specs are distinct objects of the chosen kind",
          len({id(s) for s in specs}) == 3
          and all(s.kind == specs[0].kind for s in specs))
    dlg.name_edit.setText("Reviewer")
    check("count: a custom name gets numbered copies",
          [s.name for s in dlg.result_specs(cwd=str(SCRATCH_CWD))]
          == ["Reviewer", "Reviewer 2", "Reviewer 3"])
    dlg.count_minus.click()
    check("count: minus steps down", dlg.count() == 2)

    # resuming a past conversation pins the count to 1
    resume_list_loaded(dlg)     # or the read lands on the rows below
    dlg.resume_combo.clear()
    dlg.resume_combo.addItem("New conversation", "")
    dlg.resume_combo.addItem("old chat", "11111111-1111-1111-1111-111111111111")
    dlg.resume_combo.show()
    dlg.resume_combo.setCurrentIndex(1)
    check("count: a resumed conversation pins the count to 1",
          dlg.count() == 1 and not dlg.count_plus.isEnabled())
    check("count: resume yields a single spec",
          len(dlg.result_specs(cwd=str(SCRATCH_CWD))) == 1)
    dlg.resume_combo.setCurrentIndex(0)
    check("count: back to a new conversation re-enables plus",
          dlg.count_plus.isEnabled())
    dlg.deleteLater()

    full = AddTerminalDialog("Agent 1", cwd=str(SCRATCH_CWD), max_count=0)
    check("count: a full workspace still shows 1 with both buttons off",
          full.count() == 1 and not full.count_plus.isEnabled()
          and not full.count_minus.isEnabled())
    full.deleteLater()

    # the window opens every requested agent, revealing the first
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-count-"))
    store = SessionStore(path=tmp / "session.json")
    win = create_main_window(store)
    win.show()
    pump(150)
    home = win.manager.workspaces[0]
    ws = win.manager.create_workspace("Two", str(tmp))
    win.manager.set_active(home.id)
    pump(60)
    before = len(ws.agents)

    def accept_three(self):
        self.count_plus.click()
        self.count_plus.click()
        return QDialog.DialogCode.Accepted

    orig_exec = AddTerminalDialog.exec
    orig_result_spec = AddTerminalDialog.result_spec
    AddTerminalDialog.exec = accept_three
    AddTerminalDialog.result_spec = lambda self, cwd="", **kw: build_spec(
        AgentKind.CMD, "Shell 1", cwd=cwd, pty=True)
    try:
        win._on_add_terminal_clicked(ws.id)
    finally:
        AddTerminalDialog.exec = orig_exec
        AddTerminalDialog.result_spec = orig_result_spec
    pump(200)
    new = ws.agents[before:]
    check("count: the window opened 3 agents", len(new) == 3, len(new))
    check("count: the opened agents are numbered",
          [a.spec.name for a in new] == ["Shell 1", "Shell 2", "Shell 3"],
          [a.spec.name for a in new])
    first_card = win._pages[ws.id].card_for(new[0].id) if new else None
    check("count: the new agents' workspace becomes active",
          win.manager.active_id == ws.id)
    check("count: the first new agent is focused, keyboard in its terminal",
          first_card is not None and win._focused_card is first_card
          and first_card.terminal is not None
          and first_card.terminal.hasFocus())
    win.close()
    shutil.rmtree(tmp, ignore_errors=True)


def test_agent_file_map():
    """The Agent/File Map: (1) the transcript parser attributes edited vs
    read files and detects Task sub-agents while skipping malformed lines;
    (2) the window builds its tree model (file hierarchy, agent hubs, owner
    connectors), paints headlessly, and its line filters, drag, zoom and
    hit tests work; (3) the workspace header button opens it. A file named
    like a folder once threw in the tree builder and froze the view."""
    import json as _json

    from app import file_activity, transcripts
    from app.terminal_agent import AgentStatus
    from app.widgets.agent_file_map import AgentFileMapWindow
    from app.workspace_manager import Workspace

    def line(name, **inp):
        return _json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": name, "input": inp}]}})

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-map-"))
    conv_a = tmp / "a.jsonl"
    conv_b = tmp / "b.jsonl"
    shared_fp = str(tmp / "shared.py")
    only_a_fp = str(tmp / "only_a.py")
    only_b_fp = str(tmp / "only_b.py")
    conv_a.write_text("\n".join([
        line("Edit", file_path=shared_fp),
        line("Read", file_path=only_a_fp),
        line("Read", file_path=only_a_fp),           # repeat -> deduped
        line("Agent", subagent_type="Explore", description="scan the code"),
        "{ this is not valid json",                  # malformed -> skipped
    ]) + "\n", encoding="utf-8")
    conv_b.write_text("\n".join([
        line("Write", file_path=shared_fp),          # shared, edited by B too
        line("Edit", file_path=only_b_fp),
    ]) + "\n", encoding="utf-8")

    # -- 1. parser --------------------------------------------------------
    act = file_activity.parse_transcript(str(conv_a))
    check("map: parser skips malformed line without crashing", act is not None)
    check("map: edited file detected", any(
        f.edited and f.basename == "shared.py" for f in act.files.values()))
    check("map: read-only file detected", len(act.read_only_files()) == 1
          and act.read_only_files()[0].basename == "only_a.py")
    check("map: repeated read deduped to one entry",
          [f.basename for f in act.files.values()].count("only_a.py") == 1)
    check("map: Task/Agent sub-agent captured",
          len(act.subagents) == 1 and act.subagents[0].subagent_type == "Explore")
    check("map: missing transcript -> empty activity (no raise)",
          file_activity.parse_transcript(str(tmp / "nope.jsonl")).files == {})

    # stub agents whose transcript_path maps to the fixtures above
    class _Spec:
        def __init__(self, name, sid):
            self.name = name; self.role = ""; self.provider = "claude"
            self.cwd = str(tmp); self.session_id = sid

    class _Agent:
        def __init__(self, name, sid):
            self.spec = _Spec(name, sid); self.status = AgentStatus.RUNNING
        def is_busy(self): return False
        def is_running(self): return True

    real_tp = transcripts.transcript_path
    transcripts.transcript_path = lambda cwd, sid: (
        str(conv_a) if sid == "aaa" else str(conv_b))
    try:
        act_agent = file_activity.activity_for_agent(_Agent("Agent 1", "aaa"))
        check("map: activity_for_agent parses a Claude agent's transcript",
              act_agent is not None and len(act_agent.files) == 2)

        from PySide6.QtWidgets import QApplication
        QApplication.instance() or QApplication([])
        ws = Workspace(id="mapws", name="Map WS", project_path=str(tmp),
                       agents=[_Agent("Agent 1", "aaa"), _Agent("Agent 2", "bbb")])

        # -- 2. window model + paint (Tree is the only view) ------------
        from PySide6.QtCore import QPointF
        from PySide6.QtGui import QColor
        from app.fsopen import open_with as _open_with
        from app.widgets import agent_file_map as afm
        from app.widgets.agent_file_map import _opaque_tint
        win = AgentFileMapWindow()
        win.set_workspace(ws)
        canvas = win.canvas
        check("map: two agent hubs in the model", len(canvas._agents) == 2)
        a1 = next(a for a in canvas._agents if a.name == "Agent 1")
        check("map: Agent 1 shows its sub-agent satellite", len(a1.subs) == 1)
        # tree view builds a folder+file hierarchy from the union of touched files
        rows = canvas._tree_rows
        check("map: tree builds a folder+file hierarchy",
              any(r.is_dir for r in rows) and any(not r.is_dir for r in rows))
        shared_row = next((r for r in rows if not r.is_dir and r.file
                           and r.file.basename == "shared.py"), None)
        check("map: a shared file is one row with an owner per agent",
              shared_row is not None and len(shared_row.file.owners) == 2)
        check("map: only_a.py appears as its own row",
              any((not r.is_dir) and r.file and r.file.basename == "only_a.py"
                  for r in rows))
        check("map: canvas paints headlessly without error",
              not canvas.grab().isNull())

        # -- interactions (agents drag; the file tree is structural) -----
        a1v = next(a for a in canvas._agents if a.name == "Agent 1")
        # drag: an override placement survives the next model refresh
        canvas._overrides[afm._aid(a1v)] = QPointF(700, 320)
        win.refresh()
        a1v = next(a for a in win.canvas._agents if a.name == "Agent 1")
        check("map: dragged agent position persists across refresh",
              a1v.center.x() == 700 and a1v.center.y() == 320)
        check("map: hit-test finds the agent hub at its center",
              canvas._hit(a1v.center)[0] == "agent")
        shared_row = next(r for r in canvas._tree_rows if not r.is_dir
                          and r.file and r.file.basename == "shared.py")
        check("map: hit-test finds a file row",
              canvas._hit(shared_row.rect.center())[0] == "file")
        # zoom changes the scale and grows the scrollable canvas
        before = canvas.minimumSize().width()
        canvas._set_scale(2.0)
        check("map: Ctrl+wheel zoom scales the canvas",
              canvas._scale == 2.0 and canvas.minimumSize().width() > before)
        # clicking an agent relays agentActivated up with the workspace id
        relayed = []
        win.agentActivated.connect(lambda w, a: relayed.append((w, a)))
        win._on_agent_activated("agent-7")
        check("map: agent click relays (ws_id, agent_id) to the app",
              relayed == [("mapws", "agent-7")])
        # switching workspace resets manual placement
        canvas.reset_view()
        check("map: reset_view clears manual overrides", canvas._overrides == {})
        check("map: agent hub fill is opaque",
              _opaque_tint(QColor(0, 255, 0)).alpha() == 255)
        _open_with(str(tmp / "nope.py"))   # missing file -> must not raise

        # a file whose name collides with a folder name: the builder must
        # never raise (a throw in the toggle's slot froze the view)
        from app.widgets.agent_file_map import _build_tree_rows, _FileVis
        collide = [_FileVis(path=r"C:\proj\a\mod", basename="mod", edited=True),
                   _FileVis(path=r"C:\proj\a\mod\sub.py", basename="sub.py", edited=False),
                   _FileVis(path=r"C:\proj\z\other.py", basename="other.py", edited=True)]
        try:
            crows = _build_tree_rows(collide)
            crash = False
        except Exception:
            crash, crows = True, []
        check("map: tree builder survives file/folder name collision",
              not crash and len(crows) >= 3)

        # -- Write/Read line filters (header toggles) ---------------------
        check("map: edges default to both edited+read visible",
              canvas._show_edited and canvas._show_read)
        win.read_btn.setChecked(False)
        check("map: unchecking Read hides read-only edges only",
              canvas._show_read is False and canvas._show_edited is True
              and canvas._edge_visible(True) and not canvas._edge_visible(False))
        win.write_btn.setChecked(False)
        check("map: unchecking Write hides edited edges too (independent)",
              not canvas._edge_visible(True) and not canvas._edge_visible(False))
        check("map: canvas still paints with lines filtered off",
              not canvas.grab().isNull())
        win.read_btn.setChecked(True); win.write_btn.setChecked(True)
        check("map: re-checking restores both line kinds",
              canvas._edge_visible(True) and canvas._edge_visible(False))
        win.close()

        # -- tree agents are vertically centered (middle-right) -----------
        from app.widgets.agent_file_map import AgentFileMapCanvas, _AgentVis
        c2 = AgentFileMapCanvas()
        many = [_FileVis(path=os.path.join(str(tmp), "pkg", f"f{i}.py"),
                         basename=f"f{i}.py", edited=(i % 2 == 0),
                         owners=[(0, i % 2 == 0)]) for i in range(16)]
        avs2 = [_AgentVis(agent_id="x", name="A", role="", state="idle",
                          is_claude=True, truncated=False),
                _AgentVis(agent_id="y", name="B", role="", state="idle",
                          is_claude=True, truncated=False)]
        c2.set_model(avs2, many)
        ys = sorted(a.center.y() for a in c2._agents)
        tree_bottom = afm._TREE_TOP + len(c2._tree_rows) * afm._TREE_ROW
        mid_agents = (ys[0] + ys[-1]) / 2
        mid_tree = (afm._TREE_TOP + tree_bottom) / 2
        check("map: tree agents are vertically centered, not pinned top-right",
              abs(mid_agents - mid_tree) < 1.0
              and ys[0] > afm._TREE_TOP + afm._HUB_R + 10)
        step = ys[1] - ys[0]
        check("map: stacked agent bubbles do not overlap (gap > hub diameter)",
              step > 2 * afm._HUB_R)
        c2.deleteLater()

        # -- 3. header button wiring -------------------------------------
        from app.widgets.workspace_page import WorkspacePage
        page = WorkspacePage(ws)
        fired = []
        page.mapRequested.connect(fired.append)
        page.map_btn.click()
        check("map: header button emits mapRequested with the ws id",
              fired == ["mapws"])
        page.deleteLater()
    finally:
        transcripts.transcript_path = real_tp
    shutil.rmtree(tmp, ignore_errors=True)


# -------------------------------------------------- GitHub workspace clone ----

def _clone_git(*args, cwd=None):
    """git with a fixed identity and an initial branch no test expects."""
    import subprocess
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t",
         "-c", "init.defaultBranch=scratch", *args],
        cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


def _bare_repo(tmp, tag, branches, default):
    """A bare remote holding `branches` (each with its own file), whose HEAD
    points at `default`."""
    work = os.path.join(tmp, tag + "-work")
    _clone_git("init", work)
    for branch in branches:
        _clone_git("checkout", "-q", "-b", branch, cwd=work)
        Path(work, branch + ".txt").write_text(branch)
        _clone_git("add", ".", cwd=work)
        _clone_git("commit", "-q", "-m", branch, cwd=work)
    bare = os.path.join(tmp, tag + ".git")
    _clone_git("clone", "-q", "--bare", work, bare)
    _clone_git("symbolic-ref", "HEAD", "refs/heads/" + default, cwd=bare)
    return bare


def test_workspace_clone_default_branch():
    """New Workspace from a GitHub URL clones the remote's DEFAULT branch,
    whatever it is named, and fetches only that branch. It used to pass
    `--branch main`, so a repo whose default is `master` failed with "Remote
    branch main not found". git clones straight to the real path, so config
    keyed to it applies; its output decodes as UTF-8; a failed checkout
    leaves nothing behind for the retry; an empty repository clones. Local
    bare repos stand in for GitHub so this runs offline."""
    from PySide6.QtWidgets import QApplication
    from app.repo_clone import clone_default_branch

    QApplication.instance() or QApplication([])
    tmp = tempfile.mkdtemp(prefix="aihive-clone-")
    try:
        # A `master`-default repo: the reported failure.
        dest = os.path.join(tmp, "master-clone")
        err = clone_default_branch(
            _bare_repo(tmp, "master", ["master"], "master"), dest)
        check("clone: a master-default repo clones", err == "", err)
        check("clone: master repo checks out master",
              os.path.isdir(dest) and _clone_git(
                  "branch", "--show-current", cwd=dest) == "master")

        # Default `trunk` while a `main` exists too: follow the remote's HEAD,
        # not the naming convention.
        dest = os.path.join(tmp, "trunk-clone")
        err = clone_default_branch(
            _bare_repo(tmp, "trunk", ["main", "trunk"], "trunk"), dest)
        check("clone: an unusually named default branch clones", err == "", err)
        check("clone: checks out the remote default, not main",
              os.path.isdir(dest)
              and _clone_git("branch", "--show-current", cwd=dest) == "trunk"
              and os.path.isfile(os.path.join(dest, "trunk.txt")))
        remote_branches = (_clone_git("branch", "-r", "--format=%(refname)",
                                      cwd=dest).split()
                           if os.path.isdir(dest) else [])
        check("clone: fetches only the default branch",
              "refs/remotes/origin/trunk" in remote_branches
              and "refs/remotes/origin/main" not in remote_branches,
              remote_branches)

        # A plain `main` repo keeps working.
        dest = os.path.join(tmp, "main-clone")
        err = clone_default_branch(
            _bare_repo(tmp, "main", ["main"], "main"), dest)
        check("clone: a main-default repo still clones",
              err == "" and _clone_git("branch", "--show-current",
                                       cwd=dest) == "main", err)

        # A failure reports git's text and leaves no folder behind.
        dest = os.path.join(tmp, "missing-clone")
        err = clone_default_branch(os.path.join(tmp, "no-such.git"), dest)
        check("clone: a bad remote returns git's error", bool(err), err)
        check("clone: a failed clone leaves no folder", not os.path.exists(dest))

        from app import repo_clone
        real_run = repo_clone.subprocess.run

        # git clones straight to the real path: config keyed to it applies
        fwork = os.path.join(tmp, "filter-work")
        _clone_git("init", "-q", fwork)
        Path(fwork, ".gitattributes").write_text("*.txt filter=mark\n")
        Path(fwork, "a.txt").write_text("hello\n")
        _clone_git("add", ".", cwd=fwork)
        _clone_git("commit", "-q", "-m", "filtered", cwd=fwork)
        fbare = os.path.join(tmp, "filter.git")
        _clone_git("clone", "-q", "--bare", fwork, fbare)
        dest = os.path.join(tmp, "filtered-clone")
        inc, glob = Path(tmp, "inc.cfg"), Path(tmp, "global.cfg")
        inc.write_text('[filter "mark"]\n\tsmudge = git hash-object --stdin\n')
        fwd = os.path.realpath(dest).replace("\\", "/")
        glob.write_text(f'[includeIf "gitdir/i:{fwd}/"]\n'
                        f'\tpath = {str(inc).replace(chr(92), "/")}\n')
        old_global = os.environ.get("GIT_CONFIG_GLOBAL")
        os.environ["GIT_CONFIG_GLOBAL"] = str(glob)
        try:
            err = clone_default_branch(fbare, dest)
        finally:
            if old_global is None:
                os.environ.pop("GIT_CONFIG_GLOBAL", None)
            else:
                os.environ["GIT_CONFIG_GLOBAL"] = old_global
        text = Path(dest, "a.txt").read_text().strip() if not err else err
        check("clone: an includeIf rule for the destination's gitdir applies "
              "to the checked-out files (its smudge filter ran)",
              err == "" and len(text) == 40
              and all(c in "0123456789abcdef" for c in text), text)

        # git's output is UTF-8: decoded with the locale code page, a
        # non-ASCII remote path could raise past the clone's error handling
        # and leave its progress dialog open
        kwargs = []

        def recording(args, **kw):
            kwargs.append((args[:3], kw.get("encoding"), kw.get("errors")))
            return real_run(args, **kw)

        dest = os.path.join(tmp, "decoded")
        repo_clone.subprocess.run = recording
        try:
            err = clone_default_branch(os.path.join(tmp, "no-such.git"), dest)
        finally:
            repo_clone.subprocess.run = real_run
        check("clone: every git call decodes its output as UTF-8, never "
              "raising on a byte the code page lacks",
              len(kwargs) >= 1
              and all(enc == "utf-8" and errs == "replace"
                      for _a, enc, errs in kwargs), kwargs)

        # "Clone succeeded, but checkout failed" leaves git's partial clone:
        # it is removed, so a retry with the same name works
        dest = os.path.join(tmp, "checkout-fails")
        bad = Path(tmp, "bad.cfg")
        # the remote gets another name (clone.defaultRemoteName): still
        # git's own partial clone
        bad.write_text('[filter "mark"]\n\tsmudge = false\n\trequired = true\n'
                       '[clone]\n\tdefaultRemoteName = upstream\n')
        os.environ["GIT_CONFIG_GLOBAL"] = str(bad)
        try:
            err = clone_default_branch(fbare, dest)
        finally:
            if old_global is None:
                os.environ.pop("GIT_CONFIG_GLOBAL", None)
            else:
                os.environ["GIT_CONFIG_GLOBAL"] = old_global
        check("clone: a failed checkout leaves no partial clone behind",
              bool(err) and not os.path.lexists(dest), err)
        inc.write_text('[filter "mark"]\n\tsmudge = cat\n')
        os.environ["GIT_CONFIG_GLOBAL"] = str(inc)
        try:
            again = clone_default_branch(fbare, dest)
        finally:
            if old_global is None:
                os.environ.pop("GIT_CONFIG_GLOBAL", None)
            else:
                os.environ["GIT_CONFIG_GLOBAL"] = old_global
        check("clone: the retry after a failed checkout clones",
              again == "" and Path(dest, "a.txt").is_file(), again)

        empty = os.path.join(tmp, "empty.git")
        _clone_git("init", "-q", "--bare", empty)
        dest = os.path.join(tmp, "empty-clone")
        err = clone_default_branch(empty, dest)
        check("clone: an empty repository still clones",
              err == "" and os.path.isdir(os.path.join(dest, ".git")), err)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_workspace_clone_destination_safety():
    """A clone never deletes or takes over a folder it did not make. It
    makes the destination itself (exclusively) and removes only that on a
    failure: a destination that appeared after the dialog's check is
    reported and git never runs, a file or a repository another process put
    in the folder before git started is kept, and a folder swapped in at the
    destination is left alone. Each error says where and what was kept. A
    failed clone once deleted a destination another process had made."""
    from PySide6.QtWidgets import QApplication
    from app import repo_clone
    from app.repo_clone import clone_default_branch

    QApplication.instance() or QApplication([])
    tmp = tempfile.mkdtemp(prefix="aihive-clone-safe-")
    try:
        real_run = repo_clone.subprocess.run
        ran = []

        def counting(args, **kw):
            ran.append(args)
            return real_run(args, **kw)

        dest = os.path.join(tmp, "appeared")
        os.makedirs(dest)
        Path(dest, "theirs.txt").write_text("theirs")
        good = _bare_repo(tmp, "race", ["main"], "main")
        repo_clone.subprocess.run = counting
        try:
            err = clone_default_branch(good, dest)
        finally:
            repo_clone.subprocess.run = real_run
        check("clone: a destination that appeared after the dialog's check "
              "is reported, left as it was, and git never runs",
              "appeared" in err and os.listdir(dest) == ["theirs.txt"]
              and ran == [], (err, ran))

        def writing(dest):
            def run(args, **kw):
                Path(dest, "theirs.txt").write_text("theirs")
                return real_run(args, **kw)
            return run

        dest = os.path.join(tmp, "written-into")
        repo_clone.subprocess.run = writing(dest)
        try:
            err = clone_default_branch(good, dest)
        finally:
            repo_clone.subprocess.run = real_run
        check("clone: a file another process wrote into the folder before "
              "git started is kept, and the error says where",
              bool(err) and dest in err and "left as it is" in err
              and Path(dest, "theirs.txt").read_text() == "theirs", err)

        def initing(dest):
            def run(args, **kw):
                if args[:2] == ["git", "clone"]:
                    real_run(["git", "init", "-q", dest],
                             capture_output=True)
                return real_run(args, **kw)
            return run

        dest = os.path.join(tmp, "inited-into")
        repo_clone.subprocess.run = initing(dest)
        try:
            err = clone_default_branch(good, dest)
        finally:
            repo_clone.subprocess.run = real_run
        check("clone: a repository another process made in the folder "
              "before git started is not taken for a partial clone",
              bool(err) and "left as it is" in err
              and os.path.isdir(os.path.join(dest, ".git")), err)

        def swapping(dest, aside):
            def run(args, **kw):
                os.rename(dest, aside)      # someone moves ours away
                os.makedirs(dest)           # and puts their own there
                Path(dest, "theirs.txt").write_text("theirs")
                return real_run(args, **kw)
            return run

        dest, aside = (os.path.join(tmp, "swapped"),
                       os.path.join(tmp, "swapped-aside"))
        repo_clone.subprocess.run = swapping(dest, aside)
        try:
            err = clone_default_branch(os.path.join(tmp, "no-such.git"), dest)
        finally:
            repo_clone.subprocess.run = real_run
        check("clone: a failed clone never deletes a folder put at the "
              "destination in place of the one it made",
              "left alone" in err
              and Path(dest, "theirs.txt").read_text() == "theirs", err)

    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_new_workspace_creates_missing_folder():
    """New Workspace with a full path to a folder that does not exist yet:
    the button says it will create the folder, and the window makes the
    whole chain of folders and the workspace. A relative path or a file in
    the way stays an error and creates nothing."""
    import app.widgets.main_window as mw
    from PySide6.QtWidgets import QApplication, QDialog
    from app.session_store import SessionStore
    from app.widgets.main_window import NewWorkspaceDialog
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-new-ws-mkdir-"))
    existing = tmp / "existing"
    existing.mkdir()
    a_file = tmp / "notes.txt"
    a_file.write_text("x", encoding="utf-8")
    missing = tmp / "new" / "deeper" / "Tracker"

    dlg = NewWorkspaceDialog(str(existing))
    ok = dlg.ok_button
    check("new ws mkdir: an existing folder keeps the plain button",
          ok.text() == NewWorkspaceDialog.CREATE_TEXT, ok.text())
    dlg.folder_edit.setText(str(missing))
    dlg._settle_lanes()
    check("new ws mkdir: a missing folder turns the button into create "
          "folder and workspace",
          ok.text() == NewWorkspaceDialog.CREATE_FOLDER_TEXT, ok.text())
    dlg.folder_edit.setText("relative/folder")
    dlg._settle_lanes()
    check("new ws mkdir: a relative path is not offered as a new folder",
          ok.text() == NewWorkspaceDialog.CREATE_TEXT, ok.text())
    dlg.folder_edit.setText(str(a_file))
    dlg._settle_lanes()
    check("new ws mkdir: a file in the way is not offered as a new folder",
          ok.text() == NewWorkspaceDialog.CREATE_TEXT, ok.text())
    free = next((f"{letter}:" for letter in "ZYXWVUTSRQPONMLKJIHGFE"
                 if not os.path.exists(f"{letter}:\\")), None)
    if free:
        dlg.folder_edit.setText(free + "\\proj")
        dlg._settle_lanes()
        check("new ws mkdir: a drive that is not there is not offered as a "
              "new folder", ok.text() == NewWorkspaceDialog.CREATE_TEXT,
              ok.text())
    dlg.folder_edit.setText(str(existing))
    dlg._settle_lanes()
    accepted = []
    dlg.accepted.connect(lambda: accepted.append(True))
    dlg.folder_edit.setText(str(missing))   # Enter inside the debounce
    dlg.accept()
    check("new ws mkdir: Enter before the button caught up keeps the dialog "
          "open, now showing create folder",
          not accepted and ok.text() == NewWorkspaceDialog.CREATE_FOLDER_TEXT,
          ok.text())
    dlg.accept()
    check("new ws mkdir: ...and the next Enter accepts",
          accepted == [True] and dlg.result_data()["create"] is True)
    dlg.folder_edit.setText(str(missing))
    dlg.source_combo.setCurrentIndex(1)
    check("new ws mkdir: the GitHub page keeps the plain button",
          ok.text() == NewWorkspaceDialog.CREATE_TEXT, ok.text())
    dlg.deleteLater()

    win = create_main_window(SessionStore(path=tmp / "session.json"))
    win._save_timer.stop()
    seen, warnings = [], []
    orig_exec = NewWorkspaceDialog.exec
    orig_warning = mw.QMessageBox.warning

    def create(folder):
        def fake_exec(d):
            seen.append(d)
            d.folder_edit.setText(folder)
            return QDialog.DialogCode.Accepted
        NewWorkspaceDialog.exec = fake_exec
        before = {w.id for w in win.manager.workspaces}
        win._on_add_workspace_clicked()
        app.processEvents()
        return [w for w in win.manager.workspaces if w.id not in before]

    mw.QMessageBox.warning = staticmethod(
        lambda _parent, _title, text, *a, **k: warnings.append(text))
    try:
        new = create(str(missing))
        check("new ws mkdir: the folder chain is created",
              missing.is_dir())
        check("new ws mkdir: ...and the workspace opens on it, named after it",
              len(new) == 1 and new[0].name == "Tracker"
              and os.path.normcase(os.path.normpath(new[0].project_path))
              == os.path.normcase(str(missing)) and not warnings,
              ([(w.name, w.project_path) for w in new], warnings))

        new = create("relative/made")
        check("new ws mkdir: a relative path warns and creates nothing",
              not new and len(warnings) == 1
              and not os.path.exists(os.path.join(os.getcwd(), "relative")),
              warnings)

        new = create(str(a_file / "inside"))
        check("new ws mkdir: a folder that cannot be made warns with the "
              "reason and adds no workspace",
              not new and len(warnings) == 2
              and "Could not create the folder" in warnings[-1], warnings)

        new = create(str(a_file))
        check("new ws mkdir: a file at the path says it is a file",
              not new and len(warnings) == 3
              and "is a file" in warnings[-1], warnings)

        dotted = tmp / "Dotted"
        new = create(str(dotted) + ". ")
        check("new ws mkdir: a trailing dot or space Windows drops is "
              "dropped from the saved path and name too",
              dotted.is_dir() and len(new) == 1 and new[0].name == "Dotted"
              and os.path.normcase(new[0].project_path)
              == os.path.normcase(str(dotted)) and len(warnings) == 3,
              ([(w.name, w.project_path) for w in new], warnings))

        inner = tmp / "Inner" / "Leaf"
        new = create(str(tmp / "Inner. ") + os.sep + "Leaf.")
        check("new ws mkdir: ...in a folder above it too, where makedirs "
              "used to fail and leave the trimmed parent behind",
              inner.is_dir() and len(new) == 1 and new[0].name == "Leaf"
              and os.path.normcase(new[0].project_path)
              == os.path.normcase(str(inner)) and len(warnings) == 3,
              ([(w.name, w.project_path) for w in new], warnings))
    finally:
        NewWorkspaceDialog.exec = orig_exec
        mw.QMessageBox.warning = orig_warning
        for d in seen:
            d.deleteLater()
        win._save_timer.stop()
        win.close()
        app.processEvents()
        shutil.rmtree(tmp, ignore_errors=True)


def test_delete_workspace_always_asks():
    """Delete workspace asks first whatever the workspace holds. It used to
    ask only while an agent was running, so one click on an empty workspace
    deleted it."""
    from PySide6.QtWidgets import QApplication
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from main import create_main_window
    import app.widgets.main_window as mw

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="aihive_delws_"))
    win = create_main_window(SessionStore(path=tmp / "session.json"))
    win._save_timer.stop()
    buttons = mw.QMessageBox.StandardButton
    asked, answer = [], [buttons.Cancel]
    orig_exec = mw.QMessageBox.exec

    def fake_exec(box):
        asked.append((box.text(), box.standardButton(box.defaultButton())))
        return answer[0]

    mw.QMessageBox.exec = fake_exec
    try:
        for label, states, says in (
                ("no agents", [], "It has no agents."),
                ("one stopped agent", [False], "Its agent will be closed."),
                ("one running agent", [True],
                 "Its agent (running) will be closed."),
                ("a mix", [True, False],
                 "Its 2 agents (1 running) will be closed.")):
            ws = win.manager.create_workspace(label, str(tmp))
            for i, running in enumerate(states):
                agent = win.manager.add_terminal(
                    ws.id, build_spec(AgentKind.CMD, f"A{i}",
                                      cwd=SCRATCH_CWD), autostart=False)
                agent.is_running = lambda running=running: running
            app.processEvents()
            asked.clear()
            answer[0] = buttons.Cancel
            win._pages[ws.id].delete_btn.click()
            check(f"delete workspace: {label}: asks, with Cancel the default",
                  len(asked) == 1 and says in asked[0][0]
                  and label in asked[0][0] and asked[0][1] == buttons.Cancel,
                  asked)
            check(f"delete workspace: {label}: Cancel keeps it",
                  win.manager.workspace(ws.id) is ws
                  and len(ws.agents) == len(states))
            answer[0] = buttons.Yes
            win._pages[ws.id].delete_btn.click()
            check(f"delete workspace: {label}: Yes deletes it",
                  len(asked) == 2 and win.manager.workspace(ws.id) is None)
    finally:
        mw.QMessageBox.exec = orig_exec
        win._save_timer.stop()
        win.close()
        app.processEvents()
        shutil.rmtree(tmp, ignore_errors=True)


def test_delete_workspace_with_its_folder():
    """Delete workspace can take the project folder along: an unticked box,
    missing where the folder is not the project's alone, and a folder that is
    kept while a lane beside it still holds work. The Recycle Bin is stubbed
    with a rename, which an open handle in the folder refuses just the same."""
    import time
    from PySide6.QtWidgets import QApplication, QCheckBox
    from app import accounts, folder_delete, lanes
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from main import create_main_window
    from .lanes import _git, _make_repo
    import app.widgets.main_window as mw

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="aihive_delfolder_"))
    bin_ = tmp / "bin"
    bin_.mkdir()
    win = create_main_window(SessionStore(path=tmp / "data" / "session.json"))
    win._save_timer.stop()
    win.FOLDER_DELETE_RETRY_MS = 100
    buttons = mw.QMessageBox.StandardButton
    seen, tick, answer, trashed = [], [False], [buttons.Yes], []
    orig_exec, orig_trash = mw.QMessageBox.exec, folder_delete.move_to_trash

    def fake_exec(box):
        also = box.findChild(QCheckBox)
        seen.append((box.text(), None if also is None else also.isChecked()))
        if also is not None:
            also.setChecked(tick[0])
        return answer[0]

    def fake_trash(path):
        trashed.append(path)
        try:
            os.rename(path, bin_ / f"{len(trashed)}")
        except OSError:
            return False
        return True

    def delete(ws, ticked, button=buttons.Yes):
        tick[0], answer[0] = ticked, button
        seen.clear()
        trashed.clear()
        win._pages[ws.id].delete_btn.click()

    def settle(cond):
        end = time.monotonic() + 60
        while not cond() and time.monotonic() < end:
            pump(50)
        win.lane_ops.drain(30)
        return cond()

    def folder(name):
        d = tmp / name
        (d / "src").mkdir(parents=True)
        (d / "src" / "a.txt").write_text("a", encoding="utf-8")
        return d

    def boxes():
        return [b.text() for b in win._lane_boxes]

    mw.QMessageBox.exec = fake_exec
    folder_delete.move_to_trash = fake_trash
    try:
        keep = win.manager.create_workspace("Keep", str(folder("keep")))
        d = folder("plain")
        ws = win.manager.create_workspace("Plain", str(d))
        win.manager.add_terminal(ws.id, build_spec(
            AgentKind.CMD, "A", cwd=SCRATCH_CWD), autostart=False)
        app.processEvents()
        delete(ws, True, buttons.Cancel)
        check("delete folder: the box is there, unticked, with the path",
              len(seen) == 1 and seen[0][1] is False
              and str(d) in seen[0][0], seen)
        win.lane_ops.drain(30)
        check("delete folder: Cancel with the box ticked deletes nothing",
              win.manager.workspace(ws.id) is ws and d.is_dir()
              and not trashed)
        delete(ws, False)
        win.lane_ops.drain(30)
        check("delete folder: Yes without the box keeps the folder",
              seen[0][1] is False and win.manager.workspace(ws.id) is None
              and (d / "src" / "a.txt").is_file() and not trashed)
        ws = win.manager.create_workspace("Plain", str(d))
        app.processEvents()
        delete(ws, True)
        check("delete folder: Yes with the box moves it to the Recycle Bin",
              settle(lambda: not d.exists()) and trashed == [str(d)]
              and win.manager.workspace(ws.id) is None
              and (bin_ / "1" / "src" / "a.txt").is_file() and not boxes(),
              (trashed, boxes()))

        # not the project's alone: no box, and the reason
        outer = folder("outer")
        ws = win.manager.create_workspace("Outer", str(outer))
        inner = win.manager.create_workspace("Inner", str(outer / "src"))
        app.processEvents()
        delete(ws, True, buttons.Cancel)
        check("delete folder: no box while another workspace works inside",
              seen[0][1] is None and "Inner" in seen[0][0], seen)
        win.manager.remove_workspace(inner.id)
        laned = win.manager.add_terminal(keep.id, build_spec(
            AgentKind.CMD, "B", cwd=str(outer / "src")), autostart=False)
        delete(ws, True, buttons.Cancel)
        check("delete folder: ...nor while another workspace's agent does",
              seen[0][1] is None and "Keep" in seen[0][0], seen)
        win.manager.remove_terminal(keep.id, laned.id)
        for label, path in (("home", os.path.expanduser("~")),
                            ("a folder above home",
                             os.path.dirname(os.path.expanduser("~"))),
                            ("a drive", os.path.splitdrive(tmp)[0] + os.sep),
                            ("AI Hive's data", str(tmp / "data")),
                            ("Claude's folder", accounts.main_home("claude")),
                            ("Codex's folder", accounts.main_home("openai")),
                            ("an extra login's folder",
                             os.path.join(accounts.root_dir(), "openai-1")),
                            ("AI Hive itself",
                             str(Path(mw.__file__).parents[2]))):
            check(f"delete folder: never offered for {label}",
                  win._folder_delete_blocked(path) != "", path)
        check("delete folder: a sibling with the same prefix is not inside",
              not folder_delete.holds(str(tmp / "proj"),
                                      str(tmp / "proj.lanes" / "a")))
        gone = tmp / "gone"
        gone.mkdir()
        ws2 = win.manager.create_workspace("Gone", str(gone))
        app.processEvents()
        shutil.rmtree(gone)
        delete(ws2, True)
        check("delete folder: no box for a folder that is not there",
              seen[0][1] is None and win.manager.workspace(ws2.id) is None,
              seen)

        # a file in use: tried again, and said when it never lets go
        with open(outer / "src" / "a.txt", encoding="utf-8"):
            delete(ws, True)
            check("delete folder: a folder in use is tried again, then kept "
                  "whole and the user told",
                  settle(lambda: bool(boxes()))
                  and len(trashed) == win.FOLDER_DELETE_TRIES
                  and (outer / "src" / "a.txt").is_file()
                  and str(outer) in boxes()[0], (trashed, boxes()))
        for b in list(win._lane_boxes):
            b.close()

        # lanes: an empty one goes first, one with work keeps the folder
        for n, (label, work, sub) in enumerate((
                ("an empty lane", False, ""), ("a lane with work", True, ""),
                ("a lane with work, workspace on a subfolder", True, "sub"))):
            for b in list(win._lane_boxes):
                b.close()
            repo = _make_repo(tmp, f"laned{n}")
            proj = repo / sub
            ws = win.manager.create_workspace(label, str(proj))
            spec = build_spec(AgentKind.CMD, "L", cwd=SCRATCH_CWD)
            plan = lanes.plan_lane(str(repo), str(proj), "L", spec.uid)
            spec.lane = lanes.create_lane(plan.lane_dict())
            spec.cwd = plan.cwd
            win.manager.add_terminal(ws.id, spec, autostart=False)
            app.processEvents()
            root = Path(spec.lane["root"])
            if work:
                (root / "new.txt").write_text("x", encoding="utf-8")
                _git(root, "add", ".")
                _git(root, "commit", "-q", "-m", "work")
            delete(ws, True)
            if work:
                check(f"delete folder: {label}: the folder and the commits "
                      f"are kept, and the user is told why",
                      settle(lambda: any(str(proj) in t and "still there and" in t
                                         for t in boxes()))
                      and "unfinished work" in seen[0][0] and not trashed
                      and proj.is_dir()
                      and _git(root, "log", "-1", "--format=%s") == "work",
                      (trashed, boxes()))
            else:
                check("delete folder: a lane that holds nothing is retired, "
                      "then the folder goes",
                      settle(lambda: not proj.exists())
                      and not root.exists() and not boxes(),
                      (trashed, boxes()))
    finally:
        mw.QMessageBox.exec = orig_exec
        folder_delete.move_to_trash = orig_trash
        for b in list(win._lane_boxes):
            b.close()
        win._save_timer.stop()
        win.close()
        app.processEvents()
        shutil.rmtree(tmp, ignore_errors=True)


def test_new_workspace_clone_creates_missing_folder():
    """The GitHub page's Clone into folder may not exist yet either: the
    button says it will create it, the window makes the chain and clones
    into it, and a clone that fails takes back the folders it made. Before,
    a missing Clone into folder only warned "choose an existing clone
    folder" while the folder page created its missing folder."""
    import threading
    import time
    import app.widgets.main_window as mw
    from PySide6.QtWidgets import QApplication, QDialog
    from app.session_store import SessionStore
    from app.widgets.main_window import NewWorkspaceDialog
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-new-ws-clone-mkdir-"))
    a_file = tmp / "notes.txt"
    a_file.write_text("x", encoding="utf-8")
    missing = tmp / "code" / "github"

    dlg = NewWorkspaceDialog(str(tmp))
    ok = dlg.ok_button
    dlg.source_combo.setCurrentIndex(1)
    dlg.repo_edit.setText("https://github.com/owner/repo.git")
    dlg._settle_lanes()
    check("clone mkdir: an existing clone folder keeps the plain button",
          ok.text() == NewWorkspaceDialog.CREATE_TEXT, ok.text())
    dlg.parent_edit.setText(str(missing))
    dlg._settle_lanes()
    check("clone mkdir: a missing clone folder turns the button into "
          "create folder and workspace",
          ok.text() == NewWorkspaceDialog.CREATE_FOLDER_TEXT
          and dlg.result_data()["create"] is True, ok.text())
    dlg.parent_edit.setText(str(a_file))
    dlg._settle_lanes()
    check("clone mkdir: a file in the way is not offered as a new folder",
          ok.text() == NewWorkspaceDialog.CREATE_TEXT, ok.text())
    dlg.deleteLater()

    win = create_main_window(SessionStore(path=tmp / "session.json"))
    win._save_timer.stop()
    seen, warnings, clones = [], [], []
    orig_exec = NewWorkspaceDialog.exec
    orig_warning = mw.QMessageBox.warning
    orig_clone = mw.clone_default_branch
    done = threading.Event()
    fail, vanish = [], []

    def fake_clone(remote, destination):
        clones.append(destination)
        try:
            if fail:
                return "fatal: repository not found"
            if vanish:
                return ""
            os.makedirs(os.path.join(destination, ".git"))
            return ""
        finally:
            done.set()

    def create(parent, url="https://github.com/owner/repo.git"):
        def fake_exec(d):
            seen.append(d)
            d.source_combo.setCurrentIndex(1)
            d.repo_edit.setText(url)
            d.parent_edit.setText(parent)
            return QDialog.DialogCode.Accepted
        NewWorkspaceDialog.exec = fake_exec
        before = {w.id for w in win.manager.workspaces}
        done.clear()
        n = len(clones)
        win._on_add_workspace_clicked()
        if len(clones) > n or win._clone_progress is not None:
            done.wait(10)
            deadline = time.monotonic() + 10
            while (time.monotonic() < deadline
                   and win._clone_progress is not None):
                app.processEvents()
                time.sleep(0.01)
        app.processEvents()
        return [w for w in win.manager.workspaces if w.id not in before]

    mw.QMessageBox.warning = staticmethod(
        lambda _parent, _title, text, *a, **k: warnings.append(text))
    mw.clone_default_branch = fake_clone
    try:
        new = create(str(missing))
        dest = missing / "repo"
        check("clone mkdir: the missing clone folder chain is created and "
              "the clone lands inside it",
              missing.is_dir() and len(clones) == 1
              and os.path.normcase(clones[0]) == os.path.normcase(str(dest)))
        check("clone mkdir: ...and the workspace opens on the clone",
              len(new) == 1 and new[0].name == "repo"
              and os.path.normcase(new[0].project_path)
              == os.path.normcase(str(dest)) and not warnings,
              ([(w.name, w.project_path) for w in new], warnings))

        fail.append(True)
        gone = tmp / "fails" / "deeper"
        new = create(str(gone), "https://github.com/owner/missing.git")
        check("clone mkdir: a failed clone adds no workspace and warns",
              not new and len(warnings) == 1, warnings)
        check("clone mkdir: ...and removes the folders it made, keeping the "
              "one that was there", not (tmp / "fails").exists()
              and tmp.is_dir())
        fail.clear()

        vanish.append(True)
        new = create(str(tmp / "vanished" / "deeper"),
                     "https://github.com/owner/vanish.git")
        check("clone mkdir: a clone git calls a success but whose folder is "
              "missing adds no workspace and removes the folders it made",
              not new and len(warnings) == 2
              and "cloned folder was not found" in warnings[-1]
              and not (tmp / "vanished").exists() and tmp.is_dir(), warnings)
        vanish.clear()

        new = create(str(a_file / "inside"))
        check("clone mkdir: a clone folder that cannot be made warns with "
              "the reason", not new and len(warnings) == 3
              and "Could not create the folder" in warnings[-1], warnings)

        new = create(str(a_file))
        check("clone mkdir: a file as the clone folder says it is a file",
              not new and len(warnings) == 4
              and "is a file" in warnings[-1], warnings)

        new = create("relative/clones")
        check("clone mkdir: a relative clone folder warns and creates nothing",
              not new and len(warnings) == 5
              and not os.path.exists(os.path.join(os.getcwd(), "relative")),
              warnings)
    finally:
        # the clone thread looks the function up when it runs: put the real
        # one back only once a started fake has run
        if win._clone_progress is not None:
            done.wait(10)
        mw.clone_default_branch = orig_clone
        NewWorkspaceDialog.exec = orig_exec
        mw.QMessageBox.warning = orig_warning
        for d in seen:
            d.deleteLater()
        win._save_timer.stop()
        win.close()
        app.processEvents()
        shutil.rmtree(tmp, ignore_errors=True)
