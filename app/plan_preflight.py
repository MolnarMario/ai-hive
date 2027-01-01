"""Is a Hive Plan ready to start? Judges a plan (app/plans.py) against what
was observed on this PC (plan_contracts.Capabilities).

    required_assets(plan) -> the repo files its text links to
    check(plan, capabilities) -> Readiness, for this very revision
    offline(plan) -> what the text alone shows, with no workspace at hand

PURE. Nothing here looks at the disk, runs a CLI, sends text or changes a
setting. The dispatcher observes, this judges, and only the user acts.

NEVER GUESS. What could not be found out (Check.ok None, an asset or a
provider nobody reported) blocks like a no. An unavailable model is a
blocker that names what there is, never a quiet swap: app/reviewers.py turns
a reviewer it doesn't know into its default, so each one is held against
`reviewers.clean` here first.

ONE FINDING PER PLACE. A profile that can't run is reported at every task
and field that names it, so each card shows its own reason. For one use of a
profile only the first of installed and signed in is told: without those the
rest can't be known. The same goes for the target branch and the linked
files when the repository itself is the problem.

ASSETS are what the text LINKS to, as Markdown or as an <img>. A path in
backticks or plain words is not one: that is how a plan names a file a task
will create, and asking for it up front would block every such plan. The
planning brief (app/plan_interview.py) tells planners so. A link that leaves
the repository is a blocker by itself, since a new lane has only what is
committed.

BLOCKER or WARNING. All that would stop a run or make its result a guess
blocks. Usage, load and card count only warn: the user may well start a long
plan on a low limit that resets halfway. So does one file in two tasks of a
stage: lanes merge, and a stage more for it costs a whole test run.

Qt-free.
"""

from __future__ import annotations

import posixpath
import re
from typing import NamedTuple
from urllib.parse import unquote

from . import plans, providers, reviewers
from .plan_contracts import (APPROVAL, BLOCKER, INVALID, SETUP, USAGE, WARNING,
                             Capabilities, Check, Finding, ProviderCapability,
                             Readiness)
from .plans import Plan, Profile

LOW_USAGE = 20.0                # percent left, at or below which it warns
MANY_AGENTS = 16                # open in the whole app: heavy on most PCs
# workspace_manager.MAX_AGENTS_PER_WORKSPACE, which needs Qt to import. A
# smoke check holds the two together. The integrator is one of them.
WORKSPACE_AGENTS = 12

# what a profile is used for
_TASK, _INTEGRATOR, _REVIEWER = "task", "integrator", "reviewer"


# ------------------------------------------------------ the plan's text ---

class _Block(NamedTuple):
    """Lines that belong together (a paragraph or one list item), with code
    blanked out. Positions are kept, so a match still knows its line."""
    task: str                   # "" outside a task
    section: str                # a section's key, "" in a stage or task
    owner: object               # the Stage or Task, else the Plan
    first: int                  # line of the first one, in Plan.source
    text: str

    def line(self, pos: int) -> int:
        return self.first + self.text.count("\n", 0, pos)

    def field(self, pos: int) -> str:
        if self.section:
            return self.section
        no = self.line(pos)
        return next((name for name, (first, last) in self.owner.spans.items()
                     if first <= no <= last), "")


_CODE = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)", re.S)
_PROSE = ("goal", "decisions", "open questions", "needs from the user")


def _blocks(plan: Plan):
    """Every block of prose. The parser's own split decides what is a
    heading and what is fenced, so the two can't read a file differently."""
    _title, _line, sections = plans._split(plan.source, plans._Errors())
    for sec in sections:
        if sec.kind == "stage":
            stage = plan.stages[sec.number - 1]
            yield from _section_blocks(sec, "", "", stage)
            for t in sec.tasks:
                yield from _section_blocks(t, t.name, "", plan.task(t.name))
        elif sec.kind in _PROSE:
            yield from _section_blocks(sec, "", sec.kind, plan)


