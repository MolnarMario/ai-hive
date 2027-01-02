"""Recognising a plan/quota-limit cut-off, and when it ends.

Shared by two callers that must agree exactly, which is why the patterns live
here rather than in either of them: `terminal_agent` matches them against the
LIVE screen, and `transcripts` matches them against the conversation on disk
(the durable record used to recover agents at startup, and swept once a
minute as a second detector). Qt-free and stdlib-only like `chime.py` /
`claude_usage.py`, because `transcripts` is.

THREE PROVIDERS are recognised, and their cut-offs are not the same shape at
all (see the Gemini and Codex sections at the bottom for what that costs). `LIMIT_PROVIDERS`
is the set every caller should gate on rather than spelling out either name.

EVERY CLAUDE PATTERN IS MATCHED WITH THE WHITESPACE REMOVED. This is the rule
that matters most in this file, and breaking it silently disables the live
detector. Claude's classic renderer (`tui: "default"`, the one AI Hive runs)
places words by jumping the cursor (`CSI n G` / `CSI n C`) instead of printing
the spaces between them, so once `terminal_agent` strips escapes a row reads
"You'vehityoursessionlimit\xb7resets6:40pm". Measured 2026-09-24 on the 16
saved screen streams: roughly two rows in three arrive like that, assistant
prose included. Every pattern here used to require `\\s+` between words, so a
banner painted that way never matched, and whether a cut-off was caught was a
coin flip per frame. `_has_ready_hint` had already learned this for the input
box footer; the limit detector had not. So: `_despace` both sides, compare,
and keep `banner_key` (the despaced form) as the identity of a cut-off, since
the same banner can come back spaced on one repaint and despaced on the next.

The cut-off lines, all read off claude.exe 2.1.281's own formatters:

  * the 429 banner, `You've hit your <label>` + optional " \xb7 resets <when>"
    + optional " \xb7 progress saved". <label> is "session limit" / "weekly
    limit" / "Opus limit" / "Sonnet limit" / "Fable limit" / "usage limit" /
    "usage credit limit" / plain "limit" / "monthly spend limit" / "team's
    shared budget" / ... ("fast limit" is Fast mode falling back, NOT a
    cut-off). Written to the transcript as a synthetic assistant record with
    `error: "rate_limit"` and a `quotaLimits` block carrying the exact reset
    epoch, which `transcripts` prefers over the printed clock.
  * `You're out of usage credits \xb7 resets <when>`.
  * the CLI's own auto-continue: `Usage limit reached \xb7 continuing
    automatically at 10:10pm \xb7 esc or type to cancel` (also "... continuing
    shortly", "... when it resets", "... again after you continued"), and the
    grace-window status `Usage limit reached \xb7 wrapping up` / bare `Usage
    limit reached`. Claude continues by itself when it can, so AI Hive only
    steps in if the conversation shows it did not. What Claude's timer is
    doing (armed, cancelled by a person, given up) is read from the notices
    it writes into the conversation, see `auto_continue_state`.
  * `Your usage limit has reset \xb7 press enter to continue`: the auto-continue
    went stale (the reset passed while nothing could fire it) and Claude is
    now WAITING FOR A KEYPRESS. Due immediately.

`LIMIT_MENU_RE` is the older interactive "Stop and wait for limit to reset"
menu. Not drawn by current versions, kept for whatever install still shows it.
It too must start its own line, as a numbered option.

All of them deliberately EXCLUDE `Approaching ...` and `You've used N% of your
...`: those render while the agent is still working, and nudging it would
interrupt real work. And every one must be the WHOLE start of its own short
line, which is what keeps an agent's own prose about a limit from latching.
"""

import datetime
import functools
import re
import time
import zoneinfo

# Providers whose cut-off this module can recognise at all. Everything in the
# recovery path (the live scrape, the resume pass) gates on this rather than on
# a literal "claude", so adding a third CLI is a change here plus its patterns.
LIMIT_PROVIDERS = ("claude", "gemini", "openai")

# --- the despaced patterns. Each runs on `_despace(line)`: gutter stripped,
# every whitespace character removed, lower-cased. ---

# `You've hit your <label>`. The label is captured so the window can be named.
# It must END the phrase: followed by the " \xb7 " separator, a full stop, the
# "(Europe/...)" of a bare reset, or the end of the line. That is what keeps
# "You've hit your limit on retries, so..." (prose) out. "fast" is excluded:
# Fast mode's cap switches the model back, it does not stop the agent.
_HIT_RE = re.compile(
    r"you['’]vehityour(?!fast)([a-z0-9.'’]{0,40}?)(?:limit|budget)(?=[·•.(]|$)")

