"""Read the signed-in Grok account's plan usage.

This is deliberately read-only. Grok owns ``~/.grok/auth.json`` and refreshes
its own tokens. AI Hive reads the current access token and asks the same
billing endpoint the Grok CLI uses
(``GET https://cli-chat-proxy.grok.com/v1/billing?format=credits``, plus the
unformatted ``/billing`` for a monthly allowance). A failed read is data, not
an exception, so a usage pill can say what happened without ever affecting
an agent.

WHAT COUNTS AS A NUMBER. ``creditUsagePercent`` is the plan's allowance for
the current period (weekly on SuperGrok, monthly on some plans), 0 to 100.
The server leaves it out until the first use in a period (measured: a
SuperGrok Lite week read 32% while used, and the next week, before any use,
came back with its period and no percent at all). So an omitted percent on
a unified-billing account whose stated period is running now reads as 0%
of that period (``_unused_period``), with a few minutes' grace on its
start for a local clock behind xAI's. Anywhere else it stays unread: no
period, a period that has ended, an account the credits figure doesn't
cover, or a monthly reply that failed and might have held a real number,
where painting 0% would be a guess. A monthly ``used`` only becomes a
percent when ``monthlyLimit`` is above zero. A limit of zero is "this plan
has no monthly allowance", not "nothing was used". Pay-as-you-go is a second
window, and only when its cap is above zero.

TOKEN HANDLING. The bearer token is re-read on every call. AI Hive never
refreshes it, never writes the auth file, and never logs or persists the
token. An expired ``expires_at`` returns ``error="expired"`` and sends no
request, the same rule as Claude's readout.

RENEWAL. Only Grok renews its token, and only while it runs, so after a
break with no Grok agent the pill had nothing to read until the user
started one. ``fetch(renew=True)`` (the app's poller only) then runs
``grok models`` once, hidden: the lightest command that makes an
authenticated call, so Grok's own refresher rewrites ``auth.json`` (one
model-list request, no prompt, no plan usage, about 1 s, and it leaves no
background service). At most once per ``RENEW_GAP_S``: a running Grok keeps
the token valid, so in ordinary use this never fires, and a refresh session
that has died too only prints "You are not authenticated" (measured: no
browser, no prompt), so retrying it often would gain nothing. AI Hive
still never touches the file itself.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .claude_usage import format_countdown, format_countdown_dh, pct_text

CREDITS_URL = "https://cli-chat-proxy.grok.com/v1/billing?format=credits"
MONTHLY_URL = "https://cli-chat-proxy.grok.com/v1/billing"
SETTINGS_URL = "https://cli-chat-proxy.grok.com/v1/settings"
_USER_AGENT = "ai-hive (grok-usage readout)"
_TOKEN_HEADER = "xai-grok-cli"


@dataclass(frozen=True)
class GrokLimit:
    """One usage window reported for the signed-in Grok account."""

    percent: float
    resets_at: float | None
    kind: str
    window_seconds: float | None = None

    def window_labels(self) -> tuple[str, str]:
        """Compact pill prefix and period name for the tracker menu."""
        if self.kind == "weekly":
            return "7d", "weekly"
        if self.kind == "monthly":
            return "Monthly", "monthly"
        if self.kind == "ondemand":
            return "PAYG", "pay-as-you-go"
        return "", ""


@dataclass(frozen=True)
class GrokUsage:
    limit: GrokLimit | None = None
    fetched_at: float = 0.0
    plan: str = ""
    error: str = ""
    secondary_limit: GrokLimit | None = None
    products: tuple[tuple[str, float], ...] = ()

    @property
    def limits(self) -> tuple[GrokLimit, ...]:
        return tuple(limit for limit in (self.limit, self.secondary_limit)
                     if limit is not None)

    @property
    def ok(self) -> bool:
        return bool(self.limits) and not self.error


def auth_path(home: str = "") -> Path:
    """Grok CLI's local login file (never written by AI Hive). `home` is an
    account's own GROK_HOME (app/accounts.py), which no GROK_AUTH_PATH of
    AI Hive's own environment may redirect."""
    if home:
        return Path(home) / "auth.json"
    configured = os.environ.get("GROK_AUTH_PATH", "").strip()
    if configured:
        return Path(configured).expanduser()
    home = os.environ.get("GROK_HOME", "").strip()
    root = Path(home).expanduser() if home else Path.home() / ".grok"
    return root / "auth.json"


