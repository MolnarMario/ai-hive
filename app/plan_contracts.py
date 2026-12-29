"""What the parts of Hive Plans pass to each other, and what each part has to
offer. The plan file itself is app/plans.py.

    plan_preflight, plan_interview    is this plan ready, and how to get one
    plan_engine                       what happens next (pure)
    widgets/plan_board                shows it, emits what the user clicks
    plan_dispatch, widgets/plan_runtime   does it, and reports what happened
    plan_store, plan_report           keeps it, and tells it

INTERFACES lists every published name with its exact parameters. The
example_*() functions are matching inputs and outputs for each boundary,
built on EXAMPLE_PLAN.

ONE STATE. RunState is the whole run: the board, the store and the report
read it, and only plan_engine.advance() makes a new one. It holds the
approved Plan, so a draft edited meanwhile can't reach a run. Everything
here is frozen: change a record with dataclasses.replace().

    state --advance(state, inputs, now)--> Step(state, actions, refused)

INPUTS are the user's intents and recorded facts, in the order they came:
UserIntent, ActionResult, LaneFact, BlockerFact, WorkFact, PullFact,
Interrupted, Reconciled. An empty tuple is a tick: only the clock moved. An
input the run has no use for (an unknown task or action id, a result it
already has) changes nothing, so replaying one is safe.

ACTIONS are what the engine wants done. Step.actions is EVERY planned action
that may run now, not only the new ones: the same id comes back on each call
until its STARTED is recorded. An action's id follows from the run, the
kind, the task or stage and the attempt, so the same step never gets a
second id.

NOTHING HAPPENS TWICE. For each action the runtime, in this order,
  1. feeds ActionResult(id, STARTED) to the engine,
  2. saves the state, and only when that reached the disk
  3. acts, then feeds DONE, FAILED or UNSURE and saves again.
A save that failed at 2 is reported HELD and nothing is done. HELD means
"certainly did not happen": the action is planned again under the same id.
So a draft in the box, a limit or a changed conversation holds a delivery,
and it goes once that passes. UNSURE means "may have happened": it becomes a
blocker and only evidence or the user (CONFIRM, RETRY) settles it.

AFTER A RESTART the runtime feeds Interrupted() first. The engine marks every
STARTED action UNSURE and sets `recovering`, which holds everything. Then
plan_store.reconcile(state, evidence) answers with results and a final
Reconciled(). What stays UNSURE stays a blocker.

WHO MAY ACT. Only the user makes a UserIntent. No bridge op may, no agent
may, and importing a plan makes none. The GATED kinds need a Readiness
without blockers for the very revision they are about, or the engine
refuses. Preview, reviewer, terminal and diff clicks never reach the engine
(ENGINE_INTENTS).

A SHIP names the finished commit of every task in its stage, and there is
one for the whole stage. It is done when the TARGET has each of those
commits (LaneFact.landed), never when the integrator says so. Only then
does the next stage start. Settling follows app/auto_ship.py: the same
verified flags for SETTLE_S, then a lane read that began after that.

Times are time.time() seconds. Paths are absolute. Qt-free, like everything
here but the two widgets.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import NamedTuple, Protocol

from . import plans
from .auto_ship import SETTLE_S  # noqa: F401  (the engine's settle time)
from .plans import Plan

# ----------------------------------------------- what this PC can do (C) ---


@dataclass(frozen=True)
class Check:
    """One observed answer. True is always the good one. None means it could
    not be found out, which blocks like False: never guess."""
    ok: bool | None = None
    detail: str = ""            # for the user: what is wrong, how to fix it


@dataclass(frozen=True)
class ModelCapability:
    model: str                  # as a profile names it, "" = the CLI's own
    efforts: tuple = ()         # tokens it takes; "" = the CLI's own


@dataclass(frozen=True)
class ProviderCapability:
    provider: str
    installed: Check = Check()
    signed_in: Check = Check()
    models: tuple | None = None     # ModelCapability; None: not known
    unattended: Check = Check()     # runs without permission prompts
    trusted: Check = Check()        # trusts a new lane's folder
    reviews: Check = Check()        # a read-only review runs, sandbox too
    usage_left: float | None = None     # percent of the tightest limit


@dataclass(frozen=True)
class IntegratorCapability:
    """The workspace's integrator, as the user designated it."""
    uid: str
    name: str
    provider: str
    model: str
    effort: str
    reviewers: tuple = ()       # app/reviewers.py dicts, as set now
    can_ship: Check = Check()   # its lane, its login, the permission mode it
                                # runs in, push and PR access


