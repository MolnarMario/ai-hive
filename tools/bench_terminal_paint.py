r"""Time offscreen TerminalView repaints with a fixed screen or a changing row.

Run with .venv\Scripts\python.exe tools\bench_terminal_paint.py
"""

import os
import statistics
import sys
import time
from pathlib import Path

os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QApplication

from app.widgets.terminal_view import CELL_PAD_X, CELL_PAD_Y, TerminalView


def bench(cols, rows):
    view = TerminalView(cols=cols, rows=rows, codex_wraps=True)
    view.resize(round(view._cell_w * cols) + 2 * CELL_PAD_X,
                round(view._cell_h * rows) + 2 * CELL_PAD_Y)
    target = QPixmap(view.size())
    body = "Rendering the terminal while a command runs and new output arrives. "
    view.feed("\r\n".join(
        f"\x1b[32m{i:03}\x1b[0m  " + (body * 3)[:cols - 9]
        for i in range(rows)))
    for mode in ("unchanged", "one row", "all rows"):
        times = []
        for i in range(55):
            if mode == "one row":
                view.feed(f"\rProgress {i:03}")
            elif mode == "all rows":
                view.feed("".join(f"\x1b[{r+1};1H{i:03}" for r in range(rows)))
            start = time.perf_counter()
            view.render(target)
            times.append((time.perf_counter() - start) * 1000)
        print(f"{cols}x{rows}  {mode:10}  {statistics.median(times[5:]):.3f} ms")


if __name__ == "__main__":
    app = QApplication([])
    bench(75, 34)
    bench(155, 43)
