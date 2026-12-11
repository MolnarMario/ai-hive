"""Token usage: what the agents' CLIs used over the last 7, 30 or 90 days,
per day, model and effort, and what that would cost at API list prices.

Opened from Accounts and Integrations (widgets/accounts_dialog.py): a
provider section's Token usage opens it on that provider, the bottom row's
on all of them. The numbers come from app/token_usage.py, read off the GUI
thread; a period read once is kept while the window is open, and Refresh
reads it again.

LOADING. A read of every transcript can take ten seconds or more, and a
page of zeros meanwhile read as "nothing was ever logged". Until the
period's numbers are in, the page under the header is a notice
(widgets/loading_notice.py) that says the read is under way and that the
page fills in by itself; a read that failed says so there too, with
Refresh to try again, instead of showing zeros.

The page, top to bottom:

* the period's estimated API cost, and each provider's share of it;
* a daily chart, stacked by provider, of cost or of tokens. Bars, not an
  area: a day is a count, and an area between days reads as a rate that
  was never measured. Hover a bar for its numbers;
* five tiles: tokens processed, cached input, uncached input (with the
  cache writes), output (with the reasoning in it), and what the cache
  saved;
* a breakdown by model, by effort or by day, with each row's cost, its
  share of the cost and its tokens, and how much of the cost could be
  priced at all.

COLOUR. A series is a provider and wears that provider's chart fill
(ui_theme.usage_chart_fill): Claude's terracotta, Codex's steel blue, the
pair validated as a categorical palette on the dark and light chart
surfaces. The pill inks themselves are text colours, too light for a filled
mark. Every series is named in the legend and the hover, never by colour
alone.

The cost is an estimate (token_usage COST): it says so on the page.

No em dash in any string below: this is all read by the user.
"""

from __future__ import annotations

import time
from datetime import datetime

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (QAbstractItemView, QButtonGroup, QDialog,
                               QFrame, QHBoxLayout, QHeaderView, QLabel,
                               QPushButton, QScrollArea, QSizePolicy,
                               QStackedWidget, QTableWidget, QTableWidgetItem,
                               QToolTip, QVBoxLayout, QWidget)

from .. import token_usage, ui_theme
from ..token_usage import format_cost, format_tokens
from ..ui_theme import Palette
from .loading_notice import LoadingNotice
from .self_update_dialog import Job

PERIODS = (7, 30, 90)
DEFAULT_DAYS = 30
SHORT_NAMES = {"claude": "Claude Code", "openai": "Codex"}
EFFORT_ORDER = ("max", "xhigh", "high", "medium", "low", "minimal", "none", "")
LOADING_TITLE = "Gathering your token usage..."
LOADING_DETAIL = ("AI Hive is reading Claude Code's and Codex's transcripts "
                  "on this computer to count the most recent numbers. With "
                  "a lot of history this takes a few seconds, sometimes "
                  "ten or more. The page fills in by itself as soon as the "
                  "count is done.")


def short_name(provider: str) -> str:
    return SHORT_NAMES.get(provider, provider)


def effort_name(effort: str) -> str:
    return effort or "not recorded"


def _icon(provider: str, px: int = 14):
    from .kind_icons import kind_icon
    try:
        return kind_icon(provider)
    except ValueError:
        return None


class Segmented(QWidget):
    """A row of exclusive buttons, like a segmented control. `changed`
    sends the picked value."""

    changed = Signal(object)

    def __init__(self, items, value, parent=None):
        super().__init__(parent)
        self.setObjectName("UsageSegmented")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        self.group = QButtonGroup(self)
        self.group.setExclusive(True)
        self.buttons: dict = {}
        for i, (val, text) in enumerate(items):
            btn = QPushButton(text, self)
            btn.setObjectName("UsageSegment")
            btn.setCheckable(True)
            btn.setProperty("edge", "first" if i == 0 else (
                "last" if i == len(items) - 1 else "mid"))
            btn.setChecked(val == value)
            btn.clicked.connect(lambda _c=False, v=val: self._pick(v))
            self.group.addButton(btn)
            self.buttons[val] = btn
            lay.addWidget(btn)
        self.value = value

    def _pick(self, value) -> None:
        if value != self.value:
            self.value = value
            self.changed.emit(value)

    def set_value(self, value) -> None:
        self.value = value
        if value in self.buttons:
            self.buttons[value].setChecked(True)


