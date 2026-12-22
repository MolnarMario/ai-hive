"""Token history: what the agents' CLIs used, per day, model and effort, and
what it would have cost at the providers' API list prices.

Read from the transcripts the CLIs already write, never from the network:

* Claude Code: every assistant record in <config dir>/projects/**.jsonl
  carries `message.usage` (uncached input, cache writes split 5 minute / 1
  hour, cache reads, output), the model and the effort it ran at. Claude
  writes one record per content block of a reply, all with the same message
  id and request id, so a reply counts once: the last record of each id
  wins (its output count is the final one). A forked conversation's file
  starts with a copy of its parent's replies, so a reply counts once
  across files too.
* Codex: a rollout file (<CODEX_HOME>/sessions/YYYY/MM/DD/*.jsonl, and
  archived_sessions) has `turn_context` records naming the model and effort
  and `token_count` events with a running `total_token_usage`. A turn's use
  is the step in that running total, so an event Codex repeats (it sends
  the same totals again when only the rate limits changed) adds nothing.
  OpenAI counts cached input inside `input_tokens`, and reasoning inside
  `output_tokens`.

Gemini (agy keeps a protobuf database), Grok and Muse keep no per-turn
token counts AI Hive can read, so they are not in this history.

WHERE. Only the main folders are read. An added account's folder links the
main folder's conversation folders (app/accounts.py), so reading the
account folders as well would count every conversation twice. The history
is therefore per provider, not per login.

COST is an estimate: tokens times the list price of the model in `PRICES`
(USD per million tokens, standard tier), as if the plan were billed per
token. A subscription is not billed this way; the number says what the
work was worth at API rates. A model missing from `PRICES` counts its
tokens and is reported as unpriced, never guessed.

CACHE. A file read once keeps its rows in `_FILE_CACHE` keyed by its size
and mtime, so reopening the view re-reads only the conversations that grew.
Call off the GUI thread: a first read of months of transcripts takes
seconds.

Qt-free, like app/providers.py.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime

# USD per million tokens: (input, cache write 5 min, cache write 1 h,
# cache read, output). Claude's cache writes are 1.25x and 2x input; its
# cache reads 0.1x input unless the model's own rate differs. OpenAI has no
# write surcharge, so both write columns are its input rate.
# Sources: Anthropic and OpenAI pricing pages, read 2026-12-10.
PRICES: dict[str, tuple[float, float, float, float, float]] = {
    # Claude
    "claude-fable-5-2": (8.00, 10.00, 16.00, 0.20, 40.00),
    "claude-mythos-5-2": (8.00, 10.00, 16.00, 0.20, 40.00),
    "claude-fable-5-1": (10.00, 12.50, 20.00, 1.00, 50.00),
    "claude-mythos-5-1": (10.00, 12.50, 20.00, 1.00, 50.00),
    "claude-fable-5": (10.00, 12.50, 20.00, 1.00, 50.00),
    "claude-opus-5-6": (4.00, 5.00, 8.00, 0.20, 20.00),
    "claude-opus-5-5": (4.00, 5.00, 8.00, 0.20, 20.00),
    "claude-opus-5": (5.00, 6.25, 10.00, 0.50, 25.00),
    "claude-opus-4-8": (5.00, 6.25, 10.00, 0.50, 25.00),
    "claude-opus-4-7": (5.00, 6.25, 10.00, 0.50, 25.00),
    "claude-opus-4-6": (5.00, 6.25, 10.00, 0.50, 25.00),
    "claude-opus-4-5": (5.00, 6.25, 10.00, 0.50, 25.00),
    "claude-sonnet-5-6": (2.00, 2.50, 4.00, 0.10, 10.00),
    "claude-sonnet-5-5": (2.00, 2.50, 4.00, 0.10, 10.00),
    "claude-sonnet-5": (2.00, 2.50, 4.00, 0.20, 10.00),
    "claude-sonnet-4-6": (3.00, 3.75, 6.00, 0.30, 15.00),
    "claude-sonnet-4-5": (3.00, 3.75, 6.00, 0.30, 15.00),
    "claude-haiku-5-5": (0.10, 0.125, 0.20, 0.01, 0.50),
    "claude-haiku-4-5": (1.00, 1.25, 2.00, 0.10, 5.00),
    # OpenAI
    "gpt-6.2-astra": (8.00, 8.00, 8.00, 0.40, 40.00),
    "gpt-6.2-sol": (2.00, 2.00, 2.00, 0.10, 10.00),
    "gpt-6.1-sol": (2.00, 2.00, 2.00, 0.10, 10.00),
    "gpt-6.1-terra": (1.00, 1.00, 1.00, 0.05, 5.00),
    "gpt-6-astra": (10.00, 10.00, 10.00, 1.00, 50.00),
    "gpt-6-sol": (2.00, 2.00, 2.00, 0.20, 10.00),
    "gpt-6-luna": (0.10, 0.10, 0.10, 0.01, 0.50),
    "gpt-5.6-sol": (5.00, 5.00, 5.00, 0.50, 30.00),
    "gpt-5.6-terra": (2.00, 2.00, 2.00, 0.20, 12.00),
    "gpt-5.6-luna": (0.20, 0.20, 0.20, 0.02, 1.20),
    "gpt-5.5": (5.00, 5.00, 5.00, 0.50, 30.00),
    "gpt-5.4": (2.50, 2.50, 2.50, 0.25, 15.00),
    "gpt-5.4-mini": (0.75, 0.75, 0.75, 0.075, 4.50),
    "gpt-5.3-codex": (1.75, 1.75, 1.75, 0.175, 14.00),
    "gpt-5.2": (1.75, 1.75, 1.75, 0.175, 14.00),
    "gpt-5.1": (1.25, 1.25, 1.25, 0.125, 10.00),
    "gpt-5": (1.25, 1.25, 1.25, 0.125, 10.00),
    "gpt-5-mini": (0.25, 0.25, 0.25, 0.025, 2.00),
}

# the providers this history can read, in display order
PROVIDERS = ("claude", "openai")

# Anthropic's '-20251001' and OpenAI's '-2026-03-05' snapshot suffixes
_DATE_SUFFIX = re.compile(r"-(?:\d{8}|\d{4}-\d{2}-\d{2})$")
_CONTEXT_SUFFIX = re.compile(r"\[[^\]]*\]$")


def price_key(model: str) -> str:
    """The `PRICES` key for a model id as a CLI writes it:
    'claude-haiku-4-5-20251001' -> 'claude-haiku-4-5', 'claude-opus-5-5[1m]'
    -> 'claude-opus-5-5', 'openai/gpt-6.2-sol' -> 'gpt-6.2-sol'."""
    key = (model or "").strip().lower()
    key = _CONTEXT_SUFFIX.sub("", key)
    key = key.rsplit("/", 1)[-1]
    return _DATE_SUFFIX.sub("", key)


def price_of(model: str):
    return PRICES.get(price_key(model))


# token columns of one row, in this order everywhere below
COLUMNS = ("input", "cache_write", "cache_read", "output", "reasoning")


@dataclass(slots=True)
class Cell:
    """Tokens of one (day, provider, model, effort), and their cost."""

    input: int = 0          # uncached input
    cache_write: int = 0
    cache_read: int = 0
    output: int = 0         # includes reasoning
    reasoning: int = 0
    turns: int = 0          # model requests: Claude replies, Codex steps
    cost: float = 0.0       # USD at list price; 0 when unpriced
    savings: float = 0.0    # what the cache reads saved against full input
    unpriced: int = 0       # tokens of a model PRICES does not know

    @property
    def tokens(self) -> int:
        return self.input + self.cache_write + self.cache_read + self.output

    def add(self, other: "Cell") -> None:
        self.input += other.input
        self.cache_write += other.cache_write
        self.cache_read += other.cache_read
        self.output += other.output
        self.reasoning += other.reasoning
        self.turns += other.turns
        self.cost += other.cost
        self.savings += other.savings
        self.unpriced += other.unpriced


def _cell(model: str, uncached: int, write_5m: int, write_1h: int,
          read: int, output: int, reasoning: int) -> Cell:
    cell = Cell(input=uncached, cache_write=write_5m + write_1h,
                cache_read=read, output=output, reasoning=reasoning, turns=1)
    price = price_of(model)
    if price is None:
        cell.unpriced = cell.tokens
        return cell
    p_in, p_w5, p_w1, p_read, p_out = price
    cell.cost = (uncached * p_in + write_5m * p_w5 + write_1h * p_w1
                 + read * p_read + output * p_out) / 1e6
    cell.savings = read * max(0.0, p_in - p_read) / 1e6
    return cell


def _text(value) -> str:
    """An id field as a string; anything else (a list, an object) as ""."""
    return value if isinstance(value, str) else ""


def _int(value) -> int:
    return value if isinstance(value, int) and value > 0 else 0


def _day(stamp) -> str:
    """'2026-12-10T14:31:03.375Z' -> the local calendar day '2026-12-10'."""
    if not isinstance(stamp, str) or len(stamp) < 10:
        return ""
    try:
        when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return stamp[:10]
    if when.tzinfo is not None:
        when = when.astimezone()
    return when.strftime("%Y-%m-%d")


# what a reader returns: {reply or step key: ((day, model, effort), Cell)}
FileRows = dict


def read_claude_file(path: str) -> dict | None:
    """The replies of one Claude transcript: {(message id, request id):
    ((day, model, effort), Cell)}. Kept per reply, not summed per file, so
    `read_history` can count a reply once across files: a forked
    conversation's file starts with a copy of the replies it was forked
    from. Never raises on a bad line."""
    replies: dict = {}
    try:
        fh = open(path, "r", encoding="utf-8", errors="replace")
    except OSError:
        return None      # not read: try again next scan
    with fh:
        for number, line in enumerate(fh):
            if '"usage"' not in line or '"assistant"' not in line:
                continue     # cheap prefilter before the JSON parse
            try:
                rec = json.loads(line)
            except ValueError:
                continue     # the last line while Claude is writing it
            if not isinstance(rec, dict) or rec.get("type") != "assistant":
                continue
            msg = rec.get("message")
            if not isinstance(msg, dict):
                continue
            model = msg.get("model")
            usage = msg.get("usage")
            if (not isinstance(model, str) or not model
                    or model.startswith("<") or not isinstance(usage, dict)):
                continue     # the <synthetic> model of a local message
            key = (_text(msg.get("id")) or _text(rec.get("uuid")),
                   _text(rec.get("requestId")))
            if not key[0]:
                key = ("", f"{path}:{number}")   # no id: its own reply
            replies[key] = (_day(rec.get("timestamp")), model,
                            str(rec.get("effort") or ""), usage)
    out: dict = {}
    for key, (day, model, effort, usage) in replies.items():
        if not day:
            continue
        writes = usage.get("cache_creation")
        total_write = _int(usage.get("cache_creation_input_tokens"))
        if isinstance(writes, dict):
            w1h = _int(writes.get("ephemeral_1h_input_tokens"))
            w5m = _int(writes.get("ephemeral_5m_input_tokens"))
            # a split that does not add up: the rest is the 5 minute kind
            w5m += max(0, total_write - w1h - w5m)
        else:
            w1h, w5m = 0, total_write
        details = usage.get("output_tokens_details")
        thinking = (_int(details.get("thinking_tokens"))
                    if isinstance(details, dict) else 0)
        cell = _cell(model, _int(usage.get("input_tokens")), w5m, w1h,
                     _int(usage.get("cache_read_input_tokens")),
                     _int(usage.get("output_tokens")), thinking)
        out[key] = ((day, model, effort), cell)
    return out


_TOTAL_KEYS = ("input_tokens", "cached_input_tokens", "output_tokens",
               "reasoning_output_tokens")


def read_codex_file(path: str) -> dict | None:
    """The usage steps of one Codex rollout file: {(stamp, running
    totals): ((day, model, effort), Cell)}, keyed like Claude's replies so
    a rollout that copies another's events counts them once. Never raises
    on a bad line."""
    rows: dict = {}
    model = effort = ""
    prev = None
    try:
        fh = open(path, "r", encoding="utf-8", errors="replace")
    except OSError:
        return None      # not read: try again next scan
    with fh:
        for line in fh:
            is_turn = '"turn_context"' in line
            if not is_turn and '"token_count"' not in line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            payload = rec.get("payload")
            if not isinstance(payload, dict):
                continue
            if rec.get("type") == "turn_context":
                model = str(payload.get("model") or model)
                effort = str(payload.get("effort") or "")
                if not effort:
                    mode = payload.get("collaboration_mode")
                    settings = (mode.get("settings")
                                if isinstance(mode, dict) else None)
                    if isinstance(settings, dict):
                        effort = str(settings.get("reasoning_effort") or "")
                continue
            if payload.get("type") != "token_count":
                continue
            info = payload.get("info")
            if not isinstance(info, dict):
                continue
            total = info.get("total_token_usage")
            if not isinstance(total, dict):
                continue
            now = tuple(_int(total.get(k)) for k in _TOTAL_KEYS)
            if prev is not None and now == prev:
                continue         # the same totals again: nothing was used
            if prev is not None and all(a >= b for a, b in zip(now, prev)):
                step = tuple(a - b for a, b in zip(now, prev))
            else:
                last = info.get("last_token_usage")
                step = (tuple(_int(last.get(k)) for k in _TOTAL_KEYS)
                        if isinstance(last, dict) else now)
            prev = now
            day = _day(rec.get("timestamp"))
            if not day or not model:
                continue
            inp, cached, out, reasoning = step
            cached = min(cached, inp)
            cell = _cell(model, inp - cached, 0, 0, cached, out, reasoning)
            rows[(str(rec.get("timestamp") or ""), now)] = (
                (day, model, effort), cell)
    return rows


# path -> (mtime_ns, size, FileRows)
_FILE_CACHE: dict = {}
_CACHE_LOCK = threading.Lock()


def _read_cached(path: str, reader) -> FileRows | None:
    """A file's rows, from the cache while its size and mtime hold. None
    when it could not be read (held by another process, gone, a cloud
    file that failed mid-read): never cached, so the next scan tries
    again."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    stamp = (st.st_mtime_ns, st.st_size)
    with _CACHE_LOCK:
        hit = _FILE_CACHE.get(path)
    if hit is not None and hit[:2] == stamp:
        return hit[2]
    try:
        rows = reader(path)
    except OSError:
        rows = None     # it opened, then failed (a cloud file): next scan
    if rows is None:
        return None     # a file another process holds is not cached empty
    with _CACHE_LOCK:
        _FILE_CACHE[path] = (*stamp, rows)
    return rows