def _section_blocks(sec, task: str, section: str, owner):
    run: list = []
    for ln in [*sec.lines, None]:
        ends = ln is None or ln.blank or ln.fenced
        if run and (ends or plans._ITEM.fullmatch(ln.text)):
            text = _CODE.sub(lambda m: re.sub(r"[^\n]", " ", m[0]),
                             "\n".join(x.text for x in run))
            yield _Block(task, section, owner, run[0].no, text)
            run = []
        if not ends:
            run.append(ln)


# ---------------------------------------------------------------- assets ---

# [text](here), also with one level of brackets in it; the text itself may
# start on an earlier line. [name]: here. <img src="here">
_LINK = re.compile(r"(?<!\\)\]\(([^()\n]*(?:\([^()\n]*\)[^()\n]*)*)\)")
_REF = re.compile(r"^ {0,3}\[(?!\^)[^\]\n]+\]:[ \t]*(<[^>\n]*>|\S+)"
                  r"(?:[ \t]+(?:\"[^\"\n]*\"|'[^'\n]*'))?[ \t]*$", re.M)
_HTML = re.compile(r"<(?:img|a)\b[^>]*?\b(?:src|href)\s*=\s*[\"']([^\"'\n]+)",
                   re.I)
_LINK_TITLE = re.compile(r"[ \t]+(?:\"[^\"]*\"|'[^']*')$")
_ABSOLUTE = re.compile(r"[A-Za-z]:[\\/]|\\\\|~[\\/]|file:", re.I)
_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]+:|//")
_LINE_SUFFIX = re.compile(r"(\.[A-Za-z0-9]+):\d+(?::\d+)?$")


class _Asset(NamedTuple):
    path: str
    inside: bool                # in the repository
    block: _Block
    pos: int


def _asset_path(link: str):
    """(path, whether it is in the repo), or None for a URL or an anchor."""
    link = link.strip()
    link = link[1:].split(">")[0] if link.startswith("<") \
        else _LINK_TITLE.sub("", link)
    link = _LINE_SUFFIX.sub(r"\1", link.strip())
    if _ABSOLUTE.match(link):
        return link, False
    if _SCHEME.match(link):
        return None
    path = unquote(link.split("#")[0].split("?")[0]).replace("\\", "/")
    if not path.strip():
        return None
    # a leading / is the repo's root, as on GitHub
    path = posixpath.normpath(path.lstrip("/") or ".")
    if path == ".":
        return None
    if path == ".." or path.startswith("../") or not path.isprintable():
        return link, False
    return path, True


def _assets(plan: Plan):
    for block in _blocks(plan):
        links = [m for pattern in (_LINK, _REF, _HTML)
                 for m in pattern.finditer(block.text)]
        for m in sorted(links, key=lambda m: m.start(1)):
            got = _asset_path(m[1])
            if got:
                yield _Asset(*got, block, m.start(1))


def required_assets(plan: Plan) -> tuple:
    """The repo files the plan's text links to, relative to the repo with
    forward slashes, each once and in document order. No URLs."""
    return tuple(dict.fromkeys(a.path for a in _assets(plan) if a.inside))


# -------------------------------------------------------------- the check ---

def check(plan: Plan, capabilities: Capabilities) -> Readiness:
    """All that keeps this revision from starting, and what the user should
    know before it does."""
    found = [*_approval(plan, capabilities), *_text(plan),
             *_ownership(plan), *_workspace(plan, capabilities),
             *_asset_findings(plan, capabilities),
             *_profiles(plan, capabilities),
             *_integrator(plan, capabilities), *_warnings(plan, capabilities)]
    return Readiness(plan.revision, tuple(sorted(
        dict.fromkeys(found), key=lambda f: (f.level != BLOCKER, f.line))))


def offline(plan: Plan) -> tuple:
    """(the choices a draft still has open, what in the text would keep it
    from starting), each a tuple of Finding by line. For Validate
    (app/plan_check.py): nothing about this PC is known or asked."""
    outside = Capabilities()
    setup = [*_text(plan), *_ownership(plan), *_sizes(plan),
             *(f for f in _asset_findings(plan, outside)
               if f.kind == INVALID)]
    for task, owner, field, role, name in _uses(plan):
        if role == _REVIEWER:
            setup += [_blocker(INVALID, message, task, field,
                               owner.line_of(field))
                      for message in _review_shape(plan.profile(name))]
    return tuple(_open_items(plan)), tuple(sorted(
        dict.fromkeys(setup), key=lambda f: f.line))