_OUT_OF_CREDITS_RE = re.compile(r"you['’]reoutofusagecredits(?=[·•.(]|$)")

# The CLI's own auto-continue and grace-window status lines. Again the phrase
# must end where Claude ends it: `Usage limit reached" cut-off` (an agent
# quoting the words, which latched a live agent twice on 2026-08-31) does not.
_REACHED_RE = re.compile(r"usagelimitreached(?=[·•]|$)")

# The auto-continue went stale and is waiting for Enter.
_STALE_RE = re.compile(r"yourusagelimithasreset(?=[·•]|$)")

# The CLI logged that it continued by itself. Not a cut-off: the END of one.
# "Usage limit available again \xb7 continuing now" is the same thing, fired
# early because an API check found the model usable before the reset.
_RESET_NOTICE_RE = re.compile(r"usagelimit(?:reset|availableagain)(?=[·•]|$)")

# Claude Code's own auto-continue, as the notices it writes into the
# conversation (claude.exe 2.1.296, `quota-auto-resume`). See
# `auto_continue_state`. Each is matched at the start of the despaced line.
# 2.1.296 writes only "continuing automatically <when>"; the "continuing
# shortly" and "continuing when it resets" wordings of its status row, and of
# older versions, count too: missing an armed timer types over Claude's own
# continuation, while a false "armed" costs at most CLAUDE_OWN_CONTINUE_S.
_AUTO_ARMED_RE = re.compile(
    r"(?:usagelimitreached(?:again)?[·•])?continuing"
    r"(?:automatically(?!$)|shortly|whenitresets)")
_AUTO_USER_CANCEL_RE = re.compile(
    r"automaticcontinuecancelled[·•]/rate-limit-options")
_AUTO_OFF_RE = re.compile(
    r"automaticcontinue(?:cancelled|stopped|didnotrun|wasturnedoff)")
_AUTO_STALE_RE = re.compile(r"usagelimithasreset[·•]pressenter")

# The captured 429 label -> the window name the rest of the app uses, first
# substring match wins. "weekly"/"opus"/"sonnet"/"fable" are all 7-day windows
# (see `SEVEN_DAY_WINDOWS`); anything unrecognised ("monthly spend", "team's
# shared", a bare "limit") is "usage", which is treated as an ordinary window.
_LABEL_WINDOWS = (("session", "session"), ("weekly", "weekly"),
                  ("opus", "opus"), ("sonnet", "sonnet"), ("fable", "fable"),
                  ("credit", "credit"))

# Windows that can be days away. A bare clock on one of these cannot be
# resolved (it names a time, not a day), so only a DATED clock or an exact
# epoch may be trusted for them; see `reset_is_dated`.
SEVEN_DAY_WINDOWS = ("weekly", "opus", "sonnet", "fable")

# `quotaLimits.rateLimitType` on a transcript's 429 record, in window names.
RATE_LIMIT_WINDOWS = {"five_hour": "session", "seven_day": "weekly",
                      "seven_day_opus": "opus", "seven_day_sonnet": "sonnet",
                      "seven_day_overage_included": "fable",
                      "overage": "credit"}

# Month abbreviations, for the dated form of a reset: more than 24 h out,
# claude.exe renders `toLocaleString("en-US", {month:"short", day:"numeric",
# hour, minute})` with " AM" folded to "am", so "Sep 30, 9am" or "Sep 30,
# 3:15pm", plus ", 2027" when the year differs. English only, like the rest of
# this module.
_MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun",
     "jul", "aug", "sep", "oct", "nov", "dec"), start=1)}

# The banner's own reset time. `\s*` throughout so it reads the despaced form
# too ("resets6:40pm", "continuingautomaticallyatsep30,9am").
_LIMIT_RESET_RE = re.compile(
    r"(?:resets|continuing\s*automatically\s*at|continuing\s*shortly\s*at)"
    r"\s*(?:([a-z]{3})[a-z]*\.?\s*(\d{1,2}),\s*(?:(\d{4}),\s*)?)?"
    r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?",
    re.I)

# The IANA zone claude.exe prints after a clock, "(Europe/Bucharest)". It is
# the zone of the claude.exe process, which is USUALLY this machine's too, but
# not always: Node honours an IANA `TZ` environment variable, and Python's
# Windows C runtime cannot parse one, so with TZ=America/New_York set Claude
# prints New York time while `time.localtime` still reads the system zone.
# Reading the clock in the zone it names is right either way. Anchored to the
# clock's end so no other parenthesis on the line can supply it.
_ZONE_RE = re.compile(r"\s*\(\s*([A-Za-z_]+(?:/[A-Za-z0-9_+\-]+){0,2})\s*\)")