def _read_json(path: Path) -> dict:
    with open(path, "r", encoding="utf-8-sig") as fh:
        data = json.load(fh)
    return data if isinstance(data, dict) else {}


def _timestamp(value) -> float | None:
    """Epoch seconds from an RFC 3339 string. Never raises.

    Grok writes fractional seconds out to nanoseconds (``...426236900Z``).
    ``datetime.fromisoformat`` accepts at most microseconds, so the extra
    digits are dropped before parsing.
    """
    if not isinstance(value, str) or not value:
        return None
    text = value.strip().replace("Z", "+00:00").replace("z", "+00:00")
    if "." in text:
        head, frac = text.split(".", 1)
        digits = []
        rest = ""
        for i, ch in enumerate(frac):
            if ch.isdigit() and len(digits) < 6:
                digits.append(ch)
            elif ch.isdigit():
                continue
            else:
                rest = frac[i:]
                break
        text = f"{head}.{''.join(digits)}{rest}" if digits else f"{head}{rest}"
    try:
        return datetime.fromisoformat(text).timestamp()
    except (ValueError, OSError, OverflowError):
        return None


def _expired(entry: dict, now: float) -> bool:
    expires = _timestamp(entry.get("expires_at") or entry.get("expiresAt"))
    return expires is not None and expires <= now


def _credentials(home: str = "") -> tuple[str, str, str, str]:
    """Return token, user id, email and a safe error code. Never raises."""
    try:
        auth = _read_json(auth_path(home))
    except (OSError, ValueError):
        return "", "", "", "no-auth"
    entries = [v for v in auth.values()
               if isinstance(v, dict) and isinstance(v.get("key"), str)
               and v["key"]]
    if not entries:
        return "", "", "", "no-auth"
    now = time.time()
    live = [entry for entry in entries if not _expired(entry, now)]
    if not live:
        return "", "", "", "expired"
    entry = live[0]
    user_id = entry.get("user_id") or entry.get("userId") or ""
    email = entry.get("email") or ""
    return (entry["key"],
            user_id if isinstance(user_id, str) else "",
            email if isinstance(email, str) else "",
            "")


def _client_version() -> str:
    """The installed Grok CLI's version, or "" when it cannot be read."""
    try:
        data = _read_json(auth_path().parent / "version.json")
    except (OSError, ValueError):
        return ""
    version = data.get("version") or data.get("stable_version") or ""
    return version if isinstance(version, str) else ""


def _number(value) -> bool:
    try:
        return (type(value) in (int, float) and math.isfinite(value))
    except OverflowError:
        return False


def _percent(value) -> float | None:
    """A 0..100 usage figure, or None when the field was not reported."""
    if not _number(value) or value < 0:
        return None
    return max(0.0, min(100.0, float(value)))


def _cents(value) -> float | None:
    """A ``Cent`` magnitude (``{"val": n}``). An empty object is zero.

    Bought credits arrive as negative cents. The magnitude is what a cap
    and a spend compare.
    """
    if value is None:
        return None
    if isinstance(value, dict):
        if "val" not in value or value["val"] is None:
            return 0.0
        value = value["val"]
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            return None
    if not _number(value):
        return None
    return abs(float(value))


def _config(payload) -> dict:
    if not isinstance(payload, dict):
        return {}
    config = payload.get("config", payload)
    return config if isinstance(config, dict) else {}


def _period_kind(period: dict) -> str:
    raw = str(period.get("type") or "").upper()
    if "WEEKLY" in raw:
        return "weekly"
    if "MONTHLY" in raw:
        return "monthly"
    return ""


def _product_name(raw: str) -> str:
    """``GrokBuild`` and ``PRODUCT_GROK_BUILD`` both read as "Grok Build"."""
    name = raw.strip()
    if name.startswith("PRODUCT_"):
        name = name[len("PRODUCT_"):]
    if not name or name.upper() == "UNSPECIFIED":
        return ""
    if "_" in name:
        return " ".join(part.capitalize() for part in name.split("_") if part)
    out = []
    for i, ch in enumerate(name):
        if i and ch.isupper() and not name[i - 1].isupper():
            out.append(" ")
        out.append(ch)
    return "".join(out)