def _blocker(kind: str, message: str, task: str = "", field: str = "",
             line: int = 0) -> Finding:
    return Finding(BLOCKER, kind, message, task, field, line)


def _problem(got: Check, no: str, whether: str) -> str:
    """What to tell the user about one observation, "" when it is good."""
    if got.ok is True:
        return ""
    if got.detail:
        return got.detail
    return no if got.ok is False else (
        f"Could not find out whether {whether}. Check it, then try again.")


def _approval(plan: Plan, caps: Capabilities):
    if plan.state != plans.FINAL:
        yield _blocker(APPROVAL, "The plan is still a draft. Settle what is "
                       "open, then set state to final.", "", "state",
                       plan.line_of("state"))
    yield from _open_items(plan)
    # a draft has nothing to approve yet
    if plan.state == plans.FINAL and caps.approved_revision != plan.revision:
        yield _blocker(APPROVAL, "You confirmed another version of this plan. "
                       "Read the changes and confirm this one."
                       if caps.approved_revision else
                       "Read the plan and confirm it.")


def _open_items(plan: Plan):
    for item in plan.unresolved():
        if isinstance(item, plans.Need):
            yield _blocker(APPROVAL, f"Get ready: {item.text}", "",
                           "needs from the user", item.line)
        else:
            yield _blocker(APPROVAL, f"Answer: {item.text}", "",
                           "open questions", item.line)


# Only wording that can't be meant as a feature: "Add a TODO list" is a fine
# task. Backticks are the way out when one is meant literally.
_PLACEHOLDER = re.compile(
    r"\b(?:TBD|TBC)\b|\b(?:TODO|FIXME|XXX)(?=\s*:)|\?\?\?"
    r"|(?i:\bto be (?:decided|determined)\b"
    r"|<(?:insert|placeholder|fill in|todo|tbd)\b[^<>\n]*>"
    r"|\[(?:insert|placeholder|fill in|todo|tbd)\b[^\[\]\n]*\](?!\())")
_NOTHING = re.compile(r"(?:none|nothing|n/?a|same(?: as above)?|-+|\.{2,}"
                      r"|\?+)\.?", re.I)


def _text(plan: Plan):
    for b in _blocks(plan):
        if b.section in ("open questions", "needs from the user"):
            continue            # _approval has those
        for m in _PLACEHOLDER.finditer(b.text):
            yield _blocker(INVALID, f"\"{m[0]}\" is still a placeholder. "
                           "Decide it, or put it in backticks if it is meant "
                           "literally.", b.task, b.field(m.start()),
                           b.line(m.start()))
    empty = [(s, "", "pass", s.passes) for s in plan.stages]
    empty += [(t, t.id, name, getattr(t, name)) for t in plan.tasks
              for name in ("owns", "accept", "verify")]
    for owner, task, name, value in empty:
        if _NOTHING.fullmatch(value.strip()):
            yield _blocker(INVALID, f"\"{name}: {value}\" says nothing an "
                           "agent can work by. Write down what it is.", task,
                           name, owner.line_of(name))


# ownership is free text, so only paths can be compared: a folder ending in
# /, a file with an extension below a folder, or either (a bare file name
# too) in backticks. `search()` is no path, and two tasks may both name it.
_OWNED = re.compile(r"`([\w./\\ -]*(?:[/\\]|\.[A-Za-z]\w*))`"
                    r"|(?<![\w./\\-])((?:[\w.-]+[/\\])+"
                    r"(?:[\w-][\w.-]*\.[A-Za-z]\w*)?)(?![\w/\\])")
_EXCEPT = re.compile(r"\b(?:except|excluding|but|not|without)\b", re.I)