def _files(root: str, since: float, pattern: str = ".jsonl"):
    """Every `pattern` file under `root` written since `since` (epoch)."""
    if not root or not os.path.isdir(root):
        return
    for folder, _dirs, names in os.walk(root):
        for name in names:
            if not name.endswith(pattern):
                continue
            path = os.path.join(folder, name)
            try:
                if os.path.getmtime(path) >= since:
                    yield path
            except OSError:
                continue


def claude_root() -> str:
    from . import transcripts
    return transcripts.projects_root()


def codex_roots() -> tuple:
    from . import transcripts
    home = transcripts.codex_home()
    return (os.path.join(home, "sessions"),
            os.path.join(home, "archived_sessions"))


@dataclass
class History:
    """Everything read for one period: (day, provider, model, effort) ->
    Cell, plus the days the period spans."""

    days: list = field(default_factory=list)          # 'YYYY-MM-DD', oldest first
    cells: dict = field(default_factory=dict)
    read_s: float = 0.0
    files: int = 0
    unreadable: int = 0     # files that could not be read: totals are partial

    def total(self, provider: str | None = None) -> Cell:
        out = Cell()
        for (_d, prov, _m, _e), cell in self.cells.items():
            if provider is None or prov == provider:
                out.add(cell)
        return out

    def by(self, what: str, provider: str | None = None) -> dict:
        """{(provider, name): Cell} for what in 'model', 'effort', 'day'."""
        index = {"day": 0, "model": 2, "effort": 3}[what]
        out: dict = {}
        for key, cell in self.cells.items():
            if provider is not None and key[1] != provider:
                continue
            out.setdefault((key[1], key[index]), Cell()).add(cell)
        return out

    def daily(self, provider: str | None = None) -> dict:
        """{day: {provider: Cell}} for every day of the period."""
        out = {d: {} for d in self.days}
        for (day, prov, _m, _e), cell in self.cells.items():
            if provider is not None and prov != provider:
                continue
            if day in out:
                out[day].setdefault(prov, Cell()).add(cell)
        return out

    def providers(self) -> list:
        seen = {key[1] for key in self.cells}
        return [p for p in PROVIDERS if p in seen]


