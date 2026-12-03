"""Running a review again once the reviewer's usage limit has reset.

A lane's review (`aihive-review`, app/reviewers.py) can stop because a
reviewer ran out of usage. The agent then has nothing to do but wait, and
the plan-limit auto-continue never sees it: the agent itself was not cut
off, its reviewer was. So the runner leaves a note beside the agent's
reviewers file (`reviewers.write_limit_state`) and MainWindow reads it on
its once-a-minute limit watch (`MainWindow._check_review_limits`). Once
the limit is back it types `nudge_text` into that agent, the same review
command the agent was given, and the agent carries on from the findings.

The note is AI Hive's file, in AI Hive's folder, never the project. It
only ever makes AI Hive type one fixed line, built from a validated base
ref, into the agent whose own reviewers file it sits beside: nothing in it
can reach another agent, start an integration or pick a reviewer.

When is the limit back? In order:
  * the time the reviewer printed. Codex: "try again at 3:42 PM", "try
    again at Dec 5th, 2026 3:42 PM" or, from older CLIs, "try again in 2
    hours 5 minutes". Claude -p: the plan-limit banner's own clock
    ("resets 5pm (Europe/Budapest)", read by `limit_banner`), or an
    epoch after "usage limit reached|".
  * the provider's usage reading, when AI Hive has one (the Claude poller
    always runs; the Codex one while a GPT pill is shown). A reading that
    still shows the provider spent pushes the time out to its reset.
  * neither: UNKNOWN_WAIT_S after the review stopped, and a nudge into a
    limit that is still spent simply leaves a new note.

Qt-free like `limit_banner`, which it builds on.
"""

from __future__ import annotations

import datetime
import json
import re
from dataclasses import dataclass

from . import limit_banner, reviewers

# Slack after the stated reset before anything is typed: the reviewer names
# a minute, not an instant, and a retry into a window that is still shut
# costs one of the few tries.
GRACE_S = 120
# Nothing said when the limit resets: try after this long. A spent retry is
# cheap (the runner prints the limit again and leaves a fresh note).
UNKNOWN_WAIT_S = 3600
# Tries are at least this far apart (the agent did not run the review, or
# the retry met a limit still spent and left a new note)...
RETRY_S = 15 * 60
# ...and at most this many per agent until a review gets past the limit, so
# an agent is not told the same thing every quarter hour forever.
MAX_TRIES = 3
# a note's times must be plain epochs: anything else is not the runner's
_EPOCH_MIN, _EPOCH_MAX = 1e9, 1e11

# Codex's "try again at ..." / "try again in ...", lowercased and despaced
# only where it has to be: the CLI prints plain text, no cursor jumps.
_TRY_AT_RE = re.compile(
    r"try\s+again\s+at\s+(?:([a-z]{3})[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?"
    r",?\s+(\d{4}),?\s+)?(\d{1,2}):(\d{2})\s*(am|pm)?", re.I)
_TRY_IN_RE = re.compile(r"try\s+again\s+in\s+((?:\d+\s*[a-z]+[\s,]*(?:and\s+)?)+)",
                        re.I)
_DURATION_RE = re.compile(r"(\d+)\s*(day|hour|hr|minute|min|second|sec|d|h|m|s)",
                          re.I)
_UNIT_S = {"day": 86400, "d": 86400, "hour": 3600, "hr": 3600, "h": 3600,
           "minute": 60, "min": 60, "m": 60, "second": 1, "sec": 1, "s": 1}
# the older claude -p form: "Claude AI usage limit reached|1764800000"
_EPOCH_RE = re.compile(r"usage\s+limit\s+reached\s*\|\s*(\d{9,13})", re.I)
_MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct",
     "nov", "dec"), 1)}


@dataclass(frozen=True)
class Note:
    """One review a usage limit stopped, as the runner wrote it down."""
    base: str           # the ref the review ran against
    at: float           # when the review stopped
    limited: tuple      # ({provider, model, effort, label, text}, ...)
    started: float = 0.0    # when the reviewers started (0: unknown, use at)
    chain: int = 1      # 1: a fresh stop; more: a run that met it again

    def labels(self) -> str:
        return ", ".join(r["label"] for r in self.limited)


def read_note(path: str) -> Note | None:
    """The note at `path`, or None when there is none or it is not one the
    runner could have written (a base that is not a plain ref, a reviewer
    that is not a provider AI Hive reviews with). Its contents only choose
    WHEN to type and WHICH base to name, so every field is checked before
    either."""
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    base, at = data.get("base"), data.get("at")
    if (not isinstance(base, str) or not reviewers._BASE.fullmatch(base)
            or ".." in base):
        return None
    started = data.get("started", at)

    def epoch(v):
        return (isinstance(v, (int, float)) and not isinstance(v, bool)
                and _EPOCH_MIN < v < _EPOCH_MAX)
    if not epoch(at) or not epoch(started) or started > at:
        return None
    chain = data.get("chain", 1)
    if not isinstance(chain, int) or isinstance(chain, bool) or chain < 1:
        chain = 1
    items = data.get("reviewers")
    if not isinstance(items, list):
        return None
    limited = []
    for item in items:
        if not isinstance(item, dict):
            continue
        provider = item.get("provider")
        if provider not in reviewers.REVIEWER_PROVIDERS:
            continue
        text = item.get("text") if isinstance(item.get("text"), str) else ""
        name = item.get("label") if isinstance(item.get("label"), str) else ""
        limited.append({"provider": provider,
                        "label": name[:80] or reviewers.PROVIDER_LABELS[provider],
                        "text": text[-reviewers.LIMIT_TEXT_CHARS:]})
    if not limited:
        return None
    return Note(base=base, at=float(at), limited=tuple(limited),
                started=float(started), chain=chain)


