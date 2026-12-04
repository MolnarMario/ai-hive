"""Read the signed-in Muse Code (Meta) account's subscription allowance.

Muse prints it itself: ``muse usage --json`` (muse 1.4.25) asks Meta for the
allowance with Muse's own login and runs no model turn. AI Hive runs the real
``muse-bin-<version>.exe`` (providers.resolve_muse) with no window, never the
``muse.cmd`` launcher, whose PowerShell would also start Muse's self-update.
It never reads or writes Muse's credentials. A failed read is data, not an
exception, so the pill can say what happened without touching an agent.

THE SHAPE (verified, muse 1.4.25)::

    {"schemaVersion": 1,
     "allowance": {"tier": "Muse Code Everyday Usage",
                   "window": {"usedPercent": 8, "resetsAtMs": ...},
                   "weekly": {"usedPercent": 2, "resetsAtMs": ...},
                   "asOfMs": ..., "source": "mint"},
     "reason": null, "hint": null}

``allowance`` is null with a ``reason`` (e.g. ``server_sent_no_usage``)
before the account has used anything in a new window. That one reads as 0%
of the rolling window with no reset time, since nothing has been used.
``window`` is the short rolling window; muse does not say how long it is, so
the pill gives it no length label. ``weekly`` is the 7-day one.

THE QUIET WINDOW. ``server_sent_no_usage`` drops the weekly window too,
although the week is not at 0%: muse has no number again until the first
prompt in the new short window (``muse usage`` itself only renews the login;
nothing short of a model turn brings the number back, and AI Hive never
spends one on a poll). So every reading with a weekly window is remembered
per login (``cache_path``, never in Muse's own folders), and a quiet reply
shows that weekly number until its stated reset, marked with when it was
read (``MuseLimit.as_of``). It is exact unless the account was used after
that reading and before the short window ran out: the count is the
subscription's, so a prompt anywhere (another machine, an IDE) makes the
next poll a full reading again, which replaces it.
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime

from .claude_usage import format_countdown, format_countdown_dh, pct_text


@dataclass(frozen=True)
class MuseLimit:
    """One allowance window of the signed-in Muse account."""

    percent: float
    resets_at: float | None
    kind: str           # "window" | "weekly"
    # when this number was read, set only on a weekly window carried over
    # from an earlier reading while muse sends none (THE QUIET WINDOW)
    as_of: float | None = None

    def window_labels(self) -> tuple[str, str]:
        """Compact pill prefix and period name for the tracker menu."""
        if self.kind == "weekly":
            return "7d", "weekly"
        return "", ""


@dataclass(frozen=True)
class MuseUsage:
    limit: MuseLimit | None = None
    fetched_at: float = 0.0
    plan: str = ""
    error: str = ""
    secondary_limit: MuseLimit | None = None
    # muse said nothing has been used in the current short window
    quiet: bool = False

    @property
    def limits(self) -> tuple[MuseLimit, ...]:
        return tuple(limit for limit in (self.limit, self.secondary_limit)
                     if limit is not None)

    @property
    def ok(self) -> bool:
        return bool(self.limits) and not self.error


def auth_path(config_home: str = "") -> str:
    """Muse's login file (never read or written by AI Hive; its presence
    only says whether there is a login to ask with). The launcher's rule:
    MUSE_AUTH_PATH, else <XDG_CONFIG_HOME or ~/.config>/muse/auth.json.
    `config_home` is an account's own XDG_CONFIG_HOME (app/accounts.py)."""
    if config_home:
        return os.path.join(config_home, "muse", "auth.json")
    configured = os.environ.get("MUSE_AUTH_PATH", "").strip()
    if configured:
        return os.path.expanduser(configured)
    config = (os.environ.get("XDG_CONFIG_HOME", "").strip()
              or os.path.join(os.path.expanduser("~"), ".config"))
    return os.path.join(config, "muse", "auth.json")


