"""The model layer: workspaces and their agents. No widget imports.

Single source of truth for sidebar rows, badges, breadcrumbs, pages and
persistence. All mutation goes through WorkspaceManager methods, which
emit signals the UI reacts to — the API is dialog-free so headless tests
can drive the real app.
"""

import functools
import os
import re
import threading
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field

from PySide6.QtCore import QObject, Signal, Slot

from . import accounts
from . import auto_ship
from . import collaborators
from . import consult
from . import coordination
from . import lanes
from . import providers
from . import remote_tests
from . import reviewers
from . import session_hook
from . import session_sync
from . import terminal_agent
from . import test_pc_setup
from . import transcripts
from .process_worker import AgentKind, AgentSpec
from .pty_worker import HAS_CONPTY
from .terminal_agent import AgentStatus, AssignmentState, TerminalAgent
from .perf_sections import perf_section

MAX_AGENTS_PER_WORKSPACE = 12
# audit lines kept while no `audit` is wired yet (WorkspaceManager._audit)
AUDIT_BACKLOG_CAP = 200
# v7: the integration queue is gone, a workspace keeps only its integrator
# (a v6 file's integration_queue and base_branch are dropped on load);
# v6: the integration queue; v5: agent lanes (AgentSpec.lane); v4: sidebar
SESSION_VERSION = 7
# the first version whose agents may carry a lane record
LANES_SESSION_VERSION = 5
# the first version whose workspaces may carry an integrator
INTEGRATOR_SESSION_VERSION = 6
DEFAULT_LAYOUT = "auto"
# where finished work can be tested (WorkspaceManager.tests_place)
TEST_PLACES = ("", "github", "pc")
# why an integrator of this CLI ships only on the user's click, never by
# Auto-ship or a plan: an approval it has open looks like a quiet prompt, and
# the Enter behind a request would answer it. What would change that is in
# docs/agents/planner.md
CLICK_ONLY = {key: (f"{collaborators.cli(key)} doesn't show AI Hive whether "
                    "it is asking for an approval, and a request typed in "
                    "then would answer it. So this integrator ships only "
                    "when you click Ship finished lanes. To ship without a "
                    "click, make a Claude or Codex agent the integrator.")
              for key in providers.AI_PROVIDER_KEYS
              if key not in providers.READABLE}
# how long a tool prompt's hook may wait for its call to reach the transcript
# before the manager treats it as a hook with no call behind it
# (_confirm_tool_prompts)
TOOL_CONFIRM_S = 10.0



@dataclass
class _PendingTool:
    """A tool prompt waiting for its call to reach the transcript
    (WorkspaceManager._confirm_tool_prompts)."""
    tool_id: str
    path: str
    anchor: int | None      # transcript size when the hook ran
    give_up: float          # time.time() after which it is dropped
    gen: int                # the agent's waiting_gen when it arrived
    resume: int | None = None   # where the next scan starts (scan_tool_use)
    # Claude's id for the sub-agent or fork that made the call. `path` is
    # then the parent's transcript, and the call is looked for in the
    # sub-agent's own (transcripts.subagent_transcript)
    sub_agent: str = ""


# Shell kinds whose pre-v2 (line-mode-default) instances are upgraded to
# interactive on load, so old sessions get the same working terminal as new
# ones. Custom/Python/Claude agents are never touched.
_MIGRATE_KINDS = {"powershell", "pwsh", "cmd"}

_AGENT_NAME_RE = re.compile(r"Agent (\d+)$")

_ACTIVE = {AgentStatus.RUNNING, AgentStatus.STARTING}
_ERROR = {AgentStatus.EXITED_ERR, AgentStatus.CRASHED, AgentStatus.FAILED}


def _event_ts(rec: dict) -> float:
    """When the hook wrote `rec`. The poll runs up to PROMPT_SYNC_MS behind
    it, and a reply stamp should read the hook's moment, not the poll's."""
    ts = rec.get("ts")
    return float(ts) if isinstance(ts, (int, float)) and ts > 0 else time.time()


def _cli_folder(spec, cwd: str | None = None) -> str:
    """The folder the agent's CLI works in: its cwd (`cwd` overrides the
    spec's), or for Grok the last `--cwd` among its arguments (custom command
    and extra args included), taken relative to the cwd. A laned card's
    --cwd is dropped at launch (AgentSpec.effective_args), so it counts
    only off a lane."""
    base = spec.cwd if cwd is None else cwd
    folder = base
    if spec.provider == "grok" and not spec.lane:
        args = list(spec.args or [])
        for i, arg in enumerate(args):
            if arg == "--cwd" and i + 1 < len(args):
                folder = os.path.join(base or "", args[i + 1])
            elif arg.startswith("--cwd="):
                folder = os.path.join(base or "", arg[len("--cwd="):])
    return folder


def _mate_folders(agent) -> set:
    """Folder keys `agent` holds a conversation in. Once a child of it has
    run this launch, that is the folder the child launched in, even if the
    card's workspace moved since; otherwise where its spec points."""
    launched = getattr(agent, "_launch_cwd", "")
    if launched and (agent.is_running()
                     or getattr(agent, "_started_this_run", False)):
        key = _folder_key(_cli_folder(agent.spec, launched))
    else:
        key = _folder_key(_cli_folder(agent.spec))
    return {key} if key else set()


# How long after a Gemini card's child exits live sync keeps reconciling its
# pin (only against conversations written before the exit).
GEMINI_FINAL_SYNC_S = 60.0


def _folder_key(cwd: str) -> str:
    """`cwd` compared as a Windows folder: case, separators and a trailing
    slash don't make it a different one. "" for no folder."""
    if not cwd:
        return ""
    return os.path.normcase(os.path.normpath(os.path.abspath(cwd)))


@dataclass
class Workspace:
    id: str
    name: str
    project_path: str
    agents: list = field(default_factory=list)  # list[TerminalAgent]
    layout: str = DEFAULT_LAYOUT   # "auto" or "RxC" (e.g. "2x2")
    board: object = None           # coordination.WorkspaceBoard
    # the integrator agent's spec.uid (one per workspace, "" for none).
    # It ships "Task done" lanes when the user asks; AI Hive never tells
    # it (docs/agents/integration.md).
    integrator_uid: str = ""
    # the workspace's lanes toggle: ON ticks "Own lane" for its new Claude agents. It only
    # sets that default; it never touches an agent that exists.
    lanes: bool = False
    # where finished lanes are tested, the user's pick: "" (this PC),
    # "github" (app/github_tests.py) or "pc" (app/remote_tests.py)
    tests_on: str = ""
    # what the test PC runs for it (remote_tests.clean_commands), kept while
    # it tests somewhere else
    test_commands: dict = field(default_factory=dict)
    # the reviewers the user picked for this workspace (app/reviewers.py),
    # by role: "lane" (every implementer) and "integrator". A role that is
    # missing uses reviewers.DEFAULT_REVIEWERS. An implementer's card may
    # pick its own; the integrator has none but this one.
    reviewers: dict = field(default_factory=dict)
    # auto-ship (app/auto_ship.py): the integrator ships on its own once the
    # lanes the user named are done. Only the user sets it; it goes off
    # with the integrator role.
    auto_ship: dict = field(default_factory=auto_ship.clean)
    # its Hive Plan as the JSON the session keeps. Only
    # plan_store.SessionPlanStore reads or changes it.
    plan: object = field(default_factory=dict)
    # the planner agent's spec.uid (one per workspace, "" for none), never
    # the integrator's. It writes plans and builds nothing; only the user
    # picks it. Any AI CLI can be it, in any folder.
    planner_uid: str = ""
    # who advises the Planner (app/collaborators.py), as the user picked them
    collaborators: list = field(default_factory=list)
    # the plans being written, as consult.Draft, newest last
    drafts: list = field(default_factory=list)
    # {agent uid: {"text", "session"}}: what an agent still has to be told
    # about its role, because its CLI keeps the instructions it started with.
    # widgets/planning.py types it once and drops it.
    role_notes: dict = field(default_factory=dict)


def _read_ai_titles(targets):
    """Plain data only. This runs on the session polling worker. A read that
    raises costs its own card one update, never the others: its row carries
    the exception in place of the title."""
    rows = []
    for target in targets:
        try:
            row = _read_ai_title(target)
        except Exception as e:
            row = (e, None, None)
        if row is not None:
            rows.append((target, *row))
    return rows


def _read_ai_title(target):
    """(title, (used, window) or None, prompt cache reading or None) for one
    agent, None when its provider has nothing to read here."""
    _, provider, cwd, sid, running = target
    title, usage, cache = "", None, None
    if provider == "claude":
        title = transcripts.latest_ai_title(cwd, sid)
        if running:
            usage = transcripts.latest_token_usage(cwd, sid)
            cache = transcripts.latest_cache_reading(cwd, sid)
    elif provider == "gemini":
        title = transcripts.latest_gemini_ai_title(cwd, sid)
        if running:
            usage = transcripts.latest_gemini_token_usage(cwd, sid)
    elif provider == "openai" and not running:
        title = transcripts.latest_codex_title(sid)
    elif provider == "muse" and not running:
        title = transcripts.latest_muse_title(sid)
    elif provider == "grok":
        title, _, _, _, used, window = transcripts.latest_grok_state(sid)
        if running and used and window:
            usage = used, window
    else:
        return None
    return title, usage, cache


def _title_target(agent):
    spec = agent.spec
    return agent.id, spec.provider, spec.cwd, spec.session_id, agent.is_running()


