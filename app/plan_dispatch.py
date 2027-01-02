"""Hive Plans, the dispatcher: the only part that touches agents, lanes and the
integrator (plan_contracts.Dispatcher). One per workspace, made with the main
window whose paths it goes through.

    capabilities(plan)              what this PC, its logins and the repo allow
    facts(state)                    what the run's own lanes and agents show
    hold(action, state)             why an action has to wait, before it starts
    perform(action, state, report)  do it, then say what happened
    evidence(state)                 after a restart: what did happen?

WHO MAY ACT. Nothing here decides anything: every action comes from the plan
the user approved and started, through widgets/plan_runtime.py. No bridge op
reaches this module and no agent's words do. What is typed is
plans.assignment() and the ship request MainWindow writes, nothing else.

ONE AGENT PER ACTION. The new agent's uid is derived from the action's id
(`agent_uid`). So the same action finds the agent it opened, before and after
a restart, and can never open a second one.

A PLAN'S AGENT NEVER WORKS IN THE MAIN FOLDER. The New Agent path starts an
agent there when its lane can't be made. Here the agent is taken away again,
unstarted, and the action FAILED.

NO REVIEWER IS SWAPPED. app/reviewers.py turns one it doesn't know into its
default, so the plan's list is held against `reviewers.clean` before an agent
opens and against `effective_reviewers` before it gets its work and before it
ships. And a "Task done" counts only once each of them finished a review of
those very files: a list changed for a while and set back leaves no other
trace (`_unseen_by`).

HOLDS. `hold` has two kinds. One passes by itself (an agent still starting, a
turn that runs). The other needs the user (their draft in the box, a question,
a conversation that changed), and `facts` reports it as a blocker too, or the
run would wait without a word. A blocker is over once the same look no longer
finds it. Nothing here ever clears what the user typed.

SHIPPING is MainWindow's own picked-lanes request (`_ship_state`,
`_send_ship`), given exactly the stage's lanes. Any other lane, finished or
not, is left out by it, and a lane whose flag is not the commit the engine
settled on holds the ship.

LANDED is read from Git (lanes.work_facts), through the lane queue, whether
or not the agent is still there. While a stage ships the base is fetched every
FETCH_S, since the merge may be made on GitHub.

Qt-free to import. What needs Qt is imported where it is used, on the GUI
thread.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import uuid
from dataclasses import replace
from typing import NamedTuple

from . import (account_fallback, accounts, auto_ship, lanes, plan_preflight,
               plans, providers, review_limits, reviewers, transcripts)
from . import plan_contracts as pc
from .plan_contracts import (
    ActionEvidence, ActionResult, AgentRef, Blocker, BlockerFact,
    Capabilities, Check, IntegratorCapability, LaneFact, ModelCapability,
    ProviderCapability, PullFact, PullRequest, Review, WorkFact)

# a delivery whose lane could not be updated, or a landing that could not be
# read, is tried again after this
RETRY_S = 15.0
# how often the target is fetched while a stage ships
FETCH_S = 20.0
# an agent this quiet without a finished task has stopped, not paused: a CLI
# goes silent for minutes while a tool or a sub-agent runs
IDLE_S = 600.0
# how long the answer about GitHub access is reused. It asks the network
ACCESS_S = 600.0

_NS = uuid.UUID("7f0c2e0a-6f0b-5d0e-9a55-3f1f5e6c9b11")
_NO_WINDOW = 0x08000000
_MERGE_PR = re.compile(r"Merge pull request #(\d+)\b")
# EventWaits._hold's answers that only the user can end
_NEEDS_USER = ("Finish your draft", "Answer its question", "Start the agent",
               "Usage limit", "An earlier message's text")


class Hold(NamedTuple):
    text: str = ""              # "" = nothing holds it
    user: bool = False          # it takes the user to end it


FREE = Hold()


def agent_uid(action_id: str) -> str:
    """The uid of the agent an OPEN_AGENT opens."""
    return uuid.uuid5(_NS, action_id).hex


def _squeeze(text: str) -> str:
    """Text as compared with a transcript: a CLI may rewrap it."""
    return "".join(text.split())


class HiveDispatcher:

    def __init__(self, win, ws_id: str):
        self.win = win
        self.ws_id = ws_id
        self._sent: dict = {}       # (kind of fact, task) -> the last one
        self._reading: set = set()  # (what, task) reads under way
        self._landed: dict = {}     # task -> its last landing read
        self._work: dict = {}       # task -> the lane state its WorkFact is of
        self._first: dict = {}      # uid -> the conversation it opened with
        self._refused: dict = {}    # action id -> (monotonic, why)
        self._since: dict = {}      # uid -> since when its box is held
        self._ship: dict | None = None      # the ship request going in
        self._fetched = -1e9
        self._access: tuple = (-1e9, "", Check())

    # ----------------------------------------------------------- lookups ---

    def _ws(self):
        return self.win.manager.workspace(self.ws_id)

    def _repo(self) -> str:
        ws = self._ws()
        return lanes.find_repo_root(ws.project_path) if ws else ""

    def _agent(self, uid: str):
        ws = self._ws()
        return next((a for a in (ws.agents if ws else ())
                     if a.spec.uid == uid), None)

    def _task_agent(self, t):
        return self._agent(t.agent.uid) if t is not None and t.agent else None

    def _lane(self, state, ref: AgentRef) -> dict:
        """A lane by what the run keeps of it, for when its card is gone."""
        return {"root": ref.root, "branch": ref.branch, "repo": self._repo(),
                "base": state.plan.target}

    @staticmethod
    def _ref(agent, session: bool = False) -> AgentRef:
        lane = agent.spec.lane or {}
        return AgentRef(agent.spec.uid, agent.spec.name, lane.get("root", ""),
                        lane.get("branch", ""),
                        (agent.spec.session_id or "") if session else "")

    @staticmethod
    def _wanted(state, task) -> list:
        return state.plan.reviewer_list(task.reviewers)

    def _reviewers_now(self, agent) -> list:
        return self.win.manager.effective_reviewers(self._ws(), agent)

    @staticmethod
    def _same_reviewers(a: list, b: list) -> bool:
        return ({reviewers.reviewer_key(r) for r in a}
                == {reviewers.reviewer_key(r) for r in b})

    # ------------------------------------------------------------- holds ---

    def hold(self, action, state) -> str:
        """Why `action` can't be done right now, "" when it can. Asked before
        it is claimed, so a wait costs no save."""
        return self._hold(action, state).text

    def _hold(self, action, state) -> Hold:
        if self.win._closing:
            return Hold("AI Hive is closing")
        until, why = self._refused.get(action.id, (0.0, ""))
        if time.monotonic() < until:
            return Hold(why, True)
        return {pc.OPEN_AGENT: self._open_hold, pc.SEND_TASK: self._send_hold,
                pc.SHIP_STAGE: self._ship_hold}[action.kind](action, state)

    def _refuse(self, action, why: str) -> None:
        self._refused[action.id] = (time.monotonic() + RETRY_S, why)

    def _open_hold(self, action, state) -> Hold:
        from .workspace_manager import MAX_AGENTS_PER_WORKSPACE as most
        ws = self._ws()
        if (ws is not None and len(ws.agents) >= most
                and self._agent(agent_uid(action.id)) is None):
            return Hold(f"{action.task} waits for room: this workspace is at "
                        f"its limit of {most} agents. Close a finished one.",
                        True)
        return FREE

    def _box_hold(self, agent) -> Hold:
        """The scheduled messages' own holds (EventWaits._hold)."""
        name = agent.spec.name
        if agent.spec.uid in self.win._lane_pending:
            return Hold(f"{name}'s lane is being set up")
        if agent.is_asleep():
            self._since.pop(agent.spec.uid, None)
            return FREE         # `perform` wakes it, and it is asked again
        why = self.win.event_waits._hold(agent, None)
        if not why:
            self._since.pop(agent.spec.uid, None)
            return FREE
        # a box that stays unreadable, or a start that hangs, passes by
        # itself only for so long
        since = self._since.setdefault(agent.spec.uid, time.monotonic())
        return Hold(f"{name}: {why}", why.startswith(_NEEDS_USER)
                    or time.monotonic() - since >= IDLE_S)

    def _send_hold(self, action, state) -> Hold:
        agent = self._task_agent(state.task(action.task))
        if agent is None:
            return Hold(f"The agent of {action.task} was closed", True)
        if self._other_conversation(agent):
            return Hold(f"{agent.spec.name} is in another conversation than "
                        f"the one opened for {action.task}. Retry the task to "
                        "give it a new agent.", True)
        return self._box_hold(agent)

    def _other_conversation(self, agent) -> bool:
        """It left the conversation it was opened with. One nobody wrote in
        may be replaced: its id is minted again at a second start."""
        from .widgets.event_waits import _never_written
        uid, sid = agent.spec.uid, agent.spec.session_id or ""
        first = self._first.setdefault(uid, sid)
        if first == sid:
            return False
        if first and not (sid and _never_written(agent, first)):
            return True
        self._first[uid] = sid
        return False

    def _ship_hold(self, action, state) -> Hold:
        win, ws = self.win, self._ws()
        lead = win.manager.integrator(self.ws_id)
        if lead is None:
            return Hold("The workspace has no integrator any more. Make an "
                        "agent the integrator in its lane chip's menu.", True)
        click_only = win.manager.click_only(lead)
        if click_only:
            return Hold(f"{lead.spec.name} can't ship a plan. {click_only}",
                        True)
        if auto_ship.owns(ws.auto_ship):
            return Hold("This workspace's Auto-ship was turned on and would "
                        "ship beside the plan. Turn it off.", True)
        plan = state.plan
        if not self._same_reviewers(
                self._reviewers_now(lead),
                plan.reviewer_list(plan.integrator.reviewers)):
            return Hold(f"The reviewers of {lead.spec.name} are not the "
                        "plan's any more. Set them back, or change the plan.",
                        True)
        for task_id, _commit in self._to_ship(action, state):
            agent = self._task_agent(state.task(task_id))
            if agent is None:
                return Hold(f"The agent of {task_id} was closed", True)
        box = self._box_hold(lead)
        if box.text:
            return box
        _done, _only, why = self._ship_lanes(action, state, lead)
        return Hold(why) if why else FREE

    @staticmethod
    def _to_ship(action, state) -> list:
        """The work the target does not have yet: after a retry some may be
        merged already."""
        return [(t, c) for t, c in action.work
                if state.task(t).status != pc.T_MERGED]

    def _ship_lanes(self, action, state, lead) -> tuple:
        """(MainWindow's finished lanes, their uids, why not): exactly the
        lanes and commits this ship names."""
        want, only = {}, set()
        for task_id, commit in self._to_ship(action, state):
            ref = state.task(task_id).agent
            only.add(ref.uid)
            agent = self._agent(ref.uid)
            root = (agent.spec.lane or {}).get("root", "") if agent else ""
            want[auto_ship.lane_key(root or ref.root)] = commit
        only = frozenset(only)
        done, why = self.win._ship_state(self._ws(), lead, only=only)
        got = {auto_ship.lane_key(a.spec.lane["root"]): v.done
               for a, v in done}
        if not why and got != want:
            why = "The finished lanes changed. Checking them again."
        return done, only, why

    # ----------------------------------------------------------- actions ---

    def perform(self, action, state, report) -> None:
        def say(outcome, detail="", agent=None):
            report(ActionResult(action.id, outcome, detail, agent))
        hold = self._hold(action, state)
        if hold.text:
            say(pc.HELD, hold.text)
            return
        {pc.OPEN_AGENT: self._open, pc.SEND_TASK: self._send,
         pc.SHIP_STAGE: self._ship_stage}[action.kind](
             action, state, say, getattr(report, "wanted", lambda: True))

    def _open(self, action, state, say, _wanted) -> None:
        """A new agent in a new lane off the target, its reviewers set before
        it starts. The steps are New Agent's Own lane."""
        from .process_worker import AI_KINDS, build_spec
        win, ws, plan = self.win, self._ws(), state.plan
        task = plan.task(action.task)
        profile = plan.profile(state.task(action.task).profile)
        uid = agent_uid(action.id)
        old = self._agent(uid)
        if old is not None:
            if uid in win._lane_pending:
                say(pc.HELD, f"{old.spec.name}'s lane is being set up")
            elif old.spec.lane:
                say(pc.DONE, agent=self._ref(old))
            else:
                say(pc.FAILED, f"{old.spec.name} has no lane.")
            return
        repo = self._repo()
        base = lanes.default_base(repo) if repo else ""
        want = self._wanted(state, task)
        kind = next((k for k, key in AI_KINDS.items()
                     if key == profile.provider), None)
        why = ""
        if ws is None or not repo:
            why = "The workspace is not in a Git repository."
        elif base != plan.target:
            why = (f"New lanes here start from {base or 'no branch'}, not "
                   f"from {plan.target}.")
        elif kind is None or not providers.detected(profile.provider):
            why = f"The CLI of the profile {profile.name} is not installed."
        elif not want or reviewers.clean(want) != want:
            why = "AI Hive can't set the reviewers the plan names."
        elif profile.provider == "muse" and self._muse_blocked(repo):
            why = "A Muse agent can't have a lane in this repository."
        if why:
            say(pc.FAILED, why)
            return
        # the default mode of new agents is the user's own pick for this CLI.
        # Nothing here asks for more than they gave
        default = win._agent_default
        mode = (default.get("permission_mode", "")
                if default.get("kind") == kind.value else "")
        spec = build_spec(kind, win.manager.next_agent_name(ws.id),
                          cwd=ws.project_path, model=profile.model,
                          effort=profile.effort, permission_mode=mode)
        spec.uid = uid
        spec.reviewers = [dict(r) for r in want]
        registry = accounts.load()
        if (profile.provider in accounts.SWITCHABLE
                and len(registry.accounts(profile.provider)) > 1):
            spec.account = registry.active(profile.provider)
        try:
            lane_plan = lanes.plan_lane(repo, ws.project_path, spec.name, uid)
        except lanes.LaneError as exc:
            say(pc.FAILED, f"No lane could be made: {exc}.")
            return
        spec.lane, spec.cwd = lane_plan.lane_dict(), lane_plan.cwd
        agent = win.manager.add_terminal(ws.id, spec, autostart=False)
        if agent is None:
            say(pc.HELD, "The workspace is at its agent limit.")
            return
        note = "[creating this agent's lane (git worktree)...]"
        agent.hold_start(note, coming=True)
        agent.notice(note)
        win._lane_pending.add(uid)
        lane, started = lane_plan.lane_dict(), time.monotonic()
        # what landed on the target since the last fetch belongs in the lane.
        # Offline it is as new as the last fetch, like every new lane
        win.lane_ops.submit(
            repo, lanes.fetch_base, repo, plan.target, label="fetch",
            exclusive=False, callback=lambda _ok, _err: win.lane_ops.submit(
                repo, lanes.create_lane, lane, lane_plan.cwd, label="create",
                callback=lambda res, err: self._opened(
                    agent.id, spec, lane, lane_plan.cwd, started, want, res,
                    err, say)))

    def _opened(self, agent_id, spec, lane, cwd, started, want, result,
                error, say) -> None:
        win, uid = self.win, spec.uid
        if error is not None:
            win._lane_pending.discard(uid)
            win._store_audit(
                f"LANE-FAIL {getattr(error, 'code', 'error')} plan "
                f"agent={spec.name!r} root={lane['root']} "
                f"branch={lane['branch']}: {error}")
            agent = win.manager.agent(self.ws_id, agent_id)
            if agent is not None:
                agent.spec.lane = {}        # nothing of ours to retire
                win.manager.remove_terminal(self.ws_id, agent_id)
            say(pc.FAILED, f"Its lane could not be made: {error}.")
            return
        win._on_lane_created(self.ws_id, agent_id, uid, spec.name, lane, cwd,
                             started, result, None)
        agent = win.manager.agent(self.ws_id, agent_id)
        if agent is None:
            say(pc.FAILED, f"{spec.name} was closed while its lane was made.")
        elif not self._same_reviewers(self._reviewers_now(agent), want):
            say(pc.FAILED, f"{spec.name} did not get the plan's reviewers.")
        else:
            win._store_audit(f"PLAN-OPEN agent={spec.name!r} "
                             f"branch={result['branch']}")
            say(pc.DONE, agent=self._ref(agent))

    def _send(self, action, state, say, wanted) -> None:
        """The assignment: reviewers first, then the merged work of the
        stages before, then the text."""
        win, manager = self.win, self.win.manager
        t = state.task(action.task)
        agent = self._task_agent(t)
        if agent.is_asleep():
            win._wake_agent(agent)
            say(pc.HELD, f"Waking {agent.spec.name}")
            return
        want = self._wanted(state, state.plan.task(action.task))
        if not self._same_reviewers(self._reviewers_now(agent), want):
            # the workspace's list was changed since, which drops an agent's
            # own. What the user approved for this task is the plan's
            manager.set_agent_reviewers(self.ws_id, agent.id, want)
            if not self._same_reviewers(self._reviewers_now(agent), want):
                why = (f"{agent.spec.name} can't get the reviewers the plan "
                       "names")
                self._refuse(action, why)
                say(pc.HELD, why)
                return
        lane = dict(agent.spec.lane or {})
        if not lane:
            say(pc.FAILED, f"{agent.spec.name} has no lane any more.")
            return
        work = [(m.commit, m.landed_in) for m in state.tasks
                if m.status == pc.T_MERGED and m.commit]
        text = plans.assignment(state.plan, action.task)
        win.lane_ops.submit(
            lane["repo"], lanes.bring_in, lane, work,
            bool(manager.lane_mates(agent)), label="plan-update",
            callback=lambda _moved, err: self._type(
                action, state, agent.spec.uid, lane, text, err, say, wanted))

    def _type(self, action, state, uid, lane, text, error, say, wanted
              ) -> None:
        agent = self._agent(uid)
        why = ""
        if error is not None:
            why = f"Its lane could not be updated: {error}"
            self._refuse(action, why)
        elif not wanted():
            why = "The plan was paused before it went out"
        elif agent is not None and not lanes.same_lane(agent.spec.lane, lane):
            why = "Its lane changed"
        else:
            # the queue took a moment, and anything may have changed
            why = self._send_hold(action, state).text
        if why:
            say(pc.HELD, why)
            return
        typed = agent.typed_tasks()

        def entered(ok):
            if ok:
                self.win._store_audit(f"PLAN-SEND agent={agent.spec.name!r} "
                                      f"task={action.task}")
                say(pc.DONE, agent=self._ref(agent, session=True))
            else:
                say(pc.UNSURE, "It was typed in, but its Enter could not go "
                    "in.")
        if not agent.nudge(text, entered):
            if agent.typed_tasks() == typed:
                say(pc.HELD, "It could not take the text yet")
            else:
                say(pc.UNSURE, "It could not be typed in completely.")

    def _ship_stage(self, action, state, say, _wanted) -> None:
        win = self.win
        lead = win.manager.integrator(self.ws_id)
        if win._fresh_to_ship(self._ws(), lead):
            say(pc.HELD, f"{lead.spec.name} starts a new conversation")
            return
        if lead.is_asleep():
            win._wake_agent(lead)
            say(pc.HELD, f"Waking {lead.spec.name}")
            return
        done, only, why = self._ship_lanes(action, state, lead)
        if why:
            say(pc.HELD, why)
            return
        self._ship = {"agent": lead, "typed": lead.typed_tasks(),
                      "submitted": lead.last_submit_at(), "say": say}
        win._store_audit(f"PLAN-SHIP agent={lead.spec.name!r} "
                         f"stage={action.stage}")
        win._send_ship(lead, done, only,
                       plans.ship_note(state.plan, action.stage))
        self._follow_ship()

    def _follow_ship(self) -> None:
        """MainWindow types the ship request and says nothing back, so what
        became of it is read off the agent."""
        s = self._ship
        if s is None:
            return
        got = ship_outcome(self.win, s)
        if got is not None:
            self._ship = None
            s["say"](*got)

    # ------------------------------------------------------------- facts ---

    def facts(self, state) -> tuple:
        """What is new since the last call. Only for this run's own agents:
        no other lane is ever looked at. An ActionResult is among them when a
        CLI's conversation got its id after the assignment went in."""
        if self.win._closing:
            return ()
        self._follow_ship()
        if (state.status not in (pc.RUNNING, pc.PAUSED) or state.recovering
                or state.current() is None or self._ws() is None):
            return ()
        stage = state.current()
        mine = [state.task(t.id) for t in
                state.plan.stages[stage.number - 1].tasks]
        out: list = []
        for t in mine:
            if t.agent is None:
                continue
            agent = self._task_agent(t)
            out += self._session_fact(state, t, agent)
            if t.commit and t.status != pc.T_MERGED:
                self._read_landing(state, t, agent)
            out += self._work_fact(state, t, agent)
            out += self._lane_fact(state, t, agent)
            landing = self._landed.get(t.id)
            if landing and landing["commit"] == t.commit and landing["pull"]:
                out += self._new("pull", stage.number, PullFact(
                    stage.number, landing["pull"]))
        if stage.status == pc.S_SHIPPING:
            self._fetch(state.plan.target)
        now = [*(b for t in mine for b in self._task_blocker(state, t)),
               *self._stage_blocker(state, stage)]
        return (*out, *self._blocker_facts(state, now))

    def _new(self, kind: str, subject, fact) -> list:
        if self._sent.get((kind, subject)) == fact:
            return []
        self._sent[kind, subject] = fact
        return [fact]

    def _session_fact(self, state, t, agent) -> list:
        """Codex and Muse name a conversation with its first message."""
        if agent is None or t.agent.session or not agent.spec.session_id:
            return []
        record = state.record(pc.action_id(state.run_id, pc.SEND_TASK, t.id,
                                           t.attempt))
        if record is None or record.state != pc.DONE:
            return []
        return [ActionResult(record.action.id, pc.DONE,
                             agent=self._ref(agent, session=True))]

    def _lane_fact(self, state, t, agent) -> list:
        landing = self._landed.get(t.id) or {}
        landed = (landing if t.commit and landing.get("commit") == t.commit
                  and landing.get("landed_in") else None)
        view = agent.lane_view if agent is not None else None
        if landed:
            return self._new("lane", t.id, LaneFact(
                t.id, landed["at"], head=view.head if view else "",
                landed=t.commit, landed_in=landed["landed_in"]))
        if view is None:
            return []
        if not view.exists or view.error:
            return self._new("lane", t.id, LaneFact(t.id, view.read_at,
                                                    ok=False))
        if t.commit and not view.done and self._landing_due(t, view):
            return []       # the flag may be gone because the target has it
        issues = self._issues(state, t, view)
        if issues is None:
            return []       # its reviews are being read
        mates = self.win.manager.lane_mates(agent)
        working = any(self.win._lane_agent_working(a)
                      for a in (agent, *mates))
        return self._new("lane", t.id, LaneFact(
            t.id, view.read_at, True, view.head, view.done,
            issues, bool(view.dirty), working,
            working and self._reviewing(t.id, agent, view)))

    def _issues(self, state, t, view) -> tuple | None:
        """Why the lane's flag does not count, None while that is read."""
        out = tuple(lanes.DONE_ISSUES.get(k, k) for k in view.done_issues)
        if out or not view.done or t.status in (pc.T_SHIPPING, pc.T_MERGED):
            return out
        got = self._work.get(t.id) or {}
        if got.get("key") != self._work_key(t, view):
            return None
        missing = self._unseen_by(state, t, got["reviews"])
        return (f"these files were not reviewed by {', '.join(missing)}",) \
            if missing else ()

    def _unseen_by(self, state, t, reviews) -> list:
        """The task's reviewers without a finished review of the finished
        files (Review.clean)."""
        seen = {r.reviewer for r in reviews if r.clean}
        want = map(reviewers.label, self._wanted(state,
                                                 state.plan.task(t.id)))
        return [name for name in want if name not in seen]

    def _reviewing(self, task_id: str, agent, view) -> bool:
        """aihive-review runs below the agent. Looked at once per lane read:
        it asks Windows about every process of the agent."""
        at, was = self._sent.get(("reviewing", task_id), (0.0, False))
        if at != view.read_at:
            from .process_worker import process_command_line
            script = os.path.abspath(reviewers.__file__)
            names = {script.lower(), reviewers._short_path(script).lower()}
            was = any(
                "--base" in line and any(n in line for n in names)
                for line in (process_command_line(p).lower()
                             for p in agent.worker.job_process_ids()))
            self._sent["reviewing", task_id] = (view.read_at, was)
        return was

    # -------------------------------------------------- reads of the repo ---

    def _landing_key(self, t, view) -> tuple:
        """What a landing read depends on: the commit, and where the target
        is. With no lane read to say that, it is asked again every RETRY_S."""
        return t.commit, (view.base_head if view is not None and view.exists
                          and view.base_head
                          else int(time.monotonic() // RETRY_S))

    def _landing_due(self, t, view) -> bool:
        return (self._landed.get(t.id) or {}).get("key") \
            != self._landing_key(t, view)

    def _read_landing(self, state, t, agent) -> None:
        view = agent.lane_view if agent is not None else None
        key = self._landing_key(t, view)
        last = self._landed.get(t.id) or {}
        if (("landing", t.id) in self._reading or last.get("key") == key
                or (last.get("commit") == t.commit and last.get("landed_in"))
                or time.monotonic() < last.get("retry", 0.0)):
            return
        self._reading.add(("landing", t.id))
        lane, at = self._lane(state, t.agent), time.time()

        def done(got, error):
            self._reading.discard(("landing", t.id))
            if error is not None:
                self.win._store_audit(f"PLAN-READ-FAIL task={t.id}: {error}")
                self._landed[t.id] = {"commit": "", "retry":
                                      time.monotonic() + RETRY_S}
                return
            landed_in, pull = got
            self._landed[t.id] = {"commit": t.commit, "key": key, "at": at,
                                  "landed_in": landed_in, "pull": pull}
        self.win.lane_ops.submit(lane["repo"], read_landing, lane, t.commit,
                                 label="plan-landed", callback=done)

    def _fetch(self, target: str) -> None:
        repo, now = self._repo(), time.monotonic()
        if repo and now - self._fetched >= FETCH_S:
            self._fetched = now
            self.win.lane_ops.submit(
                repo, lanes.fetch_base, repo, target, label="fetch",
                exclusive=False,
                callback=lambda _ok, _err: self.win.lane_service.poke())

    def _work_fact(self, state, t, agent) -> list:
        """The finished reviews, read again when the lane's head moves, and
        with each lane read while a finished task lacks a reviewer: that one
        may still come, and leaves the head where it is."""
        view = agent.lane_view if agent is not None else None
        if (view is None or not view.exists or not view.head
                or t.status in (pc.T_SHIPPING, pc.T_MERGED)):
            return []           # what it does after that is other work
        got = self._work.get(t.id) or {}
        key = self._work_key(t, view)
        flag = key[-1]
        late = (got.get("key") == key and view.done
                and got["at"] != view.read_at
                and self._unseen_by(state, t, got["reviews"]))
        if ((got.get("key") != key or late)
                and ("work", t.id) not in self._reading
                and time.monotonic() >= got.get("retry", 0.0)):
            self._reading.add(("work", t.id))
            at = view.read_at

            def done(reviews, error):
                self._reading.discard(("work", t.id))
                self._work[t.id] = (
                    {"retry": time.monotonic() + RETRY_S} if error else
                    {"key": key, "reviews": reviews, "at": at})
            lane = dict(agent.spec.lane)
            self.win.lane_ops.submit(lane["repo"], read_reviews, lane,
                                     flag, label="plan-reviews",
                                     callback=done)
        if got.get("key") != key or not got["reviews"]:
            return []
        return self._new("work", t.id, WorkFact(t.id, got["reviews"]))

    @staticmethod
    def _work_key(t, view) -> tuple:
        # merged by hand, the lane shows no flag any more
        return t.attempt, view.head, view.done or t.commit

    # ---------------------------------------------------------- blockers ---

    def _blocker_facts(self, state, now: list) -> list:
        """What appeared and what is over, against what the run has. A failed
        or unsure action is not one of these: evidence or the user ends it."""
        have = {(b.kind, b.task): b for b in state.blockers
                if b.kind != pc.B_ACTION}
        new = {(b.kind, b.task): b for b in now}
        out = [BlockerFact(b) for k, b in new.items()
               if k not in have or have[k].message != b.message]
        return out + [BlockerFact(b, cleared=True) for k, b in have.items()
                      if k not in new]

    def _pending(self, state, kind: str, subject, attempt: int):
        record = state.record(pc.action_id(state.run_id, kind, subject,
                                           attempt))
        return record.action if record is not None \
            and record.state == pc.PLANNED else None

    def _task_blocker(self, state, t) -> list:
        """The one thing that keeps a task at work, or its finished work, from
        going on without the user."""
        if t.status not in (*pc.T_ACTIVE, pc.T_DONE):
            return []

        def block(kind, message):
            return [Blocker(kind, message, t.id)]
        waiting = self._pending(state, pc.OPEN_AGENT, t.id, t.attempt)
        if waiting is not None:
            hold = self._hold(waiting, state)
            return block(pc.B_AGENT, hold.text) if hold.user else []
        if t.agent is None:
            return []
        agent = self._task_agent(t)
        if agent is None:
            return block(pc.B_AGENT, f"{t.agent.name or 'Its agent'} was "
                         f"closed. Retry {t.id} to give it a new agent.")
        name = agent.spec.name
        if not lanes.same_path((agent.spec.lane or {}).get("root", ""),
                               t.agent.root):
            return block(pc.B_AGENT, f"{name} no longer works in the lane of "
                         f"{t.id}. Retry the task to give it a new agent.")
        stuck = self._stuck(agent, stopped=t.status != pc.T_DONE)
        if stuck:
            return block(*stuck)
        waiting = self._pending(state, pc.SEND_TASK, t.id, t.attempt)
        if waiting is not None:
            hold = self._hold(waiting, state)
            return block(pc.B_AGENT, hold.text) if hold.user else []
        sent = state.record(pc.action_id(state.run_id, pc.SEND_TASK, t.id,
                                         t.attempt))
        if sent is None or sent.state != pc.DONE:
            return []
        if not self._same_reviewers(
                self._reviewers_now(agent),
                self._wanted(state, state.plan.task(t.id))):
            return block(pc.B_REVIEW, f"The reviewers of {name} are not the "
                         "plan's any more. Set them back on its lane chip.")
        view = agent.lane_view
        if (t.status == pc.T_DONE or t.commit or not self._idle(agent, sent.at)
                or view is None):
            return []
        issues = self._issues(state, t, view) if view.done else ()
        if view.done:
            return block(pc.B_REVIEW, f"{name} says {t.id} is done, but that "
                         f"is not verified: {'; '.join(issues)}. Ask it to "
                         "finish.") if issues else []
        return block(pc.B_AGENT, f"{name} stopped before {t.id} was done. "
                     "Read its last reply, then tell it how to go on.")

    def _stuck(self, agent, stopped: bool = True) -> tuple:
        return stuck(self.win, agent, stopped)

    @staticmethod
    def _idle(agent, since: float) -> bool:
        return idle(agent, since)

    def _stage_blocker(self, state, stage) -> list:
        def block(kind, message):
            return [Blocker(kind, message)]
        waiting = self._pending(state, pc.SHIP_STAGE, stage.number,
                                stage.attempt)
        if waiting is not None:
            hold = self._hold(waiting, state)
            return block(pc.B_SHIP, hold.text) if hold.user else []
        ship = state.record(pc.action_id(state.run_id, pc.SHIP_STAGE,
                                         stage.number, stage.attempt))
        if (stage.status != pc.S_SHIPPING or ship is None
                or ship.state != pc.DONE):
            return []
        lead = self.win.manager.integrator(self.ws_id)
        if lead is None:
            return block(pc.B_SHIP, "The workspace has no integrator any "
                         f"more, and stage {stage.number} is not merged. Make "
                         "an agent the integrator, then retry the ship.")
        stuck = self._stuck(lead)
        if stuck:
            return block(*stuck)
        if self._idle(lead, ship.at):
            return block(pc.B_SHIP, f"{lead.spec.name} stopped before stage "
                         f"{stage.number} was merged. Read its last reply, "
                         "then tell it how to go on or retry the ship.")
        return []

    # ---------------------------------------------------------- evidence ---

    def evidence(self, state) -> tuple:
        """What became of each STARTED or UNSURE action, for after a restart,
        when no action of this process is under way."""
        look = {pc.OPEN_AGENT: self._open_evidence,
                pc.SEND_TASK: self._send_evidence,
                pc.SHIP_STAGE: self._ship_evidence}
        return tuple(look[r.action.kind](state, r.action)
                     for r in state.actions
                     if r.state in (pc.STARTED, pc.UNSURE))

    def _open_evidence(self, state, a) -> ActionEvidence:
        agent = self._agent(agent_uid(a.id))
        if agent is None:
            return ActionEvidence(a.id, False, "git",
                                  "There is no such agent.")
        lane = agent.spec.lane
        if lane and lanes.lane_folder_matches(lane):
            return ActionEvidence(a.id, True, "git", agent=self._ref(agent))
        return ActionEvidence(a.id, None, "git",
                              f"The lane of {agent.spec.name} is not there.")

    def _send_evidence(self, state, a) -> ActionEvidence:
        agent = self._task_agent(state.task(a.task))
        said = None if agent is None else _was_said(
            agent, plans.assignment(state.plan, a.task))
        if said:
            return ActionEvidence(a.id, True, "session",
                                  agent=self._ref(agent, session=True))
        return ActionEvidence(a.id, said, "session")

    def _ship_evidence(self, state, a) -> ActionEvidence:
        lead = self.win.manager.integrator(self.ws_id)
        work = self._to_ship(a, state)
        marks = [f"{state.task(t).agent.branch} at {c[:12]}" for t, c in work]
        if lead is None:
            return ActionEvidence(a.id, None, "session")
        ws = self._ws()
        asked = {s for _k, s in ws.auto_ship["sent"]}
        said = [_was_said(lead, m) for m in marks]
        if work and (all(said) or all(c in asked for _t, c in work)):
            return ActionEvidence(a.id, True, "session")
        sure = (all(s is False for s in said)
                and not any(c in asked for _t, c in work))
        return ActionEvidence(a.id, False if sure else None, "session")

    # ------------------------------------------------------ capabilities ---

    def capabilities(self, plan) -> Capabilities:
        """What can be seen of this PC for `plan`, right now. Reads files, Git
        and, for the integrator, GitHub through the user's own gh. What only
        the runtime knows, the approved revision and other runs, it adds."""
        ws, repo, win = self._ws(), self._repo(), self.win
        repository = self._repository(repo)
        target = self._target(repo, plan.target)
        used = {plan.profile(plan.integrator.agent).provider}
        for owner in (plan.integrator, *plan.tasks):
            used |= {plan.profile(n).provider
                     for n in (owner.agent, *owner.reviewers)}
        return Capabilities(
            providers=tuple(self._provider(k, repo) for k in sorted(used)),
            repository=repository, target=target,
            integrator=self._integrator(plan, repo) if ws else None,
            assets=tuple((p, self._asset(repo, plan.target, p))
                         for p in plan_preflight.required_assets(plan)),
            test_environment=self._tests(repo),
            stays_awake=Check(bool(win._keep_awake and win._keep_awake_held),
                              "" if win._keep_awake and win._keep_awake_held
                              else "This PC may go to sleep during the run. "
                              "Turn on Keep the PC awake in Options."),
            no_auto_ship=self._no_auto_ship(ws),
            agents_open=len(win.manager.all_agents()))

    @staticmethod
    def _no_auto_ship(ws) -> Check:
        if ws is None or not auto_ship.owns(ws.auto_ship):
            return Check(ws is not None)
        return Check(False, "" if auto_ship.is_on(ws.auto_ship) else
                     "Auto-ship ships this workspace's lanes in stages. Let "
                     "it finish, or end the stages under Auto-ship on the "
                     "integrator's lane chip.")

    @staticmethod
    def _repository(repo: str) -> Check:
        if not repo:
            return Check(False)
        return Check(lanes.git(["remote", "get-url", "origin"], repo).ok)

    @staticmethod
    def _target(repo: str, target: str) -> Check:
        if not repo:
            return Check()
        base = lanes.default_base(repo)
        if base != target:
            return Check(False, f"New lanes here start from {base or '?'}, so "
                         f"the plan can't target {target}. Change target, or "
                         "the default branch of origin.")
        return Check(lanes.ref_exists(repo, f"refs/remotes/origin/{target}"))

    @staticmethod
    def _asset(repo: str, target: str, path: str) -> Check:
        if not repo:
            return Check()
        r = lanes.git(["cat-file", "-e", f"origin/{target}:{path}"], repo)
        # 128 is git's own no. Anything else (a timeout) is no answer
        return Check(True if r.ok else False if r.rc in (1, 128) else None)

    @staticmethod
    def _tests(repo: str) -> Check:
        """Whether what the project says it needs is installed. What a task
        verifies by is the agent's to run, and work whose tests can't run
        stays unflagged."""
        if not repo:
            return Check()
        path = os.path.join(repo, "package.json")
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8-sig") as f:
                    data = json.load(f)
            except (OSError, ValueError):
                return Check(None, "package.json can't be read, so AI Hive "
                             "can't tell whether the project's tests run.")
            if (isinstance(data, dict)
                    and (data.get("dependencies")
                         or data.get("devDependencies"))
                    and not os.path.isdir(os.path.join(repo,
                                                       "node_modules"))):
                return Check(False, "The project's packages are not "
                             "installed. Run npm install in the main folder: "
                             "every lane uses that copy.")
        if any(os.path.isfile(os.path.join(repo, n))
               for n in ("requirements.txt", "pyproject.toml")) and not (
                   any(os.path.isdir(os.path.join(repo, n))
                       for n in (".venv", "venv"))
                   or shutil.which("python") or shutil.which("py")):
            return Check(False, "Python is not installed, and the project "
                         "has no .venv.")
        return Check(True)

    @staticmethod
    def _muse_blocked(repo: str) -> bool:
        from .lane_kinds import _muse_lane_blocked
        return _muse_lane_blocked(repo)

    def _provider(self, key: str, repo: str) -> ProviderCapability:
        who = accounts.active_account(key)
        installed = providers.detected(key)
        if not installed:
            return ProviderCapability(key, installed=Check(False))
        home = accounts.home_of(who)
        reading = self.win._pill_reading_of(key, who.id)
        used = [lim.percent for lim in getattr(reading, "limits", ()) or ()]
        return ProviderCapability(
            key, Check(True), self._signed_in(who), self._models(who),
            self._unattended(key, home, repo), self._trusted(who, repo),
            self._reviews(key), 100.0 - max(used) if used else None)

    @staticmethod
    def _signed_in(who) -> Check:
        if who.provider == "gemini":
            return Check(accounts.status(who).signed_in)
        known = accounts.login_known(who)
        if known is None:
            from .pty_worker import agent_environment
            known = accounts.cli_signed_in(
                who, providers.resolve_program(who.provider),
                agent_environment())
        return Check(known)

    @staticmethod
    def _models(who) -> tuple | None:
        key, home = who.provider, accounts.home_of(who)
        if key == "openai":
            listed = providers.codex_listed_models(home)
            if listed is None:
                return None
            names = ["", *(v for _label, v in listed)]
        else:
            rows = list(account_fallback.model_choices(key, who))
            if key == "claude":     # a plan may name a full id, as reviews do
                st = accounts.status(who)
                rows += providers.claude_model_choices(
                    st.plan if st.signed_in else "",
                    accounts.claude_extra_usage(who),
                    models=reviewers.model_choices("claude"))
            names = ["", *(v for _label, v, ok in rows
                           if ok == providers.MODEL_OK)]
        return tuple(ModelCapability(m, tuple(
            providers.provider_efforts(key, m, home)))
            for m in dict.fromkeys(names))

    def _unattended(self, key: str, home: str, repo: str) -> Check:
        """Would a new agent of this CLI run without asking? Read from the
        user's own settings, never changed."""
        if key == "claude":
            default = self.win._agent_default
            mode = (default.get("permission_mode", "")
                    if default.get("kind") == "claude" else "")
            ws = self._ws()
            mode = mode or providers.user_default_permission_mode(
                ws.project_path if ws else repo)
            return self._claude_mode(mode, "New Claude agents")
        if key == "openai":
            config = _toml(os.path.join(home, "config.toml"))
            if config is None:
                return Check(None, "Codex's config.toml can't be read, so AI "
                             "Hive can't tell whether it asks for approval.")
            # its sandbox keeps .git read-only, so each commit needs an
            # approval that does not come from the user
            if (config.get("sandbox_mode") == "danger-full-access"
                    if config.get("approval_policy") == "never" else
                    config.get("approvals_reviewer") not in (None, "user")):
                return Check(True)
            return Check(False, "Codex can't commit while you are away: it "
                         "asks for your approval, or its settings forbid it. "
                         "Set approvals_reviewer in its config.toml, or "
                         "change the profile.")
        if key == "grok":
            return Check(transcripts.grok_user_defaults()[2]
                         == transcripts.GROK_AUTO_APPROVE)
        if key == "gemini":
            s = providers.gemini_user_default_settings()
            return Check(bool(s.get("skipPermissionChecks")
                              or s.get("toolExecutionPolicy")
                              == "always-proceed"))
        return self._cant_tell(key, "runs without permission prompts")

    @staticmethod
    def _cant_tell(key: str, what: str) -> Check:
        p = providers.get(key)
        return Check(None, f"AI Hive can't tell whether {p.display} {what}, "
                     "so a plan can't give it tasks yet. Pick a Claude or "
                     "Codex profile.")

    @staticmethod
    def _claude_mode(mode: str, who: str) -> Check:
        if mode in ("auto", "bypassPermissions", "dontAsk"):
            return Check(True)
        return Check(False, f"{who} would stop for permission prompts while "
                     f"you are away (mode: "
                     f"{providers.permission_mode_display(mode)}). Pick a "
                     "mode that doesn't ask, auto for example.")

    def _trusted(self, who, repo: str) -> Check:
        """A lane is a worktree, and Claude and Codex keep its trust under the
        repository's main folder."""
        key, home = who.provider, accounts.home_of(who)
        if not repo:
            return Check()
        if key == "claude":
            path = accounts._claude_state_path(home, who.is_main)
            try:
                with open(path, encoding="utf-8-sig") as f:
                    rows = json.load(f).get("projects")
            except (OSError, ValueError, AttributeError):
                return Check()
            return Check(_covers(
                [p for p, r in (rows or {}).items() if isinstance(r, dict)
                 and r.get("hasTrustDialogAccepted") is True], repo))
        if key == "openai":
            config = _toml(os.path.join(home, "config.toml"))
            if config is None:
                return Check()
            rows = config.get("projects")
            return Check(_covers(
                [p for p, r in (rows if isinstance(rows, dict)
                                else {}).items() if isinstance(r, dict)
                 and r.get("trust_level") == "trusted"], repo))
        if key == "muse":       # its lanes launch with --trust-workspace
            if self._muse_blocked(repo) or not lanes.same_path(
                    repo, self._ws().project_path):
                return Check(False, "A Muse agent can't have a lane in this "
                             "repository. Change the profile.")
            return Check(True)
        return self._cant_tell(key, "trusts a new lane's folder")

    def _reviews(self, key: str) -> Check:
        if key not in reviewers.REVIEWER_PROVIDERS:
            return Check(False)
        who = self.win._reviewer_login(key)
        if accounts.login_known(who) is False:
            return Check(False, f"{reviewers.PROVIDER_LABELS[key]} is not "
                         "signed in, so it can't review.")
        home = accounts.home_of(who)
        if (key == "openai" and os.name == "nt"
                and reviewers._elevated_sandbox(home)
                and not os.path.isfile(os.path.join(
                    home, reviewers.CODEX_SANDBOX_MARKER))):
            return Check(False, "Codex's sandbox is not set up on the login "
                         "its reviews run on. Start Codex once on that login "
                         "and approve the setup.")
        return Check(True)

    def _integrator(self, plan, repo: str) -> IntegratorCapability | None:
        got = self.integrator_now()
        return got and replace(got, can_ship=self._can_ship(
            plan, self.win.manager.integrator(self.ws_id), repo))

    def integrator_now(self) -> IntegratorCapability | None:
        """The integrator and its settings, without asking whether it can
        ship (which asks GitHub)."""
        lead = self.win.manager.integrator(self.ws_id)
        if lead is None:
            return None
        spec = lead.spec
        # /model and /effort move the running agent and leave its launch
        # settings alone
        label, effort = lead.live_model()
        if spec.provider == "claude":
            m = re.match(r"([A-Za-z]+) (\d+(?:\.\d+)?)\b", label)
            model = (f"claude-{m[1].lower()}-{m[2].replace('.', '-')}" if m
                     else spec.model or providers.user_default_model())
            effort = (effort or spec.effort
                      or providers.user_default_effort(model))
        else:
            model, effort = spec.model, effort or spec.effort
            if spec.provider == "openai":
                model = self._codex_model(spec, label)
        return IntegratorCapability(
            spec.uid, spec.name, spec.provider, model, effort,
            tuple(self._reviewers_now(lead)))

    @staticmethod
    def _codex_model(spec, label: str) -> str:
        """The id of the model a Codex card shows as `label`."""
        shown = transcripts.codex_model_display
        if not label or shown(spec.model) == label:
            return spec.model
        rows = providers.codex_available_models(_home_of(spec))
        return next((v for _name, v in rows if shown(v) == label), label)

    def _can_ship(self, plan, lead, repo: str) -> Check:
        name, lane = lead.spec.name, lead.spec.lane
        if not lanes.lane_folder_matches(lane):
            return Check(False, f"The lane of {name} is not there. Restart "
                         "it, or pick another integrator.")
        if lane.get("base") and lane["base"] != plan.target:
            return Check(False, f"{name} merges into {lane['base']}, not "
                         f"into {plan.target}.")
        why = self.win.manager.click_only(lead)
        if why:
            return Check(False, f"{name} can't ship a plan. {why}")
        mode = (self._claude_mode(lead.permission_mode(), name)
                if lead.spec.provider == "claude" else
                self._unattended(lead.spec.provider, _home_of(lead.spec), repo))
        if not mode.ok:
            return mode
        when, where, known = self._access
        if where != repo or time.monotonic() - when > ACCESS_S:
            known = github_access(repo)
            if known.ok:
                self._access = (time.monotonic(), repo, known)
        return known


def _home_of(spec) -> str:
    """The config folder of the login an agent runs on."""
    who = accounts.find_account(spec.provider, spec.account)
    return (accounts.home_of(who) if who is not None
            else accounts.main_home(spec.provider))


# ------------------------------------------- shared with staged_ships.py ---

def ship_outcome(win, asked: dict) -> tuple | None:
    """What became of a ship request given to MainWindow._send_ship: (DONE,
    HELD or UNSURE, why), None while it is still going in. HELD means that
    not a character was typed. `asked` holds the integrator ("agent"), and
    its typed_tasks() and last_submit_at() from before."""
    lead = asked["agent"]
    if win.manager.workspace_of(lead.id) is None:
        return pc.UNSURE, "The integrator was closed."
    if lead.typed_tasks() == asked["typed"]:
        card = win._card_for_agent(lead.id)
        if card is not None and card.is_emptying_input():
            return None
        return pc.HELD, "The integrator could not take it yet"
    if lead.submit_in_flight():
        return None
    if lead.last_submit_at() > asked["submitted"]:
        return pc.DONE, ""
    return pc.UNSURE, "It was typed in, but its Enter could not go in."


def stuck(win, agent, stopped: bool = True) -> tuple:
    """(kind, message) when `agent` can't go on by itself, else ()."""
    name = agent.spec.name
    if agent.is_limit_blocked():
        return pc.B_LIMIT, f"{name}: {agent.limit_summary()}"
    if (stopped and not agent.is_running() and not agent.is_asleep()
            and not agent.start_coming()):
        return pc.B_AGENT, f"{name} is stopped. Start it on its card."
    if agent.is_waiting():
        return pc.B_QUESTION, (f"{name} asks you something. Answer it on "
                               "its card.")
    note = review_limits.read_note(reviewers.limit_state_path(
        reviewers.file_path(win.manager.reviewers_dir,
                            agent.spec.uid)))
    if note is not None:
        return pc.B_REVIEW, (f"The review of {name}'s work could not "
                             f"finish: {note.labels()} ran out of usage.")
    return ()


def idle(agent, since: float) -> bool:
    """Quiet for so long that it has stopped, not paused (IDLE_S)."""
    return (not agent.is_busy() and not agent.turn_pending()
            and not agent.is_bg_shell_busy()
            and not agent.submit_in_flight()
            and time.time() - max(since, agent.last_work_at(),
                                  agent.last_submit_at(),
                                  agent.launched_at()) >= IDLE_S)


# ------------------------------------------------- reads, off the window ---
# The first two run on the lane queue's thread, inside the lane.

def read_landing(lane: dict, commit: str) -> tuple:
    """(the target's commit that brought `commit` in, its PullRequest or
    None), ("", None) while the target lacks it. Raises LaneError when Git
    gave no answer."""
    f = lanes.work_facts(lane, pinned=commit)
    if not f.pin_landed:
        return "", None
    cwd = lane["root"] if f.exists else lane["repo"]
    # the oldest merge on the target itself that has it. A squash has none.
    # Asked in two steps: together git walks first parents only, and never
    # reaches a commit that came in by the second
    span = f"{commit}..{f.base_head}"
    has = set(lanes.git(["rev-list", "--ancestry-path", "--merges", span],
                        cwd).out.split())
    own = lanes.git(["rev-list", "--first-parent", "--merges", span],
                    cwd).out.split()
    merge = next((c for c in reversed(own) if c in has), "")
    if not merge:
        return f.base_head, None
    parents, _tab, subject = lanes.git(
        ["log", "-1", "--format=%P%x09%s", merge], cwd).out.partition("\t")
    m = _MERGE_PR.match(subject)
    if not m:
        return merge, None
    from .repo_activity import origin_url
    url = origin_url(lane["repo"])
    return merge, PullRequest(int(m[1]), f"{url}/pull/{m[1]}" if url else "",
                              "merged", parents.split()[-1], merge)


def _key_label(key: str) -> str:
    """reviewers.reviewer_key back to reviewers.label."""
    provider, _, rest = key.partition("/")
    model, _, effort = rest.rpartition("/")
    return reviewers.label({"provider": provider, "model": model,
                            "effort": effort})


def read_reviews(lane: dict, done: str) -> tuple:
    """Every finished review of the lane, as Review records. A round was
    clean when the finished work is the very files it saw: nothing in it was
    worth a change."""
    root = lane["root"]
    where = lanes.git(["rev-parse", "--absolute-git-dir"], root)
    if not where.ok:
        raise lanes.LaneError("git", f"could not read the reviews in {root}")
    tree = body = ""
    if done:
        tree = lanes.git(["rev-parse", f"{done}^{{tree}}"], root).out
        body = lanes.git(["log", "-1", "--format=%B", done], root).out
    ignored = tuple(
        (" ".join(p.split()), "") for p in re.split(r"\n\s*\n", body)
        if re.match(r"ignored\b(?!:?\s*(?:nothing|none)\b)", p.strip(), re.I))
    receipts = reviewers.read_receipts(where.out)
    out = []
    for n, r in enumerate(receipts, 1):
        clean = (bool(tree) and r["tree"] == tree
                 and r.get("tests") != "failed")
        for i, key in enumerate(r.get("reviewers") or ()):
            out.append(Review(
                _key_label(str(key)), str(r.get("head") or ""), n, clean,
                ignored if clean and n == len(receipts) and not i else ()))
    return tuple(out)


def _covers(paths: list, folder: str) -> bool:
    """One of `paths` is `folder` or a folder above it."""
    def norm(p):
        return os.path.normcase(os.path.normpath(p))
    inside = norm(folder)
    return any(inside == p or inside.startswith(p.rstrip("\\/") + os.sep)
               for p in map(norm, paths))


def _toml(path: str) -> dict | None:
    """{} for a file that isn't there: the CLI's own defaults."""
    import tomllib
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None


def github_access(repo: str) -> Check:
    """May the integrator's gh push to this repository and merge there? Asks
    GitHub, as the user gh is signed in as."""
    from .repo_activity import origin_url
    if not origin_url(repo):
        return Check(False, "The integrator opens its pull request with "
                     "GitHub's gh, and origin is not on github.com.")
    program = shutil.which("gh")
    if not program:
        return Check(False, "The integrator needs GitHub's gh command. "
                     "Install it, then run gh auth login.")
    try:
        r = subprocess.run(
            [program, "repo", "view", "--json", "viewerPermission"], cwd=repo,
            capture_output=True, text=True, errors="replace", timeout=8,
            stdin=subprocess.DEVNULL,
            creationflags=_NO_WINDOW if os.name == "nt" else 0)
        level = json.loads(r.stdout)["viewerPermission"] if not r.returncode \
            else None
    except (OSError, subprocess.SubprocessError, ValueError, KeyError,
            TypeError):
        level = None
    if level is None:
        return Check(None, "GitHub did not say whether the integrator may "
                     "merge here. Check your connection and gh auth status.")
    if level in ("ADMIN", "MAINTAIN", "WRITE"):
        return Check(True)
    return Check(False, "gh is signed in to an account that can't merge in "
                 "this repository.")


def _was_said(agent, text: str) -> bool | None:
    """Did the user's side of this agent's conversation say `text`? None when
    its CLI's records can't tell."""
    from .widgets.event_waits import _never_written
    provider, sid = agent.spec.provider, agent.spec.session_id
    if not sid:
        return None
    if provider == "gemini":
        said = transcripts.gemini_typed_prompts(sid)
        return (any(_squeeze(text) in _squeeze(p) for p in said) if said
                else False if _never_written(agent, sid) else None)
    if provider == "claude":
        if _never_written(agent, sid):
            return False
        path = transcripts.transcript_path(agent.spec.cwd, sid)
    elif provider == "openai":
        path = transcripts._codex_rollout_path(sid)
    else:
        return None
    needle = _squeeze(text)
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"user' not in line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if any(needle in _squeeze(s) for s in _user_texts(record)):
                    return True
    except OSError:
        return None
    return False


def _user_texts(record) -> list:
    """The texts of one Claude or Codex transcript line the user's side
    wrote."""
    if not isinstance(record, dict):
        return []
    if record.get("type") == "user":            # Claude
        got = record.get("message")
    else:                                       # Codex
        got = record.get("payload")
        if not isinstance(got, dict) or not (
                got.get("type") == "user_message"
                or got.get("role") == "user"):
            return []
        if isinstance(got.get("message"), str):
            return [got["message"]]
    content = got.get("content") if isinstance(got, dict) else None
    if isinstance(content, str):
        return [content]
    return [c["text"] for c in content if isinstance(c, dict)
            and isinstance(c.get("text"), str)] \
        if isinstance(content, list) else []