@dataclass(frozen=True)
class Capabilities:
    """What was observed for one plan, right before it is judged."""
    providers: tuple = ()               # ProviderCapability
    repository: Check = Check()         # a git repo with a usable remote
    target: Check = Check()             # the plan's branch is there
    integrator: IntegratorCapability | None = None      # None: nobody is
    # (path, Check) for each of plan_preflight.required_assets(plan): is it
    # committed on the target, so every new lane has it?
    assets: tuple = ()
    test_environment: Check = Check()
    stays_awake: Check = Check()
    no_auto_ship: Check = Check()       # the workspace's own is off
    # one plan per workspace: no OTHER run is active (RESUME asks too)
    no_active_plan: Check = Check()
    agents_open: int = 0                # in the whole app, for a warning
    approved_revision: str = ""         # the Plan.revision the user approved

    def provider(self, key: str) -> ProviderCapability | None:
        return next((p for p in self.providers if p.provider == key), None)


BLOCKER = "blocker"             # Start stays disabled
WARNING = "warning"             # the user should know, and may go on

INVALID = "invalid"             # the plan has to change
APPROVAL = "approval"           # the user has to answer or approve
SETUP = "setup"                 # this PC, a login or the repo has to change
USAGE = "usage"                 # limits, cost, load


@dataclass(frozen=True)
class Finding:
    level: str                  # BLOCKER or WARNING
    kind: str                   # INVALID, APPROVAL, SETUP or USAGE
    message: str                # says what to do about it
    task: str = ""              # the task it is about, "" = the whole plan
    field: str = ""             # a plan field or section, "" = none
    line: int = 0               # in Plan.source, 0 = nowhere


@dataclass(frozen=True)
class Readiness:
    revision: str               # the Plan.revision this judged
    findings: tuple = ()        # blockers first, each group by line

    @property
    def blockers(self) -> tuple:
        return tuple(f for f in self.findings if f.level == BLOCKER)

    @property
    def warnings(self) -> tuple:
        return tuple(f for f in self.findings if f.level == WARNING)

    @property
    def ready(self) -> bool:
        return not self.blockers

    def allows(self, plan: Plan) -> bool:
        """`plan` may start: this very revision has no blocker."""
        return self.ready and self.revision == plan.revision


# ---------------------------------------------------- the user's intents ---

PREVIEW = "preview"             # show `task`'s assignment (plans.assignment)
SET_REVIEWERS = "set-reviewers"     # `task` ("" = integrator), `reviewers`
OPEN_TERMINAL = "open-terminal"     # `task`
OPEN_DIFF = "open-diff"             # `task`
START = "start"
PAUSE = "pause"                 # no new action; running agents go on
RESUME = "resume"
STOP_AFTER_STAGE = "stop-after-stage"   # pause once this stage is merged
CANCEL = "cancel"               # no action ever again; progress is kept
RETRY = "retry"                 # `task` or, for its ship, `stage`: new attempt
REASSIGN = "reassign"           # RETRY with another agent `profile`
CONFIRM = "confirm"             # `action_id` UNSURE: the user saw it happen
ADOPT = "adopt"                 # while paused: go on with `plan`

VIEW_INTENTS = (PREVIEW, SET_REVIEWERS, OPEN_TERMINAL, OPEN_DIFF)
ENGINE_INTENTS = (START, PAUSE, RESUME, STOP_AFTER_STAGE, CANCEL, RETRY,
                  REASSIGN, CONFIRM, ADOPT)
GATED = (START, RESUME, RETRY, REASSIGN, ADOPT)


@dataclass(frozen=True)
class UserIntent:
    """One click. The board leaves `readiness` out and the runtime puts a
    fresh one in for the GATED kinds.

    SET_REVIEWERS changes the plan (plans.with_reviewers), so it makes a new
    revision to approve. During a run that is an ADOPT. ADOPT refuses a plan
    that changes a merged stage or a task that already started, its order or
    the target. `readiness` is then for the new plan."""
    kind: str
    task: str = ""
    stage: int = 0
    reviewers: tuple = ()       # profile names
    profile: str = ""
    action_id: str = ""
    plan: Plan | None = None
    readiness: Readiness | None = None


