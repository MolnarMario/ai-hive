"""The terminal view: ANSI rendering, keys, mouse, links, selection, the
input editor, scrollback and the scrollbar."""

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .harness import ROOT, SCRATCH_CWD, SHOTS, check, pump, skip


def _settle_links(tv, timeout=5.0):
    """Paint until the link probe has answered every path the scan asked
    about, polling it the way the view's timer does (app/link_probe.py):
    a path underlines only once a worker thread has answered it."""
    probe = tv._link_probe
    deadline = time.monotonic() + timeout
    tv.grab()
    while time.monotonic() < deadline:
        # pending first: an answer landing after it is seen next round
        busy = probe.pending()
        changed = probe.take_changed()
        if changed:
            tv._link_sig = None   # what the view's tick does
        tv.grab()
        if not busy and not changed:
            return
        time.sleep(0.005)


def test_terminal_paint_cache():
    """An unchanged grid needs no text draws. Check the pixels against
    a direct, full repaint after edits and changes outside the stream."""
    from unittest.mock import patch
    from PySide6.QtWidgets import QApplication
    from app.widgets.terminal_view import TerminalView

    QApplication.instance() or QApplication([])
    tv = TerminalView(rows=12, cols=36)
    tv.resize(480, 320)
    tv.feed("\r\n".join(f"row {i:02} \x1b[34mreading this line\x1b[0m "
                        "\u2588\u2500\u2510" for i in range(15)))

    def direct(painter, cells, texts, starts, rng, top=0):
        tv._draw_rows(painter, cells, starts, range(len(cells)), rng)

    def compare(name):
        img = tv.grab().toImage()
        with patch.object(tv, "_paint_grid", direct):
            full = tv.grab().toImage()
        check("paint cache: " + name + " matches direct draw", img == full)
        return img

    first = compare("first frame")
    with patch.object(tv, "_draw_rows", wraps=tv._draw_rows) as draw:
        tv.feed("\x1b[6;1H")
        moved = tv.grab().toImage()
        check("paint cache: moving the cursor draws only the overlay",
              not draw.called and moved != first)
        tv.feed("\x1b[1;41mrow\x1b[0m")
        changed = tv.grab().toImage()
        check("paint cache: a style-only edit redraws part of the grid",
              draw.call_count == 1 and len(draw.call_args.args[3]) < 12
              and changed != moved)
    compare("style-only edit")
    tv.feed("\x1b[6;1H\x1b[2K")
    compare("erased row")
    tv._sel_anchor, tv._sel_end = (1, 0), (3, 10)
    tv.feed("\x1b[3;1Hselection")
    compare("edit under selection")
    tv._sel_anchor = tv._sel_end = None
    compare("selection cleared")
    tv.set_find_query("reading")
    compare("find highlights")
    tv.clear_find()
    tv.scroll_by(2)
    compare("scrollback")
    tv.set_font_size(tv.font_size() + 2)
    compare("new font size")
    tv.resize(537, 363)
    compare("larger widget")
    tv.deleteLater()


def test_terminal_paint_cache_fractional_scale():
    """At 125% or 150% display scaling a card starts partway into a device
    pixel. The cached grid must land where a direct draw puts it, or the
    text jumps a pixel when a selection (drawn directly) starts. Scaling is
    fixed per process, hence the child."""
    code = r"""
import sys
from unittest.mock import patch
from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication, QWidget
QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
    Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
app = QApplication([])
from app.widgets.terminal_view import TerminalView
box = QWidget()
box.resize(560, 400)
tv = TerminalView(rows=12, cols=36, parent=box)
tv.resize(480, 320)
tv.feed("\r\n".join(f"row {i:02} \x1b[41mred\x1b[0m text" for i in range(12)))
def direct(painter, cells, texts, starts, rng, top=0):
    tv._draw_rows(painter, cells, starts, range(len(cells)), rng)
bad = []
for x, y in ((0, 0), (1, 0), (0, 1), (2, 2), (3, 3)):
    tv.move(x, y)
    for step in ("full", "one row"):
        if step == "one row":
            tv.feed(f"\x1b[6;1H\x1b[44medit {x}{y}\x1b[0m")
        img = box.grab().toImage()
        with patch.object(tv, "_paint_grid", direct):
            if img != box.grab().toImage():
                bad.append((x, y, step))
print("DPR", tv.devicePixelRatioF(), "BAD", bad)
"""
    for scale in ("1.25", "1.5"):
        env = dict(os.environ, QT_QPA_PLATFORM="offscreen",
                   QT_SCALE_FACTOR=scale, PYTHONPATH=str(ROOT))
        got = subprocess.run([sys.executable, "-c", code], env=env,
                             cwd=str(ROOT), capture_output=True, text=True,
                             timeout=60)
        check(f"paint cache: matches direct draw at {scale}x scaling",
              f"DPR {scale} BAD []" in got.stdout,
              (got.stdout + got.stderr)[-600:])


def test_terminal_paint_scroll():
    """A screen that scrolled moves the pixels it has and draws only the new
    rows. Every frame must match a direct, full repaint, at any display
    scaling: where a row is no whole number of pixels it is drawn again."""
    code = r"""
import random, sys
from unittest.mock import patch
from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication, QWidget
QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
    Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
app = QApplication([])
from app.widgets.terminal_view import TerminalView
def direct(painter, cells, texts, starts, rng, top=0):
    tv._draw_rows(painter, cells, starts, range(len(cells)), rng)
rnd = random.Random(7)
def text(i):
    return (f"\x1b[3{i % 8}mrow {i:03}\x1b[0m \x1b[3;4mslanted fjgy\x1b[0m "
            f"\x1b[4{i % 7 + 1};1m bold \x1b[0m \u2588\u2500\u2510 W\u0301g")
bad, drawn = [], []
box = QWidget()
box.resize(620, 560)
for words in (False, True):
    TerminalView.set_word_starts_enabled(words)
    tv = TerminalView(rows=14, cols=48, parent=box)
    tv.resize(560, 500)         # room below the last row
    tv.move(1, 1)
    tv.feed("\r\n".join(text(i) for i in range(40)))
    box.grab()
    for step in range(70):
        kind = ("line", "lines", "edit", "wheel", "two", "box")[step % 6]
        if kind == "line":
            tv.scroll_by(-10**6)
            tv.feed("\r\n" + text(step))
        elif kind == "lines":
            tv.feed("".join("\r\n" + text(step + k) for k in range(4)))
        elif kind == "edit":
            tv.feed(f"\x1b[{rnd.randint(1, 14)};{rnd.randint(1, 30)}H*{step}*")
        elif kind == "wheel":
            tv.scroll_by(rnd.choice((3, 5, -2, 16)))
        elif kind == "two":     # far apart: two bands
            tv.feed(f"\x1b[2;1Htop {step}\x1b[13;1Hlow {step}\x1b[14;1H")
        else:                   # a fixed box under output that scrolls
            tv.feed(f"\x1b[14;1H\r\n\x1b[13;1H\x1b[2K> input\x1b[14;1H")
        img = box.grab().toImage()
        with patch.object(tv, "_paint_grid", direct):
            if img != box.grab().toImage():
                bad.append((words, step, kind))
    for step in range(5):
        tv.feed("\r\n" + text(step))
        with patch.object(tv, "_draw_rows", wraps=tv._draw_rows) as draw:
            box.grab()
        drawn.append(sum(len(c.args[3]) for c in draw.call_args_list))
    tv.setParent(None)
print("DPR", box.devicePixelRatioF(), "BAD", bad, "MOST", max(drawn[1:5]))
"""
    for scale in ("1", "1.25", "1.5", "2"):
        env = dict(os.environ, QT_QPA_PLATFORM="offscreen",
                   QT_SCALE_FACTOR=scale, PYTHONPATH=str(ROOT))
        got = subprocess.run([sys.executable, "-c", code], env=env,
                             cwd=str(ROOT), capture_output=True, text=True,
                             timeout=60)
        check(f"paint scroll: every frame matches a direct draw at {scale}x",
              f"DPR {float(scale)} BAD [] " in got.stdout,
              (got.stdout + got.stderr)[-600:])
        if scale in ("1", "2"):
            most = got.stdout.rpartition("MOST ")[2].strip()
            check(f"paint scroll: one new line draws a few rows at {scale}x",
                  most.isdigit() and int(most) < 14, got.stdout[-200:])


def test_terminal_cells_are_shared():
    """Cells that look the same are one object, on every screen: one each
    made the garbage collector freeze the window over long scrollback."""
    from PySide6.QtWidgets import QApplication
    from app.widgets.terminal_view import TerminalView

    QApplication.instance() or QApplication([])
    a, b = TerminalView(rows=4, cols=20), TerminalView(rows=4, cols=20)
    for tv in (a, b):
        tv.feed("aa \x1b[31ma\x1b[0m \u00e9\u00e9 \x1b[2ma\x1b[0m \u4e16")
    row, other = a.screen.buffer[0], b.screen.buffer[0]
    check("shared cells: the same letter in one style is one object",
          row[0] is row[1] and row[0] is other[0] and row[5] is other[6])
    check("shared cells: another color or faint is another cell",
          row[3].fg == "red" and row[3] != row[0]
          and getattr(row[8], "faint", False)
          and not getattr(row[0], "faint", False), (row[3], row[8]))
    check("shared cells: a wide letter keeps its empty second half",
          (row[10].data, row[11].data) == ("\u4e16", ""), (row[10], row[11]))


def test_terminal_link_lines_kept():
    """A repaint scans only the lines that changed for links, and a kept
    line still follows a file that comes or goes."""
    from unittest.mock import patch
    from PySide6.QtWidgets import QApplication
    from app.widgets.terminal_view import TerminalView

    QApplication.instance() or QApplication([])
    with tempfile.TemporaryDirectory(prefix="ai-hive-links-") as tmp:
        open(os.path.join(tmp, "here.txt"), "w").close()
        tv = TerminalView(rows=8, cols=60)
        tv.resize(640, 240)
        tv.set_base_dir(tmp)
        tv.feed("see here.txt now\r\nand later.txt too\r\n"
                "https://example.com/a\r\n")
        _settle_links(tv)
        rows = [s[0] for s in tv._link_spans]
        check("kept links: the first scan finds them", rows == [0, 2], rows)
        with patch.object(tv, "_cells_links", wraps=tv._cells_links) as scan:
            tv.feed("plain/and https://example.com/b\r\n")
            _settle_links(tv)
            texts = {"".join(d for _r, _c, d in c.args[0]).strip()
                     for c in scan.call_args_list}
        check("kept links: only the new line is scanned",
              texts == {"plain/and https://example.com/b"}, texts)
        check("kept links: ...and every link still underlines",
              [s[0] for s in tv._link_spans] == [0, 2, 3], tv._link_spans)
        tv.feed("\r\n" * 4)        # one line scrolls off, the rest move up
        _settle_links(tv)
        check("kept links: they follow a scroll",
              [s[0] for s in tv._link_spans] == [1, 2], tv._link_spans)
        tv.scroll_by(1)
        _settle_links(tv)
        # the probe's answers run out, and the files have changed places
        os.remove(os.path.join(tmp, "here.txt"))
        open(os.path.join(tmp, "later.txt"), "w").close()
        tv._link_probe._cache.clear()
        tv._link_sig = None
        _settle_links(tv)
        got = [tv._link_groups[tv._link_owner[i]][3]
               for i in range(len(tv._link_spans))]
        check("kept links: a line follows a file that came or went",
              "later.txt" in got and "here.txt" not in got, got)
        tv.set_base_dir("")
        tv._link_sig = None
        _settle_links(tv)
        got = [tv._link_groups[tv._link_owner[i]][3]
               for i in range(len(tv._link_spans))]
        check("kept links: another folder asks again",
              "later.txt" not in got, got)


def test_terminal_link_prefilter():
    """A dot alone at the wrap can be the only hint of a relative path."""
    from unittest.mock import patch
    from PySide6.QtWidgets import QApplication
    from app.widgets.terminal_view import TerminalView

    QApplication.instance() or QApplication([])
    tv = TerminalView(rows=4, cols=12)
    tv.resize(220, 120)
    with patch.object(tv, "_cells_links", wraps=tv._cells_links) as scan:
        tv.feed("plain. text")
        tv.grab()
        check("link prefilter: plain prose skips tokenization", not scan.called)
    with tempfile.TemporaryDirectory() as folder:
        tv.set_base_dir(folder)
        name = "abcdefghijk.py"
        (Path(folder) / name).touch()
        tv.feed("\r" + name)
        _settle_links(tv)
        check("link prefilter: a wrapped extension keeps both spans",
              tv._link_spans == [(0, 0, 11), (1, 0, 1)], tv._link_spans)
        tv.feed("\x1b[2J\x1b[Hplain text")
        tv.grab()
        check("link prefilter: plain screen drops old links",
              not tv._link_spans and not tv._link_groups)
    tv.deleteLater()


def test_terminal_relative_link():
    """Ctrl+click a path in a conversation opens it: absolute paths work, and a
    RELATIVE path resolves against the agent cwd set via set_base_dir (the
    common case, since Claude prints repo-relative paths). Opening a file emits
    fileActivated(abspath) so the app can reveal it in the sidebar tree.

    Right-clicking a path offers Open, Open with, Reveal in folder and Copy
    path, resolved to the absolute path (Explorer needs one). Only the copy
    actions are triggered: the others would launch a real program."""
    import os
    import tempfile
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QGuiApplication, QMouseEvent
    from PySide6.QtWidgets import QApplication
    from app.widgets.terminal_view import (CELL_PAD_X, CELL_PAD_Y, TerminalView)
    QApplication.instance() or QApplication([])

    base = tempfile.mkdtemp(prefix="aihive_link_")
    os.makedirs(os.path.join(base, "app", "widgets"), exist_ok=True)
    rel = os.path.join("app", "widgets", "sidebar.py")
    absf = os.path.join(base, rel)
    with open(absf, "w", encoding="utf-8") as fh:
        fh.write("x = 1\n")

    tv = TerminalView(rows=6, cols=80)
    tv.resize(700, 200)
    # no base dir yet -> a relative path is NOT openable
    check("link: relative path is not classified without a base dir",
          tv._classify_link("app/widgets/sidebar.py") is None)
    tv.set_base_dir(base)
    check("link: relative path resolves against the base dir",
          tv._classify_link("app/widgets/sidebar.py")
          == ("file", os.path.abspath(absf)))
    check("link: relative path + :line[:col] suffix still resolves",
          tv._classify_link("app/widgets/sidebar.py:42:7")
          == ("file", os.path.abspath(absf)))
    check("link: absolute existing path still classifies as a file",
          tv._classify_link(absf) == ("file", os.path.abspath(absf)))
    check("link: a URL still classifies as a url",
          tv._classify_link("https://example.com")[0] == "url")
    check("link: a non-existent relative path is not openable",
          tv._classify_link("does/not/exist.py") is None)

    # Ctrl+left-click over the path emits fileActivated (open suppressed so the
    # test never launches a program)
    tv._open_target = lambda *_a, **_k: None
    tv.feed("app/widgets/sidebar.py\r\n")
    got = []
    tv.fileActivated.connect(got.append)
    x = CELL_PAD_X + int(3 * tv._cell_w)   # a cell inside the path token
    y = CELL_PAD_Y + int(0 * tv._cell_h) + 1
    ev = QMouseEvent(QEvent.Type.MouseButtonPress, QPointF(x, y),
                     Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
                     Qt.KeyboardModifier.ControlModifier)
    tv.mousePressEvent(ev)
    check("link: Ctrl+click a path emits fileActivated(abspath)",
          got == [os.path.abspath(absf)], got)

    # the right-click menu: _build_context_menu is driven directly, since
    # contextMenuEvent's exec() would block the headless suite
    tv.feed("\x1b[2J\x1b[Happ/widgets/sidebar.py plainword "
            "https://example.com/a\r\n")

    def texts(col):
        return [a.text() for a in tv._build_context_menu(0, col).actions()
                if not a.isSeparator()]

    over_path = texts(3)
    check("link menu: a path offers the file map's four actions first",
          over_path[:4] == ["Open", "Open with...", "Reveal in folder",
                            "Copy path"], over_path)
    check("link menu: the clipboard items survive under the link items",
          over_path[4:] == ["Copy", "Paste", "Select all"], over_path)

    QGuiApplication.clipboard().setText("")
    menu = tv._build_context_menu(0, 3)
    [a for a in menu.actions() if a.text() == "Copy path"][0].trigger()
    check("link menu: Copy path copies the RESOLVED absolute path",
          QGuiApplication.clipboard().text() == os.path.abspath(absf),
          QGuiApplication.clipboard().text())

    # a plain word carries no link items at all -- no greyed-out placeholders
    plain = texts(26)
    check("link menu: a plain word offers only the clipboard items",
          plain == ["Copy", "Paste", "Select all"], plain)

    url_col = len("app/widgets/sidebar.py plainword ") + 4
    over_url = texts(url_col)
    check("link menu: a URL offers open + copy, not the four file actions",
          over_url[:2] == ["Open link", "Copy link address"], over_url)
    QGuiApplication.clipboard().setText("")
    menu = tv._build_context_menu(0, url_col)
    [a for a in menu.actions() if a.text() == "Copy link address"][0].trigger()
    check("link menu: Copy link address copies the URL",
          QGuiApplication.clipboard().text() == "https://example.com/a",
          QGuiApplication.clipboard().text())
    tv.deleteLater()


def test_terminal_block_glyphs():
    """Block Elements (U+2580-U+259F) are painted GEOMETRICALLY on the cell
    grid, not handed to the font.

    Regression for Claude Code's welcome mascot rendering visibly broken. The
    mascot is full blocks plus QUADRANTS (U+2598/259B/259C/259D), and Consolas
    has no quadrant glyphs: Qt fell back to Segoe UI Symbol, whose advance is
    12px where the cell is 7. Because paintEvent batches a run of cells into
    one drawText, that single glyph dragged the rest of the row ~5px right and
    the mascot's rows sheared apart; the fallback ink was also the wrong shape
    for the cell, notching every corner. Separately, Consolas' own full block
    is 6.7px of ink in a 7.0px advance, leaving a hairline of background at
    each cell boundary that striped solid artwork.

    So: exact fills on a shared rounded grid (no seam, no overlap, no drift),
    and any glyph the font lacks is drawn ALONE so it cannot shear its row."""
    from PySide6.QtGui import QColor
    from PySide6.QtWidgets import QApplication
    from app.widgets.terminal_view import (CELL_PAD_X, _BLOCK_RECTS,
                                           _BLOCK_SHADES, TerminalView)
    QApplication.instance() or QApplication([])

    tv = TerminalView(rows=8, cols=40)
    tv.resize(500, 220)

    # --- the grid: adjacent cells must share an edge exactly ---------------
    check("blocks: cells tile horizontally with no seam or overlap",
          all(tv.cell_bounds(c, 0)[2] == tv.cell_bounds(c + 1, 0)[0]
              for c in range(39)))
    check("blocks: cells tile vertically with no seam or overlap",
          all(tv.cell_bounds(0, r)[3] == tv.cell_bounds(0, r + 1)[1]
              for r in range(7)))
    # a fractional cell width is the case that breaks a width-per-cell scheme
    # (rounding error accumulates across the row) - deriving both edges from
    # the same expression cannot drift
    tv._cell_w, tv._cell_h = 7.4, 15.6
    check("blocks: fractional cell size tiles seamlessly and never drifts",
          all(tv.cell_bounds(c, 0)[2] == tv.cell_bounds(c + 1, 0)[0]
              for c in range(39))
          and tv.cell_bounds(39, 0)[2] == round(CELL_PAD_X + 40 * 7.4))
    tv.deleteLater()

    # --- pixel coverage ----------------------------------------------------
    FG = QColor(255, 255, 255).rgb()   # white: max contrast, never re-tinted

    def render(text, cols=12, rows=4):
        v = TerminalView(rows=rows, cols=cols)
        v.resize(260, 120)
        v.feed("\x1b[38;2;255;255;255m" + text)
        return v, v.grab().toImage()

    def lit(img, v, col, row, u, w):
        """Is the cell's fractional point (u, w) painted foreground?"""
        x0, y0, x1, y1 = v.cell_bounds(col, row)
        return QColor(img.pixel(x0 + int((x1 - x0) * u),
                                y0 + int((y1 - y0) * w))).rgb() == FG

    # full block: every pixel of the cell, and no gap where two blocks meet
    v, img = render("███")
    x0, y0, _, y1 = v.cell_bounds(0, 0)
    x1 = v.cell_bounds(2, 0)[2]
    check("blocks: full block fills its cell edge to edge (no hairline seam)",
          all(QColor(img.pixel(x, y)).rgb() == FG
              for x in range(x0, x1) for y in range(y0, y1)))
    v.deleteLater()

    # halves and quadrants: boundaries at 1/2 round cleanly, so assert the
    # exact quarter-by-quarter mask the Unicode chart specifies
    QUARTERS = ((0.25, 0.25), (0.75, 0.25), (0.25, 0.75), (0.75, 0.75))
    exact = []
    for data in ("▀", "▄", "▌", "▐", "▖", "▗",
                 "▘", "▙", "▚", "▛", "▜", "▝",
                 "▞", "▟", "█"):
        v, img = render(data)
        for (u, w) in QUARTERS:
            want = any(fx0 <= u < fx1 and fy0 <= w < fy1
                       for (fx0, fy0, fx1, fy1) in _BLOCK_RECTS[data])
            if lit(img, v, 0, 0, u, w) != want:
                exact.append((hex(ord(data)), u, w))
        v.deleteLater()
    check("blocks: every half/quadrant covers exactly its quarters of the cell",
          not exact, exact)

    # eighth blocks: ink on the correct side, nothing on the opposite half
    eighths = []
    for data, inside, outside in (("▁", (0.5, 0.97), (0.5, 0.25)),
                                  ("▔", (0.5, 0.02), (0.5, 0.75)),
                                  ("▏", (0.02, 0.5), (0.75, 0.5)),
                                  ("▕", (0.97, 0.5), (0.25, 0.5))):
        v, img = render(data)
        if not lit(img, v, 0, 0, *inside) or lit(img, v, 0, 0, *outside):
            eighths.append(hex(ord(data)))
        v.deleteLater()
    check("blocks: eighth blocks hug their own edge of the cell", not eighths,
          eighths)

    # shades are the full cell at partial opacity - present but not solid
    v, img = render("░▒▓")
    shades = [QColor(img.pixel(*[(v.cell_bounds(c, 0)[0]
                                  + v.cell_bounds(c, 0)[2]) // 2,
                                 (v.cell_bounds(c, 0)[1]
                                  + v.cell_bounds(c, 0)[3]) // 2])).lightness()
              for c in range(3)]
    check("blocks: the three shades render at increasing density",
          shades[0] < shades[1] < shades[2] < QColor(FG).lightness(), shades)
    check("blocks: shade table covers exactly the three shade codepoints",
          set(_BLOCK_SHADES) == {"░", "▒", "▓"})
    check("blocks: geometry table covers the rest of U+2580-U+259F",
          set(_BLOCK_RECTS) | set(_BLOCK_SHADES)
          == {chr(c) for c in range(0x2580, 0x25A0)})
    v.deleteLater()

    # vertical neighbours must meet: lower half over upper half is solid
    v, img = render("▄\r\n▀")
    bx0, _, bx1, seam = v.cell_bounds(0, 0)
    check("blocks: a lower half over an upper half leaves no horizontal seam",
          all(QColor(img.pixel(x, y)).rgb() == FG
              for x in range(bx0, bx1) for y in range(seam - 2, seam + 2)))
    v.deleteLater()

    # --- shear guard: an off-grid glyph must not move its neighbours -------
    v = TerminalView(rows=4, cols=12)
    check("blocks: an ASCII glyph is grid-safe", v._is_grid_glyph("M"))
    # Which glyphs fall back depends on the installed fonts (and on font state
    # earlier tests leave behind), so pin the advance instead of probing real
    # coverage: a glyph whose advance is not the cell width is off-grid.
    from PySide6.QtGui import QFontMetricsF
    adv = QFontMetricsF(v._font).horizontalAdvance("▘")
    v._grid_glyph_cache.clear()
    v._cell_w = adv
    check("blocks: a glyph advancing exactly one cell is grid-safe",
          v._is_grid_glyph("▘"))
    v._grid_glyph_cache.clear()
    v._cell_w = adv + 5
    check("blocks: a glyph advancing more than one cell is flagged off-grid",
          not v._is_grid_glyph("▘") and v._is_grid_glyph("M"))
    v.deleteLater()

    # the mascot itself: legs sit on exact cell boundaries, body is solid
    v, img = render("▝▜█████▛▘"
                    "\r\n  ▘▘ ▝▝", cols=14)
    body_x0, body_y0, _, body_y1 = v.cell_bounds(2, 0)
    body_x1 = v.cell_bounds(6, 0)[2]
    check("blocks: mascot body renders solid (no shear gaps, no stripes)",
          all(QColor(img.pixel(x, y)).rgb() == FG
              for x in range(body_x0, body_x1)
              for y in range(body_y0, body_y1)))
    legs = [c for c in range(14)
            if lit(img, v, c, 1, 0.25, 0.25) or lit(img, v, c, 1, 0.75, 0.25)]
    check("blocks: mascot legs land on their own cells (no fallback drift)",
          legs == [2, 3, 5, 6], legs)
    v.deleteLater()


def test_terminal_link_path_with_spaces():
    """A path with spaces in it ('...\\AI Hive vs oIDE.md,') is one link:
    every word underlines as one span and Ctrl+click or the right-click menu
    on any word gets the whole file. A sentence after it doesn't join in, and
    a missing path stays plain text."""
    import os
    import tempfile
    from PySide6.QtWidgets import QApplication
    from app.widgets.terminal_view import TerminalView
    QApplication.instance() or QApplication([])

    base = tempfile.mkdtemp(prefix="aihive_sp_")
    os.makedirs(os.path.join(base, "My Docs"), exist_ok=True)
    absf = os.path.join(base, "My Docs", "AI Hive vs oIDE.md")
    open(absf, "w").close()
    os.makedirs(os.path.join(base, "docs"), exist_ok=True)
    relf = os.path.join(base, "docs", "My Notes.md")
    open(relf, "w").close()

    tv = TerminalView(rows=6, cols=160)
    tv.resize(1400, 220)
    tv.set_base_dir(base)
    line0 = f"now at {absf}, and gone."
    tv.feed(line0 + "\r\n")
    tv.feed("also docs/My Notes.md here\r\n")
    tv.feed(f"no {os.path.join(base, 'My Docs', 'Nope file.md')} here\r\n")
    _settle_links(tv)

    start = line0.index(absf)
    want = ("file", os.path.abspath(absf))
    spans = [(c0, c1) for (r, c0, c1) in tv._link_spans if r == 0]
    check("spaced path: one span from the drive to the comma",
          spans == [(start, start + len(absf))], (spans, start))
    hive = start + len(absf) - len("Hive vs oIDE.md")
    check("spaced path: a middle word opens the whole file",
          tv._link_at(0, hive) == want, tv._link_at(0, hive))
    check("spaced path: the words after it are not part of the link",
          tv._link_at(0, start + len(absf) + 3) is None)
    actions = [a.text() for a in tv._build_context_menu(0, hive).actions()]
    check("spaced path: right-click a middle word offers the file actions",
          "Reveal in folder" in actions, actions)
    check("spaced path: a relative path with spaces resolves too",
          tv._link_at(1, len("also docs/My ")) == ("file", os.path.abspath(relf)))
    check("spaced path: a missing path with spaces is not a link",
          not [s for s in tv._link_spans if s[0] == 2])
    gap = start + len(absf) - len(" Hive vs oIDE.md")
    check("spaced path: Ctrl+click on a space inside the link opens it",
          tv._link_at(0, gap) == want, tv._link_at(0, gap))

    # a folder that is also the first word of a file name in it
    os.makedirs(os.path.join(base, "Project"), exist_ok=True)
    notes = os.path.join(base, "Project Notes.md")
    open(notes, "w").close()
    tv.feed(f"\x1b[2J\x1b[Hsee {notes} now\r\n")
    tv.feed("go https://example.com/x\xa0next\r\n")
    _settle_links(tv)
    check("spaced path: a folder runs on into the longer file name",
          tv._link_at(0, len("see ") + len(notes) - 2)
          == ("file", os.path.abspath(notes)))
    check("spaced path: a URL ends at a nonbreaking space",
          tv._link_at(1, 5) == ("url", "https://example.com/x"),
          tv._link_at(1, 5))
    # output rewrites the row before the next paint: the old span is stale
    tv.feed("\x1b[2;1Hgo https://new.example/longer-path\x1b[K")
    check("spaced path: a stale span never opens a slice of rewritten text",
          tv._link_at(1, 5) == ("url", "https://new.example/longer-path"),
          tv._link_at(1, 5))

    # one path per line (git status, dir listings): a path that ends its
    # row has nothing to run on into, so the scan probes no folders for it
    open(os.path.join(base, "docs", "plain.md"), "w").close()
    tv.feed("\x1b[2J\x1b[Hdocs/plain.md\r\ndocs/\r\n")
    _settle_links(tv)
    calls = []
    real_peek = tv._link_probe.peek

    def counting_peek(p):
        calls.append(p)
        return real_peek(p)
    tv._link_probe.peek = counting_peek
    try:
        links = [tv._row_links(tv.screen.buffer[r]) for r in (0, 1)]
    finally:
        tv._link_probe.peek = real_peek
    check("spaced path: a path ending its row is still a link",
          all(len(l) == 1 for l in links), links)
    # each token asks about itself only, never about its folder
    asked = [os.path.abspath(os.path.join(base, "docs", "plain.md")),
             os.path.abspath(os.path.join(base, "docs"))]
    check("spaced path: a path ending its row probes no folders",
          calls == asked, calls)
    import shutil
    shutil.rmtree(base, ignore_errors=True)
    tv.deleteLater()


def test_terminal_link_wrapped_onto_next_row():
    """A path or URL the child wrapped onto the next row in a narrow card
    is still one link: Ctrl+click on either row opens the whole of it,
    both rows underline, and hovering one lights up both. Claude wraps a
    spaced path at its space and hard-splits a word longer than a row; a
    shell card gets the terminal's own wrap at the last column."""
    import os
    import shutil
    import tempfile
    from PySide6.QtWidgets import QApplication
    from app.widgets.terminal_view import TerminalView
    QApplication.instance() or QApplication([])

    base = tempfile.mkdtemp(prefix="aihive_wrap_")
    folder = os.path.join(base, "AI Projects", "AI Hive.lanes", "agent-3",
                          ".scratch", "windows-performance")
    os.makedirs(folder)
    head = os.path.join(base, "AI Projects", "AI")
    tail = os.path.join("Hive.lanes", "agent-3", ".scratch",
                        "windows-performance") + os.sep
    row0 = "  Location: " + head
    cols = max(len(row0) + 2, len(tail) + 3)
    tv = TerminalView(rows=6, cols=cols, claude_repaints=True)
    tv.resize(cols * 12, 200)
    tv.feed("\u25cf I wrote a spec.\r\n\r\n" + row0 + "\r\n  " + tail + "\r\n")
    _settle_links(tv)   # a path underlines once the probe answers
    want = ("file", os.path.abspath(folder + os.sep))
    check("wrapped link: the setup wraps the path at its space",
          len(row0) + 1 + len(tail) > cols - 2, (len(row0), len(tail), cols))
    check("wrapped link: the first row opens the whole path",
          tv._link_at(2, len(row0) - 3) == want, tv._link_at(2, len(row0) - 3))
    check("wrapped link: the second row opens the whole path",
          tv._link_at(3, 5) == want, tv._link_at(3, 5))
    rows = sorted(r for (r, _c0, _c1) in tv._link_spans)
    check("wrapped link: both rows underline", rows == [2, 3], tv._link_spans)
    span = tv._span_at(3, 5)
    check("wrapped link: the second row's span starts at its indent",
          span == (2, 2 + len(tail) - 1), span)
    tv.deleteLater()

    # a URL longer than a row: Claude splits it mid-word at the edge
    url = "https://example.com/" + "a" * 30 + "/" + "b" * 20
    tv = TerminalView(rows=6, cols=40, claude_repaints=True)
    tv.resize(480, 200)
    tv.feed("\u25cf " + url[:38] + "\r\n  " + url[38:] + " ok\r\n")
    tv.grab()
    check("wrapped link: a split URL opens whole from its first row",
          tv._link_at(0, 10) == ("url", url), tv._link_at(0, 10))
    check("wrapped link: a split URL opens whole from its second row",
          tv._link_at(1, 4) == ("url", url), tv._link_at(1, 4))
    check("wrapped link: the word after the URL is not part of it",
          tv._link_at(1, 2 + len(url) - 38 + 1) is None)
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QMouseEvent
    from app.widgets.terminal_view import CELL_PAD_X, CELL_PAD_Y
    p = QPointF(CELL_PAD_X + 4.5 * tv._cell_w, CELL_PAD_Y + 1.5 * tv._cell_h)
    tv.mouseMoveEvent(QMouseEvent(
        QEvent.Type.MouseMove, p, Qt.MouseButton.NoButton,
        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier))
    check("wrapped link: hovering one row lights up both",
          tv._hover_link == ((0, 2, 39), (1, 2, 2 + len(url) - 38 - 1)),
          tv._hover_link)
    tv.deleteLater()

    # deep in a long tool result, further up than the scan reads: its
    # rows keep their breaks, so a URL cut at the edge stays two rows
    from app import soft_wrap
    tv = TerminalView(rows=6, cols=40, claude_repaints=True)
    tv.resize(480, 200)
    tv.feed("  " + soft_wrap.RESULT_MARK + "  output\r\n")
    tv.feed("     line\r\n" * (TerminalView._ABOVE_ROWS + 20))
    tv.feed("     " + url[:35] + "\r\n     " + url[35:60] + "\r\n")
    tv.grab()
    check("wrapped link: rows deep in a tool result keep their breaks",
          tv._link_at(3, 8) == ("url", url[:35]), tv._link_at(3, 8))
    tv.deleteLater()

    tv = TerminalView(rows=6, cols=40, claude_repaints=True)
    tv.resize(480, 200)
    tv.feed("\u25cf " + url[:38] + "\r\n  " + url[38:] + " ok\r\n")
    tv.grab()
    # output rewrites the first row before the next paint
    tv.feed("\x1b[1;1H\u25cf https://other.example/x\x1b[K")
    check("wrapped link: a stale wrapped span never opens the old URL",
          tv._link_at(1, 4) != ("url", url), tv._link_at(1, 4))
    tv.deleteLater()

    # a shell card: the terminal wraps a long path at the last column
    f = os.path.join(folder, "notes.md")
    open(f, "w").close()
    cols = len(f) - 7
    sh = TerminalView(rows=6, cols=cols)
    sh.resize(cols * 12, 200)
    sh.feed(f + "\r\n")
    _settle_links(sh)
    check("wrapped link: a shell's own wrap joins the path",
          sh._link_at(1, 2) == ("file", os.path.abspath(f)), sh._link_at(1, 2))
    check("wrapped link: and from its first row too",
          sh._link_at(0, 2) == ("file", os.path.abspath(f)), sh._link_at(0, 2))
    sh.deleteLater()
    shutil.rmtree(base, ignore_errors=True)


def test_terminal_link_codex_paths():
    """A file Codex links at the end of a sentence, "(dir/spec.md).", opens
    from every cell, on one row and when Codex wrapped it after a slash.
    The user saw the path underlined by Codex but dead in a wide card, and
    in a narrow one only its folder was a link."""
    import os
    import shutil
    import tempfile
    from PySide6.QtWidgets import QApplication
    from app.widgets.terminal_view import TerminalView
    QApplication.instance() or QApplication([])

    base = tempfile.mkdtemp(prefix="aihive_cx_")
    folder = os.path.join(base, ".scratch", "planner-role")
    os.makedirs(folder)
    spec = os.path.join(folder, "spec.md")
    top = os.path.join(base, "RULES.md")
    for f in (spec, top):
        open(f, "w").close()
    want = ("file", os.path.abspath(spec))
    prose = "into the updated Planner specification ("

    tv = TerminalView(rows=6, cols=120, codex_wraps=True)
    tv.resize(1200, 200)
    tv.set_base_dir(base)
    tv.feed("\u2022 " + prose
            + "\x1b[4m.scratch/planner-role/spec.md\x1b[24m).\r\n")
    _settle_links(tv)
    at = 2 + len(prose)
    got = [tv._link_at(0, at + i) for i in (0, 12, 28)]
    check("codex link: a path in parens before a period opens",
          got == [want] * 3, got)
    check("codex link: and it underlines", len(tv._link_spans) == 1,
          tv._link_spans)

    rules = ("file", os.path.abspath(top))
    for token in ("(RULES.md).", "RULES.md:", "RULES.md:85-92",
                  "(RULES.md:85\u201392).", "(RULES.md#L85-L92),",
                  "RULES.md:4:2", "RULES.md."):
        check(f"codex link: {ascii(token)} opens the file",
              tv._classify_link(token) == rules, tv._classify_link(token))
    for token in ("(RULES.md).", "RULES.md:85-92", "(RULES.md#L85-L92)."):
        check(f"codex link: {ascii(token)} passes the scan's filter",
              tv._maybe_link(token))
    up = ("file", os.path.abspath(base))
    check("codex link: a parent folder keeps its dots",
          tv._classify_link("(.scratch/planner-role/../..).") == up,
          tv._classify_link("(.scratch/planner-role/../..)."))
    tv.deleteLater()

    # the narrow card: Codex breaks the path after a slash
    tv = TerminalView(rows=6, cols=68, codex_wraps=True)
    tv.resize(800, 200)
    tv.set_base_dir(base)
    tv.feed("\u2022 It identified five meaningful issues, now all worked\r\n  "
            + prose + "\x1b[4m.scratch/planner-role/\x1b[24m\r\n"
            "  \x1b[4mspec.md\x1b[24m).\r\n")
    _settle_links(tv)
    got = [tv._link_at(1, at + 3), tv._link_at(2, 4)]
    check("codex link: a path wrapped after a slash opens from both rows",
          got == [want] * 2, got)
    rows = sorted(r for (r, _c0, _c1) in tv._link_spans)
    check("codex link: both rows of it underline", rows == [1, 2],
          tv._link_spans)
    tv._sel_anchor, tv._sel_end = (1, at), (2, 8)
    check("codex link: a copy of it has no space inside",
          tv.selected_text() == ".scratch/planner-role/spec.md",
          tv.selected_text())

    # a whole folder name before the wrap is still the folder
    tv.feed("\x1b[2J\x1b[H\u2022 It identified five meaningful issues, all\r\n  "
            + prose[:-1] + "\x1b[36m.scratch/planner-role/\x1b[39m\r\n"
            "  afterwards and so on.\r\n")
    _settle_links(tv)
    got = tv._link_at(1, at + 3)
    check("codex link: a folder at the wrap stays a link of its own",
          got == ("file", os.path.abspath(folder)), got)
    tv.deleteLater()
    shutil.rmtree(base, ignore_errors=True)


def test_terminal_link_scan_never_blocks_paint():
    """The link scan runs inside paintEvent, and a stat on a sleeping
    network drive once hung the window for 22 s (_classify_link on the GUI
    thread). Paint must not touch the filesystem: with every stat of the
    test folder taking 5 s on the GUI thread, paint still returns well
    under a PERF stall, and the links underline once the workers answer
    (app/link_probe.py). A click still opens one, waiting on the workers."""
    import os
    import tempfile
    import threading
    from PySide6.QtWidgets import QApplication
    from app import perf_audit
    from app.widgets.terminal_view import TerminalView
    QApplication.instance() or QApplication([])

    base = tempfile.mkdtemp(prefix="aihive_slow_")
    os.makedirs(os.path.join(base, "app"), exist_ok=True)
    os.makedirs(os.path.join(base, "My Docs"), exist_ok=True)
    rel = os.path.join(base, "app", "x.py")
    open(rel, "w").close()
    spaced = os.path.join(base, "My Docs", "Big Plan.md")
    open(spaced, "w").close()

    tv = TerminalView(rows=6, cols=150)
    tv.resize(1300, 220)
    tv.set_base_dir(base)
    tv.grab()   # fonts and first-paint setup, outside the timing

    main = threading.main_thread()
    on_gui = []
    real = (os.stat, os.path.exists, os.path.isdir)

    def slow(fn):
        def stub(path, *a, **k):
            if base in os.fspath(path):
                if threading.current_thread() is main:
                    on_gui.append(path)
                    time.sleep(5)
                else:
                    time.sleep(0.05)   # a slowish disk, on a worker
            return fn(path, *a, **k)
        return stub
    os.stat, os.path.exists, os.path.isdir = (slow(f) for f in real)
    try:
        tv.feed(f"Edited app/x.py and {spaced} now\r\n")
        t0 = time.perf_counter()
        tv.grab()
        paint_ms = (time.perf_counter() - t0) * 1000
        first = list(tv._link_spans)
        check("link probe: paint with a 5 s stat stays under a PERF stall",
              paint_ms < perf_audit.STALL_MS, f"{paint_ms:.0f} ms")
        check("link probe: paint stats nothing on the GUI thread",
              on_gui == [], on_gui)
        check("link probe: an unanswered path isn't underlined yet",
              first == [], first)
        _settle_links(tv)
        check("link probe: paint still stats nothing once answers land",
              on_gui == [], on_gui)
        hist, off = tv._view_state()
        tokens = ["".join(tv._visible_line(r, hist, off)[i].data
                          for i in range(c0, c1 + 1))
                  for (r, c0, c1) in tv._link_spans]
        check("link probe: both links underline after the workers answer",
              tokens == ["app/x.py", spaced], tokens)
        check("link probe: a click on the spaced path opens the file",
              tv._link_at(0, len("Edited app/x.py and ") + len(spaced) - 4)
              == ("file", os.path.abspath(spaced)))
    finally:
        os.stat, os.path.exists, os.path.isdir = real
    probe = tv._link_probe
    tv.deleteLater()
    from PySide6.QtCore import QCoreApplication, QEvent
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
    check("link probe: a deleted view closes its probe", probe._closed)
    deadline = time.monotonic() + 2
    while probe._threads and time.monotonic() < deadline:
        time.sleep(0.01)
    check("link probe: its worker threads end", probe._threads == 0,
          probe._threads)
    import shutil
    shutil.rmtree(base, ignore_errors=True)


def test_link_probe_pool():
    """LinkProbe on its own: a path is checked once however often it is
    asked; a new screen drops what the last one queued; stats stuck on a
    dead location don't hold up the rest and are remembered as not a link;
    UNC paths and remote drives are never touched by the scan but a click
    still checks them; a click gives up after its timeout."""
    import threading
    from app import link_probe as lp

    saved = (lp.kind, lp.drive_type, lp.SLOW_S, lp.FRESH_S)
    calls = []
    gate = threading.Event()
    gone = set()   # paths whose next check is slow and finds nothing
    absent = set()   # paths that don't exist (yet)
    looked = threading.Event()

    def kind(path):
        calls.append(path)
        if path.startswith("lock"):
            looked.set()
            time.sleep(0.05)   # the test takes the probe's lock meanwhile
        if path in absent:
            return lp.MISSING
        if path.startswith("block"):
            gate.wait(5)
        if path.startswith("dead"):
            time.sleep(1.5)
        if path in gone:
            time.sleep(0.5)
            return lp.MISSING
        return lp.FILE
    lp.kind = kind
    lp.drive_type = lambda root: 4 if root.upper() == "Z:\\" else 3

    def settle(probe, timeout=3.0):
        deadline = time.monotonic() + timeout
        while probe.pending() and time.monotonic() < deadline:
            time.sleep(0.01)

    try:
        # asked twice, checked once
        probe = lp.LinkProbe()
        check("probe: an unknown path is None at first",
              probe.peek("one") is None)
        probe.peek("one")
        settle(probe)
        check("probe: the answer arrives and counts as a change",
              probe.peek("one") == lp.FILE and probe.take_changed())
        check("probe: a path asked twice is checked once",
              calls.count("one") == 1, calls)
        check("probe: a fresh answer is not checked again",
              probe.peek("one") == lp.FILE and calls.count("one") == 1)

        probe.close()
        # a new screen drops what the old one queued and nobody started
        calls.clear()
        lp.SLOW_S = 10   # no blocked stat counts as stuck here
        probe = lp.LinkProbe()
        for i in range(lp.BASE_THREADS):
            probe.peek(f"block{i}")
        deadline = time.monotonic() + 2
        while len(probe._busy) < lp.BASE_THREADS \
                and time.monotonic() < deadline:
            time.sleep(0.01)
        probe.peek("stale-a")
        probe.peek("stale-b")
        probe.begin_scan()
        probe.peek("newest")
        gate.set()
        settle(probe)
        check("probe: a new screen drops the old screen's queued paths",
              "stale-a" not in calls and "stale-b" not in calls
              and "newest" in calls, calls)
        probe.close()

        # stuck stats don't block the rest, and are dead for a minute
        calls.clear()
        lp.SLOW_S = 0.2
        probe = lp.LinkProbe()
        for i in range(lp.BASE_THREADS):
            probe.peek(f"dead{i}")
        time.sleep(lp.SLOW_S + 0.1)
        t0 = time.monotonic()
        probe.peek("fast")
        while probe.peek("fast") is None and time.monotonic() - t0 < 2:
            time.sleep(0.01)
        took = time.monotonic() - t0
        check("probe: a fast path answers while stuck stats hold the pool",
              probe.peek("fast") == lp.FILE and took < 0.8, f"{took:.2f}s")
        deadline = time.monotonic() + 3
        while probe._busy and time.monotonic() < deadline:
            time.sleep(0.01)
        check("probe: a stat slower than SLOW_S is not a link",
              probe.peek("dead0") == lp.MISSING)
        check("probe: ...and isn't asked again soon",
              calls.count("dead0") == 1, calls)
        probe.close()

        # a link whose recheck is stuck and then finds nothing: the view
        # keeps polling until it lands, so the underline goes
        lp.FRESH_S = 0.05
        probe = lp.LinkProbe()
        probe.peek("flip")
        settle(probe)
        probe.take_changed()
        gone.add("flip")
        time.sleep(lp.FRESH_S + 0.02)
        check("probe: an expired answer is kept while it is rechecked",
              probe.peek("flip") == lp.FILE)
        time.sleep(lp.SLOW_S + 0.1)
        check("probe: a recheck stuck past SLOW_S is still pending",
              probe.pending())
        settle(probe)
        check("probe: ...and its answer counts as a change when it lands",
              probe.take_changed() and probe.peek("flip") == lp.MISSING)
        lp.FRESH_S = saved[3]
        probe.close()

        # the scan leaves network locations alone; a click doesn't
        calls.clear()
        probe = lp.LinkProbe()
        for path in ("\\\\server\\share\\a.md", "//server/share/b.md",
                     "Z:\\notes\\c.md", "C:\\local\\d.md"):
            probe.peek(path)
        settle(probe)
        check("probe: the scan stats no UNC path or remote drive",
              calls == ["C:\\local\\d.md"], calls)
        check("probe: a skipped path isn't underlined",
              probe.peek("Z:\\notes\\c.md") == lp.MISSING)
        check("probe: a click still checks a remote drive",
              probe.wait("Z:\\notes\\c.md") == lp.FILE
              and "Z:\\notes\\c.md" in calls, calls)
        check("probe: a click still checks a UNC path",
              probe.wait("\\\\server\\share\\a.md") == lp.FILE)

        # a file the scan found missing may appear before the click
        absent.add("later.py")
        probe.peek("later.py")
        settle(probe)
        check("probe: (a path not there yet is MISSING)",
              probe.peek("later.py") == lp.MISSING)
        absent.discard("later.py")
        check("probe: a click checks a cached MISSING again",
              probe.wait("later.py") == lp.FILE)

        # a quick stat whose worker then waits on a busy GUI thread for
        # the lock is not a dead location
        lp.SLOW_S = 0.2
        probe.peek("lock-local.py")
        looked.wait(2)
        with probe._cv:
            time.sleep(lp.SLOW_S + 0.2)
        settle(probe)
        check("probe: waiting for the lock doesn't make a path dead",
              probe.peek("lock-local.py") == lp.FILE)
        lp.SLOW_S = saved[2]

        # a click gives up when the answer doesn't come in time
        t0 = time.monotonic()
        got = probe.wait("dead-click", timeout=0.3)
        took = time.monotonic() - t0
        check("probe: a click gives up after its timeout",
              got is None and took < 0.6, (got, f"{took:.2f}s"))
        probe.close()
        settle(probe)
    finally:
        gate.set()
        lp.kind, lp.drive_type, lp.SLOW_S, lp.FRESH_S = saved


def test_terminal_link_underline():
    """Every clickable URL/path on the visible screen is scanned + underlined
    (not just the hovered one), so links stand out in the body text; the scan
    is content-guarded (no rescan when nothing changed); hover reads the cached
    spans; plain words are pre-filtered out (no filesystem stat)."""
    import os
    import tempfile
    from PySide6.QtWidgets import QApplication
    from app.widgets.terminal_view import TerminalView
    QApplication.instance() or QApplication([])

    base = tempfile.mkdtemp(prefix="aihive_ul_")
    os.makedirs(os.path.join(base, "app", "widgets"), exist_ok=True)
    open(os.path.join(base, "app", "widgets", "sidebar.py"), "w").close()

    tv = TerminalView(rows=6, cols=90)
    tv.resize(820, 220)
    tv.set_base_dir(base)
    tv.feed("See https://example.com and app/widgets/sidebar.py here\r\n")
    _settle_links(tv)   # paint -> content-guarded rescan, then the answers

    hist, off = tv._view_state()
    tokens = ["".join(tv._visible_line(r, hist, off)[i].data
                      for i in range(c0, c1 + 1))
              for (r, c0, c1) in tv._link_spans]
    check("underline: both a URL and a relative path are scanned as links",
          any(t.startswith("https://example.com") for t in tokens)
          and any(t.endswith("sidebar.py") for t in tokens)
          and len(tv._link_spans) == 2)
    check("underline: plain words are pre-filtered (no fs stat)",
          not tv._maybe_link("here") and not tv._maybe_link("and"))

    # the scan is content-guarded: same content -> same cached span object
    sig_before = tv._link_sig
    spans_obj = tv._link_spans
    tv.grab()
    check("underline: no rescan when the screen content is unchanged",
          tv._link_sig == sig_before and tv._link_spans is spans_obj)

    # hover reads the cached spans (no filesystem work): a cell inside a link
    # resolves to its span; a blank cell resolves to nothing
    r, c0, c1 = tv._link_spans[0]
    check("underline: _span_at finds the link under a cell", tv._span_at(r, c0) == (c0, c1))
    check("underline: _span_at is None off any link", tv._span_at(r, c1 + 1) is None)

    # new content re-scans (the URL is gone, so no links remain)
    tv.feed("\x1b[2J\x1b[Hjust plain text now\r\n")
    tv.grab()
    check("underline: rescans when content changes (links cleared)",
          tv._link_spans == [])

    # the underline covers what a click opens: not wrapping brackets, not
    # the sentence's period
    tv.feed("\x1b[2J\x1b[Hlive at (https://x.app). and www.y.com.\r\n")
    tv.grab()
    hist, off = tv._view_state()
    tokens = ["".join(tv._visible_line(r, hist, off)[i].data
                      for i in range(c0, c1 + 1))
              for (r, c0, c1) in tv._link_spans]
    check("underline: a URL's wrapping parens and period aren't underlined",
          tokens == ["https://x.app", "www.y.com"], tokens)
    tv.deleteLater()


def test_ansi():
    """The line-console SGR parser colors text, carries an escape split
    across reads, strips OSC titles, and recovers from an OSC that never
    ends instead of swallowing the rest of the stream."""
    from app.ansi_parser import AnsiSgrParser

    p = AnsiSgrParser()
    segs = p.feed("\x1b[31mred\x1b[0m plain")
    check("ansi: SGR color applied",
          len(segs) == 2 and segs[0][0].fg is not None and segs[1][0].fg is None,
          segs)

    p = AnsiSgrParser()
    a = p.feed("start\x1b[3")      # escape split across chunks
    b = p.feed("2mgreen")
    check("ansi: partial escape carried across chunks",
          "".join(t for _, t in a) == "start"
          and "".join(t for _, t in b) == "green"
          and b[0][0].fg is not None, (a, b))

    p = AnsiSgrParser()
    segs = p.feed("\x1b]0;window title\x07visible")
    check("ansi: OSC stripped", "".join(t for _, t in segs) == "visible", segs)

    p = AnsiSgrParser()
    p.feed("\x1b[38;5;196m")
    segs = p.feed("bright")
    check("ansi: 256-color mode", segs and segs[0][0].fg == "#ff0000", segs)

    # regression: an unterminated OSC must not swallow the stream forever
    p = AnsiSgrParser()
    p.feed("\x1b]0;title-that-never-terminates")
    for _ in range(30):
        p.feed("x" * 500)  # would grow the carry unboundedly if uncapped
    segs = p.feed("recovered")
    check("ansi: unterminated OSC recovers (carry capped)",
          any("recovered" in t for _, t in segs), segs[-1:])


def test_terminal_keys():
    """A focused terminal sends each key as the VT bytes the child expects,
    keeps Tab for itself, and layers editor shortcuts on top: Ctrl+A
    highlights the input box (never the transcript above it), Backspace,
    typing, Ctrl+C and Ctrl+X act on that highlight, and with nothing
    selected Ctrl+C is still the interrupt."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    from app.widgets.terminal_view import TerminalView

    QApplication.instance() or QApplication([])
    view = TerminalView(rows=24, cols=80)

    K = Qt.Key
    cases = {
        # (key, ctrl, shift, alt, text) -> expected VT bytes
        "Shift+Tab cycles modes (CSI Z)": ((K.Key_Backtab, False, True, False, ""), "\x1b[Z"),
        "Tab completes": ((K.Key_Tab, False, False, False, "\t"), "\t"),
        "Ctrl+C interrupts": ((K.Key_C, True, False, False, ""), "\x03"),
        "Ctrl+R reverse-search": ((K.Key_R, True, False, False, ""), "\x12"),
        "Ctrl+D EOF": ((K.Key_D, True, False, False, ""), "\x04"),
        "Escape": ((K.Key_Escape, False, False, False, ""), "\x1b"),
        "Enter submits": ((K.Key_Return, False, False, False, "\r"), "\r"),
        "Shift+Enter newlines": ((K.Key_Return, False, True, False, "\r"), "\x1b\r"),
        "Ctrl+Enter newlines": ((K.Key_Return, True, False, False, ""), "\n"),
        "Up arrow": ((K.Key_Up, False, False, False, ""), "\x1b[A"),
        "Ctrl+Left word-jump": ((K.Key_Left, True, False, False, ""), "\x1b[1;5D"),
        "Alt+key sends meta": ((K.Key_B, False, False, True, "b"), "\x1bb"),
        "plain letter": ((K.Key_A, False, False, False, "a"), "a"),
    }
    for name, (args, expected) in cases.items():
        got = view._sequence_for(*args)
        check(f"keys: {name}", got == expected, f"got {got!r}, want {expected!r}")

    check("keys: terminal refuses focus traversal (owns Tab)",
          view.focusNextPrevChild(True) is False)

    # Windows-editor shortcuts: Ctrl+A highlights the input line (Backspace/Del
    # clears it), Ctrl+Shift+A selects all, Ctrl+C smart-copies, and Ctrl+C with
    # no selection still sends the interrupt.
    from PySide6.QtCore import QEvent
    from PySide6.QtGui import QGuiApplication, QKeyEvent

    def press(k, ctrl=False, shift=False):
        mods = Qt.KeyboardModifier.NoModifier
        if ctrl:
            mods |= Qt.KeyboardModifier.ControlModifier
        if shift:
            mods |= Qt.KeyboardModifier.ShiftModifier
        view.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, k, mods, ""))

    # Claude's input box opens with a '>' prompt, and transcript can butt right
    # against it (no blank line). Ctrl+A must stop AT the prompt row, never
    # climb into the transcript above -- the over-highlight regression.
    view.feed("recap line one\r\nrecap line two\r\n> my prompt")
    sent = []
    view.keyInput.connect(sent.append)
    press(K.Key_A, ctrl=True)
    check("keys: Ctrl+A highlights the input line",
          view.selected_text() == "my prompt", view.selected_text())
    check("keys: Ctrl+A stops at the '>' prompt, not the transcript above",
          "recap" not in view.selected_text(), view.selected_text())
    check("keys: Ctrl+A is visual-only (nothing to the pty)", sent == [], sent)
    press(K.Key_Backspace)
    check("keys: Backspace on the highlight Backspaces the whole input box",
          sent == ["\x7f" * len("my prompt")], sent)
    check("keys: clearing drops the highlight", view.selected_text() == "")
    view.feed("\r\x1b[2K> ")            # Claude draws the cleared prompt
    sent.clear()
    press(K.Key_Backspace)
    check("keys: plain Backspace (no highlight) forwards to the child (0x7f)",
          sent == ["\x7f"], sent)

    # Typing a printable character over the Ctrl+A highlight REPLACES the input,
    # like any editor: the whole input box is Backspaced away THEN the typed
    # character is sent, so it becomes the fresh input rather than appending.
    # Not the double-Esc clear: measured live, Claude read "\x1b\x1b" with "x"
    # right behind it as Escape plus Alt+x, and behind an open '@' menu the
    # first Escape only closed the menu.
    def type_char(ch):
        view.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, K.Key_X,
                                     Qt.KeyboardModifier.NoModifier, ch))
    view.feed("recap line one\r\n> my prompt")
    press(K.Key_A, ctrl=True)
    check("keys: Ctrl+A re-highlights the input", view.selected_text() == "my prompt")
    sent.clear()
    type_char("x")
    check("keys: typing over the highlight Backspaces the box then sends "
          "the char", sent == ["\x7f" * len("my prompt"), "x"], sent)
    check("keys: typing over the highlight drops the highlight",
          view.selected_text() == "")

    # a box the view can't map (here _delete_selection refuses) falls back
    # to Claude's double-Esc clear
    view.feed("\r\x1b[2K> my prompt")
    press(K.Key_A, ctrl=True)
    sent.clear()
    view._delete_selection = lambda *a: False
    press(K.Key_Backspace)
    del view._delete_selection
    check("keys: an unmappable box falls back to the double-Esc clear",
          sent == ["\x1b\x1b"], sent)

    # after a double-Esc clear, the next keys wait until Claude has drawn
    # the empty box, then go out in order
    type_char("x")
    type_char("y")
    check("keys: keys right after the clear are held",
          sent == ["\x1b\x1b"], sent)
    view.feed("\r\x1b[2K> ")            # Claude draws the cleared prompt
    check("keys: the held chars go out in order once the box is empty",
          sent == ["\x1b\x1b", "x", "y"], sent)
    sent.clear()
    type_char("z")
    check("keys: after the release, typing goes straight out",
          sent == ["z"], sent)

    # a clear Claude never draws holds the keys CLEAR_HOLD_MS at most, then
    # sends them anyway: a key that lands after the old prompt beats a lost one
    view.feed("\r\x1b[2K> stuck")
    sent.clear()
    view._clear_prompt()
    type_char("q")
    view.feed("\r\x1b[2K> stuck")       # redrawn, still not empty
    check("keys: a prompt that is not empty yet keeps holding",
          sent == ["\x1b\x1b"], sent)
    view._hold_timer.timeout.emit()
    check("keys: the hold's ceiling releases the held key",
          sent == ["\x1b\x1b", "q"], sent)

    # a navigation key over the highlight only collapses it -- no clear, no char
    press(K.Key_A, ctrl=True)
    sent.clear()
    press(K.Key_Left)
    check("keys: arrow over the highlight collapses it without clearing",
          "\x1b\x1b" not in sent and view.selected_text() == "", sent)

    # Ctrl+C over the Ctrl+A highlight COPIES the input rather than falling
    # through to the 0x03 interrupt (which cleared the child's input -- the
    # reported "Ctrl+C deletes my text instead of copying" bug).
    view.feed("recap\r\n> copy me")
    press(K.Key_A, ctrl=True)
    check("keys: Ctrl+A re-highlights for the copy case",
          view.selected_text() == "copy me", view.selected_text())
    sent.clear()
    QGuiApplication.clipboard().clear()
    press(K.Key_C, ctrl=True)
    check("keys: Ctrl+C over the highlight copies it",
          QGuiApplication.clipboard().text() == "copy me",
          QGuiApplication.clipboard().text())
    check("keys: Ctrl+C over the highlight sends NO interrupt (no 0x03)",
          "\x03" not in sent, sent)
    check("keys: Ctrl+C over the highlight drops the highlight",
          view.selected_text() == "")

    # Ctrl+X over the highlight copies too, THEN empties the child's input box
    # (Backspaces, as Backspace on the highlight does) -- a cut.
    view.feed("recap\r\n> cut me")
    press(K.Key_A, ctrl=True)
    sent.clear()
    QGuiApplication.clipboard().clear()
    press(K.Key_X, ctrl=True)
    check("keys: Ctrl+X over the highlight copies it",
          QGuiApplication.clipboard().text() == "cut me",
          QGuiApplication.clipboard().text())
    check("keys: Ctrl+X over the highlight empties the input box",
          sent == ["\x7f" * len("cut me")], sent)

    # a multi-line prompt (the '>' first line + continuation) highlights in full
    # but still excludes the output above it
    mv = TerminalView(rows=24, cols=80)
    mv.feed("output above\r\n> line one\r\nline two")
    mv.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, K.Key_A,
                               Qt.KeyboardModifier.ControlModifier, ""))
    msel = mv.selected_text()
    check("keys: Ctrl+A spans a multi-line prompt",
          "line one" in msel and "line two" in msel and "\n" in msel, msel)
    check("keys: multi-line Ctrl+A excludes the output above",
          "output above" not in msel, msel)

    # Ctrl+Shift+A selects all; Ctrl+C then copies it and sends nothing to pty
    sent.clear()
    press(K.Key_A, ctrl=True, shift=True)
    check("keys: Ctrl+Shift+A selects all (incl. transcript)",
          "recap line one" in view.selected_text(), view.selected_text())
    check("keys: Ctrl+Shift+A sends nothing to the pty", sent == [], sent)
    sent.clear()
    QGuiApplication.clipboard().clear()
    press(K.Key_C, ctrl=True)
    check("keys: Ctrl+C copies the selection",
          "recap line one" in QGuiApplication.clipboard().text(),
          QGuiApplication.clipboard().text())
    check("keys: Ctrl+C-copy sends nothing to the pty", sent == [], sent)
    check("keys: Ctrl+C clears selection so next Ctrl+C interrupts",
          view.selected_text() == "")

    # with the selection gone, Ctrl+C is the interrupt again
    sent.clear()
    press(K.Key_C, ctrl=True)
    check("keys: Ctrl+C with no selection interrupts (0x03)",
          sent == ["\x03"], sent)


def test_terminal_input_method():
    """Win+V and Win+. panels read keys through the input context, which Qt
    detaches from a focused widget that has no input method. The terminal
    must keep it, place the panel at its cursor and type committed text."""
    from PySide6.QtCore import QRect, Qt
    from PySide6.QtGui import QInputMethodEvent
    from PySide6.QtWidgets import QApplication

    from app.widgets.terminal_view import TerminalView

    QApplication.instance() or QApplication([])
    view = TerminalView(rows=6, cols=40)
    sent = []
    view.keyInput.connect(sent.append)

    check("ime: terminal enables the input method",
          view.testAttribute(Qt.WidgetAttribute.WA_InputMethodEnabled))
    check("ime: query reports enabled",
          view.inputMethodQuery(Qt.InputMethodQuery.ImEnabled) is True)

    view.feed("one\r\ntwo> ab")
    x0, y0, x1, y1 = view.cell_bounds(view.screen.cursor.x,
                                      view.screen.cursor.y)
    got = view.inputMethodQuery(Qt.InputMethodQuery.ImCursorRectangle)
    check("ime: popup anchors at the cursor cell",
          got == QRect(x0, y0, x1 - x0, y1 - y0), f"got {got}")

    view.inputMethodEvent(QInputMethodEvent("に", []))  # preedit only
    check("ime: preedit sends nothing", sent == [], f"sent {sent!r}")
    check("ime: the composition is kept for drawing", view._preedit == "に",
          repr(view._preedit))
    ev = QInputMethodEvent()
    ev.setCommitString("\U0001F600")
    view.inputMethodEvent(ev)
    check("ime: committed text is typed", sent == ["\U0001F600"],
          f"sent {sent!r}")
    check("ime: a commit ends the composition", view._preedit == "",
          repr(view._preedit))

    # a commit with a line break must not reach Claude as Enter
    sent.clear()
    view.feed("\x1b[?2004h")
    ev = QInputMethodEvent()
    ev.setCommitString("one\ntwo")
    view.inputMethodEvent(ev)
    check("ime: a multi-line commit goes as a bracketed paste",
          sent == ["\x1b[200~one\rtwo\x1b[201~"], f"sent {sent!r}")

    # Qt keeps the rectangle it read at focus-in; a repaint after the cursor
    # moved must hand it the new one
    view.hasFocus = lambda: True
    view.grab()
    first = view._im_rect
    view.feed("\r\nthree")
    view.grab()
    check("ime: a repaint tells Qt the cursor moved",
          first is not None and view._im_rect != first
          and view._im_rect == view.inputMethodQuery(
              Qt.InputMethodQuery.ImCursorRectangle),
          f"{first} -> {view._im_rect}")

    # the composition is drawn at the cursor while it is in progress
    plain = view.grab().toImage()
    view.inputMethodEvent(QInputMethodEvent("にほん", []))
    drawn = view.grab().toImage()
    check("ime: a composition in progress is drawn", drawn != plain)


def test_terminal_ime_anchor():
    """Win+V opened in the screen's bottom-right corner over a terminal: Qt
    tells the Windows IME where the cursor is only during a composition. A
    focused repaint must hand it the cursor cell in window pixels, again
    when the card moves inside the window, and leave a composition to Qt."""
    from PySide6.QtWidgets import QApplication, QWidget

    from app import ime_anchor
    from app.widgets import terminal_view as tv_mod
    from app.widgets.terminal_view import TerminalView

    QApplication.instance() or QApplication([])
    check("ime-anchor: a window without an IME context is a no-op",
          ime_anchor.place(0, 1, 2, 3, 4) is False)

    top = QWidget()
    top.resize(800, 500)
    view = TerminalView(rows=6, cols=40, parent=top)
    view.setGeometry(30, 40, 500, 300)
    top.winId()
    calls = []
    real_place = tv_mod.ime_anchor.place
    tv_mod.ime_anchor.place = lambda *a: calls.append(a) or True
    try:
        view._ime_native = True
        view.hasFocus = lambda: True
        view.feed("one\r\ntwo> ab")
        view.grab()
        x0, y0, x1, y1 = view.cell_bounds(view.screen.cursor.x,
                                          view.screen.cursor.y)
        dpr = top.windowHandle().devicePixelRatio()
        want = (int(top.winId()), round((30 + x0) * dpr),
                round((40 + y0) * dpr), round((30 + x1) * dpr),
                round((40 + y1) * dpr))
        check("ime-anchor: a focused repaint anchors the IME at the cursor",
              calls == [want], f"{calls} want {want}")

        calls.clear()
        view.grab()
        check("ime-anchor: an unmoved cursor is not re-sent", calls == [],
              calls)

        view.move(130, 40)
        view.grab()
        check("ime-anchor: a moved card re-anchors in window pixels",
              len(calls) == 1 and calls[0][1] == round((130 + x0) * dpr),
              calls)

        calls.clear()
        view._preedit = "に"
        view.feed("\r\nthree")
        view.grab()
        check("ime-anchor: a composition in progress is left to Qt",
              calls == [], calls)
        view._preedit = ""

        view._ime_native = False
        view.feed("\r\nfour")
        view.grab()
        check("ime-anchor: no Windows IME, no call", calls == [], calls)
    finally:
        tv_mod.ime_anchor.place = real_place
        top.deleteLater()

    # Scrolling the card grid moves an ancestor, and Qt scrolls the pixels
    # without repainting the view, so the move itself must re-anchor.
    from PySide6.QtCore import QEvent
    from PySide6.QtGui import QFocusEvent

    top = QWidget()
    top.resize(800, 500)
    host = QWidget(top)
    host.setGeometry(0, 0, 800, 900)
    view = TerminalView(rows=6, cols=40, parent=host)
    view.setGeometry(30, 40, 500, 300)
    top.show()  # Qt holds a hidden widget's move event until it is shown
    QApplication.processEvents()
    calls = []
    tv_mod.ime_anchor.place = lambda *a: calls.append(a) or True
    try:
        view._ime_native = True
        view.hasFocus = lambda: True
        view.focusInEvent(QFocusEvent(QEvent.Type.FocusIn))
        view.feed("ready> ")
        view.grab()
        dpr = top.windowHandle().devicePixelRatio()
        y0 = view.cell_bounds(view.screen.cursor.x, view.screen.cursor.y)[1]
        calls.clear()
        host.move(0, -300)  # a scroll, no repaint
        check("ime-anchor: scrolling the grid re-anchors without a repaint",
              len(calls) == 1 and calls[0][2] == round((40 - 300 + y0) * dpr),
              calls)
        view.focusOutEvent(QFocusEvent(QEvent.Type.FocusOut))
        calls.clear()
        host.move(0, -100)
        check("ime-anchor: an unfocused view stops watching for moves",
              calls == [] and view._ime_watched == [], calls)
    finally:
        tv_mod.ime_anchor.place = real_place
        top.deleteLater()


def test_terminal_image_paste():
    """A clipboard image is spilled to a temp PNG and its path is pasted.

    Native-Windows Claude can't take a raw clipboard image; it reads images by
    path. So pasting an image must write a file and paste the path, while a
    text clipboard still pastes text unchanged."""
    import os

    from PySide6.QtGui import QGuiApplication, QImage
    from PySide6.QtWidgets import QApplication

    from app.widgets.terminal_view import TerminalView

    QApplication.instance() or QApplication([])
    v = TerminalView(rows=10, cols=40)

    img = QImage(4, 4, QImage.Format.Format_RGB32)
    img.fill(0xFFFF0000)
    QGuiApplication.clipboard().setImage(img)
    if not QGuiApplication.clipboard().mimeData().hasImage():
        skip('image-paste', 'offscreen clipboard has no image support')
        return

    sent = []
    v.keyInput.connect(sent.append)
    v.paste_clipboard()
    check("image-paste: emitted exactly one paste", len(sent) == 1, sent)
    pasted = sent[0].strip('"') if sent else ""
    check("image-paste: pasted a .png path", pasted.lower().endswith(".png"), pasted)
    check("image-paste: the PNG was actually written on disk",
          os.path.isfile(pasted), pasted)
    check("image-paste: file lands in the aihive-paste temp dir",
          "aihive-paste" in pasted, pasted)

    # a text clipboard still pastes text, never a file path
    QGuiApplication.clipboard().setText("plain text")
    sent.clear()
    v.paste_clipboard()
    check("image-paste: text clipboard still pastes text",
          sent == ["plain text"], sent)

    try:
        os.remove(pasted)
    except OSError:
        pass


def test_terminal_mouse_words_links():
    """Double-click selects a whitespace-delimited word. A URL or an existing
    file under the pointer is a link: hovering it shows a hand, Ctrl+click
    or a middle click opens it, a plain click places the caret instead (by
    arrow keys, never past the input's end or off its rows)."""
    import os

    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtWidgets import QApplication

    from app.widgets.terminal_view import (CELL_PAD_X, CELL_PAD_Y,
                                            TerminalView)

    QApplication.instance() or QApplication([])
    v = TerminalView(rows=10, cols=80)
    v.feed("the quick brown fox")

    # a double-click selects the word under it, ready for Ctrl+C
    def pos(row, col):
        return QPointF(CELL_PAD_X + (col + 0.5) * v._cell_w,
                       CELL_PAD_Y + (row + 0.5) * v._cell_h)

    def dbl(col):
        v.mouseDoubleClickEvent(QMouseEvent(
            QEvent.Type.MouseButtonDblClick, pos(0, col),
            Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier))
    dbl(11)
    check("mouse: double-click selects the word", v.selected_text() == "brown",
          v.selected_text())

    # link classification
    check("mouse: https URL classified", v._classify_link("https://example.com/x")
          == ("url", "https://example.com/x"))
    check("mouse: www URL gets an http scheme",
          v._classify_link("www.example.com/y") == ("url", "http://www.example.com/y"))
    check("mouse: wrapping paren/comma stripped from a URL",
          v._classify_link("(https://example.com),")[1] == "https://example.com")
    check("mouse: a sentence-ending period is not part of a URL",
          v._classify_link("https://adhd-tracker-kappa.vercel.app.")
          == ("url", "https://adhd-tracker-kappa.vercel.app"))
    check("mouse: trailing punctuation after a URL path is dropped",
          v._classify_link("https://example.com/a/b?).")
          == ("url", "https://example.com/a/b"))
    check("mouse: a www URL loses its sentence period",
          v._classify_link("www.example.com.") == ("url", "http://www.example.com"))
    check("mouse: a paren the URL opened stays",
          v._classify_link("https://en.wikipedia.org/wiki/Python_(lang).")
          == ("url", "https://en.wikipedia.org/wiki/Python_(lang)"))
    check("mouse: a paren-wrapped URL with a paren of its own",
          v._classify_link("(https://en.wikipedia.org/wiki/Foo_(bar))")
          == ("url", "https://en.wikipedia.org/wiki/Foo_(bar)"))
    check("mouse: dots inside a URL stay",
          v._classify_link("https://example.com/v1.2/x.html")
          == ("url", "https://example.com/v1.2/x.html"))
    check("mouse: a bare word is not a link", v._classify_link("brown") is None)
    check("mouse: a relative path is not opened (no base dir)",
          v._classify_link("app/foo.py") is None)

    this = os.path.abspath(__file__)
    check("mouse: an existing absolute file is classified",
          v._classify_link(this) == ("file", this), v._classify_link(this))
    check("mouse: a file:line[:col] suffix is stripped",
          v._classify_link(this + ":42:7") == ("file", this))
    check("mouse: a nonexistent absolute path is None",
          v._classify_link(os.path.join(os.path.dirname(this), "nope_xyz.zzz")) is None)

    # _link_at reads the token straight off the painted line
    v2 = TerminalView(rows=6, cols=80)
    v2.feed("see https://example.com/docs for details")
    v2.grab()   # paint once so the full-screen link scan caches the spans
    check("mouse: _link_at picks up the URL under the pointer",
          v2._link_at(0, 8) == ("url", "https://example.com/docs"), v2._link_at(0, 8))

    # every link is underlined (scanned up front); hover reads the cached span
    check("mouse: _span_at spans the scanned URL",
          v2._span_at(0, 8) == (4, 27), v2._span_at(0, 8))
    check("mouse: _span_at is None over plain text",
          v2._span_at(0, 30) is None, v2._span_at(0, 30))

    def move(view, row, col):
        p = QPointF(CELL_PAD_X + (col + 0.5) * view._cell_w,
                    CELL_PAD_Y + (row + 0.5) * view._cell_h)
        view.mouseMoveEvent(QMouseEvent(
            QEvent.Type.MouseMove, p, Qt.MouseButton.NoButton,
            Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier))

    move(v2, 0, 8)  # over the URL
    check("mouse: hovering a link sets the hover span",
          v2._hover_link == ((0, 4, 27),), v2._hover_link)
    check("mouse: hovering a link shows the hand cursor",
          v2.cursor().shape() == Qt.CursorShape.PointingHandCursor)
    move(v2, 0, 30)  # over plain text
    check("mouse: leaving a link clears the hover", v2._hover_link is None)
    check("mouse: cursor reverts to I-beam off a link",
          v2.cursor().shape() == Qt.CursorShape.IBeamCursor)

    # Ctrl+left-click a link opens it (route to _open_target, without actually
    # launching a browser); a plain left-click selects instead of opening
    opened = []
    v2._open_target = opened.append

    def click(row, col, ctrl=False, button=Qt.MouseButton.LeftButton):
        p = QPointF(CELL_PAD_X + (col + 0.5) * v2._cell_w,
                    CELL_PAD_Y + (row + 0.5) * v2._cell_h)
        mods = (Qt.KeyboardModifier.ControlModifier if ctrl
                else Qt.KeyboardModifier.NoModifier)
        v2.mousePressEvent(QMouseEvent(QEvent.Type.MouseButtonPress, p,
                                       button, button, mods))

    click(0, 8, ctrl=True)  # Ctrl+left-click ON the URL
    check("mouse: Ctrl+click opens the link under the pointer",
          opened == [("url", "https://example.com/docs")], opened)
    opened.clear()
    click(0, 8, ctrl=False)  # plain left-click does NOT open
    check("mouse: plain left-click does not open a link", opened == [], opened)
    opened.clear()
    click(0, 30, ctrl=True)  # Ctrl+click on plain text -> nothing to open
    check("mouse: Ctrl+click off a link opens nothing", opened == [], opened)
    opened.clear()
    click(0, 8, button=Qt.MouseButton.MiddleButton)  # middle-click still works
    check("mouse: middle-click still opens the link",
          opened == [("url", "https://example.com/docs")], opened)

    # plain left-click places the caret: send Left/Right arrows to the child so
    # its input cursor lands on the clicked column (exact on the caret's line)
    v3 = TerminalView(rows=6, cols=80)
    v3.feed("hello")                      # child caret ends at column 5, row 0
    moves = []
    v3.keyInput.connect(moves.append)

    def caret_click(row, col):
        p = QPointF(CELL_PAD_X + (col + 0.5) * v3._cell_w,
                    CELL_PAD_Y + (row + 0.5) * v3._cell_h)
        a = (p, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
             Qt.KeyboardModifier.NoModifier)
        v3.mousePressEvent(QMouseEvent(QEvent.Type.MouseButtonPress, *a))
        v3.mouseReleaseEvent(QMouseEvent(QEvent.Type.MouseButtonRelease, *a))

    caret_click(0, 2)   # 3 columns left of the caret
    check("mouse: click left of the caret sends Left arrows",
          moves == ["\x1b[D" * 3], moves)
    moves.clear()
    v3.feed("\x1b[1;3H")  # the pty is inert in-test: move its caret to col 2
    caret_click(0, 4)   # 2 columns right of the caret
    check("mouse: click right of the caret sends Right arrows",
          moves == ["\x1b[C" * 2], moves)
    moves.clear()
    # past the text's end: Right only up to it, so a click can't spill onto
    # the next line of a multi-line prompt
    caret_click(0, 7)
    check("mouse: click past the text's end stops at its end",
          moves == ["\x1b[C" * 3], moves)
    moves.clear()
    caret_click(3, 4)   # a row that isn't the caret's line
    check("mouse: click off the caret's line never nudges it", moves == [], moves)
    moves.clear()
    caret_click(0, 2)   # exactly on the caret -> nothing to send
    check("mouse: click on the caret sends nothing", moves == [], moves)

    # Multi-line prompt: clicking a DIFFERENT line of the input box repositions
    # the caret best-effort -- Up/Down to the row, then Left/Right to the
    # predicted landing column. Previously any off-caret-row click did nothing.
    v4 = TerminalView(rows=8, cols=80)
    v4.feed("> line one\r\nline two")   # prompt row 0, caret row 1 col 8
    m2 = []
    v4.keyInput.connect(m2.append)

    def caret_click4(row, col):
        p = QPointF(CELL_PAD_X + (col + 0.5) * v4._cell_w,
                    CELL_PAD_Y + (row + 0.5) * v4._cell_h)
        a = (p, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
             Qt.KeyboardModifier.NoModifier)
        v4.mousePressEvent(QMouseEvent(QEvent.Type.MouseButtonPress, *a))
        v4.mouseReleaseEvent(QMouseEvent(QEvent.Type.MouseButtonRelease, *a))

    caret_click4(0, 2)   # up one row (caret col 8 -> land col 8), left to col 2
    check("mouse: click a line above moves up then left",
          m2 == ["\x1b[A", "\x1b[D" * 6], m2)
    m2.clear()
    caret_click4(0, 40)  # past the row's end -> clamp to line end (col 10)
    check("mouse: click past a line's end clamps to its content",
          m2 == ["\x1b[A", "\x1b[C" * 2], m2)
    m2.clear()
    caret_click4(6, 4)   # a row outside the input box -> untouched
    check("mouse: click outside the input box never nudges the caret",
          m2 == [], m2)
    m2.clear()
    caret_click4(1, 3)   # the caret's own row is still exact (col 8 -> 3)
    check("mouse: click on the caret's own multi-line row stays exact",
          m2 == ["\x1b[D" * 5], m2)

    # moving DOWN a row: put the child's caret on the top line (feed real CUU),
    # then click a lower line of a 3-line prompt.
    v5 = TerminalView(rows=8, cols=80)
    v5.feed("> a\r\nbb\r\nccc\x1b[2A")   # 3 lines, caret pushed up to row 0
    m3 = []
    v5.keyInput.connect(m3.append)
    p = QPointF(CELL_PAD_X + 1.5 * v5._cell_w, CELL_PAD_Y + 2.5 * v5._cell_h)
    a = (p, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
         Qt.KeyboardModifier.NoModifier)
    v5.mousePressEvent(QMouseEvent(QEvent.Type.MouseButtonPress, *a))
    v5.mouseReleaseEvent(QMouseEvent(QEvent.Type.MouseButtonRelease, *a))
    check("mouse: click a line below moves down then corrects the column",
          m3 == ["\x1b[B" * 2, "\x1b[D" * 2], m3)


def test_terminal_mouse_tracking_click():
    """When the child app requested mouse tracking (Claude Code holds it on for
    its whole session), a stationary left CLICK is forwarded as a mouse report so
    the app selects the option under the pointer -- NOT swallowed for local caret
    repositioning, which injected stray arrows into modal menus (AskUserQuestion
    / plan approval) and made the question vanish unanswered. But a DRAG (or a
    double-click) is a local text SELECTION and is never forwarded, so the
    transcript stays copyable even while the child holds mouse tracking on."""
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtWidgets import QApplication

    from app.widgets.terminal_view import (CELL_PAD_X, CELL_PAD_Y,
                                            TerminalView)

    QApplication.instance() or QApplication([])
    v = TerminalView(rows=8, cols=80)
    # the app enables mouse tracking + SGR encoding (exactly what Claude does)
    v.feed("\x1b[?1000h\x1b[?1006h")
    # put selectable text on screen row 3 (1-based row 4): "hello world"
    v.feed("\x1b[4;1Hhello world")

    out = []
    v.keyInput.connect(out.append)

    def pos(row, col):
        return QPointF(CELL_PAD_X + (col + 0.5) * v._cell_w,
                       CELL_PAD_Y + (row + 0.5) * v._cell_h)

    def click(row, col, mods=Qt.KeyboardModifier.NoModifier):
        a = (pos(row, col), Qt.MouseButton.LeftButton,
             Qt.MouseButton.LeftButton, mods)
        v.mousePressEvent(QMouseEvent(QEvent.Type.MouseButtonPress, *a))
        v.mouseReleaseEvent(QMouseEvent(QEvent.Type.MouseButtonRelease, *a))

    # a stationary click at row 3, col 5 -> deferred, then forwarded on release
    # as SGR press+release (1-based coords), no arrows
    click(3, 5)
    check("mouse-track: stationary left-click forwards SGR press+release",
          out == ["\x1b[<0;6;4M", "\x1b[<0;6;4m"], out)
    out.clear()

    # a DRAG selects text locally and forwards NOTHING -- this is the regression
    # guard: forwarding on press used to make every drag a mouse report so the
    # transcript never selected. Press at "hello", drag across it, release.
    a0 = (pos(3, 0), Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
          Qt.KeyboardModifier.NoModifier)
    v.mousePressEvent(QMouseEvent(QEvent.Type.MouseButtonPress, *a0))
    v.mouseMoveEvent(QMouseEvent(
        QEvent.Type.MouseMove, pos(3, 4), Qt.MouseButton.NoButton,
        Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
    v.mouseReleaseEvent(QMouseEvent(
        QEvent.Type.MouseButtonRelease, pos(3, 4), Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
    check("mouse-track: drag selects locally, forwards no report", out == [], out)
    check("mouse-track: drag while tracking still yields a copyable selection",
          v.selected_text() == "hello", repr(v.selected_text()))
    out.clear()

    # a double-click word-selects locally (a selection gesture), forwards nothing
    v.mouseDoubleClickEvent(QMouseEvent(
        QEvent.Type.MouseButtonDblClick, pos(3, 8),
        Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier))
    v.mouseReleaseEvent(QMouseEvent(
        QEvent.Type.MouseButtonRelease, pos(3, 8),
        Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier))
    check("mouse-track: double-click word-selects locally, forwards nothing",
          out == [] and v.selected_text() == "world", (out, v.selected_text()))
    out.clear()

    # Shift is the escape hatch: Shift+click selects locally, forwards nothing
    click(3, 5, mods=Qt.KeyboardModifier.ShiftModifier)
    check("mouse-track: Shift+click selects locally, forwards no report",
          out == [], out)
    out.clear()

    # legacy X10 encoding (no ?1006): press byte = 32+button, release = 32+3
    v2 = TerminalView(rows=8, cols=80)
    v2.feed("\x1b[?1000h")
    out2 = []
    v2.keyInput.connect(out2.append)
    a = (QPointF(CELL_PAD_X + 5.5 * v2._cell_w, CELL_PAD_Y + 3.5 * v2._cell_h),
         Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
         Qt.KeyboardModifier.NoModifier)
    v2.mousePressEvent(QMouseEvent(QEvent.Type.MouseButtonPress, *a))
    v2.mouseReleaseEvent(QMouseEvent(QEvent.Type.MouseButtonRelease, *a))
    check("mouse-track: X10 stationary click forwards press(0) then release(3)",
          out2 == ["\x1b[M" + chr(32) + chr(38) + chr(36),
                   "\x1b[M" + chr(35) + chr(38) + chr(36)], out2)


def test_terminal_click_menu_guard():
    """While the agent waits on an interactive menu (set_waiting_probe), a
    click or a selection edit sends nothing to the child. Claude's classic
    renderer never asks for mouse reports, so a click on an AskUserQuestion
    menu fell through to caret placement, whose arrow and Backspace bytes
    made the question vanish unanswered."""
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtWidgets import QApplication

    from app.widgets.terminal_view import (CELL_PAD_X, CELL_PAD_Y,
                                            TerminalView)

    QApplication.instance() or QApplication([])

    def click(view, row, col):
        p = QPointF(CELL_PAD_X + (col + 0.5) * view._cell_w,
                    CELL_PAD_Y + (row + 0.5) * view._cell_h)
        a = (p, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
             Qt.KeyboardModifier.NoModifier)
        view.mousePressEvent(QMouseEvent(QEvent.Type.MouseButtonPress, *a))
        view.mouseReleaseEvent(QMouseEvent(QEvent.Type.MouseButtonRelease, *a))

    # no mouse tracking (the classic-renderer case): a click 3 columns off the
    # caret normally sends Right arrows -- confirm that still works by default
    # (waiting_probe defaults to "never waiting"), then confirm it stops dead
    # the moment the probe reports an interactive menu is open.
    v = TerminalView(rows=6, cols=80)
    v.feed("hello")   # caret at row 0, col 5
    moves = []
    v.keyInput.connect(moves.append)
    click(v, 0, 2)
    check("click-guard: default probe still allows normal caret placement",
          moves == ["\x1b[D" * 3], moves)
    moves.clear()

    v.set_waiting_probe(lambda: True)
    click(v, 0, 2)
    check("click-guard: a click sends nothing while waiting_probe is True",
          moves == [], moves)
    moves.clear()
    # clicking the exact caret cell (the row Claude parks its cursor on while
    # showing a highlighted menu option) is the scenario that actually
    # corrupted the menu -- must be inert too, not just off-caret clicks
    click(v, 0, 7)
    check("click-guard: a click on the caret's own row is inert while waiting",
          moves == [], moves)
    moves.clear()

    v.set_waiting_probe(lambda: False)
    click(v, 0, 2)
    check("click-guard: caret placement resumes once the probe clears",
          moves == ["\x1b[D" * 3], moves)

    # independent, narrower fix: _input_block_span() now runs before the
    # same-row fast path, so a click on the cursor's own row is rejected when
    # that row is itself BLANK (previously it fired arrows regardless).
    v2 = TerminalView(rows=8, cols=80)
    v2.feed("hello\r\n")   # caret moves to row 1 col 0 -- a blank row
    blanks = []
    v2.keyInput.connect(blanks.append)
    click(v2, 1, 5)
    check("click-guard: a click on the caret's own blank row sends nothing",
          blanks == [], blanks)

    # Backspace over a selection carries its own copy of the guard: it
    # sends real Backspace bytes after moving the caret, so guarding only
    # the caret move would still corrupt the menu with stray deletes
    from PySide6.QtGui import QKeyEvent
    v3 = TerminalView(rows=6, cols=80)
    v3.feed("hello")
    dels = []
    v3.keyInput.connect(dels.append)

    def backspace_over_hell():
        v3._sel_anchor, v3._sel_end = (0, 0), (0, 3)  # select "hell"
        v3.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Backspace,
                                   Qt.KeyboardModifier.NoModifier, ""))
    v3.set_waiting_probe(lambda: True)
    backspace_over_hell()
    check("click-guard: Backspace over a selection sends nothing while waiting",
          dels == [] and v3.selected_text() == "", dels)
    v3.set_waiting_probe(lambda: False)
    backspace_over_hell()
    check("click-guard: ...and deletes it again once the probe clears",
          dels == ["\x1b[D", "\x7f" * 4], dels)


def test_terminal_selection_edit():
    """A mouse selection (double-click word / drag) is editable like an editor
    selection: Backspace/Del deletes it, Ctrl+X cuts it, Ctrl+C copies it.
    Delete/cut drive the child's caret + Backspace, so they act ONLY on a
    selection in the input box; off it the key is swallowed and only the
    selection is dropped. A word stops at the no-break space after Claude's
    prompt glyph."""
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QGuiApplication, QKeyEvent, QMouseEvent
    from PySide6.QtWidgets import QApplication

    from app.widgets.terminal_view import (CELL_PAD_X, CELL_PAD_Y,
                                            TerminalView)

    QApplication.instance() or QApplication([])
    K = Qt.Key

    def dbl(view, row, col):
        p = QPointF(CELL_PAD_X + (col + 0.5) * view._cell_w,
                    CELL_PAD_Y + (row + 0.5) * view._cell_h)
        view.mouseDoubleClickEvent(QMouseEvent(
            QEvent.Type.MouseButtonDblClick, p, Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))

    def press(view, k, ctrl=False, shift=False):
        mods = Qt.KeyboardModifier.NoModifier
        if ctrl:
            mods |= Qt.KeyboardModifier.ControlModifier
        if shift:
            mods |= Qt.KeyboardModifier.ShiftModifier
        view.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, k, mods, ""))

    # "hello world": child caret ends at column 11. Double-click "hello".
    v = TerminalView(rows=6, cols=80)
    v.feed("hello world")
    sent = []
    v.keyInput.connect(sent.append)
    dbl(v, 0, 2)
    check("seledit: double-click selects the word", v.selected_text() == "hello",
          v.selected_text())
    press(v, K.Key_Backspace)
    # caret parks just past the span (col 5): 6 Left arrows from col 11, then
    # Backspace over the 5 selected chars
    check("seledit: Backspace deletes the selection (arrows + backspaces)",
          sent == ["\x1b[D" * 6, "\x7f" * 5], sent)
    check("seledit: deleting drops the selection", v.selected_text() == "")

    # Ctrl+X cuts: the word lands on the clipboard AND is deleted from input
    v2 = TerminalView(rows=6, cols=80)
    v2.feed("hello world")
    sent2 = []
    v2.keyInput.connect(sent2.append)
    QGuiApplication.clipboard().clear()
    dbl(v2, 0, 8)   # "world" (cols 6-10)
    press(v2, K.Key_X, ctrl=True)
    check("seledit: Ctrl+X copies the selection to the clipboard",
          QGuiApplication.clipboard().text() == "world",
          QGuiApplication.clipboard().text())
    # caret parks just past "world" (col 11 == caret): 0 arrows, 5 backspaces
    check("seledit: Ctrl+X deletes the cut span", sent2 == ["\x7f" * 5], sent2)
    check("seledit: Ctrl+X drops the selection", v2.selected_text() == "")

    # Ctrl+X with NOTHING selected falls through to the 0x18 control byte
    sent2.clear()
    press(v2, K.Key_X, ctrl=True)
    check("seledit: Ctrl+X with no selection forwards 0x18",
          sent2 == ["\x18"], sent2)

    # a selection OFF the caret's line can't be edited: the key is swallowed
    # (no child bytes, no caret nudge) and only the selection is dropped
    v3 = TerminalView(rows=6, cols=80)
    v3.feed("aaa\r\nbbb")            # caret now on row 1
    sent3 = []
    v3.keyInput.connect(sent3.append)
    dbl(v3, 0, 1)                    # "aaa" on row 0, not the caret's row
    check("seledit: word on another row is selected", v3.selected_text() == "aaa",
          v3.selected_text())
    press(v3, K.Key_Backspace)
    check("seledit: Backspace off the input line sends nothing", sent3 == [], sent3)
    check("seledit: off-line Backspace still clears the selection",
          v3.selected_text() == "")

    # Claude paints a no-break space after its prompt glyph, and a word
    # used to end only at a plain space: a double-click on the prompt's
    # first word took the glyph too and copied as "\u276f\xa0hello". A
    # Ctrl+Shift+Arrow word step shares the same notion of a word.
    v4 = TerminalView(rows=6, cols=80)
    v4.feed("\u276f\xa0hello world")
    dbl(v4, 0, 3)
    check("seledit: double-click on the prompt's first word selects just it",
          v4.selected_text() == "hello", repr(v4.selected_text()))
    # each direction has its own branch in _word_col: a step left from
    # inside "hello" stops at its first letter, not on the glyph
    check("seledit: a word step left from 'hello' stops at its start",
          v4._word_col(0, 4, -1) == 2, v4._word_col(0, 4, -1))
    # from the caret on the glyph, one word step right lands on the first
    # letter of "hello" (the end cell is selected too), not past the word
    v4 = TerminalView(rows=6, cols=80)
    v4.feed("\u276f\xa0hello world\x1b[1;1H")
    press(v4, K.Key_Right, ctrl=True, shift=True)
    check("seledit: a word step from the prompt glyph stops at the first word",
          v4.selected_text() == "h", repr(v4.selected_text()))


def test_terminal_altgr_and_paste_replace():
    """Two gaps next to typing-over-a-selection. Qt on Windows reports AltGr
    as Ctrl+Alt (measured on a Hungarian layout: AltGr+V is Key_At, both
    modifiers, text "@"), so '@' went to Claude ESC-prefixed as Alt+@ and
    never as '@', and it didn't replace a selection either. And a paste,
    Ctrl+V or the context menu, went in at the caret and left the selection
    (or the Ctrl+A highlight) in place."""
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QGuiApplication, QKeyEvent
    from PySide6.QtWidgets import QApplication

    from app.widgets.terminal_view import TerminalView

    QApplication.instance() or QApplication([])
    K = Qt.Key
    M = Qt.KeyboardModifier
    altgr = M.ControlModifier | M.AltModifier
    clip = QGuiApplication.clipboard()

    def fresh(text="hello world", select=True):
        view = TerminalView(rows=6, cols=80)
        view.feed("\x1b[?2004h" + text)     # bracketed paste, as Claude asks
        if select:
            view._sel_anchor, view._sel_end = (0, 6), (0, 10)   # "world"
        sent = []
        view.keyInput.connect(sent.append)
        return view, sent

    def key(view, k, mods, text=""):
        view.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, k, mods, text))

    v, sent = fresh(select=False)
    key(v, K.Key_At, altgr, "@")
    check("altgr: '@' goes out as '@', not ESC-prefixed", sent == ["@"], sent)

    v, sent = fresh()
    check("altgr: the selection is set", v.selected_text() == "world",
          v.selected_text())
    key(v, K.Key_BraceLeft, altgr, "{")
    check("altgr: an AltGr character replaces the selection",
          sent == ["\x7f" * 5, "{"], sent)
    check("altgr: ...and drops it", v.selected_text() == "")

    v, sent = fresh(select=False)
    key(v, K.Key_Home, altgr)
    check("altgr: Ctrl+Alt with no character keeps its modifiers",
          sent == ["\x1b[1;7H"], sent)

    clip.setText("HI")
    v, sent = fresh()
    key(v, K.Key_V, M.ControlModifier)
    check("paste: Ctrl+V over a selection replaces it",
          sent == ["\x7f" * 5, "\x1b[200~HI\x1b[201~"], sent)
    check("paste: ...and drops it", v.selected_text() == "")

    v, sent = fresh()
    v.paste_clipboard()                 # the context menu's Paste
    check("paste: the menu's Paste replaces a selection too",
          sent == ["\x7f" * 5, "\x1b[200~HI\x1b[201~"], sent)

    clip.setText("")
    v, sent = fresh()
    key(v, K.Key_V, M.ControlModifier)
    check("paste: an empty clipboard deletes nothing and keeps the selection",
          sent == [] and v.selected_text() == "world",
          (sent, v.selected_text()))

    clip.setText("NEW")
    v, sent = fresh("recap\r\n> old prompt", select=False)
    key(v, K.Key_A, M.ControlModifier)
    check("paste: Ctrl+A highlights the prompt",
          v.selected_text() == "old prompt", v.selected_text())
    key(v, K.Key_V, M.ControlModifier)
    check("paste: Ctrl+V over the Ctrl+A highlight Backspaces the box first",
          sent == ["\x7f" * len("old prompt"), "\x1b[200~NEW\x1b[201~"], sent)
    check("paste: ...and drops the highlight", v.selected_text() == "")

    # the caret moved up a row: the highlight and the replace still take the
    # whole box, the row below included
    v, sent = fresh("> line one\r\n  line two\x1b[1;11H", select=False)
    key(v, K.Key_A, M.ControlModifier)
    check("paste: with the caret up, the highlight covers the row below too",
          v.selected_text() == "line one\nline two", v.selected_text())
    key(v, K.Key_V, M.ControlModifier)
    check("paste: ...and the replace Backspaces the whole box",
          sent[-1] == "\x1b[200~NEW\x1b[201~"
          and sent[-2] == "\x7f" * len("line one\nline two"), sent)
    clip.setText("")

    v, sent = fresh("> old prompt", select=False)
    v._clear_prompt()
    key(v, K.Key_X, M.NoModifier, "x")
    v.reset()
    v._hold_timer.timeout.emit()
    check("hold: a reset drops keys held for the old child's prompt",
          sent == ["\x1b\x1b"], sent)


def test_copy_of_input_box_leaves_out_the_prompt():
    """Copying or cutting the whole input box pasted Claude's prompt glyph
    in front of the text ("> my prompt"): the Ctrl+A highlight, like a drag
    from the row's start, begins at column 0. The glyph, its no-break space
    and the indent of the rows below are left out of a selection that
    starts in the box. One that starts above it copies the rows as painted."""
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QGuiApplication, QKeyEvent
    from PySide6.QtWidgets import QApplication

    from app.widgets.terminal_view import TerminalView

    QApplication.instance() or QApplication([])
    K, M = Qt.Key, Qt.KeyboardModifier
    clip = QGuiApplication.clipboard()

    def key(v, k, mods=M.NoModifier):
        v.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, k, mods, ""))

    # Claude 2.1.316's box: "❯" and a no-break space, a two-cell indent
    # under it, a real newline (Shift+Enter) and typed leading blanks
    box = ("● a reply above the box\r\n\r\n"
           "❯\xa0first line\r\n  second line\r\n    indented third")
    for claude in (True, False):
        v = TerminalView(rows=8, cols=60, claude_repaints=claude)
        v.feed(box)
        sent = []
        v.keyInput.connect(sent.append)
        key(v, K.Key_A, M.ControlModifier)
        clip.clear()
        key(v, K.Key_C, M.ControlModifier)
        check(f"copybox: Ctrl+A, Ctrl+C copies just the text (claude={claude})",
              clip.text() == "first line\nsecond line\n  indented third",
              repr(clip.text()))
        key(v, K.Key_A, M.ControlModifier)
        clip.clear()
        key(v, K.Key_X, M.ControlModifier)
        check(f"copybox: Ctrl+X cuts just the text (claude={claude})",
              clip.text() == "first line\nsecond line\n  indented third",
              repr(clip.text()))
        check(f"copybox: ...and still empties the box (claude={claude})",
              bool(sent) and sent[-1].startswith("\x7f"), sent)
        v.deleteLater()

    v = TerminalView(rows=8, cols=60, claude_repaints=True)
    v.feed(box)
    # a drag from the prompt glyph to the end of the box
    v._sel_anchor, v._sel_end = (2, 0), (4, 59)
    check("copybox: a drag over the whole box leaves the glyph out",
          v.selected_text() == "first line\nsecond line\n  indented third",
          repr(v.selected_text()))
    v._sel_anchor, v._sel_end = (2, 0), (2, 6)
    check("copybox: a drag over the glyph and a word copies the word",
          v.selected_text() == "first", repr(v.selected_text()))
    v._sel_anchor, v._sel_end = (0, 0), (4, 59)
    check("copybox: a selection from the transcript keeps the rows as painted",
          v.selected_text().splitlines()[2:3] == ["❯\xa0first line"],
          repr(v.selected_text()))
    # the old '>' prompt and a wrapped row join without the glyph
    v = TerminalView(rows=4, cols=20, claude_repaints=True)
    v.feed("> the quick brown\r\n  foxes jump")
    key(v, K.Key_A, M.ControlModifier)
    check("copybox: a wrapped prompt joins without the '>'",
          v.selected_text() == "the quick brown foxes jump",
          repr(v.selected_text()))
    # scrolled back, the box's rows still map
    v = TerminalView(rows=4, cols=30, claude_repaints=True)
    v.feed("\r\n".join(f"line {i}" for i in range(8)) + "\r\n\r\n> typed")
    v._sel_anchor, v._sel_end = (3, 0), (3, 29)
    v.scroll_by(2)
    check("copybox: a box selection carried by a scroll still drops the glyph",
          v.selected_text() == "typed", repr(v.selected_text()))
    # a '>' with no gap after it is not Claude's prompt
    v = TerminalView(rows=4, cols=30)
    v.feed(">>> print(1)")
    v._sel_anchor, v._sel_end = (0, 0), (0, 29)
    check("copybox: a REPL's '>>>' prompt is copied as painted",
          v.selected_text() == ">>> print(1)", repr(v.selected_text()))
    # a shell card has no input box: a quoted line printed over its
    # prompt, or a Node REPL's '> ', is output and copies as painted
    v = TerminalView(rows=4, cols=30, prompt_box=False)
    v.feed("> tip\r\n    code block\r\nPS C:\\w> ")
    v._sel_anchor, v._sel_end = (0, 0), (1, 29)
    check("copybox: a shell card copies a '> ' line over its prompt as is",
          v.selected_text() == "> tip\n    code block",
          repr(v.selected_text()))
    v = TerminalView(rows=4, cols=30, prompt_box=False)
    v.feed("> 1+1")
    v._sel_anchor, v._sel_end = (0, 0), (0, 29)
    check("copybox: a shell card copies a Node '> ' prompt as is",
          v.selected_text() == "> 1+1", repr(v.selected_text()))


def test_prompt_with_blank_lines():
    """A prompt with blank lines in it is one input box. The bug: the box
    ended at the first blank row, so Ctrl+A took only the caret's row and a
    click on another paragraph did nothing. The screens are the ones Claude
    2.1.358 and codex 0.180.0 draw: a border above and below, the glyph in
    column 0, the rows below indented two cells."""
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QKeyEvent, QMouseEvent
    from PySide6.QtWidgets import QApplication

    from app.widgets.terminal_view import (CELL_PAD_X, CELL_PAD_Y,
                                            TerminalView)

    QApplication.instance() or QApplication([])
    K, M = Qt.Key, Qt.KeyboardModifier
    RULE = "─" * 40
    TEXT = "first para\n\nsecond\n> quoted\n---\n\nlast one"

    def box(glyph, caret, rows=TEXT):
        body = rows.replace("\n", "\r\n  ")
        v = TerminalView(rows=14, cols=40)
        v.feed(f"the reply above\r\n{RULE}\r\n{glyph}{body}\r\n{RULE}\r\n"
               f"  ? for shortcuts\x1b[{caret[0] + 1};{caret[1] + 1}H")
        sent = []
        v.keyInput.connect(sent.append)
        return v, sent

    def key(v, k, mods=M.NoModifier, text=""):
        v.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, k, mods, text))

    def click(v, row, col):
        p = QPointF(CELL_PAD_X + (col + 0.5) * v._cell_w,
                    CELL_PAD_Y + (row + 0.5) * v._cell_h)
        a = (p, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
             M.NoModifier)
        v.mousePressEvent(QMouseEvent(QEvent.Type.MouseButtonPress, *a))
        v.mouseReleaseEvent(QMouseEvent(QEvent.Type.MouseButtonRelease, *a))

    # the box is rows 2 to 8: blank rows 3 and 7, "> quoted" on 5
    for name, glyph in (("claude", "❯\xa0"), ("codex", "› ")):
        for caret in ((8, 10), (2, 2), (5, 4), (3, 2)):
            v, sent = box(glyph, caret)
            key(v, K.Key_A, M.ControlModifier)
            check(f"blank lines: Ctrl+A takes the whole prompt "
                  f"({name}, caret {caret})",
                  v.selected_text() == TEXT, repr(v.selected_text()))
            key(v, K.Key_Backspace)
            check(f"blank lines: ...and Backspace empties all of it "
                  f"({name}, caret {caret})",
                  sent[-1:] == ["\x7f" * len(TEXT)], sent)
            check(f"blank lines: Schedule gets the whole prompt "
                  f"({name}, caret {caret})",
                  v._input_text() == TEXT, repr(v._input_text()))

    v, sent = box("❯\xa0", (8, 10))
    click(v, 2, 5)
    check("blank lines: a click on another paragraph moves the caret there",
          sent == ["\x1b[A" * 6, "\x1b[D" * 5], sent)
    v, sent = box("❯\xa0", (8, 10))
    click(v, 7, 20)
    check("blank lines: a click on a blank line moves the caret onto it",
          sent == ["\x1b[A"], sent)
    v, sent = box("❯\xa0", (8, 10))
    click(v, 0, 3)
    click(v, 10, 3)
    check("blank lines: a click above or below the box does nothing",
          sent == [], sent)

    # Claude goes back to the column an Up/Down run began in, so the run is
    # broken with a Left and a Right before the next vertical move
    v, sent = box("❯\xa0", (8, 10))
    click(v, 7, 20)
    v.feed("\x1b[8;3H")                     # Claude's caret on the blank row
    sent.clear()
    click(v, 2, 5)
    check("blank lines: a second click makes Claude forget the old column",
          sent == ["\x1b[D", "\x1b[C", "\x1b[A" * 5, "\x1b[C" * 3], sent)
    v, sent = box("❯\xa0", (8, 10))
    key(v, K.Key_Up)
    v.feed("\x1b[3;3H")                     # at the very start of the box
    sent.clear()
    click(v, 4, 2)
    check("blank lines: ...at the box's start it goes right first",
          sent == ["\x1b[C", "\x1b[D", "\x1b[B" * 2], sent)

    # a prompt that ends in a newline leaves the caret on a blank last row
    v, sent = box("❯\xa0", (4, 2), "one\n\n")
    key(v, K.Key_A, M.ControlModifier)
    check("blank lines: Ctrl+A works from a blank last row",
          v.selected_text().rstrip("\n") == "one", repr(v.selected_text()))
    key(v, K.Key_Backspace)
    check("blank lines: ...and Backspace takes the newlines too",
          sent == ["\x7f" * len("one\n\n")], sent)

    # a numbered list under the first line is a prompt, not a menu
    v, sent = box("❯\xa0", (4, 8), "do these\n\n1. tests")
    got = []
    v.promptSubmitted.connect(lambda text, line: got.append(text))
    v._note_prompt_submit()
    check("blank lines: a prompt with a numbered list still gets its mark",
          got == ["do these\n\n1. tests"], got)

    # Codex's faint hint is no text of the user's
    v, sent = box("› ", (2, 2), "\x1b[2mAsk Codex to do anything\x1b[0m")
    check("blank lines: Codex's empty box reads as empty",
          v._input_text() == "", repr(v._input_text()))


def test_terminal_selection_typing_replaces():
    """Typing over a double-clicked or dragged word in the input box replaces
    it, as in an editor. The bug: the character went in at the caret and the
    selected text stayed, while Backspace/Del did delete it. A selection the
    view can't delete is dropped and the character still reaches the child."""
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QInputMethodEvent, QKeyEvent, QMouseEvent
    from PySide6.QtWidgets import QApplication

    from app.widgets.terminal_view import (CELL_PAD_X, CELL_PAD_Y,
                                            TerminalView)

    QApplication.instance() or QApplication([])
    K = Qt.Key
    LB = Qt.MouseButton.LeftButton
    NOMOD = Qt.KeyboardModifier.NoModifier

    def pos(view, row, col):
        return QPointF(CELL_PAD_X + (col + 0.5) * view._cell_w,
                       CELL_PAD_Y + (row + 0.5) * view._cell_h)

    def dbl(view, row, col):
        view.mouseDoubleClickEvent(QMouseEvent(
            QEvent.Type.MouseButtonDblClick, pos(view, row, col), LB, LB,
            NOMOD))

    def drag(view, row, c0, c1):
        view.mousePressEvent(QMouseEvent(
            QEvent.Type.MouseButtonPress, pos(view, row, c0), LB, LB, NOMOD))
        view.mouseMoveEvent(QMouseEvent(
            QEvent.Type.MouseMove, pos(view, row, c1), Qt.MouseButton.NoButton,
            LB, NOMOD))
        view.mouseReleaseEvent(QMouseEvent(
            QEvent.Type.MouseButtonRelease, pos(view, row, c1), LB,
            Qt.MouseButton.NoButton, NOMOD))

    def type_key(view, key, text, mods=NOMOD):
        view.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, key, mods, text))

    def fresh(text):
        view = TerminalView(rows=6, cols=80)
        view.feed(text)
        sent = []
        view.keyInput.connect(sent.append)
        return view, sent

    # "hello world", caret at col 11. Double-click "hello" and type "x":
    # 6 Lefts park the caret after "hello", 5 Backspaces delete it, then
    # the "x" goes where it was.
    v, sent = fresh("hello world")
    dbl(v, 0, 2)
    check("seltype: double-click selects the word", v.selected_text() == "hello",
          v.selected_text())
    type_key(v, K.Key_X, "x")
    check("seltype: typing over a double-clicked word replaces it",
          sent == ["\x1b[D" * 6, "\x7f" * 5, "x"], sent)
    check("seltype: typing drops the selection", v.selected_text() == "")
    sent.clear()
    type_key(v, K.Key_Y, "y")
    check("seltype: the next character is plain typing",
          sent == ["y"], sent)

    # a drag over "world" (cols 6-10), with Shift held for a capital: the
    # caret already sits just past it, so no arrows
    v, sent = fresh("hello world")
    drag(v, 0, 6, 10)
    check("seltype: a drag selects the word", v.selected_text() == "world",
          v.selected_text())
    check("seltype: the drag itself sends nothing", sent == [], sent)
    type_key(v, K.Key_W, "W", Qt.KeyboardModifier.ShiftModifier)
    check("seltype: typing over a dragged span replaces it",
          sent == ["\x7f" * 5, "W"], sent)

    # a space is typing too
    v, sent = fresh("hello world")
    dbl(v, 0, 8)
    type_key(v, K.Key_Space, " ")
    check("seltype: a space replaces the selection",
          sent == ["\x7f" * 5, " "], sent)

    # a keyboard selection (Ctrl+Shift+Left) is replaced the same way
    v, sent = fresh("hello world")
    type_key(v, K.Key_Left, "", Qt.KeyboardModifier.ControlModifier
             | Qt.KeyboardModifier.ShiftModifier)
    check("seltype: Ctrl+Shift+Left selects 'world'",
          v.selected_text() == "world", v.selected_text())
    type_key(v, K.Key_Z, "z")
    check("seltype: typing over a keyboard selection replaces it",
          sent == ["\x7f" * 5, "z"], sent)

    # committed IME or emoji-panel text replaces it too
    v, sent = fresh("hello world")
    dbl(v, 0, 2)
    ev = QInputMethodEvent()
    ev.setCommitString("é")
    v.inputMethodEvent(ev)
    check("seltype: an IME commit replaces the selection",
          sent == ["\x1b[D" * 6, "\x7f" * 5, "é"], sent)
    check("seltype: the IME commit drops the selection",
          v.selected_text() == "")

    # a word off the input line can't be deleted: it is dropped and the
    # character goes in at the caret, never swallowed
    v, sent = fresh("aaa\r\nbbb")
    dbl(v, 0, 1)
    check("seltype: word on another row is selected",
          v.selected_text() == "aaa", v.selected_text())
    type_key(v, K.Key_Q, "q")
    check("seltype: typing over an off-line selection only types",
          sent == ["q"], sent)
    check("seltype: the off-line selection is dropped",
          v.selected_text() == "")

    # an open menu: no caret moves or Backspaces, the key still reaches it
    v, sent = fresh("hello world")
    dbl(v, 0, 2)
    v.set_waiting_probe(lambda: True)
    type_key(v, K.Key_1, "1")
    check("seltype: over a waiting menu only the key is sent",
          sent == ["1"], sent)

    # a key that isn't text deletes nothing: Tab still goes to the child
    v, sent = fresh("hello world")
    dbl(v, 0, 2)
    type_key(v, K.Key_Tab, "\t")
    check("seltype: Tab over a selection deletes nothing",
          sent == ["\t"], sent)


def test_terminal_input_editor():
    """Desktop-text-area conveniences layered on the passthrough terminal:
    keyboard text-selection (Shift+Arrow, Ctrl for word) that sends nothing
    to the child, Shift+click extend, triple-click line-select, and
    Backspace over a selection that spans several rows of the input box."""
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QKeyEvent, QMouseEvent
    from PySide6.QtWidgets import QApplication

    from app.widgets.terminal_view import (CELL_PAD_X, CELL_PAD_Y,
                                            TerminalView)

    QApplication.instance() or QApplication([])
    K = Qt.Key

    def press(view, k, ctrl=False, shift=False, text=""):
        mods = Qt.KeyboardModifier.NoModifier
        if ctrl:
            mods |= Qt.KeyboardModifier.ControlModifier
        if shift:
            mods |= Qt.KeyboardModifier.ShiftModifier
        view.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, k, mods, text))

    def pos(row, col):
        return QPointF(CELL_PAD_X + (col + 0.5) * view._cell_w,
                       CELL_PAD_Y + (row + 0.5) * view._cell_h)

    def mpress(view, row, col, shift=False):
        mods = (Qt.KeyboardModifier.ShiftModifier if shift
                else Qt.KeyboardModifier.NoModifier)
        view.mousePressEvent(QMouseEvent(
            QEvent.Type.MouseButtonPress, pos(row, col),
            Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, mods))

    def mdbl(view, row, col):
        view.mouseDoubleClickEvent(QMouseEvent(
            QEvent.Type.MouseButtonDblClick, pos(row, col),
            Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier))

    # --- keyboard selection: Ctrl+Shift+Left word-selects "world", no bytes ---
    view = TerminalView(rows=6, cols=80)
    view.feed("hello world")            # child caret at col 11
    sent = []
    view.keyInput.connect(sent.append)
    press(view, K.Key_Left, ctrl=True, shift=True)
    check("kbdsel: Ctrl+Shift+Left selects the word 'world'",
          view.selected_text() == "world", view.selected_text())
    check("kbdsel: building a selection sends nothing to the child",
          sent == [], sent)
    # a plain (unshifted) arrow collapses the selection, then forwards
    press(view, K.Key_Left)
    check("kbdsel: plain arrow collapses the selection",
          view.selected_text() == "")
    check("kbdsel: the collapsing arrow still forwards to the child",
          sent == ["\x1b[D"], sent)

    # --- Shift+click extends; triple-click selects the whole line -------------
    view = TerminalView(rows=6, cols=80)
    view.feed("hello world")
    mpress(view, 0, 0)                  # anchor at col 0
    mpress(view, 0, 5, shift=True)      # Shift+click extends to col 5
    check("kbdsel: Shift+click extends the selection",
          view.selected_text() == "hello", view.selected_text())

    view = TerminalView(rows=6, cols=80)
    view.feed("aaa bbb ccc")
    mdbl(view, 0, 1)                    # double-click primes the triple
    mpress(view, 0, 1)                  # third press at the same cell
    check("kbdsel: triple-click selects the whole line",
          view.selected_text() == "aaa bbb ccc", view.selected_text())

    # --- multi-row delete inside the input box -------------------------------
    view = TerminalView(rows=6, cols=80)
    view.feed("> line one\r\nline two")  # 2-row input box, caret row1 col8
    out = []
    view.keyInput.connect(out.append)
    view._sel_anchor = (0, 2)            # just after the '> ' prompt
    view._sel_end = (1, 7)              # last char of "line two"
    press(view, K.Key_Backspace)
    # "line one"(8) + one newline + "line two"(8) = 17 backspaces; caret already
    # sits at the selection end (row1 col8) so no arrows are emitted
    check("multidel: multi-row input selection backspaces the whole span",
          out == ["\x7f" * 17], out)

    # a selection that reaches above the input box (an output row) is only
    # dropped: nothing reaches the child
    view = TerminalView(rows=6, cols=80)
    view.feed("output line\r\n> prompt")  # row0 output, row1 input box
    out = []
    view.keyInput.connect(out.append)
    view._sel_anchor = (0, 0)
    view._sel_end = (1, 5)
    press(view, K.Key_Backspace)
    check("multidel: a selection reaching out of the box deletes nothing",
          out == [] and view.selected_text() == "", out)


def test_terminal_empty_input_box():
    """empty_input_then, what Ship finished lanes uses before typing into
    the integrator: it Backspaces the whole input box, calls done once the
    box reads empty, and gives up (failed, with a reason) when it can't map
    the box, the user types, the child restarts or output never settles.
    Claude's faint prompt suggestion counts as an empty box, and the
    erased draft lands on the undo stack."""
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QKeyEvent
    from PySide6.QtWidgets import QApplication

    from app.widgets.terminal_view import TerminalView

    QApplication.instance() or QApplication([])
    K = Qt.Key

    def press(view, k, text=""):
        view.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, k,
                                     Qt.KeyboardModifier.NoModifier, text))

    # empty_input_then (Ship finished lanes): the same Backspaces over the
    # whole box, then a callback once the box reads empty
    def emptying(view, ready=lambda: True):
        got = []
        started = view.empty_input_then(
            lambda: got.append("done"),
            lambda why: got.append("failed:" + why if why else "failed"),
            ready)
        return started, got

    view = TerminalView(rows=6, cols=80)
    view.feed("❯\xa0line one\r\n  line two\x1b[1;5H")   # caret inside row 0
    out = []
    view.keyInput.connect(out.append)
    started, got = emptying(view)
    check("emptybox: a two-row box: Down, Rights to its end, Backspaces",
          started and out == ["\x1b[B", "\x1b[C" * 6, "\x7f" * 17]
          and got == [] and view.is_emptying(), (out, got))
    check("emptybox: one emptying at a time",
          emptying(view)[0] is False and len(out) == 3, out)
    view.feed("\x1b[2J\x1b[H❯\xa0")
    view._empty_step()                  # the settle timer's look
    check("emptybox: the box read empty calls done",
          got == ["done"] and not view.is_emptying(), got)

    # a key of the user's while the box is being cleared ends the clear:
    # the next round would Backspace what they typed after asking for it
    view = TerminalView(rows=6, cols=80)
    view.feed("❯\xa0old draft")
    out = []
    view.keyInput.connect(out.append)
    started, got = emptying(view)
    view._send("\x1b[I")                # a focus report is no typing
    check("emptybox: a focus report leaves the clear running",
          view.is_emptying() and got == [], got)
    press(view, K.Key_X, text="x")
    check("emptybox: a typed key ends it, and the key still goes out",
          got == ["failed:typed"] and not view.is_emptying()
          and out[-1] == "x", (got, out))
    view.feed("\x1b[2J\x1b[H❯\xa0x")
    view._empty_step()
    check("emptybox: ...and no later round erases it",
          out[-1] == "x" and got == ["failed:typed"], (out, got))

    view = TerminalView(rows=6, cols=80)
    view.feed("❯\xa0draft")
    out = []
    view.keyInput.connect(out.append)
    started, got = emptying(view, ready=lambda: False)
    check("emptybox: a child that can't take keys gets none",
          out == [] and got == ["failed"], (out, got))
    view.set_waiting_probe(lambda: True)
    started, got = emptying(view)
    check("emptybox: an open menu over the box can't be mapped",
          out == [] and got == ["failed"], (out, got))
    view = TerminalView(rows=6, cols=80)
    view.feed("❯\xa0")
    out = []
    view.keyInput.connect(out.append)
    started, got = emptying(view)
    check("emptybox: an empty box calls done at once, sending nothing",
          out == [] and got == ["done"] and not view.is_emptying(), (out, got))
    # text filling the box's last row to the edge leaves Claude's caret
    # alone on the blank row below, where _input_text reads nothing
    view = TerminalView(rows=6, cols=20)
    view.feed("❯\xa0" + "a" * 18 + "\r\n")
    out = []
    view.keyInput.connect(out.append)
    started, got = emptying(view)
    check("emptybox: a caret parked under a full row is no empty box",
          view._input_text() == "" and got == [] and out == ["\x7f"],
          (out, got))
    view.feed("\x1b[2J\x1b[H❯\xa0" + "a" * 17)   # back on the box's row
    view._empty_step()
    check("emptybox: ...its one Backspace brings the caret back, then a "
          "round maps the rest", out == ["\x7f", "\x7f" * 17] and got == [],
          (out, got))
    view.feed("\x1b[2J\x1b[H❯\xa0")
    view._empty_step()
    check("emptybox: ...and the empty box calls done", got == ["done"], got)
    view = TerminalView(rows=3, cols=20)
    view.feed("❯\xa0" + "word " * 14)  # taller than the screen: the ❯ row
    out = []                           # is gone, its tail remains
    view.keyInput.connect(out.append)
    started, got = emptying(view)
    check("emptybox: a box whose prompt row scrolled off can't be mapped",
          view._input_text() != "" and out == [] and got == ["failed"],
          (view._input_text(), out, got))

    # a wheel over the card mid-clear scrolls Claude's transcript (it asks
    # for mouse reports) and leaves the box alone: the clear goes on
    from PySide6.QtCore import QPoint
    from PySide6.QtGui import QWheelEvent
    from app.widgets import terminal_view as tv
    view = TerminalView(rows=6, cols=80)
    view.feed("\x1b[?1000h\x1b[?1006h❯\xa0old draft")
    out = []
    view.keyInput.connect(out.append)
    started, got = emptying(view)
    view.wheelEvent(QWheelEvent(QPointF(5, 5), QPointF(5, 5), QPoint(0, 0),
                                QPoint(0, 120), Qt.MouseButton.NoButton,
                                Qt.KeyboardModifier.NoModifier,
                                Qt.ScrollPhase.NoScrollPhase, False))
    check("emptybox: a wheel report goes out and leaves the clear running",
          len(out) == 2 and out[-1].startswith("\x1b[<64;")
          and view.is_emptying() and got == [], (out, got))
    view.feed("\x1b[2J\x1b[H❯\xa0")
    view._empty_step()
    check("emptybox: ...and the box drawn empty still calls done",
          got == ["done"], got)
    # Ctrl+Z brings the erased draft back, as after any other erase
    check("emptybox: the erased draft is on the undo stack",
          view._undo_stack[-1:] == ["old draft"] and view._undo_last == "",
          (view._undo_stack[-1:], view._undo_last))

    # steady output keeps the settle timer from firing: the deadline has
    # a timer of its own
    saved = tv.EMPTY_TIMEOUT_MS
    tv.EMPTY_TIMEOUT_MS = 250
    try:
        view = TerminalView(rows=6, cols=80)
        view.feed("❯\xa0old draft")
        started, got = emptying(view)
        for _ in range(8):              # a spinner redrawing every 60 ms
            view.feed("\x1b[s\x1b[6;1H*\x1b[u")
            pump(60)
    finally:
        tv.EMPTY_TIMEOUT_MS = saved
    check("emptybox: output that never goes quiet still hits the deadline",
          got == ["failed"] and not view.is_emptying(), got)
    view = TerminalView(rows=6, cols=80)
    view.feed("❯\xa0old draft")
    started, got = emptying(view)
    view.reset()
    check("emptybox: a restart ends it as restarted",
          got == ["failed:restarted"] and not view.is_emptying(), got)

    # Claude's prompt suggestion (2.1.327 bytes): its guess at the next
    # prompt, faint behind a caret parked at the box's start. Backspace
    # can't erase it and an emptied box shows it again, so Ship timed out
    # on it; typing over it replaces it, so it counts as an empty box
    suggest = ("\x1b[38;2;153;153;153m❯\xa0\x1b[39m\r\n\x1b[1A\x1b[2C"
               "\x1b[2mopen the PR now with what's done\x1b[22m\x1b[1;3H")
    view = TerminalView(rows=6, cols=80)
    view.feed(suggest)
    out = []
    view.keyInput.connect(out.append)
    started, got = emptying(view)
    check("emptybox: Claude's faint suggestion is an empty box: done at "
          "once, nothing sent", out == [] and got == ["done"]
          and not view.input_box_has_text(), (out, got))
    view = TerminalView(rows=6, cols=80)
    view.feed("❯\xa0old draft")
    out = []
    view.keyInput.connect(out.append)
    started, got = emptying(view)
    view.feed("\x1b[2J\x1b[H" + suggest)    # erased, the suggestion is back
    view._empty_step()
    check("emptybox: a draft erased down to the suggestion calls done",
          len(out) == 1 and got == ["done"], (out, got))
    # the same text drawn plain is typed text: Right accepted the
    # suggestion, or the user typed it and pressed Home
    view = TerminalView(rows=6, cols=80)
    view.feed(suggest + "\x1b[1;3Hopen the PR now with what's done\x1b[1;3H")
    check("emptybox: the suggestion redrawn plain is typed text",
          view.input_box_has_text(), view._input_text())
    view = TerminalView(rows=6, cols=80)
    view.feed(suggest + "\x1b[1;3Hx\x1b[K")   # typed over it
    check("emptybox: a key typed over the suggestion is typed text",
          view.input_box_has_text(), view._input_text())
    view = TerminalView(rows=6, cols=80)
    view.feed("❯\xa0\x1b[38;2;2;2;2mreal draft\x1b[39m\x1b[1;3H")
    check("emptybox: the 2 in a 24-bit colour is not faint",
          view.input_box_has_text(), view._input_text())
    view = TerminalView(rows=6, cols=80)
    view.feed(suggest + "\x1b[1;20H")       # caret inside it: no suggestion
    check("emptybox: faint text with the caret past its start is typed "
          "text", view.input_box_has_text(), view._input_text())
    # faint rides in the cell (code review of the shipping PR): a side
    # table keyed by position missed DECSC/DECRC and text moved by a
    # line delete, and every reader but emptying took the guess as text
    view = TerminalView(rows=6, cols=80)
    view.feed("\x1b7\x1b[5;1H\x1b[2mfooter\x1b8❯\xa0real draft\x1b[1;3H")
    check("emptybox: DECRC brings back the attributes saved before a faint "
          "footer, so the draft after it is typed text",
          view.input_box_has_text(), view._input_text())
    view = TerminalView(rows=6, cols=80)
    view.feed("\x1b[2;3H\x1b[2mopen the PR\x1b[22m\x1b[3;1H❯\xa0open the PR"
              "\x1b[2;1H\x1b[M\x1b[2;3H")
    check("emptybox: plain text a line delete moves onto a faint row's "
          "cells is typed text", view.input_box_has_text(),
          view._input_text())
    view = TerminalView(rows=6, cols=80)
    view.feed("\x1b[2mdim status line\x1b[22m\x1b[1;1H")
    check("emptybox: faint text with no prompt glyph is not a suggestion",
          view.input_box_has_text(), view._input_text())
    view = TerminalView(rows=6, cols=80)
    view.feed(suggest)
    check("emptybox: every reader of the box, undo and Schedule included, "
          "reads the suggestion as no text", view._input_text() == "",
          view._input_text())


def test_terminal_input_undo():
    """Ctrl+Z / Ctrl+Y undo and redo the whole input box, approximately:
    each typed burst snapshots the box, undo Backspaces it and pastes the
    older text. Claude's dim hint in an empty box is never a draft, a box
    Claude didn't draw ('\u203a') falls back to the double-Esc clear, a
    repeated Ctrl+Z before Claude redraws is dropped, and a submit forgets
    the history."""
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QKeyEvent
    from PySide6.QtWidgets import QApplication

    from app.widgets.terminal_view import TerminalView

    QApplication.instance() or QApplication([])
    K = Qt.Key

    def press(view, k, ctrl=False, shift=False, text=""):
        mods = Qt.KeyboardModifier.NoModifier
        if ctrl:
            mods |= Qt.KeyboardModifier.ControlModifier
        if shift:
            mods |= Qt.KeyboardModifier.ShiftModifier
        view.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, k, mods, text))

    view = TerminalView(rows=6, cols=80)
    view.feed("> ")                     # empty prompt
    out = []
    view.keyInput.connect(out.append)
    view.feed("hi")                     # child echoes the typed input -> "> hi"
    view._snapshot_input()              # the debounced burst snapshot fires
    check("undo: a typed burst snapshots the prior (empty) input",
          view._undo_stack == [""] and view._undo_last == "hi",
          (view._undo_stack, view._undo_last))
    press(view, K.Key_Z, ctrl=True)     # undo -> restore ""
    check("undo: Ctrl+Z Backspaces the prompt (empty restore = just that)",
          out == ["\x7f" * len("hi")], out)
    check("undo: undo pushes the current input onto the redo stack",
          view._redo_stack == ["hi"], view._redo_stack)
    view.feed("\r\x1b[2K> ")            # Claude draws the emptied prompt
    out.clear()
    press(view, K.Key_Y, ctrl=True)     # redo -> restore "hi"
    check("undo: Ctrl+Y into an empty box just pastes, nothing before it",
          out == ["hi"], out)

    # Claude's empty box holds a dim hint, which is not input: undo never
    # snapshots it, so Ctrl+Z back to an empty prompt can't paste the hint
    hint = "❯\xa0Try \"edit <filepath> to...\""
    view = TerminalView(rows=6, cols=80)
    view.feed(hint + "\x1b[1;3H")       # caret parked at the box's start
    check("undo: the hint is no draft", view._input_text() == "",
          view._input_text())
    narrow = TerminalView(rows=6, cols=24)
    narrow.feed(hint + "\x1b[1;3H")     # wraps onto a second row
    check("undo: a hint wrapped in a narrow card is no draft either",
          narrow._painted_input().count("\n") >= 1
          and narrow._input_text() == "", repr(narrow._painted_input()))
    narrow.feed("\x1b[2;5H")            # caret on the second row: typed text
    check("undo: text with the caret past the first row stays input",
          narrow._input_text() != "", narrow._input_text())
    out = []
    view.keyInput.connect(out.append)
    view.feed("\r\x1b[2K❯\xa0hi")    # the user typed "hi"
    view._snapshot_input()
    check("undo: the empty box snapshots as empty, not as the hint",
          view._undo_stack == [""], view._undo_stack)
    view.feed("\r\x1b[2K" + hint + "\x1b[1;3H")
    sent_sched = []
    view.scheduleRequested.connect(sent_sched.append)
    press(view, K.Key_Return, ctrl=True, shift=True)
    check("undo: Schedule from an empty box prefills nothing, not the hint",
          sent_sched == [""], sent_sched)

    # a box without Claude's prompt glyph (Codex draws '›') can't be
    # read for a draft, so undo there keeps the double-Esc and holds the paste
    view = TerminalView(rows=6, cols=80)
    view.feed("› old")
    out = []
    view.keyInput.connect(out.append)
    view._undo_stack.append("new")
    press(view, K.Key_Z, ctrl=True)
    check("undo: a box without Claude's prompt keeps the double-Esc",
          out == ["\x1b\x1b"], out)
    view.feed("\r\x1b[2K› old")      # output that is no cleared box
    check("undo: there the paste waits out the hold, not the next output",
          out == ["\x1b\x1b"], out)
    view._hold_timer.timeout.emit()
    check("undo: ...and goes at the hold's ceiling",
          out == ["\x1b\x1b", "new"], out)

    # real text behind a caret parked at the box start (Home) is a draft:
    # undo Backspaces it rather than pasting in front of it
    view = TerminalView(rows=6, cols=80)
    view.feed("❯\xa0hello world\x1b[1;3H")
    check("undo: text before a caret at the box start still reads as input",
          view._input_text() == "hello world", view._input_text())
    out = []
    view.keyInput.connect(out.append)
    view._undo_stack.append("earlier")
    view._sel_anchor, view._sel_end = (0, 2), (0, 6)    # "hello", copy me
    press(view, K.Key_Z, ctrl=True)
    check("undo: Ctrl+Z empties a box whose caret sits at its start",
          "\x7f" * len("hello world") in out and out[-1] == "earlier", out)
    check("undo: undo leaves the user's selection alone",
          view.selected_text() == "hello", view.selected_text())

    # a key-repeated Ctrl+Z faster than Claude redraws is dropped, or its
    # Backspace count and redo entry would come off the stale screen
    out.clear()
    view._undo_stack.append("older")
    press(view, K.Key_Z, ctrl=True)
    check("undo: a second Ctrl+Z before the redraw is dropped",
          out == [] and view._undo_stack == ["older"], (out, view._undo_stack))
    view.feed("\r\x1b[2K❯\xa0earlier")   # Claude drew the first undo
    press(view, K.Key_Z, ctrl=True)
    check("undo: once drawn, the next Ctrl+Z goes",
          out and out[-1] == "older" and view._redo_stack[-1] == "earlier",
          (out, view._redo_stack))

    # empty stacks fall through to the legacy control bytes
    view = TerminalView(rows=6, cols=80)
    view.feed("> ")
    out = []
    view.keyInput.connect(out.append)
    press(view, K.Key_Z, ctrl=True)
    check("undo: Ctrl+Z with nothing to undo forwards 0x1a", out == ["\x1a"], out)
    out.clear()
    press(view, K.Key_Y, ctrl=True)
    check("undo: Ctrl+Y with nothing to redo forwards 0x19", out == ["\x19"], out)

    # a submit (bare Enter) forgets the history so undo never crosses messages
    view = TerminalView(rows=6, cols=80)
    view.feed("> hi")
    view._snapshot_input()
    view._undo_stack.append("stale")   # pretend prior history exists
    press(view, K.Key_Return)
    check("undo: submit resets the undo/redo history",
          view._undo_stack == [] and view._undo_last == "",
          (view._undo_stack, view._undo_last))


def test_terminal_click_over_collapsed_paste():
    """Click-to-caret and selection delete over Claude's collapsed paste.
    Claude 2.1.316 shows a long paste as "[Pasted text #1 +4 lines]" and
    one Left/Right/Backspace crosses all of it, so counting one press per
    column put the caret left of a click before the paste and right of one
    after it, and a delete across it took that many extra characters. The
    screens are the ones the real Claude painted: "❯" plus a no-break
    space, and rows below the first indented by two."""
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QKeyEvent, QMouseEvent
    from PySide6.QtWidgets import QApplication

    from app.widgets.terminal_view import CELL_PAD_X, CELL_PAD_Y, TerminalView

    QApplication.instance() or QApplication([])
    L, R, U = "\x1b[D", "\x1b[C", "\x1b[A"
    LB, NOMOD = Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier

    def mouse_click(view, row, col):
        p = QPointF(CELL_PAD_X + (col + 0.5) * view._cell_w,
                    CELL_PAD_Y + (row + 0.5) * view._cell_h)
        view.mousePressEvent(QMouseEvent(
            QEvent.Type.MouseButtonPress, p, LB, LB, NOMOD))
        view.mouseReleaseEvent(QMouseEvent(
            QEvent.Type.MouseButtonRelease, p, LB, Qt.MouseButton.NoButton,
            NOMOD))

    def backspace(view):
        view.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress,
                                     Qt.Key.Key_Backspace, NOMOD, ""))
    P = "❯\xa0"
    TOKEN_ROW = P + "abc [Pasted text #1 +4 lines] xyz"   # token: cols 6..30

    def box(rows, caret, cols=100):
        view = TerminalView(rows=8, cols=cols)
        view.feed("\r\n".join(rows)
                  + "\x1b[%d;%dH" % (caret[0] + 1, caret[1] + 1))
        out = []
        view.keyInput.connect(out.append)
        return view, out

    def click(rows, caret, at):
        view, out = box(rows, caret)
        mouse_click(view, *at)
        return out

    # the reported bug: caret at the end, click on "b" before the paste
    check("pastecaret: a click before the token counts it as one Left",
          click([TOKEN_ROW], (0, 35), (0, 3)) == [L * 8],
          click([TOKEN_ROW], (0, 35), (0, 3)))
    check("pastecaret: a click after the token counts it as one Right",
          click([TOKEN_ROW], (0, 2), (0, 33)) == [R * 7],
          click([TOKEN_ROW], (0, 2), (0, 33)))
    check("pastecaret: a click in the token's left half goes to its start",
          click([TOKEN_ROW], (0, 35), (0, 12)) == [L * 5],
          click([TOKEN_ROW], (0, 35), (0, 12)))
    check("pastecaret: a click in the token's right half goes to its end",
          click([TOKEN_ROW], (0, 35), (0, 26)) == [L * 4],
          click([TOKEN_ROW], (0, 35), (0, 26)))
    check("pastecaret: [Image #N] is one press too",
          click([P + "abc [Image #4] xyz"], (0, 20), (0, 3)) == [L * 8],
          click([P + "abc [Image #4] xyz"], (0, 20), (0, 3)))

    # a token near the row end wraps; it still moves as one unit
    wrapped = [P + "a" * 80 + "[Pasted text #5", "  +4 lines] tail"]
    check("pastecaret: a click on a wrapped token's tail goes to its end",
          click(wrapped, (1, 16), (1, 5)) == [L * 5],
          click(wrapped, (1, 16), (1, 5)))
    check("pastecaret: a click on its head goes to its start, a row up",
          click(wrapped, (1, 16), (0, 90)) == [U, R * 66],
          click(wrapped, (1, 16), (0, 90)))

    # a word longer than the row breaks wherever the row ends, here inside
    # the token: "[Pas" / "ted text #1 +4 lines]" (60 columns)
    def click60(rows, caret, at):
        view = TerminalView(rows=8, cols=60)
        view.feed("\r\n".join(rows)
                  + "\x1b[%d;%dH" % (caret[0] + 1, caret[1] + 1))
        out = []
        view.keyInput.connect(out.append)
        mouse_click(view, *at)
        return out

    split = [P + "b" * 54 + "[Pas", "  ted text #1 +4 lines] tail"]
    check("pastecaret: a token split mid-word still ends where it ends",
          click60(split, (1, 28), (1, 5)) == [L * 5],
          click60(split, (1, 28), (1, 5)))
    check("pastecaret: a token split mid-word still starts where it starts",
          click60(split, (1, 28), (0, 58)) == [U, R * 28],
          click60(split, (1, 28), (0, 58)))

    # Up keeps the column and parks the caret inside the token; from there
    # Left moves one column at a time to the token's start (measured)
    two = [TOKEN_ROW, "  0123456789012345678901234567890123456789"]
    check("pastecaret: Up into a token, then Lefts to its start",
          click(two, (1, 12), (0, 12)) == [U, L * 6],
          click(two, (1, 12), (0, 12)))
    check("pastecaret: a click on the indent of a lower row stops at its text",
          click(two, (1, 20), (1, 0)) == [L * 18],
          click(two, (1, 20), (1, 0)))
    check("pastecaret: a click past a row's end can't spill onto the next row",
          click(two, (0, 33), (0, 70)) == [R * 2],
          click(two, (0, 33), (0, 70)))

    # a wide glyph is two cells and one press; its right half means before it
    wide = [P + "日本語 abc"]                 # glyphs at 2, 4, 6
    check("pastecaret: wide glyphs take one press each",
          click(wide, (0, 12), (0, 5)) == [L * 6],
          click(wide, (0, 12), (0, 5)))
    # a row ending in a wide glyph ends after its right half, so a click
    # past that end lands after the glyph, not before it
    wide_end = [P + "日本語", "  0123"]         # glyphs at 2, 4, 6
    check("pastecaret: a click past a wide last glyph lands after it",
          click(wide_end, (1, 6), (0, 30)) == [U, R],
          click(wide_end, (1, 6), (0, 30)))

    # delete across the token: "c [Pasted text #1 +4 lines] x"
    view, out = box([TOKEN_ROW], (0, 35))
    view._sel_anchor, view._sel_end = (0, 4), (0, 32)
    backspace(view)
    check("pastecaret: a delete counts the token as one Backspace",
          out == [L * 2, "\x7f" * 5], out)
    # a selection inside the token takes all of it
    view, out = box([TOKEN_ROW], (0, 35))
    view._sel_anchor, view._sel_end = (0, 10), (0, 14)
    backspace(view)
    check("pastecaret: a selection inside a token deletes the whole token",
          out == [L * 4, "\x7f"], out)
    # "line here\nsecond" across Claude's two-space indent: 16, not 18
    view, out = box([P + "first line here", "  second line"], (1, 13))
    view._sel_anchor, view._sel_end = (0, 8), (1, 7)
    backspace(view)
    check("pastecaret: a multi-row delete skips the indent below the prompt",
          out == [L * 5, "\x7f" * 16], out)

    view, _ = box([P + "hello"], (0, 7))
    prefill = []
    view.scheduleRequested.connect(prefill.append)
    view.keyPressEvent(QKeyEvent(
        QEvent.Type.KeyPress, Qt.Key.Key_Return,
        Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier,
        ""))
    check("pastecaret: the input read for Schedule drops the no-break space",
          prefill == ["hello"], prefill)


def test_input_gap_self_heal():
    """An input box stranded high above blank rows asks for a redraw
    (staleLayoutDetected) once, and never for a fresh conversation, an open
    menu, a box near the bottom or a caret on plain output. Claude's
    classic renderer scrolls the screen for a dropdown or a slash-command
    menu and never scrolls back when it closes.

    The fixtures draw the box Claude really draws (a top border, the '> '
    row, a bottom border, a footer that wraps): the first check never fired
    on a real screen because its scan stopped at that border. The handler
    behind the settle timers (_check_input_gap) is called directly."""
    from app.widgets.terminal_view import TerminalView

    RULE = "─" * 30
    BOX = f"{RULE}\r\n> \r\n{RULE}\r\n? for shortcuts\r\n  • high · /effort"

    def stranded(rows=20, history=True, trailer=""):
        """A view whose box sits near the top with nothing below it -- the
        shape left once a menu's rows are erased but the viewport is never
        scrolled back down."""
        view = TerminalView(rows=rows, cols=40)
        if history:
            view.feed("x\r\n" * (rows + 10))   # push lines into history
        # home + erase-down leaves the history alone and repaints the box at
        # the TOP of the screen: what a menu teardown leaves behind, since
        # nothing re-scrolls the viewport back down
        # ...and park the caret back on the '> ' row (row 2, 1-based), where
        # the real renderer leaves it once the footer is painted -- every
        # input-box reading starts from the caret
        view.feed("\x1b[H\x1b[J" + BOX + trailer + "\x1b[2;3H")
        fired = []
        view.staleLayoutDetected.connect(lambda: fired.append(1))
        return view, fired

    view, fired = stranded()
    view._check_input_gap()
    check("input-gap: a real box (border + wrapped footer) stranded high fires",
          fired == [1], fired)
    # the border and the wrapped hint row are exactly what the old blank scan
    # aborted on, so assert the fixture really contains them
    top, bottom = view._input_block_span()
    check("input-gap: the fixture draws the box border the old scan died on",
          view._row_is_rule(bottom + 1), bottom)
    check("input-gap: the fixture's footer wraps past _CLAUDE_READY_HINTS",
          not view._row_is_input_footer(view._last_content_row()),
          view._last_content_row())

    # checking again with nothing changed must NOT refire -- this is what
    # keeps a legitimately short conversation free of a repeated resize blip
    view._check_input_gap()
    check("input-gap: an unchanged gap does not refire", fired == [1], fired)

    # the typing path still works and shares the same edge guard
    view._on_input_settled()
    check("input-gap: the keystroke path does not re-fire the same gap",
          fired == [1], fired)

    # a fresh/cleared conversation legitimately sits high with blank space
    # under it, and its footer walks down a row every turn -- nothing has
    # scrolled off, so nothing can have been scrolled away
    view2, fired2 = stranded(history=False)
    view2._check_input_gap()
    check("input-gap: an empty history never fires",
          fired2 == [] and view2._input_gap_row is None,
          (fired2, view2._input_gap_row))

    # a menu is still open below the box: real content down there means the
    # layout is not stranded, it is just busy
    view3, fired3 = stranded(trailer="\r\n\r\n  1. Opus 5\r\n  2. Sonnet 5")
    view3._check_input_gap()
    check("input-gap: content below the box (an open menu) never fires",
          fired3 == [] and view3._input_gap_row is None,
          (fired3, view3._input_gap_row))

    # An OPEN /model menu, transcribed from a live 30x100 capture: it REPLACES
    # the box, its highlighted row starts with the same '❯' the prompt does,
    # and it ends close enough to the last content row to clear the chrome
    # bound -- so the only thing telling it apart from a real box is that the
    # row under the selection is BLANK rather than the box's border/footer.
    view3b = TerminalView(rows=30, cols=100)
    view3b.feed("x\r\n" * 40)
    view3b.feed("\x1b[H\x1b[J" + RULE + "\r\n  Select model\r\n\r\n"
                "    1. Default\r\n    2. Sonnet\r\n    3. Fable\r\n"
                "  ❯ 4. Opus\r\n    5. Haiku\r\n\r\n"
                "  ● High effort (default)\r\n\r\n"
                "  Enter to set as default · Esc to cancel"
                "\x1b[7;5H")
    fired3b = []
    view3b.staleLayoutDetected.connect(lambda: fired3b.append(1))
    span3b = view3b._input_block_span()
    view3b._check_input_gap()
    check("input-gap: an open menu's selection caret is not the input box",
          fired3b == [] and span3b is not None
          and view3b._row_content(span3b[1] + 1) == (-1, -1),
          (fired3b, span3b))

    # the box sits right at the bottom, within tolerance: nothing is wrong
    view4, fired4 = stranded(rows=6)
    view4._check_input_gap()
    check("input-gap: a box within tolerance of the bottom never fires",
          fired4 == [] and view4._input_gap_row is None,
          (fired4, view4._input_gap_row))

    # mid-reply: the caret is parked on plain output with no '>' above it and
    # blank rows below. _input_block_span keeps top = cy in that case, so
    # without the prompt-glyph guard this reads as a stranded box.
    view5 = TerminalView(rows=20, cols=40)
    view5.feed("x\r\n" * 30)
    view5.feed("thinking about it")
    fired5 = []
    view5.staleLayoutDetected.connect(lambda: fired5.append(1))
    view5._check_input_gap()
    check("input-gap: the caret on plain output is not a stranded box",
          fired5 == [] and view5._input_gap_row is None,
          (fired5, view5._input_gap_row))

    # a repaint in flight: the frame drawn a row short leaves one blank row
    # more than the tolerance, and judging it asked for the next repaint,
    # each time, forever
    view7, fired7 = stranded()
    busy7 = [True]
    view7.set_repaint_probe(lambda: busy7[0])
    view7._gap_timer.stop()
    view7._check_input_gap()
    check("input-gap: a repaint in flight is not judged, only waited for",
          fired7 == [] and view7._input_gap_row is None
          and view7._gap_timer.isActive(), (fired7, view7._input_gap_row))
    busy7[0] = False
    view7._check_input_gap()
    check("input-gap: ...and a box still stranded after it fires",
          fired7 == [1], fired7)

    # the output path: a feed arms _gap_timer, so a menu closing with no
    # keystroke at all still gets checked
    view6, _ = stranded()
    check("input-gap: output re-arms the settle timer with no keystroke",
          view6._gap_timer.isActive(), view6._gap_timer.isActive())


def test_scrollback():
    """Wheel scrollback must survive continuous TUI repaints. The old code used
    pyte's prev_page/next_page, but HistoryScreen snaps to the bottom on ANY
    subsequent screen event — Claude Code repaints many times a second, so the
    view was yanked back instantly ('scroll doesn't work'). Now scrollback is a
    view offset that pyte never sees."""
    import re
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QKeyEvent
    from PySide6.QtWidgets import QApplication
    from app.widgets.terminal_view import TerminalView

    QApplication.instance() or QApplication([])
    v = TerminalView(rows=10, cols=40)
    for i in range(50):
        v.feed(f"scroll-{i}\r\n")
    check("scroll: history accumulates", len(v.screen.history.top) >= 30,
          len(v.screen.history.top))
    check("scroll: live view shows the tail", "scroll-49" in v.visible_text())

    v.scroll_by(15)
    seen = v.visible_text()
    check("scroll: wheel-up reveals older lines", "scroll-26" in seen, seen)
    check("scroll: tail off-screen while scrolled", "scroll-49" not in seen)

    # the regression: new output must NOT snap the view back (old prev_page
    # behavior); the view stays anchored to the content being read
    for i in range(50, 56):
        v.feed(f"scroll-{i}\r\n")
    after = v.visible_text()
    check("scroll: new output does not snap view back", "scroll-26" in after,
          after)
    check("scroll: offset grew to stay content-anchored", v.scroll_offset() > 15,
          v.scroll_offset())

    # copying while scrolled back copies what's on screen (history), not live
    v.select_all()
    check("scroll: copy sees scrolled-back content",
          "scroll-26" in v.selected_text())
    v._sel_anchor = v._sel_end = None

    # typing any key snaps back to live
    v.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_A,
                              Qt.KeyboardModifier.NoModifier, "a"))
    check("scroll: keystroke snaps back to live", v.scroll_offset() == 0)
    check("scroll: live tail visible again", "scroll-55" in v.visible_text())

    # Shift+PageUp/PageDown page the view without touching the app
    got = []
    v.keyInput.connect(got.append)
    v.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_PageUp,
                              Qt.KeyboardModifier.ShiftModifier, ""))
    check("scroll: Shift+PageUp pages back", v.scroll_offset() == 9,
          v.scroll_offset())
    check("scroll: paging sends nothing to the pty", got == [], got)
    v.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_PageDown,
                              Qt.KeyboardModifier.ShiftModifier, ""))
    check("scroll: Shift+PageDown pages forward", v.scroll_offset() == 0)

    # bounds: can't scroll past the oldest line or below the live screen
    v.scroll_by(99999)
    check("scroll: clamped at oldest history line",
          v.scroll_offset() == len(v.screen.history.top))
    v.scroll_by(-99999)
    check("scroll: clamped at live bottom", v.scroll_offset() == 0)

    # ---- wheel routing for fullscreen apps (the Claude Code case) ----
    # Claude Code v2 enters the ALTERNATE SCREEN and enables mouse tracking
    # (?1049h ?1000/1002/1003h ?1006h, verified against v2.1.197): there is no
    # terminal scrollback there — the wheel must be FORWARDED so the app
    # scrolls its own transcript. That's why history-offset scrolling alone
    # read as 'scroll still not working' in Claude terminals.
    from PySide6.QtCore import QPoint, QPointF
    from PySide6.QtGui import QWheelEvent

    def wheel(view, dy):
        return QWheelEvent(QPointF(50, 30), QPointF(50, 30), QPoint(0, 0),
                           QPoint(0, dy), Qt.MouseButton.NoButton,
                           Qt.KeyboardModifier.NoModifier,
                           Qt.ScrollPhase.NoScrollPhase, False)

    sent = []
    v2 = TerminalView(rows=10, cols=40)
    v2.keyInput.connect(sent.append)

    # altscreen WITHOUT mouse tracking (vim/less): wheel -> arrow keys
    v2.feed("\x1b[?1049h")
    v2.wheelEvent(wheel(v2, 120))
    check("scroll: altscreen wheel-up sends arrow keys",
          sent and sent[-1] == "\x1b[A" * 3, sent[-1:])
    v2.wheelEvent(wheel(v2, -120))
    check("scroll: altscreen wheel-down sends down arrows",
          sent[-1] == "\x1b[B" * 3, sent[-1:])

    # DECCKM application cursor keys switch the arrow encoding
    v2.feed("\x1b[?1h")
    v2.wheelEvent(wheel(v2, 120))
    check("scroll: DECCKM arrows use SS3 form", sent[-1] == "\x1bOA" * 3,
          sent[-1:])
    v2.feed("\x1b[?1l")

    # mouse tracking + SGR (Claude Code): wheel -> SGR mouse reports
    v2.feed("\x1b[?1000;1006h")
    v2.wheelEvent(wheel(v2, 120))
    check("scroll: tracked wheel sends SGR mouse reports",
          re.fullmatch(r"(?:\x1b\[<64;\d+;\d+M){3}", sent[-1]) is not None,
          repr(sent[-1]))
    v2.wheelEvent(wheel(v2, -120))
    check("scroll: SGR wheel-down uses button 65",
          sent[-1].startswith("\x1b[<65;"), repr(sent[-1]))

    # leaving altscreen + tracking restores history-offset scrolling
    v2.feed("\x1b[?1000;1006l\x1b[?1049l")
    for i in range(30):
        v2.feed(f"back-{i}\r\n")
    before = len(sent)
    v2.wheelEvent(wheel(v2, 120))
    check("scroll: normal buffer scrolls locally again (nothing sent)",
          len(sent) == before and v2.scroll_offset() == 3,
          (len(sent) - before, v2.scroll_offset()))

    # focus reporting (?1004): Claude Code wants focus in/out events
    v2.feed("\x1b[?1004h")
    sent.clear()
    from PySide6.QtGui import QFocusEvent
    v2.focusInEvent(QFocusEvent(QEvent.Type.FocusIn))
    v2.focusOutEvent(QFocusEvent(QEvent.Type.FocusOut))
    check("scroll: focus reporting forwards ESC[I / ESC[O",
          sent == ["\x1b[I", "\x1b[O"], sent)


def test_drag_select_autoscroll():
    """A drag held above the view scrolls history under it and the
    selection grows into the rows that scroll in. Before, the drag's end
    stuck at the top row and nothing above the view could be selected. The
    selection keeps its text whenever the view scrolls, so its start can
    sit far off screen and still copy."""
    from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
    from PySide6.QtGui import QMouseEvent, QWheelEvent
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    from app.widgets.terminal_view import (CELL_PAD_X, CELL_PAD_Y,
                                           DRAG_SCROLL_MAX_LINES,
                                           DRAG_SCROLL_MS, TerminalView)
    QApplication.instance() or QApplication([])
    left, none = Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton
    plain = Qt.KeyboardModifier.NoModifier

    def view(n=60):
        v = TerminalView(rows=10, cols=40)
        v.resize(int(2 * CELL_PAD_X + 40 * v._cell_w) + 1,
                 int(2 * CELL_PAD_Y + 10 * v._cell_h) + 1)
        for i in range(n):
            v.feed(f"line-{i:02d}\r\n")
        return v

    def at(v, row, col):
        return QPointF(CELL_PAD_X + (col + 0.5) * v._cell_w,
                       CELL_PAD_Y + (row + 0.5) * v._cell_h)

    def press(v, pos):
        v.mousePressEvent(QMouseEvent(QEvent.Type.MouseButtonPress, pos,
                                      left, left, plain))

    def move(v, pos, buttons=left):
        v.mouseMoveEvent(QMouseEvent(QEvent.Type.MouseMove, pos, none,
                                     buttons, plain))

    def release(v, pos):
        v.mouseReleaseEvent(QMouseEvent(QEvent.Type.MouseButtonRelease, pos,
                                        left, none, plain))

    # live: rows 0-8 hold line-51..line-59, history holds line-00..line-50
    v = view()
    sent = []
    v.keyInput.connect(sent.append)
    x = at(v, 0, 6).x()
    above = QPointF(x, -5)
    step = v._drag_scroll_step(above)
    check("drag-scroll: just past the top edge scrolls a little",
          0 < step < DRAG_SCROLL_MAX_LINES, step)
    check("drag-scroll: far past the top edge scrolls at full speed",
          v._drag_scroll_step(QPointF(x, -500)) == DRAG_SCROLL_MAX_LINES)
    check("drag-scroll: past the bottom edge scrolls toward live",
          v._drag_scroll_step(QPointF(x, v.height() + 5)) < 0)
    check("drag-scroll: inside the view nothing scrolls",
          v._drag_scroll_step(at(v, 0, 0)) == 0)

    press(v, at(v, 5, 6))                       # the end of line-56
    move(v, above)
    check("drag-scroll: a drag above the view starts the timer",
          v._drag_timer.isActive())
    check("drag-scroll: above the view the drag takes the top row whole",
          v._sel_end == (0, 0), v._sel_end)
    for _ in range(5):
        v._drag_scroll_tick()
    off = v.scroll_offset()
    check("drag-scroll: each tick scrolls back into history",
          off == 5 * step, (off, step))
    check("drag-scroll: the anchor stays on its text off screen",
          v._sel_anchor == (5 + off, 6), v._sel_anchor)
    got = v.selected_text().splitlines()
    check("drag-scroll: the selection takes the rows that scrolled in",
          got[:1] == [f"line-{51 - off:02d}"] and got[-1:] == ["line-56"]
          and len(got) == 6 + off, got)

    for _ in range(100):
        if not v._drag_timer.isActive():
            break
        v._drag_scroll_tick()
    check("drag-scroll: stops at the oldest line",
          not v._drag_timer.isActive()
          and v.scroll_offset() == len(v.screen.history.top),
          (v._drag_timer.isActive(), v.scroll_offset()))
    got = v.selected_text().splitlines()
    check("drag-scroll: the drag reaches the oldest line",
          got[:1] == ["line-00"] and got[-1:] == ["line-56"]
          and len(got) == 57, (got[:2], got[-2:], len(got)))
    check("drag-scroll: paints with the anchor far off screen",
          not v.grab().isNull())
    release(v, above)
    check("drag-scroll: release stops it and keeps the selection",
          not v._drag_timer.isActive() and v._drag_pos is None
          and v.selected_text().splitlines()[:1] == ["line-00"])
    check("drag-scroll: nothing reaches the child", sent == [], sent)

    # down from the top of history: below the view scrolls toward live
    press(v, at(v, 2, 0))                       # line-02
    below = QPointF(x, v.height() + 5)
    move(v, below)
    check("drag-scroll: below the view the drag takes the bottom row whole",
          v._sel_end == (9, 39), v._sel_end)
    top = v.scroll_offset()
    for _ in range(3):
        v._drag_scroll_tick()
    down = top - v.scroll_offset()
    got = v.selected_text().splitlines()
    check("drag-scroll: a drag below the view scrolls toward live",
          down == -3 * v._drag_scroll_step(below), down)
    check("drag-scroll: the start scrolled off the top still copies",
          v._sel_anchor == (2 - down, 0) and got[:1] == ["line-02"]
          and len(got) == 8 + down, (v._sel_anchor, got[:1], len(got)))
    release(v, below)

    # the real timer is wired up
    v2 = view()
    press(v2, at(v2, 5, 6))
    move(v2, QPointF(x, -500))
    QTest.qWait(DRAG_SCROLL_MS * 4)
    check("drag-scroll: the timer scrolls a held drag on its own",
          v2.scroll_offset() > 0, v2.scroll_offset())
    # a move with no button means the release went elsewhere
    move(v2, QPointF(x, -500), buttons=none)
    check("drag-scroll: a buttonless move stops a lost drag",
          not v2._drag_timer.isActive())

    # a selection keeps its text when the view scrolls
    v3 = view()
    v3.scroll_by(10)
    press(v3, at(v3, 1, 0))
    move(v3, at(v3, 1, 6))
    release(v3, at(v3, 1, 6))
    picked = v3.selected_text()
    v3.scroll_by(4)
    check("drag-scroll: a scroll keeps the selection on its text",
          v3.selected_text() == picked == "line-42", (picked,
                                                      v3.selected_text()))
    v3.scroll_by(-14)
    check("drag-scroll: the selection survives a scroll to live",
          v3.selected_text() == picked, v3.selected_text())

    # a wheel mid-drag grows the selection to the row under the pointer
    v4 = view()
    press(v4, at(v4, 8, 6))                     # the end of line-59
    v4.wheelEvent(QWheelEvent(at(v4, 0, 0), at(v4, 0, 0), QPoint(0, 0),
                              QPoint(0, 120), left, plain,
                              Qt.ScrollPhase.NoScrollPhase, False))
    got = v4.selected_text().splitlines()
    check("drag-scroll: a wheel mid-drag selects what scrolled under it",
          got[:1] == ["line-48"] and got[-1:] == ["line-59"], got)
    release(v4, at(v4, 0, 0))

    # mouse tracking: a press on (0, 0) dragged above stays at (0, 0), and
    # leaving the view is still a drag, never a forwarded click
    v5 = view()
    v5.feed("\x1b[?1000;1006h")
    fwd = []
    v5.keyInput.connect(fwd.append)
    press(v5, at(v5, 0, 0))
    move(v5, above)
    v5._drag_scroll_tick()
    release(v5, above)
    check("drag-scroll: under mouse tracking it selects, never clicks",
          fwd == [] and v5.selected_text() != "", (fwd, v5.selected_text()))

    # the alternate screen keeps its own scrolling
    v6 = view()
    v6.feed("\x1b[?1049h")
    press(v6, at(v6, 5, 6))
    move(v6, above)
    check("drag-scroll: never on the alternate screen",
          not v6._drag_timer.isActive() and v6.scroll_offset() == 0)
    release(v6, above)
    for w in (v, v2, v3, v4, v5, v6):
        w.deleteLater()


def test_drag_select_offscreen_selection():
    """A selection a drag carried off screen keeps its text through every
    path that moves the view or reads its rows. Before: Shift+Up after the
    drag clamped the end to the live screen and dropped the history part,
    a history wipe or alternate-screen entry left the selection on
    unrelated text, a wheel with the left button held on the scrollbar
    rewrote a finished selection, and a hidden view kept auto-scrolling."""
    from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
    from PySide6.QtGui import QHideEvent, QMouseEvent, QWheelEvent
    from PySide6.QtWidgets import QApplication
    from app.terminal_agent import REFLOW_BEGIN, REFLOW_END
    from app.widgets.terminal_view import (CELL_PAD_X, CELL_PAD_Y,
                                           HISTORY_LINES, TerminalView)
    QApplication.instance() or QApplication([])
    left, none = Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton
    plain = Qt.KeyboardModifier.NoModifier

    def view(n=60):
        v = TerminalView(rows=10, cols=40)
        v.resize(int(2 * CELL_PAD_X + 40 * v._cell_w) + 1,
                 int(2 * CELL_PAD_Y + 10 * v._cell_h) + 1)
        for i in range(n):
            v.feed(f"line-{i:02d}\r\n")
        return v

    def at(v, row, col):
        return QPointF(CELL_PAD_X + (col + 0.5) * v._cell_w,
                       CELL_PAD_Y + (row + 0.5) * v._cell_h)

    def press(v, pos):
        v.mousePressEvent(QMouseEvent(QEvent.Type.MouseButtonPress, pos,
                                      left, left, plain))

    def move(v, pos, buttons=left):
        v.mouseMoveEvent(QMouseEvent(QEvent.Type.MouseMove, pos, none,
                                     buttons, plain))

    def release(v, pos):
        v.mouseReleaseEvent(QMouseEvent(QEvent.Type.MouseButtonRelease, pos,
                                        left, none, plain))

    def wheel(v, pos, buttons):
        v.wheelEvent(QWheelEvent(pos, pos, QPoint(0, 0), QPoint(0, 120),
                                 buttons, plain,
                                 Qt.ScrollPhase.NoScrollPhase, False))

    def drag_up(v, ticks):
        above = QPointF(at(v, 0, 6).x(), -5)
        press(v, at(v, 5, 6))                   # the end of line-56
        move(v, above)
        for _ in range(ticks):
            v._drag_scroll_tick()
        release(v, above)

    # Shift+Arrow after the drag grows it where it is. Before, the view
    # jumped to live first and the end moved out of sight above it.
    v = view()
    drag_up(v, 5)
    off = v.scroll_offset()
    v._extend_kbd_selection(Qt.Key.Key_Right, False)
    check("offscreen sel: Shift+Right after a drag leaves the view put",
          v.scroll_offset() == off and v._sel_end == (0, 1),
          (v.scroll_offset(), v._sel_end))
    v._extend_kbd_selection(Qt.Key.Key_Left, False)
    v._extend_kbd_selection(Qt.Key.Key_Up, False)
    got = v.selected_text().splitlines()
    check("offscreen sel: Shift+Up at the top row scrolls one line back",
          v.scroll_offset() == off + 1 and v._sel_end == (0, 0)
          and got[:1] == [f"line-{50 - off:02d}"]
          and got[-1:] == ["line-56"], (v.scroll_offset(), v._sel_end,
                                        got[:1], got[-1:]))
    off = v.scroll_offset()
    v._extend_kbd_selection(Qt.Key.Key_Down, False)
    got = v.selected_text().splitlines()
    check("offscreen sel: Shift+Down moves the end without scrolling",
          v.scroll_offset() == off and got[:1] == [f"line-{52 - off:02d}"],
          (v.scroll_offset(), got[:1]))
    v._extend_kbd_selection(Qt.Key.Key_End, False)
    check("offscreen sel: Shift+End reads the end's row",
          v._sel_end == (1, 6), v._sel_end)
    v._extend_kbd_selection(Qt.Key.Key_Left, True)
    check("offscreen sel: Ctrl+Shift+Left finds the word",
          v._sel_end == (1, 0), v._sel_end)
    # an end the wheel scrolled out of view (row 1 to row -4) comes back
    # into it, at the top row, which takes 4 of those 5 lines back
    v.scroll_by(-5)
    v._extend_kbd_selection(Qt.Key.Key_Right, False)
    check("offscreen sel: Shift+Right scrolls an off-screen end back in",
          v.scroll_offset() == off - 1 and v._sel_end == (0, 1),
          (v.scroll_offset(), v._sel_end))
    # past the bottom row while scrolled back, toward live
    off = v.scroll_offset()
    for _ in range(10):
        v._extend_kbd_selection(Qt.Key.Key_Down, False)
    check("offscreen sel: Shift+Down at the bottom row scrolls toward live",
          v.scroll_offset() == off - 1 and v._sel_end == (9, 1),
          (v.scroll_offset(), v._sel_end))
    # the oldest line is as far as the end goes
    v.scroll_by(10 ** 6)
    v._sel_end = (0, 0)
    v._extend_kbd_selection(Qt.Key.Key_Up, False)
    check("offscreen sel: Shift+Up stops at the oldest line",
          v.scroll_offset() == len(v.screen.history.top)
          and v._sel_end == (0, 0), (v.scroll_offset(), v._sel_end))
    # a fresh keyboard selection still starts at the caret, on live
    v._sel_anchor = v._sel_end = None
    v._extend_kbd_selection(Qt.Key.Key_Left, False)
    check("offscreen sel: a new Shift+Arrow selection snaps to live",
          v.scroll_offset() == 0
          and v._sel_anchor == (v.screen.cursor.y, v.screen.cursor.x),
          (v.scroll_offset(), v._sel_anchor))
    # the alternate screen keeps the end on its rows
    va = view()
    va.feed("\x1b[?1049h")
    va._sel_anchor, va._sel_end = (3, 0), (0, 0)
    va._extend_kbd_selection(Qt.Key.Key_Up, False)
    check("offscreen sel: Shift+Up on the alternate screen never scrolls",
          va.scroll_offset() == 0 and va._sel_end == (0, 0),
          (va.scroll_offset(), va._sel_end))
    va.deleteLater()

    # a live selection reads no history (it is copied on every new push)
    v2 = view()
    press(v2, at(v2, 2, 0))
    move(v2, at(v2, 2, 6))
    release(v2, at(v2, 2, 6))
    calls = []
    real = v2._history_list
    v2._history_list = lambda: calls.append(1) or real()
    picked = v2.selected_text()
    check("offscreen sel: a live selection never copies history",
          picked == "line-53" and calls == [], (picked, calls))
    del v2._history_list

    # reflow BEGIN wipes history and keeps the screen: a live selection
    # keeps its text, one that reached history goes
    v2.feed(REFLOW_BEGIN)
    check("offscreen sel: a wipe keeps a selection on the live screen",
          v2.selected_text() == "line-53", v2.selected_text())
    v2b = view()
    drag_up(v2b, 3)
    v2b.feed(REFLOW_BEGIN)
    check("offscreen sel: a wipe drops a selection that reached history",
          v2b._sel_anchor is None and v2b.selected_text() == "",
          (v2b._sel_anchor, v2b.selected_text()))
    v2b.deleteLater()

    # alternate-screen entry from scrollback: the selection keeps its text
    v3 = view()
    v3.scroll_by(10)
    press(v3, at(v3, 1, 0))
    move(v3, at(v3, 1, 6))
    release(v3, at(v3, 1, 6))
    picked = v3.selected_text()
    v3.feed("\x1b[?1049h")
    check("offscreen sel: alt-screen entry keeps the selection on its text",
          v3.scroll_offset() == 0 and v3.selected_text() == picked
          == "line-42", (v3.scroll_offset(), picked, v3.selected_text()))

    # reflow END pulls rows back out of history: a live selection follows
    v4 = view()
    v4.feed("\x1b[5;1H\x1b[J")                  # rows 4-9 blank, cursor on 4
    press(v4, at(v4, 2, 0))
    move(v4, at(v4, 2, 6))
    release(v4, at(v4, 2, 6))
    picked = v4.selected_text()
    v4.feed(REFLOW_END)
    check("offscreen sel: reflow END keeps the selection on its text",
          v4._sel_anchor[0] > 2 and v4.selected_text() == picked,
          (v4._sel_anchor, picked, v4.selected_text()))

    # a wheel from an overlay with the left button held there
    v5 = view()
    press(v5, at(v5, 8, 0))
    move(v5, at(v5, 8, 6))
    release(v5, at(v5, 8, 6))
    picked = v5.selected_text()
    wheel(v5, at(v5, 0, 39), left)              # button held on the scrollbar
    check("offscreen sel: a wheel not from a view drag keeps the selection",
          v5.selected_text() == picked == "line-59", v5.selected_text())

    # output that scrolls the live screen carries the selection with it,
    # here an end a drag left in history and a start on screen
    v7 = view()
    drag_up(v7, 2)
    v7.scroll_by(-v7.scroll_offset())
    picked = v7.selected_text()
    for i in range(60, 64):
        v7.feed(f"line-{i:02d}\r\n")
    check("offscreen sel: live output keeps the selection on its text",
          v7.selected_text() == picked and picked.endswith("line-56"),
          (picked, v7.selected_text()))

    # a full history held at its oldest line: eviction moves the text
    # under the view, and a selection whose rows all left history goes
    v8 = view(HISTORY_LINES + 20)
    v8.scroll_by(HISTORY_LINES)
    press(v8, at(v8, 4, 0))
    move(v8, at(v8, 4, 6))
    release(v8, at(v8, 4, 6))
    picked = v8.selected_text()
    v8.feed("next-0\r\nnext-1\r\n")
    check("offscreen sel: eviction at the oldest line keeps the selection",
          v8.scroll_offset() == HISTORY_LINES
          and v8.selected_text() == picked, (picked, v8.selected_text()))
    for i in range(5):
        v8.feed(f"more-{i}\r\n")
    check("offscreen sel: a selection history evicted whole goes",
          v8._sel_anchor is None and v8.selected_text() == "",
          (v8._sel_anchor, v8.selected_text()))

    # a view hidden mid-drag stops scrolling
    v6 = view()
    press(v6, at(v6, 5, 6))
    move(v6, QPointF(at(v6, 0, 6).x(), -5))
    v6.hideEvent(QHideEvent())
    check("offscreen sel: hiding the view stops a held drag",
          not v6._drag_timer.isActive() and v6._drag_pos is None)
    for w in (v, v2, v3, v4, v5, v6, v7, v8):
        w.deleteLater()


def _cells(text: str, cols: int) -> list:
    """One cell string per column, as TerminalView hands soft_wrap a row."""
    return list(text.ljust(cols))


def test_copy_joins_wrapped_rows():
    """A copy joins the rows Claude wrapped and keeps the line breaks the
    text had. Before, every row pasted as its own paragraph."""
    from app.soft_wrap import joins

    def j(rows, cols=40, above=()):
        return joins([_cells(r, cols) for r in rows], cols,
                     (_cells(r, cols) for r in above))

    check("unwrap: a word that didn't fit joins with a space",
          j(["● one two three four five six seven", "  eightfold"]) == [" "],
          j(["● one two three four five six seven", "  eightfold"]))
    check("unwrap: a word that would have fit keeps the break",
          j(["● one two three four five six", "  eight"]) == [None],
          j(["● one two three four five six", "  eight"]))
    item = "  - alpha beta gamma delta epsilon zeta"
    check("unwrap: a list item joins the row lined up under its text",
          j([item, "    etaeta"]) == [" "], j([item, "    etaeta"]))
    check("unwrap: a row at the item's own indent is not its tail",
          j([item, "  Alphabetical"]) == [None], j([item, "  Alphabetical"]))
    check("unwrap: a list item starts a line",
          j(["  some prose that runs right up to the", "  - item"])
          == [None])
    check("unwrap: table rows keep their breaks",
          j(["  │ a cell that is long enough to fill │", "  │ two │"])
          == [None])
    tool = ["     a line of tool output that ends", "     here"]
    check("unwrap: a tool result keeps every line",
          j(tool, above=["", "  ⎿  first line of the result"]) == [None],
          j(tool, above=["", "  ⎿  first line of the result"]))
    check("unwrap: the same rows in a reply join",
          j(tool, above=["● a reply"]) == [" "], j(tool, above=["● a reply"]))
    check("unwrap: a full shell row continues mid-word at column 0",
          j(["x" * 40, "yyy"]) == [""], j(["x" * 40, "yyy"]))
    check("unwrap: a shell row short of the edge keeps its break",
          j(["x" * 39, "yyy"]) == [None], j(["x" * 39, "yyy"]))
    # a wide glyph fills two cells, the second one ""
    wide = [" ", " "] + ["漢", ""] * 19
    under = [" ", " ", "字", ""] + [" "] * 36
    check("unwrap: wrapped CJK joins with nothing between",
          joins([wide, under], 40) == [""], joins([wide, under], 40))

    from PySide6.QtWidgets import QApplication
    from app.widgets.terminal_view import TerminalView
    QApplication.instance() or QApplication([])
    import textwrap
    reply = ("Clicking the button now restarts AI Hive. The work is "
             "committed on the lane and flagged, ready for the integrator.")
    busy = ("Nothing busy: AI Hive saves, closes and opens again straight "
            "away, so nothing is lost.")
    lines = ["● " + "\r\n  ".join(textwrap.wrap(reply, 58)), "",
             "  What a click does now",
             "  - " + "\r\n    ".join(textwrap.wrap(busy, 56)),
             "  - Something busy: a box lists the agents.", "",
             '● Bash(git log --oneline --format="%h %s" --max-count=5',
             "      --reverse)",
             "  ⎿  aabf9ef fix: a later successful pip install brings th",
             "     e restart back", "",
             # the input box as claude 2.1.310 drew it at 60 columns, after
             # typing one long line, Shift+Enter, and a 70-letter word
             "❯ the quick brown fox jumps over the lazy dog and keeps",
             "  running past the old barn until it reaches the river",
             "  bank where it stops",
             "  second line after a real newline" + "x" * 24,
             "  " + "x" * 46]
    text = "\r\n".join(lines)
    v = TerminalView(rows=text.count("\r\n") + 1, cols=60,
                     claude_repaints=True)
    v.feed(text)
    v.select_all()
    want = "\n".join([
        "● " + reply, "", "  What a click does now", "  - " + busy,
        "  - Something busy: a box lists the agents.", "",
        '● Bash(git log --oneline --format="%h %s" --max-count=5 --reverse)',
        "  ⎿  aabf9ef fix: a later successful pip install brings th",
        "     e restart back", "",
        "❯ the quick brown fox jumps over the lazy dog and keeps running "
        "past the old barn until it reaches the river bank where it stops",
        "  second line after a real newline" + "x" * 70])
    got = v.selected_text()
    check("unwrap: a copied reply, tool call and prompt keep only real breaks",
          got == want, got)
    raw = v.selected_text(unwrap=False)
    check("unwrap: the find bar's prefill keeps every row",
          raw.count("\n") == text.count("\r\n"), raw)
    v.deleteLater()

    # the same rows in a shell: no provider layout to infer wraps from
    v = TerminalView(rows=text.count("\r\n") + 1, cols=60)
    v.feed(text)
    v.select_all()
    got = v.selected_text()
    check("unwrap: a card that isn't Claude keeps every row",
          got.count("\n") == text.count("\r\n"), got)
    v.deleteLater()

    code = ["  result = compute_everything(alpha, beta, gamma, delta)",
            "      another_long_identifier = 5"]
    check("unwrap: a deeper indented code row keeps its break",
          j(code, cols=60, above=["● Here is the code:"]) == [None],
          j(code, cols=60, above=["● Here is the code:"]))

    # a selection that starts past the first row's ink: no leading space
    v = TerminalView(rows=2, cols=40, claude_repaints=True)
    v.feed("● one two three four five six seven\r\n  eightfold")
    v._sel_anchor, v._sel_end = (0, 38), (1, 39)
    got = v.selected_text()
    check("unwrap: a selection starting in a row's blank tail has no "
          "leading space", got == "eightfold", repr(got))
    v.deleteLater()

    # history from before the card narrowed is wider than the screen: pyte
    # trims only the live rows, and a row cut at the edge looks full
    v = TerminalView(rows=2, cols=60, claude_repaints=True)
    v.feed("\r\n".join(["● " + "w" * 44 + " end of line", "  next", "x",
                        "y"]))
    v.screen.resize(2, 40)
    v._sel_anchor, v._sel_end = (-2, 0), (-1, 39)
    got = v.selected_text()
    check("unwrap: a history row wider than the screen keeps its break",
          got == "● " + "w" * 38 + "\n  next", repr(got))
    v.deleteLater()

    # the result's first row scrolled into history: the rows left on
    # screen still read as tool output, and history isn't copied for it
    v = TerminalView(rows=3, cols=60)
    v.feed("\r\n".join(["● Bash(ls)", "  ⎿  " + "y" * 55, "     " + "z" * 55,
                        "     tail", "> "]))
    calls = []
    real = v._history_list
    v._history_list = lambda: calls.append(1) or real()
    v._sel_anchor, v._sel_end = (0, 0), (1, 59)
    got = v.selected_text()
    check("unwrap: a tool result whose first row is in history keeps its "
          "breaks", got == "     " + "z" * 55 + "\n     tail", got)
    check("unwrap: a live selection walks history without copying it",
          calls == [], calls)
    del v._history_list
    v.deleteLater()


def test_copy_joins_codex_reply_rows():
    """Ctrl+C rejoins a Codex reply's painted rows, including in scrollback."""
    import textwrap
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QGuiApplication, QKeyEvent
    from PySide6.QtWidgets import QApplication
    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import TerminalAgent
    from app.widgets.terminal_card import TerminalCard

    QApplication.instance() or QApplication([])
    agent = TerminalAgent(build_spec(AgentKind.OPENAI, "Copy", cwd=SCRATCH_CWD))
    card = TerminalCard(agent)
    v = card.terminal
    cols = 60
    v.project_size(4, cols)
    paragraph = ("I'd add Copy branch name to the lane chip's menu, next to "
                 "Open lane folder. You could paste the exact branch name "
                 "without transcribing it from the tooltip.")
    first, *continuations = textwrap.wrap(paragraph, cols - 2)
    item = "A list item can also wrap and still stay one line in the clipboard."
    item_first, item_last = textwrap.wrap(item, cols - 4)
    code = ["  result = calculate_with_every_input(first, second, third)",
            "  print(result)"]
    tool = ["• Ran a command", "  └ first output row",
            "    alpha beta gamma delta epsilon zeta eta theta iota",
            "    another output row"]
    lines = (["• " + first] + ["  " + line for line in continuations]
             + ["", "  • " + item_first, "    " + item_last, "  • Next item.", ""]
             + ["  \x1b[32m" + line[2:] + "\x1b[0m" for line in code]
             + [""] + tool)
    v.feed("\r\n".join(lines))
    first_row = 4 - len(lines)
    v._sel_anchor, v._sel_end = (first_row, 2), (3, cols - 1)
    clip = QGuiApplication.clipboard()
    clip.clear()
    v.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_C,
                              Qt.KeyboardModifier.ControlModifier, ""))
    want = "\n".join([paragraph, "", "  • " + item, "  • Next item.", ""]
                     + code + [""] + tool)
    check("unwrap Codex: clipboard joins prose and keeps structured lines",
          clip.text() == want, repr(clip.text()))

    v._sel_anchor, v._sel_end = (first_row, 2), (first_row + 1, 1)
    check("unwrap Codex: selecting only the indent adds no trailing space",
          v.selected_text() == first, repr(v.selected_text()))
    v._sel_anchor, v._sel_end = (first_row, 2), (first_row + 1, cols - 1)
    check("unwrap Codex: find prefill still sees painted rows",
          v.selected_text(unwrap=False) == first + "\n  " + continuations[0],
          repr(v.selected_text(unwrap=False)))

    v.feed("\x1b[?1049h\x1b[H\x1b[2J" + lines[0] + "\r\n" + lines[1])
    v._sel_anchor, v._sel_end = (0, 2), (1, cols - 1)
    check("unwrap Codex: alternate screen retains visual newlines",
          v.selected_text() == first + "\n  " + continuations[0],
          repr(v.selected_text()))
    card.detach()
    card.close()
    agent.dispose()


def test_copy_rejoins_codex_hyphen_wrap():
    """Codex wraps inside a hyphenated word and keeps the hyphen on the upper
    row. A copy rejoins the halves with no space, or "feature-branch" pasted
    as "feature- branch"."""
    from app import soft_wrap

    def rows(*lines):
        return [list(line.ljust(20)) for line in lines]

    check("unwrap Codex: a hyphen wrap rejoins with no space",
          soft_wrap.joins(rows("  Use the feature-", "  branch now."), 20,
                          codex=True) == [""])
    check("unwrap Codex: a spaced dash at the edge still joins with a space",
          soft_wrap.joins(rows("  pick one, then -", "  sentence ends."), 20,
                          codex=True) == [" "])
    check("unwrap Claude: a hyphen at the edge keeps the old space join",
          soft_wrap.joins(rows("  Use the feature-", "  branch now."), 20)
          == [" "])


def test_projection_happens_once():
    """The scrollback is projected ONCE, at the card's settled width.

    pyte does not reflow, so a card built before the tiling grid sizes it has
    to project again at the real width. The cost of that is paid on the GUI
    thread per card, and the card used to do the FULL projection twice -- once
    at a width that never reached the screen -- plus a full transcript read
    each time. Measured on real captures: ~80ms + 90-165ms per card, per
    projection, which is what made launch and every retile visibly freeze."""
    import pathlib
    import tempfile

    from PySide6.QtWidgets import QApplication

    from app.process_worker import AgentKind, build_spec
    from app.pty_worker import HAS_CONPTY
    from app.terminal_agent import TerminalAgent
    from app.widgets import terminal_card as tc

    if not HAS_CONPTY:
        return
    QApplication.instance() or QApplication([])
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="aihive-project-"))

    check("project: the seed cap is far smaller than the full cap",
          tc.REPLAY_SEED_CAP < tc.REPLAY_PROJECT_CAP // 4,
          (tc.REPLAY_SEED_CAP, tc.REPLAY_PROJECT_CAP))

    # a buffer much larger than the seed cap, with a marker line right at the
    # start so we can tell a seed-sized projection from a full one
    head = "HEADLINE-" + "h" * 40
    body = "".join(f"body line {i} " + "b" * 40 + "\r\n" for i in range(4000))
    big = head + "\r\n" + body

    # -- an ordinary rebuild (retile / workspace switch): the buffer IS the
    #    live conversation, so the settled projection must project it in full
    live = TerminalAgent(build_spec(
        AgentKind.POWERSHELL, "Live", cwd=str(tmp), pty=True))
    live._pty_buffer.append(big)
    live._pty_bytes = len(big)
    live._pty_total = len(big)
    card = tc.TerminalCard(live)
    seeded_hist = len(card.terminal.screen.history.top)
    check("project: the constructor projects only a screenful, not the cap",
          0 < seeded_hist < 400, seeded_hist)
    check("project: ...and defers the real one", bool(card._pending_replay))

    card.terminal.resize(900, 500)
    card._rerender_restored()
    full_hist = len(card.terminal.screen.history.top)
    check("project: the settled projection is the FULL one",
          full_hist > seeded_hist * 3, (seeded_hist, full_hist))
    check("project: ...and it projects the LIVE buffer, so a busy agent's "
          "rebuilt card is not left holding only the seed",
          full_hist > 1000, full_hist)
    check("project: it records the width it projected at, so the very next "
          "resize check is not a redundant third projection",
          card._proj_cols == card.terminal.screen.columns,
          (card._proj_cols, card.terminal.screen.columns))
    check("project: the pending marker is consumed, so a resize storm "
          "cannot project again", card._pending_replay == "")
    card.detach(); live.dispose(); pump(30)

    # -- a restored snapshot a child has since drawn over is NOT replayed
    #    under it (an agent that comes back running gets a clean terminal)
    seed = "PREVIOUS-RUN-SCREEN\r\n"
    over = TerminalAgent(build_spec(
        AgentKind.POWERSHELL, "Over", cwd=str(tmp), pty=True))
    over.seed_pty_replay(seed)
    card2 = tc.TerminalCard(over)
    check("project: a seed no child has touched is not 'written over'",
          not over.seed_written_over())
    over._pty_buffer.append("the child's own output\r\n")
    check("project: ...but it is once the child writes",
          over.seed_written_over())
    card2.terminal.screen.reset()
    card2._rerender_restored()
    check("project: the previous run's screen is never projected under a "
          "live child", "PREVIOUS-RUN-SCREEN" not in card2.terminal.screen_text())
    card2.detach(); over.dispose(); pump(30)

    # -- the backstop: TerminalView._apply_resize returns EARLY when rows/cols
    #    are unchanged, so sizeChanged is not guaranteed to arrive
    quiet = TerminalAgent(build_spec(
        AgentKind.POWERSHELL, "Quiet", cwd=str(tmp), pty=True))
    quiet._pty_buffer.append(big)
    quiet._pty_bytes = quiet._pty_total = len(big)
    card3 = tc.TerminalCard(quiet)
    check("project: a backstop timer is armed for the settled projection",
          card3._settle_timer.isActive())
    pump(tc.REPLAY_SETTLE_MS + 250)
    check("project: ...and it projects even though sizeChanged never fired",
          card3._pending_replay == ""
          and len(card3.terminal.screen.history.top) > 1000,
          len(card3.terminal.screen.history.top))
    card3.detach(); quiet.dispose(); pump(30)

    # -- dropping the restored screen must cancel the backstop too, or it
    #    fires a moment later and puts back what was just dropped
    dropped = TerminalAgent(build_spec(
        AgentKind.POWERSHELL, "Dropped", cwd=str(tmp), pty=True))
    dropped.seed_pty_replay(seed)
    card4 = tc.TerminalCard(dropped)
    card4.drop_restored_screen()
    check("project: dropping the restored screen stops the backstop",
          not card4._settle_timer.isActive())
    pump(tc.REPLAY_SETTLE_MS + 150)
    check("project: ...so the dropped screen stays dropped",
          "PREVIOUS-RUN-SCREEN" not in card4.terminal.screen_text())
    card4.detach(); dropped.dispose(); pump(30)


def test_replay_reads_each_part_at_its_drawn_size():
    """A card rebuild or a width change must not double a Claude reply.

    Live-reported: a reply's text showed up several times over, each copy a
    little longer. Claude's classic renderer erases its streaming frame by
    moving up one row per line it drew, at the width it was told. The card
    replayed the raw stream at its CURRENT width on every width change and
    rebuild, so the erase missed rows and every older frame stayed stacked
    above the next. The agent now records the view's size at its stream
    offset and the replay feeds each part at the size it was drawn at."""
    from PySide6.QtWidgets import QApplication

    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import TerminalAgent
    from app.widgets.terminal_card import TerminalCard
    from app.widgets.terminal_view import TerminalView

    QApplication.instance() or QApplication([])

    def ink_reply(word, width):
        # the classic renderer's stream: erase the frame's rows, redraw longer
        out, prev = "", 0
        for n in range(4, 40, 6):
            text = word + ": " + " ".join(f"w{i}" for i in range(n))
            if prev:
                out += "\x1b[2K\x1b[1A" * (prev - 1) + "\x1b[2K\r"
            rows = [text[i:i + width] for i in range(0, len(text), width)]
            out += "\r\n".join(rows)
            prev = len(rows)
        return out + "\r\n> \r\n"

    def size(card, rows, cols):        # what TerminalView._apply_resize does
        card.terminal.screen.resize(rows, cols)
        card.terminal.sizeChanged.emit(rows, cols)

    def starts(view, word):
        scr = view.screen
        lines = list(scr.history.top) + [scr.buffer[r] for r in range(scr.lines)]
        return sum(1 for ln in lines
                   if "".join(ln[c].data for c in range(80)).startswith(word))

    agent = TerminalAgent(build_spec(AgentKind.CLAUDE, "Geometry",
                                     cwd=SCRATCH_CWD, pty=True))
    card = TerminalCard(agent)
    card._proj_cols = card.terminal.screen.columns
    size(card, 20, 60)
    agent._on_pty_output("pty", "header\r\n" + ink_reply("Alpha", 60))
    check("geometry: the live view shows the reply once",
          starts(card.terminal, "Alpha:") == 1, starts(card.terminal, "Alpha:"))
    flat = TerminalView(rows=20, cols=40)
    flat.feed(agent.pty_replay())
    check("geometry: (fixture) fed flat at 40 cols the reply doubles",
          starts(flat, "Alpha:") > 1, starts(flat, "Alpha:"))

    fed = []
    real_feed = card.terminal.feed
    card.terminal.feed = lambda d: (fed.append(d), real_feed(d))[1]
    size(card, 20, 40)                 # the card narrows
    check("geometry: a width change does not re-feed a live stream",
          fed == [] and starts(card.terminal, "Alpha:") == 1,
          (len(fed), starts(card.terminal, "Alpha:")))
    del card.terminal.feed
    off40 = agent._pty_total
    agent._on_pty_output("pty", ink_reply("Beta", 40))
    check("geometry: the sizes are recorded at their stream offsets",
          [(off, g.cols) for off, g in agent.replay_geometry()][-2:]
          == [(0, 60), (off40, 40)],
          [(off, g.rows, g.cols) for off, g in agent.replay_geometry()])

    card2 = TerminalCard(agent)        # a retile / workspace switch
    size(card2, 20, 40)
    check("geometry: a rebuilt card shows each reply once",
          starts(card2.terminal, "Alpha:") == 1
          and starts(card2.terminal, "Beta:") == 1,
          (starts(card2.terminal, "Alpha:"), starts(card2.terminal, "Beta:")))
    check("geometry: ...and is back at its own size afterwards",
          (card2.terminal.screen.lines, card2.terminal.screen.columns)
          == (20, 40))

    # a capped replay that starts after a recorded size starts AT that size
    sizes = []
    real_ps = card2.terminal.project_size
    card2.terminal.project_size = lambda r, c: (sizes.append((r, c)),
                                                real_ps(r, c))[1]
    replay = agent.pty_replay()
    card2._clear_for_projection()
    card2._replay_with_marks(replay, cap=len(replay) - off40 - 5,
                             recover=False)
    check("geometry: a capped replay starts at the size in force there",
          sizes[:1] == [(20, 40)] and sizes[-1] == (20, 40), sizes)
    del card2.terminal.project_size

    # a size and a prompt mark at one offset replay in the order they came
    log = []
    agent.note_prompt_submitted("first")
    agent.resize(20, 50)
    agent.note_prompt_submitted("second")
    card2.terminal.project_size = lambda r, c: (log.append(("size", c)),
                                                real_ps(r, c))[1]
    real_anchor = card2.terminal.anchor_line
    card2.terminal.anchor_line = lambda: (log.append(("mark",)),
                                          real_anchor())[1]
    card2._clear_for_projection()
    card2._replay_with_marks(agent.pty_replay(), recover=False)
    tail = [e for e in log if e == ("mark",) or e == ("size", 50)]
    check("geometry: a mark and a resize at one offset keep their order",
          tail == [("mark",), ("size", 50), ("mark",)], log)
    del card2.terminal.project_size, card2.terminal.anchor_line

    # a restart starts a new stream at the view's current size
    agent.begin_fresh_screen()
    check("geometry: a restart keeps the view's size for the new stream",
          [(off, g.cols) for off, g in agent.replay_geometry()] == [(0, 50)],
          [(off, g.cols) for off, g in agent.replay_geometry()])
    card.detach(); card2.detach(); agent.dispose()

    # dropping a restored seed must not leave buffer offsets counting it
    seeded = TerminalAgent(build_spec(AgentKind.CLAUDE, "Seeded",
                                      cwd=SCRATCH_CWD, pty=True))
    seeded.seed_pty_replay("PREVIOUS-RUN " * 50)
    seeded.drop_seeded_screen()
    seeded._on_pty_output("pty", "hello\r\n")
    seeded.note_prompt_submitted("typed")
    check("geometry: offsets after a dropped seed point into the buffer",
          [off for off, _ in seeded.replay_marks()]
          == [len(seeded.pty_replay())],
          ([off for off, _ in seeded.replay_marks()], len(seeded.pty_replay())))
    seeded.dispose()

    # a pristine restored seed records no sizes: the card projects it again
    # at every width, and sizes at its end cut its lines to the narrowest
    restored = TerminalAgent(build_spec(AgentKind.CLAUDE, "Restored",
                                        cwd=SCRATCH_CWD, pty=True))
    seed = "PREVIOUS-RUN " * 50
    restored.seed_pty_replay(seed)
    restored.resize(30, 60)
    restored.resize(30, 120)
    check("geometry: resizes over a pristine seed record no size",
          restored.replay_geometry() == [], restored.replay_geometry())
    restored._on_pty_output("pty", "drawn over\r\n")
    check("geometry: the first bytes after a seed record the view's size",
          [(off, g.cols) for off, g in restored.replay_geometry()]
          == [(len(seed), 120)],
          [(off, g.cols) for off, g in restored.replay_geometry()])
    restored.dispose()

    # a card that never resized (a workspace not shown yet): the first bytes
    # are read at the size the child was spawned at
    unseen = TerminalAgent(build_spec(AgentKind.CLAUDE, "Unseen",
                                      cwd=SCRATCH_CWD, pty=True))
    unseen._on_pty_output("pty", "hello\r\n")
    check("geometry: with no view size the spawn size is recorded",
          [(off, g.rows, g.cols) for off, g in unseen.replay_geometry()]
          == [(0, unseen.worker.rows, unseen.worker.cols)],
          [(off, g.rows, g.cols) for off, g in unseen.replay_geometry()])
    unseen.dispose()


def _reflow_render(width):
    """The rows Claude's classic renderer paints for one conversation at
    `width`: banner, the prompt's echo, a reply whose items wrap with a
    hanging indent, the input box. Every word is unique, so a row that shows
    up twice, or at another width, is the bug and not a coincidence."""
    import textwrap
    rows = ["Claude Code v9", "", "> Explain the sorting algorithms please",
            ""]
    for n in range(1, 9):
        words = " ".join(f"w{n}x{i}" for i in range(30))
        rows += textwrap.wrap(f"{n}. Item {n} {words}", width,
                              subsequent_indent="   ")
    return rows + ["", "-" * width, "> ", "-" * width, "  ? for shortcuts"]


def _conhost_paint(rows, viewport):
    """What conhost sends after a resize, as captured from claude 2.1.296:
    erase each of its rows, home, then the frame row by row, ending on the
    blank row the renderer's cursor sits on, and the caret back up in the
    input box."""
    return ("\x1b[?25l\x1b[H" + "\x1b[2K\x1b[1B" * viewport + "\x1b[H"
            + "\r\n".join(rows) + "\r\n\x1b[2C\x1b[3A\x1b[?25h")


def test_reflow_reprints_scrollback_at_new_size():
    """A resized Claude card shows its whole scrollback at the new width.

    Live-reported: widen an agent's card and only the bottom screenful of a
    reply re-wrapped; everything above kept the old width, and the old
    screen's last rows repeated at the top of the new one. Claude reprints
    the whole conversation on a resize, but ConPTY forwards only one
    screenful of it. The agent now gives the child REFLOW_EXTRA_ROWS more
    rows once it is idle, so the reprint arrives whole, and marks the stream
    so the view drops the old scrollback and lines its screen up with
    conhost's before the child gets its own rows back."""
    from PySide6.QtWidgets import QApplication

    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import (REFLOW_BEGIN, REFLOW_END,
                                    REFLOW_EXTRA_ROWS, AgentStatus,
                                    TerminalAgent)
    from app.widgets.terminal_card import TerminalCard

    QApplication.instance() or QApplication([])
    rows_n = 10

    class Worker:
        """A running child: records each size it is given."""
        def __init__(self):
            self.rows, self.cols, self.sizes = rows_n, 40, []
            self.exit_info = None

        def is_running(self):
            return True

        def resize(self, rows, cols):
            if (rows, cols) == (self.rows, self.cols):
                return False
            self.rows, self.cols = rows, cols
            self.sizes.append((rows, cols))
            return True

        def write(self, data):
            return True

        def flush(self):
            pass

        def dispose(self):
            pass

    def size(card, rows, cols):        # what TerminalView._apply_resize does
        card.terminal.screen.resize(rows, cols)
        card.terminal.sizeChanged.emit(rows, cols)

    def screen_rows(view):
        scr = view.screen
        lines = list(scr.history.top) + [scr.buffer[r]
                                         for r in range(scr.lines)]
        return ["".join(ln[c].data for c in range(scr.columns)).rstrip()
                for ln in lines]

    def mark_row(card, uid):
        view = card.terminal
        line = card._mark_lines.get(uid)
        if line is None:
            return None
        oldest = view.history_pushed() - len(view.screen.history.top)
        return screen_rows(view)[line - oldest]

    narrow, wide = _reflow_render(40), _reflow_render(80)
    agent = TerminalAgent(build_spec(AgentKind.CLAUDE, "Reflow",
                                     cwd=SCRATCH_CWD, pty=True))
    card = TerminalCard(agent)
    card._proj_cols = card.terminal.screen.columns
    agent.worker = worker = Worker()
    size(card, rows_n, 40)
    agent._set_status(AgentStatus.RUNNING)
    agent._prompt_ready = True
    # the conversation streams in at 40 columns, the prompt's Enter on its echo
    agent._on_pty_output("pty", "\r\n".join(narrow[:3]))
    card._on_prompt_submitted("Explain the sorting algorithms please",
                              card.terminal.anchor_line())
    mark = agent.prompt_marks()[-1]
    agent._on_pty_output("pty", "\r\n" + "\r\n".join(narrow[3:])
                         + "\r\n\x1b[2C\x1b[3A")
    check("reflow: (fixture) the prompt's milestone sits on its echo",
          mark_row(card, mark.uid) == narrow[2], mark_row(card, mark.uid))

    size(card, rows_n, 80)             # the card widens
    agent._on_pty_output("pty", _conhost_paint(wide[-rows_n:], rows_n))
    check("reflow: (fixture) one screenful re-wraps, the rows above do not",
          any(len(t) <= 40 and t.startswith("   w1x")
              for t in screen_rows(card.terminal)))
    check("reflow: a resized Claude agent owes a reflow",
          agent._reflow_due and agent._reflow_timer.isActive())

    # still busy: the extra rows wait, or a streaming reply would erase each
    # frame by more rows than the card has
    agent._busy = True
    agent._reflow_tick()
    check("reflow: nothing starts while the agent is busy",
          worker.sizes[-1] == (rows_n, 80) and agent._reflow_due
          and agent._reflow_timer.isActive(), worker.sizes)
    agent._busy = False

    agent._reflow_tick()
    tall = rows_n + REFLOW_EXTRA_ROWS
    check("reflow: idle, the child gets the extra rows",
          worker.sizes[-1] == (tall, 80) and agent._reflow_step == "tall",
          worker.sizes)
    check("reflow: a repaint wiggle keeps out of it",
          agent.request_repaint() is False)
    agent._on_pty_output("pty", _conhost_paint(wide, tall))
    check("reflow: the reprint's first byte marks where the old scrollback "
          "ends", agent.pty_replay().count(REFLOW_BEGIN) == 1
          and agent.reflowed_at > mark.pos)
    agent._end_reflow()
    check("reflow: then the child gets the card's own rows back",
          worker.sizes[-1] == (rows_n, 80)
          and agent.pty_replay().endswith(REFLOW_END), worker.sizes)
    agent._on_pty_output("pty", _conhost_paint(wide[-rows_n:], rows_n))

    got = screen_rows(card.terminal)
    want = [t.rstrip() for t in wide] + [""]
    check("reflow: the whole scrollback is at the new width, each row once",
          got == want,
          [t for t in got if t not in want][:3] or (len(got), len(want)))
    check("reflow: the milestone kept by the agent, found on the reprint",
          mark in agent.prompt_marks() and mark_row(card, mark.uid) == wide[2],
          mark_row(card, mark.uid))

    # a card rebuild replays the stream, markers included, to the same screen
    # (the full projection _rerender_restored runs once the card is sized)
    card2 = TerminalCard(agent)
    size(card2, rows_n, 80)
    card2._clear_for_projection()
    card2._replay_with_marks(agent.pty_replay())
    check("reflow: a rebuilt card replays to the same scrollback",
          screen_rows(card2.terminal) == got,
          (len(screen_rows(card2.terminal)), len(got)))
    check("reflow: ...with the milestone on its echo",
          mark_row(card2, mark.uid) == wide[2], mark_row(card2, mark.uid))
    check("reflow: a same-size rebuild owes no reflow",
          not agent._reflow_due, worker.sizes)

    # a submit while the child has the extra rows gives the card's back first
    size(card, rows_n, 60)
    agent._reflow_tick()
    agent._on_pty_output("pty", _conhost_paint(_reflow_render(60),
                                               rows_n + REFLOW_EXTRA_ROWS))
    agent.write("next question\r")
    check("reflow: a submit ends the reflow before its reply streams",
          agent._reflow_step == "" and worker.sizes[-1] == (rows_n, 60),
          worker.sizes)

    # a child that never answers costs no scrollback
    size(card, rows_n, 70)
    agent._awaiting_reply = False
    before = screen_rows(card.terminal)
    agent._reflow_tick()
    agent._end_reflow()
    check("reflow: no reprint, no wipe",
          screen_rows(card.terminal) == before
          and agent.pty_replay().count(REFLOW_BEGIN) == 2,
          agent.pty_replay().count(REFLOW_BEGIN))

    # a card that read the transcript after the prompt was typed (a rebuilt
    # one) placed that prompt already: the live milestone leaves it there
    # and never binds to a later line that quotes it
    import time
    spec = agent.spec
    card._recover_key = (spec.provider, spec.cwd, spec.session_id)
    card._recover_prompts = [mark.text]
    card._recover_prompts_ts = time.time()
    quoted = _reflow_render(50)
    quoted.insert(-5, "> " + mark.text + ", again")
    size(card, rows_n, 50)
    agent._reflow_tick()
    agent._on_pty_output("pty", _conhost_paint(quoted,
                                               rows_n + REFLOW_EXTRA_ROWS))
    agent._end_reflow()
    agent._on_pty_output("pty", _conhost_paint(quoted[-rows_n:], rows_n))
    view = card.terminal
    oldest = view.history_pushed() - len(view.screen.history.top)
    found = [screen_rows(view)[line - oldest] for line, _ in card._recovered]
    check("reflow: a prompt the transcript holds is placed on its echo",
          found == [quoted[2]], found)
    check("reflow: ...and its live milestone does not take the quoting line",
          mark_row(card, mark.uid) is None, mark_row(card, mark.uid))

    # a task typed while the child has the extra rows gives the card's back
    # first: the whole-conversation reprint could hold the task's words and
    # release its Enter before Claude drew it
    size(card, rows_n, 65)
    agent._reflow_tick()
    agent._on_pty_output("pty", _conhost_paint(_reflow_render(65),
                                               rows_n + REFLOW_EXTRA_ROWS))
    agent._write_task_to_pty("Explain the sorting algorithms please")
    check("reflow: a typed task ends the reflow before its text goes in",
          agent._reflow_step == "" and worker.sizes[-1] == (rows_n, 65),
          worker.sizes)
    agent._pending_submits.clear()

    # other providers and stopped children are left alone
    codex = TerminalAgent(build_spec(AgentKind.OPENAI, "Codex",
                                     cwd=SCRATCH_CWD, pty=True))
    codex.worker = Worker()
    codex.resize(rows_n, 90)
    check("reflow: only Claude reprints on a resize, so only Claude reflows",
          not codex._reflow_due)
    agent._set_status(AgentStatus.EXITED_OK)
    check("reflow: a child that stops owes nothing",
          not agent._reflow_due and agent._reflow_step == "")
    card.detach(); card2.detach(); agent.dispose(); codex.dispose()


def test_redraw_from_the_wrong_row_leaves_no_copy_in_scrollback():
    """A ConPTY frame that scrolls rows off but leaves the screen as it was
    pushed copies, not conversation, and the view takes them back.

    The bytes copy the shape of two real saved screens. After Claude's idle
    recap, it redrew its frame starting 4 rows too low: ConPTY sent a repaint
    from row 4 down plus newlines on the last row, so 4 rows scrolled off
    while the screen ended identical. Those rows were a reply paragraph
    already on screen, and the scrollback showed it twice."""
    import pyte
    from PySide6.QtWidgets import QApplication
    from app.widgets import terminal_view as tvm
    from app.widgets.terminal_view import TerminalView

    QApplication.instance() or QApplication([])
    rows, cols = 10, 40

    def rt(line):
        return "".join(line[x].data for x in range(cols)).rstrip()

    def hist(v):
        return [rt(r) for r in v.screen.history.top]

    def screen(v):
        return [rt(v.screen.buffer[y]) for y in range(rows)]

    def conversation(v, n=20):
        for i in range(n):
            v.feed(f"reply paragraph line {i:02d}\r\n")

    def wrong_row_redraw(texts, k=4):
        # cursor sits on the bottom row; go up to row k-1, erase it, then
        # paint the same screen one row lower per newline, running k rows
        # past the bottom (what ConPTY sent for Claude's redraw)
        out = ["\x1b[?25h\x1b[?25l\r", f"\x1b[{rows - k}A\x1b[K"]
        for t in texts:
            out.append("\r\n" + t + "\x1b[K")
        return "".join(out) + "\x1b[?25h"

    v = TerminalView(rows=rows, cols=cols)
    conversation(v)
    hist0, screen0, pushed0 = hist(v), screen(v), v.history_pushed()
    frame = wrong_row_redraw(screen0)

    raw = tvm._new_history_screen(cols, rows)
    st = pyte.Stream(raw)
    for i in range(20):
        st.feed(f"reply paragraph line {i:02d}\r\n")
    st.feed(frame)
    check("redraw: the bytes really push 4 copied rows (else this proves "
          "nothing)", len(raw.history.top) == len(hist0) + 4,
          len(raw.history.top))

    v.feed(frame)
    check("redraw: the screen is unchanged", screen(v) == screen0, screen(v))
    check("redraw: no copied rows reach the scrollback", hist(v) == hist0,
          hist(v)[-6:])
    check("redraw: line ids stay where they were",
          v.history_pushed() == pushed0, v.history_pushed())

    # a frame split across two chunks is still one frame
    v2 = TerminalView(rows=rows, cols=cols)
    conversation(v2)
    cut = len(frame) // 2
    v2.feed(frame[:cut])
    v2.feed(frame[cut:])
    check("redraw: a frame split over two chunks drops its copies too",
          hist(v2) == hist0 and screen(v2) == screen0, hist(v2)[-6:])

    # a replay feeds the whole stream at once and must come out the same
    v3 = TerminalView(rows=rows, cols=cols)
    v3.feed("".join(f"reply paragraph line {i:02d}\r\n" for i in range(20))
            + frame)
    check("redraw: a replay in one feed drops the same rows",
          hist(v3) == hist0 and screen(v3) == screen0, hist(v3)[-6:])

    # scrolled back while it happens: the view stays on the same text
    v4 = TerminalView(rows=rows, cols=cols)
    conversation(v4)
    v4.scroll_by(5)
    seen = v4.visible_text()
    v4.feed(frame)
    check("redraw: a scrolled-back view stays on the same text",
          v4.scroll_offset() == 5 and v4.visible_text() == seen,
          (v4.scroll_offset(), v4.visible_text()))
    # ...also when the frame is split after some of its pushes: the first
    # chunk grows the offset for them, the second takes them back
    v11 = TerminalView(rows=rows, cols=cols)
    conversation(v11)
    v11.scroll_by(5)
    seen = v11.visible_text()
    cut = frame.rindex("\r\n")
    v11.feed(frame[:cut])
    check("redraw: the split frame's first chunk pushed rows (else this "
          "proves nothing)", v11.scroll_offset() > 5, v11.scroll_offset())
    v11.feed(frame[cut:])
    check("redraw: a frame split after its pushes keeps the view in place",
          hist(v11) == hist0 and v11.scroll_offset() == 5
          and v11.visible_text() == seen,
          (v11.scroll_offset(), v11.visible_text()))

    # a full history: the pushes evicted rows, which is not a wipe
    v5 = TerminalView(rows=rows, cols=cols)
    conversation(v5, tvm.HISTORY_LINES + 30)
    wiped = []
    v5.historyCleared.connect(lambda: wiped.append(1))
    full = hist(v5)
    v5.feed(wrong_row_redraw(screen(v5)))
    check("redraw: with history full it is not read as a wipe",
          not wiped, wiped)
    check("redraw: ...and the rows its pushes evicted come back",
          hist(v5) == full, (len(hist(v5)), len(full), hist(v5)[:2]))

    # ordinary output keeps every row it scrolls off
    v6 = TerminalView(rows=rows, cols=cols)
    conversation(v6)
    v6.feed("\x1b[?25lnew line A\r\nnew line B\r\n\x1b[?25h")
    check("redraw: ordinary output keeps its scrolled-off rows",
          hist(v6) == hist0 + screen0[:2], hist(v6)[-3:])

    # the same text in new colors changed what the screen shows
    v10 = TerminalView(rows=rows, cols=cols)
    conversation(v10)
    v10.feed(wrong_row_redraw(["\x1b[31m" + t + "\x1b[0m" for t in screen0]))
    check("redraw: a recolored screen keeps its scrolled-off rows",
          len(hist(v10)) == len(hist0) + 4, len(hist(v10)))

    # a screen that repeats every k rows can't be told apart from real
    # output scrolling, so its rows stay
    v7 = TerminalView(rows=rows, cols=cols)
    for _ in range(30):
        v7.feed("y\r\n")
    before = len(v7.screen.history.top)
    v7.feed("\x1b[?25ly\r\ny\r\ny\r\n\x1b[?25h")
    check("redraw: a repeating screen keeps its scrolled-off rows",
          len(v7.screen.history.top) == before + 3,
          (before, len(v7.screen.history.top)))

    # printing the same text twice is real output, even though the screen
    # ends the same: it scrolled at least a full screen
    v8 = TerminalView(rows=rows, cols=cols)
    conversation(v8)
    conversation(v8)
    check("redraw: the same text printed twice keeps both copies",
          len(hist(v8)) == len(hist0) + 20, len(hist(v8)))
    v9 = TerminalView(rows=rows, cols=cols)
    conversation(v9)
    v9.feed("".join(f"reply paragraph line {i:02d}\r\n" for i in range(20)))
    check("redraw: ...also when it arrives in one chunk",
          len(hist(v9)) == len(hist0) + 20, len(hist(v9)))


def test_repaint_from_the_top_leaves_no_copy_in_scrollback():
    """Claude repainting a frame taller than the card from the top row pushes
    the frame's own top into the scrollback a second time, and the view
    takes those rows back even when the repaint changed a row on screen.

    The bytes copy the shape of a live capture (claude 2.1.303 at 25x76,
    Ctrl+O twice over a long reply) and of six agents' saved screens: ConPTY
    moves the cursor up to the top row, writes the whole frame, and the rows
    past the bottom scroll off. Those rows equal the ones that end the
    scrollback. The repaint here also changes the footer, which is what let
    a reply paragraph show up three times over in a card: the older rule
    only takes copies back when the screen ends exactly as it was."""
    import pyte
    from PySide6.QtWidgets import QApplication
    from app.widgets import terminal_view as tvm
    from app.widgets.terminal_view import TerminalView

    QApplication.instance() or QApplication([])
    rows, cols = 10, 40
    lines = [f"reply paragraph line {i:02d}" for i in range(20)]
    printed = "".join(t + "\r\n" for t in lines) + "-- footer --\r\n"

    def rt(line):
        return "".join(line[x].data for x in range(cols)).rstrip()

    def hist(v):
        return [rt(r) for r in v.screen.history.top]

    def screen(v):
        return [rt(v.screen.buffer[y]) for y in range(rows)]

    def repaint(frame):
        # the cursor sits on the blank bottom row; up to the top row, then
        # the whole frame and the row the cursor parks on
        return ("\x1b[?25l\r\x1b[%dA" % (rows - 1)
                + "\r\n".join(frame) + "\r\n\x1b[?25h")

    # the frame: the reply from line 08 down, 4 rows taller than the card
    v = TerminalView(rows=rows, cols=cols, claude_repaints=True)
    v.feed(printed)
    hist0, screen0, pushed0 = hist(v), screen(v), v.history_pushed()
    check("repaint: the reply's top is in the scrollback (else this proves "
          "nothing)", hist0[-4:] == lines[8:12], hist0[-4:])
    frame = lines[8:] + ["-- footer, new hint --"]
    bytes_ = repaint(frame)

    raw = tvm._new_history_screen(cols, rows)
    pyte.Stream(raw).feed(printed + bytes_)
    check("repaint: the bytes really push 4 copied rows",
          [rt(r) for r in raw.history.top] == hist0 + lines[8:12],
          [rt(r) for r in raw.history.top][-6:])

    v.feed(bytes_)
    want_screen = lines[12:] + ["-- footer, new hint --", ""]
    check("repaint: the screen shows the repainted frame",
          screen(v) == want_screen and screen(v) != screen0, screen(v))
    check("repaint: no copied rows reach the scrollback", hist(v) == hist0,
          hist(v)[-6:])
    check("repaint: line ids stay where they were",
          v.history_pushed() == pushed0, v.history_pushed())

    # a frame split anywhere is judged whole, and a replay in one feed
    # drops the same rows
    for cut in (5, len(bytes_) // 2, bytes_.rindex("\r\n") + 1,
                len(bytes_) - 3):
        v2 = TerminalView(rows=rows, cols=cols, claude_repaints=True)
        v2.feed(printed)
        v2.feed(bytes_[:cut])
        v2.feed(bytes_[cut:])
        check(f"repaint: a frame cut at {cut} drops its copies too",
              hist(v2) == hist0 and screen(v2) == want_screen, hist(v2)[-6:])
    v3 = TerminalView(rows=rows, cols=cols, claude_repaints=True)
    v3.feed(printed + bytes_)
    check("repaint: a replay in one feed drops the same rows",
          hist(v3) == hist0 and screen(v3) == want_screen, hist(v3)[-6:])

    # the recap grew the frame by 2 rows: the 4 copies go, and the 2 rows
    # it scrolled off for real stay
    v4 = TerminalView(rows=rows, cols=cols, claude_repaints=True)
    v4.feed(printed)
    v4.feed(repaint(lines[8:] + ["recap one", "recap two", "-- footer --"]))
    check("repaint: a grown frame keeps the rows it scrolled off",
          hist(v4) == hist0 + lines[12:14], hist(v4)[-6:])
    check("repaint: ...and shows its new rows",
          screen(v4) == lines[14:] + ["recap one", "recap two",
                                      "-- footer --", ""], screen(v4))

    # scrolled back while it happens: the view stays on the same text
    v5 = TerminalView(rows=rows, cols=cols, claude_repaints=True)
    v5.feed(printed)
    v5.scroll_by(3)
    seen = v5.visible_text()
    v5.feed(bytes_)
    check("repaint: a scrolled-back view stays on the same text",
          v5.scroll_offset() == 3 and v5.visible_text() == seen,
          (v5.scroll_offset(), v5.visible_text()))

    # a full history: the rows the copies evicted come back
    v6 = TerminalView(rows=rows, cols=cols, claude_repaints=True)
    many = [f"older line {i:04d}" for i in range(tvm.HISTORY_LINES)]
    v6.feed("".join(t + "\r\n" for t in many) + printed)
    wiped = []
    v6.historyCleared.connect(lambda: wiped.append(1))
    full = hist(v6)
    check("repaint: the history is full (else this proves nothing)",
          len(full) == tvm.HISTORY_LINES, len(full))
    v6.feed(bytes_)
    check("repaint: with history full it is not read as a wipe",
          not wiped, wiped)
    check("repaint: ...and the rows the copies evicted come back",
          hist(v6) == full, (hist(v6)[:2], hist(v6)[-2:]))
    # ...also when the frame grew and keeps 2 of its 6 pushes: history is a
    # window, so it holds the newest rows as if only those 2 were pushed
    v6b = TerminalView(rows=rows, cols=cols, claude_repaints=True)
    v6b.feed("".join(t + "\r\n" for t in many) + printed)
    v6b.feed(repaint(lines[8:] + ["recap one", "recap two", "-- footer --"]))
    want = (many + lines[:14])[-tvm.HISTORY_LINES:]
    check("repaint: a grown frame on a full history keeps the right window",
          hist(v6b) == want, (hist(v6b)[:2], hist(v6b)[-3:]))

    # output that never went to the top row keeps a repeated line
    v7 = TerminalView(rows=rows, cols=cols, claude_repaints=True)
    v7.feed("".join("same line\r\n" for _ in range(rows + 5)))
    before = hist(v7)
    v7.feed("\x1b[?25lsame line\r\n\x1b[?25h")
    check("repaint: a line printed twice without a jump stays",
          hist(v7) == before + ["same line"], len(hist(v7)) - len(before))

    # a jump to the top followed by new text keeps every row it scrolls
    v8 = TerminalView(rows=rows, cols=cols, claude_repaints=True)
    v8.feed(printed)
    fresh = [f"fresh text {i:02d}" for i in range(rows + 2)]
    v8.feed("\x1b[?25l\x1b[%dA\r" % (rows - 1)
            + "\x1b[K\r\n".join(fresh) + "\x1b[K\r\n\x1b[?25h")
    check("repaint: new text after a jump keeps its scrolled-off rows",
          hist(v8) == hist0 + fresh[:3], hist(v8)[-4:])

    # the same text in new colors is new output, so it stays (a new footer
    # keeps the older rule, which reads an unchanged screen, out of it)
    v11 = TerminalView(rows=rows, cols=cols, claude_repaints=True)
    v11.feed(printed)
    v11.feed(repaint(["\x1b[31m" + t + "\x1b[0m" for t in lines[8:12]]
                     + lines[12:] + ["-- footer, new hint --"]))
    check("repaint: recolored rows after a jump stay",
          hist(v11) == hist0 + lines[8:12], hist(v11)[-5:])

    # clearing the screen and printing the same text again is real output:
    # the cursor goes home with ESC[H, not up, so both prints stay
    v10 = TerminalView(rows=rows, cols=cols, claude_repaints=True)
    v10.feed(printed)
    v10.feed("\x1b[?25l\x1b[H\x1b[2J" + printed + "\x1b[?25h")
    check("repaint: clear and print the same text again keeps both",
          hist(v10) == hist0 + hist0, (len(hist(v10)), hist(v10)[-3:]))

    # a blank row after a blank row proves nothing, so it stays
    v9 = TerminalView(rows=rows, cols=cols, claude_repaints=True)
    v9.feed(printed + "\r\n" * rows)
    before = hist(v9)
    check("repaint: the history ends on a blank row (else this proves "
          "nothing)", before[-1] == "", before[-2:])
    v9.feed("\x1b[?25l\x1b[%dA\r\x1b[2K" % (rows - 1)
            + "\r\n" * rows + "\x1b[?25h")
    check("repaint: a blank copy stays", hist(v9) == before + [""],
          hist(v9)[-3:])

    # only a Claude card takes copies back: another program's bytes could
    # mean a reprint on purpose
    v12 = TerminalView(rows=rows, cols=cols)
    v12.feed(printed + bytes_)
    check("repaint: a view without claude_repaints keeps the rows",
          hist(v12) == hist0 + lines[8:12], hist(v12)[-5:])
    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import TerminalAgent
    from app.widgets.terminal_card import TerminalCard
    seen = {}
    for kind in (AgentKind.CLAUDE, AgentKind.OPENAI):
        agent = TerminalAgent(build_spec(kind, "Repaint", cwd=SCRATCH_CWD))
        card = TerminalCard(agent)
        seen[kind.value] = (card.terminal is not None
                            and card.terminal._claude_repaints)
        card.detach()
        card.close()
        agent.deleteLater()
    check("repaint: a Claude card turns the rule on, a Codex card doesn't",
          seen == {"claude": True, "openai": False}, seen)


def test_repaint_take_back_edges():
    """The repaint rule (_drop_repaint_copies) where the stream gets awkward:
    two repaints in one frame, a frame split around a paint while scrolled
    back, a mode switch in the same chunk as the frame, and a reprint the
    stream never closed."""
    from PySide6.QtWidgets import QApplication
    from app.terminal_agent import REFLOW_BEGIN
    from app.widgets.terminal_view import TerminalView

    QApplication.instance() or QApplication([])
    rows, cols = 10, 40
    lines = [f"reply paragraph line {i:02d}" for i in range(20)]
    printed = "".join(t + "\r\n" for t in lines) + "-- footer --\r\n"

    def rt(line):
        return "".join(line[x].data for x in range(cols)).rstrip()

    def hist(v):
        return [rt(r) for r in v.screen.history.top]

    def frame(rows_):
        return ("\r\x1b[%dA" % (rows - 1) + "\r\n".join(rows_) + "\r\n")

    def view(scrolled=0):
        v = TerminalView(rows=rows, cols=cols, claude_repaints=True)
        v.feed(printed)
        if scrolled:
            v.scroll_by(scrolled)
        return v

    hist0 = hist(view())
    once = frame(lines[8:] + ["-- footer, new hint --"])

    # two repaints before the frame ends: both sets of copies go
    v = view()
    v.feed("\x1b[?25l" + once + once + "\x1b[?25h")
    check("repaint-edge: two repaints in one frame leave no copy",
          hist(v) == hist0, hist(v)[-6:])

    # a frame that grew, cut after its first 2 pushes, with a paint in
    # between: the take-back brings (pushed, len) back to the value the
    # paint cached for other rows
    grown = ("\x1b[?25l" + frame(lines[8:] + ["recap one", "recap two",
                                              "-- footer --"]) + "\x1b[?25h")
    cut = 0
    for _ in range(rows + 1):
        cut = grown.index("\r\n", cut) + 2
    v = view(scrolled=3)
    p0 = v.history_pushed()
    v.feed(grown[:cut])
    check("repaint-edge: (fixture) the cut lands after 2 pushes",
          v.history_pushed() == p0 + 2, v.history_pushed() - p0)
    v.visible_text()                       # a paint caches the history
    v.feed(grown[cut:])
    check("repaint-edge: (fixture) the grown frame keeps 2 of its rows",
          hist(v) == hist0 + lines[12:14], hist(v)[-4:])
    cached = v._view_state()[0]
    check("repaint-edge: a scrolled-back view paints the rows history holds",
          [rt(r) for r in cached] == hist(v), [rt(r) for r in cached][-4:])

    # a mode switch after the frame, in the same chunk: the frame was on the
    # main screen, and a feed cut anywhere agrees
    v = view()
    v.feed("\x1b[?25l" + once + "\x1b[?25h\x1b[?1049h")
    check("repaint-edge: a frame before ESC[?1049h in its chunk drops copies",
          hist(v) == hist0, hist(v)[-6:])
    alt = "\x1b[?1049h\x1b[?25l" + once + "\x1b[?25h\x1b[?1049l"
    v, v2 = view(), view()
    v.feed(alt)
    for part in alt.split("\x1b[?25h"):
        v2.feed(part if part.startswith("\x1b[?1049l") else part + "\x1b[?25h")
    check("repaint-edge: a frame on the alternate screen keeps its rows, "
          "however the chunk is cut",
          hist(v) == hist(v2) == hist0 + lines[8:12], hist(v)[-6:])

    # a reprint the stream never closed (the app quit mid-reflow) ends when
    # the card drops that screen for the next child
    v = view()
    v.feed(REFLOW_BEGIN + "reprinted\r\n")
    check("repaint-edge: (fixture) an open reprint turns the rule off",
          v._reflowing)
    v.note_history_cleared()
    v.screen.reset()
    check("repaint-edge: a dropped screen ends the reprint", not v._reflowing)
    v.feed(printed + "\x1b[?25l" + once + "\x1b[?25h")
    check("repaint-edge: ...and the next repaint's copies go",
          hist(v) == hist0, hist(v)[-6:])


def _claude_resize_redraw(lines, child_rows, width=0):
    """What claude 2.1.316's classic renderer sends for a resize (captured in
    a pywinpty pty): hide the cursor, erase rows from the home position down,
    home again, then the lines that filled the screen, each followed by a
    line break, the last one parking the cursor on the blank bottom row. It
    picks those lines by the rows they took before the resize, so at a
    `width` that wraps one of them onto one more row it writes past the
    bottom of the screen, and the card scrolls."""
    shown = lines[-(child_rows - 1):]
    if width:
        shown = [t[i:i + width] for t in shown
                 for i in range(0, max(len(t), 1), width)]
    return ("\x1b[?25l\x1b[2D\x1b[3B\x1b[H" + "\x1b[2K\x1b[1B" * child_rows
            + "\x1b[H" + "".join(t + "\r\n" for t in shown) + "\x1b[?25h")


def test_requested_redraw_takes_back_rows_it_brought_back():
    """REPAINT_DONE (TerminalAgent.request_repaint) takes out of the
    scrollback the rows Claude's redraw pulled back onto the screen.

    The shape is a live capture's (claude 2.1.316 at 30x155): the / menu
    scrolled 14 rows into the scrollback to make room, closing it left the
    input box above 15 blank rows, and the redraw that request_repaint asks
    for pinned the box back to the bottom, which puts those 14 rows on screen
    while they were still in the scrollback. Scrolling up showed them twice,
    and once new output scrolled them off they stayed doubled."""
    from PySide6.QtWidgets import QApplication
    from app.terminal_agent import REPAINT_DONE
    from app.widgets import terminal_view as tvm
    from app.widgets.terminal_view import TerminalView

    QApplication.instance() or QApplication([])
    rows, cols = 10, 40
    output = [f"reply paragraph line {i:02d}" for i in range(20)] + [
        ">", "-- footer --"]
    k = 3                                    # rows the dropdown scrolled off
    first = len(output) - (rows - 1)         # the row the screen starts at

    def rt(line):
        return "".join(line[x].data for x in range(cols)).rstrip()

    def hist(v):
        return [rt(r) for r in v.screen.history.top]

    def screen(v):
        return [rt(v.screen.buffer[y]) for y in range(rows)]

    def stranded(v, before=()):
        """The conversation, the cursor on the blank row under the footer,
        then a 3-row dropdown opened there and closed again."""
        v.feed("".join(t + "\r\n" for t in list(before) + output))
        v.feed("".join(f"menu item {i}\r\n" for i in range(k)))
        v.feed("\x1b[1A\x1b[2K" * k)
        return v

    redraw = (_claude_resize_redraw(output, rows - 1)
              + _claude_resize_redraw(output, rows))
    redrawn = output[first:] + [""]

    v = stranded(TerminalView(rows=rows, cols=cols, claude_repaints=True))
    check("redraw-back: (fixture) the box is stranded above blank rows",
          screen(v)[rows - k - 1:] == [""] * (k + 1)
          and screen(v)[rows - k - 2] == "-- footer --", screen(v))
    check("redraw-back: (fixture) the dropdown pushed its rows",
          hist(v) == output[:first + k], hist(v)[-4:])
    v.feed(redraw)
    check("redraw-back: (fixture) the redraw pins the box back down",
          screen(v) == redrawn, screen(v))
    check("redraw-back: (fixture) those rows are on screen and in history",
          hist(v)[-k:] == screen(v)[:k], hist(v)[-k:])
    pushed = v.history_pushed()
    v.feed(REPAINT_DONE)
    check("redraw-back: REPAINT_DONE takes them out of the scrollback",
          hist(v) == output[:first] and screen(v) == redrawn, hist(v)[-4:])
    check("redraw-back: ...and they keep their line ids as screen rows",
          v.history_pushed() == pushed - k, v.history_pushed())
    v.feed("".join(f"new output {i}\r\n" for i in range(4)))
    check("redraw-back: later output scrolls each row off once",
          hist(v) == output[:first + 4], hist(v)[-6:])

    # the marker in the same feed as the redraw, as a replay meets it
    v2 = stranded(TerminalView(rows=rows, cols=cols, claude_repaints=True))
    v2.feed(redraw + REPAINT_DONE)
    check("redraw-back: a replay in one feed takes back the same rows",
          hist(v2) == output[:first], hist(v2)[-4:])

    # scrolled back while the marker lands: the view stays on its top row,
    # and a selection keeps its text
    v3 = stranded(TerminalView(rows=rows, cols=cols, claude_repaints=True))
    v3.feed(redraw)
    v3.scroll_by(6)
    top_row = v3.visible_text().splitlines()[0]
    v3._sel_anchor, v3._sel_end = (0, 0), (1, 25)
    picked = v3.selected_text()
    v3.feed(REPAINT_DONE)
    check("redraw-back: a scrolled-back view keeps its top row",
          v3.scroll_offset() == 6 - k
          and v3.visible_text().splitlines()[0] == top_row,
          (v3.scroll_offset(), v3.visible_text().splitlines()[:2]))
    check("redraw-back: ...and its selection keeps its text",
          picked and v3.selected_text() == picked,
          (picked, v3.selected_text()))
    for sel in (((-6, 0), (-5, 25)), ((4, 0), (5, 25))):
        v4 = stranded(TerminalView(rows=rows, cols=cols,
                                   claude_repaints=True))
        v4.feed(redraw)
        v4._sel_anchor, v4._sel_end = sel
        picked = v4.selected_text()
        v4.feed(REPAINT_DONE)
        check(f"redraw-back: a live selection at rows {sel[0][0]} to "
              f"{sel[1][0]} keeps its text",
              picked and v4.selected_text() == picked,
              (picked, v4.selected_text()))

    # a redraw that brought nothing back leaves the scrollback alone
    v5 = TerminalView(rows=rows, cols=cols, claude_repaints=True)
    v5.feed("".join(t + "\r\n" for t in output))
    before = hist(v5)
    v5.feed(redraw + REPAINT_DONE)
    check("redraw-back: nothing brought back, nothing taken",
          hist(v5) == before == output[:first] and screen(v5) == redrawn,
          hist(v5)[-3:])

    # output that repeats where the scrollback meets the screen matches
    # cell for cell too, and it is real: the marker takes none of it
    same = "the same long line of real output"
    rep = ([f"reply paragraph line {i:02d}" for i in range(12)]
           + [same] * 10 + [">", "-- footer --"])
    v8 = TerminalView(rows=rows, cols=cols, claude_repaints=True)
    v8.feed("".join(t + "\r\n" for t in rep))
    before = hist(v8)
    check("redraw-back: (fixture) repeated rows straddle the screen's top",
          before[-3:] == [same] * 3 and screen(v8)[:3] == [same] * 3,
          (before[-3:], screen(v8)[:3]))
    v8.feed(_claude_resize_redraw(rep, rows - 1)
            + _claude_resize_redraw(rep, rows) + REPAINT_DONE)
    check("redraw-back: rows that repeat across the screen's top stay",
          hist(v8) == before, hist(v8)[-4:])

    # only a Claude card acts on it
    v6 = stranded(TerminalView(rows=rows, cols=cols))
    v6.feed(redraw + REPAINT_DONE)
    check("redraw-back: a view without claude_repaints keeps its rows",
          hist(v6) == output[:first + k], hist(v6)[-4:])

    # a full history: the rows the dropdown evicted come back in front
    many = [f"older line {i:04d}" for i in range(tvm.HISTORY_LINES)]
    v7 = stranded(TerminalView(rows=rows, cols=cols, claude_repaints=True),
                  before=many)
    full_before = (many + output[:first])[-tvm.HISTORY_LINES:]
    v7.feed(redraw + REPAINT_DONE)
    check("redraw-back: on a full history the evicted rows come back",
          hist(v7) == full_before, (hist(v7)[:2], hist(v7)[-2:]))


def test_doubled_scrollback_rows_are_reported():
    """A Claude card says when doubled rows reach its scrollback past every
    take-back rule (TerminalView.duplicateRowsSeen), and the agent turns that
    into a RENDER-DUP line and a dump of its stream (note_render_dup).

    The positive case is the one a user screenshotted: a reply row three
    times over, left by request_repaint's old one-column wiggle. Claude
    redraws one column narrower, a row that reached the last column wraps
    onto one more, and the redraw's extra row pushes a copy of the screen's
    top row (claude 2.1.316 at 30 and 36 rows)."""
    import json
    import os
    from PySide6.QtWidgets import QApplication
    from app import render_dump
    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import TerminalAgent
    from app.widgets.terminal_card import TerminalCard
    from app.widgets.terminal_view import TerminalView

    QApplication.instance() or QApplication([])
    rows, cols = 10, 40
    para = "The heading block reads as floaty since"     # 39 columns
    output = ([f"reply line {i:02d} of a prose paragraph" for i in range(20)]
              + [para, "x" * cols, "", "> ", "-- footer --"])
    first = len(output) - (rows - 1)         # the row the screen starts at

    def view(claude=True):
        v = TerminalView(rows=rows, cols=cols, claude_repaints=claude)
        seen = []
        v.duplicateRowsSeen.connect(seen.append)
        v.feed("".join(t + "\r\n" for t in output))
        return v, seen

    # the old wiggle, twice: the row that reached the last column wraps
    # onto one more, so each narrow redraw writes one row past the bottom
    # and pushes a copy of the screen's top row
    wiggle = (_claude_resize_redraw(output, rows, width=cols - 1)
              + _claude_resize_redraw(output, rows))
    v, seen = view()
    v.feed(wiggle)
    check("dup-report: (fixture) one narrow redraw pushes one copy",
          not seen and v.history_pushed() == first + 1, v.history_pushed())
    v.feed(wiggle)
    check("dup-report: the second copy is reported as a row repeated",
          len(seen) == 1 and seen[0]["period"] == 1
          and seen[0]["text"] == output[first]
          and (seen[0]["rows"], seen[0]["cols"]) == (rows, cols), seen)

    # a doubled block: three rows printed again right after themselves
    v, seen = view()
    block = ["first doubled reply row of prose", "second doubled reply row too",
             "third doubled reply row as well"]
    v.feed("\r\n" + "\r\n".join(block + block) + "\r\n" + "\r\n" * rows)
    check("dup-report: a block repeated right after itself is reported",
          len(seen) == 1 and seen[0]["period"] == 3, seen)

    # what repeats legitimately stays quiet
    v, seen = view()
    todo = ["  [ ] Switch request_repaint to a height wiggle",
            "  [ ] Pull back the rows a redraw brings back",
            "  [ ] Report doubled rows with the stream"]
    v.feed("\r\n" + "\r\n".join(
        todo + ["", "  Read 3 files (ctrl+o to expand)", ""] + todo
        + ["─" * 40, "─" * 40, "    }", "    }"] + [""] * rows))
    check("dup-report: a list printed again further down, rules and short "
          "lines are not reported", not seen, seen)

    # a repaint's copies the take-back removes, even split across two reads
    v, seen = view()
    frame = ("\x1b[?25l\r\x1b[%dA" % (rows - 1)
             + "".join(t + "\r\n" for t in output[first - 4:]) + "\x1b[?25h")
    cut = 0
    for _ in range(rows + 1):
        cut = frame.index("\r\n", cut) + 2
    v.feed(frame[:cut])
    check("dup-report: (fixture) the first read pushed copies",
          v.history_pushed() > first, v.history_pushed())
    v.feed(frame[cut:])
    check("dup-report: (fixture) the repaint's copies were taken back",
          v.history_pushed() == first, v.history_pushed())
    check("dup-report: copies taken back are not reported", not seen, seen)

    # an ED 3 and the reprint after it in one read: the reprinted rows are
    # held against the history left after the wipe, not the rows it wiped
    v, seen = view()
    v.feed("\x1b[H\x1b[2J\x1b[3J" + "".join(t + "\r\n" for t in output))
    check("dup-report: (fixture) the reprint refilled the wiped history",
          len(v.screen.history.top) == first, len(v.screen.history.top))
    check("dup-report: a reprint after a wipe in the same read is not "
          "reported", not seen, seen)

    v, seen = view(claude=False)
    v.feed(wiggle + wiggle)
    check("dup-report: only a Claude card watches", not seen, seen)

    # the agent's side: one audit line naming the version, one dump
    tmp = tempfile.mkdtemp(prefix="ai-hive-dup-")
    agent = TerminalAgent(build_spec(AgentKind.CLAUDE, "Doubled",
                                     cwd=SCRATCH_CWD, pty=True))
    lines, dumps = [], []
    agent.audit = lines.append
    agent.render_dump = lambda a, payload: (
        dumps.append(payload),
        render_dump.save(tmp, a.spec.name, payload))[1]
    agent._buffer_pty("\x1b[?25lsome stream\x1b[?25h")
    info = {"period": 1, "run": 2, "text": para, "rows": rows, "cols": cols}
    agent.note_render_dup(info)
    agent.note_render_dup(info)
    check("dup-report: one RENDER-DUP line with the size and the row",
          len(lines) == 1 and lines[0].startswith("RENDER-DUP agent=Doubled ")
          and "size=10x40" in lines[0] and "period=1" in lines[0]
          and "dump=" in lines[0], lines)
    saved = [n for n in os.listdir(os.path.join(tmp, render_dump.DIR_NAME))]
    check("dup-report: ...and one dump holding the stream",
          len(dumps) == 1 and len(saved) == 1
          and render_dump.load(os.path.join(tmp, render_dump.DIR_NAME,
                                            saved[0]))["stream"]
          == agent.pty_replay(), saved)
    folder = os.path.join(tmp, render_dump.DIR_NAME)
    twins = [render_dump.save(tmp, "Agent 1", {"stream": s})
             for s in ("first", "second")]
    check("dup-report: two agents of one name in one second keep two dumps",
          all(twins) and twins[0] != twins[1]
          and [render_dump.load(p)["stream"] for p in twins]
          == ["first", "second"], twins)
    for i in range(render_dump.KEEP + 3):
        p = os.path.join(folder, f"old-{i}.json")
        with open(p, "w", encoding="utf-8") as fh:
            json.dump({}, fh)
        os.utime(p, (1000 + i, 1000 + i))
    render_dump.prune(folder)
    check("dup-report: the dump folder keeps only the newest",
          len(os.listdir(folder)) == render_dump.KEEP, os.listdir(folder))

    # the card hands live sightings on, not a projection's
    got = []
    agent.note_render_dup = got.append
    card = TerminalCard(agent)
    card.terminal.duplicateRowsSeen.emit(dict(info))
    card._reprojecting = True
    card.terminal.duplicateRowsSeen.emit(dict(info))
    card._reprojecting = False
    check("dup-report: the card passes a live sighting to its agent, not a "
          "replayed one", len(got) == 1, got)
    card.detach()
    card.close()
    agent.deleteLater()


def test_cancelled_reflow_still_ends_in_the_stream():
    """A child that stops in the middle of a reflow's reprint still gets its
    REFLOW_END. Without it the view took everything after for reprint and
    kept every Claude repaint's copies, live and in a rebuilt card."""
    from PySide6.QtWidgets import QApplication

    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import (REFLOW_BEGIN, REFLOW_END,
                                    REFLOW_EXTRA_ROWS, AgentStatus,
                                    TerminalAgent)
    from app.widgets.terminal_card import TerminalCard

    QApplication.instance() or QApplication([])
    rows_n = 10

    class Worker:
        def __init__(self):
            self.rows, self.cols, self.exit_info = rows_n, 40, None
            self.flushed = 0

        def is_running(self):
            return True

        def resize(self, rows, cols):
            if (rows, cols) == (self.rows, self.cols):
                return False
            self.rows, self.cols = rows, cols
            return True

        def write(self, data):
            return True

        def flush(self):
            self.flushed += 1

        def dispose(self):
            pass

    def size(card, rows, cols):
        card.terminal.screen.resize(rows, cols)
        card.terminal.sizeChanged.emit(rows, cols)

    agent = TerminalAgent(build_spec(AgentKind.CLAUDE, "Reflow cancel",
                                     cwd=SCRATCH_CWD, pty=True))
    card = TerminalCard(agent)
    card._proj_cols = card.terminal.screen.columns
    agent.worker = worker = Worker()
    size(card, rows_n, 40)
    agent._set_status(AgentStatus.RUNNING)
    agent._prompt_ready = True
    agent._on_pty_output("pty", "\r\n".join(_reflow_render(40)))
    size(card, rows_n, 80)
    wide = _reflow_render(80)
    agent._on_pty_output("pty", _conhost_paint(wide[-rows_n:], rows_n))
    agent._busy = False                # idle at its prompt
    agent._reflow_tick()
    agent._on_pty_output("pty", _conhost_paint(wide,
                                               rows_n + REFLOW_EXTRA_ROWS))
    check("reflow-cancel: (fixture) the reprint is under way",
          agent._reflow_step == "reprint" and card.terminal._reflowing,
          agent._reflow_step)
    agent._set_status(AgentStatus.EXITED_OK)
    replay = agent.pty_replay()
    check("reflow-cancel: the reprint ends in the stream",
          replay.endswith(REFLOW_END) and replay.count(REFLOW_BEGIN) == 1
          and agent._reflow_step == "", agent._reflow_step)
    check("reflow-cancel: ...after the bytes the worker still held",
          worker.flushed == 1, worker.flushed)
    check("reflow-cancel: the live view is out of the reprint",
          not card.terminal._reflowing)
    card2 = TerminalCard(agent)        # the full projection, markers in
    size(card2, rows_n, 80)
    card2._clear_for_projection()
    card2._replay_with_marks(agent.pty_replay())
    check("reflow-cancel: so is a rebuilt card",
          not card2.terminal._reflowing)
    # nothing more to end: a second stop and the teardown add nothing
    agent._set_status(AgentStatus.IDLE)
    agent.dispose()
    check("reflow-cancel: one REFLOW_END, however often it is cancelled",
          agent.pty_replay().count(REFLOW_END) == 1)
    for c in (card, card2):
        c.detach()
        c.close()
    agent.deleteLater()


def test_reflow_keeps_scrollback_until_the_reprint_starts():
    """A tall Claude card keeps its scrollback through a reflow.

    Live-reported: every Claude card showed its last screenful and nothing
    to scroll back to. Claude answers a resize to at most 2048 rows with the
    whole conversation and ignores a taller one (measured on claude 2.1.302
    and 2.1.304), so a card over 48 rows got no reprint for its rows +
    REFLOW_EXTRA_ROWS. The first byte read meanwhile counted as the reprint
    and dropped the scrollback, and that byte was a footer hint Claude
    cleared in place. The tall size now stops at REFLOW_MAX_ROWS, and only
    a frame that homes the cursor starts the reprint."""
    from PySide6.QtWidgets import QApplication

    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import (REFLOW_BEGIN, REFLOW_END,
                                    REFLOW_EXTRA_ROWS, REFLOW_MAX_ROWS,
                                    AgentStatus, TerminalAgent)
    from app.widgets.terminal_card import TerminalCard

    QApplication.instance() or QApplication([])
    rows_n = 60

    class Worker:
        def __init__(self):
            self.rows, self.cols, self.sizes = rows_n, 40, []
            self.exit_info = None

        def is_running(self):
            return True

        def resize(self, rows, cols):
            if (rows, cols) == (self.rows, self.cols):
                return False
            self.rows, self.cols = rows, cols
            self.sizes.append((rows, cols))
            return True

        def write(self, data):
            return True

        def flush(self):
            pass

        def dispose(self):
            pass

    def size(card, rows, cols):        # what TerminalView._apply_resize does
        card.terminal.screen.resize(rows, cols)
        card.terminal.sizeChanged.emit(rows, cols)

    def screen_rows(view):
        scr = view.screen
        lines = list(scr.history.top) + [scr.buffer[r]
                                         for r in range(scr.lines)]
        return ["".join(ln[c].data for c in range(scr.columns)).rstrip()
                for ln in lines]

    conv = [f"row {i}" for i in range(1, 151)]

    def each_row_once(view):
        got = [t for t in screen_rows(view) if t.startswith("row ")]
        return got == conv

    # the bytes claude 2.1.304 sent while it ignored a 2050-row resize: the
    # footer hint after a reply, erased in place
    hint = ("\x1b[?25l\x1b[2D\x1b[3B\r\x1b[61C\x1b[1A\x1b[K\r\n"
            "\x1b[2C\x1b[3A\x1b[?25h")

    agent = TerminalAgent(build_spec(AgentKind.CLAUDE, "Tall reflow",
                                     cwd=SCRATCH_CWD, pty=True))
    card = TerminalCard(agent)
    card._proj_cols = card.terminal.screen.columns
    agent.worker = worker = Worker()
    size(card, rows_n, 40)
    agent._set_status(AgentStatus.RUNNING)
    agent._prompt_ready = True
    agent._on_pty_output("pty", "\r\n".join(conv) + "\r\n")
    size(card, rows_n, 80)
    agent._on_pty_output("pty", _conhost_paint(conv[-rows_n:], rows_n))
    view = card.terminal
    hist = len(view.screen.history.top)
    check("tall-reflow: (fixture) the conversation is in the scrollback",
          hist > 80 and each_row_once(view), hist)

    agent._busy = False
    agent._reflow_tick()
    check("tall-reflow: the child is never made taller than Claude answers",
          rows_n + REFLOW_EXTRA_ROWS > REFLOW_MAX_ROWS
          and worker.sizes[-1] == (REFLOW_MAX_ROWS, 80)
          and agent._reflow_step == "tall", worker.sizes)

    agent._on_pty_output("pty", hint)
    check("tall-reflow: a hint redrawn meanwhile is not the reprint",
          REFLOW_BEGIN not in agent.pty_replay()
          and agent._reflow_step == "tall"
          and len(view.screen.history.top) == hist and each_row_once(view),
          (agent._reflow_step, len(view.screen.history.top)))
    check("tall-reflow: ...and does not end the wait for it",
          not agent._reflow_quiet.isActive()
          and agent._reflow_cap.isActive())

    paint = _conhost_paint(conv, REFLOW_MAX_ROWS)
    agent._on_pty_output("pty", hint + paint)
    replay = agent.pty_replay()
    check("tall-reflow: the reprint starts at its frame, after the hint",
          replay.count(REFLOW_BEGIN) == 1
          and replay.endswith(hint + REFLOW_BEGIN + paint)
          and agent._reflow_step == "reprint", agent._reflow_step)
    agent._end_reflow()
    agent._on_pty_output("pty", _conhost_paint(conv[-rows_n:], rows_n))
    check("tall-reflow: the reprint replaced the scrollback, each row once",
          each_row_once(view) and agent.pty_replay().count(REFLOW_END) == 1,
          len(view.screen.history.top))

    # a read that cuts the home sequence in two still starts the reprint
    size(card, rows_n, 70)
    agent._busy = False
    agent._reflow_tick()
    at = paint.index("\x1b[H") + 2
    agent._on_pty_output("pty", paint[:at])
    check("tall-reflow: half a home sequence starts nothing and waits",
          agent._reflow_step == "tall"
          and agent.pty_replay().endswith("\x1b[?25l"), agent._reflow_step)
    agent._on_pty_output("pty", paint[at:])
    check("tall-reflow: the rest of it does, the marker before the whole "
          "sequence", agent._reflow_step == "reprint"
          and agent.pty_replay().count(REFLOW_BEGIN) == 2
          and agent.pty_replay().endswith("\x1b[?25l" + REFLOW_BEGIN
                                          + paint[paint.index("\x1b[H"):]))
    agent._end_reflow()
    agent._on_pty_output("pty", _conhost_paint(conv[-rows_n:], rows_n))
    check("tall-reflow: ...and the scrollback holds each row once",
          each_row_once(view), len(view.screen.history.top))

    # the stream replays to the same scrollback
    card2 = TerminalCard(agent)
    size(card2, rows_n, 70)
    card2._clear_for_projection()
    card2._replay_with_marks(agent.pty_replay())
    check("tall-reflow: a rebuilt card replays to the same scrollback",
          screen_rows(card2.terminal) == screen_rows(view))

    # a child that ignores the resize and redraws a hint keeps everything
    size(card, rows_n, 75)
    agent._busy = False
    agent._reflow_tick()
    before = screen_rows(view)
    agent._on_pty_output("pty", hint)
    agent._end_reflow()
    check("tall-reflow: no reprint, no wipe, even with a hint meanwhile",
          screen_rows(view) == before
          and agent.pty_replay().count(REFLOW_BEGIN) == 2,
          agent.pty_replay().count(REFLOW_BEGIN))

    # an escape cut short with no home after it is not lost
    size(card, rows_n, 72)
    agent._busy = False
    agent._reflow_tick()
    agent._on_pty_output("pty", "\x1b[?25l\x1b[")
    agent._end_reflow()
    agent._on_pty_output("pty", "?25h")
    check("tall-reflow: a held escape goes on when the reflow ends",
          agent.pty_replay().endswith("\x1b[?25l\x1b[?25h")
          and agent.pty_replay().count(REFLOW_BEGIN) == 2)

    # a hint's frame that ended before the home is not the reprint's frame
    lead = "\x1b[?25lhint\x1b[?25h"
    bare = paint[len("\x1b[?25l"):]
    check("tall-reflow: a frame that ended before the home stays before "
          "the cut", TerminalAgent._reprint_start(lead + bare)
          == (len(lead), 0)
          and TerminalAgent._reprint_start(lead + paint) == (len(lead), 0))

    # a child that stops mid-reflow still finishes the escape it cut
    size(card, rows_n, 74)
    agent._busy = False
    agent._reflow_tick()
    agent._on_pty_output("pty", "\x1b[?25l\x1b[")
    agent._set_status(AgentStatus.STOPPING)
    agent._on_pty_output("pty", "?25h")
    check("tall-reflow: a stopping child's held escape is not lost",
          agent._reflow_step == "" and agent._reflow_hold == ""
          and agent.pty_replay().endswith("\x1b[?25l\x1b[?25h"),
          repr(agent.pty_replay()[-20:]))
    card.detach(); card2.detach(); agent.dispose()


def test_reflow_tells_a_late_resize_answer_from_the_reprint():
    """A Claude card keeps its scrollback when Claude answers its resize late.

    Live-reported: after a card changed size its scrollbar filled the track,
    a long conversation cut to about one screenful, until the next resize.
    Claude 2.1.358 answers a resize 530 to 560 ms later and the tall size
    goes out after REFLOW_DELAY_MS (600), so on a busy machine the answer to
    the card's own resize came in after it. That frame homes the cursor, so
    it passed for the reprint: the scrollback went, the child went quiet, and
    REFLOW_QUIET_MS later it lost the tall size before the real reprint was
    due. The reprint is now known by the rows it erases, one per row of the
    size it answers."""
    from PySide6.QtWidgets import QApplication

    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import (REFLOW_BEGIN, REFLOW_END,
                                    REFLOW_EXTRA_ROWS, AgentStatus,
                                    TerminalAgent)
    from app.widgets.terminal_card import TerminalCard

    QApplication.instance() or QApplication([])
    rows_n = 10

    class Worker:
        def __init__(self):
            self.rows, self.cols, self.exit_info = rows_n, 40, None

        def is_running(self):
            return True

        def resize(self, rows, cols):
            if (rows, cols) == (self.rows, self.cols):
                return False
            self.rows, self.cols = rows, cols
            return True

        def write(self, data):
            return True

        def flush(self):
            pass

        def dispose(self):
            pass

    def size(rows, cols):              # what TerminalView._apply_resize does
        view.screen.resize(rows, cols)
        view.sizeChanged.emit(rows, cols)

    def text_rows():
        scr = view.screen
        lines = list(scr.history.top) + [scr.buffer[r]
                                         for r in range(scr.lines)]
        return ["".join(ln[c].data for c in range(scr.columns)).rstrip()
                for ln in lines]

    def begins():
        return agent.pty_replay().count(REFLOW_BEGIN)

    def go_tall():
        agent._busy = False
        agent._reflow_tick()
        return agent._reflow_step == "tall"

    tall = rows_n + REFLOW_EXTRA_ROWS
    agent = TerminalAgent(build_spec(AgentKind.CLAUDE, "Late answer",
                                     cwd=SCRATCH_CWD, pty=True))
    card = TerminalCard(agent)
    card._proj_cols = card.terminal.screen.columns
    view = card.terminal
    agent.worker = worker = Worker()
    size(rows_n, 40)
    agent._set_status(AgentStatus.RUNNING)
    agent._prompt_ready = True
    agent._on_pty_output("pty", "\r\n".join(_reflow_render(40)))
    wide = _reflow_render(80)
    late = _conhost_paint(wide[-rows_n:], rows_n)
    reprint = _conhost_paint(wide, tall)

    # the tall size goes out before Claude has answered the card's own resize
    size(rows_n, 80)
    hist = len(view.screen.history.top)
    check("late-answer: (fixture) a scrollback, and the child is tall",
          go_tall() and hist > rows_n, (agent._reflow_step, hist))
    agent._on_pty_output("pty", late)
    check("late-answer: the answer to the card's resize drops nothing",
          begins() == 0 and len(view.screen.history.top) >= hist,
          (begins(), len(view.screen.history.top), hist))
    check("late-answer: ...and the child keeps the tall size for the reprint",
          agent._reflow_step == "tall" and worker.rows == tall
          and not agent._reflow_quiet.isActive(),
          (agent._reflow_step, worker.rows))
    agent._on_pty_output("pty", reprint)
    agent._on_reflow_quiet()
    agent._on_pty_output("pty", late)
    want = [t.rstrip() for t in wide] + [""]
    check("late-answer: the reprint then replaces the scrollback, whole",
          text_rows() == want and begins() == 1 and worker.rows == rows_n,
          (len(text_rows()), len(want)))

    # both in one read, and one byte or a few at a time
    for what, step in (("in one read", 0), ("cut anywhere", 7)):
        n = begins()
        size(rows_n, 70)
        go_tall()
        size(rows_n, 80)
        agent._reflow_due = False
        both = late + reprint
        for i in range(0, len(both), step or len(both)):
            agent._on_pty_output("pty", both[i:i + (step or len(both))])
        replay = agent.pty_replay()
        check(f"late-answer: {what}, the marker goes before the reprint",
              begins() == n + 1
              and "\x1b[?25h" in replay[-len(reprint) - len(REFLOW_BEGIN)
                                        - 12:-len(reprint)]
              and replay.replace(REFLOW_BEGIN, "").endswith(both),
              (begins(), n))
        agent._on_reflow_quiet()
        agent._on_pty_output("pty", late)
        check(f"late-answer: {what}, each row is there once",
              text_rows() == want, (len(text_rows()), len(want)))

    # a pause inside the reprint's frame is not its end
    size(rows_n, 70)
    go_tall()
    size(rows_n, 80)
    agent._reflow_due = False
    half = len(reprint) - 400
    ends = agent.pty_replay().count(REFLOW_END)
    agent._on_pty_output("pty", reprint[:half])
    agent._on_reflow_quiet()
    check("late-answer: a pause mid-reprint keeps the child tall",
          agent._reflow_step == "reprint" and worker.rows == tall
          and agent._reflow_quiet.isActive()
          and agent.pty_replay().count(REFLOW_END) == ends)
    agent._on_pty_output("pty", reprint[half:-3])
    agent._on_pty_output("pty", reprint[-3:])
    agent._on_reflow_quiet()
    agent._on_pty_output("pty", late)
    check("late-answer: ...and its end, cut in two, ends it",
          agent._reflow_step == "" and text_rows() == want,
          (agent._reflow_step, len(text_rows()), len(want)))

    # a prompt sent before the reprint came: the reflow is owed again
    size(rows_n, 70)
    go_tall()
    agent._note_submit()
    check("late-answer: a submit before the reprint owes another reflow",
          agent._reflow_step == "" and worker.rows == rows_n
          and agent._reflow_due and agent._reflow_timer.isActive())
    agent._awaiting_reply = agent._turn_open = False
    go_tall()
    agent._on_pty_output("pty", _conhost_paint(_reflow_render(70), tall))
    agent._note_submit()
    check("late-answer: ...one after it does not",
          agent._reflow_step == "" and not agent._reflow_due)
    card.detach(); agent.dispose()


def test_history_screen_wrapper_removed():
    """_FastHistoryScreen drops pyte's per-event wrapper without changing what
    is rendered.

    pyte routes every attribute access on a HistoryScreen through a Python
    __getattribute__ that re-wraps each event in before_event/after_event, both
    of which only serve prev_page/next_page. AI Hive never pages, so they are
    no-ops -- but not free ones: taking the scrollback back made pyte's scroll
    path hot (it shuffles every buffer row per scrolled line), and the tax was
    43% of feed time. This asserts the wrapper is gone AND that its removal is
    invisible, which is the only thing that makes the speedup safe."""
    import pyte
    from app.widgets import terminal_view as tv

    fast = tv._new_history_screen(40, 12)
    check("pyte: the view's screen bypasses HistoryScreen.__getattribute__",
          type(fast).__getattribute__ is object.__getattribute__,
          type(fast).__getattribute__)

    # a stream that scrolls well past the screen, hides/shows the cursor
    # (DECTCEM -- what after_event also maintained), wraps, uses SGR, and
    # finally wipes history with ED 3
    parts = ["\x1b[?25l"]
    for i in range(60):
        parts.append(f"\x1b[3{i % 8}mline {i} " + "x" * (i % 50) + "\r\n")
        if i % 7 == 0:
            parts.append("\x1b[?25h" if i % 14 == 0 else "\x1b[?25l")
    parts.append("\x1b[2;5Hmid-screen\x1b[0m")
    data = "".join(parts)

    def drive(screen):
        stream = pyte.Stream(screen)
        for i in range(0, len(data), 64):     # split mid-sequence deliberately
            stream.feed(data[i:i + 64])
        return screen

    stock = drive(pyte.HistoryScreen(40, 12, history=tv.HISTORY_LINES,
                                     ratio=0.25))
    drive(fast)

    def htext(sc):
        return ["".join(l[x].data for x in sorted(l)) for l in sc.history.top]

    check("pyte: unwrapped screen renders an identical live screen",
          list(fast.display) == list(stock.display),
          (list(fast.display)[:2], list(stock.display)[:2]))
    check("pyte: ...and identical scrollback history",
          htext(fast) == htext(stock),
          (len(htext(fast)), len(htext(stock))))
    check("pyte: ...and identical cursor, incl. DECTCEM hidden state",
          (fast.cursor.x, fast.cursor.y, fast.cursor.hidden)
          == (stock.cursor.x, stock.cursor.y, stock.cursor.hidden),
          (fast.cursor.hidden, stock.cursor.hidden))
    check("pyte: history actually filled (otherwise this proves nothing)",
          len(htext(fast)) > 40, len(htext(fast)))
    check("pyte: pushed still counts every scrolled-off line",
          getattr(fast.history.top, "pushed", 0) == len(htext(stock)),
          getattr(fast.history.top, "pushed", None))

    # ED 3 must still reach _reset_history through the unwrapped call
    pyte.Stream(fast).feed("\x1b[3J")
    check("pyte: ED 3 still wipes history without the wrapper",
          len(fast.history.top) == 0, len(fast.history.top))

    # paging is the one thing the wrapper made safe, so it must fail loudly
    for name in ("prev_page", "next_page"):
        try:
            getattr(fast, name)()
            raised = False
        except NotImplementedError:
            raised = True
        check(f"pyte: {name} raises rather than silently paging away",
              raised, raised)


def test_fast_feed_matches_pyte():
    """The view's fast feed path (_FastStream's CSI and C0 shortcuts,
    _draw_ascii, the SGR cache) leaves exactly the screen pyte's own
    parser, draw and SGR leave, for a stream of the escapes those shortcuts
    take and of the ones they hand back to pyte, split at every kind of
    boundary (a sequence across two feeds goes to pyte's parser)."""
    import pyte
    from app.widgets import terminal_view as tv

    class Reference(tv._FastHistoryScreen):
        """The view's screen with pyte's draw for ASCII and SGR uncached."""

        def _draw_ascii(self, data):
            pyte.HistoryScreen.draw(self, data)

        def select_graphic_rendition(self, *attrs, **kwargs):
            self._sgr(attrs, kwargs)

    parts = [
        "plain \x1b[1;31mbold red\x1b[m \x1b[0mreset \x1b[;4munder\x1b[0m\r\n",
        "\x1b[38;2;153;153;153mtrue\x1b[38;5;200m256\x1b[48;5;17mbg\x1b[m\r\n",
        "\x1b[2mfaint\x1b[22m not \x1b[2;7mfaint rev\x1b[27m\x1b[0m\r\n",
        "\x1b[?25l\x1b[5;10Hmoved\x1b[H\x1b[3Bdown\x1b[99999Cfar\x1b[K\r\n",
        "\x1b[?7l" + "w" * 70 + "\x1b[?7h" + "x" * 70 + "\r\n",
        "\x1b[4hins\x1b[1;1Hert\x1b[4l\r\n",
        "\x1b[2\r;5Hctl in csi\x1b[3\x18xcan\x1b[2$pdollar\x1b[2 qsp\r\n",
        "\x1b]0;a title\x07\x1b]2;st title\x1b\\\x1b[5zunknown\r\n",
        "\x1b(0lqqk\x1b(B\x0e\x0fso si\x00\x7fnul del\x08\x08bs\tt\r\n",
        "héllo ⏺ 日本 ⚔️ é\r\n",
        "\x1b7\x1b[10;3Hsaved\x1b8\x1bMrev\x1bDind\x1bEnel\r\n",
        "\x1b[?5h\x1b[mscreen reverse\x1b[1m\x1b[?5l\x1b[0mback\r\n",
        "\x1b[2;8rmargins\x1b[r\x1b[3L\x1b[2M\x1b[4P\x1b[3@\x1b[2X\r\n",
    ]
    lines = "".join(f"\x1b[3{i % 8}mline {i} " + "y" * (i * 7 % 50) + "\r\n"
                    for i in range(40))
    data = "".join(parts) + lines + "".join(parts) + "\x1b[2J\x1b[3Jend"

    def state(screen):
        rows = [sorted(screen.buffer[y].items()) for y in range(screen.lines)]
        hist = [sorted(line.items()) for line in screen.history.top]
        cur = screen.cursor
        return (rows, hist, (cur.x, cur.y, cur.hidden, tuple(cur.attrs)),
                sorted(screen.mode), screen.margins)

    filled = 0
    for step in (1, 2, 3, 7, 64, len(data)):
        for upto in (len(data) - len("\x1b[2J\x1b[3Jend"), len(data)):
            fast = tv._new_history_screen(60, 12)
            ref = Reference(60, 12, history=tv.HISTORY_LINES, ratio=0.25)
            fast_stream = tv._FastStream(fast)
            ref_stream = pyte.Stream(ref)
            for i in range(0, upto, step):
                fast_stream.feed(data[i:min(i + step, upto)])
                ref_stream.feed(data[i:min(i + step, upto)])
            got, want = state(fast), state(ref)
            if upto < len(data):
                filled = max(filled, len(want[1]))
            check(f"fast feed: same screen as pyte, step {step}, "
                  f"{'whole stream' if upto == len(data) else 'before ED 3'}",
                  got == want,
                  next((n for n, (a, b) in enumerate(zip(got, want))
                        if a != b), None))
    check("fast feed: the stream scrolled into history before ED 3",
          filled > 20, filled)


def test_sgr_cache_skips_long_parameter_lists():
    """_SGR_CACHE keeps only short SGR parameter lists: a child spraying
    distinct long ones would otherwise pin up to 4096 of them for the life
    of the process. A long list still styles the text exactly as pyte's
    uncached SGR does, and a short one is still cached."""
    import pyte
    from app.widgets import terminal_view as tv

    class Reference(tv._FastHistoryScreen):
        def select_graphic_rendition(self, *attrs, **kwargs):
            self._sgr(attrs, kwargs)

    long_params = ";".join(["1", "3", "4"] + ["38;2;10;20;30"] * 8)
    real = "0;1;3;4;38;2;1;2;3;48;2;4;5;6;58;2;7;8;9"
    data = (f"\x1b[{long_params}mlong\x1b[0m "
            f"\x1b[2;{long_params};2mfaint long\x1b[m "
            f"\x1b[1;32mshort\x1b[m \x1b[{real}mreal\x1b[m")
    tv._SGR_CACHE.clear()
    fast = tv._new_history_screen(60, 4)
    ref = Reference(60, 4, history=tv.HISTORY_LINES, ratio=0.25)
    tv._FastStream(fast).feed(data)
    pyte.Stream(ref).feed(data)
    longest = max((len(key[1]) for key in tv._SGR_CACHE), default=0)
    check("sgr cache: a long parameter list is not cached",
          longest <= tv._SGR_CACHE_PARAMS, longest)
    check("sgr cache: a short parameter list is still cached",
          any(key[1] == (1, 32) for key in tv._SGR_CACHE),
          [key[1] for key in tv._SGR_CACHE])
    check("sgr cache: a reset with bold italic underline and three "
          "truecolors (19 parameters) is still cached",
          any(len(key[1]) == 19 for key in tv._SGR_CACHE),
          [key[1] for key in tv._SGR_CACHE])
    rows = lambda s: [sorted(s.buffer[y].items()) for y in range(s.lines)]
    check("sgr cache: a long list styles the text the same as pyte's SGR",
          rows(fast) == rows(ref)
          and tuple(fast.cursor.attrs) == tuple(ref.cursor.attrs))
    check("sgr cache: the long list's styles reached the cells",
          fast.buffer[0][0].bold and fast.buffer[0][0].italics
          and fast.buffer[0][0].underscore and fast.buffer[0][0].fg == "0a141e",
          fast.buffer[0][0])


def test_render_replay_conhost_uses_card_parser():
    """tools/render_replay.py --conhost compares conhost with the card's
    own screen (docs/agents/terminal-rendering.md), so it feeds through the
    card's parser, _FastStream, not stock pyte.Stream: a bug in the fast
    CSI or C0 shortcuts would otherwise never show up in the comparison."""
    import ast

    from .harness import ROOT

    tree = ast.parse((ROOT / "tools" / "render_replay.py")
                     .read_text(encoding="utf-8"))
    fn = next(n for n in tree.body
              if isinstance(n, ast.FunctionDef) and n.name == "compare_conhost")
    called = {ast.unparse(n.func) for n in ast.walk(fn)
              if isinstance(n, ast.Call)}
    check("render replay: --conhost feeds through the card's _FastStream",
          "_FastStream" in called, sorted(called))
    check("render replay: --conhost does not feed stock pyte.Stream",
          "pyte.Stream" not in called, sorted(called))


def test_terminal_scrollbar_line_ids():
    """The coordinates the scrollbar and its milestones rest on: viewChanged
    fires on real changes only, an absolute line id names the line under
    it however far the view is scrolled, and a history wipe (ED 3) keeps
    counting ids up so no milestone points at another line."""
    from PySide6.QtWidgets import QApplication

    from app.widgets.terminal_view import TerminalView

    QApplication.instance() or QApplication([])

    # ---- viewChanged: fires on real changes, silent on no-ops -----------
    v = TerminalView(rows=10, cols=40)
    hits = []
    v.viewChanged.connect(lambda: hits.append(1))
    for i in range(30):
        v.feed(f"line {i}\r\n")
    v._view_notify_timer.timeout.emit()      # drive the coalescer directly
    check("scrollbar: viewChanged fires as history grows", hits, hits)
    n = len(hits)
    v.scroll_by(-1)                          # already live: clamped no-op
    check("scrollbar: a clamped no-op scroll emits nothing", len(hits) == n)
    v.scroll_by(5)
    check("scrollbar: scrolling back emits", len(hits) > n)
    n = len(hits)
    v.feed("")                               # nothing pushed, nothing changed
    check("scrollbar: an empty feed emits nothing", len(hits) == n)

    # ---- the absolute-line identity -------------------------------------
    def row_text(view, r):
        hist, off = view._view_state()
        return "".join(view._visible_line(r, hist, off)[c].data or " "
                       for c in range(view.screen.columns)).strip()
    check("scrollbar: abs id identifies the line under it, scrolled back",
          row_text(v, 0) == f"line {v.abs_line_at_row(0)}",
          (row_text(v, 0), v.abs_line_at_row(0)))
    target = v.abs_line_at_row(0)
    v.scroll_to_abs(target, lead=0)
    check("scrollbar: scroll_to_abs(lead=0) puts the line on row 0",
          row_text(v, 0) == f"line {target}", row_text(v, 0))
    oldest, newest = v.history_span()
    check("scrollbar: history_span brackets every live id",
          oldest <= v.abs_line_at_row(0) <= newest, (oldest, newest))

    # ---- history wipe: pushed SURVIVES, ids stay consistent -------------
    cleared = []
    v.historyCleared.connect(lambda: cleared.append(1))
    before = v.history_pushed()
    v.feed("\x1b[3J")
    check("scrollbar: ED 3 fires historyCleared", cleared == [1], cleared)
    check("scrollbar: ...and empties history", len(v.screen.history.top) == 0)
    check("scrollbar: ...and snaps back to live", v.scroll_offset() == 0)
    check("scrollbar: ...but `pushed` is deliberately NOT reset",
          v.history_pushed() == before, (v.history_pushed(), before))
    v.feed("after the wipe\r\n" * 12)
    check("scrollbar: ids stay self-consistent across a wipe",
          row_text(v, 0) == "after the wipe"
          or v.abs_line_at_row(0) >= before, v.abs_line_at_row(0))


def test_prompt_milestones():
    """A prompt milestone is captured on a bare Enter over a typed prompt
    and nothing else (not Shift/Ctrl/Alt+Enter, an empty box, a menu
    answer or AI Hive's own writes), is capped FIFO with uids that are
    never reused, lands on the same line in a rebuilt card, and goes away
    with a replaced conversation, a cleared scrollback or a restart."""
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QKeyEvent
    from PySide6.QtWidgets import QApplication

    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import PROMPT_MARK_CAP, TerminalAgent
    from app.widgets.terminal_card import TerminalCard
    from app.widgets.terminal_view import TerminalView

    QApplication.instance() or QApplication([])

    def enter(view, mods=Qt.KeyboardModifier.NoModifier):
        view.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress,
                                     Qt.Key.Key_Return, mods))

    # ---- capture point: a bare Enter, and nothing else -------------------
    agent = TerminalAgent(build_spec(AgentKind.CLAUDE, "Marks", cwd=SCRATCH_CWD,
                                     pty=True))
    agent.worker.start = lambda: None  # Enter on a stopped card wakes it
    card = TerminalCard(agent)
    card.resize(640, 420)
    t = card.terminal

    t.feed("> refactor the parser")
    enter(t)
    check("scrollbar: a bare Enter records a milestone",
          [m.text for m in agent.prompt_marks()] == ["refactor the parser"],
          agent.prompt_marks())
    check("scrollbar: ...and the view is given it in view coordinates",
          len(t.marks()) == 1 and t.marks()[0][0] == card._mark_lines[
              agent.prompt_marks()[0].uid], t.marks())

    # the classic renderer parks the caret on a BLANK row below the box, which
    # is what made the span reading come back empty and record nothing
    below = TerminalView(rows=20, cols=40)
    below.feed("output\r\n" * 14 + "─" * 30 + "\r\n> find the leak\x1b[19;3H")
    check("scrollbar: input is still found when the caret sits below the box",
          below._submitted_input() == (15, "find the leak"),
          below._submitted_input())
    below2 = TerminalView(rows=20, cols=40)
    below2.feed("output\r\n" * 14 + "─" * 30 + "\r\n\x1b[19;3H")
    check("scrollbar: ...but an empty box behind that rule records nothing",
          below2._submitted_input() is None, below2._submitted_input())
    below3 = TerminalView(rows=20, cols=40)
    below3.feed("conversation output\r\n\r\n")
    check("scrollbar: ...and a caret up in the conversation records nothing",
          below3._submitted_input() is None, below3._submitted_input())

    for mods, label in ((Qt.KeyboardModifier.ShiftModifier, "Shift"),
                        (Qt.KeyboardModifier.ControlModifier, "Ctrl"),
                        (Qt.KeyboardModifier.AltModifier, "Alt")):
        t.feed("\r\n> a newline, not a submit")
        enter(t, mods)
        check(f"scrollbar: {label}+Enter is a newline, never a milestone",
              len(agent.prompt_marks()) == 1, agent.prompt_marks())

    t.feed("\r\n> ")
    enter(t)
    check("scrollbar: an empty input records nothing",
          len(agent.prompt_marks()) == 1)

    t.feed("\r\n> 1. Yes, proceed")
    enter(t)
    check("scrollbar: a numbered menu row is an ANSWER, not a milestone",
          len(agent.prompt_marks()) == 1, agent.prompt_marks())

    # AI Hive's own writes must never look like the user typing
    agent.write("\r")
    agent.nudge("Continue")
    check("scrollbar: write/nudge record no milestones",
          len(agent.prompt_marks()) == 1, agent.prompt_marks())

    # ---- uid is never an id() ------------------------------------------
    evicted = agent.prompt_marks()[0].uid
    evicted_line = card._mark_lines.get(evicted)
    for i in range(PROMPT_MARK_CAP + 5):
        t.feed(f"\r\n> prompt {i}")
        enter(t)
    uids = [m.uid for m in agent.prompt_marks()]
    check("scrollbar: the milestone list is FIFO-capped",
          len(uids) == PROMPT_MARK_CAP, len(uids))
    check("scrollbar: a surviving uid never reuses an evicted one",
          evicted not in uids and len(set(uids)) == len(uids))
    card._refresh_marks()
    painted = sorted(line for line, _ in card.terminal.marks())
    check("scrollbar: an evicted milestone is not still painted",
          painted == sorted(card._mark_lines[u] for u in uids)
          and evicted_line not in painted, (evicted_line, painted[:3]))

    # ---- re-anchoring across a card rebuild ----------------------------
    agent2 = TerminalAgent(build_spec(AgentKind.CLAUDE, "Replay", cwd=SCRATCH_CWD,
                                      pty=True))
    agent2.worker.start = lambda: None  # Enter on a stopped card wakes it
    c1 = TerminalCard(agent2)
    c1.resize(640, 420)
    for k in range(4):
        agent2._on_pty_output("pty", f"> prompt {k}\r\n")
        c1.terminal.feed(f"> prompt {k}")
        enter(c1.terminal)
        for i in range(20):
            agent2._on_pty_output("pty", f"  reply {k} line {i}\r\n")
    c2 = TerminalCard(agent2)          # what a retile does
    c2.resize(640, 420)
    check("scrollbar: a rebuilt card re-derives the SAME milestone lines",
          c1._mark_lines == c2._mark_lines,
          (c1._mark_lines, c2._mark_lines))
    check("scrollbar: every milestone is anchored inside the new history",
          all(c2.terminal.history_span()[0] <= line
              <= c2.terminal.history_span()[1]
              for line in c2._mark_lines.values()))
    agent2._pty_dropped = 10 ** 9      # everything has aged out of the buffer
    check("scrollbar: a milestone whose bytes aged out is dropped, not clamped",
          agent2.replay_marks() == [], agent2.replay_marks())

    # ---- resets ---------------------------------------------------------
    replaced = []
    agent2.conversation_replaced.connect(lambda: replaced.append(1))
    agent2.note_conversation_replaced()
    check("scrollbar: a replaced conversation drops every milestone",
          agent2.prompt_marks() == [] and replaced == [1])
    c2.terminal.clear_history()
    check("scrollbar: ...and its scrollback, so the bar goes away",
          len(c2.terminal.screen.history.top) == 0
          and c2._mark_lines == {} and c2.terminal.marks() == [])
    # a stub: from IDLE, PtyWorker.restart() STARTS a real claude
    agent.worker.restart = lambda: None
    agent.restart()
    check("scrollbar: a restart clears milestones and stream coordinates",
          agent.prompt_marks() == [] and agent._pty_total == 0
          and agent._pty_dropped == 0)

    card.deleteLater()
    c1.deleteLater()
    c2.deleteLater()


def test_terminal_scrollbar_overlay():
    """The scrollbar overlays the terminal: a child of it that takes no
    focus and no columns, hidden until there is scrollback, ranged over the
    history depth and pinned to the right edge. A wheel over it reaches a
    mouse-tracking agent at the cell under the pointer. Milestones paint at
    their own position, including one still on the live screen, and a
    click on one scrolls the view to it."""
    from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
    from PySide6.QtGui import QMouseEvent, QPixmap, QWheelEvent
    from PySide6.QtWidgets import QApplication

    from app import ui_theme
    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import TerminalAgent
    from app.widgets.terminal_card import TerminalCard
    from app.widgets.terminal_scrollbar import WIDTH, TerminalScrollBar
    from app.widgets.terminal_view import TerminalView

    QApplication.instance() or QApplication([])
    agent = TerminalAgent(build_spec(AgentKind.CLAUDE, "Bar", cwd=SCRATCH_CWD,
                                     pty=True))
    agent.worker.start = lambda: None  # a keypress on a stopped card wakes it
    card = TerminalCard(agent)
    card.resize(640, 420)
    t = card.terminal
    cols_without_bar = t.screen.columns
    # enough output for scrollback, so the bar is showing when its columns
    # are counted below
    agent._on_pty_output("pty", "".join(f"line {i}\r\n" for i in range(80)))
    card.scroll_bar.refresh()

    # ---- the overlay contract ------------------------------------------
    check("scrollbar: (fixture) the card's bar is showing",
          card.scroll_bar.isVisibleTo(t))
    check("scrollbar: it is a child of the terminal, not a layout sibling",
          card.scroll_bar.parent() is t)
    check("scrollbar: it never takes focus off the terminal",
          card.scroll_bar.focusPolicy() == Qt.FocusPolicy.NoFocus)
    check("scrollbar: it steals no terminal columns",
          t.screen.columns == cols_without_bar,
          (t.screen.columns, cols_without_bar))
    bare = TerminalView(rows=10, cols=40)
    bar = TerminalScrollBar(bare, bare)
    bar.refresh()
    check("scrollbar: hidden while there is no scrollback",
          not bar.isVisibleTo(bare))
    for i in range(40):
        bare.feed(f"line {i}\r\n")
    bar.refresh()
    check("scrollbar: visible once there is", bar.isVisibleTo(bare))
    check("scrollbar: its range is the history depth",
          bar.maximum() == len(bare.screen.history.top), bar.maximum())
    check("scrollbar: maximum means live (offset 0)",
          bar.value() == bar.maximum() - bare.scroll_offset())
    card._place_overlay()
    geo = card.scroll_bar.geometry()
    check("scrollbar: pinned to the right edge, full height",
          geo.right() >= t.width() - 2 and geo.height() == t.height()
          and geo.width() == WIDTH, geo)

    # a wheel over the bar reaches a mouse-tracking agent at the cell under
    # the pointer (the right edge), not at the bar's own x mapped onto col 0
    sent = []
    t.keyInput.connect(sent.append)
    t.feed("\x1b[?1000h\x1b[?1006h")
    local = QPointF(WIDTH / 2, 100)
    QApplication.sendEvent(card.scroll_bar, QWheelEvent(
        local, QPointF(card.scroll_bar.mapToGlobal(local)), QPoint(),
        QPoint(0, 120), Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase, False))
    row, col = t._cell_at(QPointF(card.scroll_bar.mapToParent(local)))
    check("scrollbar: a wheel over it is reported at the cell under it",
          sent and sent[-1].startswith(f"\x1b[<64;{col + 1};{row + 1}M")
          and col > 5, (sent, row, col))
    t.feed("\x1b[?1006l\x1b[?1000l")
    t.keyInput.disconnect(sent.append)

    # ---- markers paint, and a click on one jumps -------------------------
    bare.resize(WIDTH, 200)
    bar.resize(WIDTH, 200)
    oldest, newest = bare.history_span()
    marks = [(oldest + 2, "first prompt"), (oldest + 20, "second prompt")]
    bare.set_marks(marks)
    bar.refresh()
    pm = QPixmap(bar.size())
    pm.fill()
    bar.render(pm)
    img = pm.toImage()
    accent = ui_theme.Palette.ACCENT_ORANGE
    want = (int(accent[1:3], 16), int(accent[3:5], 16), int(accent[5:7], 16))

    def band_has_accent(y):
        for dy in range(-3, 4):
            yy = y + dy
            if not (0 <= yy < img.height()):
                continue
            for x in range(img.width()):
                c = img.pixelColor(x, yy)
                if (abs(c.red() - want[0]) < 60 and abs(c.green() - want[1]) < 60
                        and abs(c.blue() - want[2]) < 60):
                    return True
        return False
    check("scrollbar: a milestone is painted at its own position",
          band_has_accent(int(bar._y_for(marks[0][0]))))
    check("scrollbar: ...and so is the second one",
          band_has_accent(int(bar._y_for(marks[1][0]))))

    jumped = []
    bar.markActivated.connect(jumped.append)
    bar.markActivated.connect(bare.scroll_to_abs)
    y = bar._y_for(marks[1][0])
    bar.mousePressEvent(QMouseEvent(
        QEvent.Type.MouseButtonPress, QPoint(int(WIDTH / 2), int(y)),
        Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier))
    check("scrollbar: clicking a milestone activates THAT milestone",
          jumped == [marks[1][0]], jumped)
    check("scrollbar: ...and the view lands on it",
          bare.abs_line_at_row(2) == marks[1][0], bare.abs_line_at_row(2))

    # ---- a fresh milestone is drawable BEFORE it scrolls off ------------
    live = TerminalView(rows=10, cols=40)
    livebar = TerminalScrollBar(live, live)
    livebar.resize(WIDTH, 200)
    for i in range(30):
        live.feed(f"line {i}\r\n")
    livebar.refresh()
    fresh = live.history_pushed() + 3          # still on the live screen
    live.set_marks([(fresh, "just typed")])
    oldest, span = livebar._span()
    check("scrollbar: a milestone on the LIVE screen is inside the track",
          oldest <= fresh <= oldest + span, (oldest, span, fresh))
    pm2 = QPixmap(livebar.size())
    pm2.fill()
    livebar.render(pm2)
    img2 = pm2.toImage()
    found = False
    for dy in range(-4, 5):
        yy = int(livebar._y_for(fresh)) + dy
        if not (0 <= yy < img2.height()):
            continue
        for x in range(img2.width()):
            c = img2.pixelColor(x, yy)
            if (abs(c.red() - want[0]) < 60 and abs(c.green() - want[1]) < 60
                    and abs(c.blue() - want[2]) < 60):
                found = True
    check("scrollbar: ...and is actually painted, not waiting to scroll off",
          found)
    card.detach()
    card.deleteLater()
    agent.deleteLater()


def test_restored_scrollback_reprojects_on_widen():
    """A restored snapshot's scrollback is projected again when the card
    widens, so its lines use the new width instead of staying wrapped for
    a screen that is gone; a height-only change projects nothing. (A stream
    drawn this run is replayed at its recorded sizes instead, see
    test_replay_reads_each_part_at_its_drawn_size.)"""
    from PySide6.QtWidgets import QApplication

    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import TerminalAgent
    from app.widgets.terminal_card import TerminalCard

    QApplication.instance() or QApplication([])
    wide = TerminalAgent(build_spec(AgentKind.CLAUDE, "Reflow", cwd=SCRATCH_CWD,
                                    pty=True))
    wcard = TerminalCard(wide)
    wt = wcard.terminal
    wt.screen.resize(20, 30)                   # a pre-layout narrow card
    wcard._proj_cols = 30
    snap = ("A very long line of conversation text that "
            "must wrap at thirty columns\r\n") * 20
    wide.seed_pty_replay(snap)
    wt.feed(snap)                              # the seed projection's paint
    narrow_lines = len(wt.screen.history.top)
    wt.screen.resize(20, 100)                  # the tiling grid widens it
    wcard._reproject_on_size(20, 100)
    check("scrollbar: widening re-projects the scrollback instead of "
          "leaving it wrapped for a screen that is gone",
          len(wt.screen.history.top) < narrow_lines,
          (narrow_lines, len(wt.screen.history.top)))
    joined = "".join(
        "".join(ln[c].data or " " for c in range(100)).rstrip() + "\n"
        for ln in wt.screen.history.top)
    check("scrollbar: ...and the re-projected lines use the full width",
          any(len(l) > 40 for l in joined.splitlines()),
          max((len(l) for l in joined.splitlines()), default=0))
    before_cols = len(wt.screen.history.top)
    wcard._reproject_on_size(30, 100)          # height-only change
    check("scrollbar: a height-only change re-projects nothing",
          len(wt.screen.history.top) == before_cols)
    wcard.deleteLater()


def test_prompt_milestones_recovered_from_transcript():
    """A conversation AI Hive did not watch being typed (resumed, or from
    before a restart) gets its milestones back from Claude's transcript:
    exactly the typed prompts, each dot on that prompt's own echoed line,
    and no dot for a line that matches no typed prompt."""
    import json
    from PySide6.QtWidgets import QApplication

    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import TerminalAgent
    from app.widgets.terminal_card import TerminalCard

    QApplication.instance() or QApplication([])
    from app import transcripts
    rtmp = Path(tempfile.mkdtemp(prefix="ai-hive-marks-"))
    conv = rtmp / "conv.jsonl"
    typed = ["refactor the session pinning logic",
             "now write the regression tests for it",
             "explain why the anchor drifts by one line"]
    recs = []
    for i, text in enumerate(typed):
        recs.append(json.dumps({
            "type": "user", "promptSource": "typed",
            "origin": {"kind": "human"}, "isSidechain": False,
            "timestamp": f"2026-08-09T1{i}:00:00.000Z",
            "message": {"role": "user", "content": text}}))
    # noise that must NOT become a milestone
    recs.append(json.dumps({
        "type": "user", "promptSource": "typed", "isSidechain": True,
        "message": {"role": "user", "content": "a sub-agent turn"}}))
    recs.append(json.dumps({
        "type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "x"}]}}))
    recs.append(json.dumps({
        "type": "user", "promptSource": "typed", "message": {
            "role": "user",
            "content": "<local-command-stdout>Set model to Opus</local-command-stdout>"}}))
    conv.write_text("\n".join(recs) + "\n", encoding="utf-8")

    real_tp = transcripts.transcript_path
    transcripts.transcript_path = lambda cwd, sid: str(conv)
    try:
        got = transcripts.typed_prompts(str(rtmp), "sid")
        check("scrollbar: the transcript yields exactly the typed prompts",
              got == typed, got)

        rag = TerminalAgent(build_spec(AgentKind.CLAUDE, "Recover",
                                       cwd=str(rtmp), pty=True))
        rag.spec.session_id = "sid"
        rcard = TerminalCard(rag)
        rcard.terminal.screen.resize(24, 80)
        # a conversation replayed from disk: the prompts are echoed in the
        # scrollback, but no keystroke was ever seen by this process
        stream = ""
        for text in typed:
            stream += f"> {text}\r\n"
            stream += "".join(f"  reply line {i}\r\n" for i in range(9))
        rag._on_pty_output("pty", stream)
        rcard._recover_marks()
        rcard._refresh_marks()
        found = [t for _line, t in rcard._recovered]
        check("scrollbar: every earlier prompt is recovered from the "
              "scrollback", found == typed, found)
        check("scrollbar: ...and none of them came from a live keystroke",
              rag.prompt_marks() == [])
        rv = rcard.terminal
        hist_r = list(rv.screen.history.top)
        all_rows = hist_r + [rv.screen.buffer[r] for r in range(rv.screen.lines)]
        oldest_r = rv.history_pushed() - len(hist_r)
        ok = True
        for line, text in rcard._recovered:
            idx = line - oldest_r
            if not (0 <= idx < len(all_rows)):
                ok = False
                continue
            row = "".join(all_rows[idx][c].data or " " for c in range(80))
            if text[:20] not in row:
                ok = False
        check("scrollbar: ...and each dot sits on that prompt's own line", ok)
        check("scrollbar: recovered milestones reach the view",
              len(rcard.terminal.marks()) == len(typed),
              rcard.terminal.marks())

        # a prompt the transcript does not contain is never marked
        rag2 = TerminalAgent(build_spec(AgentKind.CLAUDE, "NoMatch",
                                        cwd=str(rtmp), pty=True))
        rag2.spec.session_id = "sid"
        rcard2 = TerminalCard(rag2)
        rcard2.terminal.screen.resize(24, 80)
        rag2._on_pty_output("pty", "> something nobody ever typed\r\n" * 30)
        rcard2._recover_marks()
        check("scrollbar: a line that matches no typed prompt gets no dot",
              rcard2._recovered == [], rcard2._recovered)
        rcard.deleteLater()
        rcard2.deleteLater()
    finally:
        transcripts.transcript_path = real_tp


def test_claude_settings_select_classic_renderer():
    """The settings file AI Hive hands Claude selects the classic renderer
    (tui='default') when AI Hive owns the scrollback, and leaves the key out
    otherwise. Either way the SessionStart hook keeps its
    resume|clear|compact matcher."""
    import json

    from app import session_hook
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-tui-"))
    sp, mp, ep = (str(tmp / "s.json"), str(tmp / "m.jsonl"),
                  str(tmp / "e.jsonl"))
    session_hook.write_settings_file(sp, mp, ep, tui="default")
    data = json.loads(Path(sp).read_text(encoding="utf-8"))
    check("tui setting: tui='default' selects the classic renderer",
          data.get("tui") == "default", data.get("tui"))
    check("tui setting: the renderer key never disturbs the hook matcher",
          data["hooks"]["SessionStart"][0]["matcher"] == "resume|clear|compact",
          data["hooks"]["SessionStart"][0]["matcher"])
    session_hook.write_settings_file(sp, mp, ep)
    data = json.loads(Path(sp).read_text(encoding="utf-8"))
    check("tui setting: omitted when AI Hive is not owning the scrollback",
          "tui" not in data, data)
    check("tui setting: ...and the hooks are still intact",
          data["hooks"]["SessionStart"][0]["matcher"] == "resume|clear|compact")


def test_answer_marks():
    """An answered AskUserQuestion form gets its own scrollbar dot.

    The PostToolUse hook carries the chosen answers, the manager mints the
    mark off that edge, and the card anchors it to Claude's "User answered"
    row, live and on a rebuild alike. Prompt dots are untouched, the colour
    differs from theirs, and a restored screen gets its answer rows back."""
    import os

    from PySide6.QtGui import QColor
    from PySide6.QtWidgets import QApplication

    from app import session_hook as sh
    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import MARK_ANSWER, TerminalAgent
    from app.widgets.terminal_card import TerminalCard
    from app.widgets.terminal_scrollbar import answer_colour
    from app.widgets.terminal_view import is_answer_echo
    from app.workspace_manager import WorkspaceManager

    app = QApplication.instance() or QApplication([])

    # ---- the hook: answers ride on the tool_clear edge ------------------
    payload = {"hook_event_name": "PostToolUse", "tool_name": "AskUserQuestion",
               "tool_response": {
                   "questions": [{"question": "Where should it live?",
                                  "header": "Placement"},
                                 {"question": "Ship it now?", "header": ""}],
                   "answers": {"Ship it now?": "Yes",
                               "Where should it live?": "New pane"}}}
    check("answers: the summary is header: answer, in question order",
          sh.answer_summary(payload) == ["Placement: New pane",
                                         "Ship it now?: Yes"],
          sh.answer_summary(payload))
    check("answers: ExitPlanMode and a malformed payload give none",
          sh.answer_summary({**payload, "tool_name": "ExitPlanMode"}) == []
          and sh.answer_summary({"tool_name": "AskUserQuestion",
                                 "tool_response": "text"}) == [])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-answers-"))
    events = str(tmp / "events.jsonl")
    sh.reset_events(events)
    # the reader drops a record with no agent id, so the env must carry one
    # (it does when the suite runs from an AI Hive agent, not elsewhere)
    held_id = os.environ.get(sh.AGENT_ID_ENV)
    os.environ[sh.AGENT_ID_ENV] = "agent-answers"
    try:
        sh._dispatch(None, events, payload)
    finally:
        if held_id is None:
            os.environ.pop(sh.AGENT_ID_ENV, None)
        else:
            os.environ[sh.AGENT_ID_ENV] = held_id
    recs, _ = sh.read_prompt_events(events, 0)
    check("answers: PostToolUse writes them on its tool_clear",
          [(r["kind"], r.get("answers")) for r in recs]
          == [(sh.EV_TOOL_CLEAR, ["Placement: New pane", "Ship it now?: Yes"])],
          repr(recs))

    # ---- the manager mints one answer mark per answered form ------------
    sh.reset_events(events)
    mgr = WorkspaceManager()
    mgr.prompt_events_path = events
    ws = mgr.create_workspace("Answers", str(tmp))
    agent = mgr.add_terminal(ws.id, build_spec(AgentKind.CLAUDE, "Ask",
                                               cwd=SCRATCH_CWD, pty=True),
                             autostart=False)
    agent.worker.start = lambda: None
    card = TerminalCard(agent)
    card.resize(640, 420)
    t = card.terminal

    def emit(kind, **extra):
        os.environ[sh.AGENT_ID_ENV] = agent.id
        try:
            sh._append_event(events, kind, extra)
        finally:
            os.environ.pop(sh.AGENT_ID_ENV, None)

    def out(text):
        agent._on_pty_output("pty", text)
        app.processEvents()

    out("".join(f"conversation line {i}\r\n" for i in range(30)))
    out("● User answered Claude's questions:\r\n"
        "  ⎿  · Where should it live? → New pane\r\n")
    echo = t.history_pushed() + t.screen.cursor.y - 2
    row = t.screen.buffer[t.screen.cursor.y - 2]
    check("answers: the test screen holds the echo row where expected",
          is_answer_echo("".join(row[c].data
                                 for c in range(t.screen.columns))))
    out("● Building the pane now.\r\n" + "reply line\r\n" * 5)
    emit(sh.EV_TOOL_CLEAR, tool="AskUserQuestion",
         answers=["Placement: New pane"])
    mgr.sync_prompt_events()
    marks = [m for m in agent.prompt_marks() if m.kind == MARK_ANSWER]
    check("answers: the AskUserQuestion clear mints an answer mark",
          [m.text for m in marks] == ["Answered: Placement: New pane"],
          agent.prompt_marks())
    check("answers: ...on the 'User answered' row, not the input box",
          t.answer_marks() == [(echo, "Answered: Placement: New pane")],
          (t.answer_marks(), echo))
    check("answers: ...and never among the prompt dots", t.marks() == [],
          t.marks())

    emit(sh.EV_TOOL_CLEAR, tool="ExitPlanMode")
    emit(sh.EV_TOOL_CLEAR, tool="stop")
    mgr.sync_prompt_events()
    check("answers: a plan approval or a Stop mints none",
          len(agent.prompt_marks()) == 1, agent.prompt_marks())

    # a second form whose row has not printed yet does not steal the first's
    emit(sh.EV_TOOL_CLEAR, tool="AskUserQuestion")
    mgr.sync_prompt_events()
    lines = [line for line, _ in t.answer_marks()]
    check("answers: an older form's row is never reused for a new answer",
          len(lines) == 2 and lines[0] == echo and lines[1] != echo,
          t.answer_marks())
    check("answers: a form with no answers in the payload still gets a dot",
          agent.prompt_marks()[-1].text == "Answered a question")
    # the edge beat the row to the screen: the dot moves once it prints,
    # looked for on a timer, not on every chunk (a look scans 300 rows)
    early = lines[1]
    scans = []
    real_scan = t.answer_echo_line
    t.answer_echo_line = lambda: scans.append(1) or real_scan()
    # no event loop between the chunks, so the timer can't fire in between
    for chunk in ["still drawing\r\n"] * 2 + [
            "● User answered Claude's questions:\r\n"
            "  ⎿  · Ship it now? → Yes\r\n", "more reply\r\n" * 3]:
        agent._on_pty_output("pty", chunk)
    check("answers: a waiting dot never scans for its row per chunk",
          scans == [] and card._answer_timer.isActive(), len(scans))
    end = time.monotonic() + 2
    while card._answer_wait is not None and time.monotonic() < end:
        app.processEvents()
        time.sleep(0.01)
    del t.answer_echo_line
    check("answers: ...but once for the burst, on its timer", len(scans) == 1,
          len(scans))
    late = t.history_pushed() + t.screen.cursor.y - 5
    lines = [line for line, _ in t.answer_marks()]
    check("answers: a dot placed before its row printed moves onto the row",
          lines == [echo, late] and late == early + 2
          and card._answer_wait is None, (t.answer_marks(), early, late))

    # ---- a rebuild re-derives the same line ------------------------------
    c2 = TerminalCard(agent)
    c2.resize(640, 420)
    # the settled projection, the one that runs recovery (the seed skips it):
    # the late answer's replay anchor is the input box, and recovery moves it
    c2._clear_for_projection()
    c2._replay_with_marks(agent.pty_replay())
    oldest, raw = c2._scrollback_rows()
    rows = [oldest + i for i, text in enumerate(raw) if is_answer_echo(text)]
    check("answers: a rebuilt card puts each answer on its own answered row",
          sorted(c2._mark_lines.values()) == rows and len(rows) == 2
          and [line for line, _ in c2.terminal.answer_marks()] == rows,
          (c2._mark_lines, rows, c2.terminal.answer_marks()))

    # ---- a restored screen: the echo row alone brings the dot back ------
    rag = TerminalAgent(build_spec(AgentKind.CLAUDE, "Restored",
                                   cwd=SCRATCH_CWD, pty=True))
    rag.worker.start = lambda: None
    rc = TerminalCard(rag)
    rc.resize(640, 420)
    rc.terminal.feed("".join(f"old line {i}\r\n" for i in range(10))
                     + "● User answered Claude's questions:\r\n"
                     + "> User answered Claude in a prompt\r\n")
    rc._recover_marks(rc._scrollback_rows())
    rc._refresh_marks()
    check("answers: a restored 'User answered' row gets a dot, a typed quote "
          "of it does not",
          [text for _, text in rc.terminal.answer_marks()]
          == ["Answered a question"], rc.terminal.answer_marks())

    # ---- an older turn's row is never a new answer's ---------------------
    # A reply ended below it, and no answer mark holds it (a restored
    # screen's row, or one whose mark aged out), so the newest row is not
    # proof the new form's row has printed
    oag = TerminalAgent(build_spec(AgentKind.CLAUDE, "Older",
                                   cwd=SCRATCH_CWD, pty=True))
    oag.worker.start = lambda: None
    oc = TerminalCard(oag)
    oc.resize(640, 420)

    def oout(text):
        oag._on_pty_output("pty", text)
        app.processEvents()

    def echo_rows(c):
        oldest, raw = c._scrollback_rows()
        return [oldest + i for i, text in enumerate(raw)
                if is_answer_echo(text)]

    # the caret waits in the input box, which the reply's stamp anchors to
    oout("".join(f"old line {i}\r\n" for i in range(10))
         + "● User answered Claude's questions:\r\n"
         "  ⎿  · Old form? → Yes\r\n\r\n● Old reply.\r\n\r\n"
         "✻ Cooked for 12s\r\n\r\n" + "─" * 40 + "\r\n> ")
    oag.note_reply_settled()
    old_row = echo_rows(oc)
    check("answers: the older turn's reply has its stamp below its row",
          len(old_row) == 1 and list(oc._reply_mark_lines.values())
          and min(oc._reply_mark_lines.values()) > old_row[0],
          (old_row, oc._reply_mark_lines))
    oout("next prompt\r\n\r\n● Asking first.\r\n")
    oag.note_answer_submitted(["Next: Go"])
    (uid,) = [m.uid for m in oag.prompt_marks() if m.kind == MARK_ANSWER]
    check("answers: a new answer whose row hasn't printed skips the older "
          "turn's row", oc._mark_lines.get(uid) not in old_row
          and oc._answer_wait is not None, (oc._mark_lines, old_row))
    oout("● User answered Claude's questions:\r\n"
         "  ⎿  · Next? → Go\r\n")
    end = time.monotonic() + 2
    while oc._answer_wait is not None and time.monotonic() < end:
        app.processEvents()
        time.sleep(0.01)
    rows = echo_rows(oc)
    check("answers: ...and moves onto its own row once it prints",
          len(rows) == 2 and oc._mark_lines.get(uid) == rows[1],
          (oc._mark_lines, rows))
    oc2 = TerminalCard(oag)
    oc2.resize(640, 420)
    oc2._clear_for_projection()
    oc2._replay_with_marks(oag.pty_replay())
    rows = echo_rows(oc2)
    check("answers: a rebuilt card skips the older turn's row the same way",
          len(rows) == 2 and oc2._mark_lines.get(uid) == rows[1]
          and [text for _, text in oc2.terminal.answer_marks()]
          == ["Answered a question", "Answered: Next: Go"],
          (oc2._mark_lines, rows, oc2.terminal.answer_marks()))

    # ---- the colour ------------------------------------------------------
    orange = QColor("#e8983a")
    check("answers: the dot is a near neighbour of the prompt colour",
          answer_colour(orange) != orange
          and abs(answer_colour(orange).hue() - orange.hue()) == 30,
          answer_colour(orange).name())

    for c in (card, c2, rc, oc, oc2):
        c.detach()
        c.deleteLater()
    rag.deleteLater()
    oag.deleteLater()
    app.processEvents()


def test_header_tools_tray():
    """The hover tray (A- / A+ / maximize) must be solid buttons edge to edge,
    as tall as its header strip, and must close when the pointer is above or
    below it, not only when it leaves the strip sideways."""
    from PySide6.QtCore import QEvent, QObject, QPoint
    from PySide6.QtGui import QCursor
    from PySide6.QtWidgets import QApplication
    from app.terminal_agent import TerminalAgent
    from app.process_worker import AgentKind, build_spec
    from app.widgets.terminal_card import TerminalCard

    QApplication.instance() or QApplication([])

    a = TerminalAgent(build_spec(AgentKind.CLAUDE, "Tray", cwd=SCRATCH_CWD))
    card = TerminalCard(a)
    card.resize(900, 300); card.show(); pump(60)
    ht = card.header_tools
    ht._set_open(True); pump(30)
    tray = ht.tray
    check("tray: no spacing between the buttons", tray.layout().spacing() == 0)
    check("tray: only the 1px border around the buttons",
          tuple(tray.layout().contentsMargins().__getattribute__(n)()
                for n in ("left", "top", "right", "bottom")) == (1, 1, 1, 1))
    check("tray: as tall as the strip it opens from",
          tray.height() >= ht.height(), (tray.height(), ht.height()))
    # pointer just above the tray, still over the strip's column
    above = tray.mapToGlobal(QPoint(tray.width() // 2, -3))
    QCursor.setPos(above); pump(30)
    ht._recheck()
    check("tray: closes when the pointer is above it",
          not tray.isVisible())

    # a slow exit up or down can fire Leave while QCursor.pos() still rounds
    # inside the tray (fractional DPI), and then no further event reaches it:
    # the tray must notice by itself, with no Leave and no _recheck call
    ht._set_open(True); pump(30)
    QCursor.setPos(tray.mapToGlobal(QPoint(tray.width() // 2,
                                           tray.height() // 2)))
    pump(ht._WATCH_MS * 2)
    check("tray: stays open while the pointer is on it", tray.isVisible())
    # just below the tray, over the terminal, with every Enter/Leave eaten:
    # offscreen Qt turns setPos into real crossing events, which would hide
    # the very case this guards
    class _NoCrossing(QObject):
        def eventFilter(self, obj, ev):
            return ev.type() in (QEvent.Type.Enter, QEvent.Type.Leave)
    eat = _NoCrossing()
    QApplication.instance().installEventFilter(eat)
    try:
        QCursor.setPos(tray.mapToGlobal(QPoint(tray.width() // 2,
                                               tray.height() + 2)))
        pump(ht._WATCH_MS * 3)
    finally:
        QApplication.instance().removeEventFilter(eat)
    check("tray: closes on its own once the pointer is below it",
          not tray.isVisible())
    check("tray: the watch timer stops when the tray closes",
          not ht._watch.isActive())

    card.detach(); card.close()
    a.deleteLater()


def test_header_tray_icons_share_the_options_icon_font():
    """The tray's action icons come from the Windows icon font the Options
    panel's rows use, so the two read as one set. The old Segoe UI Symbol
    glyphs (a flag, scales, two arrows) were thin and said little about Make
    integrator, Reviewers or Remote control. Without the icon font the card
    falls back to those glyphs: a private-use code point would draw a box."""
    import unicodedata
    from PySide6.QtWidgets import QApplication
    from app.terminal_agent import TerminalAgent
    from app.process_worker import AgentKind, build_spec
    from app.widgets import options_panel as op
    from app.widgets.terminal_card import _TRAY_ICONS, TerminalCard
    from main import setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)

    a = TerminalAgent(build_spec(AgentKind.CLAUDE, "Icons", cwd=SCRATCH_CWD))
    card = TerminalCard(a)
    card.resize(900, 300); card.show(); pump(60)
    ht = card.header_tools
    for b in (card.btn_adopt, card.btn_join, card.btn_integrator,
              card.btn_reviewers, card.btn_remote):
        ht.withhold(b, False)
    ht._set_open(True); pump(30)
    icons = [card.btn_restart, card.btn_adopt, card.btn_join,
             card.btn_integrator, card.btn_reviewers, card.btn_sched,
             card.btn_remote, card.btn_max]
    names = [b.objectName() for b in icons]
    check("tray icons: every action icon has an entry",
          all(n in _TRAY_ICONS for n in names), names)
    glyphs = [b.text() for b in icons]
    check("tray icons: no two actions share an icon",
          len(set(glyphs)) == len(glyphs), glyphs)
    if op.icon_family():
        check("tray icons: each is one icon-font code point",
              all(len(g) == 1 and unicodedata.category(g) == "Co"
                  for g in glyphs), [hex(ord(g[0])) for g in glyphs if g])
        fams = [tuple(b.font().families()) for b in icons]
        check("tray icons: each draws in the icon font",
              all(f and f[0] in op.ICON_FONTS for f in fams), fams)
        card.btn_max.set_restored(True)
        restored = card.btn_max.text()
        card.btn_max.set_restored(False)
        check("tray icons: maximize and restore are the font's two icons",
              (card.btn_max.text(), restored)
              == (_TRAY_ICONS["CardMaximize"][0],
                  _TRAY_ICONS["CardRestore"][0]),
              (card.btn_max.text(), restored))
        ht.tray.grab().save(str(SHOTS / "card_tray_icons.png"))
    else:
        check("tray icons: no icon font, so no private-use code points",
              not any(unicodedata.category(c) == "Co"
                      for g in glyphs for c in g), glyphs)
    accessible = [b.accessibleName() for b in icons]
    check("tray icons: each has an accessible name (a screen reader can't "
          "name a private-use code point)",
          all(accessible) and "Reviewers" in accessible
          and "Maximize" in accessible, accessible)
    check("tray icons: the font steppers stay A- / A+ text",
          (card.btn_font_dec.text(), card.btn_font_inc.text())
          == ("A−", "A+"))
    ht._set_open(False)
    card.detach(); card.close()
    a.deleteLater()


def test_header_tray_carries_the_card_actions():
    """The actions that used to hide behind a right-click on the header
    (restart, scheduled send, the lane actions) are
    icon buttons in the hover tray, each with a tooltip naming it. The user
    had forgotten the right-click menu existed. A terminal card has no Stop:
    Ctrl+C in the terminal does it, and the user found the button useless.
    A line-console card keeps it, having no Ctrl+C."""
    from PySide6.QtWidgets import QApplication
    from app.terminal_agent import TerminalAgent
    from app.process_worker import AgentKind, build_spec
    from app.widgets.terminal_card import TerminalCard

    QApplication.instance() or QApplication([])

    a = TerminalAgent(build_spec(AgentKind.CLAUDE, "Acts", cwd=SCRATCH_CWD))
    card = TerminalCard(a)
    card.resize(900, 300); card.show(); pump(60)
    ht = card.header_tools

    def shown():
        return [b for b in ht._buttons if not b.isHidden()]

    ht._set_open(True); pump(20)
    lifecycle = [card.btn_restart, card.btn_sched]
    check("actions: restart/schedule are in the tray",
          all(b in shown() for b in lifecycle))
    check("actions: no Stop button (Ctrl+C in the terminal stops it)",
          card.btn_stop is None
          and not any("Stop" in b.toolTip() for b in ht._buttons))
    check("actions: every tray button has a tooltip",
          all(b.toolTip().strip() for b in shown()),
          [(b.text(), b.toolTip()) for b in shown()])
    check("actions: lane buttons stay out with nothing to offer",
          card.btn_adopt not in shown()
          and card.btn_integrator not in shown())
    ht._set_open(False)

    # a line console has no per-command Ctrl+C, so it keeps its Stop
    # (graceful, stdin EOF): without it only Restart could end its child
    lc = TerminalAgent(build_spec(AgentKind.POWERSHELL, "Line",
                                  cwd=SCRATCH_CWD, pty=False))
    stops = []
    lc.stop = lambda: stops.append(1)
    lc_card = TerminalCard(lc)
    lc_card.resize(900, 300); lc_card.show(); pump(60)
    check("actions: a line-console card keeps its Stop in the tray",
          not lc_card.is_pty and lc_card.btn_stop is not None
          and lc_card.btn_stop in lc_card.header_tools._buttons)
    lc_card.header_tools._set_open(True); pump(20)
    check("actions: a line console's Stop is off while the child is idle",
          not lc_card.btn_stop.isEnabled())
    lc_card.btn_stop.setEnabled(True)
    lc_card.btn_stop.click(); pump(10)
    check("actions: a line console's Stop calls agent.stop", stops == [1])
    lc_card.header_tools._set_open(False)
    lc_card.detach(); lc_card.deleteLater(); pump(10)

    # what MainWindow offers decides the lane buttons, and its label and
    # reason land in their tooltips
    card.integration_info = lambda _agent: {
        "adopt": ("Restart in own lane (new conversation)", False,
                  "This agent is working."),
        "role": ("Make integrator", True, "Types each lane into it.")}
    ht._set_open(True); pump(20)
    check("actions: offered lane buttons appear",
          card.btn_adopt in shown() and card.btn_integrator in shown())
    check("actions: a refused lane action is disabled, with its reason",
          not card.btn_adopt.isEnabled()
          and card.btn_adopt.toolTip().startswith("Restart in own lane")
          and "This agent is working." in card.btn_adopt.toolTip(),
          card.btn_adopt.toolTip())
    got = []
    card.laneActionRequested.connect(lambda aid, act: got.append(act))
    card.btn_integrator.click()
    check("actions: the integrator button asks for the integrator action",
          got == ["integrator"], got)
    ht._set_open(False)

    card.detach(); card.close()
    a.deleteLater()


def test_remote_control_button():
    """The tray's Remote control button types the provider's own
    per-session command (Claude `/remote-control <name>`, agy
    `/remote-control on`) through `nudge`, and only where the CLI has one:
    Codex runs --no-daemon, so its daemon-wide /rc can't reach a card, and
    Grok has none. It is refused, with the reason in its tooltip, whenever
    the text would land in the wrong place: no live prompt, a task still
    waiting for its Enter, or a draft the command would join."""
    from PySide6.QtWidgets import QApplication
    from app import providers
    from app.terminal_agent import TerminalAgent
    from app.process_worker import AgentKind, build_spec
    from app.widgets.terminal_card import TerminalCard

    check("remote: Claude's command carries the agent's name",
          providers.remote_control_command("claude", "Agent 8")
          == "/remote-control Agent 8")
    check("remote: a name can't add a line or a second command",
          providers.remote_control_command("claude", "a\rb\n/clear; c")
          == "/remote-control a b clear c",
          providers.remote_control_command("claude", "a\rb\n/clear; c"))
    check("remote: no name, the bare command",
          providers.remote_control_command("claude", "") == "/remote-control")
    agy = "C:/Users/u/AppData/Local/agy/bin/agy.exe"
    check("remote: agy is switched on, never toggled",
          providers.remote_control_command("gemini", "X", agy)
          == "/remote-control on")
    check("remote: the standalone gemini CLI has no such command",
          providers.remote_control_command("gemini", "X", "gemini.cmd")
          == "")
    check("remote: Codex and Grok have no per-session command",
          providers.remote_control_command("openai", "X") == ""
          and providers.remote_control_command("grok", "X") == "")

    QApplication.instance() or QApplication([])

    def card_for(kind, name, program=""):
        spec = build_spec(kind, name, cwd=SCRATCH_CWD)
        if program:
            spec.program = program
        agent = TerminalAgent(spec)
        card = TerminalCard(agent)
        card.resize(900, 300); card.show(); pump(40)
        return agent, card

    def offered(card):
        ht = card.header_tools
        ht._set_open(True); pump(10)
        on = not card.btn_remote.isHidden()
        ht._set_open(False)
        return on

    for kind, program, want in ((AgentKind.OPENAI, "", False),
                                (AgentKind.GROK, "", False),
                                (AgentKind.GEMINI, agy, True),
                                (AgentKind.GEMINI, "gemini.cmd", False)):
        agent, card = card_for(kind, "R", program)
        check(f"remote: offered on a {kind.value} card ({program}) is {want}",
              offered(card) is want)
        card.detach(); card.close(); agent.deleteLater()

    agent, card = card_for(AgentKind.CLAUDE, "Agent 8")
    typed = []
    state = {"running": False, "ready": True, "box_free": True}
    agent.is_running = lambda: state["running"]
    agent.prompt_ready = lambda: state["ready"]
    agent.nudge = lambda text, *a, **k: typed.append(text) or True
    # Claude's box must be recognized AND empty: a draft, a permission
    # dialog or a menu all read as not free
    card.terminal.prompt_box_free = lambda: state["box_free"]
    check("remote: offered on a Claude card", offered(card))

    ht = card.header_tools
    ht._set_open(True); pump(10)
    check("remote: off while the agent is stopped, saying why",
          not card.btn_remote.isEnabled()
          and "Start the agent" in card.btn_remote.toolTip(),
          card.btn_remote.toolTip())
    card._on_remote_control_clicked()
    check("remote: a stopped agent gets nothing typed", typed == [])
    ht._set_open(False)

    state["running"] = True
    state["box_free"] = False
    ht._set_open(True); pump(10)
    check("remote: off while a dialog or a draft holds the prompt",
          not card.btn_remote.isEnabled()
          and "question" in card.btn_remote.toolTip())
    card._on_remote_control_clicked()
    check("remote: nothing typed into a dialog", typed == [])

    state["box_free"] = True
    card._on_prompt_ready(True); pump(10)
    check("remote: the open tray turns it on when the prompt frees up",
          card.btn_remote.isEnabled())
    check("remote: on at a free prompt, naming where and what it types",
          card.btn_remote.isEnabled()
          and "claude.ai/code" in card.btn_remote.toolTip()
          and "/remote-control Agent 8" in card.btn_remote.toolTip(),
          card.btn_remote.toolTip())
    card.btn_remote.click(); pump(10)
    check("remote: the click types the command through nudge",
          typed == ["/remote-control Agent 8"], typed)
    ht._set_open(False)

    card.detach(); card.close()
    agent.deleteLater()


def test_restart_resets_the_agent_to_its_launch_defaults():
    """Restart reads like closing the card and opening a new agent of the same
    kind. The permission mode the user shifted into (which the manager writes
    back to the spec), a /model override, the AI title, the context badge and
    the task all belonged to the old conversation and must not carry over.
    The name, folder, launch model/effort and the permission mode picked in
    the New Agent dialog stay, that last one through a save and load."""
    from app.process_worker import AgentKind, AgentSpec, build_spec
    from app.terminal_agent import AssignmentState, TerminalAgent

    def make():
        return TerminalAgent(build_spec(AgentKind.CLAUDE, "Keep me",
                                        cwd=SCRATCH_CWD, effort="high"))

    fresh = make()
    a = make()
    a.set_live_model("Sonnet 5", "low", "plan")
    a.spec.set_permission_mode("plan")
    a.set_ai_title("Old conversation")
    a.set_token_usage(200_000, 1_000_000)
    a.set_task("old task")
    a.set_assignment(AssignmentState.WORKING)
    badges = []
    a.model_changed.connect(badges.append)
    # a stub: from IDLE, PtyWorker.restart() STARTS a real claude
    a.worker.restart = lambda: None
    a.restart()

    check("restart-reset: the permission mode is back to the CLI default",
          a.spec.permission_mode == ""
          and "--permission-mode" not in a.spec.effective_args()
          and a.permission_mode() == "", a.spec.effective_args())
    check("restart-reset: the header chip reads like a new agent's",
          a.model_badge() == fresh.model_badge()
          and badges == [fresh.model_badge()],
          (a.model_badge(), fresh.model_badge(), badges))
    check("restart-reset: no old title, context badge or task",
          a.summary() == "" and a.token_badge() == ""
          and a.current_task == ""
          and a.assignment is AssignmentState.IDLE,
          (a.summary(), a.token_badge(), a.current_task))
    check("restart-reset: the name and launch effort stay",
          a.spec.name == "Keep me" and a.spec.effort == "high")
    fresh.dispose()
    a.dispose()

    # the mode picked in the New Agent dialog is a launch default: the
    # manager writes the live mode back to spec.permission_mode, so the
    # pick lives in its own field and survives a save and load
    spec = build_spec(AgentKind.CLAUDE, "Edits", cwd=SCRATCH_CWD,
                      permission_mode="acceptEdits")
    spec.set_permission_mode("plan")          # the user shifted into plan
    spec = AgentSpec.from_dict(spec.to_dict())  # and AI Hive restarted
    check("launch-mode: a save and load keep the launch pick apart",
          spec.permission_mode == "plan"
          and spec.launch_permission_mode == "acceptEdits",
          (spec.permission_mode, spec.launch_permission_mode))
    a = TerminalAgent(spec)
    a.worker.restart = lambda: None
    a.restart()
    args = a.spec.effective_args()
    check("launch-mode: restart comes back in the mode it was created with",
          a.spec.permission_mode == "acceptEdits"
          and "plan" not in args
          and args[args.index("--permission-mode") + 1] == "acceptEdits",
          args)
    a.dispose()

    # a file written before that field existed keeps its stored mode
    legacy = build_spec(AgentKind.CLAUDE, "Old", cwd=SCRATCH_CWD,
                        permission_mode="plan").to_dict()
    del legacy["launch_permission_mode"]
    old = AgentSpec.from_dict(legacy)
    check("launch-mode: an older session file keeps its stored mode",
          old.launch_permission_mode == "plan", old.launch_permission_mode)


def test_restart_blanks_the_card_screen():
    """Restart gives the new child a blank screen, as a fresh terminal would.

    The regression: restart() dropped the agent's raw buffer but the card's
    view kept the old frame and its cursor, so the new Claude painted its
    banner and input box over the old one from wherever the old cursor sat.
    The dying child's last output also arrives after restart() (its EOF
    comes later), and none of that may survive into the new screen."""
    from PySide6.QtWidgets import QApplication

    from app.process_worker import AgentKind, build_spec
    from app.pty_worker import HAS_CONPTY, WorkerState
    from app.terminal_agent import TerminalAgent
    QApplication.instance() or QApplication([])
    if not HAS_CONPTY:
        return skip("restart-blank", "no ConPTY")
    from app.widgets.terminal_card import TerminalCard

    agent = TerminalAgent(build_spec(
        AgentKind.POWERSHELL, "Restart blank", cwd=SCRATCH_CWD, pty=True))
    card = TerminalCard(agent)
    worker = agent.worker
    # stub the worker side: a real restart kills a child and starts another
    worker.restart = lambda: worker._set_state(WorkerState.STOPPING)
    worker._set_state(WorkerState.RUNNING)
    agent._on_pty_output("pty", "old banner\r\nold prompt\r\n\x1b[?2004h> ")
    agent._set_prompt_ready(True)
    check("restart-blank: the old frame is on screen first",
          "old banner" in card.terminal.screen_text()
          and card.terminal.screen.cursor.y > 0)

    agent.restart()
    agent._on_pty_output("pty", "old tail")   # the dying child's last frame
    worker._set_state(WorkerState.DEAD)      # PtyWorker._on_eof
    worker._set_state(WorkerState.IDLE)
    worker._set_state(WorkerState.STARTING)  # ...and the new child
    term = card.terminal
    check("restart-blank: the new child gets an empty screen at the top left",
          not term.screen_text().strip()
          and (term.screen.cursor.x, term.screen.cursor.y) == (0, 0)
          and not term._bracketed_paste, repr(term.screen_text()))
    check("restart-blank: nothing of the old child is kept for replay",
          agent.pty_replay() == "" and not agent.prompt_ready())
    agent._on_pty_output("pty", "new banner")
    check("restart-blank: the new banner draws on the first row",
          term.screen_text().splitlines()[0].startswith("new banner"))

    # a plain start is not a restart: what is on screen stays
    worker._set_state(WorkerState.IDLE)
    worker._set_state(WorkerState.STARTING)
    check("restart-blank: a later start keeps the screen",
          "new banner" in term.screen_text())
    card.detach()
    worker._set_state(WorkerState.IDLE)
    agent.dispose()


def test_restart_drops_the_dying_childs_frames():
    """What a Restart's old child draws while it dies never reaches the new
    conversation: its footer must not make the new child read as ready, and
    a plan-limit banner on it must not park the new one. The view drops a
    selection made on the old frame, a restored screen's pending projection
    is cancelled, a restart whose new child never starts stops dropping
    output, and Restart in own lane gets the same blank screen."""
    from PySide6.QtWidgets import QApplication

    from app.process_worker import AgentKind, build_spec
    from app.pty_worker import HAS_CONPTY, WorkerState
    from app.terminal_agent import TerminalAgent
    QApplication.instance() or QApplication([])
    if not HAS_CONPTY:
        return skip("restart-tail", "no ConPTY")
    from app.widgets.terminal_card import TerminalCard

    agent = TerminalAgent(build_spec(
        AgentKind.CLAUDE, "Restart tail", cwd=SCRATCH_CWD, pty=True))
    card = TerminalCard(agent)
    term = card.terminal
    worker = agent.worker
    worker.restart = lambda: worker._set_state(WorkerState.STOPPING)
    worker._set_state(WorkerState.RUNNING)
    agent._on_pty_output("pty", "old line\r\n" * 60)
    pushed = term.screen.history.top.pushed
    term._sel_anchor, term._sel_end = (0, 0), (0, 3)

    agent.restart()
    # the dying child's last frames: the footer, then a limit banner
    agent._on_pty_output("pty", "? for shortcuts\r\n")
    agent._on_pty_output("pty", "You've hit your session limit \xb7 resets "
                                "4:40am (Europe/Budapest)\r\n")
    check("restart-tail: the old child's footer does not make the new one "
          "ready", not agent.prompt_ready())
    check("restart-tail: a limit banner on the old frame parks nothing",
          not agent._limit_blocked)
    worker._set_state(WorkerState.DEAD)
    worker._set_state(WorkerState.IDLE)
    worker._set_state(WorkerState.STARTING)
    check("restart-tail: the old frame's selection is gone",
          term._sel_anchor is None and term._sel_end is None)
    check("restart-tail: absolute line ids keep counting up",
          pushed > 0 and term.screen.history.top.pushed == pushed,
          (pushed, term.screen.history.top.pushed))
    agent._on_pty_output("pty", "new banner")
    check("restart-tail: the new child's output is kept",
          "new banner" in agent.pty_replay()
          and "old line" not in agent.pty_replay())
    card.detach()
    worker._set_state(WorkerState.IDLE)
    agent.dispose()

    # a restored screen waiting for its settled-size projection
    seeded = TerminalAgent(build_spec(
        AgentKind.POWERSHELL, "Seeded", cwd=SCRATCH_CWD, pty=True))
    seeded.seed_pty_replay("PREVIOUS-RUN-SCREEN\r\n")
    scard = TerminalCard(seeded)
    check("restart-tail: the restored screen's projection is pending",
          scard._settle_timer.isActive() and scard._boot_seed)
    seeded.worker.restart = lambda: seeded.worker._set_state(
        WorkerState.STARTING)
    seeded.restart()
    check("restart-tail: Restart cancels the restored screen's projection",
          not scard._settle_timer.isActive() and not scard._restored_hooked
          and not scard._boot_seed)
    pump(400)
    check("restart-tail: ...so it never replays over the new child",
          "PREVIOUS-RUN-SCREEN" not in scard.terminal.screen_text())
    scard.detach()
    seeded.worker._set_state(WorkerState.IDLE)
    seeded.dispose()

    # a restart whose new child never starts
    failed = TerminalAgent(build_spec(
        AgentKind.POWERSHELL, "Failed", cwd=SCRATCH_CWD, pty=True))
    failed.worker.restart = lambda: failed.worker._set_state(
        WorkerState.STOPPING)
    failed.worker._set_state(WorkerState.RUNNING)
    failed.restart()
    failed.worker._set_state(WorkerState.DEAD)
    pump(30)
    failed._on_pty_output("pty", "after the failed start")
    check("restart-tail: a restart that never started stops dropping output",
          "after the failed start" in failed.pty_replay())
    failed.dispose()

    # Restart in own lane: the worker already stopped, the lane's first
    # child starts on a blank screen
    adopt = TerminalAgent(build_spec(
        AgentKind.POWERSHELL, "Adopt", cwd=SCRATCH_CWD, pty=True))
    resets = []
    adopt.screen_reset.connect(lambda: resets.append(1))
    adopt._on_pty_output("pty", "main folder frame")
    adopt.begin_fresh_screen()
    adopt.worker._set_state(WorkerState.STARTING)
    check("restart-tail: Restart in own lane starts on a blank screen",
          resets == [1] and adopt.pty_replay() == "")
    adopt.worker._set_state(WorkerState.IDLE)
    adopt.dispose()


def test_terminal_find():
    """The terminal's search: matches cover the scrollback and the live
    screen, case-insensitive, on their real columns past wide glyphs. The
    active match is the one nearest the view, stepping wraps and scrolls,
    a refined query keeps it, new output and a history wipe keep it in
    place, and the active and other matches paint in their own colors."""
    from PySide6.QtGui import QColor
    from PySide6.QtWidgets import QApplication

    from app.widgets.terminal_view import (FIND_ACTIVE, FIND_HIT,
                                           TerminalView)

    QApplication.instance() or QApplication([])

    def abs_text(view, abs_line):
        """The text of an absolute line, wherever the view is scrolled."""
        top = view.screen.history.top
        idx = abs_line - (view.history_pushed() - len(top))
        line = top[idx] if idx < len(top) \
            else view.screen.buffer[idx - len(top)]
        return "".join(line[c].data
                       for c in range(view.screen.columns)).rstrip()

    def visible(view, abs_line):
        return 0 <= abs_line - view.abs_line_at_row(0) < view.screen.lines

    v = TerminalView(rows=10, cols=40)
    v.resize(400, 200)
    for i in range(60):
        v.feed(f"line {i}" + (" Needle here" if i % 10 == 3 else "") + "\r\n")
    v.feed("> prompt")
    changes = []
    v.findChanged.connect(lambda a, t: changes.append((a, t)))

    v.set_find_query("needle")
    lines = [m[0] for m in v.find_matches()]
    check("find: case-insensitive, one match per row that has one",
          len(lines) == 6, v.find_matches())
    check("find: matches are in reading order", lines == sorted(lines))
    check("find: a match's line is the line that says it",
          [abs_text(v, ln) for ln in lines]
          == [f"line {n} Needle here" for n in (3, 13, 23, 33, 43, 53)],
          [abs_text(v, ln) for ln in lines])
    # the view sat at the bottom, so the active match is the newest one
    # above it, scrolled into view, not the oldest line in history
    check("find: the active match is the one nearest the view",
          v.find_state() == (6, 6), v.find_state())
    check("find: findChanged carries the count",
          changes and changes[-1] == (6, 6), changes)
    check("find: the active match is scrolled into view",
          visible(v, lines[-1]), v.scroll_offset())
    m = v.find_matches()[-1]
    check("find: the match spans the word's columns",
          (m[1], m[2]) == (len("line 53 "), len("line 53 Needle") - 1), m)

    v.find_step(1)
    check("find: next wraps from the last match to the first",
          v.find_state() == (1, 6), v.find_state())
    check("find: stepping scrolls the match into view",
          visible(v, lines[0]), v.scroll_offset())
    v.find_step(-1)
    check("find: previous wraps from the first match to the last",
          v.find_state() == (6, 6), v.find_state())
    v.find_step(-1)
    check("find: previous steps back one", v.find_state() == (5, 6))

    # refining keeps the active match while it still matches
    active_line = v.find_matches()[4][0]
    v.set_find_query("needle h")
    check("find: a refined query keeps the active match",
          v.find_state()[1] == 6
          and v.find_matches()[v.find_state()[0] - 1][0] == active_line,
          v.find_state())
    v.set_find_query("needle hx")
    check("find: no match reads 0/0", v.find_state() == (0, 0))
    v.set_find_query("needle")

    # new output: the matches catch up, the active match and the view stay
    keep = v.find_matches()[v.find_state()[0] - 1]
    top_before = v.abs_line_at_row(0)
    check("find: the test starts scrolled back", v.scroll_offset() > 0)
    v.feed("\r\nfresh needle one\r\nfresh needle two\r\n")
    check("find: new output arms the rescan", v._find_timer.isActive())
    v._find_timer.stop()
    v._find_refresh()
    check("find: the rescan counts the new matches",
          v.find_state()[1] == 8, v.find_state())
    check("find: the active match survives the rescan",
          v.find_matches()[v.find_state()[0] - 1] == keep,
          (v.find_matches(), keep))
    check("find: the rescan does not move a scrolled-back view",
          v.abs_line_at_row(0) == top_before,
          (v.abs_line_at_row(0), top_before))

    # paint: the active match on orange, another on yellow
    p = TerminalView(rows=6, cols=40)
    p.resize(400, 150)
    p.feed("a needle\r\nb needle\r\n")
    p.set_find_query("needle")
    check("find: on a fresh screen the first match is active",
          p.find_state() == (1, 2), p.find_state())
    img = p.grab().toImage()

    def fill_at(match):
        r = match[0] - p.abs_line_at_row(0)
        x0, _y0, _x1, y1 = p.cell_bounds(match[1], r)
        return img.pixelColor(x0 + 1, y1 - 2)
    check("find: the active match is painted orange",
          fill_at(p.find_matches()[0]) == QColor(FIND_ACTIVE),
          fill_at(p.find_matches()[0]).name())
    check("find: another match is painted yellow",
          fill_at(p.find_matches()[1]) == QColor(FIND_HIT),
          fill_at(p.find_matches()[1]).name())
    # a selection dragged over a match stays visible on top of its box
    p._sel_anchor, p._sel_end = (1, 2), (1, 7)
    img = p.grab().toImage()
    check("find: a selection over a match still shows",
          fill_at(p.find_matches()[1]) != QColor(FIND_HIT),
          fill_at(p.find_matches()[1]).name())

    v.clear_find()
    check("find: closing drops every match",
          v.find_matches() == [] and v.find_state() == (0, 0))
    check("find: closing tells the bar", changes[-1] == (0, 0))
    check("find: closing keeps the row text for the next search",
          len(v._find_cache) > 0, len(v._find_cache))
    v.feed("more needle\r\n")
    check("find: a closed search does not rescan", not v._find_timer.isActive())

    # a search that found nothing yet: when matches arrive, the active one
    # is the newest above the view, as for a fresh query, not the oldest
    z = TerminalView(rows=5, cols=40)
    z.set_find_query("zebra")
    check("find: nothing to find reads 0/0", z.find_state() == (0, 0))
    z.feed("".join(f"zebra {i}\r\n" for i in range(20)) + "plain\r\n" * 6)
    z._find_timer.stop()
    z._find_refresh()
    check("find: matches that arrive later start at the newest",
          z.find_state() == (20, 20), z.find_state())
    check("find: ...without scrolling the view", z.scroll_offset() == 0)

    # wide glyphs: string index is not column
    w = TerminalView(rows=4, cols=30)
    w.feed("中文 needle 中\r\n")
    w.set_find_query("needle")
    check("find: a match after wide glyphs sits on its real columns",
          w.find_matches() and w.find_matches()[0][1:] == (5, 10),
          w.find_matches())
    w.set_find_query("文")
    check("find: a wide glyph match covers both of its cells",
          w.find_matches() and w.find_matches()[0][1:] == (2, 3),
          w.find_matches())

    # a history wipe (a reflow's reprint, ED 3) gives every reprinted line
    # a new id past the old active match: the rescan picks from the view
    # rather than jumping to the oldest match
    h = TerminalView(rows=10, cols=40)
    h.resize(400, 200)
    body = "".join(f"line {i}" + (" needle" if i % 10 == 3 else "")
                   + "\r\n" for i in range(60))
    h.feed(body)
    h.set_find_query("needle")
    h.find_step(-1)
    h.feed("\x1b[3J\x1b[2J\x1b[H")      # the wipe, then the reprint
    h.feed(body)
    h._find_timer.stop()
    h._find_refresh()
    check("find: after a history wipe the active match is the one by "
          "the view, not the oldest",
          h.find_state() == (6, 6), h.find_state())

    # a new query starts from what is on screen, not from an active match
    # the user scrolled away from
    a = TerminalView(rows=10, cols=40)
    a.resize(400, 200)
    a.feed("".join(f"row {i} " + ("needle" if i % 10 == 3 else "")
                   + (" pick" if i in (12, 55) else "") + "\r\n"
                   for i in range(60)))
    a.set_find_query("needle")
    a.find_step(1)              # wraps to the oldest match, far up
    a.scroll_by(-10 ** 6)       # the user wheels back to the bottom
    a.set_find_query("pick")
    check("find: a new query picks the match on screen, not one past "
          "the old active match",
          a.find_state() == (2, 2) and a.scroll_offset() == 0,
          (a.find_state(), a.scroll_offset()))

    # Enter right after the agent printed the first match, before the
    # rescan ran, still finds it
    e = TerminalView(rows=6, cols=40)
    e.set_find_query("error")
    e.feed("an error\r\n")
    e.find_step(1)
    check("find: stepping runs a pending rescan even from 0/0",
          e.find_state() == (1, 1), e.find_state())

    # the scrollbar's ticks: one entry per line, however often it matches
    f = TerminalView(rows=6, cols=40)
    f.feed("e e e\r\nxyz\r\ne\r\n")
    f.set_find_query("e")
    tick_lines, tick_active = f.find_lines()
    check("find: the scrollbar gets one line per row, not one per match",
          len(f.find_matches()) == 4
          and tick_lines == sorted({m[0] for m in f.find_matches()})
          and len(tick_lines) == 2, (f.find_matches(), tick_lines))
    check("find: the scrollbar knows the active match's line",
          tick_active == f.find_matches()[f.find_state()[0] - 1][0],
          tick_active)


def test_terminal_find_keys():
    """Ctrl+F asks for the find bar and types nothing, except on the
    alternate screen, where less and vim page with it. F3 belongs to the
    child until a search is open, then F3 and Shift+F3 step."""
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QKeyEvent
    from PySide6.QtWidgets import QApplication

    from app.widgets.terminal_view import TerminalView

    QApplication.instance() or QApplication([])
    K, M = Qt.Key, Qt.KeyboardModifier

    def press(view, key, mods=M.NoModifier):
        view.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, key, mods, ""))

    k = TerminalView(rows=6, cols=40)
    sent, asked = [], []
    k.keyInput.connect(sent.append)
    k.findRequested.connect(lambda: asked.append(1))
    press(k, K.Key_F, M.ControlModifier)
    check("find: Ctrl+F asks for the find bar", asked == [1], asked)
    check("find: Ctrl+F sends nothing to the agent", sent == [], sent)
    press(k, K.Key_F3)
    check("find: F3 with no search goes to the agent",
          sent == ["\x1bOR"], sent)
    sent.clear()
    k.feed("alpha beta alpha\r\n")
    k.set_find_query("alpha")
    press(k, K.Key_F3)
    check("find: F3 steps while a search is open",
          k.find_state() == (2, 2) and sent == [], (k.find_state(), sent))
    press(k, K.Key_F3, M.ShiftModifier)
    check("find: Shift+F3 steps back", k.find_state() == (1, 2))
    # less and vim page forward with Ctrl+F on the alternate screen
    sent.clear()
    asked.clear()
    k.feed("\x1b[?1049h")
    press(k, K.Key_F, M.ControlModifier)
    check("find: on the alternate screen Ctrl+F goes to the program",
          asked == [] and sent == ["\x06"], (asked, sent))
    k.feed("\x1b[?1049l")


def test_terminal_find_bar():
    """The card's find bar: Ctrl+F opens it at the top right with the last
    query or a one-line selection, typing searches as you go, Enter,
    Shift+Enter, Ctrl+G and the arrows step, Esc closes it and clears the
    highlights, and no key typed into the bar ever reaches the agent. A
    wheel over it reaches a mouse-tracking agent at the cell under it, and
    a boot veil closes it."""
    from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
    from PySide6.QtGui import QKeyEvent, QWheelEvent
    from PySide6.QtWidgets import QApplication

    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import TerminalAgent
    from app.widgets.terminal_card import TerminalCard

    app = QApplication.instance() or QApplication([])
    K, M = Qt.Key, Qt.KeyboardModifier

    def press(view, key, mods=M.NoModifier):
        view.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, key, mods, ""))

    agent = TerminalAgent(build_spec(AgentKind.CLAUDE, "Find", cwd=SCRATCH_CWD,
                                     pty=True))
    agent.worker.start = lambda: None       # a keypress wakes a stopped card
    card = TerminalCard(agent)
    card.resize(700, 360)
    card.show()
    pump(60)
    t, bar = card.terminal, card.find_bar
    typed = []
    t.keyInput.connect(typed.append)
    for i in range(40):
        t.feed(f"row {i} {'Target' if i in (5, 30) else ''}\r\n")
    check("find: the bar starts hidden", not bar.isVisible())
    press(t, K.Key_F, M.ControlModifier)
    check("find: Ctrl+F in the terminal opens the bar", bar.isVisible())
    check("find: the bar sits at the top right, left of the scrollbar",
          bar.y() == 0 and bar.geometry().right() < card.scroll_bar.x(),
          (bar.geometry(), card.scroll_bar.geometry()))
    check("find: rows under the bar count as hidden for scrolling to",
          t._find_top_row() * t._cell_h + 4 >= bar.height() > 0,
          (t._find_top_row(), t._cell_h, bar.height()))
    bar.edit.setText("target")
    check("find: typing searches as you go",
          t.find_state() == (2, 2) and bar.count.text() == "2/2",
          (t.find_state(), bar.count.text()))

    def key_in_bar(key, mods=M.NoModifier):
        QApplication.sendEvent(bar.edit, QKeyEvent(QEvent.Type.KeyPress,
                                                   key, mods, ""))
    key_in_bar(K.Key_Return)
    check("find: Enter in the bar goes to the next match",
          t.find_state() == (1, 2) and bar.count.text() == "1/2",
          bar.count.text())
    key_in_bar(K.Key_Return, M.ShiftModifier)
    check("find: Shift+Enter goes to the previous one",
          t.find_state() == (2, 2), t.find_state())
    key_in_bar(K.Key_G, M.ControlModifier)
    check("find: Ctrl+G goes to the next one too", t.find_state() == (1, 2))
    for key in (K.Key_Up, K.Key_Down, K.Key_PageUp, K.Key_F5, K.Key_Tab):
        key_in_bar(key)
    check("find: keys the query box ignores never reach the agent",
          typed == [], typed)
    bar.next_btn.click()
    check("find: the next arrow steps", t.find_state() == (2, 2))

    # a wheel over the bar reaches a mouse-tracking agent at the cell under
    # the pointer, not at the bar's own top left mapped onto cell (0, 0)
    t.feed("\x1b[?1000h\x1b[?1006h")
    local = QPointF(20, 10)
    glob = QPointF(bar.mapToGlobal(local))
    QApplication.sendEvent(bar, QWheelEvent(
        local, glob, QPoint(), QPoint(0, 120), Qt.MouseButton.NoButton,
        M.NoModifier, Qt.ScrollPhase.NoScrollPhase, False))
    row, col = t._cell_at(QPointF(bar.mapToParent(local)))
    check("find: a wheel over the bar is reported at the cell under it",
          typed and typed[-1].startswith(f"\x1b[<64;{col + 1};{row + 1}M")
          and col > 10, (typed, row, col))
    t.feed("\x1b[?1006l\x1b[?1000l")
    typed.clear()
    t.grab()
    card.scroll_bar.grab()     # the find ticks paint without error
    key_in_bar(K.Key_Escape)
    check("find: Esc closes the bar", not bar.isVisible())
    check("find: closing clears the highlights", t.find_matches() == [])
    check("find: Esc in the bar is not sent to the agent", typed == [], typed)

    # Ctrl+F again brings the last query back and searches it
    press(t, K.Key_F, M.ControlModifier)
    check("find: reopening keeps the last query",
          bar.isVisible() and bar.edit.text() == "target"
          and bar.edit.selectedText() == "target" and t.find_state()[1] == 2,
          (bar.edit.text(), t.find_state()))
    key_in_bar(K.Key_Escape)
    # a one-line selection becomes the query
    t.feed("pick this word\r\n")
    r = t.screen.cursor.y - 1
    t._sel_anchor, t._sel_end = (r, 5), (r, 8)
    press(t, K.Key_F, M.ControlModifier)
    check("find: the terminal's selection becomes the query",
          bar.edit.text() == "this", bar.edit.text())
    key_in_bar(K.Key_Escape)
    t._sel_anchor, t._sel_end = (0, 0), (2, 3)
    press(t, K.Key_F, M.ControlModifier)
    check("find: a multi-line selection does not replace the query",
          bar.edit.text() == "this", bar.edit.text())
    key_in_bar(K.Key_Escape)
    check("find: nothing typed in the bar reached the agent",
          typed == [], typed)

    # a boot veil over an open bar would leave the focus in a box nobody
    # can see: the veil closes the bar
    press(t, K.Key_F, M.ControlModifier)
    check("find: the bar is open before the veil", bar.isVisible())
    card._begin_boot_veil()
    check("find: a starting agent's veil closes the find bar",
          not bar.isVisible())
    card._dismiss_boot_veil()

    card.detach()
    card.close()
    agent.deleteLater()
    app.processEvents()


# ------------------------------------------------- terminal font picker ---

def _reset_terminal_font():
    """The picker's state is process-wide (ui_theme), and later tests expect
    the default look."""
    from app import ui_theme
    ui_theme.TERMINAL_FONT = ui_theme.DEFAULT_TERMINAL_FONT
    ui_theme.TERMINAL_LETTER_PX = 0


def test_terminal_font_option_persists():
    """Options > Terminal font and Letter spacing: two rows in the panel,
    the stepper stops at 0 and 3 px, every change marks the session for
    saving, both keys go to ui and come back through a temp SessionStore,
    and junk values fall back to Default and 0 px."""
    import shutil
    from PySide6.QtWidgets import QApplication

    from app import ui_theme
    from app.session_store import SessionStore
    from app.widgets.main_window import TopBar
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-termfont-"))
    try:
        bar = TopBar()
        sel = bar.terminal_font_select
        ids = [sel.itemData(i) for i in range(sel.count())]
        check("term font: the dropdown offers the whole table, Default "
              "first, Load a custom font last",
              ids == [*ui_theme.TERMINAL_FONTS, None, "load-custom-font"]
              and ids[0] == "default", ids)
        check("term font: a fresh bar shows Default and 0 px",
              sel.currentData() == "default"
              and bar.letter_px_label.text() == "0 px",
              (sel.currentData(), bar.letter_px_label.text()))
        check("term font: both rows sit in the Options panel",
              all(bar.options_panel.isAncestorOf(w)
                  for w in (sel, bar.letter_dec_btn, bar.letter_px_label,
                            bar.letter_inc_btn)))
        fonts, deltas = [], []
        bar.terminalFontChanged.connect(fonts.append)
        bar.letterSpacingDelta.connect(deltas.append)
        sel.setCurrentIndex(sel.findData("plex"))
        bar.letter_inc_btn.click()
        bar.letter_dec_btn.click()
        check("term font: the rows emit the font id and -1 / +1",
              fonts == ["plex"] and deltas == [1, -1], (fonts, deltas))
        bar.set_terminal_font("default")
        bar.set_letter_spacing(2)
        check("term font: set_terminal_font and set_letter_spacing reflect "
              "without re-emitting",
              fonts == ["plex"] and sel.currentData() == "default"
              and bar.letter_px_label.text() == "2 px")
        bar.deleteLater()

        win = create_main_window(SessionStore(path=tmp / "session.json"))
        win._save_timer.stop()
        win._change_terminal_font("jetbrains")
        check("term font: picking a font marks the session for saving",
              ui_theme.TERMINAL_FONT == "jetbrains"
              and win._save_timer.isActive())
        win._save_timer.stop()
        for _ in range(5):
            win._change_letter_spacing(+1)
        check("term font: letter spacing stops at 3 px and saves",
              ui_theme.TERMINAL_LETTER_PX == 3
              and win.top_bar.letter_px_label.text() == "3 px"
              and win._save_timer.isActive(),
              ui_theme.TERMINAL_LETTER_PX)
        for _ in range(5):
            win._change_letter_spacing(-1)
        check("term font: ...and at 0 px on the way down",
              ui_theme.TERMINAL_LETTER_PX == 0)
        win._change_letter_spacing(+1)
        win._change_letter_spacing(+1)
        ui = win._session_payload()["ui"]
        check("term font: both are persisted under ui",
              ui.get("terminal_font") == "jetbrains"
              and ui.get("terminal_letter_px") == 2, ui)
        win._save_session()
        win._save_timer.stop()
        win.close()
        app.processEvents()

        _reset_terminal_font()
        again = create_main_window(SessionStore(path=tmp / "session.json"))
        check("term font: both survive a close and reopen",
              ui_theme.TERMINAL_FONT == "jetbrains"
              and ui_theme.TERMINAL_LETTER_PX == 2
              and again.top_bar.terminal_font_select.currentData()
              == "jetbrains"
              and again.top_bar.letter_px_label.text() == "2 px",
              (ui_theme.TERMINAL_FONT, ui_theme.TERMINAL_LETTER_PX))
        again._restore_ui_state({"ui": {"terminal_font": "comic-sans",
                                        "terminal_letter_px": "wide"}})
        check("term font: junk values restore as Default and 0 px",
              ui_theme.TERMINAL_FONT == "default"
              and ui_theme.TERMINAL_LETTER_PX == 0
              and again.top_bar.terminal_font_select.currentData()
              == "default"
              and again.top_bar.letter_px_label.text() == "0 px")
        got = [ui_theme.saved_letter_px({"terminal_letter_px": v})
               for v in (7, -2, True, 2.5, None, "2", 3)]
        check("term font: a saved spacing is clamped to 0..3, non-ints are 0",
              got == [3, 0, 0, 0, 0, 0, 3], got)
        got = [ui_theme.saved_terminal_font(ui) for ui in
               ({}, {"terminal_font": None}, {"terminal_font": 5},
                {"terminal_font": "theme"})]
        check("term font: a saved font id must be in the table",
              got == ["default", "default", "default", "theme"], got)
        again._save_timer.stop()
        again.close()
        app.processEvents()
    finally:
        _reset_terminal_font()
        shutil.rmtree(tmp, ignore_errors=True)


def test_terminal_font_follows_theme():
    """Default keeps today's look on every skin: Consolas in the pty
    terminals, the skin's console_font in line-mode cards. Theme font
    re-resolves on a theme switch; a picked family ignores one. A card with
    its own font size keeps it through a family change."""
    import shutil
    from PySide6.QtGui import QFontInfo
    from PySide6.QtWidgets import QApplication

    from app import ui_theme
    from app.process_worker import AgentKind, build_spec
    from app.pty_worker import HAS_CONPTY
    from app.session_store import SessionStore
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)
    if not HAS_CONPTY:
        skip("term font: theme follow", "no ConPTY, so no pty cards")
        return
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-termtheme-"))
    chrome = app.property("chromeFamily") or "Segoe UI"
    try:
        for tid in ui_theme.THEMES:
            ui_theme.apply_theme(tid)
            check(f"term font: Default is Consolas in the terminals on {tid}",
                  ui_theme.terminal_font_families() == ["Consolas"])
            check(f"term font: Default leaves line mode on {tid}'s font",
                  ui_theme.line_console_font() == ui_theme.CONSOLE_FONT)
        ui_theme.apply_theme(ui_theme.DEFAULT_THEME_ID)

        win = create_main_window(SessionStore(path=tmp / "session.json"))
        win._save_timer.stop()
        ws = win.manager.workspaces[0]
        plain = win.manager.add_terminal(
            ws.id, build_spec(AgentKind.POWERSHELL, "Plain", cwd=SCRATCH_CWD,
                              pty=True), autostart=False)
        own = win.manager.add_terminal(
            ws.id, build_spec(AgentKind.POWERSHELL, "Own", cwd=SCRATCH_CWD,
                              pty=True, font_px=19), autostart=False)
        line = win.manager.add_terminal(
            ws.id, build_spec(AgentKind.CMD, "Line", cwd=SCRATCH_CWD,
                              pty=False), autostart=False)
        page = win._pages[ws.id]
        pv = page.card_for(plain.id).terminal
        ov = page.card_for(own.id).terminal
        lc = page.card_for(line.id).console

        def line_family():
            lc.ensurePolished()
            return QFontInfo(lc.font()).family()

        check("term font: a new pty card starts in Consolas, no spacing",
              pv.font_families() == ["Consolas"]
              and pv.letter_spacing() == 0
              and pv._font.letterSpacing() == 0)
        win._change_theme("adeptus-mechanicus")
        check("term font: Default stays Consolas on Adeptus Mechanicus",
              pv.font_families() == ["Consolas"]
              and QFontInfo(pv._font).family() == "Consolas")
        check("term font: ...while line mode keeps Share Tech Mono",
              line_family() == "Share Tech Mono", line_family())

        win._change_terminal_font("theme")
        check("term font: Theme font puts the skin's font in the terminals",
              pv.font_families() == ["Share Tech Mono", "Consolas"]
              and QFontInfo(pv._font).family() == "Share Tech Mono",
              pv.font_families())
        win._change_theme("obsidian")
        check("term font: Theme font follows a theme switch",
              pv.font_families() == ["Consolas", "Cascadia Mono"],
              pv.font_families())

        win._change_terminal_font("plex")
        check("term font: a picked family reaches the pty cards",
              QFontInfo(pv._font).family() == "IBM Plex Mono"
              and QFontInfo(ov._font).family() == "IBM Plex Mono")
        check("term font: ...and the line-mode console",
              line_family() == "IBM Plex Mono", line_family())
        win._change_theme("adeptus-mechanicus")
        check("term font: a picked family ignores a theme switch",
              pv.font_families() == ["IBM Plex Mono", "Consolas"]
              and line_family() == "IBM Plex Mono",
              (pv.font_families(), line_family()))
        check("term font: a card's own font size survives a family change",
              ov.font_size() == 19
              and pv.font_size() == ui_theme.CONSOLE_FONT_PX,
              (ov.font_size(), pv.font_size()))
        win._change_letter_spacing(+1)
        check("term font: letter spacing reaches every pty card at its size",
              pv.letter_spacing() == 1 and ov.letter_spacing() == 1
              and ov.font_size() == 19)
        win._save_timer.stop()
        win.close()
        app.processEvents()
    finally:
        _reset_terminal_font()
        ui_theme.apply_theme(ui_theme.DEFAULT_THEME_ID)
        app.setStyleSheet(ui_theme.build_qss(chrome))
        shutil.rmtree(tmp, ignore_errors=True)


def test_terminal_font_setters_debounce():
    """The family, spacing and size setters measure the new cell at once and
    resize the pty once, through the 120 ms debounce, however many clicks
    came first. Ctrl+wheel zoom still resizes at once. Spacing adds exactly
    its px to the cell."""
    from PySide6.QtCore import QPoint, QPointF, Qt
    from PySide6.QtGui import QWheelEvent
    from PySide6.QtWidgets import QApplication

    from app.widgets.terminal_view import CELL_PAD_X, CELL_PAD_Y, TerminalView

    QApplication.instance() or QApplication([])
    tv = TerminalView(rows=10, cols=60)
    tv.resize(int(60 * tv._cell_w) + 2 * CELL_PAD_X + 1,
              int(10 * tv._cell_h) + 2 * CELL_PAD_Y + 1)
    tv.flush_resize()
    sizes = []
    tv.sizeChanged.connect(lambda r, c: sizes.append((r, c)))
    cw = tv._cell_w
    tv.set_letter_spacing(1)
    tv.set_letter_spacing(2)
    tv.set_letter_spacing(3)
    check("term font: spacing grows the cell by exactly its px",
          tv._cell_w == cw + 3, (cw, tv._cell_w))
    tv.set_font_families(["IBM Plex Mono", "Consolas"])
    tv.set_font_size(15)
    check("term font: a burst of setters resizes nothing yet",
          sizes == [] and tv._resize_timer.isActive(), sizes)
    tv.flush_resize()   # what the debounce timer does when it fires
    check("term font: ...then the pty resizes once", len(sizes) == 1, sizes)
    sizes.clear()
    ev = QWheelEvent(QPointF(10, 10), QPointF(10, 10), QPoint(0, 0),
                     QPoint(0, 120), Qt.MouseButton.NoButton,
                     Qt.KeyboardModifier.ControlModifier,
                     Qt.ScrollPhase.NoScrollPhase, False)
    tv.wheelEvent(ev)
    check("term font: Ctrl+wheel zoom still resizes at once",
          tv.font_size() == 16 and len(sizes) == 1
          and not tv._resize_timer.isActive(), (tv.font_size(), sizes))
    tv.deleteLater()


def test_terminal_font_families_resolve():
    """Every font in the table resolves to its own family, headless, with
    the bundled files registered, and every bundled family ships its
    license as a static face."""
    import os
    from PySide6.QtGui import QFont, QFontDatabase, QFontInfo
    from PySide6.QtWidgets import QApplication

    from app import ui_theme
    from main import setup_application
    from .harness import ROOT

    app = QApplication.instance() or QApplication([])
    setup_application(app)
    have = set(QFontDatabase.families())
    fonts = ROOT / "app" / "assets" / "fonts"
    bundled = {"cascadia": "CascadiaMono-OFL.txt",
               "jetbrains": "JetBrainsMono-OFL.txt",
               "plex": "IBMPlexMono-OFL.txt",
               "atkinson": "AtkinsonHyperlegibleMono-OFL.txt",
               "opendyslexic": "OpenDyslexicMono-LICENSE.txt"}
    for fid in ui_theme.TERMINAL_FONTS:
        families = ui_theme.terminal_font_families(fid)
        want = families[0]
        if fid not in bundled and want not in have:
            skip(f"term font: {fid} resolves", f"{want} is not installed")
            continue
        got = QFontInfo(QFont(families)).family()
        check(f"term font: {fid} resolves to {want}", got == want, got)
    for fid, name in bundled.items():
        check(f"term font: {fid} ships its license",
              (fonts / "licenses" / name).is_file(), name)
    faces = [n for n in os.listdir(fonts)
             if n.lower().endswith((".ttf", ".otf"))]
    check("term font: every bundled face is a static file",
          not [n for n in faces if "[" in n or "variable" in n.lower()],
          faces)


def _font_fixtures(folder: Path) -> dict:
    """A real font no built-in entry draws (Spectral, a manuscript face),
    and files that only pretend to be fonts."""
    import shutil
    from .harness import ROOT
    good = folder / "Spectral-Regular.ttf"
    shutil.copyfile(ROOT / "app" / "assets" / "fonts" / "Spectral-Regular.ttf",
                    good)
    files = {"good": good}
    for key, name, data in (
            ("txt", "notes.txt", b"just some text\n"),
            ("pdf", "manual.pdf", b"%PDF-1.7\n"),
            ("jpeg", "photo.jpeg", b"\xff\xd8\xff\xe0JFIF"),
            ("woff", "web.woff", b"wOFF\x00\x01\x00\x00"),
            ("fake_ttf", "photo.ttf", b"\xff\xd8\xff\xe0JFIF"),
            ("woff_ttf", "web.ttf", b"wOF2\x00\x01\x00\x00"),
            ("empty", "empty.otf", b""),
            ("broken", "broken.ttf", b"\x00\x01\x00\x00" + b"\x00" * 60)):
        files[key] = folder / name
        files[key].write_bytes(data)
    return files


def test_custom_font_install():
    """Load a custom font: only .ttf, .otf and .ttc files whose first bytes
    say font get in, with a reason the user can act on for everything else.
    A good file is copied beside session.json, offered under its family
    name, and loading it again adds nothing."""
    import os
    import shutil
    from PySide6.QtGui import QFont, QFontInfo
    from PySide6.QtWidgets import QApplication

    from app import custom_fonts, ui_theme
    from main import setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-customfont-"))
    store_fonts = custom_fonts.fonts_dir(tmp / "store")
    try:
        src = _font_fixtures(tmp)
        check("custom font: a real TTF passes the check",
              custom_fonts.validate(str(src["good"])) is None)
        for key in ("txt", "pdf", "jpeg", "woff"):
            reason = custom_fonts.validate(str(src[key])) or ""
            check(f"custom font: a .{src[key].suffix[1:]} is refused by name",
                  "is not a font file" in reason and ".ttf" in reason,
                  reason)
        reason = custom_fonts.validate(str(src["fake_ttf"])) or ""
        check("custom font: a JPEG named .ttf is refused by its bytes",
              "even though its name ends in .ttf" in reason, reason)
        reason = custom_fonts.validate(str(src["woff_ttf"])) or ""
        check("custom font: a WOFF named .ttf asks for the TTF or OTF",
              "web font" in reason, reason)
        check("custom font: an empty file is refused",
              custom_fonts.validate(str(src["empty"])) == "The file is empty.")
        check("custom font: a missing file is refused",
              custom_fonts.validate(str(tmp / "gone.ttf"))
              == "The file could not be read.")

        fid, reason = custom_fonts.install(str(src["broken"]), store_fonts)
        check("custom font: a font Qt can't read is refused, no copy kept",
              fid is None and "could not read a font" in (reason or "")
              and not os.listdir(store_fonts), (fid, reason))
        fid, reason = custom_fonts.install(str(src["txt"]), store_fonts)
        check("custom font: a refused file is never copied",
              fid is None and reason and not os.listdir(store_fonts))

        fid, reason = custom_fonts.install(str(src["good"]), store_fonts)
        check("custom font: a good file installs under a custom id",
              reason is None and fid == "custom:Spectral-Regular.ttf",
              (fid, reason))
        check("custom font: ...copied beside the session",
              os.listdir(store_fonts) == ["Spectral-Regular.ttf"],
              os.listdir(store_fonts))
        check("custom font: ...offered under its family name",
              ui_theme.terminal_fonts().get(fid, ("",))[0] == "Spectral",
              ui_theme.CUSTOM_TERMINAL_FONTS)
        families = ui_theme.terminal_font_families(fid)
        check("custom font: ...and it draws",
              families == ["Spectral", "Consolas"]
              and QFontInfo(QFont(families)).family() == "Spectral",
              families)
        again, reason = custom_fonts.install(str(src["good"]), store_fonts)
        check("custom font: loading the same font again adds nothing",
              again == fid and reason is None
              and os.listdir(store_fonts) == ["Spectral-Regular.ttf"]
              and len(ui_theme.CUSTOM_TERMINAL_FONTS) == 1,
              (again, os.listdir(store_fonts)))
        # the Italic of the same family: kept, so Qt draws the real face,
        # but the picker still has one Spectral
        styles = custom_fonts.styles_dir(store_fonts)
        italic_src = tmp / "Spectral-Italic.ttf"
        shutil.copyfile(Path(ui_theme.__file__).parent / "assets" / "fonts"
                        / "Spectral-Italic.ttf", italic_src)
        italic, reason = custom_fonts.install(str(italic_src), store_fonts)
        check("custom font: another style of the family maps to its entry",
              italic == fid and reason is None
              and len(ui_theme.CUSTOM_TERMINAL_FONTS) == 1, (italic, reason))
        check("custom font: ...and keeps its file in the styles folder",
              sorted(os.listdir(store_fonts))
              == ["Spectral-Regular.ttf", "styles"]
              and os.listdir(styles) == ["Spectral-Italic.ttf"],
              os.listdir(store_fonts))
        custom_fonts.install(str(italic_src), store_fonts)
        check("custom font: loading that style again adds nothing",
              os.listdir(styles) == ["Spectral-Italic.ttf"],
              os.listdir(styles))
        shutil.copyfile(Path(ui_theme.__file__).parent / "assets" / "fonts"
                        / "IBMPlexMono-Regular.ttf", tmp / "Plex.ttf")
        plex, reason = custom_fonts.install(str(tmp / "Plex.ttf"), store_fonts)
        check("custom font: a built-in family maps to its built-in entry",
              plex == "plex" and reason is None
              and sorted(os.listdir(store_fonts))
              == ["Spectral-Regular.ttf", "styles"]
              and os.listdir(styles) == ["Spectral-Italic.ttf"],
              (plex, os.listdir(store_fonts)))

        # what a new process has: nothing offered, nothing registered
        ui_theme.CUSTOM_TERMINAL_FONTS.clear()
        from PySide6.QtGui import QFontDatabase
        italic_key = custom_fonts._key(os.path.join(styles,
                                                    "Spectral-Italic.ttf"))
        QFontDatabase.removeApplicationFont(
            custom_fonts._registered.pop(italic_key)[0])
        custom_fonts.load_dir(store_fonts)
        check("custom font: a launch offers the saved copies again",
              list(ui_theme.CUSTOM_TERMINAL_FONTS) == [fid]
              and ui_theme.saved_terminal_font({"terminal_font": fid}) == fid)
        check("custom font: ...and registers the style files unoffered",
              italic_key in custom_fonts._registered)
        custom_fonts.forget(fid, store_fonts)
        check("custom font: forget() drops the entry and the copy",
              not ui_theme.CUSTOM_TERMINAL_FONTS
              and not os.listdir(store_fonts)
              and ui_theme.saved_terminal_font({"terminal_font": fid})
              == "default")
    finally:
        for fid in list(ui_theme.CUSTOM_TERMINAL_FONTS):
            custom_fonts.forget(fid, store_fonts)
        _reset_terminal_font()
        shutil.rmtree(tmp, ignore_errors=True)


def test_custom_font_in_options():
    """The dropdown's Load a custom font item asks for a file and keeps the
    font in use showing. A bad file shows a warning and changes nothing; a
    good one joins the dropdown, becomes the terminal font and survives a
    close and reopen."""
    import os
    import shutil
    from PySide6.QtWidgets import QApplication, QMessageBox

    from app import custom_fonts, ui_theme
    from app.session_store import SessionStore
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-fontopt-"))
    store = SessionStore(path=tmp / "session.json")
    real_warning = QMessageBox.warning
    warned = []
    QMessageBox.warning = staticmethod(
        lambda _parent, title, text, *a, **k: warned.append((title, text)))
    win = again = None
    try:
        src = _font_fixtures(tmp)
        win = create_main_window(store)
        win._save_timer.stop()
        win._change_terminal_font("plex")
        sel = win.top_bar.terminal_font_select
        asked = []
        win.top_bar.customFontRequested.connect(lambda: asked.append(1))
        win.top_bar.customFontRequested.disconnect(
            win._on_custom_font_requested)   # no real file dialog
        sel.setCurrentIndex(sel.findData("load-custom-font"))
        check("custom font: the Load item asks for a file",
              asked == [1], asked)
        check("custom font: ...and the dropdown keeps the font in use",
              sel.currentData() == "plex" and ui_theme.TERMINAL_FONT == "plex",
              sel.currentData())
        # stepping the closed box past the last font, with a key or the
        # wheel, lands on the Load item without opening a file dialog
        from PySide6.QtCore import QPoint, QPointF, Qt
        from PySide6.QtGui import QWheelEvent
        from PySide6.QtTest import QTest
        QTest.keyClick(sel, Qt.Key.Key_End)
        sel.setCurrentIndex(sel.findData("load-custom-font") - 2)
        app.sendEvent(sel, QWheelEvent(
            QPointF(5, 5), QPointF(sel.mapToGlobal(QPoint(5, 5))), QPoint(),
            QPoint(0, -120), Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase,
            False))
        check("custom font: a key or the wheel on the Load item asks nothing",
              asked == [1] and sel.currentData() != "load-custom-font",
              (asked, sel.currentData()))
        win._change_terminal_font("plex")

        reason = win.load_custom_font(str(src["fake_ttf"]))
        check("custom font: a bad file shows the reason in a warning",
              warned == [("Font not loaded", reason)] and reason, warned)
        check("custom font: ...and changes nothing",
              ui_theme.TERMINAL_FONT == "plex"
              and sel.findData("custom:photo.ttf") < 0)

        check("custom font: a good file loads",
              win.load_custom_font(str(src["good"])) is None)
        fid = "custom:Spectral-Regular.ttf"
        ids = [sel.itemData(i) for i in range(sel.count())]
        check("custom font: ...joins the dropdown above the Load item",
              ids[-3:] == [fid, None, "load-custom-font"]
              and sel.itemText(ids.index(fid)) == "Spectral", ids)
        check("custom font: ...and becomes the terminal font",
              ui_theme.TERMINAL_FONT == fid and sel.currentData() == fid
              and win._save_timer.isActive())
        check("custom font: ...copied into the fonts folder by the session",
              os.listdir(tmp / "fonts") == ["Spectral-Regular.ttf"])
        win._save_session()
        win._save_timer.stop()
        win.close()
        win = None
        app.processEvents()

        ui_theme.CUSTOM_TERMINAL_FONTS.clear()   # what a new process has
        _reset_terminal_font()
        again = create_main_window(SessionStore(path=tmp / "session.json"))
        check("custom font: the pick survives a close and reopen",
              ui_theme.TERMINAL_FONT == fid
              and again.top_bar.terminal_font_select.currentData() == fid,
              ui_theme.TERMINAL_FONT)
        again._save_timer.stop()
    finally:
        QMessageBox.warning = real_warning
        for w in (win, again):
            if w is not None:
                w._save_timer.stop()
                w.close()
        app.processEvents()
        for fid in list(ui_theme.CUSTOM_TERMINAL_FONTS):
            custom_fonts.forget(fid, str(tmp / "fonts"))
        _reset_terminal_font()
        shutil.rmtree(tmp, ignore_errors=True)


def test_font_change_veil():
    """A font or letter spacing change covers each card on screen with the
    loader until the new size is in and the output has gone quiet, so the
    user never sees the frames in between. A card in a hidden workspace is
    left alone, a booting card keeps its boot caption, and a child that
    keeps printing is uncovered at FONT_VEIL_MAX_MS."""
    import shutil
    from PySide6.QtWidgets import QApplication

    from app.process_worker import AgentKind, build_spec
    from app.pty_worker import HAS_CONPTY
    from app.session_store import SessionStore
    from app.widgets.terminal_card import FONT_VEIL_MAX_MS, FONT_VEIL_QUIET_MS
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)
    if not HAS_CONPTY:
        skip("font veil", "no ConPTY, so no pty cards")
        return

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-fontveil-"))
    win = None
    try:
        win = create_main_window(SessionStore(path=tmp / "session.json"))
        win._save_timer.stop()
        mgr = win.manager
        here = mgr.workspaces[0]
        agent = mgr.add_terminal(here.id, build_spec(
            AgentKind.POWERSHELL, "Seen", cwd=SCRATCH_CWD, pty=True),
            autostart=False)
        away = mgr.create_workspace("Away", SCRATCH_CWD)
        hidden_agent = mgr.add_terminal(away.id, build_spec(
            AgentKind.POWERSHELL, "Unseen", cwd=SCRATCH_CWD, pty=True),
            autostart=False)
        mgr.set_active(here.id)
        win.resize(1200, 800)
        win.show()
        pump(200)
        card = win._pages[here.id].card_for(agent.id)
        hidden = win._pages[away.id].card_for(hidden_agent.id)
        card.boot.dismiss()
        hidden.boot.dismiss()

        win._change_terminal_font("plex")
        check("font veil: a font change covers the card on screen",
              card.font_veil_active() and card.boot.is_active()
              and card.boot._caption == "applying the new font…",
              card.boot._caption)
        check("font veil: ...but not one in a hidden workspace",
              not hidden.font_veil_active() and not hidden.boot.is_active()
              and hidden.terminal.font_families()[0] == "IBM Plex Mono")
        card._end_boot_veil()   # a prompt_ready during the redraw
        check("font veil: a boot's end does not lift a font veil",
              card.font_veil_active())
        pump(FONT_VEIL_QUIET_MS // 2)
        check("font veil: still up while the grid change is pending",
              card.font_veil_active())
        pump(FONT_VEIL_QUIET_MS + 700)   # debounce, quiet, the 260 ms fade
        check("font veil: lifts once the size is in and output is quiet",
              not card.font_veil_active() and not card.boot.is_active())

        win._change_letter_spacing(+1)
        check("font veil: letter spacing gets the same cover",
              card.font_veil_active() and card.boot.is_active())
        start = time.monotonic()
        while card.font_veil_active() \
                and time.monotonic() - start < FONT_VEIL_MAX_MS / 1000 + 2:
            card._on_pty_output("")   # a child that never goes quiet
            pump(50)
        took = time.monotonic() - start
        check("font veil: a child that keeps printing is uncovered at the cap",
              not card.font_veil_active()
              and FONT_VEIL_MAX_MS / 1000 - 0.2 <= took
              <= FONT_VEIL_MAX_MS / 1000 + 1, took)
        pump(400)

        # a second change inside the veil's 260 ms fade
        card.begin_font_veil()
        card._end_font_veil()
        check("font veil: (the veil is dissolving)",
              card.boot.is_active() and card.boot.is_leaving())
        card.begin_font_veil()
        check("font veil: a change during the fade puts the veil back up",
              card.font_veil_active() and not card.boot.is_leaving()
              and card.boot._caption == "applying the new font…")
        card._end_font_veil()
        card._begin_boot_veil()
        card._end_boot_veil()   # a boot veil that is dissolving
        card.begin_font_veil()
        check("font veil: ...and so does one during a boot veil's fade",
              card.font_veil_active() and not card.boot.is_leaving())
        card._end_font_veil()
        pump(400)

        card._begin_boot_veil()   # the agent is booting
        card.begin_font_veil()
        check("font veil: a booting card keeps its boot caption",
              not card.font_veil_active()
              and card.boot._caption != "applying the new font…",
              card.boot._caption)
        card._dismiss_boot_veil()
        card.begin_font_veil()
        card._begin_boot_veil()
        check("font veil: a boot that starts under it takes the veil over",
              not card.font_veil_active()
              and not card._font_cap_timer.isActive()
              and card.boot.is_active())
        card._dismiss_boot_veil()
    finally:
        if win is not None:
            win._save_timer.stop()
            win.close()
        app.processEvents()
        _reset_terminal_font()
        shutil.rmtree(tmp, ignore_errors=True)


def test_terminal_box_lines_meet():
    """A box-drawing line meets its neighbour at every cell edge, with
    letter spacing on and in a family with no box drawing of its own. With
    Consolas at 0 px the font still draws them, as before."""
    from PySide6.QtGui import QColor
    from PySide6.QtWidgets import QApplication

    from app import ui_theme
    from app.widgets.terminal_view import (_BOX_ARMS, CELL_PAD_X, CELL_PAD_Y,
                                           TerminalView)
    from main import setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)
    WHITE = "\x1b[38;2;255;255;255m"

    def view(families, spacing):
        tv = TerminalView(rows=4, cols=12)
        tv.set_font_families(families)
        tv.set_letter_spacing(spacing)
        tv.resize(int(12 * tv._cell_w) + 2 * CELL_PAD_X + 1,
                  int(4 * tv._cell_h) + 2 * CELL_PAD_Y + 1)
        tv.flush_resize()
        tv.feed(WHITE + "──────────\r\n╭────╮ ┌┬┐\r\n│    │ ├┼┤")
        return tv, tv.grab().toImage()

    def lit(img, x, y):
        return QColor(img.pixel(x, y)).red() > 128

    tv, _ = view(["Consolas"], 0)
    fonted = [ch for ch in _BOX_ARMS if not tv._draws_as_box(ch, False, False)]
    check("box: Consolas at 0 px keeps drawing box lines with the font",
          len(fonted) == len(_BOX_ARMS),
          [hex(ord(ch)) for ch in _BOX_ARMS if ch not in fonted])
    tv.deleteLater()
    for families, spacing in ((["Consolas"], 3),
                              (ui_theme.terminal_font_families("opendyslexic"),
                               0)):
        tv, img = view(families, spacing)
        label = f"{families[0]} at {spacing} px"
        check(f"box: {label} draws box lines as geometry",
              tv._draws_as_box("─", False, False))
        x0, y0, _, y1 = tv.cell_bounds(0, 0)
        x1 = tv.cell_bounds(9, 0)[2]
        rows = [y for y in range(y0, y1)
                if all(lit(img, x, y) for x in range(x0, x1))]
        check(f"box: {label}: a rule of 10 is one unbroken line",
              bool(rows), label)
        # the ╭ at row 1, col 0: its arc reaches the cell's right edge,
        # where the "─" beside it picks it up, and its bottom edge, where
        # the "│" below does
        bx0, by0, bx1, by1 = tv.cell_bounds(0, 1)
        mid = rows[0] - y0 + by0 if rows else by0
        check(f"box: {label}: a rounded corner meets the line beside it",
              lit(img, bx1 - 1, mid) and lit(img, bx1, mid))
        vx = [x for x in range(bx0, bx1) if lit(img, x, by1 - 1)]
        check(f"box: {label}: ...and the one below it",
              bool(vx) and all(lit(img, x, by1) for x in vx), vx)
        tx0, _, tx1, ty1 = tv.cell_bounds(8, 1)   # the ┬ above the ┼
        cols = [x for x in range(tx0, tx1) if lit(img, x, ty1 - 1)]
        check(f"box: {label}: a tee meets the cross below it",
              bool(cols) and all(lit(img, x, ty1) for x in cols), cols)
        tv.deleteLater()


def test_terminal_styled_redraws():
    """The find overlay and the focused cursor redraw a cell in its own
    style: a bold match stays bold under the yellow box, and the cursor over
    a bold letter inverts a bold letter. The reply stamp carries the letter
    spacing, so it ends in the cell it counted on."""
    from PySide6.QtGui import QColor
    from PySide6.QtWidgets import QApplication

    from app.ui_theme import Palette
    from app.widgets.terminal_view import CELL_PAD_X, CELL_PAD_Y, TerminalView

    QApplication.instance() or QApplication([])

    def view(text, cols=30, spacing=0):
        tv = TerminalView(rows=3, cols=cols)
        tv.set_letter_spacing(spacing)
        tv.resize(int(cols * tv._cell_w) + 2 * CELL_PAD_X + 1,
                  int(3 * tv._cell_h) + 2 * CELL_PAD_Y + 1)
        tv.flush_resize()
        tv.feed(text)
        return tv

    def count(img, tv, c0, c1, row, test):
        x0, y0, _, y1 = tv.cell_bounds(c0, row)
        x1 = tv.cell_bounds(c1, row)[2]
        return sum(1 for x in range(x0, x1) for y in range(y0, y1)
                   if test(QColor(img.pixel(x, y))))

    def dark(c):
        return c.red() + c.green() + c.blue() < 200

    # find: the box covers the main pass's text, then the overlay redraws it
    inks = {}
    for name, text in (("bold", "\x1b[1mhello\x1b[0m world"),
                       ("regular", "hello world")):
        tv = view(text)
        tv.set_find_query("hello")
        inks[name] = count(tv.grab().toImage(), tv, 0, 4, 0, dark)
        tv.deleteLater()
    check("styled: a bold find match is redrawn bold",
          inks["bold"] > inks["regular"] > 0, inks)

    # cursor: the regular " x" run is painted last, so a cursor that kept
    # the painter's font would draw the bold W regular. The letter is
    # inverted, dark on the cursor's orange.
    bg = QColor(Palette.BG_CONSOLE)
    inks = {}
    for name, text in (("bold", "\x1b[1mW\x1b[0m x\x1b[1;1H"),
                       ("regular", "W x\x1b[1;1H")):
        tv = view(text)
        tv.hasFocus = lambda: True
        inks[name] = count(tv.grab().toImage(), tv, 0, 0, 0, dark)
        tv.deleteLater()
    check("styled: the focused cursor inverts a bold letter in bold",
          inks["bold"] > inks["regular"] > 0, inks)

    # reply stamp: right-aligned, one blank column after it, placed by
    # counting len(text) columns
    stamp = "Oct 23, 14:05"
    tv = view("\x1b[1mdone\x1b[0m", cols=40, spacing=3)
    tv.set_reply_marks([(0, stamp)])
    img = tv.grab().toImage()
    _, y0, _, y1 = tv.cell_bounds(0, 0)
    right = max((x for x in range(tv.cell_bounds(20, 0)[0],
                                  tv.cell_bounds(39, 0)[2])
                 for y in range(y0, y1)
                 if QColor(img.pixel(x, y)) != bg), default=-1)
    last = tv.cell_bounds(40 - 2, 0)
    check("styled: with spacing on, the reply stamp ends in its last cell",
          last[0] <= right <= last[2] + 1, (right, last))
    tv.deleteLater()


# Painted alignment has to run on the real Windows platform: synthetic bold
# advances more there than offscreen reports for some families, and only
# painted pixels show where a run really ends. A child process, because the
# suite's Qt is offscreen for the whole run. It measures fonts and paints
# into a QImage; it never shows a window and starts no AI CLI.
_ALIGN_PROBE = r'''
import json, os, sys
root = sys.argv[1]
sys.path.insert(0, root)
from PySide6.QtGui import QColor, QFontDatabase, QFontInfo, QImage
from PySide6.QtWidgets import QApplication
app = QApplication(sys.argv[:1])
fonts = os.path.join(root, "app", "assets", "fonts")
for name in os.listdir(fonts):
    if name.lower().endswith((".ttf", ".otf")):
        QFontDatabase.addApplicationFont(os.path.join(fonts, name))
from app import ui_theme
from app.widgets.terminal_view import CELL_PAD_X, CELL_PAD_Y, TerminalView
STYLES = {"regular": "", "bold": "1", "italic": "3", "bold italic": "1;3",
          "underline": "4"}
WHITE = "38;2;255;255;255"


def render(seq, size):
    tv = TerminalView(rows=2, cols=44, font_px=size)
    tv.resize(int(44 * tv._cell_w) + 2 * CELL_PAD_X + 1,
              int(2 * tv._cell_h) + 2 * CELL_PAD_Y + 1)
    tv.flush_resize()
    tv.feed("[?25l" + seq)   # no cursor box after the run
    img = QImage(tv.size(), QImage.Format.Format_RGB32)
    img.setDevicePixelRatio(1)
    tv.render(img)
    _, y0, _, y1 = tv.cell_bounds(0, 0)
    right = -1
    for x in range(img.width() - 1, -1, -1):
        if any(min(QColor(img.pixel(x, y)).getRgb()[:3]) > 128
               for y in range(y0, y1)):
            right = x
            break
    return tv, right


out = []
cases = [(fid, ui_theme.DEFAULT_THEME_ID) for fid in ui_theme.TERMINAL_FONTS
         if fid != "theme"] + [("theme", "adeptus-mechanicus")]
for fid, theme in cases:
    ui_theme.apply_theme(theme)
    ui_theme.TERMINAL_FONT = fid
    for size in (13, 17):
        for px in (0, 3):
            ui_theme.TERMINAL_LETTER_PX = px
            for style, sgr in STYLES.items():
                pre = "\x1b[" + WHITE + (";" + sgr if sgr else "") + "m"
                tv, run = render(pre + "M" * 40, size)
                _, lone = render("\x1b[1;40H" + pre + "M", size)
                out.append({"font": fid,
                            "family": QFontInfo(tv._font).family(),
                            "size": size, "px": px, "style": style,
                            "run": run, "lone": lone,
                            "cell": list(tv.cell_bounds(39, 0)),
                            "cw": tv._cell_w})
print(json.dumps(out))
'''


def test_terminal_font_alignment_windows():
    """For every font in the table (Share Tech Mono through Theme font on
    Adeptus Mechanicus), every style, 13 and 17 px, and letter spacing 0
    and 3: a 40-char run of "M" painted on the real Windows platform puts
    its last glyph exactly where a lone "M" in cell 40 goes, and its ink
    ends in cell 40 (an italic may lean a pixel or two past it). Without
    _run_font's correction, Share Tech Mono's synthetic bold ran 5 cells
    long at 13 px."""
    import json
    import os
    import subprocess
    import sys

    from app import ui_theme
    from .harness import ROOT

    env = dict(os.environ, QT_QPA_PLATFORM="windows")
    try:
        r = subprocess.run([sys.executable, "-c", _ALIGN_PROBE, str(ROOT)],
                           capture_output=True, text=True, env=env,
                           timeout=180, cwd=SCRATCH_CWD)
    except subprocess.TimeoutExpired:
        check("align: the Windows-platform probe finished", False, "timeout")
        return
    if r.returncode != 0:
        err = (r.stderr or "").lower()
        if "platform plugin" in err or "could not connect" in err:
            skip("align: painted alignment on the Windows platform",
                 "the windows platform plugin could not start here")
            return
        check("align: the Windows-platform probe ran", False,
              (r.stderr or "")[-800:])
        return
    rows = json.loads(r.stdout.strip().splitlines()[-1])
    check("align: the probe covered every font, size, spacing and style",
          len(rows) == len(ui_theme.TERMINAL_FONTS) * 2 * 2 * 5, len(rows))
    for fid in ui_theme.TERMINAL_FONTS:
        mine = [row for row in rows if row["font"] == fid]
        family = mine[0]["family"] if mine else "?"
        off = [row for row in mine if abs(row["run"] - row["lone"]) > 1]
        check(f"align: {fid} ({family}): glyph 40 of a run lands where a "
              "lone one in cell 40 does, every size, spacing and style",
              mine and not off, off)
        out = [row for row in mine if not (
            row["cell"][0] <= row["run"] < row["cell"][2] + row["cw"] / 2)]
        check(f"align: {fid} ({family}): a 40-char run's ink ends in cell 40",
              mine and not out, out)


_SWORDS = "\N{CROSSED SWORDS}\N{VARIATION SELECTOR-16}"
_SHIELD = "\N{SHIELD}\N{VARIATION SELECTOR-16}"


def test_grapheme_clusters_match_conhost():
    """A card measures a grapheme cluster the way ConPTY's own console does.
    pyte measured each code point alone and stopped drawing a text run at a
    VS16 or ZWJ, so crossed swords + VS16 took one cell instead of two and
    swallowed whatever followed it in the run (app/grapheme_cells.py). Every
    expected cursor here was measured in OpenConsole 1.24 (pywinpty 3.0.5)
    with GetConsoleScreenBufferInfo after the same writes, 40 columns wide;
    the old draw got 36 of 43 such cases wrong."""
    import pyte
    from app.widgets.terminal_view import _new_history_screen

    zwj = "\N{ZERO WIDTH JOINER}"
    vs16 = "\N{VARIATION SELECTOR-16}"
    dragon = "\N{DRAGON}"
    family = zwj.join(["\N{MAN}", "\N{WOMAN}", "\N{GIRL}"])
    flag = ("\N{REGIONAL INDICATOR SYMBOL LETTER U}"
            "\N{REGIONAL INDICATOR SYMBOL LETTER S}")
    cases = [
        ("crossed swords + VS16 is two cells", ["x" + _SWORDS + "y"], (0, 4)),
        ("shield + VS16 is two cells", ["x" + _SHIELD + "y"], (0, 4)),
        ("a wide emoji stays two cells", ["x" + dragon + "y"], (0, 4)),
        ("a ZWJ family is one two-cell cluster", ["x" + family + "y"], (0, 4)),
        ("a keycap is two cells",
         ["x1" + vs16 + "\N{COMBINING ENCLOSING KEYCAP}y"], (0, 4)),
        ("a flag is two cells", ["x" + flag + "y"], (0, 4)),
        ("crossed swords alone stays one cell",
         ["x\N{CROSSED SWORDS}y"], (0, 3)),
        ("VS15 does not narrow a wide emoji",
         ["x\N{WATCH}\N{VARIATION SELECTOR-15}y"], (0, 4)),
        ("VS16 widens any base, even a letter", ["xq" + vs16 + "y"], (0, 4)),
        ("a Devanagari syllable is two cells",
         ["x\N{DEVANAGARI LETTER KA}\N{DEVANAGARI VOWEL SIGN I}y"], (0, 4)),
        ("Hangul jamo join into one two-cell syllable",
         ["x\N{HANGUL CHOSEONG KIYEOK}\N{HANGUL JUNGSEONG A}y"], (0, 4)),
        ("a combining accent joins its letter",
         ["xe\N{COMBINING ACUTE ACCENT}y"], (0, 3)),
        ("a skin tone joins its emoji",
         ["x\N{THUMBS UP SIGN}\N{EMOJI MODIFIER FITZPATRICK TYPE-1-2}y"],
         (0, 4)),
        ("a lone regional indicator is one cell",
         ["x\N{REGIONAL INDICATOR SYMBOL LETTER U}y"], (0, 3)),
        ("a third regional indicator starts a new cluster",
         ["x" + flag + "\N{REGIONAL INDICATOR SYMBOL LETTER G}y"], (0, 5)),
        ("a zero-width space joins the cell before it",
         ["x\N{ZERO WIDTH SPACE}y"], (0, 2)),
        ("a lone ZWJ joins the cell before it", ["x" + zwj + "y"], (0, 2)),
        ("VS16 after a cursor move joins the cell before the cursor",
         ["x\N{CROSSED SWORDS}\x1b[1C\x1b[1D" + vs16 + "y"], (0, 4)),
        ("VS16 at column 0 takes two cells of its own", [vs16 + "y"], (0, 3)),
        ("a combining mark at column 0 takes a cell of its own",
         ["\N{COMBINING ACUTE ACCENT}y"], (0, 2)),
        ("a ZWJ sequence split across writes still joins",
         ["x\N{MAN}" + zwj, "\N{WOMAN}y"], (0, 4)),
        ("a wide emoji in the last column wraps whole",
         ["a" * 39 + dragon + "y"], (1, 3)),
        ("VS16 growing a cluster in the last column wraps it whole",
         ["a" * 39 + _SWORDS + "y"], (1, 3)),
        ("a two-cell cluster that fills the row leaves a pending wrap",
         ["a" * 38 + _SWORDS + "y"], (1, 1)),
        ("a control char inside a run is skipped, not the run's end",
         ["ab\x01cd"], (0, 4)),
    ]
    for name, writes, want in cases:
        screen = _new_history_screen(40, 6)
        stream = pyte.Stream(screen)
        for part in writes:
            stream.feed(part)
        got = (screen.cursor.y, screen.cursor.x)
        check(f"clusters: {name}", got == want, got)

    screen = _new_history_screen(40, 6)
    pyte.Stream(screen).feed("x" + _SWORDS + "y")
    row = [screen.buffer[0][c].data for c in range(4)]
    check("clusters: the emoji keeps its VS16 in its first cell, the second "
          "cell is the empty half of a wide character",
          row == ["x", _SWORDS, "", "y"], ascii(row))

    screen = _new_history_screen(40, 6)
    pyte.Stream(screen).feed("z" * 40 + "\r" + "a" * 39 + dragon + "y")
    check("clusters: a wide emoji that wraps blanks the last cell it left",
          screen.buffer[0][39].data == " "
          and screen.buffer[1][0].data == dragon,
          ascii((screen.buffer[0][39].data, screen.buffer[1][0].data)))

    screen = _new_history_screen(40, 6)
    pyte.Stream(screen).feed("a" * 39 + _SWORDS + "y")
    moved = [screen.buffer[1][c].data for c in range(3)]
    check("clusters: crossed swords that grow in the last column move to "
          "the next row whole",
          screen.buffer[0][39].data == " " and moved == [_SWORDS, "", "y"],
          ascii(moved))

    # a clone pulled without `pip install` has pyte's older wcwidth and no
    # grapheme API: the card must still open and draw, with pyte's own draw
    from app import grapheme_cells
    saved = grapheme_cells.AVAILABLE
    grapheme_cells.AVAILABLE = False
    try:
        screen = _new_history_screen(40, 6)
        pyte.Stream(screen).feed("ab\N{DRAGON}c")
        fallback = (screen.cursor.y, screen.cursor.x)
    finally:
        grapheme_cells.AVAILABLE = saved
    check("clusters: without wcwidth's grapheme API a card draws with pyte's "
          "own draw instead of failing", fallback == (0, 5), fallback)


def test_emoji_repaint_keeps_rows_in_place():
    """Regression: after Claude's agent view (the left arrow) ConPTY repaints
    the screen from its own buffer and writes an emoji with VS16 as plain
    text, with the rest of the row in the same run. pyte dropped everything
    after the VS16, so a diff row ended at the emoji, and a row that reached
    the edge left the next one to start mid-row: a card drew every row after
    a crossed-swords line shifted right, and Claude's next redraws stacked
    copies of the status line. The rows are from a real capture (claude
    2.1.322 at 30x120), trimmed to ConPTY's repaint of a diff."""
    from PySide6.QtWidgets import QApplication
    from app.widgets.terminal_view import TerminalView
    QApplication.instance() or QApplication([])

    green = "     \x1b[38;2;80;200;80m\x1b[48;2;2;40;0m"
    ink = "\x1b[38;2;248;248;242m"
    data = (
        green + "  5 +" + ink + "## [0.34.0] New map: Silver Steel "
        + _SWORDS + "\x1b[67X\x1b[m\x1b[67C       \r\n"
        + green + "  8 +" + ink + '- **New map "Silver Steel ' + _SWORDS
        + '"** with plots and region quotes, hand-laid out.'
        "\x1b[27X\x1b[m\x1b[27C       \r\n"
        + green + "  9 +" + ink + "- The Crew " + _SHIELD
        + "', src: IMG, seed: 80218 and a closing quote after the shield."
        "\x1b[28X\x1b[m\x1b[28C       \r\n")
    tv = TerminalView(rows=6, cols=120)
    tv.feed(data)
    scr = tv.screen
    rows = ["".join(scr.buffer[r][c].data for c in range(scr.columns))
            for r in range(3)]
    check("emoji repaint: the text after crossed swords survives",
          rows[1].rstrip().endswith(
              '"Silver Steel ' + _SWORDS
              + '"** with plots and region quotes, hand-laid out.'),
          ascii(rows[1].rstrip()))
    check("emoji repaint: the quote after the shield survives",
          ("The Crew " + _SHIELD + "', src: IMG") in rows[2],
          ascii(rows[2].rstrip()))
    check("emoji repaint: each diff row's background ends where ConPTY "
          "erased to",
          [scr.buffer[r][112].bg != "default" for r in range(3)]
          == [True] * 3
          and [scr.buffer[r][113].bg for r in range(3)] == ["default"] * 3,
          [(scr.buffer[r][112].bg, scr.buffer[r][113].bg) for r in range(3)])
    check("emoji repaint: the cursor ends at the start of the next row",
          (scr.cursor.y, scr.cursor.x) == (3, 0),
          (scr.cursor.y, scr.cursor.x))

    # the shape that shifted the rows: a full-width row holding the emoji
    # and its padding in one run, with the next row following on through
    # the wrap
    tv = TerminalView(rows=4, cols=20)
    tv.feed("ab" + _SWORDS + " " * 16 + "next")
    line = "".join(tv.screen.buffer[1][c].data for c in range(20))
    check("emoji repaint: a row the emoji fills wraps the next one to "
          "column 0", line.startswith("next"), ascii(line))

    # pyte's display asserted one code point per cell and screen_text gave
    # up on a flag or a ZWJ emoji, which now sit in one cell each
    family = "\N{ZERO WIDTH JOINER}".join(["\N{MAN}", "\N{WOMAN}"])
    flag = ("\N{REGIONAL INDICATOR SYMBOL LETTER U}"
            "\N{REGIONAL INDICATOR SYMBOL LETTER S}")
    tv = TerminalView(rows=4, cols=20)
    tv.feed("a" + family + "b" + flag + "c")
    check("emoji repaint: screen_text reads a row holding a flag and a ZWJ "
          "emoji", tv.screen_text().startswith("a" + family + "b" + flag + "c"),
          ascii(tv.screen_text()[:12]))