def _number(value) -> bool:
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _parse_window(window, kind: str) -> MuseLimit | None:
    if not isinstance(window, dict) or not _number(window.get("usedPercent")):
        return None
    reset = window.get("resetsAtMs")
    resets_at = float(reset) / 1000.0 if _number(reset) and reset > 0 else None
    if resets_at is not None:
        try:
            datetime.fromtimestamp(resets_at)
        except (OverflowError, OSError, ValueError):
            resets_at = None    # unrepresentable: the number still stands
    percent = max(0.0, min(100.0, float(window["usedPercent"])))
    return MuseLimit(percent=percent, resets_at=resets_at, kind=kind)


# muse's `reason` when the account has used nothing yet in the new window
NO_USAGE_YET = "server_sent_no_usage"


def parse_usage(payload, now: float | None = None) -> MuseUsage:
    """Read the tier and both windows from `muse usage --json`."""
    now = time.time() if now is None else now
    if not isinstance(payload, dict):
        return MuseUsage(fetched_at=now, error="no-limits")
    allowance = payload.get("allowance")
    if not isinstance(allowance, dict):
        reason = payload.get("reason")
        if reason == NO_USAGE_YET:
            # a healthy account that has used nothing in this window: a
            # number (0%), not a failed read the pill would call unreadable
            return MuseUsage(limit=MuseLimit(percent=0.0, resets_at=None,
                                             kind="window"),
                             fetched_at=now, quiet=True)
        return MuseUsage(fetched_at=now, error=(
            str(reason) if isinstance(reason, str) and reason
            else "no-limits"))
    primary = _parse_window(allowance.get("window"), "window")
    weekly = _parse_window(allowance.get("weekly"), "weekly")
    tier = allowance.get("tier")
    return MuseUsage(limit=primary, secondary_limit=weekly, fetched_at=now,
                     plan=tier if isinstance(tier, str) else "",
                     error="" if primary or weekly else "no-limits")


def cache_path() -> str:
    """AI Hive's own memory of the last weekly reading per Muse login."""
    base = (os.environ.get("LOCALAPPDATA", "").strip()
            or os.path.join(os.path.expanduser("~"), "AppData", "Local"))
    return os.path.join(base, "AIHive", "usage", "muse.json")


_cache_lock = threading.Lock()   # the bar's poll and the accounts dialog


def _cache_key(config_home: str) -> str:
    """The login folder the real muse-bin reads: XDG_CONFIG_HOME's muse
    folder. It ignores MUSE_AUTH_PATH (only the launcher reads that), so
    keying by `auth_path` could file one login's week under another."""
    config = (config_home or os.environ.get("XDG_CONFIG_HOME", "").strip()
              or os.path.join(os.path.expanduser("~"), ".config"))
    return os.path.normcase(os.path.abspath(os.path.join(config, "muse")))


def _read_cache() -> dict:
    try:
        with open(cache_path(), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _remember(config_home: str, usage: MuseUsage) -> None:
    """Keep a full reading's weekly window for the quiet replies after it.
    A weekly window with no reset can't be carried (nothing says when it
    ends), so it clears the older one instead of letting it come back. A
    reading older than the kept one (the bar and the Accounts dialog poll
    the same login) changes nothing. A failed write only costs the
    carry-over, never the reading."""
    weekly = usage.secondary_limit
    # with no reset, the entry keeps only its time: a record that the
    # older number is superseded, so an older poll landing later can't
    # bring it back either
    entry = {"at": usage.fetched_at}
    if weekly is not None and weekly.resets_at is not None:
        entry.update(percent=weekly.percent, resets_at=weekly.resets_at,
                     plan=usage.plan)
    path = cache_path()
    key = _cache_key(config_home)
    with _cache_lock:
        data = _read_cache()
        kept = data.get(key)
        if (isinstance(kept, dict) and _number(kept.get("at"))
                and kept["at"] > usage.fetched_at):
            return
        data[key] = entry
        tmp = f"{path}.tmp{os.getpid()}.{threading.get_ident()}"
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=1)
            os.replace(tmp, path)
        except OSError:
            try:
                os.remove(tmp)
            except OSError:
                pass