def _paths(text: str) -> set:
    found = ((a or b).strip().replace("\\", "/").lower()
             for a, b in _OWNED.findall(text))
    return {p.removeprefix("./") for p in found if p.strip("./")}


def _covers(paths: set, path: str) -> bool:
    return any(path == p or (p.endswith("/") and path.startswith(p))
               for p in paths)


def _ownership(plan: Plan):
    """Two tasks that run side by side and both claim one file."""
    for stage in plan.stages:
        seen: list = []
        for t in stage.tasks:
            cut = _EXCEPT.search(t.owns)
            end = cut.start() if cut else len(t.owns)
            mine, spared = _paths(t.owns[:end]), _paths(t.owns[end:])
            for other, theirs, their_spared in seen:
                both = sorted(
                    {p for p in mine if _covers(theirs, p)
                     and not _covers(their_spared, p)}
                    | {p for p in theirs if _covers(mine, p)
                       and not _covers(spared, p)})
                if both:
                    yield Finding(
                        WARNING, INVALID, f"{t.id} and {other} both change "
                        f"{', '.join(both)} in stage {stage.number}. The "
                        "integrator merges the two. If they rewrite the same "
                        "part of it, one task for both is safer.",
                        t.id, "owns", t.line_of("owns"))
            seen.append((t.id, mine, spared))


def _workspace(plan: Plan, caps: Capabilities):
    repo = _problem(caps.repository, "This folder is not a Git repository "
                    "with a remote that can be used. Set one up first.",
                    "this is a Git repository with a usable remote")
    if repo:
        yield _blocker(SETUP, repo)
    if not repo or caps.target.ok is False:
        text = _problem(caps.target, f"The branch {plan.target} is not on the "
                        "remote. Push it, or change target.",
                        f"the branch {plan.target} is there")
        if text:
            yield _blocker(SETUP, text, "", "target", plan.line_of("target"))
    for got, no, whether in (
            (caps.test_environment, "The project's tests can't run here. Set "
             "up their environment first.", "the project's tests can run"),
            (caps.stays_awake, "This PC may go to sleep during the run. "
             "Change its power settings first.", "this PC stays awake"),
            (caps.no_auto_ship, "This workspace's Auto-ship is on and would "
             "ship beside the plan. Turn it off first.",
             "the workspace's Auto-ship is off"),
            (caps.no_active_plan, "Another plan is active in this workspace. "
             "Finish or cancel it first.",
             "another plan is active in this workspace")):
        text = _problem(got, no, whether)
        if text:
            yield _blocker(SETUP, text)
    yield from _sizes(plan)


def _sizes(plan: Plan):
    for stage in plan.stages:
        # the integrator has a card there too
        if len(stage.tasks) >= WORKSPACE_AGENTS:
            yield _blocker(INVALID, f"Stage {stage.number} has "
                           f"{len(stage.tasks)} tasks. A workspace holds "
                           f"{WORKSPACE_AGENTS} agents, the integrator "
                           "included, so split the stage.", line=stage.line)


def _asset_findings(plan: Plan, caps: Capabilities):
    known = dict(caps.assets)
    readable = caps.repository.ok is True and caps.target.ok is True
    for a in _assets(plan):
        if not a.inside:
            text = (f"{a.path} is outside the repository, so the agents' "
                    "lanes won't have it. Add the file to the project and "
                    "link it there.")
        else:
            got = known.get(a.path, Check())
            if got.ok is None and not readable:
                continue
            text = _problem(got, f"{a.path} is not in {plan.target}, so the "
                            "agents won't have it. Commit it there, or fix "
                            "the link.", f"{a.path} is in {plan.target}")
        if text:
            yield _blocker(SETUP if a.inside else INVALID, text, a.block.task,
                           a.block.field(a.pos), a.block.line(a.pos))


# -------------------------------------------------------------- profiles ---

def _name(provider: str) -> str:
    known = providers.get(provider)
    return known.display if known else provider


