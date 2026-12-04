"""Top-bar Muse Code (Meta) usage readouts."""

from __future__ import annotations

import time
from datetime import datetime

from app import muse_usage
from app.claude_usage import format_since
from app.widgets.ornaments import UsagePillBadge


def format_clock(when: float, now: float | None = None) -> str:
    """"13:05" today, "03 Dec 13:05" on another day."""
    now = time.time() if now is None else now
    try:
        then = datetime.fromtimestamp(when)
        today = datetime.fromtimestamp(now).date()
    except (OverflowError, OSError, ValueError):
        return "an earlier poll"
    return f"{then:%H:%M}" if then.date() == today else f"{then:%d %b %H:%M}"


class MuseUsageBadge(UsagePillBadge):
    """One allowance window of the signed-in Muse account: the short
    rolling window, or (secondary) the weekly one."""

    _PROVIDER = "muse"

    def __init__(self, parent=None, *, secondary: bool = False):
        self._secondary = secondary
        super().__init__(parent)

    def _pick_limit(self, usage):
        return usage.secondary_limit if self._secondary else usage.limit

    def tracker_label(self) -> str | None:
        """Offer the primary picker entry while discovering account limits."""
        if self._limit is not None:
            return "Muse weekly usage" if self._secondary else "Muse usage"
        if self._usage is None and not self._secondary:
            return "Muse usage"
        return None

    def has_reading(self) -> bool:
        """Has any usage reading reached this pill yet?"""
        return self._usage is not None

    def has_content(self) -> bool:
        return self.tracker_label() is not None and super().has_content()

    def _loading_text(self) -> str:
        return "Muse usage, checking..."

    def _format_limit(self) -> str:
        return muse_usage.format_limit(self._limit, left=self._show_left)

    def _unreadable_text(self) -> str:
        return "Muse usage unreadable, click to refresh"

    def _build_tooltip(self) -> str:
        if self._loading:
            return self._loading_tip("Reading Muse usage...")
        if self._limit is None and self._unreadable:
            return ("Muse usage could not be read.\n"
                    f"Last attempt failed: {self._unreadable}\n"
                    "Click to refresh.")
        if self._usage is None or self._limit is None:
            return "Muse usage"
        lines = ["Muse" + (f" ({self._usage.plan})" if self._usage.plan else ""),
                 muse_usage.format_limit(self._limit, left=self._show_left)]
        if self._limit.as_of is not None:
            lines.append(
                f"Read at {format_clock(self._limit.as_of)}: Muse sends "
                "no number until the first prompt in a new window")
        elif self._usage.quiet and not self._secondary:
            lines.append("Nothing used in this window yet")
        if self._usage.fetched_at:
            lines.append(
                f"Updated {format_since(time.time() - self._usage.fetched_at)}")
        lines.extend(self._failure_lines())
        lines.append("Click to refresh")
        return "\n".join(lines)