# --------------------------------------------------------------- actions ---

OPEN_AGENT = "open-agent"       # a new agent in a new lane off the target,
                                # its reviewers set, nothing typed yet
SEND_TASK = "send-task"         # type plans.assignment() into it
SHIP_STAGE = "ship-stage"       # ask the integrator to ship `work`
ACTION_KINDS = (OPEN_AGENT, SEND_TASK, SHIP_STAGE)


@dataclass(frozen=True)
class Action:
    id: str                     # action_id()
    kind: str
    stage: int
    task: str = ""              # "" for SHIP_STAGE
    attempt: int = 1
    work: tuple = ()            # SHIP_STAGE: (task id, finished commit) of
                                # every task of the stage


def action_id(run_id: str, kind: str, subject, attempt: int = 1) -> str:
    """The identity of a step. `subject` is a task id, or a stage number."""
    where = f"stage-{subject}" if isinstance(subject, int) else subject
    return f"{run_id}/{kind}/{where}/{attempt}"


# an ActionRecord's state. The runtime reports all but the first and last.
PLANNED = "planned"
STARTED = "started"             # on disk before the effect
DONE = "done"
FAILED = "failed"               # it did not work; a blocker
UNSURE = "unsure"               # it may have happened; a blocker
HELD = "held"                   # only as a result: did not happen, go again
DROPPED = "dropped"             # cancelled, or replaced by a new attempt
RESULTS = (STARTED, DONE, FAILED, UNSURE, HELD)


@dataclass(frozen=True)
class ActionRecord:
    action: Action
    state: str = PLANNED
    detail: str = ""            # why held, failed or unsure, for the user
    at: float = 0.0             # of the last change


# ----------------------------------------------------------------- facts ---

@dataclass(frozen=True)
class AgentRef:
    """The agent a task runs in."""
    uid: str
    name: str = ""
    root: str = ""              # its lane folder
    branch: str = ""
    session: str = ""           # its conversation, "" before the first turn


@dataclass(frozen=True)
class ActionResult:
    """What happened to one action. `agent` comes with an OPEN_AGENT that is
    DONE, and with a SEND_TASK once its conversation is known."""
    action_id: str
    outcome: str                # one of RESULTS
    detail: str = ""
    agent: AgentRef | None = None


@dataclass(frozen=True)
class LaneFact:
    """One read of a task's lane (lanes.LaneView, lanes.WorkFacts). Only for
    lanes this run opened: other lanes are never reported."""
    task: str
    read_at: float              # when the read BEGAN
    ok: bool = True             # False: missing or unreadable, says nothing
    head: str = ""
    done: str = ""              # the "Task done" commit
    done_issues: tuple = ()     # why that flag is not verified (its texts)
    dirty: bool = False
    working: bool = False       # its agent is busy or asking
    reviewing: bool = False     # ...and that is its review
    # the shipped commit (Action.work) once the target has it, and the
    # target's commit that does
    landed: str = ""
    landed_in: str = ""


# why something can't go on
B_QUESTION = "question"         # an agent or CLI asks the user
B_LIMIT = "limit"               # out of usage
B_REVIEW = "review"             # a review failed or could not finish
B_AGENT = "agent"               # the agent is gone, failed or was changed
B_ACTION = "action"             # an action FAILED or is UNSURE
B_SHIP = "ship"                 # the integrator could not ship
BLOCKER_KINDS = (B_QUESTION, B_LIMIT, B_REVIEW, B_AGENT, B_ACTION, B_SHIP)


@dataclass(frozen=True)
class Blocker:
    kind: str
    message: str                # says what the user can do
    task: str = ""              # "" = the stage or the run
    action_id: str = ""
    since: float = 0.0


@dataclass(frozen=True)
class BlockerFact:
    """`blocker` appeared, or with `cleared` is over. A blocker is the same
    one while its kind, task and action_id are."""
    blocker: Blocker
    cleared: bool = False


@dataclass(frozen=True)
class Review:
    """One finished review round of one reviewer."""
    reviewer: str               # reviewers.label()
    commit: str
    round: int = 1
    clean: bool = False
    # (finding, why it was ignored), as the commit messages say
    ignored: tuple = ()