def codex_reset_at(text: str, started: float,
                   ended: float | None = None) -> float | None:
    """When Codex said its limit lifts. The error was printed between
    `started` and `ended` (the review's start and stop)."""
    ended = started if ended is None else ended
    found = None
    for m in _TRY_AT_RE.finditer(text or ""):
        found = m                       # the last one is the final error
    if found is not None:
        mon, day, year, hour, minute, ampm = found.groups()
        hour, minute = int(hour), int(minute)
        if ampm:
            hour = hour % 12 + (12 if ampm.lower() == "pm" else 0)
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return None
        if mon and day and year:
            month = _MONTHS.get(mon.lower()[:3])
            if month is None:
                return None
            try:
                return limit_banner.wall_epoch(int(year), month, int(day),
                                               hour, minute)
            except (OverflowError, ValueError):
                return None
        # No date: Codex prints one whenever the reset is on another day
        # than the error, so the bare clock is on the error's day, which is
        # the day the review started (it stops on the next only across
        # midnight). A clock hours before the start can only be tomorrow's,
        # should a CLI ever leave the date off one.
        day = datetime.datetime.fromtimestamp(started).date()
        try:
            got = limit_banner.wall_epoch(day.year, day.month, day.day,
                                          hour, minute)
        except (OverflowError, ValueError):
            return None
        if started - got > 6 * 3600:
            # tomorrow's date with the same clock, not +86400 (a DST night)
            return limit_banner.next_wall_clock(hour, minute, started)
        return got
    found = None
    for m in _TRY_IN_RE.finditer(text or ""):
        found = m
    if found is not None:
        total = 0
        for n, unit in _DURATION_RE.findall(found.group(1)):
            unit = unit.lower()
            total += int(n) * _UNIT_S.get(unit, _UNIT_S.get(unit.rstrip("s"), 0))
        if total > 0:
            return ended + total        # late is safe, early is a wasted try
    return None


def claude_reset_at(text: str, started: float) -> float | None:
    """When `claude -p` said its limit lifts. A bare clock ("resets 5pm")
    is the next one after the review started, when the banner was
    printed: read after the stop, a clock that passed while the review ran
    would roll to tomorrow. Claude prints a date for any reset more than a
    day out."""
    m = None
    for m in _EPOCH_RE.finditer(text or ""):
        pass
    if m is not None:
        epoch = float(m.group(1))
        return epoch / 1000.0 if epoch > 10_000_000_000 else epoch
    anchor = started - 60
    if limit_banner.banner_line(text or ""):
        return limit_banner.banner_reset_at(text, anchor)
    return limit_banner.parse_reset_clock(text or "", anchor) \
        if re.search(r"\bresets\b", text or "", re.I) else None


def reviewer_reset_at(item: dict, note: "Note") -> float | None:
    started = note.started or note.at
    if item["provider"] == "openai":
        return codex_reset_at(item["text"], started, note.at)
    return claude_reset_at(item["text"], started)


def due_at(note: Note, spent_until: dict | None = None) -> tuple:
    """(when every limited reviewer is back, how that was known). The
    latest of them: one reviewer back alone would only fail the review
    again. `spent_until` is {provider: reset epoch} for each provider
    whose usage reading says it is spent right now (MainWindow builds it);
    it can only push a time out, never bring it in. `how` is "stated",
    "reading" or "unknown", for the audit line."""
    spent_until = spent_until or {}
    latest, how = 0.0, "stated"
    for item in note.limited:
        stated = reviewer_reset_at(item, note)
        reading = spent_until.get(item["provider"])
        if reading and reading <= note.at:
            reading = None      # a window that ended before this stop
        known = [t for t in (stated, reading) if t]
        if known:
            t = max(known)
            if stated is None and how == "stated":
                how = "reading"
        else:
            t, how = note.at + UNKNOWN_WAIT_S, "unknown"
        latest = max(latest, t)
    return latest, how


def nudge_text(base: str) -> str:
    """The one line typed into the agent. One line (a Codex lane's prompt
    is a single line too), naming the reason and the exact pre-approved
    command, so it reads right hours after the review stopped."""
    return (f"The reviewer's usage limit has reset. Run "
            f"{reviewers.prompt_command(base)} again and carry on from "
            f"its findings.")


def when_text(epoch: float) -> str:
    return datetime.datetime.fromtimestamp(epoch).strftime("%Y-%m-%d %H:%M")


def note_path(agent_env: dict) -> str:
    """The note an agent's runner writes, from the env AI Hive gave it."""
    return reviewers.limit_state_path(
        (agent_env or {}).get(reviewers.REVIEWERS_ENV, ""))