class DailyChart(QWidget):
    """Stacked bars, one per day, one segment per provider."""

    PAD_L, PAD_R, PAD_T, PAD_B = 58, 8, 10, 22

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("UsageChart")
        self.setMouseTracking(True)
        self.setMinimumHeight(190)
        self.setSizePolicy(QSizePolicy.Policy.Expanding,
                           QSizePolicy.Policy.Expanding)
        self.days: list = []
        self.series: list = []          # provider keys, bottom first
        self.values: dict = {}          # day -> {provider: value}
        self.mode = "cost"
        self._hover = -1

    def sizeHint(self) -> QSize:
        return QSize(560, 220)

    def set_data(self, days, series, values, mode) -> None:
        self.days, self.series, self.values, self.mode = (
            list(days), list(series), values, mode)
        self._hover = -1
        self.update()

    def _fmt(self, value: float) -> str:
        return format_cost(value) if self.mode == "cost" \
            else format_tokens(value)

    def _fmt_tick(self, value: float, step: float) -> str:
        """A grid label with as many decimals as the step needs, so a
        period of fractions of a cent still has distinct labels."""
        if self.mode != "cost":
            return format_tokens(value)
        import math
        places = 0 if step >= 1 and float(step).is_integer() else max(2, min(
            6, math.ceil(-math.log10(step) - 1e-9)
            + (0 if round(step / 10 ** math.floor(math.log10(step)), 6)
               in (1, 2, 5) else 1)))
        return f"${value:,.{places}f}"

    def top_value(self) -> float:
        totals = [sum(self.values.get(d, {}).values()) for d in self.days]
        return max(totals, default=0.0)

    @staticmethod
    def ticks(value: float, count: int = 3) -> list:
        """Round grid values from 0 to at least `value`: a step of 1, 2,
        2.5 or 5 times a power of ten, about `count` steps."""
        import math
        if value <= 0:
            return [0.0, 1.0]
        raw = value / count
        exp = 10 ** math.floor(math.log10(raw))
        step = next(m * exp for m in (1, 2, 2.5, 5, 10) if m * exp >= raw)
        top = math.ceil(value / step - 1e-9) * step
        return [step * i for i in range(int(round(top / step)) + 1)]

    def plot_rect(self) -> QRectF:
        return QRectF(self.PAD_L, self.PAD_T,
                      max(10.0, self.width() - self.PAD_L - self.PAD_R),
                      max(10.0, self.height() - self.PAD_T - self.PAD_B))

    def bar_at(self, x: float) -> int:
        plot = self.plot_rect()
        if not self.days or not plot.left() <= x <= plot.right():
            return -1
        slot = plot.width() / len(self.days)
        return min(len(self.days) - 1, int((x - plot.left()) / slot))

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        plot = self.plot_rect()
        small = QFont(self.font())
        small.setPixelSize(11)
        p.setFont(small)
        dim = QColor(Palette.TEXT_DIM)
        grid = QColor(Palette.BORDER_SOFT)
        ticks = self.ticks(self.top_value())
        top = ticks[-1]
        # a few recessive grid lines at round values, and their labels
        for value in ticks:
            y = plot.bottom() - plot.height() * value / top
            p.setPen(QPen(grid, 1))
            p.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
            p.setPen(dim)
            p.drawText(QRectF(0, y - 8, self.PAD_L - 8, 16),
                       Qt.AlignmentFlag.AlignRight
                       | Qt.AlignmentFlag.AlignVCenter,
                       self._fmt_tick(value, ticks[1] - ticks[0]))
        if not self.days:
            p.end()
            return
        n = len(self.days)
        slot = plot.width() / n
        width = max(2.0, min(28.0, slot * 0.7))
        gap = 2.0
        for i, day in enumerate(self.days):
            x = plot.left() + slot * i + (slot - width) / 2
            if i == self._hover:
                hover = QColor(Palette.BG_HOVER)
                p.fillRect(QRectF(plot.left() + slot * i, plot.top(),
                                  slot, plot.height()), hover)
            y = plot.bottom()
            parts = [(prov, self.values.get(day, {}).get(prov, 0.0))
                     for prov in self.series]
            parts = [(prov, v) for prov, v in parts if v > 0]
            for j, (prov, value) in enumerate(parts):
                h = plot.height() * value / top
                seg = QRectF(x, y - h, width, h)
                if j < len(parts) - 1 and h > gap + 1:
                    seg.setTop(seg.top() + gap)    # a surface gap on top
                color = QColor(ui_theme.usage_chart_fill(prov))
                if j == len(parts) - 1:
                    # the top segment's data end is rounded: a rounded
                    # rect reaching below the segment, clipped to it, so
                    # only the top corners round
                    radius = min(4.0, width / 2)
                    path = QPainterPath()
                    path.addRoundedRect(QRectF(seg.x(), seg.y(), seg.width(),
                                               seg.height() + radius),
                                        radius, radius)
                    p.save()
                    p.setClipRect(seg)
                    p.fillPath(path, color)
                    p.restore()
                else:
                    p.fillRect(seg, color)
                y -= h
        # x labels: first, middle, last day
        p.setPen(dim)
        marks = sorted({0, n // 2, n - 1}) if n > 2 else list(range(n))
        for i in marks:
            label = datetime.strptime(self.days[i], "%Y-%m-%d").strftime(
                "%b %d").upper()
            cx = plot.left() + slot * (i + 0.5)
            # centred on its bar, but never past the widget's edges
            x = max(0.0, min(self.width() - 80.0, cx - 40))
            p.drawText(QRectF(x, plot.bottom() + 4, 80, 16),
                       Qt.AlignmentFlag.AlignCenter, label)
        p.end()

    def mouseMoveEvent(self, event) -> None:
        i = self.bar_at(event.position().x())
        if i != self._hover:
            self._hover = i
            self.update()
        if i < 0:
            QToolTip.hideText()
            return
        day = self.days[i]
        row = self.values.get(day, {})
        lines = [datetime.strptime(day, "%Y-%m-%d").strftime("%a %b %d")]
        for prov in reversed(self.series):
            lines.append(f"{short_name(prov)}: {self._fmt(row.get(prov, 0))}")
        if len(self.series) > 1:
            lines.append(f"Total: {self._fmt(sum(row.values()))}")
        QToolTip.showText(event.globalPosition().toPoint(), "\n".join(lines),
                          self)

    def leaveEvent(self, event) -> None:
        self._hover = -1
        self.update()
        super().leaveEvent(event)


class Tile(QFrame):
    def __init__(self, title: str, parent=None):
        super().__init__(parent)
        self.setObjectName("UsageTile")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 8, 12, 8)
        lay.setSpacing(1)
        self.title = QLabel(title, self)
        self.title.setObjectName("UsageTileTitle")
        self.value = QLabel(self)
        self.value.setObjectName("UsageTileValue")
        self.sub = QLabel(self)
        self.sub.setObjectName("UsageTileSub")
        self.sub.setWordWrap(True)
        for w in (self.title, self.value, self.sub):
            lay.addWidget(w)

    def set(self, value: str, sub: str = "", tip: str = "") -> None:
        self.value.setText(value)
        self.sub.setText(sub)
        self.setToolTip(tip)


class ShareBar(QWidget):
    """A thin bar of one provider's share of the cost."""

    def __init__(self, provider: str, parent=None):
        super().__init__(parent)
        self.provider = provider
        self.frac = 0.0
        self.setFixedHeight(4)

    def set_frac(self, frac: float) -> None:
        self.frac = max(0.0, min(1.0, frac))
        self.update()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect())
        back = QPainterPath()
        back.addRoundedRect(r, 2, 2)
        p.fillPath(back, QColor(Palette.BG_INPUT))
        if self.frac > 0:
            fill = QPainterPath()
            fill.addRoundedRect(QRectF(r.x(), r.y(), r.width() * self.frac,
                                       r.height()), 2, 2)
            p.fillPath(fill, QColor(ui_theme.usage_chart_fill(self.provider)))
        p.end()