@dataclass(frozen=True)
class TestRun:
    command: str
    passed: bool
    summary: str = ""


@dataclass(frozen=True)
class WorkFact:
    """What a task's lane shows about its work so far: the whole lists each
    time, which replace the ones before."""
    task: str
    reviews: tuple = ()         # Review
    tests: tuple = ()           # TestRun
    choices: tuple = ()         # choices the agent recorded, as text


@dataclass(frozen=True)
class PullRequest:
    number: int
    url: str
    state: str = "open"         # open, merged or closed
    head: str = ""
    merge_commit: str = ""
    reviews: tuple = ()
    tests: tuple = ()


@dataclass(frozen=True)
class PullFact:
    """A stage's pull request. Evidence for the report, never proof of a
    merge (LaneFact.landed is)."""
    stage: int
    pull: PullRequest


@dataclass(frozen=True)
class Interrupted:
    """AI Hive closed during the run. Always the first input after a load."""


@dataclass(frozen=True)
class Reconciled:
    """Every STARTED action was looked at. Ends `recovering`."""


# ------------------------------------------------------------- the state ---

# RunState.status
READY = "ready"                 # approved, not started
RUNNING = "running"
PAUSED = "paused"
FINISHED = "finished"
CANCELLED = "cancelled"

# TaskRun.status, in the usual order
T_WAITING = "waiting"           # for its stage
T_QUEUED = "queued"             # its stage runs, every agent slot is taken
T_STARTING = "starting"         # its agent opens and gets its assignment
T_WORKING = "working"
T_REVIEWING = "reviewing"
T_DONE = "done"                 # verified "Task done" at `commit`
T_SHIPPING = "shipping"
T_MERGED = "merged"             # the target has `commit`
T_BLOCKED = "blocked"
# those that count against Plan.parallel. A blocked agent keeps its slot.
T_ACTIVE = (T_STARTING, T_WORKING, T_REVIEWING, T_BLOCKED)

# StageRun.status
S_WAITING = "waiting"
S_ACTIVE = "active"
S_SETTLING = "settling"         # every task done, making sure it stays so
S_SHIPPING = "shipping"
S_MERGED = "merged"


@dataclass(frozen=True)
class TaskRun:
    id: str
    profile: str                # Task.agent, or what REASSIGN picked
    status: str = T_WAITING
    attempt: int = 1
    agent: AgentRef | None = None
    commit: str = ""            # the finished revision, "" while there is none
    landed_in: str = ""
    note: str = ""              # what it waits for, for the card
    reviews: tuple = ()
    tests: tuple = ()
    choices: tuple = ()
    started_at: float = 0.0
    finished_at: float = 0.0    # when it was MERGED

    @property
    def rounds(self) -> int:
        return max((r.round for r in self.reviews), default=0)


@dataclass(frozen=True)
class StageRun:
    number: int
    status: str = S_WAITING
    settling_since: float = 0.0
    attempt: int = 1            # of its ship
    pull: PullRequest | None = None
    started_at: float = 0.0
    finished_at: float = 0.0


@dataclass(frozen=True)
class RunState:
    run_id: str                 # letters, digits and hyphens
    plan: Plan                  # the approved revision
    status: str = READY
    tasks: tuple = ()           # TaskRun, one per plan task, in its order
    stages: tuple = ()          # StageRun, likewise
    actions: tuple = ()         # ActionRecord, every one ever planned
    blockers: tuple = ()        # Blocker, oldest first
    stop_after_stage: bool = False
    recovering: bool = False    # restarted, not reconciled yet
    created_at: float = 0.0
    started_at: float = 0.0
    finished_at: float = 0.0

    @property
    def holding(self) -> bool:
        """No action may run now. Agents already at work go on."""
        return (self.status != RUNNING or self.recovering
                or bool(self.blockers))

    def task(self, task_id: str) -> TaskRun | None:
        return next((t for t in self.tasks if t.id == task_id), None)

    def stage(self, number: int) -> StageRun | None:
        return next((s for s in self.stages if s.number == number), None)

    def current(self) -> StageRun | None:
        """The first stage that is not merged, None when all are."""
        return next((s for s in self.stages if s.status != S_MERGED), None)

    def record(self, action_id_: str) -> ActionRecord | None:
        return next((r for r in self.actions if r.action.id == action_id_),
                    None)


