"""Read the signed-in ChatGPT/Codex account's plan usage.

This is deliberately read-only: Codex owns ``~/.codex/auth.json`` and refreshes
its own tokens.  AI Hive only reads the current access token and asks the same
account endpoint the Codex clients use.  A failed read is represented as data
rather than an exception so a usage pill can say what happened without ever
affecting an agent.
"""

from __future__ import annotations

import json
import math
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .claude_usage import format_countdown, format_countdown_dh, pct_text

USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
_USER_AGENT = "ai-hive (codex-usage readout)"


@dataclass(frozen=True)
class CodexLimit:
    """One usage window reported by the ChatGPT/Codex account."""

    percent: float
    resets_at: float | None
    window_seconds: float | None = None

    def window_labels(self) -> tuple[str, str]:
        """Compact pill prefix and period name for the tracker menu."""
        seconds = self.window_seconds
        if seconds is None:
            return "", ""
        if seconds == 5 * 3600:
            return "5h", "5-hour"
        if seconds == 7 * 86400:
            return "7d", "weekly"
        if seconds in (28 * 86400, 29 * 86400, 30 * 86400, 31 * 86400):
            return "Monthly", "monthly"
        label = (format_countdown_dh(seconds) if seconds >= 86400
                 else format_countdown(seconds))
        return label, label


@dataclass(frozen=True)
class CodexUsage:
    limit: CodexLimit | None = None
    fetched_at: float = 0.0
    plan: str = ""
    error: str = ""
    secondary_limit: CodexLimit | None = None

    @property
    def limits(self) -> tuple[CodexLimit, ...]:
        return tuple(limit for limit in (self.limit, self.secondary_limit)
                     if limit is not None)

    @property
    def ok(self) -> bool:
        return bool(self.limits) and not self.error


def auth_path(home: str = "") -> Path:
    """Codex CLI's local login file (never written by AI Hive). `home` is an
    account's own CODEX_HOME (app/accounts.py)."""
    import os
    configured = home or os.environ.get("CODEX_HOME", "").strip()
    return (Path(configured).expanduser() / "auth.json" if configured
            else Path.home() / ".codex" / "auth.json")


def _read_json(path: Path) -> dict:
    with open(path, "r", encoding="utf-8-sig") as fh:
        data = json.load(fh)
    return data if isinstance(data, dict) else {}


def _credentials(home: str = "") -> tuple[str, str, str]:
    """Return access token, account id and a safe error code; never raise."""
    try:
        auth = _read_json(auth_path(home))
    except (OSError, ValueError):
        return "", "", "no-auth"
    tokens = auth.get("tokens")
    if not isinstance(tokens, dict):
        return "", "", "no-auth"
    token = tokens.get("access_token") or tokens.get("accessToken") or ""
    if not isinstance(token, str) or not token:
        return "", "", "no-auth"
    account_id = (tokens.get("account_id") or tokens.get("accountId")
                  or auth.get("account_id") or "")
    return token, str(account_id), ""


def _number(value) -> bool:
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:   # a JSON integer too large for a float
        return False


def _timestamp(value) -> float | None:
    if _number(value):
        value = float(value)
        return value / 1000.0 if value > 10_000_000_000 else value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except (ValueError, OSError, OverflowError):
            return None     # malformed, or a local time Windows can't convert
    return None


def _parse_window(window, now: float) -> CodexLimit | None:
    if not isinstance(window, dict):
        return None
    used = window.get("used_percent")
    if not _number(used):
        remaining = window.get("remaining_percent")
        if _number(remaining):
            used = 100.0 - float(remaining)
    if not _number(used):
        return None
    reset = _timestamp(window.get("reset_at") or window.get("resets_at"))
    if reset is None and _number(window.get("reset_after_seconds")):
        reset = now + float(window["reset_after_seconds"])
    if reset is not None:
        try:
            datetime.fromtimestamp(reset)
        except (OverflowError, OSError, ValueError):
            # unrepresentable: the pill and the poller's reset timer would
            # both fail on it, so the reset is unknown and the number stays
            reset = None
    seconds = window.get("limit_window_seconds") or window.get("window_seconds")
    return CodexLimit(percent=max(0.0, min(100.0, float(used))), resets_at=reset,
                      window_seconds=float(seconds) if _number(seconds) and seconds > 0 else None)


def parse_usage(payload: dict, now: float | None = None) -> CodexUsage:
    """Read the plan and each reported window from the account response."""
    now = time.time() if now is None else now
    if not isinstance(payload, dict):
        return CodexUsage(fetched_at=now, error="no-limits")
    rate = payload.get("rate_limit") or payload.get("rateLimit") or payload
    if not isinstance(rate, dict):
        rate = {}
    primary = _parse_window(rate.get("primary_window") or rate.get("primaryWindow"), now)
    secondary = _parse_window(
        rate.get("secondary_window") or rate.get("secondaryWindow"), now)
    plan = payload.get("plan_type") or payload.get("planType") or ""
    return CodexUsage(limit=primary, secondary_limit=secondary, fetched_at=now,
                      plan=str(plan), error="" if primary or secondary else "no-limits")


def fetch(timeout: float = 6.0, home: str = "") -> CodexUsage:
    """Fetch the current ChatGPT/Codex usage windows. Never raises."""
    token, account_id, error = _credentials(home)
    now = time.time()
    if error:
        return CodexUsage(fetched_at=now, error=error)
    headers = {"Authorization": f"Bearer {token}", "User-Agent": _USER_AGENT}
    if account_id:
        headers["chatgpt-account-id"] = account_id
    try:
        with urllib.request.urlopen(urllib.request.Request(USAGE_URL, headers=headers),
                                    timeout=timeout) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as exc:
        return CodexUsage(fetched_at=now, error=f"http {exc.code}")
    except (urllib.error.URLError, OSError, ValueError, TimeoutError) as exc:
        return CodexUsage(fetched_at=now, error=type(exc).__name__.lower())
    return parse_usage(payload, now)


def format_limit(limit: CodexLimit, now: float | None = None,
                 left: bool = False) -> str:
    now = time.time() if now is None else now
    head = ("limit reached" if limit.percent >= 100.0
            else f"GPT {pct_text(limit.percent, left)}")
    short, _ = limit.window_labels()
    if short:
        head = f"{short} {head}"
    if limit.resets_at is None:
        return head
    until_reset = limit.resets_at - now
    if until_reset <= 0:
        return f"{head}, resets now"
    try:
        reset = datetime.fromtimestamp(limit.resets_at)
    except (OverflowError, OSError, ValueError):
        return head     # a reset the platform can't represent: show the number
    if until_reset >= 86400:
        return (f"{head}, resets in {format_countdown_dh(until_reset)}"
                f" on {reset:%d %b at %H:%M}")
    return f"{head}, resets in {format_countdown(until_reset)} at {reset:%H:%M}"
