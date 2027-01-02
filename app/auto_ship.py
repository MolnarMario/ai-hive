"""Auto-ship: the integrator ships on its own once the lanes the user named
are done, so the user can hand out tasks and walk away.

Off by default, per workspace, and only the user turns it on (the
integrator chip's Auto-ship...). It is the user's own Ship finished lanes,
given ahead of time: AI Hive types the same request into the integrator
(MainWindow._fire_auto_ship), never a merge of its own. Three ways:

* every lane: ships once every lane in the workspace that holds work is
  flagged "Task done". A lane with nothing of its own (no commit, nothing
  uncommitted, its agent idle) has no task to wait for and is left out, or
  one spare agent would hold the ship forever. It stays on after a ship.
* picked lanes: ships just those lanes once each is flagged, leaving every
  other lane for the user to check first. A picked lane leaves the pick
  once it is shipped, and auto-ship turns itself off when the pick is
  empty.
* stages: groups of lanes in an order the user approved once, one request
  per group, each after the one before it landed (staged_ship.py). That
  record is kept under "stages". While it is on or paused the two ways above
  are off, and one that can't be read turns everything off.

Before it asks, the integrator waits SETTLE_S with the same flags and then
needs a lane read that began after the wait (LaneView.read_at): an agent
that flagged, then kept going, or a lane flagged twice in a row, is seen
before anything ships. A flagged commit it already asked about (`sent`)
holds the ship until the base has it or a newer flag replaces it, so a
ship the integrator could not finish is never asked for again behind the
user's back. `sent` is saved with the setting: a restart while a ship is
in flight must not ask a second time.

Qt-free: MainWindow feeds it the lanes and acts on the plan.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

# how long the flags must hold before the integrator is asked. Nothing rests on
# it being long: the flag is verified, its lane clean and its agent idle before
# the wait starts, and a fresh read has to say so again after it
SETTLE_S = 20.0
# how often MainWindow looks again while auto-ship is on
TICK_MS = 5000


def lane_key(root: str) -> str:
    """A lane folder compared as a Windows path."""
    return os.path.normcase(os.path.normpath(root or ""))


def clean(raw=None) -> dict:
    """A saved or edited setting, made safe: {"on", "all", "uids", "sent"}.
    `uids` are the picked agents' spec.uid; `sent` the [lane key, sha]
    pairs already asked about."""
    raw = raw if isinstance(raw, dict) else {}
    # a hand-edited or damaged session must not stop the window opening
    got_uids = raw.get("uids")
    got_sent = raw.get("sent")
    uids = [u for u in (got_uids if isinstance(got_uids, list) else [])
            if isinstance(u, str) and u]
    sent = [[k, s] for k, s in (p for p in (got_sent if isinstance(
                got_sent, list) else [])
                                if isinstance(p, (list, tuple))
                                and len(p) == 2)
            if isinstance(k, str) and isinstance(s, str) and k and s]
    scope = raw.get("all", True)
    cfg = {"on": raw.get("on") is True and isinstance(scope, bool),
           # a scope that is not a plain bool never widens to every lane
           # while armed: it loads off
           "all": scope if isinstance(scope, bool) else True,
           "uids": list(dict.fromkeys(uids)),
           "sent": sent}
    if cfg["on"] and not cfg["all"] and not cfg["uids"]:
        cfg["on"] = False       # nothing picked ships nothing
    if raw.get("stages") is not None:
        from . import staged_ship       # it builds on this module
        cfg["stages"] = staged_ship.clean(raw["stages"])
        if cfg["stages"]["status"] != staged_ship.DONE:
            # stages that are on, paused or unreadable never leave another
            # way armed beside them
            cfg["on"] = False
    return cfg


def stages(cfg) -> dict | None:
    """The staged record that still has something to ship, else None."""
    got = cfg.get("stages") if isinstance(cfg, dict) else None
    return got if got and got.get("status") in ("on", "paused") else None


def owns(cfg) -> bool:
    """Auto-ship is what asks this workspace's integrator to ship, in any of
    its ways. Paused stages count: they go on from where they are."""
    return is_on(cfg) or stages(cfg) is not None


def disarmed(cfg) -> dict:
    """`cfg` turned off, keeping `sent`: a ship still in flight when the
    integrator role moves must not be asked for again once it is back on.
    Stages are paused: the user goes on with the integrator there is then."""
    cfg = clean({**clean(cfg), "on": False, "uids": []})
    if stages(cfg):
        from . import staged_ship
        cfg["stages"] = staged_ship.paused(
            cfg["stages"], "The integrator changed. Resume to go on with "
            "the one there is now.")
    return cfg


def scope_of(cfg) -> tuple:
    """What the user set, without the `sent` bookkeeping: (on, all, uids)."""
    cfg = clean(cfg)
    return (cfg["on"], cfg["all"], tuple(cfg["uids"]))


def is_on(cfg) -> bool:
    return bool(isinstance(cfg, dict) and cfg.get("on"))


@dataclass
class Lane:
    """One lane as auto-ship weighs it. Agents sharing a lane are one Lane
    with all their uids; `working` is any of them busy or waiting."""
    uids: tuple
    name: str
    root: str
    view: object = None         # lanes.LaneView, None before the first read
    working: bool = False

    @property
    def key(self) -> str:
        return lane_key(self.root)


@dataclass
class Plan:
    """What auto-ship would do now. `ship` is non-empty only when every
    lane it waits for is done; `waiting` says, per lane, why not yet."""
    ship: list = field(default_factory=list)
    waiting: list = field(default_factory=list)

    @property
    def ready(self) -> bool:
        return bool(self.ship) and not self.waiting

    def signature(self) -> tuple:
        """The flagged commits it would ship: a new one restarts the wait."""
        return tuple(sorted((ln.key, ln.view.done) for ln in self.ship))


def _readable(view) -> bool:
    """A read that says what the lane holds: a missing folder or a failed
    git read says nothing, so it neither empties a lane nor clears a flag."""
    return view is not None and view.exists and not view.error


def _has_work(lane: Lane) -> bool:
    v = lane.view
    return (lane.working or not _readable(v)
            or bool(v.done or v.ahead or v.dirty))


def plan(lanes_: list, cfg) -> Plan:
    """Which lanes to ship now, if any. `lanes_` excludes the integrator."""
    out = Plan()
    if not is_on(cfg):
        return out
    sent = {(k, s) for k, s in cfg.get("sent") or []}
    if cfg.get("all"):
        members = [ln for ln in lanes_ if _has_work(ln)]
    else:
        picked = set(cfg.get("uids") or [])
        members = [ln for ln in lanes_ if picked & set(ln.uids)]
    for ln in members:
        v = ln.view
        if v is None:
            out.waiting.append(f"{ln.name}: its lane has not been read yet")
        elif not v.exists:
            out.waiting.append(f"{ln.name}: its lane folder is missing")
        elif v.error:
            out.waiting.append(f"{ln.name}: its lane could not be read")
        elif not v.done:
            out.waiting.append(f"{ln.name} is not done yet")
        elif v.done_issues:
            # the agent's flag alone: no finished review of those files,
            # or work left uncommitted (lanes._done_issues)
            out.waiting.append(f"{ln.name}'s \"Task done\" is not "
                               f"verified: {v.issues_text()}")
        elif ln.working:
            out.waiting.append(f"{ln.name} is still working")
        elif v.head and v.head != v.done:
            # commits after the flag: a new task under way. Ship finished
            # lanes can still ship the flagged snapshot on a click.
            out.waiting.append(f"{ln.name} has commits after its "
                               f"\"Task done\"")
        elif (ln.key, v.done) in sent:
            out.waiting.append(f"{ln.name}: the work already sent to the "
                               f"integrator is not in the base yet")
        else:
            out.ship.append(ln)
    return out


def prune_sent(cfg: dict, lanes_: list) -> list:
    """`sent` without the pairs that no longer hold anything back: the lane
    is gone, or it was read and no longer shows that flag (the base has it,
    or a newer flag replaced it). A lane not read yet, or whose read failed
    (folder missing, git error), keeps its pairs: a repair can bring the
    same flag back."""
    by_key = {ln.key: ln for ln in lanes_}
    keep = []
    for k, s in cfg.get("sent") or []:
        ln = by_key.get(k)
        if ln is None:
            continue
        if _readable(ln.view) and ln.view.done != s:
            continue
        keep.append([k, s])
    return keep


def describe(cfg, names: dict) -> str:
    """What auto-ship waits for, in a few words: "off", "every lane", or
    the picked agents' names. `names` maps a uid to its agent's name."""
    if not is_on(cfg):
        return "off"
    if cfg.get("all"):
        return "every lane"
    picked = [names[u] for u in cfg.get("uids") or [] if u in names]
    return ", ".join(dict.fromkeys(picked)) or "nothing picked"