@dataclass(frozen=True)
class Step:
    state: RunState
    actions: tuple = ()         # Action: every one that may run now
    refused: str = ""           # why the last UserIntent changed nothing


# -------------------------------------------------- recovery and storage ---

@dataclass(frozen=True)
class ActionEvidence:
    """What Git, a transcript or GitHub shows about one action after a
    restart. Several may be about one action."""
    action_id: str
    happened: bool | None       # None: it can't be told
    source: str                 # "git", "session" or "pr"
    detail: str = ""
    agent: AgentRef | None = None


@dataclass(frozen=True)
class StoredPlan:
    """What a workspace keeps. `source` is the user's latest Markdown, a
    draft or not. The run holds its own approved plan and never changes with
    it."""
    source: str = ""
    approved: str = ""          # the revision the user approved, "" = none
    run: RunState | None = None
    problem: str = ""           # a saved run that couldn't be read, for the
                                # user. Its raw record is kept, never dropped


class PlanStore(Protocol):
    """plan_store.SessionPlanStore, and any fake of it. A save says whether
    it REACHED THE DISK. False means the effect must not happen."""

    def load(self, ws_id: str) -> StoredPlan | None: ...

    def save_plan(self, ws_id: str, source: str, approved: str) -> bool: ...

    def save_run(self, ws_id: str, run: RunState) -> bool: ...


class Dispatcher(Protocol):
    """plan_dispatch.HiveDispatcher, and any fake of it: the only part that
    touches agents, lanes and the integrator."""

    def capabilities(self, plan: Plan) -> Capabilities: ...

    def facts(self, state: RunState) -> tuple:
        """What is new: LaneFact, BlockerFact, WorkFact, PullFact."""

    def perform(self, action: Action, state: RunState, report) -> None:
        """Do it, then call report(ActionResult) once, now or later, on the
        GUI thread. Never STARTED: that is recorded before this is called."""

    def evidence(self, state: RunState) -> tuple:
        """ActionEvidence about every STARTED or UNSURE action."""


# --------------------------------------------------- the published names ---

class Interface(NamedTuple):
    role: str                   # who builds it, a lowercase letter
    module: str
    name: str                   # "function", "Class" or "Class.method"
    # parameter names without self, None for a class or a Qt signal
    params: tuple | None
    returns: str