def period_days(days: int, now: float | None = None) -> list:
    """The last `days` local calendar days, oldest first, today last.
    Counted in dates, not 86400 s steps, which skip or repeat a date
    across a clock change."""
    from datetime import date, timedelta
    now = time.time() if now is None else now
    today = date.fromtimestamp(now)
    return [(today - timedelta(days=back)).isoformat()
            for back in range(days - 1, -1, -1)]


def read_history(days: int, providers=PROVIDERS, now: float | None = None,
                 claude_dir: str | None = None,
                 codex_dirs: tuple | None = None) -> History:
    """The last `days` days of every provider in `providers`. Never raises:
    a file that can't be read is skipped."""
    started = time.monotonic()
    now = time.time() if now is None else now
    hist = History(days=period_days(days, now))
    first = hist.days[0] if hist.days else ""
    # a file last written before the period can hold nothing in it; a day
    # of slack covers the time zone of the record stamps
    since = time.mktime(time.strptime(first, "%Y-%m-%d")) - 86400 \
        if first else 0.0
    sources = []
    if "claude" in providers:
        sources.append(("claude", (claude_dir if claude_dir is not None
                                   else claude_root(),), read_claude_file))
    if "openai" in providers:
        sources.append(("openai", codex_dirs if codex_dirs is not None
                        else codex_roots(), read_codex_file))
    seen_dirs: set = set()
    # reply and step keys already counted: a fork repeats its parent's
    # key -> (provider, row, cell) of every reply or step seen
    seen: dict = {}
    visited: set = set()
    period = set(hist.days)

    def add(prov, row, cell):
        day, model, effort = row
        # only the dates plotted: a stamp from tomorrow (a clock fixed
        # since) or a malformed one would count in the totals only
        if day in period:
            hist.cells.setdefault((day, prov, model, effort),
                                  Cell()).add(cell)
    for prov, roots, reader in sources:
        for root in roots:
            try:
                real = os.path.realpath(root)
            except (OSError, ValueError):
                continue
            if real in seen_dirs:
                continue
            seen_dirs.add(real)
            for path in _files(root, since):
                hist.files += 1
                visited.add(path)
                found = _read_cached(path, reader)
                if found is None:
                    hist.unreadable += 1
                    continue
                for key, (row, cell) in found.items():
                    old = seen.get((prov, key))
                    # a copy may hold an early block of the reply: the
                    # record with the most output is the final one
                    if old is None or cell.output > old[2].output:
                        seen[(prov, key)] = (prov, row, cell)
    for prov, row, cell in seen.values():
        add(prov, row, cell)
    _evict(visited, now)
    hist.read_s = time.monotonic() - started
    return hist


