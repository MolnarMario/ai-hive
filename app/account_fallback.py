"""Moving an agent to another login of its provider when its own runs out of
usage, and back again once that login's limit resets.

Qt-free. MainWindow drives it (`_offer_account_switch`,
`_check_switch_backs`); this module only decides.

THE MOVE IS AUTOMATIC, by the user's option (Accounts and Integrations:
Move an agent that runs out of usage to another account with room, on by
default). A cut-off (the latch `TerminalAgent` sets off the screen,
`limit_banner`) makes AI Hive read the usage of the provider's other logins
off the GUI thread. When one still has room, the agent moves to the one with
the most (`MainWindow._auto_move`) and its card says where it went and why.
A login whose usage can't be read is never a target, and a cut-off whose
own stated reset has already passed (one found at startup, say) stays where
it is for the plan-limit auto-continue. A cut-off agent is not
mid-turn, and a move never happens while the user is typing in the card: it
waits until the draft is sent or cleared. One cut-off moves an agent at most
once; a cut-off on the new login may move it on to a third login with room,
or back to the first only once that one's reading shows room again. With
the option off, the card's agent gets an offer instead
(`widgets/account_switch_dialog.py`) naming the login, its usage and the
model it would run, and nothing moves until the user presses Switch. Either
way the move is `MainWindow._switch_agent_account`, the same stop and resume
Accounts and Integrations' Move agents here does, so the agent keeps its
conversation (account folders share it, app/accounts.py) and its cwd and
lane, and AI Hive then types the plan-limit auto-continue's one line so the
interrupted turn goes on.

THE MODEL. The same model when the other login lists it. When it does not
(a cheaper plan, or a Claude model whose own week is spent there), the
offer starts on the first model that login does list, in the CLI's own
order (Codex's models_cache.json priority, Claude's /model menu), which is
the strongest it offers. The effort stays: the agent's own, or with
none picked the CLI's (Codex keeps its config.toml effort). The user can pick another model
in the offer; the automatic move takes that first pick and says so on the
card.

SWITCHING BACK is opt-in (Accounts and Integrations: Move agents back when
their own limit resets, off by default) and recorded on the agent at the
moment of the switch (`AgentSpec.switch_back`), so it survives a restart of
AI Hive. Once the original login's reset has passed, its usage reading shows
room and the agent is idle, AI Hive moves it back with the model and effort
it had. It never interrupts a turn and types nothing: the agent was idle.
An automatic move records it when the option is on, as the offer's
checkbox starts from it. A move the user makes by hand drops the record.

REVIEWERS (`aihive-review`, app/reviewers.py) cannot be asked: they run
headless inside an agent's command. With Retry reviews on another account on
(on by default), AI Hive writes the provider's other logins into each
agent's reviewers file (`reviewer_accounts`) and the runner retries a
reviewer that ran out of usage on the next of them, with the same fallback
model rule, printing which login and model it used.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from . import accounts, providers

# a login at or above this on any limit has no room
EXHAUSTED_PCT = 100.0
# Slack past the original login's stated reset before AI Hive reads its usage
# to move an agent back: the clock names a minute, not an instant.
SWITCH_BACK_GRACE_S = 120
# How often a due switch-back reads the original login's usage again while
# that reading still shows it spent, or the agent is busy.
SWITCH_BACK_RETRY_S = 10 * 60
# With no reset known, how long after the switch AI Hive first looks.
SWITCH_BACK_UNKNOWN_S = 5 * 3600
# The record's version, for a later change of shape.
RECORD_VERSION = 1

# Claude's per-model weekly limits (claude_usage keys) and the model family
# each one stops. A login whose Opus week is spent still runs Sonnet.
CLAUDE_MODEL_LIMITS = {"seven_day_opus": "opus",
                       "seven_day_sonnet": "sonnet"}
# the limits that stop every model of a Claude login
CLAUDE_ACCOUNT_LIMITS = ("five_hour", "seven_day")


def _limits(usage) -> tuple:
    if usage is None or not getattr(usage, "ok", False):
        return ()
    return tuple(getattr(usage, "limits", ()) or ())


def _key(limit) -> str:
    return str(getattr(limit, "key", "") or "")


def _spent(limit) -> bool:
    pct = getattr(limit, "percent", None)
    return isinstance(pct, (int, float)) and pct >= EXHAUSTED_PCT


def stopping_limits(provider: str, usage) -> list:
    """The limits of a reading that stop every model on that login: all of
    them, except Claude's per-model weeks (`unavailable_models`)."""
    limits = _limits(usage)
    if provider == "claude":
        return [l for l in limits if _key(l) not in CLAUDE_MODEL_LIMITS]
    return list(limits)