# Claude's banner is a SHORT injected message ("You've hit your session limit
# \xb7 resets 3am (Europe/Bucharest)" is ~61 chars). Anything long containing
# those words is an agent TALKING ABOUT the limit, not being stopped by it.
_BANNER_MAX_CHARS = 200

# Everything a TUI can paint to the LEFT of the message itself: indentation,
# the box-drawing gutter Claude draws down its output, the selection caret, and
# the warning glyph agy puts in front of an error (with its variation selector,
# which arrives as a separate code point). Stripped before matching so the
# banners can be anchored at the start of their line.
#
# `⎿` (U+23BF, the tool-result gutter) and `●` (U+25CF, the assistant bullet)
# are load-bearing: a 429 that lands while a tool is running is painted as a
# TOOL-RESULT ROW, "  ⎿ You've hit your session limit \xb7 resets 6:40pm", and
# missing them cost a live 5-hour cut-off on 2026-08-31. U+00A0 rides along
# because Claude separates that gutter from the text with a no-break space.
_GUTTER = " \t\xa0│┃⎿●|>❯⚠✗✘×•*️"

_WS_RE = re.compile(r"\s+")


# The old parked-on menu: its first option, a numbered row of its own,
# behind at most a gutter or a selection caret. `\s*` rather than `\s+` for
# the despacing reason in the module docstring: this one is searched on raw
# escape-stripped lines. A caret right before the number counts mid-line
# too: a row repainted by a cursor move loses its line break when the
# escapes are stripped, and lands glued to the end of the row before it.
#
# Anywhere in the region was not enough. On 2026-10-12 an agent's own reply
# quoted the menu's words mid-sentence, the 40-line scrape read that as the
# menu, latched with no banner and dated the reset from the account reading,
# four days out. The guard that keeps an on-screen menu's latch then held it.
_MENU_CARETS = "❯❱›"     # the carets a selected row is drawn with
LIMIT_MENU_RE = re.compile(
    r"(?:^[" + re.escape(_GUTTER + _MENU_CARETS) + r"]*"
    r"|[" + _MENU_CARETS + r"]\s*)\d+\s*\.\s*"
    r"stop\s*and\s*wait\s*for\s*limit\s*to\s*reset", re.I | re.M)


def _strip_gutter(line: str) -> str:
    return line.lstrip(_GUTTER).strip()


def _despace(text: str) -> str:
    """`text` with every whitespace character removed and lower-cased: the one
    form in which a spaced and a cursor-positioned rendering of the same row
    compare equal. `\\s` covers U+00A0 and U+202F for `str` patterns."""
    return _WS_RE.sub("", text or "").lower()


def _classify(line: str) -> str:
    """What kind of cut-off line `line` is (already gutter-stripped), or ""."""
    if not line or len(line) > _BANNER_MAX_CHARS:
        return ""
    d = _despace(line)
    if not d:
        return ""
    if _HIT_RE.match(d):
        return "hit"
    if _OUT_OF_CREDITS_RE.match(d):
        return "credits"
    if _REACHED_RE.match(d):
        return "reached"
    if _STALE_RE.match(d):
        return "stale"
    return ""


def _find_banner(text: str) -> tuple[str, str]:
    """`(line, next_line)` for the LAST cut-off line in `text`, or ("", "").

    `next_line` is the following non-blank row, gutter-stripped. A narrow card
    wraps "... \xb7 resets" / "6:40pm (Europe/Bucharest)" across two rows, and
    the clock is only readable with both halves."""
    if not text:
        return "", ""
    lines = [_strip_gutter(ln) for ln in text.splitlines()]
    found = ("", "")
    for i, line in enumerate(lines):
        if not _classify(line):
            continue
        nxt = next((ln for ln in lines[i + 1:i + 3] if ln), "")
        found = (line, nxt)
    return found


def banner_line(text: str) -> str:
    """The cut-off line itself (gutter-stripped, otherwise as drawn), or ""
    when `text` holds none.

    Anchoring at the start of the line is the real discriminator: Claude's
    banner is injected as its own line, while an agent discussing the limit
    embeds the same words in a sentence. The length cap is a second guard for
    the case where prose happens to begin with the phrase.

    Returns the LINE rather than a bool so it can double as the identity of
    the cut-off (it names its own reset clock, and successive 5-hour windows
    never end at the same wall time). Compare identities with `banner_key`,
    never with `==` on this: the same row can be spaced on one repaint and
    despaced on the next.

    The LAST match wins: when an old banner and a fresh one are both in view,
    the newest is the one describing the current state.
    """
    return _find_banner(text)[0]


def banner_key(text: str) -> str:
    """The comparable identity of a banner line: despaced and lower-cased, so
    a spaced and a cursor-positioned rendering of one cut-off are equal."""
    return _despace(_strip_gutter(text or ""))


