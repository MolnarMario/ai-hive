"""Is a Claude conversation still in Anthropic's prompt cache?

Claude Code sends the whole conversation with every message. While the cache
holds it, re-reading it is cheap. Once it is gone, the next message pays for
every token again (what Claude Code's own "Resume this conversation?" dialog
warns about). Opening or resuming a conversation sends nothing, so it costs
nothing either way.

Nothing on disk says "cached", so this is worked out from the transcript
(`transcripts.latest_cache_reading`): when the last turn was sent, and the
lifetime Claude Code asked for on it (`usage.cache_creation`: 1 hour on a
plan, 5 minutes on usage credits or an API key). Each turn renews it.
Checked against 40 real transcripts: after pauses of 4 to 55 minutes, 70 of
74 turns still read most of the conversation from the cache; after more than
65 minutes, 0 of 14 did.

Three things lose it early:

* a compaction: the next turn sends a summary the cache has never seen (in
  13 of 13 real ones within the hour, only the 21-25K system prompt was read
  back);
* another model: each has its own. A `/model` pick is in the transcript, but
  a relaunch goes back to the card's `--model` with nothing written, so a
  pick counts only when it came after the launch (`model_now`);
* another login: each account has its own.

The login a turn ran on is not in the transcript. The agent remembers it for
as long as AI Hive runs, so an agent moved to another login within the hour
before AI Hive itself restarted reads as cached until that hour is up.

Changing the effort is not counted: newer models keep the cache through it.
Rarer misses (a Claude Code update, a server-side eviction) can't be seen
before the next message, so "cached" is an estimate and its tooltip says so.

Qt-free. No em dash in any string below: the user reads them.
"""

from __future__ import annotations

from typing import NamedTuple

TTL_LONG_S = 3600    # `ephemeral_1h_input_tokens`
TTL_SHORT_S = 300    # `ephemeral_5m_input_tokens`

CACHED = "cached"
UNCACHED = "uncached"

# why, for the tooltip
FRESH = "fresh"
EXPIRED = "expired"
COMPACTED = "compacted"
MODEL = "model"
LOGIN = "login"


class CacheReading(NamedTuple):
    """What a transcript says about its last main-conversation turn."""
    at: float         # epoch seconds
    ttl: int          # seconds the cache keeps it after that
    model: str        # display label of the model it ran on
    compacted: bool   # compacted since, with no turn after
    pick: str = ""    # model picked with /model since, with no turn after
    pick_at: float = 0.0


def split_ttl(usage: dict, previous: int = 0) -> int:
    """The cache lifetime a turn's `usage` block shows, in seconds. A turn
    that only read the cache renewed what was there, so it keeps `previous`.
    0: no caching reported (a gateway that leaves it out, say)."""
    def num(value) -> int:
        return value if isinstance(value, int) else 0
    total = num(usage.get("cache_creation_input_tokens"))
    split = usage.get("cache_creation")
    long = (num(split.get("ephemeral_1h_input_tokens"))
            if isinstance(split, dict) else 0)
    if long or total:
        # what the split doesn't name is the 5 minute kind (token_usage)
        return TTL_LONG_S if long >= total - long else TTL_SHORT_S
    return previous if num(usage.get("cache_read_input_tokens")) else 0


def _same_model(turn: str, now: str) -> bool:
    """Whether two display labels name one model. True when it can't be
    told: "Opus Plan" and "Default" name a rule, not a model."""
    turn, now = (s.replace("(1M)", "").strip().lower() for s in (turn, now))
    if not turn or not now:
        return True
    if now in ("opus", "sonnet", "haiku", "fable"):
        return turn.split()[0] == now    # a bare alias: any of its family
    if not any(c.isdigit() for c in now):
        return True
    return turn == now


def model_now(reading: CacheReading, launched: float, flag: str) -> str:
    """The label of the model the next message goes to, "" for the one the
    last turn ran on. `launched` is when the running child started, `flag`
    the label of the --model it was given ("" for none)."""
    if reading.pick and reading.pick_at >= launched:
        return reading.pick
    if reading.at >= launched:
        return ""
    # nothing said since the launch. A resume with no --model stays on the
    # conversation's own model, whatever the user's default is by now
    return flag or reading.pick


def reason(reading: CacheReading | None, now: float, model: str = "",
           moved: bool = False) -> str:
    """Why the conversation is cached (FRESH) or not (the rest); "" when
    nothing can be said. `model` is the label the agent is on now (see
    model_now), `moved` that it is on another account than that turn."""
    if reading is None or reading.at <= 0 or reading.ttl <= 0:
        return ""
    if now - reading.at >= reading.ttl:
        return EXPIRED
    if reading.compacted:
        return COMPACTED
    if moved:
        return LOGIN
    return FRESH if _same_model(reading.model, model) else MODEL


def state(why: str) -> str:
    if not why:
        return ""
    return CACHED if why == FRESH else UNCACHED


def _span(seconds: float) -> str:
    """ "4h 20m", "42 min", "3 days": how long, for a sentence."""
    minutes = max(1, int(seconds // 60))
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        return f"{hours}h {minutes}m" if minutes else f"{hours}h"
    return f"{hours // 24} days"


def _tokens(n: int) -> str:
    return f"{n / 1_000_000:.1f}M" if n >= 999_500 else (
        f"{round(n / 1000)}K" if n >= 1000 else str(n))


def tip(why: str, reading: CacheReading | None, now: float,
        used: int) -> str:
    """The header icon's tooltip."""
    if not why or reading is None:
        return ""
    if why == FRESH:
        left = _span(reading.at + reading.ttl - now)
        return (f"Cached: Claude can reuse this conversation, so your next "
                f"message uses less of your limit.\n"
                f"Expires in about {left} if no message is sent. Each message "
                f"renews it. This is an estimate from the last turn.")
    head = {
        EXPIRED: (f"Not cached: the last turn was {_span(now - reading.at)} "
                  f"ago, and Claude keeps a conversation cached for "
                  f"{'1 hour' if reading.ttl == TTL_LONG_S else '5 minutes'}."),
        COMPACTED: ("Not cached: the conversation was compacted, and Claude "
                    "has not read the shorter version yet."),
        MODEL: (f"Not cached: the last turn ran on "
                f"{reading.model or 'another model'}, and each model has its "
                f"own cache."),
        LOGIN: ("Not cached: the agent moved to another account since its "
                "last turn, and each account has its own cache."),
    }[why]
    return (f"{head}\nYour next message re-reads about {_tokens(used)} tokens "
            f"from scratch, which uses more of your limit. Just opening or "
            f"resuming the agent uses nothing.")
