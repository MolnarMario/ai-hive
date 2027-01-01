r"""How long terminal cards hold up the window, in the cases a user feels.

    .venv\Scripts\python.exe tools\bench_terminal_load.py
    .venv\Scripts\python.exe tools\bench_terminal_load.py C:\path\to\other\checkout

With a path it measures that checkout's app/ instead, so one script gives
the before and the after. Three cases, all offscreen:

- output in a large card (279x64) on a quiet PC;
- the same while one other thread of this process is busy. A painter call
  lets go of Python's lock and waits to get it back, so many small calls
  cost far more here than a quiet bench shows
  (tools/bench_terminal_paint.py is the quiet one);
- twelve cards with full scrollback: their memory, and how long one full
  garbage collection holds the window.

Judge a change by the milliseconds it saves, not the ratio: under about
16 ms a paint is one frame and nobody sees it. The real app's numbers are
the PERF lines in session.log (tools/perf_summary.py).
"""

import ctypes
import gc
import json
import os
import statistics
import sys
import threading
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(sys.argv[1] if len(sys.argv) > 1
            else Path(__file__).resolve().parents[1]).resolve()
sys.path.insert(0, str(ROOT))

from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QApplication

from app.widgets.terminal_view import CELL_PAD_X, CELL_PAD_Y, TerminalView

PAINTS = 40
CARDS = 12


def line(i: int, words: int) -> str:
    """A row like Claude's: a few colors, two file paths and some prose."""
    return (f"\x1b[38;5;{i % 200 + 20}m\u25cf\x1b[0m \x1b[1mUpdate\x1b[0m("
            f"\x1b[36mapp/widgets/file_{i}.py:{i}\x1b[0m) \x1b[2mand {i * 7} "
            f"more\x1b[0m see docs/agents/x{i}.md "
            + "plain prose text " * words)


def paints(view, target) -> None:
    for name, step in (
            ("one row changes", lambda k: f"\x1b[{view.screen.lines};1H"
                                          f"working {k:04}"),
            ("a line scrolls in", lambda k: "\r\n" + line(k, 11)),
            ("every row changes", lambda k: "\x1b[H" + "\r\n".join(
                line(i + 7 * k, 10) for i in range(view.screen.lines)))):
        times = []
        for k in range(PAINTS):
            view.feed(step(k))
            t0 = time.perf_counter()
            view.render(target)
            times.append((time.perf_counter() - t0) * 1000)
            time.sleep(0.002)       # the event loop's turn
        times.sort()
        print(f"    {name:18} median {statistics.median(times):6.1f} ms   "
              f"slowest tenth {times[int(PAINTS * 0.9)]:6.1f} ms")


def busy_thread(stop: threading.Event) -> None:
    doc = json.dumps([{"a": list(range(50)), "b": "x" * 200}] * 20)
    while not stop.is_set():
        json.loads(doc)
        sum(i for i in range(200))


def private_mb() -> float:
    if os.name != "nt":
        return 0.0
    from ctypes import wintypes

    class Counters(ctypes.Structure):
        _fields_ = ([("cb", wintypes.DWORD), ("faults", wintypes.DWORD)]
                    + [(f"n{i}", ctypes.c_size_t) for i in range(9)])
    k32 = ctypes.WinDLL("kernel32")
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    k32.K32GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
    c = Counters()
    c.cb = ctypes.sizeof(c)
    k32.K32GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(c), c.cb)
    return c.n8 / 2 ** 20


def main() -> None:
    app = QApplication([])
    print(f"app: {ROOT}")
    view = TerminalView(cols=279, rows=64)
    view.resize(round(view._cell_w * 279) + 2 * CELL_PAD_X,
                round(view._cell_h * 64) + 2 * CELL_PAD_Y)
    target = QPixmap(view.size())
    view.feed("\r\n".join(line(i, 11) for i in range(200)))
    view.render(target)
    print("Painting a 279x64 card, quiet:")
    paints(view, target)
    print("Painting it with one other thread busy:")
    stop = threading.Event()
    other = threading.Thread(target=busy_thread, args=(stop,), daemon=True)
    other.start()
    paints(view, target)
    stop.set()
    other.join()

    gc.collect()
    before = private_mb()
    cards = []
    t0 = time.perf_counter()
    for n in range(CARDS):
        card = TerminalView(cols=140, rows=50)
        card.feed("\r\n".join(line(i + n, 4) for i in range(2100)))
        cards.append(card)
    fill = time.perf_counter() - t0
    gc.collect()
    times = []
    for _ in range(5):
        t0 = time.perf_counter()
        gc.collect()
        times.append((time.perf_counter() - t0) * 1000)
    print(f"{CARDS} cards with full scrollback:")
    print(f"    memory {private_mb() - before:.0f} MB, read in {fill:.1f} s, "
          f"{len(gc.get_objects()):,} objects to collect through")
    print(f"    one full collection {statistics.median(times):.0f} ms")
    del app


if __name__ == "__main__":
    main()