def _allowance(config: dict) -> GrokLimit | None:
    """The plan allowance in ``config``, or None when it reports no percent."""
    if not config:
        return None
    period = config.get("currentPeriod")
    period = period if isinstance(period, dict) else {}
    kind = _period_kind(period)
    reset = (_timestamp(period.get("end"))
             or _timestamp(config.get("billingPeriodEnd")))
    start = (_timestamp(period.get("start"))
             or _timestamp(config.get("billingPeriodStart")))
    percent = _percent(config.get("creditUsagePercent"))
    if percent is None:
        limit = _cents(config.get("monthlyLimit"))
        used = _cents(config.get("used"))
        if limit is not None and limit > 0 and used is not None:
            percent = max(0.0, min(100.0, used / limit * 100.0))
            kind = kind or "monthly"
            reset = reset or _timestamp(config.get("billingPeriodEnd"))
    if percent is None:
        return None
    if start is not None and reset is not None and reset > start:
        seconds = reset - start
    elif kind == "weekly":
        seconds = 7 * 86400.0
    elif kind == "monthly":
        seconds = 30 * 86400.0
    else:
        seconds = None
    return GrokLimit(percent=percent, resets_at=reset, kind=kind,
                     window_seconds=seconds)


# how far a local clock may run behind xAI's and still count a period that
# just started as running (_unused_period)
CLOCK_SKEW_S = 300.0


def _unused_period(config: dict, now: float) -> GrokLimit | None:
    """0% of the current period when the credits reply states a running
    period and leaves the percent out (WHAT COUNTS AS A NUMBER). The dates
    fall back to the billing period, as in `_allowance`."""
    if not config or config.get("isUnifiedBillingUser") is not True:
        return None
    if _percent(config.get("creditUsagePercent")) is not None:
        return None
    period = config.get("currentPeriod")
    if not isinstance(period, dict):
        return None
    kind = _period_kind(period)
    start = (_timestamp(period.get("start"))
             or _timestamp(config.get("billingPeriodStart")))
    end = (_timestamp(period.get("end"))
           or _timestamp(config.get("billingPeriodEnd")))
    if (not kind or start is None or end is None
            or not start - CLOCK_SKEW_S <= now < end):
        return None
    return GrokLimit(percent=0.0, resets_at=end, kind=kind,
                     window_seconds=end - start if end > start else None)


def _ondemand(config: dict) -> GrokLimit | None:
    """Pay-as-you-go, only when the account has a cap above zero."""
    cap = _cents(config.get("onDemandCap"))
    if cap is None or cap <= 0:
        return None
    used = _cents(config.get("onDemandUsed"))
    if used is None:
        used = 0.0
    return GrokLimit(percent=max(0.0, min(100.0, used / cap * 100.0)),
                     resets_at=_timestamp(config.get("billingPeriodEnd")),
                     kind="ondemand", window_seconds=30 * 86400.0)


def _products(config: dict) -> tuple[tuple[str, float], ...]:
    raw = config.get("productUsage")
    if not isinstance(raw, list):
        return ()
    out = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = _product_name(str(item.get("product") or ""))
        percent = _percent(item.get("usagePercent"))
        if name and percent is not None:
            out.append((name, percent))
    return tuple(out)


def parse_billing(credits, monthly=None, plan: str = "",
                  now: float | None = None,
                  monthly_failed: bool = False) -> GrokUsage:
    """The plan window, and a second window when the account reports one.

    ``credits`` is the ``?format=credits`` body. ``monthly`` is the plain
    ``/billing`` body. Either may be missing. ``monthly_failed`` says the
    monthly request failed: its allowance is then unknown, not absent, so
    an unused week can't stand in for it.
    """
    now = time.time() if now is None else now
    credits_cfg = _config(credits)
    monthly_cfg = _config(monthly)
    primary = _allowance(credits_cfg)
    other = _allowance(monthly_cfg)
    if primary is None:
        primary = other or (None if monthly_failed
                            else _unused_period(credits_cfg, now))
        other = None
    elif other is not None and other.kind == primary.kind:
        other = None
    secondary = _ondemand(credits_cfg) or _ondemand(monthly_cfg) or other
    products = _products(credits_cfg)
    if primary is None and secondary is None:
        return GrokUsage(fetched_at=now, plan=plan, error="no-limits")
    return GrokUsage(limit=primary, secondary_limit=secondary, fetched_at=now,
                     plan=plan, products=products)


