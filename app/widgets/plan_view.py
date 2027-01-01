"""A plan as a page to read: formatted, in the app's own colors.

    MarkdownView        any Markdown text, styled
    plan_markdown(plan) a parsed plan as the page a person reads
    PlanReader          that page, with a switch to what changed

A plan file is written for a parser: settings first, then profiles, then
fields. plan_markdown puts it in the order a person asks: what do I get, in
which steps, who does it, what was decided. Every word of the plan is on it
but the settings, which the page's first line says in words.

THE TEXT IS SOMEBODY'S FILE. HTML in it stays text, nothing it names is
loaded (an image could point at a server), and a link opens only when it goes
to the web, in the browser.
"""

from __future__ import annotations

import difflib

from PySide6.QtCore import QUrl
from PySide6.QtGui import (QColor, QDesktopServices, QFont, QSyntaxHighlighter,
                           QTextBlockFormat, QTextCharFormat, QTextCursor,
                           QTextDocument, QTextFormat, QTextFrameFormat,
                           QTextLength)
from PySide6.QtWidgets import (QCheckBox, QPlainTextEdit, QStackedWidget,
                               QTextBrowser, QVBoxLayout, QWidget)

from ..ui_theme import Palette
from .plan_board import _count, profile_label, task_title

READ_PX = 900           # lines longer than this are hard to follow
# heading level -> (size in px, space above, space below)
HEADS = {1: (25, 0, 6), 2: (19, 26, 6), 3: (16, 20, 4), 4: (14, 14, 3)}


class MarkdownView(QTextBrowser):

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("MarkdownView")
        self.setOpenLinks(False)
        self.anchorClicked.connect(self._open)
        self.markdown = ""

    def loadResource(self, _kind, _url):
        return None

    @staticmethod
    def _open(url: QUrl) -> None:
        if url.scheme().lower() in ("http", "https"):
            QDesktopServices.openUrl(url)

    def show_markdown(self, text: str) -> None:
        """Nothing happens when it shows this text already, so a refresh
        keeps the reader's place."""
        if text == self.markdown:
            return
        self.markdown = text
        doc = self.document()
        doc.setMarkdown(text,
                        QTextDocument.MarkdownFeature.MarkdownDialectGitHub
                        | QTextDocument.MarkdownFeature.MarkdownNoHTML)
        self._style(doc)
        self._margins()
        self.moveCursor(QTextCursor.MoveOperation.Start)

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() == event.Type.StyleChange and self.markdown:
            text, self.markdown = self.markdown, ""     # another skin
            self.show_markdown(text)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._margins()

    def _margins(self) -> None:
        """A readable line length, however wide the window is."""
        frame = self.document().rootFrame()
        side = max(22, (self.viewport().width() - READ_PX) // 2)
        look = frame.frameFormat()
        if look.leftMargin() != side:
            look.setLeftMargin(side)
            look.setRightMargin(side)
            look.setTopMargin(18)
            look.setBottomMargin(24)
            frame.setFrameFormat(look)

    def _style(self, doc) -> None:
        cursor = QTextCursor(doc)
        cursor.beginEditBlock()
        block = doc.begin()
        while block.isValid():
            self._style_block(cursor, block)
            block = block.next()
        for frame in doc.rootFrame().childFrames():
            if hasattr(frame, "rows"):
                self._style_table(frame)
        cursor.endEditBlock()

    @staticmethod
    def _style_block(cursor, block) -> None:
        was = block.blockFormat()
        level, fmt = was.headingLevel(), QTextBlockFormat()
        ink = QTextCharFormat()
        code = (was.hasProperty(QTextFormat.Property.BlockCodeFence)
                or was.hasProperty(QTextFormat.Property.BlockCodeLanguage))
        fmt.setLineHeight(135, QTextBlockFormat.LineHeightTypes
                          .ProportionalHeight.value)
        if level:
            px, above, below = HEADS.get(level, HEADS[4])
            fmt.setTopMargin(above)
            fmt.setBottomMargin(below)
            fmt.setLineHeight(100, QTextBlockFormat.LineHeightTypes
                              .ProportionalHeight.value)
            ink.setProperty(QTextFormat.Property.FontPixelSize, px)
            ink.setFontWeight(QFont.Weight.DemiBold)
            ink.setForeground(QColor(
                Palette.ACCENT_GOLD if level == 2 else Palette.TEXT))
        elif code:
            fmt.setBackground(QColor(Palette.BG_INPUT))
            fmt.setLineHeight(115, QTextBlockFormat.LineHeightTypes
                              .ProportionalHeight.value)
        elif block.textList() is not None:
            fmt.setTopMargin(2)
            fmt.setBottomMargin(2)
        else:
            fmt.setTopMargin(3)
            fmt.setBottomMargin(7)
        cursor.setPosition(block.position())
        cursor.mergeBlockFormat(fmt)
        if level:
            cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock,
                                QTextCursor.MoveMode.KeepAnchor)
            cursor.mergeCharFormat(ink)
        # links and inline code carry their own look
        marks, it = [], block.begin()
        while not it.atEnd():
            part = it.fragment()
            look = part.charFormat()
            if look.isAnchor():
                marks.append((part.position(), part.length(), True))
            elif look.fontFixedPitch() and not code:
                marks.append((part.position(), part.length(), False))
            it += 1
        for start, length, link in marks:
            cursor.setPosition(start)
            cursor.setPosition(start + length,
                               QTextCursor.MoveMode.KeepAnchor)
            own = QTextCharFormat()
            if link:
                own.setForeground(QColor(Palette.ACCENT_ORANGE))
            else:
                own.setBackground(QColor(Palette.BG_INPUT))
            cursor.mergeCharFormat(own)

    @staticmethod
    def _style_table(table) -> None:
        look = table.format()
        look.setBorder(1)
        look.setBorderStyle(QTextFrameFormat.BorderStyle.BorderStyle_Solid)
        look.setBorderBrush(QColor(Palette.BORDER))
        look.setBorderCollapse(True)
        look.setCellPadding(7)
        look.setCellSpacing(0)
        look.setTopMargin(6)
        look.setBottomMargin(10)
        look.setWidth(QTextLength(QTextLength.Type.PercentageLength, 100))
        table.setFormat(look)
        # Markdown has no table without a heading row. Ours leave it empty
        if table.rows() > 1 and not any(
                table.cellAt(0, c).firstCursorPosition().block().text()
                for c in range(table.columns())):
            table.removeRows(0, 1)