def same_banner(a: str, b: str) -> bool:
    """Whether two banner lines describe the SAME cut-off.

    Equal `banner_key`s, or one a prefix of the other when the shorter one
    already states its clock: a narrow card wraps "(Europe/Bucharest)" or
    "\xb7 progress saved" onto the next row, so the screen's first row is a
    prefix of the transcript's whole line. A prefix that stops BEFORE the
    clock is not enough, because it cannot tell two windows apart."""
    ka, kb = banner_key(a), banner_key(b)
    if not ka or not kb:
        return False
    if ka == kb:
        return True
    short, long_ = (ka, kb) if len(ka) < len(kb) else (kb, ka)
    return long_.startswith(short) and bool(_LIMIT_RESET_RE.search(short))


def banner_clock_key(text: str) -> str:
    """The reset clock `text` states, normalised ("5:50am", "sep30,9:00am"),
    or "" when it states none.

    Two lines that differ in wording but name the same clock are two
    renderings of ONE cut-off. Claude draws both at once: the status row
    "Usage limit reached \xb7 continuing automatically at 5:50am" and, in the
    conversation above it, "You've hit your session limit \xb7 resets 5:50am".
    When the CLI continues on its own the status row goes away and the older
    line becomes the last banner in view, which `same_banner` cannot match to
    the status row it latched on. That re-latched two agents on 2026-09-25,
    dated a day out."""
    m = _LIMIT_RESET_RE.search(_despace(text))
    if not m:
        return ""
    mon, day, _year, hour, minute, ampm = m.groups()
    date = f"{mon}{int(day)}," if mon and day else ""
    return f"{date}{int(hour)}:{minute or '00'}{ampm or ''}"


def banner_in(text: str) -> bool:
    """True when `text` contains a cut-off line AS one, not prose that merely
    mentions it mid-sentence."""
    return bool(banner_line(text))


def banner_window(text: str) -> str:
    """Which limit window the banner names ("session" / "weekly" / "opus" /
    "sonnet" / "fable" / "usage" / "credit"), or "" when it names none (the
    auto-continue and grace-window lines never do) or `text` holds no banner.

    Worth carrying because a 7-day window's bare clock is not readable off the
    screen: "resets 8pm" on a weekly banner may be days away. See
    `SEVEN_DAY_WINDOWS` and `reset_is_dated`.
    """
    line = banner_line(text)
    kind = _classify(line)
    if kind == "credits":
        return "credit"
    if kind != "hit":
        return ""
    label = _HIT_RE.match(_despace(line)).group(1)
    for key, window in _LABEL_WINDOWS:
        if key in label:
            return window
    return "usage"


def banner_clock_text(text: str) -> str:
    """The text a banner's reset clock should be read from: the banner line,
    plus its wrapped continuation row when the line itself states no clock.
    "" when `text` holds no banner. Reading the whole screen region instead is
    how an unrelated "resets ..." elsewhere on screen (an agent's prose, a
    usage warning) once dated a cut-off four days out."""
    line, nxt = _find_banner(text)
    if not line:
        return ""
    if not nxt:
        return line
    if _LIMIT_RESET_RE.search(line):
        # a narrow card can wrap the zone alone onto the next row, and without
        # it the clock falls back to the local zone
        if _ZONE_RE.match(nxt) and not _ZONE_RE.search(line):
            return line + " " + nxt
        return line
    # Borrow the next row only when this one visibly stops mid-phrase (Ink
    # wraps at word boundaries, so a clock pushed to the next row leaves
    # "resets" / "at" / the separator dangling). A banner that simply HAS no
    # clock ("... usage limit \xb7 contact your admin") must not pick one up
    # from whatever prose follows it.
    if not _despace(line).endswith(("resets", "at", "\xb7", "•")):
        return line
    return line + " " + nxt


def banner_due_now(text: str) -> bool:
    """True when the banner says the window has ALREADY reopened: the stale
    "Your usage limit has reset \xb7 press enter to continue" (Claude is waiting
    for a keypress), or "... continuing shortly" (its own timer is about to
    fire). Either way there is no clock to wait for."""
    line = banner_line(text)
    if not line:
        return False
    return (_classify(line) == "stale"
            or "continuingshortly" in _despace(line))


def is_reset_notice(text: str) -> bool:
    """True when `text` is the CLI's own "Usage limit reset \xb7 continuing
    automatically" line: the cut-off before it ENDED without AI Hive."""
    line = _strip_gutter(text or "")
    return bool(line) and len(line) <= _BANNER_MAX_CHARS \
        and bool(_RESET_NOTICE_RE.match(_despace(line)))


