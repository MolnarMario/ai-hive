"""The usage readouts the top bar can show, and what polls each one.

Shared by the top bar, which draws them, and MainWindow, which polls them
and saves which are on.
"""

from . import accounts
from . import claude_usage
from . import codex_usage
from . import grok_usage
from . import usage_poll

# The usage readouts the top bar can show, and the order they sit in. PER PILL
# rather than per provider: each window (Claude 5h/7d, Gemini 5h/7d, Grok's
# reported allowance, Muse's rolling and weekly windows) is its own pill on the bar, so anything coarser would
# leave the X on one of them closing another. Persisted per key under
# ui.usage_trackers, so a user who runs only Claude (or only Gemini) is not
# made to look at a readout that can never say anything.
# The primary Codex tracker keeps its original saved key across plan changes.
GEMINI_TRACKER_KEYS = ("gemini_five_hour", "gemini_weekly")
CODEX_TRACKER_KEYS = ("codex_five_hour", "codex_secondary")
GROK_TRACKER_KEYS = ("grok_primary", "grok_secondary")
MUSE_TRACKER_KEYS = ("muse_primary", "muse_secondary")
DYNAMIC_TRACKER_KEYS = (*GEMINI_TRACKER_KEYS, *CODEX_TRACKER_KEYS,
                        *GROK_TRACKER_KEYS, *MUSE_TRACKER_KEYS)
USAGE_TRACKER_KEYS = ("claude_five_hour", "claude_weekly",
                      *GEMINI_TRACKER_KEYS, *CODEX_TRACKER_KEYS,
                      *GROK_TRACKER_KEYS, *MUSE_TRACKER_KEYS)
# Before the first reading the second tracker has no menu entry and no X,
# and still counts for polling. Switching the first off takes it along, or
# the poller keeps running and a pill appears later. A saved session that
# predates the second key follows the first.
USAGE_TRACKER_FOLLOWS = (
    ("codex_five_hour", "codex_secondary"),
    ("grok_primary", "grok_secondary"),
    ("muse_primary", "muse_secondary"),
)
USAGE_TRACKER_LABELS = {
    "claude_five_hour": "Claude 5 hour usage",
    "claude_weekly": "Claude weekly usage",
    "gemini_five_hour": "Gemini 5 hour usage",
    "gemini_weekly": "Gemini weekly usage",
}
DEFAULT_USAGE_TRACKERS = {k: True for k in USAGE_TRACKER_KEYS}


def usage_sources() -> tuple:
    """Every polled usage readout, and the only place one is declared.

    A NEW PILL GOES HERE: its fetch, the agent providers whose work moves its
    number, and its tracker keys. `usage_poll.UsagePoller` then gives it the
    same cadence, retries, backoff, wake poll, reset poll and grey rule as
    every other pill. `MainWindow.__init__` refuses to build if a key in
    USAGE_TRACKER_KEYS has no source here, so a pill cannot reach the bar
    with no poll behind it.

    The fetches are looked up at call time, so a test that swaps a module's
    `fetch` sees its stub used.

    A switchable provider's pill reads the login new agents start on
    (usage_poll WHICH LOGIN): `fetch` is its main login's, `fetch_on` any
    other's (`accounts.fetch_usage`, the reader the pill menu uses)."""
    from . import gemini_usage, muse_usage

    def picked(provider):
        return lambda: accounts.active_account(provider).id

    def fetch_on(provider):
        def fetch(acc_id):
            acc = accounts.find_account(provider, acc_id)
            # forgotten since the poll began: no reading, the next poll
            # follows the main login
            return accounts.fetch_usage(acc) if acc is not None else None
        return fetch
    return (
        usage_poll.UsageSource(
            name="claude", fetch=lambda: claude_usage.fetch(),
            agent_providers=("claude",),
            tracker_keys=("claude_five_hour", "claude_weekly"),
            always=True,
            login=picked("claude"), fetch_on=fetch_on("claude")),
        usage_poll.UsageSource(
            name="gemini", fetch=lambda: gemini_usage.fetch(),
            agent_providers=("gemini",),
            tracker_keys=GEMINI_TRACKER_KEYS, runs_cli=True),
        usage_poll.UsageSource(
            name="codex", fetch=lambda: codex_usage.fetch(),
            agent_providers=("openai",),
            tracker_keys=CODEX_TRACKER_KEYS,
            login=picked("openai"), fetch_on=fetch_on("openai")),
        usage_poll.UsageSource(
            name="grok", fetch=lambda: grok_usage.fetch(renew=True),
            agent_providers=("grok",),
            tracker_keys=GROK_TRACKER_KEYS, runs_cli=True,
            login=picked("grok"), fetch_on=fetch_on("grok")),
        usage_poll.UsageSource(
            name="muse", fetch=lambda: muse_usage.fetch(),
            agent_providers=("muse",),
            tracker_keys=MUSE_TRACKER_KEYS, runs_cli=True,
            login=picked("muse"), fetch_on=fetch_on("muse")),
    )