def has_room(provider: str, usage) -> bool | None:
    """True when the reading shows room on every limit that stops the whole
    login, False when one is spent, None when there is no good reading."""
    limits = stopping_limits(provider, usage)
    if not _limits(usage):
        return None
    return not any(_spent(l) for l in limits)


def used_pct(provider: str, usage) -> float:
    """The fullest stopping limit's percentage (100 when unknown)."""
    pcts = [float(l.percent) for l in stopping_limits(provider, usage)
            if isinstance(getattr(l, "percent", None), (int, float))]
    return max(pcts) if pcts else EXHAUSTED_PCT


def spent_until(provider: str, usage) -> float | None:
    """The latest reset among the spent stopping limits, or None."""
    times = [l.resets_at for l in stopping_limits(provider, usage)
             if _spent(l) and getattr(l, "resets_at", None)]
    return max(times) if times else None


def unavailable_models(provider: str, usage) -> frozenset:
    """Model families a reading says that login cannot run now: Claude's
    spent per-model weeks. Empty for every other provider."""
    if provider != "claude":
        return frozenset()
    return frozenset(CLAUDE_MODEL_LIMITS[_key(l)] for l in _limits(usage)
                     if _key(l) in CLAUDE_MODEL_LIMITS and _spent(l))


def model_blocked(value: str, unavailable) -> bool:
    """Whether `value` is of a model family in `unavailable`."""
    return _blocked(value, unavailable)


def _blocked(value: str, unavailable) -> bool:
    low = (value or "").lower()
    return any(family in low for family in unavailable)


def model_catalog(provider: str, account) -> tuple:
    """((label, value), ...) the login offers, strongest first, "Default"
    (value "") first of all. Codex and Grok read the login's own cached
    catalog; the others list what the CLI version offers everyone."""
    home = accounts.home_of(account) if account is not None else ""
    if provider == "openai" and home:
        return providers.codex_available_models(home)
    if provider == "grok" and home:
        return providers.grok_available_models(home)
    prov = providers.get(provider)
    return tuple(prov.models) if prov is not None else (("Default", ""),)


# providers whose catalog is the login's own (its plan decides what it
# lists); the others list what the CLI version offers every login
PER_LOGIN_CATALOG = ("openai", "grok")

# providers whose picker greys out the models the login's plan lacks
# (`model_choices`); Gemini does it on its own, from `agy models`
PLAN_GATED = ("openai", "claude")


def codex_homes(registry=None) -> list:
    """Every Codex login's folder, the main one first."""
    reg = registry or accounts.load()
    return [accounts.home_of(acc) for acc in reg.accounts("openai")]


def model_choices(provider: str, account, registry=None) -> tuple:
    """((label, value, state), ...) a picker offers for `account`: the
    models its plan includes first (providers.MODEL_OK), then the ones it
    lacks (providers.MODEL_UNAVAILABLE), which the dialogs grey out. A
    Codex login's plan is its own catalog, beside every other login's;
    a Claude login's is its subscription (providers.CLAUDE_PLAN_LACKS)."""
    if account is None:
        account = accounts.main_account(provider)
    if provider == "openai":
        others = [h for h in codex_homes(registry)
                  if h != accounts.home_of(account)]
        return providers.codex_model_choices(accounts.home_of(account),
                                             others)
    if provider == "claude":
        st = accounts.status(account)
        return providers.claude_model_choices(
            st.plan if st.signed_in else "",
            accounts.claude_extra_usage(account))
    return tuple((label, value, providers.MODEL_OK)
                 for label, value in model_catalog(provider, account))


def fallback_model(provider: str, current: str, catalog,
                   unavailable=frozenset()) -> tuple:
    """(model value, same) for an agent on `current` moving to a login that
    offers `catalog` and cannot run the model families in `unavailable`.
    The same model when that login can run it; else the first the login
    lists, which the CLI orders strongest first. "" (the CLI's own
    default) stays "" unless the default is a family that login can't run
    now, which only a Claude reading can say."""
    values = [v for _l, v in catalog if v]
    if not current:
        resolved = (providers.user_default_model() if provider == "claude"
                    else "")
        if not _blocked(resolved, unavailable):
            return "", True
    elif not _blocked(current, unavailable) and (
            current in values or provider not in PER_LOGIN_CATALOG
            or not values):
        return current, True
    best = next((v for v in values if not _blocked(v, unavailable)), "")
    return best, best == current


def model_label(catalog, value: str) -> str:
    for label, v in catalog:
        if v == value:
            return label
    return value or "Default"


@dataclass(frozen=True)
class Candidate:
    """A login an agent could move to, with its reading."""
    account: object        # accounts.Account
    usage: object
    used: float            # the fullest stopping limit, percent
    usage_text: str