def _get(url: str, token: str, user_id: str, email: str,
         timeout: float) -> tuple[dict | None, str]:
    """GET one billing URL. Never raises. ``(None, error)`` on failure."""
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "x-xai-token-auth": _TOKEN_HEADER,
        "User-Agent": _USER_AGENT,
    }
    version = _client_version()
    if version:
        headers["x-grok-client-version"] = version
    if user_id:
        headers["x-userid"] = user_id
    if email:
        headers["x-email"] = email
    try:
        with urllib.request.urlopen(
                urllib.request.Request(url, headers=headers),
                timeout=timeout) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as exc:
        return None, f"http {exc.code}"
    except (urllib.error.URLError, OSError, ValueError, TimeoutError) as exc:
        return None, type(exc).__name__.lower()
    return payload if isinstance(payload, dict) else {}, ""


def _plan_name(settings: dict | None) -> str:
    if not isinstance(settings, dict):
        return ""
    name = (settings.get("subscription_tier_display")
            or settings.get("subscription_tier") or "")
    return name.strip() if isinstance(name, str) else ""


RENEW_GAP_S = 3600.0
RENEW_TIMEOUT_S = 30.0
RENEW_MISS_GAP_S = 60.0
_renew_lock = threading.Lock()
# "at" is wall time, for the tooltip; "mono" is what the cooldown measures,
# so a clock set backwards cannot park the renewal for hours. "missed" is
# the last time grok could not be started at all.
_renew_state = {"at": 0.0, "mono": None, "ok": None, "missed": None}


def last_renewal() -> tuple[float, bool | None]:
    """When AI Hive last asked Grok to renew its sign-in, and whether the
    token was valid afterwards. ``(0.0, None)`` when it never has."""
    with _renew_lock:
        return _renew_state["at"], _renew_state["ok"]


def _renew_env() -> dict:
    """The environment for the renewal. The child runs in Grok's own folder,
    so a relative GROK_AUTH_PATH or GROK_HOME is made absolute first:
    otherwise Grok would renew a different file from the one read here."""
    env = dict(os.environ)
    for var in ("GROK_AUTH_PATH", "GROK_HOME"):
        value = env.get(var, "").strip()
        if value:
            env[var] = str(Path(value).expanduser().absolute())
    return env


def _renew_exe() -> str:
    """The grok to run for a renewal nobody asked for: Grok's own install
    first, then the absolute PATH folders. Never AI Hive's working folder
    or a relative PATH entry: Windows' ``which`` looks in the working
    folder first, and that folder may be a project the user has not
    vetted. "" when there is none."""
    from . import providers

    for guess in providers.PROVIDERS["grok"].fallback_paths:
        path = os.path.expandvars(guess)
        if os.path.isfile(path):
            return path
    name = "grok.exe" if os.name == "nt" else "grok"
    try:
        here = os.path.normcase(os.path.abspath(os.getcwd()))
    except OSError:
        here = ""
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        folder = folder.strip().strip('"')
        if not folder or not os.path.isabs(folder):
            continue
        if os.path.normcase(os.path.abspath(folder)) == here:
            continue
        path = os.path.join(folder, name)
        if os.path.isfile(path):
            return path
    return ""


def _run_grok_models(timeout: float) -> bool:
    """Run ``grok models`` hidden. Its output is not read: only its side
    effect, Grok rewriting its own ``auth.json``, matters. False when grok
    could not be started. Never raises.

    The child goes in a kill-on-close Job Object (``WinJob``), so a timeout
    and AI Hive exiting mid-run both end its whole tree."""
    exe = _renew_exe()
    if not exe:
        return False
    folder = auth_path().parent
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW",
                                          0x08000000)
    try:
        proc = subprocess.Popen(
            [exe, "models"], stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            cwd=str(folder) if folder.is_dir() else None,
            env=_renew_env(), **kwargs)
    except (OSError, ValueError):
        return False
    job = None
    if os.name == "nt":
        from .process_worker import WinJob
        job = WinJob()
        job.assign(proc.pid)
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        if job is None or not job.terminate_tree():
            proc.kill()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
    finally:
        if job is not None:
            job.close()
    return True