# ------------------------------------------------------------- the page ---

def _cell(text: str) -> str:
    """Text inside a table cell."""
    return " ".join(text.split()).replace("|", "\\|")


def shape(plan) -> str:
    """ "2 stages, 4 tasks" """
    return (f"{_count(len(plan.stages), 'stage')}, "
            f"{_count(len(plan.tasks), 'task')}")


def plan_markdown(plan, terms=()) -> str:
    """`terms`: (name, text) rows of what confirming it allows."""
    def who(names) -> str:
        return ", ".join(profile_label(plan, n) for n in names)
    out = [f"# {plan.title}",
           f"{shape(plan)}, up to {_count(plan.parallel, 'agent')} at once. "
           f"Merges into `{plan.target}`."]
    if plan.open_items:
        out += ["## Open questions", "\n".join(
            f"{n}. {i.text}" for n, i in enumerate(plan.open_items, 1))]
    missing = [n.text for n in plan.needs if not n.done]
    if missing:
        out += ["## Needed from you",
                "\n".join(f"- {text}" for text in missing)]
    out += ["## Goal", plan.goal]
    for s in plan.stages:
        out += [f"## Stage {s.number}: {s.name}",
                f"**Done when:** {s.passes}"]
        if s.text:
            out.append(s.text)
        for t in s.tasks:
            out += [f"### {task_title(t.id)}", t.text,
                    "| | |\n|---|---|\n" + "\n".join(
                        f"| **{name}** | {_cell(text)} |" for name, text in (
                            ("Done when", t.accept), ("Checked by", t.verify),
                            ("Changes", t.owns),
                            ("Built by", who([t.agent])),
                            ("Reviewed by", who(t.reviewers))))]
    out += ["## Decisions", plan.decisions]
    ready = [n.text for n in plan.needs if n.done]
    if ready:
        out += ["## Ready on your side",
                "\n".join(f"- {text}" for text in ready)]
    if terms:
        out += ["## What starting it allows", "| | |\n|---|---|\n" + "\n".join(
            f"| **{name}** | {_cell('; '.join(text.splitlines()))} |"
            for name, text in terms)]
    return "\n\n".join(out) + "\n"


# ----------------------------------------------------------- the changes ---

class DiffColors(QSyntaxHighlighter):
    on = True

    def highlightBlock(self, text: str) -> None:
        ink = {"+": Palette.GREEN, "-": Palette.RED,
               "@": Palette.TEXT_DIM}.get(text[:1])
        if self.on and ink:
            self.setFormat(0, len(text), QColor(ink))


def diff(old: str, new: str) -> str:
    """A unified diff without file names."""
    return "\n".join(list(difflib.unified_diff(
        old.split("\n"), new.split("\n"), lineterm=""))[2:])


class PlanReader(QWidget):
    """A plan's page. With an earlier version the user confirmed, a switch
    shows only what changed since."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.plan, self.diff = None, ""
        box = QVBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(8)
        self.only = QCheckBox("Show only what changed since the version you "
                              "confirmed", self)
        self.only.toggled.connect(self._switch)
        box.addWidget(self.only)
        self.pages = QStackedWidget(self)
        box.addWidget(self.pages, 1)
        self.view = MarkdownView(self)
        self.view.setAccessibleName("The plan")
        self.text = QPlainTextEdit(self)
        self.text.setReadOnly(True)
        self.text.setAccessibleName("What changed in the plan")
        self._colors = DiffColors(self.text.document())
        self.pages.addWidget(self.view)
        self.pages.addWidget(self.text)

    def show_plan(self, plan, base=None, terms=(), only: bool = False) -> None:
        """`base`: the confirmed version. `only`: open on the changes."""
        self.view.show_markdown(plan_markdown(plan, terms))
        found = diff(base.source, plan.source) if base is not None else ""
        if found != self.diff or self.plan is None:
            self.diff = found
            self.text.setPlainText(found)
            self.only.setVisible(bool(found))
            self.only.setChecked(bool(found) and only)
        self.plan = plan
        self._switch()

    def _switch(self, *_a) -> None:
        self.pages.setCurrentWidget(self.text if self.only.isChecked()
                                    else self.view)
