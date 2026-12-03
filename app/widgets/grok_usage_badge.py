"""Top-bar Grok (xAI) usage readouts."""

from __future__ import annotations

import time

from app import grok_usage
from app.claude_usage import format_since, pct_text
from app.widgets.ornaments import UsagePillBadge


class GrokUsageBadge(UsagePillBadge):
    """One window from the signed-in Grok account."""

    _PROVIDER = "grok"

    def __init__(self, parent=None, *, secondary: bool = False):
        self._secondary = secondary
        super().__init__(parent)

    def _pick_limit(self, usage):
        return usage.secondary_limit if self._secondary else usage.limit

    def tracker_label(self) -> str | None:
        """Offer the primary picker entry while discovering account limits."""
        if self._limit is not None:
            _short, period = self._limit.window_labels()
            other = self._usage.limit if self._secondary and self._usage else None
            if other is not None and other.window_labels()[1] == period:
                period = ""
            if period:
                return f"Grok {period} usage"
            return "Grok secondary usage" if self._secondary else "Grok usage"
        if self._usage is None and not self._secondary:
            return "Grok usage"
        return None

    def has_reading(self) -> bool:
        """Has any usage reading reached this pill yet?"""
        return self._usage is not None

    def has_content(self) -> bool:
        return self.tracker_label() is not None and super().has_content()

    def _loading_text(self) -> str:
        return "Grok usage, checking..."

    def _format_limit(self) -> str:
        return grok_usage.format_limit(self._limit, left=self._show_left)

    def _unreadable_text(self) -> str:
        # An expired token is the usual state after a break: only a running
        # Grok renews ~/.grok/auth.json (AI Hive never writes it), so a click
        # re-reads the same expired file. Name the thing that fixes it.
        if self._unreadable == "expired":
            return "Grok sign-in expired, start a Grok agent to renew"
        return "Grok usage unreadable, click to refresh"

    @staticmethod
    def _renew_line() -> str:
        """What AI Hive's own renewal (grok_usage RENEWAL) last did."""
        at, ok = grok_usage.last_renewal()
        if not at:
            return ""
        ago = format_since(time.time() - at)
        if ok:
            return f"\nAI Hive had Grok renew it {ago}."
        return (f"\nAI Hive asked Grok to renew it {ago}, without success. "
                "It asks again once an hour.")

    def _build_tooltip(self) -> str:
        if self._loading and self._load_error == "expired":
            return ("Reading Grok usage...\n"
                    "The Grok sign-in has expired. Starting any Grok agent "
                    "renews it (sign in again if Grok asks), and the number "
                    "shows up within seconds of that." + self._renew_line())
        if self._loading:
            return self._loading_tip("Reading Grok usage...")
        if self._limit is None and self._unreadable == "expired":
            return ("Grok usage could not be read.\n"
                    "The Grok sign-in has expired. Only Grok itself renews "
                    "it, so start any Grok agent (and sign in again if Grok "
                    "asks). The pill picks it up within seconds."
                    + self._renew_line() + "\nClick to check again now.")
        if self._limit is None and self._unreadable:
            return ("Grok usage could not be read.\n"
                    f"Last attempt failed: {self._unreadable}\n"
                    "Click to refresh.")
        if self._usage is None or self._limit is None:
            return "Grok usage"
        lines = ["Grok" + (f" ({self._usage.plan})" if self._usage.plan else ""),
                 grok_usage.format_limit(self._limit, left=self._show_left)]
        show_products = (not self._secondary) or self._usage.limit is None
        if show_products:
            for name, percent in self._usage.products:
                lines.append(f"{name}: {pct_text(percent, self._show_left)}")
        if self._usage.fetched_at:
            lines.append(
                f"Updated {format_since(time.time() - self._usage.fetched_at)}")
        lines.extend(self._failure_lines())
        if self._fail_error == "expired":
            # the sign-in ran out while AI Hive stayed open: the old number
            # stays, and only a running Grok renews the token
            lines.append("The Grok sign-in has expired. Start any Grok agent "
                         "to renew it." + self._renew_line())
        lines.append("Click to refresh")
        return "\n".join(lines)