# the test suite swaps this for a stub, so it never starts a real grok
_renew_runner = _run_grok_models


def _renew_if_due() -> bool:
    """Ask Grok to renew an expired token, at most once per RENEW_GAP_S
    after a launch that happened. True when it ran (the caller re-reads the
    credentials). A grok that could not start costs no cooldown, so one
    installed meanwhile is tried on the next poll."""
    mono = time.monotonic()
    with _renew_lock:
        last, missed = _renew_state["mono"], _renew_state.get("missed")
        if last is not None and mono - last < RENEW_GAP_S:
            return False
        # the expired file is re-read every 2 s: look for grok once a minute
        if missed is not None and mono - missed < RENEW_MISS_GAP_S:
            return False
    if not _renew_runner(RENEW_TIMEOUT_S):
        with _renew_lock:
            _renew_state["missed"] = mono
        return False
    ok = _credentials()[3] == ""
    with _renew_lock:
        _renew_state.update(at=time.time(), mono=mono, ok=ok)
    return True


def fetch(timeout: float = 6.0, renew: bool = False) -> GrokUsage:
    """Fetch the current Grok plan usage. Never raises.

    ``renew`` lets an expired token be renewed by running Grok (see
    RENEWAL in the module docstring). Only the app's poller passes it."""
    token, user_id, email, error = _credentials()
    if error == "expired" and renew and _renew_if_due():
        token, user_id, email, error = _credentials()
    now = time.time()
    if error:
        return GrokUsage(fetched_at=now, error=error)
    credits, credits_err = _get(CREDITS_URL, token, user_id, email, timeout)
    monthly, monthly_err = _get(MONTHLY_URL, token, user_id, email, timeout)
    if credits is None and monthly is None:
        return GrokUsage(fetched_at=now, error=credits_err or monthly_err)
    settings, _settings_err = _get(SETTINGS_URL, token, user_id, email, timeout)
    reading = parse_billing(credits or {}, monthly or {}, _plan_name(settings),
                            now, monthly_failed=monthly is None)
    if not reading.ok and (credits_err or monthly_err):
        return GrokUsage(fetched_at=now, plan=reading.plan,
                         error=credits_err or monthly_err)
    return reading


def format_limit(limit: GrokLimit, now: float | None = None,
                 left: bool = False) -> str:
    """Badge text: "7d Grok 8% used, resets in 6d9h on 07 Dec at 12:42"."""
    now = time.time() if now is None else now
    head = ("limit reached" if limit.percent >= 100.0
            else f"Grok {pct_text(limit.percent, left)}")
    short, _period = limit.window_labels()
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
        return head
    if until_reset >= 86400:
        return (f"{head}, resets in {format_countdown_dh(until_reset)}"
                f" on {reset:%d %b at %H:%M}")
    return f"{head}, resets in {format_countdown(until_reset)} at {reset:%H:%M}"


def fetch_account(home: str, timeout: float = 6.0) -> GrokUsage:
    """`fetch` for an extra account's own GROK_HOME (app/accounts.py), read
    by Accounts and Integrations. Kept apart from `fetch`, the top bar's
    reading of the main login: nothing here ever starts Grok for an
    account's token. Never raises."""
    token, user_id, email, error = _credentials(home)
    now = time.time()
    if error:
        return GrokUsage(fetched_at=now, error=error)
    credits, credits_err = _get(CREDITS_URL, token, user_id, email, timeout)
    monthly, monthly_err = _get(MONTHLY_URL, token, user_id, email, timeout)
    if credits is None and monthly is None:
        return GrokUsage(fetched_at=now, error=credits_err or monthly_err)
    settings, _settings_err = _get(SETTINGS_URL, token, user_id, email, timeout)
    reading = parse_billing(credits or {}, monthly or {}, _plan_name(settings),
                            now, monthly_failed=monthly is None)
    if not reading.ok and (credits_err or monthly_err):
        return GrokUsage(fetched_at=now, plan=reading.plan,
                         error=credits_err or monthly_err)
    return reading