INTERFACES = (
    Interface("a", "app.plans", "parse", ("data",), "ParseResult"),
    Interface("a", "app.plans", "assignment", ("plan", "task_id"), "str"),
    Interface("a", "app.plans", "with_reviewers",
              ("plan", "task_id", "names"), "ParseResult"),
    # a QWidget. `intent` is Signal(object) with a UserIntent. show_plan
    # replaces all it shows; `run` is None before a run. An intent changes
    # nothing on the board by itself: the next show_plan does.
    Interface("b", "app.widgets.plan_board", "PlanBoard", None, ""),
    Interface("b", "app.widgets.plan_board", "PlanBoard.intent", None, ""),
    Interface("b", "app.widgets.plan_board", "PlanBoard.show_plan",
              ("plan", "readiness", "run"), "None"),
    # the paths a plan's text points at, relative to the repo, no URLs
    Interface("c", "app.plan_preflight", "required_assets", ("plan",),
              "tuple of str"),
    Interface("c", "app.plan_preflight", "check", ("plan", "capabilities"),
              "Readiness"),
    # copyable prompts; `goal` is what the user typed, "" for none, and
    # `handoff` the Planner's files, None for an agent that hands them over
    Interface("c", "app.plan_interview", "planning_brief",
              ("goal", "handoff"), "str"),
    Interface("c", "app.plan_interview", "review_brief", ("source",), "str"),
    Interface("d", "app.plan_engine", "initial", ("plan", "run_id", "now"),
              "RunState"),
    Interface("d", "app.plan_engine", "advance", ("state", "inputs", "now"),
              "Step"),
    # a QObject. `changed` is Signal(object) with the new RunState. submit
    # returns why it was refused, "" when it was not.
    Interface("e", "app.widgets.plan_runtime", "PlanRuntime", None, ""),
    Interface("e", "app.widgets.plan_runtime", "PlanRuntime.changed", None,
              ""),
    Interface("e", "app.widgets.plan_runtime", "PlanRuntime.load",
              ("ws_id",), "StoredPlan or None"),
    Interface("e", "app.widgets.plan_runtime", "PlanRuntime.approve",
              ("plan",), "str"),
    Interface("e", "app.widgets.plan_runtime", "PlanRuntime.submit",
              ("intent",), "str"),
    Interface("e", "app.widgets.plan_runtime", "PlanRuntime.tick", (),
              "None"),
    Interface("e", "app.plan_dispatch", "HiveDispatcher", None, ""),
    Interface("e", "app.plan_dispatch", "HiveDispatcher.capabilities",
              ("plan",), "Capabilities"),
    Interface("e", "app.plan_dispatch", "HiveDispatcher.facts", ("state",),
              "tuple"),
    Interface("e", "app.plan_dispatch", "HiveDispatcher.perform",
              ("action", "state", "report"), "None"),
    Interface("e", "app.plan_dispatch", "HiveDispatcher.evidence",
              ("state",), "tuple of ActionEvidence"),
    Interface("f", "app.plan_store", "SessionPlanStore", None, ""),
    Interface("f", "app.plan_store", "SessionPlanStore.load", ("ws_id",),
              "StoredPlan or None"),
    Interface("f", "app.plan_store", "SessionPlanStore.save_plan",
              ("ws_id", "source", "approved"), "bool"),
    Interface("f", "app.plan_store", "SessionPlanStore.save_run",
              ("ws_id", "run"), "bool"),
    # JSON-safe records for the session. decode(encode(s)) == s, and decode
    # gives None for anything it can't read in full.
    Interface("f", "app.plan_store", "encode", ("state",), "dict"),
    Interface("f", "app.plan_store", "decode", ("data",),
              "RunState or None"),
    # ActionResults for each STARTED or UNSURE action, then Reconciled():
    # DONE if it happened, HELD if it did not, UNSURE without evidence or
    # when the evidence disagrees
    Interface("f", "app.plan_store", "reconcile", ("state", "evidence"),
              "tuple of inputs"),
    # Markdown
    Interface("f", "app.plan_report", "report", ("state", "now"), "str"),
)


# -------------------------------------------------------------- examples ---

# The format's sample file: 3 stages, 6 tasks. Input for tests and for the
# planning brief, never work to do.
EXAMPLE_PLAN = """\
# Workspace search

## Plan
- format: 1
- state: final
- target: main
- parallel: 3
- shipping: per-stage
- on-blocker: pause

## Goal
Find text in saved conversations within the current workspace.
Exclude cloud search, deleted chats and other workspaces.

## Decisions
Use the existing Find box styling and keyboard order. Open from the
workspace menu as Search conversations. Match case-insensitive substrings.
Show newest first. Show No matches on empty results and Search unavailable
on read errors. Escape closes and restores focus. Keep query and index
in memory only. Allow one agent filter, default All agents. Clearing it
restores all matches. Put shortcut help in the existing Help menu. Use
the existing test harness and approved account limits.

## Open questions
None

## Needs from the user
- [x] Local test transcripts and signed-in review accounts available

## Profiles
- build: openai / gpt-6.2-sol / high
- lead: claude / claude-opus-5-6 / high

## Integrator
- agent: lead
- reviewers: build, lead

## Stage 1 - Foundation
- pass: Existing behaviour is unchanged and the search contract is tested.

### Task search-api
- agent: build
- reviewers: lead
- owns: Search module and contract tests
- accept: Only current-workspace matches are returned newest first.
- verify: Run search contract tests with two workspaces.

Expose search(workspace_id, query) returning chat IDs,
agent IDs and matched lines. Accept an optional agent ID from the
existing filter bar. Test the default and filtered contracts.

## Stage 2 - Search tools
- pass: Open a result and filter by agent. Clearing restores all matches.

### Task search-panel
- agent: lead
- reviewers: build
- owns: Workspace menu, search panel and widget tests
- accept: Keyboard navigation, results and error states match Decisions.
- verify: Run widget tests for success, empty results and read errors.

Connect the menu and panel to the search API. Open a result on Enter.

### Task filters
- agent: build
- reviewers: lead, build
- owns: Search filter control and filter tests
- accept: Clearing a filter restores all matches.
- verify: Run filter and keyboard tests.

Add the agent selector to the existing filter bar. Filter results via
the stage 1 search contract. Leave the search panel to its owner.

### Task index-cache
- agent: lead
- reviewers: build
- owns: In-memory search cache and cache tests
- accept: Repeated searches see new messages without persisting an index.
- verify: Run cache refresh and isolation tests.

Cache the index behind the stage 1 API, isolated by workspace.

## Stage 3 - Finish
- pass: Verify search, filter and keyboard behaviour across workspaces.

### Task integration-tests
- agent: build
- reviewers: lead, build
- owns: Search integration tests
- accept: Identical phrases in other workspaces never appear.
- verify: Run isolation tests for multiple accounts and workspaces.

Exercise search and filtering with synthetic local transcripts.

### Task help-and-shortcuts
- agent: lead
- reviewers: build
- owns: Help menu, keyboard reference and help tests
- accept: Help lists Enter to open a result and Escape to close the panel.
- verify: Run help menu tests and compare both keys with the panel tests.

Document both shortcuts in the existing Help menu and keyboard reference.
"""