def auto_continue_state(text: str) -> str:
    """What one of Claude Code's own auto-continue notices says about the
    cut-off it follows, or "" when `text` is not one:

      * "armed": "Usage limit reached \xb7 continuing automatically at 9:50pm",
        its "... reached again ..." re-arm, the bare "Continuing
        automatically ...", or "... continuing shortly" / "... continuing
        when it resets". Claude's timer will send its own continuation 30
        to 90 s after the reset.
      * "cancelled": "Automatic continue cancelled \xb7 /rate-limit-options to
        re-arm". Claude prints exactly this only for Esc, Ctrl+C or the
        kill-agents chord, so it is a person saying no.
      * "off": any other "Automatic continue cancelled / stopped / did not
        run / was turned off" line. Claude gave up for its own reasons (the
        process exited, the re-arm cap, a reset more than 24 h out, the
        setting), so the cut-off is AI Hive's to resume.
      * "stale": "Usage limit has reset \xb7 press enter to continue". The
        reset passed while the machine slept and Claude waits for a key.
    """
    line = _strip_gutter(text or "")
    if not line or len(line) > 2 * _BANNER_MAX_CHARS:
        return ""      # the give-up notices run long, prose runs longer
    d = _despace(line)
    if _AUTO_ARMED_RE.match(d):
        return "armed"
    if _AUTO_USER_CANCEL_RE.match(d):
        return "cancelled"
    if _AUTO_OFF_RE.match(d):
        return "off"
    if _AUTO_STALE_RE.match(d):
        return "stale"
    return ""


def reset_is_dated(text: str) -> bool:
    """True when the banner's reset names a DATE ("Sep 30, 9am"), which the CLI
    does whenever the reset is more than 24 h out. A dated clock resolves
    exactly; a bare one is only safe for a window that is at most a day long."""
    m = _LIMIT_RESET_RE.search(banner_clock_text(text) or "")
    return bool(m and m.group(1) and m.group(2))


def is_limit_screen(text: str) -> bool:
    """True when `text` shows a plan-limit cut-off (menu, or a real banner)."""
    if not text:
        return False
    return bool(LIMIT_MENU_RE.search(text)) or banner_in(text)


@functools.lru_cache(maxsize=16)
def _zone(name: str) -> zoneinfo.ZoneInfo | None:
    """The named IANA zone, or None when this Python has no tz database entry
    for it (Windows has none of its own: the `tzdata` package supplies it).
    None means "read the clock in the local zone", the pre-zone behaviour."""
    try:
        return zoneinfo.ZoneInfo(name)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError, OSError):
        return None


def wall_epoch(year: int, month: int, day: int, hour: int, minute: int,
               tz: datetime.tzinfo | None = None) -> float:
    """Epoch seconds of a wall-clock moment in `tz`, or in the local zone when
    `tz` is None. Raises ValueError for a date that doesn't exist."""
    if tz is None:
        datetime.date(year, month, day)  # validate: mktime would roll it over
        return time.mktime((year, month, day, hour, minute, 0, 0, 0, -1))
    return datetime.datetime(year, month, day, hour, minute,
                             tzinfo=tz).timestamp()


def next_wall_clock(hour: int, minute: int, now: float,
                    tz: datetime.tzinfo | None = None) -> float:
    """Epoch seconds of the next `hour:minute` on the wall clock of `tz` (local
    when None): today if still ahead of `now`, else tomorrow.

    "Tomorrow" is rebuilt from tomorrow's DATE rather than `today + 86400`,
    because the night the clocks change is 23 or 25 hours long, and adding a
    fixed day there lands an hour off the wall time that was asked for."""
    today = datetime.datetime.fromtimestamp(now, tz).date()
    target = wall_epoch(today.year, today.month, today.day, hour, minute, tz)
    if target <= now:
        nxt = today + datetime.timedelta(days=1)
        target = wall_epoch(nxt.year, nxt.month, nxt.day, hour, minute, tz)
    return target