# the cache keeps a file no scan visits only while it is this young: past
# the longest period a file can't hold anything a scan would show
KEEP_S = 92 * 86400


def _evict(visited: set, now: float) -> None:
    """Drop cached files this scan did not visit that are gone or older
    than any period, so the cache does not grow with every transcript ever
    read."""
    with _CACHE_LOCK:
        paths = [p for p in _FILE_CACHE if p not in visited]
    for path in paths:
        try:
            keep = now - os.path.getmtime(path) < KEEP_S
        except OSError:
            keep = False
        if not keep:
            with _CACHE_LOCK:
                _FILE_CACHE.pop(path, None)


# ------------------------------------------------------------ formatting

def format_tokens(n: float) -> str:
    """1234 -> '1.2K', 48_000_000_000 -> '48B'."""
    n = float(n or 0)
    for size, unit in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(n) >= size:
            value = n / size
            if value >= 100:
                return f"{value:.0f}{unit}"
            text = f"{value:.2f}" if value < 10 else f"{value:.1f}"
            # only the fraction's zeros go: 100K stays 100K
            return text.rstrip("0").rstrip(".") + unit
    return f"{n:.0f}"


def format_cost(usd: float) -> str:
    """'$41,615.03', '$0.21', '<$0.01'."""
    if 0 < usd < 0.005:
        return "<$0.01"
    return f"${usd:,.2f}"


def model_name(model: str) -> str:
    """The id a breakdown row shows: the CLI's id without its date or
    context suffix."""
    return price_key(model) or model