EXAMPLE_RUN_ID = "run-1"
EXAMPLE_NOW = 1_000_000.0


def example_plan() -> Plan:
    return plans.parse(EXAMPLE_PLAN).plan


def example_draft() -> Plan:
    """The same plan as a draft with one question and one need open."""
    text = EXAMPLE_PLAN.replace("- state: final", "- state: draft")
    text = text.replace("## Open questions\nNone", "## Open questions\n"
                        "- Should a result open in a new card?")
    return plans.parse(text.replace("- [x]", "- [ ]")).plan


def example_capabilities(plan: Plan | None = None) -> Capabilities:
    """A PC on which `plan` (the example) is ready and approved."""
    plan = plan or example_plan()
    yes = Check(True)

    def provider(key, model):
        return ProviderCapability(
            key, yes, yes, (ModelCapability(model, ("low", "medium", "high")),
                            ), yes, yes, yes, 80.0)
    return Capabilities(
        providers=(provider("openai", "gpt-6.2-sol"),
                   provider("claude", "claude-opus-5-6")),
        repository=yes, target=yes,
        integrator=IntegratorCapability(
            "uid-lead", "Integrator", "claude", "claude-opus-5-6", "high",
            tuple(plan.reviewer_list(plan.integrator.reviewers)), yes),
        test_environment=yes, stays_awake=yes, no_auto_ship=yes,
        no_active_plan=yes, approved_revision=plan.revision)


def example_preflight() -> tuple:
    """(plan, capabilities, Readiness) triples for plan_preflight.check.
    The wording is the implementer's. Level, kind, task, field and line are
    the contract."""
    plan, draft = example_plan(), example_draft()
    ready = example_capabilities(plan)
    codex = replace(ready.provider("openai"),
                    reviews=Check(False, "Codex's sandbox is not set up."))
    question, need = draft.unresolved()

    def blocker(kind, message, task="", field_="", line=0):
        return Finding(BLOCKER, kind, message, task, field_, line)
    broken = replace(ready, providers=(codex, ready.provider("claude")))
    return (
        (plan, ready, Readiness(plan.revision)),
        # one finding per place that names the reviewer, by line
        (plan, broken, Readiness(plan.revision, tuple(
            blocker(SETUP, "Codex's sandbox is not set up.", owner,
                    "reviewers", where.line_of("reviewers"))
            for owner, where in [("", plan.integrator),
                                 *((t.id, t) for t in plan.tasks)]
            if "build" in where.reviewers))),
        # a draft can never start, approved or not
        (draft, example_capabilities(draft), Readiness(draft.revision, (
            blocker(APPROVAL, "The plan is still a draft.", "", "state",
                    draft.line_of("state")),
            blocker(APPROVAL, f"Answer: {question.text}", "",
                    "open questions", question.line),
            blocker(APPROVAL, f"Get ready: {need.text}", "",
                    "needs from the user", need.line)))),
    )


def example_ready_run() -> RunState:
    """plan_engine.initial(example_plan(), EXAMPLE_RUN_ID, EXAMPLE_NOW)."""
    plan = example_plan()
    return RunState(
        EXAMPLE_RUN_ID, plan,
        tasks=tuple(TaskRun(t.id, t.agent) for t in plan.tasks),
        stages=tuple(StageRun(s.number) for s in plan.stages),
        created_at=EXAMPLE_NOW)


