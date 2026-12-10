"""One plan-limit window drawn as a meter: its name, a big percent, and a
bar in the provider's pill colour with a pace mark and the time to reset.

Used by Accounts and integrations (widgets/accounts_dialog.py), one meter
per window of each login.

WHAT THE BAR SAYS. With "Show usage left" off the fill is what is used,
growing from the left; on, it is what is left. Either way the number beside
it is the same quantity as the fill, worded like the pills
(claude_usage.pct_text). The unfilled part is hatched.

THE PACE MARK is where the fill would be now if the window were spent
evenly: the share of the window already gone, from its length and its
reset time. A fill past the mark (in used mode) is ahead of pace. A window
whose length the provider does not say (Muse's short window, Grok's
monthly) gets no mark rather than a guessed one.

COLOUR. The fill is the provider's pill ink (ui_theme.usage_pill_ink), so a
section reads as that provider at a glance. From WARN_PCT used it turns
yellow and from FULL_PCT red, the accounts dialog's thresholds. The
percent stays in the text ink: the colour is on the mark, not the words.

`window_meta(limit)` names a window and gives its length for every
provider's limit type (claude_usage.Limit, codex_usage.CodexLimit, ...),
duck-typed so this module imports none of them.

No em dash in any string below: this is all read by the user.
"""

from __future__ import annotations

import time
from datetime import datetime

from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QBrush, QColor, QFont, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QSizePolicy, QWidget

from .. import ui_theme
from ..ui_theme import Palette

# used percent at which a window reads yellow, then red
WARN_PCT, FULL_PCT = 75, 90

_HOUR, _DAY = 3600, 86400
# Claude's and Gemini's window keys -> (name, length in seconds)
_KEYED = {
    "five_hour": ("Session (5h)", 5 * _HOUR),
    "seven_day": ("Weekly", 7 * _DAY),
    "seven_day_opus": ("Weekly, Opus", 7 * _DAY),
    "seven_day_sonnet": ("Weekly, Sonnet", 7 * _DAY),
    "seven_day_pro": ("Weekly, Pro", 7 * _DAY),
    "seven_day_flash": ("Weekly, Flash", 7 * _DAY),
}
# the period name of a window_labels() pair -> (name, length)
_PERIODS = {
    "5-hour": ("Session (5h)", 5 * _HOUR),
    "weekly": ("Weekly", 7 * _DAY),
    "monthly": ("Monthly", None),
    "pay-as-you-go": ("Pay as you go", None),
}


def window_meta(limit) -> tuple[str, float | None]:
    """(name, window length in seconds or None) of any provider's limit."""
    key = getattr(limit, "key", "")
    if key in _KEYED:
        return _KEYED[key]
    seconds = getattr(limit, "window_seconds", None)
    period = ""
    if hasattr(limit, "window_labels"):
        try:
            short, period = limit.window_labels()
        except Exception:  # noqa: BLE001 - a label is cosmetic
            short, period = "", ""
    else:
        short = getattr(limit, "short", "")
    if period in _PERIODS:
        name, length = _PERIODS[period]
        if getattr(limit, "kind", "") in ("monthly", "ondemand"):
            # Grok's 30 days there is a guess when it names no start: no
            # pace mark beats a wrong one
            return name, None
        return name, seconds or length
    if getattr(limit, "kind", "") == "window":
        return "Short window", seconds
    label = getattr(limit, "label", "") or period or short or "Usage"
    return label[:1].upper() + label[1:], seconds


def countdown(seconds: float) -> str:
    """'3h 53m', '3d 4h', '45m', 'now'."""
    total = int(max(0, seconds))
    if total < 60:
        return "now" if total <= 0 else "<1m"
    d, rem = divmod(total, _DAY)
    h, rem = divmod(rem, _HOUR)
    m = rem // 60
    if d:
        return f"{d}d {h}h" if h else f"{d}d"
    if h:
        return f"{h}h {m}m" if m else f"{h}h"
    return f"{m}m"