def parse_reset_clock(text: str, now: float | None = None) -> float | None:
    """Epoch seconds of the NEXT occurrence of the wall clock in a limit
    banner, or None when there is no time in it.

    A bare clock time carries no date, so it resolves to today if that moment
    is still ahead and tomorrow otherwise — the rollover that matters, since
    the banner is usually read late at night about a small-hours reset. The
    dated form ("Sep 30, 9am", optionally with a year) skips that guess
    entirely and is resolved directly, except across a Dec->Jan boundary,
    where the named date would otherwise land weeks in the past.

    The clock is read in the zone printed after it ("(Europe/Bucharest)", see
    `_ZONE_RE`), and in the local zone when there is none or it is unknown.
    "Today" is that zone's today.

    Pass it a banner LINE (`banner_clock_text`), not a whole screen region:
    this reads the first clock it finds.

    `now` is the ANCHOR, and passing the right one is essential for anything
    read from disk — see `banner_reset_at`.
    """
    m = _LIMIT_RESET_RE.search(text or "")
    if not m:
        return None
    mon, day, year, hour, minute, ampm = m.groups()
    hour, minute = int(hour), int(minute or 0)
    if ampm:
        ampm = ampm.lower()
        if hour == 12:
            hour = 0
        if ampm == "pm":
            hour += 12
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    zm = _ZONE_RE.match(text, m.end())
    tz = _zone(zm.group(1)) if zm else None
    now = time.time() if now is None else now
    if mon and day:
        month = _MONTHS.get(mon.lower()[:3])
        if month is None or not (1 <= int(day) <= 31):
            return None
        this_year = datetime.datetime.fromtimestamp(now, tz).year
        yr = int(year) if year else this_year
        try:
            target = wall_epoch(yr, month, int(day), hour, minute, tz)
        except (OverflowError, ValueError):
            return None
        # a 7-day reset is at most ~8 days out, so a named date (with no year)
        # that lands more than a few days in the past can only mean the window
        # wraps into next year (a Dec banner naming a January reset).
        if not year and target < now - 3 * 86400:
            try:
                target = wall_epoch(this_year + 1, month, int(day), hour,
                                    minute, tz)
            except (OverflowError, ValueError):
                return None
        return target
    return next_wall_clock(hour, minute, now, tz)


def banner_reset_at(text: str, written_at: float) -> float | None:
    """The reset epoch of a banner, anchored to WHEN IT WAS WRITTEN.

    Startup recovery reads banners out of a transcript, potentially hours after
    the fact, and the clock in them is bare ("resets 3am"). Anchoring to the
    record's own timestamp is what makes that correct: a banner written at
    02:42 saying "resets 3am" means 03:00 THAT DAY — already past, so the agent
    resumes immediately. Resolved against the current clock instead it would
    land on 3am TOMORROW and the agent would sit idle for a full day.

    Reads the banner line only (`banner_clock_text`), so any other "resets"
    in the same message cannot supply the clock. A `text` with no banner in it
    at all is parsed as given, for callers that already hold the line.
    """
    clock = banner_clock_text(text) or text
    return parse_reset_clock(clock, written_at)


# --------------------------------------------------------------- Gemini ---
#
# The Antigravity CLI (`agy`) cuts an agent off in a completely different shape,
# and every difference costs something:
#
#     ⚠ Individual quota reached. Please upgrade your subscription to increase
#       your limits. Resets in 1h40m21s.
#       Error ID: 6a22d054-3666-4717-b0ac-7b359153c647-266
#
#  * THERE IS NO MENU. Claude parks the agent on an interactive prompt, which
#    is the primary signal precisely because it persists while the agent is
#    stuck and is torn down when it goes again. agy just prints an error and
#    returns to its prompt, so this whole family has only the weak, scrollback
#    signal — the equivalent of Claude's banner and nothing else.
#  * THE CLOCK IS A DURATION, not a wall time. That is strictly BETTER: it
#    needs no rollover guess, and it is equally usable for a window days out,
#    so a Gemini cut-off never has the "weekly banner can't be trusted" problem
#    `banner_window` exists for. It must be resolved the moment it is READ,
#    though, because the printed text keeps saying "1h40m21s" forever.
#  * THE MESSAGE WRAPS. The duration and the Error ID land on continuation
#    rows, so unlike Claude's one-line banner the identity of the cut-off is
#    NOT on the matched line — which matters enormously, because the identity
#    is what stops a banner still sitting in the scrollback from re-latching an
#    agent that has already been resumed off it. `gemini_banner_line` therefore
#    returns the matched line JOINED with those detail rows. The Error ID is
#    unique per message and the duration differs between any two cut-offs, so
#    the joined string is a far sharper identity than Claude's wall clock.
#  * THE WORDING IS THE SERVER'S. "Individual quota reached" is nowhere in
#    agy.exe (only a "Quota Reached" UI label is), so it arrives over the wire
#    and may vary. Hence one leading qualifier word is allowed, and the match
#    is anchored rather than a bare search.

# One optional qualifier ("Individual"/"Daily"/"Model"/...) then the phrase.
# ANCHORED at the start of the line, like `LIMIT_HIT_RE`: an agent discussing a
# quota embeds the words mid-sentence, and allowing just the one word in front
# is what keeps "note that the quota reached its cap" from matching.
GEMINI_LIMIT_RE = re.compile(r"(?:\w+\s+)?quota\s+(?:reached|exceeded)\b", re.I)