def example_advance() -> tuple:
    """(state, inputs, now, Step) for plan_engine.advance: the user starts
    the example, and stage 1's one task gets its agent opened."""
    before = example_ready_run()
    now = EXAMPLE_NOW + 10
    start = UserIntent(START, readiness=Readiness(before.plan.revision))
    first = Action(action_id(EXAMPLE_RUN_ID, OPEN_AGENT, "search-api"),
                   OPEN_AGENT, 1, "search-api")
    after = replace(
        before, status=RUNNING, started_at=now,
        tasks=(replace(before.tasks[0], status=T_STARTING, started_at=now),
               *before.tasks[1:]),
        stages=(replace(before.stages[0], status=S_ACTIVE, started_at=now),
                *before.stages[1:]),
        actions=(ActionRecord(first, at=now),))
    return before, (start,), now, Step(after, (first,))


def example_run() -> RunState:
    """A run halfway: stage 1 merged, stage 2 with one agent working, one in
    its second review round and one stopped by a usage limit."""
    _state, _inputs, now, step = example_advance()
    run = step.state
    api, merge = "a" * 40, "b" * 40

    def agent(n, task):
        return AgentRef(f"uid-{n}", f"Agent {n}", f"C:\\lanes\\{task}",
                        f"hive/{task}", f"session-{n}")

    def done(kind, stage, task="", work=()):
        return ActionRecord(Action(
            action_id(EXAMPLE_RUN_ID, kind, task or stage), kind, stage, task,
            work=work), DONE, at=now + 100 * stage)
    lead, build = "Claude Opus 5.6 (high)", "Codex GPT-6.2-Sol (high)"
    tests = (TestRun("Run search contract tests", True, "12 passed"),)
    panel, filters, cache = run.tasks[1:4]
    return replace(
        run,
        tasks=(
            replace(run.tasks[0], status=T_MERGED, agent=agent(1, "api"),
                    commit=api, landed_in=merge, tests=tests,
                    reviews=(Review(lead, api, 1, True, ((
                        "The query is not trimmed",
                        "Decisions asks for plain substrings"),)),),
                    finished_at=now + 90),
            replace(panel, status=T_WORKING, agent=agent(2, "panel"),
                    started_at=now + 100),
            replace(filters, status=T_REVIEWING, agent=agent(3, "filters"),
                    reviews=(Review(lead, "c" * 40, 1),
                             Review(build, "c" * 40, 1, True)),
                    started_at=now + 100),
            replace(cache, status=T_BLOCKED, agent=agent(4, "cache"),
                    note="Out of usage until 17:00", started_at=now + 100),
            *run.tasks[4:]),
        stages=(
            replace(run.stages[0], status=S_MERGED, finished_at=now + 90,
                    pull=PullRequest(7, "https://example.com/pull/7",
                                     "merged", api, merge)),
            replace(run.stages[1], status=S_ACTIVE, started_at=now + 100),
            run.stages[2]),
        actions=(
            done(OPEN_AGENT, 1, "search-api"),
            done(SEND_TASK, 1, "search-api"),
            done(SHIP_STAGE, 1, work=(("search-api", api),)),
            *(done(kind, 2, t.id) for t in (panel, filters, cache)
              for kind in (OPEN_AGENT, SEND_TASK))),
        blockers=(Blocker(B_LIMIT, "Agent 4 is out of usage until 17:00.",
                          "index-cache", since=now + 200),))


def example_reconcile() -> tuple:
    """(state, evidence, inputs) for plan_store.reconcile: AI Hive closed
    with three sends under way. The first is in its transcript, the second
    certainly never went out, and nothing tells about the third."""
    run = replace(example_run(), blockers=(), recovering=True)
    ids = [action_id(EXAMPLE_RUN_ID, SEND_TASK, t)
           for t in ("search-panel", "filters", "index-cache")]
    run = replace(run, actions=tuple(
        replace(r, state=UNSURE) if r.action.id in ids else r
        for r in run.actions))
    evidence = (ActionEvidence(ids[0], True, "session"),
                ActionEvidence(ids[1], False, "session"),
                ActionEvidence(ids[2], None, "session"))
    return run, evidence, (ActionResult(ids[0], DONE),
                           ActionResult(ids[1], HELD),
                           ActionResult(ids[2], UNSURE), Reconciled())
