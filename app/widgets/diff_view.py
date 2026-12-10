"""The lane chip's View changes window: what a laned agent's work changed.

Shows `lanes.lane_diff`: the lane's commits over its base (the same
`<base>...HEAD` range `aihive-review --base` reviews, so the user reads what
was reviewed and what would ship), then anything not committed yet. Files on
the left with their added and removed line counts, a click scrolls the diff
on the right to that file. Read-only on purpose: it is for looking, the
agent and the integrator do the changing.

MainWindow opens it at once in its loading state and fills it when the
LaneOps job that reads the diff comes back (`set_diff` / `set_error`). One
window per agent, reused: opening it again reads the lane again.
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import (QColor, QFont, QGuiApplication, QSyntaxHighlighter,
                           QTextCharFormat)
from PySide6.QtWidgets import (QHBoxLayout, QLabel, QListWidget,
                               QListWidgetItem, QPlainTextEdit, QPushButton,
                               QSplitter, QVBoxLayout, QWidget)

from .. import ui_theme
from ..ui_theme import Palette

SECTION_MARK = "==== "
_HEADER, _HUNK = 1, 0
AnchorRole = Qt.ItemDataRole.UserRole + 1


class DiffHighlighter(QSyntaxHighlighter):
    """Unified diff colours. A file's header runs from its "diff --git"
    line to its first "@@", so a removed line that reads "--- x" inside a
    hunk is still red, never a header."""

    def highlightBlock(self, text: str) -> None:
        prev = self.previousBlockState()
        if text.startswith(SECTION_MARK):
            self.setCurrentBlockState(_HUNK)
            self.setFormat(0, len(text), self._fmt(Palette.ACCENT_GOLD, True))
        elif text.startswith("diff --git ") or (
                prev == _HEADER and not text.startswith("@@")):
            self.setCurrentBlockState(_HEADER)
            self.setFormat(0, len(text), self._fmt(
                Palette.TEXT, text.startswith("diff --git ")))
        elif text.startswith("@@"):
            self.setCurrentBlockState(_HUNK)
            self.setFormat(0, len(text), self._fmt(Palette.TEXT_FAINT))
        else:
            self.setCurrentBlockState(_HUNK)
            if text.startswith("+"):
                self.setFormat(0, len(text), self._fmt(Palette.GREEN))
            elif text.startswith("-"):
                self.setFormat(0, len(text), self._fmt(Palette.RED))

    @staticmethod
    def _fmt(color: str, bold: bool = False) -> QTextCharFormat:
        fmt = QTextCharFormat()
        fmt.setForeground(QColor(color))
        if bold:
            fmt.setFontWeight(QFont.Weight.Bold)
        return fmt


def _counts(f) -> str:
    if f.added is None:
        return "binary"
    return f"+{f.added} -{f.removed}"


def _qt_len(text: str) -> int:
    """`text`'s length the way QTextDocument counts positions: UTF-16 code
    units, so an emoji counts two."""
    return len(text.encode("utf-16-le")) // 2


def _anchors(text: str, offset: int) -> list:
    """Where each file's "diff --git" line starts, in order, as document
    positions (`offset` is the document position of `text`'s start)."""
    out, done, qpos = [], 0, offset
    at = text.find("diff --git ")
    while at >= 0:
        qpos += _qt_len(text[done:at])
        done = at
        if at == 0 or text[at - 1] == "\n":
            out.append(qpos)
        at = text.find("diff --git ", at + 1)
    return out


class DiffWindow(QWidget):
    """`open_folder`: callable() that opens the lane folder."""

    def __init__(self, agent_name: str, parent=None, open_folder=None):
        super().__init__(parent, Qt.WindowType.Window)
        self.setObjectName("DiffWindow")
        self.setWindowTitle(f"Changes: {agent_name}")
        self.resize(1100, 700)
        self._text = ""
        lay = QVBoxLayout(self)
        self.summary = QLabel(self)
        self.summary.setWordWrap(True)
        self.summary.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(self.summary)

        split = QSplitter(Qt.Orientation.Horizontal, self)
        self.files = QListWidget(split)
        self.files.setObjectName("DiffFiles")
        self.files.currentItemChanged.connect(self._jump)
        self.view = QPlainTextEdit(split)
        self.view.setObjectName("DiffText")
        self.view.setReadOnly(True)
        self.view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        font = QFont(ui_theme.terminal_font_families()[0])
        font.setStyleHint(QFont.StyleHint.Monospace)
        font.setPixelSize(ui_theme.CONSOLE_FONT_PX)
        self.view.setFont(font)
        self._highlighter = DiffHighlighter(self.view.document())
        split.addWidget(self.files)
        split.addWidget(self.view)
        split.setStretchFactor(1, 1)
        split.setSizes([300, 800])
        lay.addWidget(split, 1)

        row = QHBoxLayout()
        self.copy_btn = QPushButton("Copy diff", self)
        self.copy_btn.clicked.connect(
            lambda: QGuiApplication.clipboard().setText(self._text))
        row.addWidget(self.copy_btn)
        if open_folder is not None:
            folder = QPushButton("Open lane folder", self)
            folder.clicked.connect(lambda: open_folder())
            row.addWidget(folder)
        row.addStretch(1)
        close = QPushButton("Close", self)
        close.clicked.connect(self.close)
        row.addWidget(close)
        lay.addLayout(row)
        self.set_loading()

    # ------------------------------------------------------------ states ---

    def set_loading(self) -> None:
        self._show("Reading the lane's changes...", [], "")

    def set_error(self, message: str) -> None:
        self._show(f"Could not read the lane's changes: {message}", [], "")

    def set_diff(self, diff) -> None:
        """Show a `lanes.LaneDiff`."""
        base = diff.base_ref or "the base branch"
        parts, rows, text = [], [], ""
        if diff.base_missing:
            parts.append(f"The base branch ({diff.base or 'unknown'}) "
                         f"could not be found, so the lane's commits are "
                         f"not shown")
        elif diff.empty:
            self._show(f"Nothing changed yet: no commits over {base} and "
                       f"no uncommitted files.", [], "")
            return
        if diff.committed:
            add, rem = _totals(diff.committed)
            parts.append(f"{_files(len(diff.committed))} committed since "
                         f"{base} (+{add} -{rem}), at {diff.head[:7]}")
            heads = _anchors(diff.committed_text, 0)
            rows.append(("head", "Committed", None))
            rows += [("file", f, heads[i] if i < len(heads) else None)
                     for i, f in enumerate(diff.committed)]
            text = diff.committed_text
        if diff.uncommitted:
            add, rem = _totals(diff.uncommitted)
            parts.append(f"{_files(len(diff.uncommitted))} changed but not "
                         f"committed (+{add} -{rem})")
            if text:
                text += "\n"
            text += SECTION_MARK + "Not committed yet\n"
            heads = _anchors(diff.uncommitted_text, _qt_len(text))
            rows.append(("head", "Not committed yet", None))
            rows += [("file", f, heads[i] if i < len(heads) else None)
                     for i, f in enumerate(diff.uncommitted)]
            text += diff.uncommitted_text
        if diff.untracked:
            parts.append(f"{_files(len(diff.untracked))} new and not added "
                         f"to git (listed, not shown)")
            rows.append(("head", "New, not added to git", None))
            rows += [("name", p, None) for p in diff.untracked]
        summary = ". ".join(parts) + "."
        if diff.truncated:
            summary += (" The diff is too large to show in full: the files "
                        "in grey are listed but not shown.")
        self._show(summary, rows, text)

    def _show(self, summary: str, rows: list, text: str) -> None:
        """`rows`: (kind, what, anchor), kind "head" (a section title),
        "file" (a DiffFile, anchor its offset in `text` or None when the
        cut-off left it out) or "name" (an untracked path)."""
        self.summary.setText(summary)
        self._text = text
        self.copy_btn.setEnabled(bool(text))
        self.files.blockSignals(True)
        self.files.clear()
        for kind, what, anchor in rows:
            if kind == "head":
                item = QListWidgetItem(what)
                font = item.font()
                font.setBold(True)
                item.setFont(font)
                item.setFlags(Qt.ItemFlag.NoItemFlags)
                item.setForeground(QColor(Palette.ACCENT_GOLD))
            elif kind == "name":
                item = QListWidgetItem(what)
                item.setForeground(QColor(Palette.TEXT_DIM))
            else:
                label = what.path
                if what.old_path:
                    label = f"{what.old_path} -> {what.path}"
                item = QListWidgetItem(f"{label}   {_counts(what)}")
                item.setToolTip(label)
                if anchor is None:
                    item.setForeground(QColor(Palette.TEXT_FAINT))
                else:
                    item.setData(AnchorRole, anchor)
            self.files.addItem(item)
        self.files.blockSignals(False)
        self.view.setPlainText(text)

    def _jump(self, item, _prev=None) -> None:
        anchor = item.data(AnchorRole) if item is not None else None
        if anchor is None:
            return
        block = self.view.document().findBlock(int(anchor))
        cur = self.view.textCursor()
        cur.setPosition(block.position())
        self.view.setTextCursor(cur)
        # no wrapping, so the scrollbar counts blocks: the file's header at
        # the top, not wherever ensureCursorVisible would leave it
        self.view.verticalScrollBar().setValue(block.blockNumber())


def _totals(files) -> tuple:
    return (sum(f.added or 0 for f in files),
            sum(f.removed or 0 for f in files))


def _files(n: int) -> str:
    return f"{n} file{'' if n == 1 else 's'}"