# The rows the message wraps onto that are worth keeping: the countdown and the
# per-message Error ID. Anything else on those rows is ordinary wrapped prose
# and is dropped, so the identity stays short and stable.
_GEMINI_DETAIL_RE = re.compile(r"resets?\s+in\s+\d|error\s+id\s*:", re.I)

# How far past the matched line to look for them. The observed message wraps
# over three rows; four is one row of slack, and small enough that a following
# unrelated line can't be swept in (it would have to match _GEMINI_DETAIL_RE).
_GEMINI_DETAIL_LINES = 4

# "Resets in 1h40m21s" / "resets in 45m" / "resets in 30s".
_GEMINI_RESET_RE = re.compile(r"resets?\s+in\s+((?:\d+\s*[hms]\s*)+)", re.I)
_GEMINI_DUR_RE = re.compile(r"(\d+)\s*([hms])", re.I)
_GEMINI_UNITS = {"h": 3600, "m": 60, "s": 1}


def gemini_banner_line(text: str) -> str:
    """The agy quota message, normalized to one line, or "" when `text` holds
    none.

    The matched line plus its countdown/Error-ID continuation rows, joined with
    single spaces. Returning the whole thing rather than a bool is what makes it
    usable as the IDENTITY of one cut-off — see the section comment above, and
    `terminal_agent._scrape_limit` for what that identity is guarding.

    The LAST match wins, for the same reason as `banner_line`: when a retry has
    printed a second message, the newest one describes the current state.
    """
    if not text:
        return ""
    lines = [_strip_gutter(ln) for ln in text.splitlines()]
    found = ""
    for i, line in enumerate(lines):
        if len(line) > _BANNER_MAX_CHARS or not GEMINI_LIMIT_RE.match(line):
            continue
        parts = [line]
        for cont in lines[i + 1:i + 1 + _GEMINI_DETAIL_LINES]:
            if GEMINI_LIMIT_RE.match(cont):
                break           # the next message begins; this one is done
            if _GEMINI_DETAIL_RE.search(cont):
                parts.append(cont)
        found = " ".join(parts)
    return found


def gemini_banner_in(text: str) -> bool:
    """True when `text` shows an agy quota cut-off."""
    return bool(gemini_banner_line(text))


def gemini_reset_at(text: str, now: float | None = None) -> float | None:
    """Epoch seconds the quota frees up, from agy's RELATIVE countdown, or None
    when `text` states none.

    Resolved against `now` at READ time, which is the whole difference from
    `parse_reset_clock`: the printed text is a snapshot ("Resets in 1h40m21s")
    that never updates, so parsing the same message an hour later would push the
    reset an hour further out. Callers must resolve it ONCE, when the message is
    first seen, and keep the epoch — which is exactly what latching it on the
    agent does.
    """
    m = _GEMINI_RESET_RE.search(text or "")
    if not m:
        return None
    seconds = 0
    for value, unit in _GEMINI_DUR_RE.findall(m.group(1)):
        seconds += int(value) * _GEMINI_UNITS[unit.lower()]
    if seconds <= 0:
        return None
    return (time.time() if now is None else now) + seconds


# ---------------------------------------------------------------- Codex ---
#
# The Codex CLI ends a turn that ran out of usage with one error cell and
# goes back to its prompt (codex 0.172.0, read off a real review):
#
#     ■ You’ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/
#       explore/pro), visit https://chatgpt.com/settings/usage to purchase
#       more credits or try again at 5:47 AM.
#
# The plan decides the middle ("To get more access now, send a request to
# your admin", nothing at all), and the end is " try again at <clock>.",
# " try again at Dec 5th, 2026 3:42 PM." when the reset is on another day,
# "try again in 2 hours 5 minutes." on older CLIs, or "try again later."
# when the server sent no reset. Like agy there is no menu, so the message
# itself is the whole signal and also the IDENTITY of the cut-off: the
# matched line joined with its continuation rows up to the clock.
#
# That is how 0.172 drew it. 0.180 paints each row with a cursor jump and no
# line end, so nothing here matches its live screen: those cut-offs come from
# the conversation file (`transcripts.codex_limit_cut_off`, read every few seconds
# by `MainWindow._sweep_codex_cut_offs`). Don't teach this to read the jumps.
# 0.180 also repaints old rows when the conversation scrolls, so an old
# message would count as a new arrival after every resume.
#
# Codex only talks to the model in a turn someone submitted, so a message
# on screen before anything was submitted in this process is history a
# `codex resume` redrew (`TerminalAgent._scrape_limit`). That is what keeps
# a resumed agent, moved to another account, from latching again on the
# old account's cut-off.

