"""Top-bar GPT (ChatGPT/Codex) usage readouts."""

from __future__ import annotations

import time

from app import codex_usage
from app.claude_usage import format_since
from app.widgets.ornaments import UsagePillBadge


class CodexUsageBadge(UsagePillBadge):
    """One window from the signed-in ChatGPT account, labelled GPT."""

    _PROVIDER = "codex"

    def __init__(self, parent=None, *, secondary: bool = False):
        self._secondary = secondary
        super().__init__(parent)

    def _pick_limit(self, usage):
        return usage.secondary_limit if self._secondary else usage.limit

    def tracker_label(self) -> str | None:
        """Offer the primary picker entry while discovering account limits."""
        if self._limit is not None:
            _, period = self._limit.window_labels()
            other = self._usage.limit if self._secondary and self._usage else None
            if other is not None and other.window_labels()[1] == period:
                period = ""     # two windows of one length: keep them apart
            if period:
                return f"Codex {period} usage"
            return "Codex secondary usage" if self._secondary else "Codex usage"
        if self._usage is None and not self._secondary:
            return "Codex usage"
        return None

    def has_reading(self) -> bool:
        """Has any usage reading reached this pill yet?"""
        return self._usage is not None

    def has_content(self) -> bool:
        return self.tracker_label() is not None and super().has_content()

    def _loading_text(self) -> str:
        return "GPT usage, checking..."

    def _format_limit(self) -> str:
        return codex_usage.format_limit(self._limit, left=self._show_left)

    def _unreadable_text(self) -> str:
        return "GPT usage unreadable, click to refresh"

    def _build_tooltip(self) -> str:
        if self._loading:
            return self._loading_tip("Reading GPT usage...")
        if self._limit is None and self._unreadable:
            return ("GPT usage could not be read.\n"
                    f"Last attempt failed: {self._unreadable}\nClick to refresh.")
        if self._usage is None or self._limit is None:
            return "GPT usage"
        lines = ["GPT" + (f" ({self._usage.plan})" if self._usage.plan else ""),
                 codex_usage.format_limit(self._limit, left=self._show_left)]
        if self._usage.fetched_at:
            lines.append(f"Updated {format_since(time.time() - self._usage.fetched_at)}")
        lines.extend(self._failure_lines())
        lines.append("Click to refresh")
        return "\n".join(lines)