def _uses(plan: Plan):
    """(task id, its record, field, role, profile name) for each use."""
    for owner, task, role in [(plan.integrator, "", _INTEGRATOR),
                              *((t, t.id, _TASK) for t in plan.tasks)]:
        yield task, owner, "agent", role, owner.agent
        for name in owner.reviewers:
            yield task, owner, "reviewers", _REVIEWER, name


def _profiles(plan: Plan, caps: Capabilities):
    for task, owner, field, role, name in _uses(plan):
        for kind, message in _profile(plan.profile(name), role, caps):
            yield _blocker(kind, message, task, field, owner.line_of(field))


def _review_shape(p: Profile):
    """Why `p` could be a reviewer on no PC: one message, or nothing."""
    who = _name(p.provider)
    if p.provider not in reviewers.REVIEWER_PROVIDERS:
        can = " and ".join(_name(k) for k in reviewers.REVIEWER_PROVIDERS)
        yield (f"{who} can't review, so {p.name} can't be a reviewer. "
               f"{can} can.")
    elif reviewers.clean([p.reviewer()]) != [p.reviewer()]:
        takes = ", ".join(reviewers.EFFORTS[p.provider])
        yield (f"{p.name} can't review as {p.model} / {p.effort}. {who} "
               f"reviews at {takes}.")


def _profile(p: Profile, role: str, caps: Capabilities):
    """(kind, message) for each reason `p` can't do this job here."""
    who = _name(p.provider)
    if role == _REVIEWER:
        wrong = list(_review_shape(p))
        if wrong:
            yield INVALID, wrong[0]
            return
    cap = caps.provider(p.provider) or ProviderCapability(p.provider)
    for got, no, whether in (
            (cap.installed, f"{who} is not installed. Install it, or change "
             f"the profile {p.name}.", f"{who} is installed"),
            (cap.signed_in, f"{who} is not signed in. Sign in, or change the "
             f"profile {p.name}.", f"{who} is signed in")):
        text = _problem(got, no, whether)
        if text:
            yield SETUP, text
            return
    yield from _model(p, who, cap)
    if role == _REVIEWER:
        checks = [(cap.reviews, f"{who} can't run a read-only review here.",
                   f"{who} can run a read-only review")]
    elif role == _TASK:
        checks = [(cap.unattended, f"{who} would stop for permission prompts "
                   "while you are away. Allow it to run unattended, or change "
                   f"the profile {p.name}.", f"{who} runs without permission "
                   "prompts"),
                  (cap.trusted, f"{who} would ask whether to trust each "
                   "new lane. Trust the project's folder in it first.",
                   f"{who} trusts a new lane's folder")]
    else:
        # both say what a NEW agent would do. The integrator runs already, in
        # its own lane, and can_ship judges the mode it is really in
        checks = []
    for got, no, whether in checks:
        text = _problem(got, no, whether)
        if text:
            yield SETUP, text


def _model(p: Profile, who: str, cap: ProviderCapability):
    if not p.model and not p.effort:
        return                  # all left to the CLI
    if cap.models is None:
        yield SETUP, (f"Could not find out which models {who} has here, so "
                      f"the profile {p.name} can't be checked.")
        return
    got = next((m for m in cap.models if m.model == p.model), None)
    if got is None and p.model:
        have = [m.model for m in cap.models if m.model]
        listed = ", ".join(have[:8]) + (" and more" if len(have) > 8 else "")
        yield SETUP, (f"{who} has no model \"{p.model}\" on this login. "
                      + (f"It has {listed}. " if have else "")
                      + f"Change the profile {p.name}, or sign in to a login "
                      "that has it.")
    elif got is None:
        yield SETUP, (f"Could not find out which efforts {who}'s default "
                      f"model takes. Name a model in the profile {p.name}, or "
                      "set its effort to default.")
    elif p.effort and p.effort not in got.efforts:
        takes = ", ".join(e for e in got.efforts if e)
        yield INVALID, (f"{p.model or who} doesn't take the effort "
                        f"\"{p.effort}\". "
                        + (f"It takes {takes}. " if takes else "")
                        + f"Change the profile {p.name}.")


# ------------------------------------------------------------ integrator ---