def _remembered(config_home: str, now: float) -> tuple[MuseLimit, str] | None:
    """The weekly window a quiet reply leaves out, with its plan, while its
    reset is still ahead. Past the reset the week is a new one whose usage
    is unknown, so there is nothing to show rather than a guess."""
    with _cache_lock:
        entry = _read_cache().get(_cache_key(config_home))
    if not isinstance(entry, dict):
        return None
    pct, reset, at = (entry.get("percent"), entry.get("resets_at"),
                      entry.get("at"))
    if not (_number(pct) and _number(reset) and _number(at)):
        return None
    if reset <= now or at > now:
        return None
    try:
        datetime.fromtimestamp(reset)    # 1e308 would break the reset poll
    except (OverflowError, OSError, ValueError):
        return None
    plan = entry.get("plan")
    return (MuseLimit(percent=max(0.0, min(100.0, float(pct))),
                      resets_at=float(reset), kind="weekly", as_of=float(at)),
            plan if isinstance(plan, str) else "")


def with_memory(usage: MuseUsage, config_home: str = "") -> MuseUsage:
    """A full reading is remembered; a quiet one gets the remembered weekly
    window back (THE QUIET WINDOW). Anything else passes through."""
    if usage.secondary_limit is not None and not usage.error:
        _remember(config_home, usage)
        return usage
    if not usage.quiet:
        return usage
    # the reset is judged now, not at the poll's start: a poll that began
    # just before the weekly reset must not bring back the old week
    kept = _remembered(config_home, max(usage.fetched_at, time.time()))
    if kept is None:
        return usage
    weekly, plan = kept
    return MuseUsage(limit=usage.limit, secondary_limit=weekly,
                     fetched_at=usage.fetched_at, plan=usage.plan or plan,
                     quiet=True)


def _run_usage(exe: str, timeout: float, env: dict | None = None) -> str:
    """stdout of `muse usage --json`, "" when it failed. CREATE_NO_WINDOW:
    the poll must never flash a console over the desktop."""
    import subprocess
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW",
                                          0x08000000)
    if env is not None:
        kwargs["env"] = env
    res = subprocess.run([exe, "usage", "--json"], capture_output=True,
                         text=True, encoding="utf-8", errors="replace",
                         stdin=subprocess.DEVNULL, timeout=timeout, **kwargs)
    return res.stdout if res.returncode == 0 else ""


def fetch(timeout: float = 15.0, config_home: str = "") -> MuseUsage:
    """Read the Muse allowance now (about a second). Never raises.
    `config_home` asks with an account's own login instead (the binary
    finds it through XDG_CONFIG_HOME, accounts.HOME_VAR)."""
    from . import providers
    now = time.time()
    if not os.path.isfile(auth_path(config_home)):
        return MuseUsage(fetched_at=now, error="no-auth")
    exe = providers.resolve_muse()
    # only the real binary: muse.cmd would run the launcher, and with it
    # Muse's self-update, on every poll
    if (not os.path.basename(exe).lower().startswith("muse-bin-")
            or not os.path.isfile(exe)):
        return MuseUsage(fetched_at=now, error="no-auth")
    try:
        env = ({**os.environ, "XDG_CONFIG_HOME": config_home}
               if config_home else None)
        out = _run_usage(exe, timeout, env)
    except Exception as exc:  # noqa: BLE001 - a failed read is data
        return MuseUsage(fetched_at=now, error=type(exc).__name__.lower())
    try:
        payload = json.loads(out) if out.strip() else None
    except ValueError:
        payload = None
    if payload is None:
        return MuseUsage(fetched_at=now, error="unreadable")
    return with_memory(parse_usage(payload, now), config_home)


def format_limit(limit: MuseLimit, now: float | None = None,
                 left: bool = False) -> str:
    now = time.time() if now is None else now
    head = ("limit reached" if limit.percent >= 100.0
            else f"Muse {pct_text(limit.percent, left)}")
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
        return head
    if until_reset >= 86400:
        return (f"{head}, resets in {format_countdown_dh(until_reset)}"
                f" on {reset:%d %b at %H:%M}")
    return f"{head}, resets in {format_countdown(until_reset)} at {reset:%H:%M}"