# "You've hit your usage limit" at the start of the (gutter-stripped,
# despaced) line, either apostrophe. The error cell's "■" must lead it:
# Codex draws its replies behind "•", and a reply quoting those words
# (an agent working on this very feature) is not a cut-off.
CODEX_LIMIT_RE = re.compile(r"■you['’]vehityourusagelimit")
_CODEX_PHRASE_RE = re.compile(r"you['’]vehityourusagelimit")
# a wide card prints the whole message, URLs included, on one row
_CODEX_BANNER_MAX_CHARS = 400
# rows to look past the matched one for the clock; the message wraps over
# three on a narrow card
_CODEX_DETAIL_LINES = 4
# the composer's prompt glyph: the message is over
_CODEX_PROMPT = "›"

# "try again at 3:42 PM" / "try again at Dec 5th, 2026 3:42 PM" /
# "try again in 2 hours 5 minutes". The CLI prints plain text, no cursor
# jumps, but a repaint can still lose the odd space, so `\s*` throughout.
_TRY_AT_RE = re.compile(
    r"try\s*again\s*at\s*(?:([a-z]{3})[a-z]*\.?\s*(\d{1,2})(?:st|nd|rd|th)?"
    r",?\s*(\d{4}),?\s*)?(\d{1,2}):(\d{2})\s*(am|pm)?", re.I)
_TRY_IN_RE = re.compile(
    r"try\s*again\s*in\s*((?:\d+\s*[a-z]+[\s,]*(?:and\s+)?)+)", re.I)
_DURATION_RE = re.compile(
    r"(\d+)\s*(day|hour|hr|minute|min|second|sec|d|h|m|s)", re.I)
_UNIT_S = {"day": 86400, "d": 86400, "hour": 3600, "hr": 3600, "h": 3600,
           "minute": 60, "min": 60, "m": 60, "second": 1, "sec": 1, "s": 1}


# The message ends its sentence after the clock ("... try again at 5:47
# AM."), so the join stops only at that full stop: a row that wraps between
# "5:47" and "AM" would otherwise read as 05:47.
_CODEX_END_RE = re.compile(r"try\s*again\s*(?:(?:at|in)\b.*\d.*\.\s*$|later)",
                           re.I)


def _codex_has_end(text: str) -> bool:
    """Whether the joined message already reaches its reset (or says it
    has none)."""
    return bool(_CODEX_END_RE.search(text))


def codex_banner_line(text: str) -> str:
    """Codex's usage-limit message, joined into one line up to its clock,
    or "" when `text` holds none. The LAST one wins, as in `banner_line`."""
    if not text:
        return ""
    lines = [ln.strip() for ln in text.splitlines()]
    found = ""
    for i, line in enumerate(lines):
        if (len(line) > _CODEX_BANNER_MAX_CHARS
                or not CODEX_LIMIT_RE.match(_despace(line))):
            continue
        parts = [line.lstrip("■ ").strip()]
        for cont in lines[i + 1:i + 1 + _CODEX_DETAIL_LINES]:
            if _codex_has_end(" ".join(parts)):
                break
            if (not cont or cont.startswith(_CODEX_PROMPT)
                    or _CODEX_PHRASE_RE.match(_despace(cont.lstrip("■▪•")))):
                break
            parts.append(cont)
        found = " ".join(parts)
    return found


def codex_banner_complete(line: str) -> bool:
    """Whether a joined message has reached its closing full stop. Codex
    writes the cell in one piece, but a read can end inside it, and a
    latch on "... try again at 5:47" would read the reset as 05:47 when
    "PM." is still on its way."""
    # its clause about the reset, or the plain-plan form that has none and
    # ends on its pricing link: "... (https://openai.com/chatgpt/pricing)."
    return _codex_has_end(line) or line.rstrip().endswith(").")


def codex_banner_in(text: str) -> bool:
    return bool(codex_banner_line(text))


def codex_reset_at(text: str, started: float,
                   ended: float | None = None) -> float | None:
    """When Codex said its limit lifts. The message was printed between
    `started` and `ended` (a review's start and stop; a live read passes
    the time it read the screen as both)."""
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
                return wall_epoch(int(year), month, int(day), hour, minute)
            except (OverflowError, ValueError):
                return None
        # No date: Codex prints one whenever the reset is on another day
        # than the error, so the bare clock is on the error's day, which is
        # the day the review started (it stops on the next only across
        # midnight). A clock hours before the start can only be tomorrow's,
        # should a CLI ever leave the date off one.
        day = datetime.datetime.fromtimestamp(started).date()
        try:
            got = wall_epoch(day.year, day.month, day.day, hour, minute)
        except (OverflowError, ValueError):
            return None
        if started - got > 6 * 3600:
            # tomorrow's date with the same clock, not +86400 (a DST night)
            return next_wall_clock(hour, minute, started)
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