def _same_model(provider: str, a: str, b: str) -> bool:
    if a == b:
        return True
    # a card holds claude's alias ("opus") where a plan may name the full id
    key = providers._claude_model_key(a) if provider == "claude" else ""
    return bool(key) and key == providers._claude_model_key(b)


def integrator_matches(plan: Plan, got) -> tuple:
    """(is `got`, an IntegratorCapability, the agent the plan wants, are its
    reviewers the ones it wants)."""
    p = plan.profile(plan.integrator.agent)
    # they all run at once, so their order says nothing
    wanted = plan.reviewer_list(plan.integrator.reviewers)
    return (got.provider == p.provider
            and (not p.model
                 or _same_model(p.provider, p.model, got.model))
            and (not p.effort or p.effort == got.effort),
            {reviewers.reviewer_key(r) for r in got.reviewers}
            == {reviewers.reviewer_key(r) for r in wanted})


def _integrator(plan: Plan, caps: Capabilities):
    """The user picks the integrator and its reviewers, so where the plan
    asks for others it is theirs to settle: nothing here or later swaps one."""
    want, got = plan.integrator, caps.integrator
    if got is None:
        yield _blocker(SETUP, "The workspace has no integrator. Make an agent "
                       "the integrator in its lane chip's menu.", "",
                       "integrator", want.line)
        return
    text = _problem(got.can_ship, f"{got.name} can't ship. Check its lane, "
                    "its GitHub login and its access to the repository.",
                    f"{got.name} can push, open a pull request and merge it")
    if text:
        yield _blocker(SETUP, text, "", "integrator", want.line)
    p = plan.profile(want.agent)
    same_agent, same_reviewers = integrator_matches(plan, got)
    if not same_agent:
        yield _blocker(
            SETUP, f"The integrator {got.name} is "
            f"{_as_text(got.provider, got.model, got.effort)}, but the plan "
            f"wants {_as_text(p.provider, p.model, p.effort)}. Pick another "
            "integrator or change the plan.", "", "agent",
            want.line_of("agent"))
    wanted = plan.reviewer_list(want.reviewers)
    if not same_reviewers:
        now = ", ".join(reviewers.label(r) for r in got.reviewers) or "nobody"
        yield _blocker(
            SETUP, f"The integrator's reviewers are {now}, but the plan wants "
            f"{', '.join(reviewers.label(r) for r in wanted)}. Change the "
            "integrator's reviewers or the plan.", "", "reviewers",
            want.line_of("reviewers"))


def _as_text(provider: str, model: str, effort: str) -> str:
    return (f"{_name(provider)} / {model or plans.DEFAULT} / "
            f"{effort or plans.DEFAULT}")


# -------------------------------------------------------------- warnings ---

def _warnings(plan: Plan, caps: Capabilities):
    used: dict = {}             # provider -> its first profile in use
    for _task, _owner, _field, _role, name in _uses(plan):
        p = plan.profile(name)
        used.setdefault(p.provider, p)
    for key, p in used.items():
        cap = caps.provider(key)
        left = cap.usage_left if cap else None
        if left is not None and left <= LOW_USAGE:
            yield Finding(WARNING, USAGE, f"{_name(key)} has {left:.0f}% of "
                          "its usage left. The plan may stop until the limit "
                          "resets.", "", "profiles", p.line)
    if (len(plan.tasks) >= WORKSPACE_AGENTS
            and all(len(s.tasks) < WORKSPACE_AGENTS for s in plan.stages)):
        yield Finding(WARNING, USAGE, f"The plan opens {len(plan.tasks)} "
                      f"agents and a workspace holds {WORKSPACE_AGENTS}. "
                      "Close the finished ones between stages.")
    busy = min(plan.parallel, max(len(s.tasks) for s in plan.stages))
    if caps.agents_open + busy > MANY_AGENTS:
        yield Finding(WARNING, USAGE, f"{caps.agents_open} agents are open "
                      f"and the plan runs up to {busy} more at once. This PC "
                      "may get slow.", "", "parallel",
                      plan.line_of("parallel"))