class WorkspaceManager(QObject):
    workspaceAdded = Signal(object)          # Workspace
    workspaceRemoved = Signal(str)           # ws_id
    workspaceRenamed = Signal(str, str)      # ws_id, new name
    activeChanged = Signal(str)              # ws_id
    terminalAdded = Signal(str, object)      # ws_id, TerminalAgent
    terminalRemoved = Signal(str, str)       # ws_id, agent_id
    terminalCountChanged = Signal(str, int)  # ws_id, count
    workspaceStatsChanged = Signal(str, dict)  # ws_id, {total,active,idle,error}
    workspacePathChanged = Signal(str, str)  # ws_id, new project_path
    workspaceLanesChanged = Signal(str, bool)  # ws_id, lanes toggle
    testsChanged = Signal(str)               # ws_id, "" for every one
    # a workspace's reviewers or one of its cards' own changed
    reviewersChanged = Signal(str)           # ws_id
    layoutChanged = Signal(str, str)         # ws_id, layout
    sidebarLayoutChanged = Signal()          # workspace order / categories
    # rising edge of an agent's waiting-for-user state (standby -> waiting):
    # the "?" just appeared on its row. Transient, never persisted — the UI
    # uses it purely to sound the notification chime.
    agentWaiting = Signal(str, str)          # ws_id, agent_id
    # an agent finished a reply the user asked for (TerminalAgent.
    # reply_finished). Transient like agentWaiting: only the reply chime uses it.
    agentReplied = Signal(str, str)          # ws_id, agent_id
    agentLimitBlocked = Signal(str, str)     # ws_id, agent_id (plan cut-off)
    _shell_checked = Signal(str, object, object)  # agent_id, job, result
    _shell_poll_done = Signal()
    dirty = Signal()                         # any persistable mutation

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._workspaces: list[Workspace] = []
        self._shell_poll_running = False
        self._shell_checked.connect(self._apply_shell_check)
        self._shell_poll_done.connect(self._end_shell_poll)
        # "Test finished work on GitHub in every workspace" (Options)
        self._github_tests_everywhere = False
        self._test_pc: dict = {}        # remote_tests.clean_pc
        self._review_programs_cache = None   # _review_programs
        self._review_programs_at = 0.0
        # where agents' reviewers files go (_apply_reviewers); MainWindow
        # sets it to a folder next to the session
        self.reviewers_dir = ""
        # {provider: logins} a reviewer that ran out of usage is retried on
        # (account_fallback.reviewer_accounts), {} while the user's Retry
        # reviews on another account is off. Set by MainWindow.
        self.review_accounts: dict = {}
        # {provider: login} each reviewer runs on, the one new agents start
        # on (account_fallback.reviewer_logins). Set by MainWindow.
        self.review_logins: dict = {}
        # sidebar layout: ordered top-level nodes (workspaces + categories with
        # workspace children). Empty => all-uncategorized in _workspaces order.
        self._sidebar_nodes: list[dict] = []
        self._active_id: str = ""
        # optional hook (set by MainWindow): arm an agent's MCP config before
        # it starts, so workers launch able to log_activity. callable(ws, agent)
        self.arm_agent = None
        # optional hook (set by MainWindow): append a line to session.log.
        # callable(str). The manager has no SessionStore of its own, and
        # _agent_dict_safe's degrade path is exactly the kind of failure that
        # must not happen in silence. Same set-by-MainWindow shape as
        # `arm_agent`, and unset is a no-op so a bare manager (the tests build
        # many) never depends on it.
        self.audit = None
        # the startup CLI check (widgets/startup_updates.py) while this launch
        # has one, set by MainWindow. An agent's start asks it first.
        self.cli_updates = None
        self._audit_backlog: list[str] = []     # lines from before `audit`
        self._title_fails: dict[str, str] = {}  # agent id -> last read error
        # agents whose board setup was skipped because the workspace folder
        # was missing (_apply_coordination): retried when they start
        self._coordination_pending: set[str] = set()
        # agent id -> why its Muse lane rules could not be written, so a
        # retry that fails the same way is not audited and told again
        self._muse_rules_failed: dict[str, str] = {}
        # ws id -> monotonic end of the last start-time board retry that
        # found the folder away: agents starting in a row look once
        self._board_missed: dict[str, float] = {}
        # optional (set by MainWindow): the folder render dumps go under
        # (app/render_dump.py). "" writes none, so a bare manager never does.
        self.render_dump_dir = ""
        # path to the shared SessionStart-hook mapping file (set by MainWindow);
        # sync_live_sessions reads it for the authoritative live conversation id
        self.session_map_path = ""
        # path to the shared prompt-events file (set by MainWindow); the Claude
        # PreToolUse/PostToolUse/Stop hooks append "needs the user" EDGES here,
        # which sync_prompt_events reads incrementally to drive each agent's
        # waiting state (the "?" badge + chime). _prompt_offset marks how far we
        # have consumed, so a stale edge is never re-applied after a local clear.
        self.prompt_events_path = ""
        self._prompt_offset = 0
        # tool prompts whose call the transcript has not shown yet: agent id
        # -> pending prompts, oldest first. A list, so a phantom arriving on
        # top of a real prompt can't push the real one out. See
        # _confirm_tool_prompts.
        self._unconfirmed_tools: dict[str, list[_PendingTool]] = {}
        # laned agents whose lane folder was missing at load: (ws_id, agent_id).
        # Their cwd is NOT moved to the workspace folder; MainWindow repairs
        # the lane at the same path (take_lane_repairs) and they wait for it.
        self._lane_repairs: list[tuple[str, str]] = []

    # ------------------------------------------------------------- reads ---

    @property
    def workspaces(self) -> list[Workspace]:
        return list(self._workspaces)

    @property
    def active_id(self) -> str:
        return self._active_id

    def workspace(self, ws_id: str) -> Workspace | None:
        return next((w for w in self._workspaces if w.id == ws_id), None)

    def agent(self, ws_id: str, agent_id: str) -> TerminalAgent | None:
        ws = self.workspace(ws_id)
        if ws is None:
            return None
        return next((a for a in ws.agents if a.id == agent_id), None)

    def all_agents(self) -> list[TerminalAgent]:
        return [a for w in self._workspaces for a in w.agents]

    def workspace_stats(self, ws_id: str) -> dict:
        ws = self.workspace(ws_id)
        agents = ws.agents if ws else []
        active = sum(1 for a in agents if a.status in _ACTIVE)
        error = sum(1 for a in agents if a.status in _ERROR)
        # "busy" = actively streaming output (truly working), a subset of the
        # RUNNING agents — this is what the sidebar badge pulses green on, so an
        # agent merely idling at its prompt reads as standby, not working
        busy = sum(1 for a in agents if a.is_busy())
        # "waiting" = settled on a prompt/question awaiting the user (a subset,
        # drives the row's "?" indicator); transient like busy, never persisted
        waiting = sum(1 for a in agents if a.is_waiting())
        # "limit_blocked" = cut off by the plan usage limit and not yet resumed
        # (auto-continue or manual); drives the row's hourglass count, mirroring
        # the "?" indicator above
        limit_blocked = sum(1 for a in agents if a.is_limit_blocked())
        # "scheduled" = holding at least one deferred message (pending, or one
        # that was missed and is still waiting to be dealt with); drives the
        # row's countdown badge, mirroring the two indicators above
        scheduled = sum(1 for a in agents
                        if a.scheduled_messages() or a.event_waits())
        # "bg_shell" = quiet (not busy) but a background command it started
        # (a Bash run_in_background call, a shell's `cmd &`) is still running;
        # drives the row's gear badge, mirroring the three indicators above
        bg_shell = sum(1 for a in agents if a.is_bg_shell_busy())
        # "asleep" = stopped by Options > Free up RAM; counted in the row and
        # rail tooltips (the badge's grey keys on active == 0, sidebar.ws_state)
        asleep = sum(1 for a in agents if a.is_asleep())
        return {"total": len(agents), "active": active, "error": error,
                "busy": busy, "waiting": waiting, "limit_blocked": limit_blocked,
                "scheduled": scheduled, "bg_shell": bg_shell, "asleep": asleep,
                "idle": len(agents) - active - error}

    def next_agent_name(self, ws_id: str) -> str:
        """Per-workspace numbering: each workspace counts Agent 1, 2, 3…,
        monotonically (max + 1), so a name is never reused after a delete.

        This used to be one half of a generic _next_numbered(base); the other
        half minted role names ("Testing Agent 2") for the task-to-role
        heuristic that has since been removed, and "Agent" is now the only base
        there is.
        """
        ws = self.workspace(ws_id)
        agents = ws.agents if ws else []
        highest = 0
        for a in agents:
            m = _AGENT_NAME_RE.fullmatch(a.spec.name)
            if m:
                highest = max(highest, int(m.group(1)))
        return f"Agent {highest + 1}"

    def resolve_agent(self, ident: str):
        """Find an agent by id or (case-insensitive) display name, any ws."""
        for a in self.all_agents():
            if a.id == ident:
                return a
        low = (ident or "").strip().lower()
        for a in self.all_agents():
            if a.spec.name.lower() == low:
                return a
        return None

    def workspace_of(self, agent_id: str):
        for w in self._workspaces:
            if any(a.id == agent_id for a in w.agents):
                return w
        return None

    # ----------------------------------------------------------- mutation ---

    def create_workspace(self, name: str, project_path: str = "",
                         layout: str = DEFAULT_LAYOUT,
                         lanes: bool = False) -> Workspace:
        path = project_path or os.path.expanduser("~")
        ws = Workspace(id=uuid.uuid4().hex, name=name, project_path=path,
                       layout=layout or DEFAULT_LAYOUT,
                       board=coordination.WorkspaceBoard(path),
                       lanes=bool(lanes))
        self._workspaces.append(ws)
        self.workspaceAdded.emit(ws)
        self.dirty.emit()
        if not self._active_id:
            self.set_active(ws.id)
        return ws

    def set_workspace_path(self, ws_id: str, path: str) -> None:
        ws = self.workspace(ws_id)
        if ws is None or not path or ws.project_path == path:
            return
        old_path = ws.project_path
        ws.project_path = path
        self._board_missed.pop(ws_id, None)     # a new folder: look at once
        ws.board = coordination.WorkspaceBoard(path)  # new folder, new board
        # keep existing agents pointed at the new folder + board: update the
        # cwd of agents that still followed the workspace (preserve custom
        # cwds), and re-inject coordination so Claude flags/system-prompt track
        # the new board. Takes effect on the next (re)start of each agent.
        for agent in ws.agents:
            # the restore takes D:\Proj and d:/proj for one folder, so Change
            # folder must too, or a held agent stays on the moved one
            if not agent.spec.lane and lanes.same_path(agent.spec.cwd,
                                                       old_path):
                agent.spec.cwd = path
            self._apply_coordination(ws, agent)
        self.workspacePathChanged.emit(ws_id, path)
        self._recompute(ws_id)  # scaffold + roster the new board immediately
        self.dirty.emit()

    def set_workspace_lanes(self, ws_id: str, on: bool) -> bool:
        """The workspace's lanes toggle. Persisted, so it goes through
        _touch. Starts no git and changes no agent: it only decides whether
        the New Agent dialog ticks "Own lane" for this workspace."""
        ws = self.workspace(ws_id)
        if ws is None:
            return False
        on = bool(on)
        if ws.lanes != on:
            ws.lanes = on
            self.workspaceLanesChanged.emit(ws_id, on)
            self._touch(ws_id)
        return True

    # Where finished work is tested: this PC, GitHub (app/github_tests.py)
    # or the user's test PC (app/remote_tests.py). Only the USER picks, and
    # no bridge op can: GitHub gets unfinished work, which on a public
    # repository anyone can read, and the test PC runs what agents wrote.

    def tests_place(self, ws: Workspace | None) -> str:
        """Where this workspace's lanes are tested: "" (this PC), "github" or
        "pc". The Options GitHub switch moves every workspace but the ones on
        the test PC. Those test here while the user has the test PC switched
        off: their pick is never traded for GitHub."""
        if ws is not None and ws.tests_on == "pc":
            return "pc" if self.test_pc_on() else ""
        if self._github_tests_everywhere or (
                ws is not None and ws.tests_on == "github"):
            return "github"
        return ""

    def github_tests_on(self, ws: Workspace | None) -> bool:
        return self.tests_place(ws) == "github"

    def set_workspace_tests(self, ws_id: str, place: str,
                            commands: dict | None = None) -> bool:
        """The user's pick for a workspace, and with `commands` what the test
        PC runs for it. Persisted, and it reaches each lane's next review
        without a restart (_apply_reviewers). False for the test PC without
        a finish check."""
        ws = self.workspace(ws_id)
        if ws is None or place not in TEST_PLACES:
            return False
        commands = (ws.test_commands if commands is None
                    else remote_tests.clean_commands(commands))
        if place == "pc" and not commands:
            return False
        if (ws.tests_on, ws.test_commands) != (place, commands):
            ws.tests_on, ws.test_commands = place, dict(commands)
            self._reapply_lanes(ws)
            self.testsChanged.emit(ws_id)
            self._touch(ws_id)
        return True

    def test_pc(self) -> dict:
        """The test PC the user set up, {} for none. It stays when it is
        switched off ("on")."""
        return dict(self._test_pc)

    def test_pc_on(self) -> bool:
        return self._test_pc.get("on") is True

    def test_pc_files(self) -> str:
        """The folder with AI Hive's key for it."""
        return test_pc_setup.folder(self.reviewers_dir)

    def set_test_pc(self, value) -> None:
        """Set, switch or ({}) forget the test PC. The window keeps it with
        its other settings. Every lane's next review follows. Forgetting it
        also ends each workspace's pick: another PC set up later gets no
        project's commits until the user picks it there. The commands stay."""
        value = remote_tests.clean_pc(value)
        if value == self._test_pc:
            return
        self._test_pc = value
        for ws in self._workspaces:
            if not value and ws.tests_on == "pc":
                ws.tests_on = ""
                self._touch(ws.id)
            self._reapply_lanes(ws)
        self.testsChanged.emit("")

    def set_github_tests_everywhere(self, on: bool) -> None:
        """The Options switch. The window keeps it with its other settings;
        each workspace's own switch stays as the user left it."""
        if self._github_tests_everywhere == bool(on):
            return
        self._github_tests_everywhere = bool(on)
        for ws in self._workspaces:
            self._reapply_lanes(ws)
        self.testsChanged.emit("")

    def _reapply_lanes(self, ws: Workspace) -> None:
        """Every laned agent's reviewers file now, and its prompt for its
        next start."""
        for agent in ws.agents:
            if agent.spec.lane:
                self._apply_coordination(ws, agent)

    # ------------------------------------------------------- reviewers ---
    # Picked only by the USER (the workspace header's Reviewers, a card's
    # tray or lane chip). No bridge op can change them: an agent choosing
    # its own reviewer would be grading its own homework.
    #
    # The integrator has ONE list, its workspace's "integrator" one: the
    # header and its card both edit that, so they can't disagree. An
    # implementer follows its workspace's "lane" list until the user gives
    # its card a list of its own, and picking a new "lane" list puts every
    # implementer back on it.

    def workspace_reviewers(self, ws_id: str, role: str) -> list:
        """The reviewers `role` ("lane" or "integrator") gets in this
        workspace, the default when the user picked none."""
        ws = self.workspace(ws_id)
        return reviewers.resolve(ws.reviewers.get(role) if ws else None)

    def effective_reviewers(self, ws: Workspace, agent: TerminalAgent) -> list:
        """Who reviews `agent`'s work: for the integrator its workspace's
        "integrator" list, for anyone else its own list, else the
        workspace's "lane" one. The default when that is empty."""
        if ws.integrator_uid and ws.integrator_uid == agent.spec.uid:
            return reviewers.resolve(ws.reviewers.get("integrator"))
        return reviewers.resolve(agent.spec.reviewers,
                                 ws.reviewers.get("lane"))

    def review_providers(self) -> set:
        """The providers some laned agent's `aihive-review` runs on: its
        reviewers spend that provider's usage with no agent of it open
        (usage_poll.provider_used)."""
        out = set()
        for ws in self._workspaces:
            for agent in ws.agents:
                if agent.spec.lane:
                    out.update(r["provider"]
                               for r in self.effective_reviewers(ws, agent))
        return out

    def set_workspace_reviewers(self, ws_id: str, role: str, value) -> bool:
        """Set a workspace's reviewers for `role`; None or the default
        clears it. Every laned agent's reviewers file follows at once, so
        running agents use the new list at their next review.

        A new "lane" list goes to every implementer: the cards' own lists
        are dropped. The same list again changes nothing, own lists
        included: the header's dialog saves both roles at once, and a change
        to the integrator's must not undo the cards' picks."""
        ws = self.workspace(ws_id)
        if ws is None or role not in reviewers.ROLES:
            return False
        if self._store_reviewers(ws, role, value):
            if role == "lane":
                for agent in ws.agents:
                    agent.spec.reviewers = []
            self._reviewers_changed(ws)
        return True

    @staticmethod
    def _store_reviewers(ws: Workspace, role: str, value) -> bool:
        """Put a role's list on the workspace, the default as no entry.
        True when that changed it."""
        got = reviewers.clean(value)
        if got is None or reviewers.is_default(got):
            return ws.reviewers.pop(role, None) is not None
        changed = ws.reviewers.get(role) != got
        ws.reviewers[role] = got
        return changed

    def set_agent_reviewers(self, ws_id: str, agent_id: str, value) -> bool:
        """An implementer's own reviewers; None or [] goes back to the
        workspace's. False for the integrator, which has no list of its own
        (set_workspace_reviewers with "integrator" is its list)."""
        ws = self.workspace(ws_id)
        agent = self.agent(ws_id, agent_id) if ws is not None else None
        if agent is None or self.is_integrator(agent):
            return False
        got = reviewers.clean(value) or []
        if got != agent.spec.reviewers:
            agent.spec.reviewers = got
            self._reviewers_changed(ws)
        return True

    def set_agent_account(self, ws_id: str, agent_id: str,
                          account_id: str) -> bool:
        """Which login of its provider the agent runs on from its next start
        (app/accounts.py). Saved at once: a switch lost to a crash would put
        the agent back on the login whose limit it was moved off. Starting it
        there is the caller's (MainWindow._switch_agent_account)."""
        agent = self.agent(ws_id, agent_id)
        if agent is None or not isinstance(account_id, str):
            return False
        if agent.spec.account != account_id:
            agent.spec.account = account_id
            self._touch(ws_id)
        return True

    def set_agent_model(self, ws_id: str, agent_id: str, model: str,
                        effort: str | None = None) -> bool:
        """The model (and effort) the agent launches with from its next
        start, saved at once like its account (an account fallback moves
        both together). False when the agent is gone."""
        agent = self.agent(ws_id, agent_id)
        if agent is None:
            return False
        if agent.spec.set_model(model, effort):
            self._touch(ws_id)
        return True

    def set_agent_switch_back(self, ws_id: str, agent_id: str,
                              record: dict) -> bool:
        """Remember (or, with {}, forget) the login to move the agent back
        to once its limit resets (app/account_fallback.py). Saved at once:
        an AI Hive restart in between must still move it back."""
        agent = self.agent(ws_id, agent_id)
        if agent is None or not isinstance(record, dict):
            return False
        if agent.spec.switch_back != record:
            agent.spec.switch_back = dict(record)
            self._touch(ws_id)
        return True

    def _reviewers_changed(self, ws: Workspace) -> None:
        self._review_programs_cache = None   # a CLI may have been installed
        self._reapply_lanes(ws)
        self.reviewersChanged.emit(ws.id)
        self._touch(ws.id)

    def reapply_reviewers(self) -> None:
        """Point every agent at its reviewers and its draft again: run once
        `reviewers_dir` is set, for the agents a restore built before it."""
        for ws in self._workspaces:
            for agent in ws.agents:
                self._apply_consult(agent)
                if agent.spec.lane:
                    self._apply_reviewers(ws, agent)

    def _tests_on_github(self, ws: Workspace, agent: TerminalAgent) -> bool:
        """Does this agent's review test its lane on GitHub? Never the
        integrator's: its pull request is tested there already."""
        return (self.github_tests_on(ws)
                and ws.integrator_uid != agent.spec.uid)

    def _tests_told(self, ws: Workspace, agent: TerminalAgent) -> str:
        """Where an agent's instructions say tests run. The integrator hears
        of the test PC too: `aihive-test` works for it."""
        place = self.tests_place(ws)
        return place if place == "pc" or self._tests_on_github(ws, agent) \
            else ""

    def _tests_entry(self, ws: Workspace, agent: TerminalAgent) -> dict:
        """The test PC in an agent's reviewers file, {} for none. The
        integrator's review runs no tests, only its `aihive-test` does."""
        if self.tests_place(ws) != "pc":
            return {}
        # commands run where the user works, which can be a folder inside
        # the repository
        root = lanes.find_repo_root(ws.project_path)
        try:
            inside = os.path.relpath(ws.project_path, root) if root else ""
        except ValueError:
            inside = ""
        return remote_tests.entry(
            self._test_pc, self.test_pc_files(), ws.test_commands,
            folder="" if inside == "." else inside,
            in_review=ws.integrator_uid != agent.spec.uid)

    def _review_programs(self) -> dict:
        """The reviewer CLIs as AI Hive finds them, for the runner: an
        agent's shell may not have claude's native install on its PATH."""
        # kept a minute: a CLI installed meanwhile is found soon after
        if (self._review_programs_cache is None
                or time.monotonic() - self._review_programs_at > 60.0):
            self._review_programs_at = time.monotonic()
            found = {}
            for key in reviewers.REVIEWER_PROVIDERS:
                try:
                    prog = providers.resolve_program(key)
                except Exception:
                    prog = ""
                if prog and os.path.isfile(prog):
                    found[key] = prog
            self._review_programs_cache = found
        return self._review_programs_cache

    def _apply_consult(self, agent: TerminalAgent) -> None:
        """Tell the Planner's commands in this agent where AI Hive listens.
        Every AI agent, since most CLIs keep running when they become the
        Planner. The file is there only for the Planner
        (planning.Planning._point). Per run, never saved."""
        path = (consult.pointer_path(self.reviewers_dir, agent.spec.uid)
                if agent.spec.provider in providers.AI_PROVIDER_KEYS else "")
        if path:
            agent.spec.env[consult.CONSULT_ENV] = path
        else:
            agent.spec.env.pop(consult.CONSULT_ENV, None)

    def _apply_reviewers(self, ws: Workspace, agent: TerminalAgent,
                         folder_ok: bool = True) -> list:
        """Point a laned agent's `aihive-review` at its reviewers file and
        write the file; returns its reviewers, for its prompt. Anyone else
        has the env vars removed. They are per run, never saved.

        The file goes in `reviewers_dir` (AI Hive's folder next to the
        session, set by MainWindow), keyed by the agent's uid: never in the
        project, where an agent could rewrite what the pre-approved runner
        runs, and never under the workspace folder, which can change while
        the agent keeps the path it launched with. Until that folder is set
        (the restore runs first; reapply_reviewers catches up) there is no
        file and no env var."""
        env = agent.spec.env
        env.pop(reviewers.REVIEWERS_ENV, None)
        env.pop(reviewers.PROGRAMS_ENV, None)
        # a laned Planner has them too: most CLIs keep running when the role
        # goes, and one without the env var would review with the default
        if not agent.spec.lane or ws.board is None:
            return []
        rl = self.effective_reviewers(ws, agent)
        path = reviewers.file_path(self.reviewers_dir, agent.spec.uid)
        if not path:
            return rl
        env[reviewers.REVIEWERS_ENV] = path
        env[reviewers.PROGRAMS_ENV] = reviewers.programs_env(
            self._review_programs())
        role = ("integrator" if ws.integrator_uid == agent.spec.uid
                else "lane")
        if not reviewers.write_file(path, rl, role,
                                    self._review_programs(),
                                    accounts=self.review_accounts,
                                    logins=self.review_logins,
                                    github_tests=self._tests_on_github(
                                        ws, agent),
                                    tests=self._tests_entry(ws, agent)):
            self._audit(f"REVIEWERS-FAIL agent={agent.spec.name!r}: "
                        f"{path} could not be written")
        return rl

    def set_layout(self, ws_id: str, layout: str) -> None:
        ws = self.workspace(ws_id)
        if ws is None or ws.layout == layout:
            return
        ws.layout = layout
        self.layoutChanged.emit(ws_id, layout)
        self.dirty.emit()

    def rename_workspace(self, ws_id: str, name: str) -> None:
        ws = self.workspace(ws_id)
        name = name.strip()
        if ws is None or not name or ws.name == name:
            return
        ws.name = name
        self.workspaceRenamed.emit(ws_id, name)
        self.dirty.emit()

    def remove_workspace(self, ws_id: str) -> None:
        ws = self.workspace(ws_id)
        if ws is None:
            return
        for agent in list(ws.agents):
            agent.dispose()
            agent.deleteLater()
        ws.agents.clear()
        self._workspaces.remove(ws)
        self.workspaceRemoved.emit(ws_id)
        if self._active_id == ws_id:
            self._active_id = ""
            if self._workspaces:
                self.set_active(self._workspaces[0].id)
        self.dirty.emit()

    def set_active(self, ws_id: str) -> None:
        if ws_id == self._active_id or self.workspace(ws_id) is None:
            return
        self._active_id = ws_id
        self.activeChanged.emit(ws_id)
        self.dirty.emit()

    def reorder_workspaces(self, ordered_ids: list) -> None:
        """Re-sequence workspaces to match the sidebar's new top-to-bottom
        order. Order is persisted implicitly by list position in
        `to_session_dict`; ids not present keep their relative tail order."""
        rank = {wid: i for i, wid in enumerate(ordered_ids)}
        before = [w.id for w in self._workspaces]
        self._workspaces.sort(key=lambda w: rank.get(w.id, len(rank)))
        if [w.id for w in self._workspaces] != before:
            self.sidebarLayoutChanged.emit()

    def reorder_agents(self, ws_id: str, ordered_ids: list) -> None:
        """Re-sequence a workspace's agents to match a drag-reorder of its
        cards. Agent order is persisted implicitly by list position in
        `to_session_dict` (and restored in that order), so this just re-sorts
        `ws.agents` and marks the session dirty. Ids not present keep their
        relative tail order — a robust no-loss reconcile like reorder_workspaces."""
        ws = self.workspace(ws_id)
        if ws is None:
            return
        rank = {aid: i for i, aid in enumerate(ordered_ids)}
        before = [a.id for a in ws.agents]
        ws.agents.sort(key=lambda a: rank.get(a.id, len(rank)))
        if [a.id for a in ws.agents] != before:
            self.dirty.emit()

    # ------------------------------------------------------- agent lanes ---
    # A lane is the agent's private git worktree (app/lanes.py). The record is
    # persisted, so both mutations mark the session dirty, and both re-apply
    # coordination: the system prompt carries the lane's branch and base, and
    # whether the agent skims the roster (laned) or reads the board.

    def set_agent_lane(self, ws_id: str, agent_id: str, lane: dict,
                       cwd: str = "") -> bool:
        ws = self.workspace(ws_id)
        agent = self.agent(ws_id, agent_id)
        lane = lanes.clean_lane(lane)
        if ws is None or agent is None or not lane:
            return False
        agent.spec.lane = lane
        if cwd:
            agent.spec.cwd = cwd
        self._apply_coordination(ws, agent)
        self._rearm(ws, agent)
        self._touch(ws_id)
        return True

    def clear_agent_lane(self, ws_id: str, agent_id: str) -> bool:
        """The agent has no lane after all (creation failed): it works in the
        workspace folder, exactly like an agent made with lanes off."""
        ws = self.workspace(ws_id)
        agent = self.agent(ws_id, agent_id)
        if ws is None or agent is None:
            return False
        agent.spec.lane = {}
        agent.lane_view = None
        agent.spec.cwd = ws.project_path
        if ws.integrator_uid and ws.integrator_uid == agent.spec.uid:
            # made integrator while its lane was being created, and the
            # creation failed: an integrator without a lane can't branch
            ws.integrator_uid = ""
            ws.auto_ship = auto_ship.disarmed(ws.auto_ship)
        elif (not ws.auto_ship["all"]
              and agent.spec.uid in ws.auto_ship["uids"]):
            # a picked lane that never came to be: shipping the other picks
            # without it is not what the user asked for, so it goes off
            ws.auto_ship = auto_ship.clean(
                {**ws.auto_ship, "on": False})
        self._apply_coordination(ws, agent)
        self._rearm(ws, agent)
        self._touch(ws_id)
        return True

    def take_lane_repairs(self) -> list:
        """The (ws_id, agent_id) pairs load_session_dict found with a missing
        lane folder, once. Each of those agents is holding its start."""
        out, self._lane_repairs = self._lane_repairs, []
        return out

    def _rearm(self, ws, agent) -> None:
        # the lane hooks' env vars and settings file follow the lane record
        if self.arm_agent is not None:
            self.arm_agent(ws, agent)

    # ------------------------------------------------------ integrator ---
    # One laned AI agent per workspace, picked only by the USER (the
    # card's Make integrator, or the role's tick in New Agent or New
    # Workspace). No bridge op (and so no agent) can set it.

    def integrator(self, ws_id: str) -> TerminalAgent | None:
        """The workspace's integrator: always a laned agent, or None."""
        ws = self.workspace(ws_id)
        if ws is None or not ws.integrator_uid:
            return None
        return next((a for a in ws.agents
                     if a.spec.uid == ws.integrator_uid and a.spec.lane), None)

    def is_integrator(self, agent: TerminalAgent) -> bool:
        ws = self.workspace_of(agent.id)
        return bool(ws is not None and ws.integrator_uid
                    and ws.integrator_uid == agent.spec.uid)

    def can_integrate(self, agent: TerminalAgent) -> str:
        """"" when `agent` may be a workspace's integrator, else why not. It
        needs its own lane (it branches and commits) and an AI CLI's prompt
        (the request is typed into it)."""
        if self.is_planner(agent):
            return ("This agent is the Planner, and no agent holds both "
                    "roles. Remove that role first.")
        if (agent.spec.provider not in providers.AI_PROVIDER_KEYS
                or not agent.is_pty):
            return "Only an AI agent can be the integrator."
        if not agent.spec.lane:
            return "The integrator needs its own lane (git worktree)."
        if self.lane_mates(agent):
            # its lane is the one it merges the others into: a mate's work
            # there would ship as integrator work, unflagged and unreviewed
            return ("The integrator needs a lane of its own, and other "
                    "agents share this one.")
        return ""

    @staticmethod
    def click_only(agent: TerminalAgent) -> str:
        """Why `agent`, as the integrator, ships only on the user's click
        (CLICK_ONLY), "" when Auto-ship and a plan may ask it too."""
        return CLICK_ONLY.get(agent.spec.provider, "")

    def lane_mates(self, agent: TerminalAgent) -> list:
        """The other agents, in any workspace, that work in `agent`'s lane
        (lanes.same_lane). Empty for an agent without a lane."""
        if not agent.spec.lane:
            return []
        return [a for a in self.all_agents()
                if a is not agent and lanes.same_lane(a.spec.lane,
                                                      agent.spec.lane)]

    def set_integrator(self, ws_id: str, agent_id: str) -> bool:
        """Make `agent_id` the workspace's one integrator, or clear the role
        with "". The old and new integrator's system prompts change at their
        next launch, like every other launch flag. The new one's own
        reviewers go: they were its pick as an implementer, and the
        integrator runs its workspace's "integrator" list."""
        ws = self.workspace(ws_id)
        if ws is None:
            return False
        uid = ""
        if agent_id:
            agent = self.agent(ws_id, agent_id)
            if agent is None or self.can_integrate(agent):
                return False
            uid = agent.spec.uid
        if uid == ws.integrator_uid:
            return True
        changed = {uid, ws.integrator_uid}
        ws.integrator_uid = uid
        if uid:
            agent.spec.reviewers = []
        # armed for one integrator, never handed to the next; what was
        # already asked for stays asked for
        ws.auto_ship = auto_ship.disarmed(ws.auto_ship)
        for agent in ws.agents:
            if agent.spec.uid in changed:
                agent.spec.fresh_prompt = agent.spec.session_id
            self._apply_coordination(ws, agent)
        self._touch(ws_id)
        return True

    # --------------------------------------------------------- planner ---
    # One AI agent per workspace that writes plans with the user, picked only
    # by the USER (the card's Make planner, or New Agent's tick). No bridge op can set it. It is
    # never the integrator, builds nothing, and gets no plan's task.

    def planner(self, ws_id: str) -> TerminalAgent | None:
        ws = self.workspace(ws_id)
        if ws is None or not ws.planner_uid:
            return None
        return next((a for a in ws.agents if a.spec.uid == ws.planner_uid),
                    None)

    def is_planner(self, agent: TerminalAgent) -> bool:
        ws = self.workspace_of(agent.id)
        return bool(ws is not None and ws.planner_uid
                    and ws.planner_uid == agent.spec.uid)

    def can_plan(self, agent: TerminalAgent) -> str:
        """"" when `agent` may be a workspace's Planner, else why not."""
        if (agent.spec.provider not in providers.AI_PROVIDER_KEYS
                or not agent.is_pty):
            return "Only an AI agent can be the Planner."
        if self.is_integrator(agent):
            return ("This agent is the integrator, and no agent holds both "
                    "roles. Remove that role first.")
        return ""

    def set_planner(self, ws_id: str, agent_id: str) -> bool:
        """Make `agent_id` the workspace's one Planner, or clear the role
        with "". The old and new holder change together. Their launch
        instructions change at their next start."""
        ws = self.workspace(ws_id)
        if ws is None:
            return False
        uid = ""
        if agent_id:
            agent = self.agent(ws_id, agent_id)
            if agent is None or self.can_plan(agent):
                return False
            uid = agent.spec.uid
        if uid == ws.planner_uid:
            return True
        changed = {uid, ws.planner_uid}
        ws.planner_uid = uid
        for agent in ws.agents:
            if agent.spec.uid in changed:
                agent.spec.fresh_prompt = agent.spec.session_id
                self._apply_coordination(ws, agent)
        self._touch(ws_id)
        return True

    def set_collaborators(self, ws_id: str, rows) -> bool:
        """The user's pick for this workspace, kept through a change of
        Planner."""
        ws = self.workspace(ws_id)
        if ws is None:
            return False
        ws.collaborators = collaborators.clean(rows)
        self._touch(ws_id)
        return True

    def set_role_note(self, ws_id: str, uid: str, text: str,
                      session: str | None = None) -> None:
        """Have `text` typed into that agent's current conversation once it
        is free (`session` "": whichever it has by then), or drop what waits
        there with ""."""
        ws = self.workspace(ws_id)
        if ws is None:
            return
        agent = next((a for a in ws.agents if a.spec.uid == uid), None)
        if text and agent is not None:
            ws.role_notes[uid] = {
                "text": text, "session": agent.spec.session_id
                if session is None else session}
        elif ws.role_notes.pop(uid, None) is None:
            return
        self._touch(ws_id)

    def set_auto_ship(self, ws_id: str, cfg) -> bool:
        """The workspace's auto-ship setting (app/auto_ship.py), from the
        user's Auto-ship dialog or from MainWindow recording what it asked
        the integrator for. Off without an integrator. Persisted."""
        ws = self.workspace(ws_id)
        if ws is None:
            return False
        cfg = auto_ship.clean(cfg)
        if self.integrator(ws_id) is None:
            cfg = auto_ship.disarmed(cfg)
        present = {a.spec.uid for a in ws.agents}
        cfg["uids"] = [u for u in cfg["uids"] if u in present]
        cfg = auto_ship.clean(cfg)
        if cfg == ws.auto_ship:
            return True
        ws.auto_ship = cfg
        self._touch(ws_id)
        return True

    def set_lane_views(self, ws_id: str, views: dict) -> None:
        """What the lane poller saw ({uid: lanes.LaneView}) onto this
        workspace's agents, for the board roster's lane columns. Transient
        status like busy/idle: rewrites the roster, never marks the session
        dirty (a 15 s poll must never rewrite session.json)."""
        ws = self.workspace(ws_id)
        if ws is None:
            return
        changed = False
        for agent in ws.agents:
            view = views.get(agent.spec.uid) if agent.spec.lane else None
            if view != agent.lane_view:
                agent.lane_view = view
                changed = True
        if changed:
            self._recompute(ws_id)

    # -------------------------------------------------- sidebar layout ---

    def _normalize_layout(self, nodes: list) -> list:
        """Validate a sidebar layout against live workspaces: drop unknown ids,
        de-dupe, and append any unplaced workspace uncategorized at the end."""
        known = {w.id for w in self._workspaces}
        seen: set[str] = set()
        out: list[dict] = []
        for n in nodes or []:
            if not isinstance(n, dict):
                continue
            if n.get("type") == "workspace":
                wid = n.get("id")
                if wid in known and wid not in seen:
                    seen.add(wid)
                    out.append({"type": "workspace", "id": wid})
            elif n.get("type") == "category":
                kids = [c for c in n.get("children", [])
                        if c in known and c not in seen]
                seen.update(kids)
                out.append({"type": "category",
                            "id": n.get("id") or uuid.uuid4().hex,
                            "name": str(n.get("name", "Category")),
                            "collapsed": bool(n.get("collapsed", False)),
                            "children": kids})
        for w in self._workspaces:
            if w.id not in seen:
                out.append({"type": "workspace", "id": w.id})
        return out

    @staticmethod
    def _flatten_ws_ids(nodes: list) -> list:
        ids: list[str] = []
        for n in nodes:
            if n["type"] == "workspace":
                ids.append(n["id"])
            elif n["type"] == "category":
                ids.extend(n.get("children", []))
        return ids

    def sidebar_layout(self) -> list:
        """The effective sidebar layout (normalized). Defaults to all
        workspaces uncategorized in their current order when none is stored."""
        return self._normalize_layout(self._sidebar_nodes)

    def apply_sidebar_layout(self, nodes: list, emit: bool = True) -> None:
        """Adopt a new sidebar layout (order + categories) from the sidebar,
        re-sequencing workspaces to its flattened display order."""
        norm = self._normalize_layout(nodes)
        self._sidebar_nodes = norm
        flat = self._flatten_ws_ids(norm)
        rank = {wid: i for i, wid in enumerate(flat)}
        self._workspaces.sort(key=lambda w: rank.get(w.id, len(rank)))
        if emit:
            self.sidebarLayoutChanged.emit()

    def add_terminal(self, ws_id: str, spec: AgentSpec,
                     autostart: bool = True) -> TerminalAgent | None:
        ws = self.workspace(ws_id)
        if ws is None or len(ws.agents) >= MAX_AGENTS_PER_WORKSPACE:
            return None
        if not spec.cwd:
            spec.cwd = ws.project_path
        agent = TerminalAgent(spec, parent=self)  # model-owned, never a widget
        ws.agents.append(agent)
        self._wire_agent(ws, agent)
        self._apply_coordination(ws, agent)
        # arm MCP tools (worker log_activity / orchestrator full) BEFORE the
        # agent starts — a worker must launch WITH its config to log at all
        if self.arm_agent is not None:
            self.arm_agent(ws, agent)
        self.terminalAdded.emit(ws_id, agent)
        self.terminalCountChanged.emit(ws_id, len(ws.agents))
        self._recompute(ws_id)
        self.dirty.emit()
        if autostart:
            agent.start()
        return agent

    def remove_terminal(self, ws_id: str, agent_id: str) -> None:
        ws = self.workspace(ws_id)
        agent = self.agent(ws_id, agent_id)
        if ws is None or agent is None:
            return
        agent.dispose()
        ws.agents.remove(agent)
        if ws.integrator_uid and ws.integrator_uid == agent.spec.uid:
            ws.integrator_uid = ""      # the role goes with the card
            ws.auto_ship = auto_ship.disarmed(ws.auto_ship)
        elif ws.planner_uid and ws.planner_uid == agent.spec.uid:
            ws.planner_uid = ""
        ws.role_notes.pop(agent.spec.uid, None)
        if agent.spec.uid in ws.auto_ship["uids"]:
            # a closed agent leaves the pick; an empty pick turns it off
            cfg = dict(ws.auto_ship)
            cfg["uids"] = [u for u in cfg["uids"] if u != agent.spec.uid]
            ws.auto_ship = auto_ship.clean(cfg)
        self.terminalRemoved.emit(ws_id, agent_id)
        self.terminalCountChanged.emit(ws_id, len(ws.agents))
        self._recompute(ws_id)
        self.dirty.emit()
        agent.deleteLater()

    # ------------------------------------------------ stats + coordination ---

    def _wire_agent(self, ws: Workspace, agent: TerminalAgent) -> None:
        # model-side connections; agent is deleteLater'd on removal so these
        # auto-disconnect. ws.id (a str) is safe to capture. Every one of
        # these mutations is PERSISTED (running/task/assignment/name), so each
        # must also mark the session dirty — otherwise a reassignment or
        # completion is lost if the process dies before a graceful close.
        # spec.role is NOT here: build_spec sets it once from the kind and
        # nothing mutates it any more, so there is no signal to listen to.
        wid = ws.id
        agent.status_changed.connect(lambda *_: self._touch(wid))
        agent.starting.connect(
            lambda a=agent: self._coordinate_before_start(wid, a))
        agent.task_changed.connect(lambda *_: self._touch(wid))
        agent.assignment_changed.connect(lambda *_: self._touch(wid))
        agent.name_changed.connect(lambda *_: self._touch(wid))
        agent.font_changed.connect(lambda *_: self.dirty.emit())
        # asleep is saved as running, and the roster says "asleep"
        agent.asleep_changed.connect(lambda *_: self._touch(wid))
        # recovery (verify-before-resume) must never land on a peer's
        # conversation, so give the agent a live view of its folder-mates' pins
        agent._sibling_sessions = lambda a=agent: self.sibling_session_ids(a)
        # ...and of the folder-mates themselves, for the resumes that open the
        # folder's newest conversation (Grok's --continue, an unpinned Gemini)
        agent._folder_mates = lambda a=agent: self.folder_mates(a)
        # so the agent can record WHY a limit banner on its screen did not
        # latch (see TerminalAgent._note_limit_skip). Routed through the
        # manager's own hook, so it is a no-op until MainWindow sets one.
        agent.audit = self._audit
        agent.cli_updates = lambda: self.cli_updates
        # ...and save the stream when its card's scrollback doubles rows
        # (TerminalAgent.note_render_dup), read lazily like `audit`
        agent.render_dump = self._render_dump
        # busy/standby is TRANSIENT (not persisted): refresh the badge. The
        # one persisted thing it moves is last_active, saved to the minute
        # (see _agent_dict), so only a burst that ends in a new minute marks
        # dirty. Marking it on every burst would thrash saves.
        saved_minute = [agent.last_active_at() // 60]

        def on_activity(busy, a=agent):
            self._recompute(wid)
            minute = a.last_active_at() // 60
            if not busy and minute != saved_minute[0]:
                saved_minute[0] = minute
                self.dirty.emit()
        agent.activity_changed.connect(on_activity)
        # waiting-for-input is likewise transient (drives the "?" indicator):
        # refresh the badge AND announce the rising edge so the UI can chime
        agent.waiting_changed.connect(
            lambda waiting, wid=wid, aid=agent.id:
            self._on_agent_waiting(wid, aid, waiting))
        agent.reply_finished.connect(
            lambda wid=wid, aid=agent.id: self.agentReplied.emit(wid, aid))
        # cut off by the plan limit — also transient, but announced so the
        # window can record it. Auto-continue depends on this having been seen,
        # so it must leave a forensic trace: twice now the feature failed
        # silently and the cause had to be reconstructed from transcripts.
        agent.limit_blocked_changed.connect(
            lambda blocked, wid=wid, aid=agent.id:
            self._on_agent_limit_blocked_changed(wid, aid, blocked))
        # deferred messages are the one derived-looking signal that IS
        # persisted, so unlike busy/waiting/limit above this one refreshes the
        # badge AND marks dirty. It fires on add/cancel/send/miss only — the
        # per-second countdown never reaches the model, which is what keeps
        # this from behaving like `activity_changed` and thrashing saves.
        agent.scheduled_changed.connect(lambda wid=wid: self._touch(wid))
        # idle-but-a-shell-is-still-running is transient like busy/waiting:
        # refresh the badge only, never mark dirty
        agent.bg_shell_changed.connect(lambda *_, wid=wid: self._recompute(wid))
        # the live AI title is transient too, and the board roster shows it:
        # rewrite the roster, never mark dirty
        agent.summary_changed.connect(lambda *_, wid=wid: self._recompute(wid))
        # Dis-allocate any duplicate session_id already held by a sibling agent
        # in the same project directory (e.g. from an old un-isolated sync).
        if agent.spec.session_id and agent.spec.session_id in self.sibling_session_ids(agent):
            agent.spec.session_id = ""

        if agent.spec.provider == "gemini" and not agent.spec.session_id:
            exclude = self.sibling_session_ids(agent)
            live_sid = session_sync.get_gemini_live_session(agent.spec.cwd, exclude=exclude)
            if live_sid:
                agent.spec.session_id = live_sid

    def _on_agent_limit_blocked_changed(self, ws_id: str, agent_id: str,
                                        blocked: bool) -> None:
        """Refresh the derived hourglass count on EVERY edge (like
        `_on_agent_waiting`'s `_recompute`) so the sidebar badge disappears the
        instant an agent resumes, not just when it first gets cut off. The
        RISING edge alone is forwarded to `agentLimitBlocked` — that signal
        feeds the ledger/audit trail, which records the cut-off itself, not
        its resolution."""
        self._recompute(ws_id)
        if blocked:
            self.agentLimitBlocked.emit(ws_id, agent_id)

    def _on_agent_waiting(self, ws_id: str, agent_id: str,
                          waiting: bool) -> None:
        """Refresh derived badge state, and on the RISING edge announce that an
        agent just started waiting for the user (so the UI can chime). Never
        marks dirty — waiting is transient, like busy/standby."""
        self._recompute(ws_id)
        if waiting:
            self.agentWaiting.emit(ws_id, agent_id)

    @perf_section("bg_shell")
    def poll_bg_shell_activity(self) -> None:
        """Snapshot job membership here, read image paths, command lines
        and parents off the GUI thread. One batch at a time even if a
        Windows process query takes longer than the timer interval. Each
        agent's result goes out as it is ready, so one slow agent doesn't
        hold back the ones read before it."""
        if self._shell_poll_running:
            return
        jobs = [(agent.id, job) for agent in self.all_agents()
                if (job := agent.bg_shell_sample()) is not None]
        if not jobs:
            return

        def check():
            try:
                for aid, job in jobs:
                    try:
                        result = job.classify()
                    except Exception:
                        continue  # this agent waits for the next tick
                    self._shell_checked.emit(aid, job, result)
                self._shell_poll_done.emit()
            except (RuntimeError, TypeError):
                pass  # the manager has gone away (PySide raises either)

        self._shell_poll_running = True
        try:
            threading.Thread(target=check, name="background-shell-check",
                             daemon=True).start()
        except RuntimeError:
            self._shell_poll_running = False

    @Slot(str, object, object)
    @perf_section("bg_shell")
    def _apply_shell_check(self, agent_id, job, result) -> None:
        for agent in self.all_agents():
            if agent.id == agent_id and agent.owns_bg_shell_sample(job):
                agent.apply_bg_shell_sample(job, *result)

    @Slot()
    def _end_shell_poll(self) -> None:
        self._shell_poll_running = False

    @perf_section("prompt_sync")
    def sync_prompt_events(self) -> None:
        """Apply new "needs the user" edges the Claude hooks appended since the
        last poll, driving each agent's authoritative waiting state. Read
        incrementally (edges, not a level to reconcile) so a stale line is never
        re-applied after a local output-clear. Best-effort: any error leaves the
        offset untouched and simply retries next tick.

        A turn_set (free-text question) is IGNORED while the agent is actively
        producing output — that means the question was already answered and the
        agent has resumed, so the edge is stale (the user answered faster than
        we polled). Tool prompts have no such guard: they legitimately render
        output while still open."""
        if not self.prompt_events_path:
            return
        records, self._prompt_offset = session_hook.read_prompt_events(
            self.prompt_events_path, self._prompt_offset)
        for rec in records:
            ident = rec.get("agent_id", "")
            agent = self.resolve_agent(ident)
            if agent is None:
                continue
            kind = rec.get("kind")
            if kind == session_hook.EV_TOOL_SET:
                tool_id = rec.get("tool_use_id")
                path = rec.get("transcript_path")
                if (isinstance(tool_id, str) and tool_id
                        and isinstance(path, str) and path):
                    anchor = rec.get("transcript_size")
                    if not isinstance(anchor, int) or anchor < 0:
                        anchor = None
                    sub = rec.get(session_hook.EV_SUB_AGENT)
                    self._unconfirmed_tools.setdefault(ident, []).append(
                        _PendingTool(tool_id, path, anchor,
                                     time.time() + TOOL_CONFIRM_S,
                                     agent.waiting_gen,
                                     sub_agent=(sub if session_hook._plain_id(sub)
                                                else "")))
                else:       # a hook from before tool ids were recorded
                    agent.set_tool_waiting(True)
            elif kind == session_hook.EV_TOOL_CLEAR:
                self._unconfirmed_tools.pop(ident, None)
                if rec.get("tool") == session_hook.ANSWER_TOOL:
                    answers = rec.get("answers")
                    agent.note_answer_submitted(
                        [a for a in answers if isinstance(a, str)]
                        if isinstance(answers, list) else [])
                agent.set_tool_waiting(False)
            elif kind == session_hook.EV_TURN_SET:
                # every Stop writes exactly one TURN_SET or TURN_CLEAR, and
                # either way the reply ended then (a question is a reply too)
                self._note_reply_stopped(agent, rec)
                if not agent.is_busy():
                    agent.set_turn_waiting(True)
            elif kind == session_hook.EV_TURN_CLEAR:
                # the Stop hook's "turn ended on a statement": Claude's exact
                # reply-finished edge (the other providers time it instead)
                self._note_reply_stopped(agent, rec)
                agent.set_turn_waiting(False)
                agent.note_turn_ended()
        self._confirm_tool_prompts()

    def _note_reply_stopped(self, agent, rec) -> None:
        """A Stop can move the persisted last_active on its own: a reply
        Claude gives after a background task opens no turn, so its output
        stamped nothing and the burst's save (see on_activity) saw the old
        minute. Save when the minute moved, as on_activity does."""
        before = agent.last_active_at() // 60
        agent.note_reply_stopped(_event_ts(rec))
        if agent.last_active_at() // 60 != before:
            self.dirty.emit()

    @perf_section("tool_scan")
    def _confirm_tool_prompts(self) -> None:
        """Light the "?" for a tool prompt only once its call is in the
        agent's transcript or its menu is on the agent's screen.

        Claude can fire the PreToolUse hook for AskUserQuestion with no such
        call in the conversation. Measured live 2026-10-16: an integrator's
        turn ended (Stop, turn_clear), and 3 s later a tool_set arrived with
        its id. The transcript never held that call and no PostToolUse or Stop
        followed, so the sticky tool flag kept the "?" lit on an agent that
        had asked nothing. A real call's transcript line was stamped 150 ms
        before its hook ran, so a real prompt normally confirms on the first
        poll.

        Normally: on 2026-12-25 (Claude 2.1.358) an agent's transcript got no
        new line for minutes while its question was open, and the call was
        dropped as a phantom. What stalled the write is unknown (it did not
        reproduce on 2.1.353, 2.1.357 or 2.1.358). So a menu on the screen
        (TerminalAgent.tool_menu_open) proves the call too. It must be the
        last thing drawn: a phantom draws none, and an answered menu has the
        reply under it.

        The same phantom came back on 2026-11-03 (Claude 2.1.317) 3 s after
        an integrator's Stop, this time marked as a sub-agent's call, which
        lit the "?" with no check at all. Its source is Claude's prompt
        suggestion (the next prompt it pre-fills in the input box): a fork
        with every tool denied and no transcript, whose PreToolUse hook
        still runs. A sub-agent's call is now looked for in the sub-agent's
        own transcript, which a real sub-agent writes and the fork never
        does.

        A call the transcript has not shown after TOOL_CONFIRM_S is dropped
        and audited. An unreadable transcript lights the "?": a missed
        question costs the user more than a stray badge. A prompt from before
        the agent's last start, restart or exit (waiting_gen moved) is
        dropped unseen: it belongs to a process that is gone."""
        now = time.time()
        for ident, pending in list(self._unconfirmed_tools.items()):
            agent = self.resolve_agent(ident)
            if agent is None:
                del self._unconfirmed_tools[ident]
                continue
            keep = []
            for tool in pending:
                if tool.gen != agent.waiting_gen:
                    continue
                path = tool.path
                if tool.sub_agent:
                    path = transcripts.subagent_transcript(
                        tool.path, tool.sub_agent)
                if path:
                    seen, tool.resume = transcripts.scan_tool_use(
                        path, tool.tool_id, tool.anchor, tool.resume)
                else:
                    seen = False    # no sub-agent transcript (yet)
                # True, or None = unreadable
                if seen is not False or agent.tool_menu_open():
                    agent.set_tool_waiting(True)
                elif now >= tool.give_up:
                    who = (f" of sub-agent {tool.sub_agent}"
                           if tool.sub_agent else "")
                    self._audit(f"PROMPT-SKIP {agent.spec.name}: tool prompt "
                                f"{tool.tool_id}{who} never reached the "
                                f"transcript or the screen")
                else:
                    keep.append(tool)
            if keep:
                self._unconfirmed_tools[ident] = keep
            else:
                del self._unconfirmed_tools[ident]

    def _touch(self, ws_id: str) -> None:
        """Recompute derived state AND mark the session dirty (persisted
        fields changed)."""
        self._recompute(ws_id)
        self.dirty.emit()

    # ------------------------------------------------- live-session sync ---

    def sibling_session_ids(self, agent: TerminalAgent) -> set:
        """Pinned conversation ids of OTHER agents sharing this agent's
        folder. Recovery must never resume onto one of these — two agents on
        one transcript race and can truncate it (a real past incident)."""
        enc = transcripts.encode_project_dir(agent.spec.cwd)
        out = set()
        for a in self.all_agents():
            if (a is not agent and a.spec.provider == agent.spec.provider
                    and a.spec.session_id
                    and transcripts.encode_project_dir(a.spec.cwd) == enc):
                out.add(a.spec.session_id)
        return out

    def folder_mates(self, agent: TerminalAgent) -> list:
        """OTHER agents of this agent's provider whose cwd is the same
        folder, across every workspace (a conversation on disk belongs to a
        folder, not to a workspace). The folder is the one the CLI works
        in, so a Grok `--cwd` in the card's arguments counts, and so does
        the folder a child launched in before its workspace moved."""
        key = _folder_key(_cli_folder(agent.spec))
        if not key:
            return []
        return [a for a in self.all_agents()
                if a is not agent and a.spec.provider == agent.spec.provider
                and key in _mate_folders(a)]

    def ai_title_reader(self):
        """Snapshot pins on the GUI thread. Running Codex and Muse cards
        get their titles from refresh_model_effort instead."""
        targets = [_title_target(a) for a in self.all_agents()
                   if a.spec.session_id and not (
                       a.spec.provider in ("openai", "muse") and a.is_running())]
        return functools.partial(_read_ai_titles, targets) if targets else None

    @perf_section("ai_titles")
    def refresh_ai_titles(self, rows=None) -> None:
        """Apply a completed poll, or refresh immediately for direct callers.
        Ignore cards closed, repinned or stopped during a read."""
        if rows is None:
            read = self.ai_title_reader()
            rows = read() if read else []
        agents = {a.id: a for a in self.all_agents()}
        for target, title, usage, cache in rows:
            agent = agents.get(target[0])
            if agent is None or _title_target(agent) != target:
                continue
            if isinstance(title, Exception):
                # it fails the same way on every poll: one line says it
                if self._title_fails.get(agent.id) != repr(title):
                    self._title_fails[agent.id] = repr(title)
                    self._audit(f"TITLE-READ-FAIL agent={agent.spec.name!r}: "
                                f"{title!r}")
                continue
            if title:
                agent.set_ai_title(title)
            claude = agent.spec.provider == "claude"
            if usage is not None:
                if claude:
                    # before the badge, which shows the icon beside it
                    agent.set_cache_reading(cache)
                agent.set_token_usage(*usage)
            if claude:
                # a cache runs out with nothing written, and on a stopped
                # agent too
                agent.refresh_cache_state()

    @perf_section("model_sync")
    def refresh_model_effort(self) -> None:
        """Pull each running Claude/Gemini agent's CURRENT model, effort and permission
        mode from its transcript, so the card header follows a `/model`,
        `/effort` or mode change the user did inside the terminal. Polled far more
        often than `refresh_ai_titles`, which is why its reader only touches the
        tail of the file and re-reads nothing while the transcript is unchanged.

        The model and effort are TRANSIENT display state (`set_live_model` never
        persists them; `spec.model`/`spec.effort` stay the launch record). The
        PERMISSION MODE is the deliberate exception and IS written back for Claude, because
        the CLI does not carry a mode across a `--resume`: an agent whose user
        put it in plan or auto mode came back ask-each-time on every reopen,
        which is exactly what the launch flag exists to set. Like a pin change
        in `sync_live_sessions` this marks the session dirty ONLY when the mode
        genuinely changed, so the poll never thrashes saves."""
        changed = False
        for w in self._workspaces:
            for a in w.agents:
                spec = a.spec
                if not a.is_running():
                    continue
                if spec.provider == "claude":
                    model, effort, mode = transcripts.latest_model_effort(
                        spec.cwd, spec.session_id)
                    a.set_live_model(model, effort, mode)
                    # the transcript names modes the command line cannot ("default"
                    # is spelled "manual"), so translate before storing:
                    # spec.permission_mode is a LAUNCH flag, not a reading
                    if mode and spec.set_permission_mode(
                            providers.normalize_permission_mode(mode)):
                        changed = True
                elif spec.provider == "gemini":
                    model, effort, mode = transcripts.latest_gemini_model_effort(
                        spec.cwd, spec.session_id)
                    if model or effort or mode:
                        a.set_live_model(model, effort, mode)
                elif spec.provider == "openai":
                    # Codex assigns its own thread id only after launch. Match
                    # its rollout by cwd + launch time, then keep the id pinned
                    # so later polls read the same session unambiguously.
                    excluded = self.sibling_session_ids(a)
                    sid, model, effort, mode, used, window, summary = (
                        transcripts.latest_codex_state(
                            spec.cwd, spec.session_id, a._session_started,
                            excluded))
                    if sid and sid != spec.session_id:
                        spec.session_id = sid
                        changed = True
                    if model or effort or mode:
                        a.set_live_model(model, effort, mode)
                    if summary:
                        a.set_ai_title(summary)
                    if used and window:
                        a.set_token_usage(used, window)
                elif spec.provider == "muse":
                    # Muse, like Codex, picks its own session id: match the
                    # session by folder and launch time, then keep it pinned.
                    # Muse ids are unique across folders, so every other
                    # Muse card's pin is out, however its folder is spelled.
                    # The card's own processes settle which session is its
                    # (transcripts.latest_muse_session)
                    excluded = {o.spec.session_id for o in self.all_agents()
                                if o is not a and o.spec.provider == "muse"
                                and o.spec.session_id}
                    sid, model, title = transcripts.latest_muse_state(
                        spec.cwd, spec.session_id, a._session_started,
                        excluded,
                        () if spec.session_id else a.session_owner_pids())
                    if sid and sid != spec.session_id:
                        spec.session_id = sid
                        changed = True
                    if model:
                        a.set_live_model(model, "", "")
                    if title:
                        a.set_ai_title(title)
                elif spec.provider == "grok":
                    # grok rewrites summary.json as the model, effort or
                    # title moves (/model), events.jsonl on an auto-approve
                    # toggle, signals.json after each model call
                    _t, model, effort, mode, used, window = (
                        transcripts.latest_grok_state(spec.session_id))
                    if model or effort or mode:
                        a.set_live_model(model, effort, mode)
                    if used and window:
                        a.set_token_usage(used, window)
        if changed:
            self.dirty.emit()

    @perf_section("session_sync")
    def sync_live_sessions(self) -> list:
        """Reconcile each running Claude/Gemini agent's pinned session id with the
        conversation it is ACTUALLY on, so a conversation the user switched to
        (via /resume or /clear inside the TUI, a fork, usage-limit recovery) is
        what comes back on reopen — not the id AI Hive happened to launch with.
        Marks the session dirty when a pin changes. Returns
        [(agent_id, old_id, new_id)] for the caller to audit."""
        changed = []

        # Gemini session sync (only for single-agent folders; multi-agent folders
        # leave pinned IDs alone because filesystem correlation is ambiguous).
        # The folder count includes stopped cards, but only a RUNNING card is
        # repinned (plus one last pass right after its run ends): a stopped
        # card writes nothing, so a newer conversation in its folder is a
        # Gemini outside AI Hive and its pin must survive. Candidates are
        # conversations attributed to the folder (never one without metadata)
        # and written during the card's run.
        gemini_agents = [a for a in self.all_agents() if a.spec.provider == "gemini"]
        g_groups = defaultdict(list)
        for a in gemini_agents:
            g_groups[transcripts.encode_project_dir(a.spec.cwd)].append(a)

        for g_group in g_groups.values():
            if len(g_group) != 1:
                continue  # multi-agent folder: correlation is unsafe
            a = g_group[0]
            # Restart stamps _session_started after the outgoing child began
            # and has minted the fresh pin: that child's writes must not
            # take it back while it stops (or if the new spawn fails)
            replaced = a._session_started > a._run_started_at
            ended = False
            if a.is_running():
                until = 0.0
            elif replaced:
                continue
            elif a.status is AgentStatus.STOPPING:
                # a child asked to stop is still writing: no cutoff yet
                until = 0.0
            elif (a._run_ended_at >= a._run_started_at > 0
                  and time.time() - a._run_ended_at <= GEMINI_FINAL_SYNC_S):
                # a while longer after the run ends, covering a conversation
                # switch between the last tick and Stop and metadata Gemini
                # writes late. The window still ends at the exit, so nothing
                # written after it can win.
                until = a._run_ended_at
                ended = True
            else:
                continue
            exclude = self.sibling_session_ids(a)
            live_sid, live_mt = session_sync.gemini_live_candidate(
                a.spec.cwd, exclude=exclude, since=a._run_started_at,
                until=until)
            # the newest write this run already pinned: after the exit only
            # something newer may move the pin, so another client touching
            # the pinned chat later can't hand it back to an older one
            pinned_mt = getattr(a, "_gemini_pin_mt", (0.0, 0.0))
            pinned_mt = pinned_mt[1] if pinned_mt[0] == a._run_started_at else 0.0
            if ended and live_sid and live_mt <= pinned_mt:
                continue
            if live_sid:
                a._gemini_pin_mt = (a._run_started_at, max(live_mt, pinned_mt))
            if live_sid and live_sid != a.spec.session_id:
                changed.append((a.id, a.spec.session_id, live_sid))
                a.spec.session_id = live_sid
                a.note_conversation_replaced()

        changed += self._sync_grok_sessions()

        running = [a for a in self.all_agents()
                   if a.spec.provider == "claude" and a.is_running()
                   and a.spec.session_id]
        if not running:
            if changed:
                self.dirty.emit()
            return changed

        covered = set()

        # 1. authoritative hook-reported ids
        live_map = (session_hook.read_live_map(self.session_map_path)
                    if self.session_map_path else {})
        for a in running:
            rec = live_map.get(a.id)
            if not rec or not self._live_record_current(a, rec):
                continue
            covered.add(a.id)  # the child spoke for itself; trust it, not mtime
            new = rec.get("session_id")
            if (new and new != a.spec.session_id
                    and session_sync.is_session_id(new)):
                changed.append((a.id, a.spec.session_id, new))
                a.spec.session_id = new
                # a DIFFERENT conversation is on screen now (/clear, /resume):
                # the scrollback behind it, and every milestone in it, belong
                # to the old one
                a.note_conversation_replaced()

        # 2. filesystem fallback for agents the hook hasn't reported. Pass ALL
        # running agents (not just the uncovered ones) so resolve_live_ids sees
        # the TRUE folder composition and still refuses to guess in a
        # multi-agent folder: dropping a hook-covered agent from this list would
        # make its folder-mate look solo and get mtime-mis-pinned onto the
        # transcript the covered agent just switched to. We simply don't APPLY a
        # mtime update to an agent the hook already spoke for authoritatively.
        infos = [
            session_sync.AgentInfo(key=a.id, cwd=a.spec.cwd,
                                   pinned_id=a.spec.session_id,
                                   started_at=a._session_started)
            for a in running
        ]
        # An agent the launch queue has not started yet, or one waiting for
        # its CLI's update check, resumes its pin in
        # that folder within seconds, so it is a folder-mate already. Without
        # it a running agent looks alone and can be mtime-pinned onto the
        # queued agent's conversation. started_at 0 keeps it from ever being
        # given an update itself.
        infos += [
            session_sync.AgentInfo(key=a.id, cwd=a.spec.cwd,
                                   pinned_id=a.spec.session_id, started_at=0.0)
            for a in self.all_agents()
            if a.spec.provider == "claude"
            and (a.start_queued() or a.awaiting_cli())
            and not a.is_running() and a.spec.session_id
        ]
        updates = session_sync.resolve_live_ids(infos)
        by_id = {a.id: a for a in running}
        for aid, new in updates.items():
            if aid in covered:
                continue  # hook is authoritative for this agent; never override
            a = by_id.get(aid)
            if a and new and new != a.spec.session_id:
                changed.append((aid, a.spec.session_id, new))
                a.spec.session_id = new
                a.note_conversation_replaced()

        if changed:
            self.dirty.emit()
        return changed

    def _sync_grok_sessions(self) -> list:
        """Repin each running Grok card to the session its own grok process
        is on, as grok's active_sessions.json lists it by process id: a
        /new or /load inside the TUI moves it, and a card saved before Grok
        was pinned gets its id here. Matched by the child's own pid, so a
        folder-mate can never hand a card its conversation. Skipped while a
        Restart's new child has not started, since the outgoing grok still
        lists the old id; never onto another Grok card's pin, in any folder
        (grok ids are unique across folders, and a --cwd can make two cards
        folder-mates whatever their cwd says)."""
        changed = []
        grok = [a for a in self.all_agents() if a.spec.provider == "grok"]
        for a in grok:
            if not a.is_running():
                continue
            if a._session_started > a._run_started_at:
                continue
            try:
                pid = a.worker.pid() or 0
            except Exception:
                pid = 0
            acc = (accounts.find_account("grok", a.spec.account)
                   if a.spec.account else None)
            live = transcripts.grok_live_session(
                pid, acc.home if acc is not None else "")
            if (not live or live == a.spec.session_id
                    or any(o is not a and o.spec.session_id == live
                           for o in grok)):
                continue
            old = a.spec.session_id
            changed.append((a.id, old, live))
            a.spec.session_id = live
            if old:
                # another conversation is on screen now: the old one's
                # milestones, scrollback, title and context go with it
                # (the poll ignores a blank reading, so a new chat with
                # no title yet would keep showing the old one's)
                a.note_conversation_replaced()
                a.set_ai_title("")
                a.set_token_usage(0, 0)
        return changed

    @staticmethod
    def _live_record_current(agent: TerminalAgent, rec: dict) -> bool:
        """Does this SessionStart record describe the agent's CURRENT child?
        The map keeps an agent's last record until its new child writes one,
        so after a restart, a fresh start or a move into a lane the old
        record (old id, maybe the old folder) is still there. Pinning it back
        would put the old conversation onto the new run, and after a move
        into a lane `--resume` would continue the main-folder conversation
        inside the lane. A record written before this run started, or in
        another folder, is ignored; the mtime fallback below covers the gap."""
        ts = rec.get("ts")
        started = getattr(agent, "_session_started", 0.0) or 0.0
        if isinstance(ts, (int, float)) and 0 < ts < started:
            return False
        cwd = rec.get("cwd")
        if (isinstance(cwd, str) and cwd and agent.spec.cwd
                and not lanes.same_path(cwd, agent.spec.cwd)):
            return False
        return True

    def _apply_coordination(self, ws: Workspace, agent: TerminalAgent,
                            folder_ok: bool = True) -> None:
        """Give AI agents access to the shared workspace board (peer
        awareness) via --add-dir; Claude additionally gets the board etiquette
        appended to its system prompt (agy has no system-prompt flag — Gemini
        agents rely on the project's context files to mention the board; a
        laned one gets its lane rules as an added folder's AGENTS.md). A
        laned Grok agent gets its lane rules through grok's --rules. A
        laned agent of any kind gets its reviewers file (_apply_reviewers).
        The Planner gets coordination.planner_text in place of all of that,
        laned or not (_instructions)."""
        self._apply_consult(agent)
        rl = self._apply_reviewers(ws, agent, folder_ok)
        plans_here = ws.planner_uid == agent.spec.uid
        if agent.spec.provider == "openai":
            # a laned Codex agent gets its lane instructions with the Opus
            # review step (coordination.codex_lane_text); one without a lane
            # gets nothing, as before
            agent.spec.system_prompt = ""
            agent.spec.extra_dirs = []
            if (agent.spec.lane or plans_here) and ws.board is not None:
                # the text only names the roster's path, so a board folder
                # that can't be created now must not cost the lane its rules
                # (and one the restore found away is not probed again)
                if folder_ok:
                    ws.board.ensure()
                agent.spec.system_prompt = self._instructions(
                    ws, agent, lane=agent.spec.lane, aware=True,
                    provider="openai", reviewer_list=rl)
                if plans_here:
                    # its sandbox writes only in its own folder otherwise
                    agent.spec.extra_dirs = [ws.board.dir]
            return
        if agent.spec.provider == "muse":
            self._apply_muse_rules(ws, agent, rl, folder_ok)
            return
        if (agent.spec.provider not in ("claude", "gemini", "grok")
                or ws.board is None):
            return
        # project folder missing or read-only: ensure() never creates it, or
        # a renamed or unmounted folder would come back empty and pass for it
        # `folder_ok` False: the restore already found the folder missing,
        # and asking again per agent costs a timeout each on a dead share
        if not folder_ok or not ws.board.ensure():
            self._coordination_pending.add(agent.id)    # retried at start
            if agent.spec.provider == "grok":
                # like a Claude lane's below: the rules only name the
                # roster's path, so the lane keeps them while the board waits
                agent.spec.system_prompt = self._instructions(
                    ws, agent, lane=agent.spec.lane, aware=True,
                    provider="grok", reviewer_list=rl)
            if (agent.spec.provider == "claude"
                    and (agent.spec.lane or plans_here)):
                # the lane's rules (review, "Task done") only name the
                # roster's path: a lane whose workspace folder is away must
                # not start without them. The board itself waits.
                agent.spec.system_prompt = self._instructions(
                    ws, agent, lane=agent.spec.lane, aware=True,
                    reviewer_list=rl)
            return
        self._coordination_pending.discard(agent.id)
        agent.spec.extra_dirs = [ws.board.dir]
        if agent.spec.provider == "gemini":
            # a laned Gemini agent's lane rules (coordination.gemini_lane_text)
            # reach agy as the AGENTS.md of a folder of its own, added with
            # --add-dir; one without a lane has its stale file removed
            text = self._instructions(
                ws, agent, lane=agent.spec.lane, aware=True,
                provider="gemini", reviewer_list=rl)
            rules = coordination.write_gemini_rules(
                ws.board.dir, agent.spec.uid, text)
            if rules:
                agent.spec.extra_dirs.append(rules)
            elif text:
                # tried again at its next start (_coordinate_before_start)
                self._coordination_pending.add(agent.id)
                self._audit(f"GEMINI-RULES-FAIL agent={agent.spec.name!r}: "
                            f"its lane rules could not be written")
        if agent.spec.provider == "grok":
            # a laned Grok agent's lane rules (coordination.grok_lane_text)
            # go in grok's --rules; one without a lane gets none, as before.
            # No board folder: grok takes no --add-dir (effective_args), and
            # the rules name the roster by its path
            agent.spec.extra_dirs = []
            agent.spec.system_prompt = self._instructions(
                ws, agent, lane=agent.spec.lane, aware=True,
                provider="grok", reviewer_list=rl)
        if agent.spec.provider == "claude":
            # every Claude agent gets the peer-etiquette prompt: read the board
            # before starting work, and log_activity as it goes. A laned
            # agent skims the roster instead: the lane machinery runs for
            # every lane (MainWindow._sync_lane_service), so its hooks tell
            # it about real overlaps
            agent.spec.system_prompt = self._instructions(
                ws, agent, lane=agent.spec.lane, aware=bool(agent.spec.lane),
                reviewer_list=rl)

    def _instructions(self, ws: Workspace, agent: TerminalAgent,
                      **about) -> str:
        """The launch instructions of `agent`: the Planner's, or those of an
        ordinary agent, lane or integrator."""
        if ws.planner_uid and ws.planner_uid == agent.spec.uid:
            return coordination.planner_text(
                ws.name, agent.spec.name, ws.board.path,
                about.get("lane"), about.get("provider", "claude"))
        return coordination.system_prompt_text(
            ws.name, agent.spec.name, ws.board.path,
            integrator=bool(ws.integrator_uid
                            and ws.integrator_uid == agent.spec.uid),
            tests_on=self._tests_told(ws, agent), **about)

    def _apply_muse_rules(self, ws: Workspace, agent: TerminalAgent, rl,
                          folder_ok: bool) -> None:
        """A laned Muse agent's lane rules (coordination.muse_lane_text) go
        in the AGENTS.md at its lane's root, the one place muse reads
        per-project rules, and the card launches trusted so muse loads it
        (process_worker: spec.system_prompt set means --trust-workspace).
        One without a lane gets neither, as before. A file that could not
        be written (the lane folder away, or the repo's own AGENTS.md in
        the way) is retried at the next start, and the agent is told."""
        agent.spec.system_prompt = ""
        if not agent.spec.lane or ws.board is None:
            self._coordination_pending.discard(agent.id)
            return
        if folder_ok:
            ws.board.ensure()   # the text only names the roster's path
        text = self._instructions(
            ws, agent, lane=agent.spec.lane, aware=True, provider="muse",
            reviewer_list=rl)
        root = agent.spec.lane.get("root", "")
        if not os.path.isdir(root):
            # a new lane is still being created (the card is added first,
            # set_agent_lane comes back here once it exists), or a restore
            # found it away and repair will bring it back: the start
            # checks again, and nothing is wrong yet to tell anyone
            self._coordination_pending.add(agent.id)
            return
        # never into a folder that is not this lane's worktree: a restore
        # can find another checkout at a kept lane path, held for repair
        if not lanes.is_worktree_of(root, agent.spec.lane.get("repo", "")):
            why = "the lane folder is missing or is not this lane"
        else:
            why = coordination.write_muse_rules(root, text)
        if why:
            self._coordination_pending.add(agent.id)
            if why != self._muse_rules_failed.get(agent.id):
                self._muse_rules_failed[agent.id] = why
                self._audit(f"MUSE-RULES-FAIL agent={agent.spec.name!r}: "
                            f"{why}")
                agent.notice(f"[AI Hive could not give this Muse agent its "
                             f"lane rules: {why}. It works in its lane "
                             f"without them, so its \"Task done\" will not "
                             f"verify.]")
            return
        self._muse_rules_failed.pop(agent.id, None)
        self._coordination_pending.discard(agent.id)
        agent.spec.system_prompt = text

    def _coordinate_before_start(self, ws_id: str,
                                 agent: TerminalAgent) -> None:
        """An agent is starting: give it the board `_apply_coordination`
        skipped while the workspace folder was away (ws.board.ensure() fails
        on a missing project folder). Its own folder may never have been.
        A laned Muse agent is checked on every start: it launches trusted,
        and its lane's AGENTS.md may since have been replaced (a merge of a
        base that tracks one), so the file is checked again first."""
        ws = self.workspace(ws_id)
        if (agent.spec.provider == "muse" and agent.spec.lane
                and agent.id not in self._coordination_pending
                and ws is not None and agent in ws.agents):
            self._apply_muse_rules(ws, agent, self._apply_reviewers(
                ws, agent), True)
            return
        if agent.id not in self._coordination_pending:
            return
        if ws is None or agent not in ws.agents:
            return
        missed = self._board_missed.get(ws_id)
        if (missed is not None and time.monotonic() - missed
                < terminal_agent.FOLDER_RECHECK_S):
            return
        self._apply_coordination(ws, agent)
        # a Muse agent whose lane rules failed stays pending too, but that
        # says nothing about the folder: it must not throttle the others
        if (agent.id in self._coordination_pending
                and agent.id not in self._muse_rules_failed):
            self._board_missed[ws_id] = time.monotonic()
        else:
            self._board_missed.pop(ws_id, None)

    def _recompute(self, ws_id: str, folder_ok: bool = True) -> None:
        ws = self.workspace(ws_id)
        if ws is None:
            return
        self.workspaceStatsChanged.emit(ws_id, self.workspace_stats(ws_id))
        # refresh the shared board roster only when the board is in use.
        # Best-effort by definition: NO board problem (encoding, locks,
        # permissions) may ever propagate — _recompute runs during session
        # load, and an exception here once killed the app at startup.
        # `folder_ok` False: the restore already found the project folder
        # missing, and each look at an offline share can block for seconds
        # before the window is up; the next recompute writes the roster.
        board = ws.board
        if board is not None and folder_ok and (
                os.path.isfile(board.path)
                or any(a.spec.provider in ("claude", "gemini", "grok")
                       for a in ws.agents)):
            try:
                board.update_roster([a.roster_row() for a in ws.agents])
            except Exception:
                pass

    # -------------------------------------------------------- persistence ---

    def _agent_dict(self, a) -> dict:
        # auto-created agents (task-spawned workers) keep their "resume on next
        # open" intent even if the process momentarily died — otherwise a
        # crashed/failed auto-agent silently goes dormant and never comes back.
        # User-created agents persist their live running state as before. One
        # the launch queue has not started yet was running, and still is, and
        # so is one whose start waits for its CLI's update check. So
        # is one asleep: "asleep" below keeps it asleep at the next launch
        # (MainWindow._keeps_asleep_at_launch). So is one the restore
        # held (its folder missing, its lane being repaired) and that has not
        # started since: a save while a drive is away must not turn its
        # autostart off for good.
        return {**a.spec.to_dict(),
                "running": (a.is_running() or a.start_queued()
                            or a.awaiting_cli() or a.is_asleep()
                            or (a.autostart_on_restore and a.restore_held())
                            or (a.auto_created and a.autostart_on_restore)),
                # both additive and read with a default, like "lanes": a
                # file without them only means no agent sleeps at the next
                # launch. The end of a burst in a new minute marks dirty
                # (_wire_agent), and the minute rounding keeps a working
                # agent from rewriting the file on every heartbeat.
                "last_active": a.last_active_at() // 60 * 60,
                # a restore hold wakes the card to show why it is held, but
                # an agent that was asleep stays asleep for the next launch
                "asleep": a.sleep_kept(),
                "task": a.current_task,
                "assignment": a.assignment.value,
                # messages the user deferred (app/scheduled_send). Only the
                # PENDING ones; a restore turns any that came due while we were
                # closed into MISSED rather than firing them late.
                "scheduled": a.scheduled_dicts(),
                # ...and those waiting for other lanes (app/event_wait).
                # Additive like "lanes": an older build drops them.
                "event_waits": a.event_wait_dicts(),
                "auto_created": a.auto_created}

    @perf_section("save_agents")
    def _agent_dict_safe(self, a) -> dict | None:
        """Serialize one agent, but NEVER let a single malformed agent abort the
        whole session save: one un-serializable agent must not take every other
        workspace's agents down with it (that is how a folder's agents once
        vanished from disk with nothing in the log). Fall back to a minimal
        entry that still preserves identity + resume so the agent survives; if
        even that fails, drop just this one and keep going.

        The degrade is AUDITED, with the exception on the line, because it was
        found happening in production and could not be diagnosed: two live
        agents were being written as fallback records on EVERY save, silently,
        and the cause is not recoverable from the file. Two different failures
        in `AgentSpec.to_dict` (a `kind` that is a plain str, so `.value`
        raises; a `user_args` of None, so `list()` raises) produce byte-
        identical output, and `AgentKind` is a str-mixin enum so even the
        serialized `kind` cannot tell them apart. One line here turns that
        into a name and an exception type.

        The fallback also carries every field it can read WITHOUT calling
        anything that might throw again (plain attribute reads with defaults).
        The loss is otherwise real: model, effort, permission mode, role and
        the current task all silently reset to defaults on the next restore.
        (`pty` is included for the same reason but is belt-and-braces for AI
        agents: they are in `PTY_ONLY_KINDS`, so `build_spec` re-forces it
        even when the record has no such field.)
        """
        try:
            return self._agent_dict(a)
        except Exception as exc:
            self._audit(f"SAVE-DEGRADE agent={getattr(a.spec, 'name', '?')!r} "
                        f"{type(exc).__name__}: {exc}")
            try:
                spec = a.spec
                return {"kind": getattr(spec, "kind", ""),
                        "name": getattr(spec, "name", "Agent"),
                        "custom_name": getattr(spec, "custom_name", False),
                        "cwd": getattr(spec, "cwd", ""),
                        "provider": getattr(spec, "provider", ""),
                        "session_id": getattr(spec, "session_id", ""),
                        "uid": getattr(spec, "uid", ""),
                        # everything below is why the degrade is survivable:
                        # pty in particular decides whether the agent comes
                        # back as a terminal at all
                        "pty": bool(getattr(spec, "pty", False)),
                        "model": getattr(spec, "model", ""),
                        "effort": getattr(spec, "effort", ""),
                        "permission_mode": getattr(spec, "permission_mode", ""),
                        "launch_permission_mode": getattr(
                            spec, "launch_permission_mode", ""),
                        "role": getattr(spec, "role", ""),
                        "font_px": getattr(spec, "font_px", 0),
                        # a laned agent that lost this would come back in its
                        # lane folder with no record of it: never cleaned up,
                        # never repaired, and treated as a workspace agent
                        "lane": self._lane_safe(spec),
                        # an agent that lost this would quietly move back
                        # onto the main login, whose limit it was moved off
                        "account": str(getattr(spec, "account", "") or ""),
                        # ...and one that lost this would never move back
                        "switch_back": self._switch_back_safe(spec),
                        "task": getattr(a, "current_task", ""),
                        "scheduled": self._scheduled_safe(a),
                        "event_waits": self._event_waits_safe(a),
                        # running at the next launch, unless it was asleep
                        "asleep": a.sleep_kept(),
                        "running": True}
            except Exception as exc2:
                self._audit(f"SAVE-DROP agent (even the minimal record failed) "
                            f"{type(exc2).__name__}: {exc2}")
                return None

    @staticmethod
    def _switch_back_safe(spec) -> dict:
        try:
            from . import account_fallback
            return account_fallback.clean_record(
                getattr(spec, "switch_back", None))
        except Exception:
            return {}

    @staticmethod
    def _lane_safe(spec) -> dict:
        """The lane record for the DEGRADED record, read without anything
        that could throw a second time."""
        try:
            return lanes.clean_lane(getattr(spec, "lane", None))
        except Exception:
            return {}

    @staticmethod
    def _scheduled_safe(a) -> list:
        """The deferred-message queue for the DEGRADED record. Everything in
        the fallback is a read that must not throw a second time (the whole
        point of that path), and this one calls a method, so it is guarded."""
        try:
            return a.scheduled_dicts()
        except Exception:
            return []

    @staticmethod
    def _event_waits_safe(a) -> list:
        """The messages waiting for lanes, guarded like `_scheduled_safe`."""
        try:
            return a.event_wait_dicts()
        except Exception:
            return []

    def _restore_integrator(self, ws: Workspace, wd: dict) -> None:
        """The integrator from a v6+ record. An integrator whose card did
        not come back loses the role. A v6 file's queue is not read.

        Up to 0.82.5 the integrator's card could hold a list of its own,
        which won over the workspace's: it becomes the workspace's
        "integrator" list, so the same reviewers keep running."""
        uid = wd.get("integrator")
        if isinstance(uid, str) and uid and any(
                a.spec.uid == uid and a.spec.lane for a in ws.agents):
            ws.integrator_uid = uid
            for agent in ws.agents:
                if agent.spec.uid == uid:
                    if agent.spec.reviewers:
                        self._store_reviewers(ws, "integrator",
                                              agent.spec.reviewers)
                        agent.spec.reviewers = []
                    self._apply_coordination(ws, agent)

    def _restore_planner(self, ws: Workspace, wd: dict) -> None:
        """The Planner, unless its card did not come back or can't be it."""
        uid = wd.get("planner")
        agent = next((a for a in ws.agents if a.spec.uid == uid), None)
        if (isinstance(uid, str) and uid and agent is not None
                and not self.can_plan(agent)):
            ws.planner_uid = uid
            # its instructions may be a newer AI Hive's than the ones its
            # conversation began with
            agent.spec.fresh_prompt = agent.spec.session_id
            self._apply_coordination(ws, agent)
        notes = wd.get("role_notes")
        present = {a.spec.uid for a in ws.agents}
        ws.role_notes = {
            u: {"text": n["text"], "session": n["session"]}
            for u, n in (notes.items() if isinstance(notes, dict) else ())
            if u in present and isinstance(n, dict)
            and isinstance(n.get("text"), str)
            and isinstance(n.get("session"), str)}

    def _restore_auto_ship(self, ws: Workspace, wd: dict) -> None:
        """Auto-ship as saved, kept only with its integrator, its pick only
        with the agents that came back."""
        cfg = auto_ship.clean(wd.get("auto_ship"))
        if (cfg.get("stages") or {}).get("status") == "broken":
            self._audit(f"STAGES-UNREADABLE ws={ws.id}: Auto-ship is off, "
                        f"the record stays")
        if not ws.integrator_uid:
            cfg = auto_ship.disarmed(cfg)
        present = {a.spec.uid for a in ws.agents}
        cfg["uids"] = [u for u in cfg["uids"] if u in present]
        ws.auto_ship = auto_ship.clean(cfg)

    def _audit(self, message: str) -> None:
        """Best-effort line into session.log; forensics must never break the
        save they observe (the same rule `MainWindow._limit_audit` follows).
        A line from before the window wired `audit` (the session restore runs
        first) waits in a short backlog for `flush_audit`."""
        try:
            if self.audit is not None:
                self.audit(message)
            elif len(self._audit_backlog) < AUDIT_BACKLOG_CAP:
                self._audit_backlog.append(message)
        except Exception:
            pass

    def flush_audit(self) -> None:
        """Write the lines `_audit` kept while no `audit` was wired."""
        backlog, self._audit_backlog = self._audit_backlog, []
        for message in backlog:
            self._audit(message)

    def _render_dump(self, agent, payload: dict) -> str:
        """Save one render dump for `agent` (app/render_dump.py). The path,
        or "" with no folder set or on any failure."""
        if not self.render_dump_dir:
            return ""
        from . import render_dump
        return render_dump.save(self.render_dump_dir, agent.spec.name, payload)

    def to_session_dict(self) -> dict:
        return {
            "version": SESSION_VERSION,
            "active": self._active_id,
            "sidebar": self.sidebar_layout(),   # order + categories (v4)
            "workspaces": [
                {
                    "id": w.id,
                    "name": w.name,
                    "project_path": w.project_path,
                    "layout": w.layout,
                    "terminals": [d for d in (self._agent_dict_safe(a)
                                              for a in w.agents)
                                  if d is not None],
                    "integrator": w.integrator_uid,
                    # additive and read with a default, so no version bump.
                    # An older build drops it on its next save, which only
                    # resets the toggle to OFF; lanes themselves are kept.
                    "lanes": w.lanes,
                    # additive like "lanes": an older build drops it, which
                    # only keeps the tests on this PC. "github_tests" is
                    # what one that knows no test PC reads
                    "tests_on": w.tests_on,
                    "github_tests": w.tests_on == "github",
                    "test_commands": dict(w.test_commands),
                    # additive like "lanes": an older build drops it, which
                    # only puts the default reviewers back
                    "reviewers": {role: [dict(r) for r in rs]
                                  for role, rs in w.reviewers.items()},
                    # additive like "lanes": an older build drops it, which
                    # only turns auto-ship off
                    "auto_ship": auto_ship.clean(w.auto_ship),
                    # additive like "lanes": an older build drops it, which
                    # forgets the plan and its run, never an agent or a lane
                    "plan": w.plan,
                    # additive like "lanes": an older build drops them. The
                    # Planner is an ordinary agent there, the collaborators
                    # and the drafts' records are forgotten, and every plan
                    # file stays where it is
                    "planner": w.planner_uid,
                    "role_notes": {u: dict(n)
                                   for u, n in w.role_notes.items()},
                    "collaborators": [dict(r) for r in w.collaborators],
                    "drafts": [d.to_dict() for d in w.drafts],
                }
                for w in self._workspaces
            ],
        }

    def _load_tests(self, wd: dict) -> dict:
        """A saved workspace's `tests_on` and `test_commands`. A session from
        before the test PC has only "github_tests". Anything unreadable means
        this PC, said in the audit."""
        commands = remote_tests.clean_commands(wd.get("test_commands"))
        place = wd.get("tests_on")
        if "tests_on" not in wd:
            place = "github" if wd.get("github_tests") is True else ""
        elif place not in TEST_PLACES or (place == "pc" and not commands):
            self._audit(f"LOAD-SKIP workspace {wd.get('name')!r}: where it "
                        f"tests is unreadable, so on this PC")
            place = ""
        return {"tests_on": place, "test_commands": commands}

    def load_session_dict(self, data: dict) -> None:
        """Rebuild workspaces/agents from a session dict. Agents are created
        idle (lazy restore) — the caller decides what to auto-start."""
        if not data or not isinstance(data, dict):
            return
        # one-time upgrade of pre-v2 shell agents (saved as line-mode when
        # that was the default) to interactive terminals. Pinned to version < 3
        # (its original threshold) so later SESSION_VERSION bumps never
        # re-trigger it and flip a user's deliberately line-mode shell to pty.
        migrate_shells = data.get("version", 1) < 3 and HAS_CONPTY
        # the window restores this switch too, but only after the agents are
        # built: applying it then would ask each folder again, which costs a
        # timeout per agent on a dead share
        ui = data.get("ui")
        self._github_tests_everywhere = (isinstance(ui, dict)
                                         and ui.get("github_tests") is True)
        self._test_pc = remote_tests.clean_pc(
            ui.get("test_pc") if isinstance(ui, dict) else None)
        if isinstance(ui, dict) and ui.get("test_pc") and not self._test_pc:
            self._audit("LOAD-SKIP the saved test PC is unusable: tests run "
                        "on this PC")
        # lanes arrived in v5: an older file has none, whatever it holds
        with_lanes = data.get("version", 1) >= LANES_SESSION_VERSION
        # ...and the integrator in v6
        with_integrator = data.get("version", 1) >= INTEGRATOR_SESSION_VERSION
        # A PATH search can touch hundreds of files. Share it only within
        # this restore so later installs and PATH changes are still picked up.
        resolve = functools.cache(providers.resolve_program)
        for wd in data.get("workspaces", []):
            # a configured folder is kept even when it is missing right now
            # (a drive that mounts late, a folder renamed or moved): swapping
            # it for ~ was saved on the next save and redirected the
            # workspace for good. Only a path never set gets the default.
            path = wd.get("project_path", "")
            if not isinstance(path, str) or not path:
                path = os.path.expanduser("~")
            # ONE look per workspace: on an offline network share each look
            # can take seconds, and the window is not up yet. Agents in the
            # workspace folder and their board setup reuse it.
            here = os.path.isdir(path)

            def present(folder, path=path, here=here):
                return (here if lanes.same_path(folder, path)
                        else os.path.isdir(folder))
            ws = Workspace(id=wd.get("id") or uuid.uuid4().hex,
                           name=wd.get("name", "Workspace"),
                           project_path=path,
                           layout=wd.get("layout", DEFAULT_LAYOUT),
                           board=coordination.WorkspaceBoard(path),
                           lanes=wd.get("lanes") is True,
                           **self._load_tests(wd),
                           # as it is, readable or not: plan_store says
                           # what is wrong and never drops it
                           plan=wd.get("plan") or {},
                           collaborators=collaborators.clean(
                               wd.get("collaborators")),
                           drafts=consult.load(wd.get("drafts"),
                                               self._audit))
            saved = wd.get("reviewers")
            if isinstance(saved, dict):
                for role in reviewers.ROLES:
                    got = reviewers.clean(saved.get(role))
                    if got and not reviewers.is_default(got):
                        ws.reviewers[role] = got
            self._workspaces.append(ws)
            self.workspaceAdded.emit(ws)
            for td in wd.get("terminals", [])[:MAX_AGENTS_PER_WORKSPACE]:
                if migrate_shells and td.get("kind") in _MIGRATE_KINDS:
                    td = {**td, "pty": True}
                try:
                    spec = AgentSpec.from_dict(td, resolve=resolve)
                except Exception:
                    continue
                if not with_lanes:
                    spec.lane = {}
                if not spec.cwd:
                    # a laned agent's default is its lane, never the
                    # workspace checkout
                    spec.cwd = spec.lane.get("root") or ws.project_path
                # No folder is ever swapped for another one. A laned agent's
                # conversation and work belong to its lane: a missing lane,
                # or a folder at the lane path that is not a checkout of the
                # lane's repository, is repaired at the same path before it
                # starts (repair refuses a foreign one). Any other missing
                # folder holds the start until it is back. The check reads
                # files only (no git on the GUI thread).
                hold = ""
                if spec.lane and not present(spec.cwd):
                    hold = "lane-missing"
                elif spec.lane and not lanes.lane_folder_matches(spec.lane):
                    hold = "lane-foreign"
                elif not spec.lane and not present(spec.cwd):
                    hold = "folder"
                agent = TerminalAgent(spec, parent=self)
                if hold == "folder":
                    agent.hold_for_missing_folder()
                elif hold:
                    agent.hold_at_restore(
                        "[restoring this agent's lane folder...]"
                        if hold == "lane-missing"
                        else "[checking this agent's lane folder...]")
                    self._lane_repairs.append((ws.id, agent.id))
                if hold:
                    self._audit(f"RESTORE-HOLD {hold} agent={spec.name!r} "
                                f"cwd={spec.cwd}")
                agent.current_task = td.get("task", "")
                agent.restore_scheduled(td.get("scheduled") or [])
                agent.restore_event_waits(td.get("event_waits"))
                agent.auto_created = bool(td.get("auto_created", False))
                # nothing moves an assignment off WORKING or COMPLETED any
                # more (the hand-off that did is gone), so a saved one would
                # sit on the card for good: every agent restores IDLE
                agent.assignment = AssignmentState.IDLE
                agent.autostart_on_restore = bool(td.get("running", False))
                if (agent.autostart_on_restore
                        and spec.kind == AgentKind.TERMINAL_ADMIN):
                    # a UAC prompt on every launch, even from a hidden
                    # workspace: it waits for the user's key (terminals.py)
                    agent.autostart_on_restore = False
                    agent.notice("Terminal (Admin) stays stopped when AI "
                                 "Hive starts, so Windows doesn't ask for "
                                 "administrator rights unprompted. Press a "
                                 "key here to start it.")
                if hold == "folder":
                    # a line-mode card has no banner, and the autostart's
                    # start, inside the recheck interval, adds no line: the
                    # reason goes on the card now
                    agent.notice(agent.start_hold())
                agent.restore_last_active(td.get("last_active"))
                agent.restored_asleep = td.get("asleep") is True
                # Codex owns its transcript and thread id. Restore the saved
                # thread for both running agents (which autostart) and stopped
                # cards (which resume when the user wakes them). Older builds
                # failed to pin the id because they expected Codex's metadata
                # under payload.meta; recover those running cards by cwd and
                # latest rollout, excluding ids already claimed by siblings.
                if spec.provider == "openai":
                    if not spec.session_id and agent.autostart_on_restore:
                        excluded = {a.spec.session_id for a in ws.agents
                                    if a.spec.provider == "openai"
                                    and a.spec.session_id}
                        sid, _ = transcripts.latest_codex_session(
                            spec.cwd, 0.0, excluded)
                        if sid:
                            spec.session_id = sid
                    if spec.session_id:
                        spec.resume = True
                ws.agents.append(agent)
                self._wire_agent(ws, agent)
                self._apply_coordination(ws, agent, folder_ok=here)
                self.terminalAdded.emit(ws.id, agent)
            if with_integrator:
                self._restore_integrator(ws, wd)
            self._restore_planner(ws, wd)
            self._restore_auto_ship(ws, wd)
            self.terminalCountChanged.emit(ws.id, len(ws.agents))
            self._recompute(ws.id, folder_ok=here)
        # restore the sidebar layout (order + categories); absent on <v4 -> all
        # workspaces stay uncategorized in load order (normalize appends them)
        sidebar = data.get("sidebar")
        if isinstance(sidebar, list):
            self.apply_sidebar_layout(sidebar, emit=False)
        active = data.get("active", "")
        if self.workspace(active) is not None:
            self.set_active(active)
        elif self._workspaces:
            self.set_active(self._workspaces[0].id)