def pace_pct(resets_at: float | None, window_s: float | None,
             now: float) -> float | None:
    """The used percent an even pace would have reached by `now`, or None
    when the window's length or reset is unknown."""
    if not resets_at or not window_s or window_s <= 0:
        return None
    gone = window_s - (resets_at - now)
    return max(0.0, min(100.0, 100.0 * gone / window_s))


def state_color(used: float) -> str | None:
    """Yellow or red for a nearly spent window, None for the provider's
    own ink."""
    if used >= FULL_PCT:
        return Palette.RED
    if used >= WARN_PCT:
        return Palette.YELLOW
    return None


def provider_ink(provider: str) -> str:
    """A provider's pill ink, by its providers.py key. GPT's pill is keyed
    'codex' in the top bar."""
    key = "codex" if provider == "openai" else provider
    return ui_theme.usage_pill_ink(key) or Palette.ACCENT_GOLD


class UsageMeter(QWidget):
    """One window's meter. `set_limit` takes the window, `set_show_left`
    the Options switch; it repaints itself."""

    LABEL_W = 150
    BAR_H = 26

    def __init__(self, provider: str, parent=None, clock=time.time):
        super().__init__(parent)
        self.setObjectName("UsageMeter")
        self.provider = provider
        self._clock = clock
        self.name = ""
        self.used = 0.0
        self.resets_at: float | None = None
        self.window_s: float | None = None
        self.last_known = False
        self.show_left = False
        self.setSizePolicy(QSizePolicy.Policy.Expanding,
                           QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(260)

    def sizeHint(self) -> QSize:
        return QSize(520, 48)

    def minimumSizeHint(self) -> QSize:
        return QSize(260, 48)

    # ------------------------------------------------------------ state

    def set_limit(self, limit) -> None:
        self.name, self.window_s = window_meta(limit)
        pct = getattr(limit, "percent", 0.0)
        self.used = max(0.0, min(100.0, float(pct)
                                 if isinstance(pct, (int, float)) else 0.0))
        self.resets_at = getattr(limit, "resets_at", None)
        self.last_known = bool(getattr(limit, "as_of", None))
        self.setToolTip(self.tip())
        self.update()

    def set_show_left(self, on: bool) -> None:
        self.show_left = bool(on)
        self.setToolTip(self.tip())
        self.update()

    def tick(self) -> None:
        """Time passed: the countdown, the pace mark and the tooltip move."""
        self.setToolTip(self.tip())
        self.update()

    def shown_pct(self) -> float:
        """The number on the meter: used, or left with the switch on."""
        return 100.0 - self.used if self.show_left else self.used

    def expired(self) -> bool:
        """The window reset after this reading: its number is the old
        window's, until a new reading comes."""
        return bool(self.resets_at) and self.resets_at <= self._clock()

    def pace(self) -> float | None:
        if self.expired():
            return None
        return pace_pct(self.resets_at, self.window_s, self._clock())

    def reset_text(self) -> str:
        if not self.resets_at:
            return ""
        return countdown(self.resets_at - self._clock())

    def tip(self) -> str:
        lines = [f"{self.name}: {self.used:.0f}% used, "
                 f"{100 - self.used:.0f}% left"
                 + (" (last known)" if self.last_known else "")]
        if self.expired():
            lines.append("This window has reset since it was read: the "
                         "number is the old window's. Refresh reads it "
                         "again.")
        elif self.resets_at:
            when = datetime.fromtimestamp(self.resets_at).strftime(
                "%a %H:%M")
            lines.append(f"Resets in {self.reset_text()}, {when}")
        pace = self.pace()
        if pace is not None:
            ahead = self.used - pace
            lines.append(
                f"The mark is an even pace: {pace:.0f}% used by now. "
                + (f"You are {ahead:.0f} points ahead of it."
                   if ahead >= 1 else
                   f"You are {-ahead:.0f} points under it."
                   if ahead <= -1 else "You are on it."))
        return "\n".join(lines)

    # ------------------------------------------------------------ paint

    def bar_rect(self) -> QRectF:
        x = self.LABEL_W + 8
        y = (self.height() - self.BAR_H) / 2
        return QRectF(x, y, max(40.0, self.width() - x - 1), self.BAR_H)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        light = bool(getattr(ui_theme.ACTIVE_THEME, "light", False))
        text = QColor(Palette.TEXT)
        dim = QColor(Palette.TEXT_DIM)

        # the name above, the number below
        base = QFont(self.font())
        small = QFont(base)
        small.setPixelSize(11)
        p.setFont(small)
        p.setPen(dim)
        name = self.name + (" (last known)" if self.last_known else "")
        p.drawText(QRectF(0, 2, self.LABEL_W, 16),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   p.fontMetrics().elidedText(
                       name, Qt.TextElideMode.ElideRight, self.LABEL_W))
        big = QFont(base)
        big.setPixelSize(21)
        big.setWeight(QFont.Weight.DemiBold)
        p.setFont(big)
        p.setPen(dim if self.expired() else text)
        number = f"{self.shown_pct():.0f}%"
        p.drawText(QRectF(0, 17, self.LABEL_W, 29),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   number)
        width = p.fontMetrics().horizontalAdvance(number)
        p.setFont(small)
        p.setPen(dim)
        p.drawText(QRectF(width + 5, 22, self.LABEL_W - width - 5, 22),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   "left" if self.show_left else "used")

        bar = self.bar_rect()
        track = QPainterPath()
        track.addRoundedRect(bar, 6, 6)
        p.fillPath(track, QColor(Palette.BG_INPUT))
        hatch = QColor(Palette.TEXT_FAINT)
        hatch.setAlphaF(0.35)
        p.fillPath(track, QBrush(hatch, Qt.BrushStyle.BDiagPattern))

        frac = self.shown_pct() / 100.0
        ink = QColor(state_color(self.used) or provider_ink(self.provider))
        # an old window's number fades: it is no longer what is left
        ink.setAlphaF((0.42 if not light else 0.32)
                      * (0.45 if self.expired() else 1.0))
        if frac > 0:
            p.save()
            p.setClipPath(track)
            fill = QRectF(bar.x(), bar.y(), bar.width() * frac, bar.height())
            path = QPainterPath()
            path.addRoundedRect(fill, 6, 6)
            # an opaque underlay so the hatch never shows through the fill
            p.fillPath(path, QColor(Palette.BG_INPUT))
            p.fillPath(path, ink)
            p.restore()

        pace = self.pace()
        if pace is not None:
            at = (100.0 - pace) if self.show_left else pace
            x = bar.x() + bar.width() * at / 100.0
            x = max(bar.x() + 1.5, min(bar.right() - 1.5, x))
            # a surface ring so the mark reads on the fill and the hatch
            p.setPen(QPen(QColor(Palette.BG_CARD), 4))
            p.drawLine(int(x), int(bar.y() - 3), int(x), int(bar.bottom() + 3))
            p.setPen(QPen(text, 2))
            p.drawLine(int(x), int(bar.y() - 3), int(x), int(bar.bottom() + 3))

        reset = self.reset_text()
        if reset:
            p.setFont(small)
            label = ("reset since, Refresh" if self.expired()
                     else f"resets {reset}")
            fm = p.fontMetrics()
            w = fm.horizontalAdvance(label) + 14
            chip = QRectF(bar.right() - w - 5, bar.y() + 4, w,
                          bar.height() - 8)
            if chip.x() > bar.x() + 4:
                path = QPainterPath()
                path.addRoundedRect(chip, 4, 4)
                back = QColor(Palette.BG_CARD)
                back.setAlphaF(0.88)
                p.fillPath(path, back)
                p.setPen(text)
                p.drawText(chip, Qt.AlignmentFlag.AlignCenter, label)
        p.end()