class UsageHistoryDialog(QDialog):
    def __init__(self, provider: str | None = None, parent=None,
                 reader=None, clock=time.time):
        super().__init__(parent)
        self.setObjectName("UsageHistoryDialog")
        self.setWindowTitle("Token usage")
        self.setMinimumSize(760, 560)
        self.resize(980, 860)
        screen = ((parent.screen() if parent is not None else None)
                  or self.screen())
        if screen is not None:
            room = screen.availableGeometry()
            self.resize(min(self.width(), room.width() - 40),
                        min(self.height(), room.height() - 80))
        self._reader = reader or token_usage.read_history
        self._clock = clock
        self.provider = provider if provider in token_usage.PROVIDERS \
            else None
        self.days = DEFAULT_DAYS
        self.mode = "cost"
        self.breakdown = "model"
        self.histories: dict = {}      # days -> History
        self._job = None
        # days -> the read under way for that period (its number): a
        # period picked again while it reads waits for that read
        self._pending: dict = {}
        self._gen = 0

        outer = QVBoxLayout(self)
        head = QHBoxLayout()
        titles = QVBoxLayout()
        titles.setSpacing(0)
        self.title = QLabel("Token usage", self)
        self.title.setObjectName("UsageTitle")
        self.span = QLabel(self)
        self.span.setObjectName("UsageSpan")
        titles.addWidget(self.title)
        titles.addWidget(self.span)
        head.addLayout(titles)
        head.addStretch(1)
        self.provider_pick = Segmented(
            [(None, "All")] + [(k, short_name(k))
                               for k in token_usage.PROVIDERS],
            self.provider, self)
        self.provider_pick.changed.connect(self.set_provider)
        head.addWidget(self.provider_pick)
        head.addSpacing(12)
        self.period_pick = Segmented([(d, f"{d} days") for d in PERIODS],
                                     self.days, self)
        self.period_pick.changed.connect(self.set_days)
        head.addWidget(self.period_pick)
        self.refresh_btn = QPushButton("Refresh", self)
        self.refresh_btn.setToolTip("Read the transcripts again")
        self.refresh_btn.clicked.connect(lambda: self.load(force=True))
        head.addWidget(self.refresh_btn)
        outer.addLayout(head)

        scroll = QScrollArea(self)
        scroll.setObjectName("UsageScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        body = QWidget()
        body.setObjectName("UsageBody")
        lay = QVBoxLayout(body)
        lay.setContentsMargins(0, 4, 0, 0)
        lay.setSpacing(12)

        top = QHBoxLayout()
        top.setSpacing(16)
        left = QVBoxLayout()
        left.setSpacing(4)
        caption = QLabel("ESTIMATED API COST", body)
        caption.setObjectName("UsageCaption")
        left.addWidget(caption)
        self.cost = QLabel(body)
        self.cost.setObjectName("UsageCost")
        left.addWidget(self.cost)
        self.cost_note = QLabel(
            "* tokens at API list prices. Your plan is not billed this "
            "way: this is what the work would cost per token.", body)
        self.cost_note.setObjectName("UsageNote")
        self.cost_note.setWordWrap(True)
        left.addWidget(self.cost_note)
        left.addSpacing(8)
        self.shares: dict = {}
        for prov in token_usage.PROVIDERS:
            box = QWidget(body)
            v = QVBoxLayout(box)
            v.setContentsMargins(0, 4, 0, 4)
            v.setSpacing(3)
            row = QHBoxLayout()
            row.setSpacing(6)
            icon = QLabel(box)
            ic = _icon(prov)
            if ic is not None and not ic.isNull():
                icon.setPixmap(ic.pixmap(14, 14))
            row.addWidget(icon)
            name = QLabel(short_name(prov), box)
            name.setObjectName("UsageShareName")
            row.addWidget(name)
            row.addStretch(1)
            value = QLabel(box)
            value.setObjectName("UsageShareValue")
            row.addWidget(value)
            v.addLayout(row)
            bar = ShareBar(prov, box)
            v.addWidget(bar)
            sub = QLabel(box)
            sub.setObjectName("UsageNote")
            v.addWidget(sub)
            left.addWidget(box)
            self.shares[prov] = (box, value, bar, sub)
        left.addStretch(1)
        left_w = QWidget(body)
        left_w.setLayout(left)
        left_w.setFixedWidth(270)
        top.addWidget(left_w)

        right = QVBoxLayout()
        right.setSpacing(4)
        chart_head = QHBoxLayout()
        self.chart_title = QLabel(body)
        self.chart_title.setObjectName("UsageSectionTitle")
        chart_head.addWidget(self.chart_title)
        chart_head.addStretch(1)
        self.legend = QHBoxLayout()
        self.legend.setSpacing(10)
        self.legend_items: dict = {}
        for prov in token_usage.PROVIDERS:
            item = QWidget(body)
            h = QHBoxLayout(item)
            h.setContentsMargins(0, 0, 0, 0)
            h.setSpacing(4)
            swatch = QLabel(item)
            swatch.setObjectName("UsageSwatch")
            swatch.setFixedSize(10, 10)
            h.addWidget(swatch)
            h.addWidget(QLabel(short_name(prov), item))
            self.legend.addWidget(item)
            self.legend_items[prov] = (item, swatch)
        chart_head.addLayout(self.legend)
        chart_head.addSpacing(12)
        self.mode_pick = Segmented([("cost", "Cost"), ("tokens", "Tokens")],
                                   self.mode, body)
        self.mode_pick.changed.connect(self.set_mode)
        chart_head.addWidget(self.mode_pick)
        right.addLayout(chart_head)
        self.chart = DailyChart(body)
        right.addWidget(self.chart, 1)
        top.addLayout(right, 1)
        lay.addLayout(top)

        tiles = QHBoxLayout()
        tiles.setSpacing(0)
        self.tiles = {
            "processed": Tile("Processed tokens", body),
            "cached": Tile("Cached input", body),
            "uncached": Tile("Uncached input", body),
            "output": Tile("Output", body),
            "savings": Tile("Cache savings", body),
        }
        for tile in self.tiles.values():
            tiles.addWidget(tile, 1)
        tile.setProperty("last", True)     # no divider after the last one
        tiles_w = QFrame(body)
        tiles_w.setObjectName("UsageTiles")
        tiles_w.setLayout(tiles)
        lay.addWidget(tiles_w)

        bd_head = QHBoxLayout()
        bd_title = QLabel("Breakdown", body)
        bd_title.setObjectName("UsageSectionTitle")
        bd_head.addWidget(bd_title)
        bd_head.addStretch(1)
        self.breakdown_pick = Segmented(
            [("model", "Model"), ("effort", "Effort"), ("day", "Day")],
            self.breakdown, body)
        self.breakdown_pick.changed.connect(self.set_breakdown)
        bd_head.addWidget(self.breakdown_pick)
        lay.addLayout(bd_head)
        self.table = QTableWidget(0, 5, body)
        self.table.setObjectName("UsageBreakdown")
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(26)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        header = self.table.horizontalHeader()
        header.setHighlightSections(False)
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignRight
                                   | Qt.AlignmentFlag.AlignVCenter)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col in range(1, 5):
            header.setSectionResizeMode(
                col, QHeaderView.ResizeMode.ResizeToContents)
        lay.addWidget(self.table)
        self.quality = QLabel(body)
        self.quality.setObjectName("UsageNote")
        self.quality.setWordWrap(True)
        lay.addWidget(self.quality)
        self.sources = QLabel(
            "Read from Claude Code's and Codex's own transcripts on this "
            "computer. Gemini, Grok and Muse keep no per-turn token counts "
            "AI Hive can read. Added accounts share the main folder's "
            "conversations, so this is per provider, not per login.", body)
        self.sources.setObjectName("UsageNote")
        self.sources.setWordWrap(True)
        lay.addWidget(self.sources)
        lay.addStretch(1)
        scroll.setWidget(body)
        # LOADING: the notice stands in for the figures until they are in
        self.pages = QStackedWidget(self)
        wait = QWidget()
        wait_lay = QVBoxLayout(wait)
        wait_lay.setContentsMargins(0, 0, 0, 0)
        wait_lay.addStretch(1)
        self.loading = LoadingNotice(LOADING_TITLE, LOADING_DETAIL, wait)
        # a fixed width, so the wrapped detail gets the height it needs
        self.loading.setFixedWidth(540)
        # centred by stretches, not an alignment: an aligned item gets its
        # size hint, and a wrapped label's hint is too short for its text
        middle = QHBoxLayout()
        middle.addStretch(1)
        middle.addWidget(self.loading)
        middle.addStretch(1)
        wait_lay.addLayout(middle)
        wait_lay.addStretch(2)
        self.pages.addWidget(scroll)
        self.pages.addWidget(wait)
        self._figures_page, self._wait_page = scroll, wait
        outer.addWidget(self.pages, 1)

        self.status = QLabel(self)
        self.status.setObjectName("UsageNote")
        outer.addWidget(self.status)
        self._error = ""        # why the shown period's read failed, or ""
        self._render()
        self.load()

    # ------------------------------------------------------------ choices

    def set_provider(self, provider) -> None:
        self.provider = provider if provider in token_usage.PROVIDERS \
            else None
        self.provider_pick.set_value(self.provider)
        self._render()

    def set_days(self, days: int) -> None:
        self.days = int(days)
        self.period_pick.set_value(self.days)
        if self.days in self.histories:
            # another period may still be reading: this one is not
            self._job = None
            self._error = ""
            self.refresh_btn.setEnabled(True)
            self.status.setText(self._read_text(self.histories[self.days]))
            self._render()
        else:
            self.load()
            self._render()      # the old period's figures go at once

    def set_mode(self, mode: str) -> None:
        self.mode = mode
        self.mode_pick.set_value(mode)
        self._render()

    def set_breakdown(self, what: str) -> None:
        self.breakdown = what
        self.breakdown_pick.set_value(what)
        self._render()

    # ------------------------------------------------------------ reading

    def load(self, force: bool = False) -> None:
        if force:
            self.histories.clear()
            self._pending.clear()     # a read started earlier is outdated
        days = self.days
        self._error = ""
        self.status.setText("Reading transcripts...")
        self.refresh_btn.setEnabled(False)
        if days in self._pending:
            self._job = self._pending[days]
            return
        self._gen += 1
        gen, reader, now = self._gen, self._reader, self._clock()
        job = Job(lambda: reader(days, now=now), self,
                  name="ai-hive-token-usage")
        job.finished.connect(lambda r, g=gen, d=days: self._loaded(r, g, d))
        self._pending[days] = gen
        self._job = job.start()
        if getattr(self, "chart", None) is not None:
            self._render()      # the loading state, not old or empty figures

    def _loaded(self, result, gen: int, days: int) -> None:
        if self._pending.get(days) != gen:
            return                    # a Refresh started over since
        del self._pending[days]
        if days != self.days:
            if isinstance(result, token_usage.History):
                self.histories[days] = result
            return                    # kept for when that period is picked
        self._job = None
        self.refresh_btn.setEnabled(True)
        if isinstance(result, token_usage.History):
            self.histories[days] = result
            self.status.setText(self._read_text(result))
        else:
            self._error = type(result).__name__
            self.status.setText(f"Could not read the transcripts "
                                f"({self._error}).")
        self._render()

    @staticmethod
    def _read_text(hist) -> str:
        text = f"Read {hist.files} transcript files in {hist.read_s:.1f} s."
        if hist.unreadable:
            text += (f" {hist.unreadable} could not be read (another "
                     f"program may hold them), so the totals are partial. "
                     f"Refresh tries them again.")
        return text

    # ------------------------------------------------------------ drawing

    def history(self):
        return self.histories.get(self.days)

    def shown_providers(self, hist) -> list:
        have = hist.providers() if hist is not None else []
        if self.provider is not None:
            return [self.provider]
        return have or list(token_usage.PROVIDERS)

    def _render(self) -> None:
        hist = self.history()
        shown = self.shown_providers(hist)
        prov = self.provider
        self.title.setText("Token usage" if prov is None else
                           f"Token usage, {short_name(prov)}")
        days = hist.days if hist is not None else token_usage.period_days(
            self.days, self._clock())
        if days:
            first = datetime.strptime(days[0], "%Y-%m-%d")
            last = datetime.strptime(days[-1], "%Y-%m-%d")
            self.span.setText(f"{first:%b %d} to {last:%b %d}")
        total = hist.total(prov) if hist is not None else \
            token_usage.Cell()
        loading = hist is None and self._job is not None
        self.cost.setText("..." if loading else format_cost(total.cost) + "*")
        all_cost = sum(hist.total(p).cost for p in shown) \
            if hist is not None else 0.0
        for key, (box, value, bar, sub) in self.shares.items():
            box.setVisible(key in shown)
            cell = hist.total(key) if hist is not None else token_usage.Cell()
            value.setText(format_cost(cell.cost))
            frac = cell.cost / all_cost if all_cost > 0 else 0.0
            bar.set_frac(frac)
            sub.setText(f"{frac * 100:.1f}% of cost, "
                        f"{format_tokens(cell.tokens)} tokens")
        for key, (item, swatch) in self.legend_items.items():
            item.setVisible(key in shown and len(shown) > 1)
            swatch.setStyleSheet(
                f"background: {ui_theme.usage_chart_fill(key)};"
                f" border-radius: 2px;")
        self.chart_title.setText("Daily cost" if self.mode == "cost"
                                 else "Daily tokens")
        values = {}
        if hist is not None:
            for day, cells in hist.daily(prov).items():
                values[day] = {p: (c.cost if self.mode == "cost"
                                   else c.tokens) for p, c in cells.items()}
        self.chart.set_data(days, shown, values, self.mode)
        self._fill_tiles(total, hist, prov)
        self._fill_table(hist, prov, total)
        self._show_page(hist)

    def is_waiting(self) -> bool:
        """The notice, not the figures, fills the page."""
        return self.pages.currentWidget() is self._wait_page

    def _show_page(self, hist) -> None:
        """The figures once the period is read; until then the notice, or
        why the read failed."""
        if hist is not None:
            self.pages.setCurrentWidget(self._figures_page)
            return
        if self._job is None and self._error:
            self.loading.set_text(
                "Could not read the transcripts",
                f"Reading them stopped with {self._error}. Refresh tries "
                f"again.")
            self.loading.set_busy(False)
        else:
            self.loading.set_text(LOADING_TITLE, LOADING_DETAIL)
            self.loading.set_busy(True)
        self.pages.setCurrentWidget(self._wait_page)

    def _fill_tiles(self, total, hist, prov) -> None:
        active = 0
        if hist is not None:
            active = sum(1 for cells in hist.daily(prov).values()
                         if any(c.tokens for c in cells.values()))
        per_day = total.tokens / active if active else 0
        self.tiles["processed"].set(
            format_tokens(total.tokens),
            f"{format_tokens(per_day)} per active day" if active else
            "no active days",
            "Every token the models read or wrote: input, cache writes, "
            "cache reads and output.")
        observed = total.input + total.cache_write + total.cache_read
        self.tiles["cached"].set(
            format_tokens(total.cache_read),
            f"{total.cache_read / observed * 100:.1f}% of input"
            if observed else "",
            "Input read back from the provider's prompt cache, at a "
            "fraction of the input price.")
        self.tiles["uncached"].set(
            format_tokens(total.input + total.cache_write),
            f"{format_tokens(total.cache_write)} cache writes"
            if total.cache_write else "",
            "Input sent at the full price, and input written to the cache "
            "(Claude prices a write above plain input).")
        self.tiles["output"].set(
            format_tokens(total.output),
            f"includes {format_tokens(total.reasoning)} reasoning"
            if total.reasoning else "",
            "Tokens the models wrote, thinking included.")
        ratio = total.savings / total.cost if total.cost > 0 else 0
        self.tiles["savings"].set(
            format_cost(total.savings),
            f"{ratio:.1f}x the cost" if total.savings else "",
            "What the cache reads would have cost more at the full input "
            "price.")

    def _rows(self, hist, prov) -> list:
        """[(provider or None, name, Cell)], most expensive first (newest
        first for days)."""
        if hist is None:
            return []
        groups = hist.by(self.breakdown, prov)
        if self.breakdown == "day":
            merged: dict = {}
            for (_p, day), cell in groups.items():
                merged.setdefault(day, token_usage.Cell()).add(cell)
            return [(None, day, merged[day])
                    for day in sorted(merged, reverse=True)
                    if merged[day].tokens]
        if self.breakdown == "model":
            # one row per name shown: a dated id and its bare id are one
            merged = {}
            for (p, name), cell in groups.items():
                merged.setdefault((p, token_usage.model_name(name)),
                                  token_usage.Cell()).add(cell)
            groups = merged
        rows = [(p, name, cell) for (p, name), cell in groups.items()]
        if self.breakdown == "effort":
            rank = {e: i for i, e in enumerate(EFFORT_ORDER)}
            rows.sort(key=lambda r: (-r[2].cost, rank.get(r[1], 99)))
        else:
            rows.sort(key=lambda r: (-r[2].cost, -r[2].tokens))
        return rows

    def _fill_table(self, hist, prov, total) -> None:
        name_col = {"model": "Model", "effort": "Effort", "day": "Day"}[
            self.breakdown]
        self.table.setHorizontalHeaderLabels(
            [name_col, "Cost", "Share", "Tokens", "Requests"])
        self.table.horizontalHeaderItem(4).setToolTip(
            "Model requests: each reply Claude wrote, each step Codex "
            "reported. A turn with tool calls makes several.")
        self.table.horizontalHeaderItem(0).setTextAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        rows = self._rows(hist, prov)
        self.table.setRowCount(len(rows))
        right = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        for r, (p, name, cell) in enumerate(rows):
            if self.breakdown == "model":
                text = token_usage.model_name(name)
            elif self.breakdown == "effort":
                text = f"{short_name(p)}, {effort_name(name)}"
            else:
                text = datetime.strptime(name, "%Y-%m-%d").strftime(
                    "%a %b %d")
            first = QTableWidgetItem(text)
            if p is not None:
                ic = _icon(p)
                if ic is not None:
                    first.setIcon(ic)
            if self.breakdown == "model" and token_usage.price_of(name) is None:
                first.setToolTip("AI Hive has no price for this model: its "
                                 "tokens are counted, its cost is not.")
            share = cell.cost / total.cost * 100 if total.cost > 0 else 0.0
            # a zero-token row (a reply cut off before any usage) of a
            # priced model is $0.00, not "unpriced"
            cost = (format_cost(cell.cost)
                    if cell.unpriced == 0 or cell.unpriced < cell.tokens
                    else "unpriced")
            cells = (first, QTableWidgetItem(cost),
                     QTableWidgetItem(f"{share:.1f}%"),
                     QTableWidgetItem(format_tokens(cell.tokens)),
                     QTableWidgetItem(f"{cell.turns:,}"))
            for c, item in enumerate(cells):
                if c:
                    item.setTextAlignment(right)
                if c == 3:
                    item.setToolTip(
                        f"{cell.input:,} input, {cell.cache_write:,} cache "
                        f"writes, {cell.cache_read:,} cache reads, "
                        f"{cell.output:,} output")
                self.table.setItem(r, c, item)
        height = (self.table.horizontalHeader().height()
                  + self.table.verticalHeader().defaultSectionSize()
                  * max(1, len(rows)) + 2 * self.table.frameWidth() + 2)
        self.table.setFixedHeight(min(height, 420))
        if total.tokens:
            priced = (total.tokens - total.unpriced) / total.tokens * 100
            self.quality.setText(
                f"Priced: {priced:.1f}% of tokens. "
                + ("" if not total.unpriced else
                   f"{format_tokens(total.unpriced)} tokens are from models "
                   f"AI Hive has no price for, so they add nothing to the "
                   f"cost."))
        else:
            self.quality.setText("" if hist is None else
                                 "No tokens in this period.")
        if hist is None and self._job is not None:
            self.quality.setText("Reading transcripts...")

    def changeEvent(self, event) -> None:
        """A theme switch: the chart and the legend take their colours from
        the old Palette, so draw them again."""
        super().changeEvent(event)
        from PySide6.QtCore import QEvent
        if (event.type() == QEvent.Type.StyleChange
                and getattr(self, "_error", None) is not None):
            self._render()