def logins(provider: str, registry=None) -> list:
    """Every login of `provider` that has signed in, main first."""
    reg = registry or accounts.load()
    return [a for a in reg.accounts(provider) if accounts.has_login(a)]


def others(provider: str, current: str, registry=None) -> list:
    """The signed-in logins an agent on `current` could move to."""
    return [a for a in logins(provider, registry) if a.id != (current or "")]


def candidates(provider: str, readings: dict) -> list:
    """Candidates with room, most room first. `readings` maps each login
    (accounts.Account) to its usage reading."""
    out = []
    for acc, usage in readings.items():
        if has_room(provider, usage):
            out.append(Candidate(acc, usage, used_pct(provider, usage),
                                 accounts.usage_text(usage)))
    out.sort(key=lambda c: (c.used, c.account.id != ""))
    return out


# --------------------------------------------------------- switch back ---

def switch_back_record(account: str, model: str, effort: str,
                       reset_at: float | None, now: float | None = None,
                       exact: bool = True) -> dict:
    """What `AgentSpec.switch_back` holds: the login an agent was moved off,
    the model and effort it ran there and when that login's limit resets.
    `exact`: that reset can be trusted on its own (a dated clock, or one
    that is not a 7-day window's bare clock, which may be days out)."""
    now = time.time() if now is None else now
    return {"v": RECORD_VERSION, "account": account or "",
            "model": model or "", "effort": effort or "",
            "reset_at": float(reset_at or 0.0), "at": float(now),
            "exact": bool(exact)}


def clean_record(value) -> dict:
    """A record read from the session file, checked, or {}."""
    if not isinstance(value, dict):
        return {}
    acc, model, effort = (value.get("account"), value.get("model"),
                          value.get("effort"))
    reset_at, at = value.get("reset_at", 0.0), value.get("at", 0.0)
    if not all(isinstance(x, str) for x in (acc, model, effort)):
        return {}

    def num(x):
        return isinstance(x, (int, float)) and not isinstance(x, bool) \
            and 0 <= x < 1e11
    if not num(reset_at) or not num(at) or not at:
        return {}
    if len(model) > 120 or len(effort) > 40 or len(acc) > 80:
        return {}
    exact = value.get("exact", True)
    return switch_back_record(acc, model, effort, reset_at, at,
                              exact if isinstance(exact, bool) else False)


def switch_back_due(record: dict, now: float) -> bool:
    """Whether the original login's reset has passed (or, with none known,
    SWITCH_BACK_UNKNOWN_S since the move), so its usage is worth reading."""
    if not record:
        return False
    if record.get("reset_at"):
        return now >= record["reset_at"] + SWITCH_BACK_GRACE_S
    return now >= record.get("at", now) + SWITCH_BACK_UNKNOWN_S


# ------------------------------------------------------------ reviewers ---

def reviewer_accounts(registry=None, environ=None) -> dict:
    """{provider: [{"id", "label", "env", "unset"}]} of the signed-in
    logins a reviewer of that provider can be retried on, main first. The
    runner applies `env` and removes `unset` (the main login is the CLI's
    own folder: AI Hive's own value of the variable, or none)."""
    import os
    environ = os.environ if environ is None else environ
    out = {}
    for provider in ("openai", "claude"):
        found = logins(provider, registry)
        if len(found) < 2:
            continue
        out[provider] = [_login_row(acc, environ) for acc in found]
    return out


def _login_row(acc, environ) -> dict:
    """One login as the reviewers file carries it: the folder variable to
    set, or to remove for the main login (the CLI's own folder: AI Hive's
    own value of the variable, or none)."""
    var = accounts.HOME_VAR[acc.provider]
    if acc.is_main:
        own = (environ.get(var) or "").strip()
        return {"id": "", "label": acc.label,
                "env": {var: own} if own else {},
                "unset": [] if own else [var]}
    return {"id": acc.id, "label": acc.label,
            "env": accounts.account_env(acc), "unset": []}


def reviewer_logins(registry=None, environ=None) -> dict:
    """{provider: row} of the login each reviewer provider runs on: the
    one new agents of that provider start on (`accounts.active_account`,
    the pill's), whatever login the reviewing agent itself is on. Only for
    a provider with an extra login, and not for a picked login that has
    never signed in: there the reviewer keeps the agent's own login, as
    before AI Hive had accounts."""
    import os
    environ = os.environ if environ is None else environ
    reg = registry or accounts.load()
    out = {}
    for provider in ("openai", "claude"):
        if len(reg.accounts(provider)) < 2:
            continue
        acc = (reg.find(provider, reg.active(provider))
               or accounts.main_account(provider))
        if accounts.login_known(acc) is False:
            continue
        out[provider] = _login_row(acc, environ)
    return out
