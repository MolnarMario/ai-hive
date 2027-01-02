"""The team a new workspace starts with: an integrator and any number of
implementers, each in its own lane, with who reviews them.

The New Workspace dialog's team panel (app/widgets/lane_team_panel.py) makes
one of these when Lanes is ticked, and MainWindow._start_team opens its
agents once the workspace is there. "Make this the default for new
workspaces" saves it under the session's "ui" key as `workspace_default`,
so the next dialog opens with Lanes ticked and the same team. {} means no
default: Lanes starts unticked.

A team is plain data:

    integrator            start with one?
    integrator_model, integrator_effort
    integrator_reviewers  who reviews its pull request ([] = the default)
    rows                  [{"provider", "model", "effort", "count",
                            "reviewers"}], one per implementer setup
    own_reviewers         each row uses its own `reviewers`, else all use
    reviewers             this one list ([] = the default)

A row keeps its model and effort at count 0, so a saved default remembers
what a provider was set to. The integrator a team starts with is always
Claude; the user can give the role to another CLI's agent later
(WorkspaceManager.can_integrate).

Qt-free.
"""

from . import providers, reviewers

# far above what a dialog makes, so a broken session file can't grow one
MAX_ROWS = 24
MAX_COUNT = 99


def _text(value) -> str:
    return value if isinstance(value, str) and len(value) <= 120 else ""


def _count(value) -> int:
    return min(max(value, 0), MAX_COUNT) if type(value) is int else 0


def clean_team(raw) -> dict:
    """A saved team as the panel reads it, {} when `raw` is not one (a
    hand-edited or future session file). A row of a provider AI Hive
    doesn't know is dropped."""
    if not isinstance(raw, dict) or not isinstance(raw.get("rows"), list):
        return {}
    rows = []
    for item in raw["rows"][:MAX_ROWS]:
        if (not isinstance(item, dict)
                or item.get("provider") not in providers.AI_PROVIDER_KEYS):
            continue
        rows.append({"provider": item["provider"],
                     "model": _text(item.get("model")),
                     "effort": _text(item.get("effort")),
                     "count": _count(item.get("count")),
                     "reviewers": reviewers.clean(item.get("reviewers"))
                     or []})
    return {
        "integrator": raw.get("integrator") is True,
        "integrator_model": _text(raw.get("integrator_model")),
        "integrator_effort": _text(raw.get("integrator_effort")),
        "integrator_reviewers": reviewers.clean(
            raw.get("integrator_reviewers")) or [],
        "rows": rows,
        "own_reviewers": raw.get("own_reviewers") is True,
        "reviewers": reviewers.clean(raw.get("reviewers")) or [],
    }


def agent_count(team: dict) -> int:
    """How many agents `team` opens."""
    if not team:
        return 0
    return int(team["integrator"]) + sum(r["count"] for r in team["rows"])


def workspace_reviewers(team: dict) -> dict:
    """{role: list} for the new workspace (Workspace.reviewers), only what
    differs from the default. With reviewers per row the workspace's
    implementer list stays the default: it is what an agent added later
    gets."""
    out = {}
    if not team:
        return out
    if team["integrator"]:
        out["integrator"] = team["integrator_reviewers"]
    if not team["own_reviewers"]:
        out["lane"] = team["reviewers"]
    return {role: rs for role, rs in out.items()
            if rs and not reviewers.is_default(rs)}


def suggested_reviewers(provider: str, found=None) -> list:
    """The reviewers a row of `provider` starts on when each has its own:
    the default, unless that would have a CLI review its own model's work.
    A second model catches what the first misses, so Codex implementers
    start on Claude. `found` {provider: installed}: a CLI that isn't there
    is not suggested."""
    default = [dict(r) for r in reviewers.DEFAULT_REVIEWERS]
    if default[0]["provider"] != provider:
        return default
    other = next((p for p in reviewers.REVIEWER_PROVIDERS
                  if p != provider and (found or {}).get(p, True)), "")
    return reviewers.clean([{"provider": other}]) or default
