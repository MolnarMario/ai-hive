"""Hive Plans in the app: the Plans window of a workspace, and what keeps its
run going whether that window is open or not.

    Plans         one per MainWindow. Ticks the runs, answers the header
                  button, and says which agents a plan has at work
    Desk          one per workspace: its latest plan file, its PlanRuntime,
                  and what each click does
    PlanWindow    the board (plan_board.py) under a row of buttons
    IntegratorStrip
                  the plan's integrator beside the workspace's, when they
                  differ. It changes a role or a reviewer only by opening
                  the user's own dialogs for that
    NewPlanDialog, ApproveDialog, TextDialog, ReportDialog
                  (and CrewDialog, plan_crew.py: who does and reviews what)

THE WAY THROUGH. The user tells the Planner in its chat what to build, or
uses New plan, then the plan as a page (plan_view.py) with
Confirm plan under it, then the board with Start implementation. Read plan
goes back to the page, and Models picks who builds and reviews, for all tasks
or one. Importing a file by hand, checking one, and the brief for a model
outside AI Hive are behind More.

THE PLANNER (planning.py) is the agent New plan goes to once the workspace
has one: it gets exact file paths, and its final file shows up here by itself
(`Plans.receive`), with the header button lit until the user looks. Without
one, any agent can be asked, and its file is imported.

THE RUN IS NOT THE WINDOW'S. A Desk belongs to Plans, which belongs to the
main window, so a run goes on with its window closed and its workspace hidden.
A Desk is made when somebody needs it: the user opens the window, or the
session came back with a plan. That second case waits for the first tick, a
second after launch: loading a run saves the session, and a save before the
agents are started again would record them as stopped.

ONLY THE USER ACTS. Every way to approve, start or change a plan begins at a
click in this file. Importing a file, or the Planner's own, changes nothing
but the text that is shown. Models the user picks here are the user's own
change, so a confirmed plan stays confirmed with them (`Desk._recast`). No
bridge op reaches any of it.

THE FILE AND THE RUN. `Desk.plan` is the user's latest plan. A run holds the
revision that was approved, so a file imported meanwhile is a proposal: with
the plan paused, Review changes shows the diff, and approving it is the ADOPT.

CHECKS ask Git, the CLIs' settings and GitHub on the GUI thread, a second or
so. They run when the user opens, imports, confirms or presses something, or
looks at the window as the Planner's plan comes in, never on a timer.
"""

from __future__ import annotations

import os
import time
from contextlib import contextmanager

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import (QApplication, QComboBox, QDialog,
                               QDialogButtonBox, QFileDialog, QFrame,
                               QGridLayout, QHBoxLayout, QLabel, QMenu,
                               QPlainTextEdit,
                               QPushButton,
                               QVBoxLayout, QWidget)

from .. import auto_ship, plan_contracts as pc
from .. import (collaborators, plan_check, plan_interview, plan_preflight,
                plan_report, plans, providers, reviewers)
from ..perf_sections import perf_section
from .plan_board import (PlanBoard, _count, cli_name, profile_label,
                         task_title)
from .plan_crew import CrewDialog
from .plan_runtime import PlanRuntime
from .plan_view import MarkdownView, PlanReader
from .window_toggle import bring_up, close_if_open, close_on_keys

TICK_MS = 1000
GOING = (pc.RUNNING, pc.PAUSED)

HEADER_TIP = ("Plans: write a job down in stages and let a team of agents "
              "work through it, one merge per stage.")
INTRO = (
    "Describe what you want, and a team of agents builds it.\n\n"
    "1. Make an agent your Planner on its card and tell it in its chat what "
    "you want. It asks you what matters and writes a draft, your "
    "Collaborators check it, and the finished plan shows up here by itself. "
    "New plan begins the same from here.\n"
    "2. Read it and confirm it.\n"
    "3. Pick who builds and who reviews each task, then click Start "
    "implementation. Each agent works in its own lane, and your integrator "
    "merges each stage.")


@contextmanager
def _busy():
    QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
    try:
        yield
    finally:
        QApplication.restoreOverrideCursor()


def state_line(run) -> str:
    """Where a run stands, in one sentence."""
    if run.status == pc.FINISHED:
        return "Finished."
    if run.status == pc.CANCELLED:
        return "Cancelled."
    stage = run.current()
    at = f"Stage {stage.number} of {len(run.stages)}" if stage else ""
    if run.recovering:
        return f"{at}. Checking what happened before the restart."
    if run.blockers:
        return f"{at}. On hold: {run.blockers[0].message}"
    return f"{at}. {'Paused' if run.status == pc.PAUSED else 'Running'}."


# ------------------------------------------------------------ the owner ---

class Plans(QObject):

    def __init__(self, win):
        super().__init__(win)
        self.win = win
        self.desks: dict = {}       # ws id -> Desk
        self.windows: dict = {}     # ws id -> PlanWindow
        self._failed: set = set()   # tick errors already audited
        self._timer = QTimer(self)
        self._timer.setInterval(TICK_MS)
        self._timer.timeout.connect(self.tick)

    def start(self) -> None:
        """The session is loaded. Its plans are looked at on the first tick
        (see THE RUN IS NOT THE WINDOW'S)."""
        if any(ws.plan for ws in self.win.manager.workspaces):
            self._timer.start()

    def shutdown(self) -> None:
        self._timer.stop()

    def desk(self, ws_id: str) -> "Desk":
        desk = self.desks.get(ws_id)
        if desk is None:
            desk = self.desks[ws_id] = Desk(self.win, ws_id)
            desk.changed.connect(lambda: self._changed(ws_id))
            self._changed(ws_id)
        return desk

    def drop(self, ws_id: str) -> None:
        """The workspace is gone, and its plan with it. A lane operation
        still under way keeps what it needs alive by itself."""
        window = self.windows.pop(ws_id, None)
        if window is not None:
            window.close()
            window.deleteLater()
        desk = self.desks.pop(ws_id, None)
        if desk is not None:
            desk.deleteLater()
        self._sync_timer()

    @perf_section("plans")
    def tick(self) -> None:
        if self.win._closing or not self.win._ready:
            return
        for ws in list(self.win.manager.workspaces):
            if ws.plan or ws.id in self.desks:
                try:
                    self.desk(ws.id).runtime.tick()
                except Exception as exc:  # noqa: BLE001 - the others go on
                    said = (ws.id, repr(exc))
                    if said not in self._failed:
                        self._failed.add(said)
                        self.win._store_audit(
                            f"PLAN-TICK-FAIL ws={ws.id} {exc!r}")
        self._sync_timer()

    def _sync_timer(self) -> None:
        # start() restarts a running timer, so only when that is a change
        want = (not self.win._closing
                and any(d.going() for d in self.desks.values()))
        if want != self._timer.isActive():
            self._timer.start() if want else self._timer.stop()

    def _changed(self, ws_id: str) -> None:
        self._sync_timer()
        self.refresh_button(ws_id)

    def refresh_button(self, ws_id: str) -> None:
        page = self.win._pages.get(ws_id)
        desk = self.desks.get(ws_id)
        if page is None or desk is None:
            return
        run = desk.run
        state, tip = "", HEADER_TIP
        if run is not None:
            tip = f"Plan: {run.plan.title}\n{state_line(run)}"
        if desk.going():
            state = ("held" if run.blockers else
                     "paused" if run.status == pc.PAUSED else "running")
        elif desk.unseen and desk.plan is not None:
            state = "ready"
            tip = f"The plan is ready: {desk.plan.title}\nClick to read it"
        page.set_plans_state(state, tip)

    # --------------------------------------------- asked by the window ---

    def going(self, ws_id: str) -> bool:
        """A plan runs in this workspace, or is paused."""
        ws = self.win.manager.workspace(ws_id)
        return bool(ws is not None and ws.plan and self.desk(ws_id).going())

    def at_work(self, agent) -> bool:
        """`agent` does a task of a plan that is not merged yet."""
        return any(t.agent is not None and t.agent.uid == agent.spec.uid
                   and t.status != pc.T_MERGED
                   for d in self.desks.values() if d.going()
                   for t in d.run.tasks)

    def toggle(self, ws_id: str) -> None:
        """The header's Plans button: open the window, or close it."""
        if not close_if_open(self.windows.get(ws_id)):
            self.show(ws_id)

    def new_plan(self, ws_id: str) -> None:
        """New plan, from the Planner's card."""
        if self.show(ws_id) is not None:
            QTimer.singleShot(0, self.windows[ws_id],
                              self.windows[ws_id]._new_plan)

    def receive(self, ws_id: str, plan, again: bool = False) -> None:
        """The Planner finished `plan`: it is what the window shows from now
        on. `again`: it wrote the plan that is here already once more, so
        the user's picks of models stay. Approves and starts nothing."""
        desk, window = self.desk(ws_id), self.windows.get(ws_id)
        there = window is not None and window.isVisible()
        desk.unseen = not there
        if not again:
            desk.picks = {}
        desk.take(desk.with_picks(plan), check=there)

    def open_file(self, ws_id: str, path: str, parent) -> None:
        """The Planner's final file, by the user's Open in Plans. Mostly it
        is there already. Else the same import as Import plan, and a file
        with problems stays where it is."""
        if self.win.manager.workspace(ws_id) is None:
            return
        if self.desk(ws_id).import_path(path, parent):
            self.show(ws_id)

    def show(self, ws_id: str):
        ws = self.win.manager.workspace(ws_id)
        if ws is None:
            return None
        window = self.windows.get(ws_id)
        if window is None:
            window = self.windows[ws_id] = PlanWindow(self.desk(ws_id),
                                                      self.win)
        window.setWindowTitle(f"Plans: {ws.name}")
        window.desk.unseen = False
        self.refresh_button(ws_id)
        bring_up(window)
        # once the window is painted: the checks take a moment
        QTimer.singleShot(50, window, window.desk.check_shown)
        return window


class Desk(QObject):
    """See the module docstring. `message` is what the last click has to
    say, "" for nothing."""
    changed = Signal()

    def __init__(self, win, ws_id: str):
        from ..plan_dispatch import HiveDispatcher
        from ..plan_store import SessionPlanStore
        super().__init__(win)
        self.win, self.ws_id = win, ws_id
        self.store = SessionPlanStore(win.manager, win._save_now)
        self.dispatcher = HiveDispatcher(win, ws_id)
        # no parent: a lane operation may outlive this desk and report to it
        self.runtime = PlanRuntime(self.store, self.dispatcher)
        self.plan = None            # the latest file, approved or not
        self.approved = None        # the last plan the user approved, if known
        self.readiness = None
        self.message = ""
        self.goal = ""              # typed in New plan, kept for the next look
        self.folder = ""            # where the next Import opens
        # a file taken in after the last run ended: it is shown even when it
        # is the very plan that run had
        self.fresh = False
        self.unseen = False         # the Planner's plan, not looked at yet
        # the models the user picked here, by task: they stay when the
        # Planner writes its file again
        self.picks: dict = {}
        self._logged = None
        got = self.runtime.load(ws_id)
        if got is not None:
            self.message = got.problem
            self.plan = plans.parse(got.source).plan if got.source else None
            if self.plan is not None and self.plan.revision == got.approved:
                self.approved = self.plan
        self.runtime.changed.connect(self._on_run)
        self.runtime.view.connect(self._on_view)

    # ------------------------------------------------------------- state ---

    @property
    def run(self):
        return self.runtime.state

    def going(self) -> bool:
        return self.run is not None and self.run.status in GOING

    def shown(self) -> tuple:
        """(plan, run) for the board. A run that is over gives way to a newer
        plan."""
        run, plan = self.run, self.plan
        if run is not None and (self.going() or plan is None or (
                plan.revision == run.plan.revision and not self.fresh)):
            return plan or run.plan, run
        return plan, None

    def proposed(self) -> bool:
        """The latest file is not the plan that runs."""
        return (self.going() and self.plan is not None
                and self.plan.revision != self.run.plan.revision)

    def _on_run(self, run) -> None:
        now = (run.status, len(run.blockers),
               getattr(run.current(), "number", 0))
        if now != self._logged:
            self._logged = now
            self.win._store_audit(
                f"PLAN-RUN ws={self.ws_id} run={run.run_id[:8]} "
                f"status={now[0]} blockers={now[1]} stage={now[2]}")
        self.changed.emit()

    def _say(self, message: str) -> None:
        self.message = message
        self.changed.emit()

    # ------------------------------------------------------------ checks ---

    def check_shown(self) -> None:
        """Check a plan that could be started. A running one was."""
        plan, run = self.shown()
        if plan is not None and run is None:
            self.check()

    def check(self) -> None:
        plan, run = self.shown()
        if plan is None:
            return
        with _busy():
            self.readiness = self.runtime.readiness(
                run.plan if run is not None else plan)
        self.changed.emit()

    # -------------------------------------------------------- the plan file ---

    def import_file(self, parent) -> None:
        ws = self.win.manager.workspace(self.ws_id)
        path, _kind = QFileDialog.getOpenFileName(
            parent, "Import a plan",
            self.folder or (ws.project_path if ws else ""),
            "Hive Plans (*.md);;All files (*)")
        if path:
            self.folder = os.path.dirname(path)
            self.import_path(path, parent)

    def _read(self, path: str) -> bytes | None:
        try:
            with open(path, "rb") as f:
                return f.read(plans.MAX_BYTES + 1)
        except OSError as exc:
            self._say(f"{os.path.basename(path)} can't be read: "
                      f"{exc.strerror or exc}.")
            return None

    def validate_file(self, parent) -> None:
        """Validate plan: what importing a file would say, and what is still
        open in it. Shows and changes nothing here."""
        ws = self.win.manager.workspace(self.ws_id)
        path, _kind = QFileDialog.getOpenFileName(
            parent, "Validate a plan",
            self.folder or (ws.project_path if ws else ""),
            "Hive Plans (*.md);;All files (*)")
        data = self._read(path) if path else None
        if data is not None:
            TextDialog("Validate plan",
                       "This reads the file and changes nothing.",
                       plan_check.report(plan_check.check(data),
                                         os.path.basename(path)),
                       parent).exec()

    def import_path(self, path: str, parent) -> bool:
        """Import the file at `path`. False when it can't be shown."""
        data = self._read(path)
        if data is None:
            return False
        got = plans.parse(data)
        if got.errors:
            n = len(got.errors)
            TextDialog(
                "Plan not imported",
                f"{os.path.basename(path)} has {n} "
                f"{'problem' if n == 1 else 'problems'}. Copy "
                f"{'it' if n == 1 else 'them'} to the agent that wrote the "
                "plan, then import the file again.",
                "\n".join(map(str, got.errors)), parent).exec()
            return False
        self.picks = {}
        self.take(got.plan)
        return True

    # ----------------------------------------------------- the integrator ---

    def integrator_gap(self) -> tuple | None:
        """(what the plan wants, what the workspace has or None, does the
        agent match, do the reviewers match) while the plan on screen could
        still be changed and they differ, else None."""
        plan, run = self.shown()
        if plan is None or (run is not None and not self.proposed()):
            return None
        plan = self.plan or plan
        got = self.dispatcher.integrator_now()
        if got is None:
            return plan, None, False, False
        same = plan_preflight.integrator_matches(plan, got)
        return None if all(same) else (plan, got, *same)

    def match_workspace(self) -> None:
        """Update plan to match workspace, by the user's click: a new
        version, not confirmed. They picked no model here, so they read what
        it names before it can start."""
        gap = self.integrator_gap()
        if gap is None or gap[1] is None:
            return
        plan, got, agent_ok, reviewers_ok = gap
        changed = plans.with_integrator(
            plan, plan.profile(plan.integrator.agent).reviewer() if agent_ok
            else {"provider": got.provider, "model": got.model,
                  "effort": got.effort},
            plan.reviewer_list(plan.integrator.reviewers) if reviewers_ok
            else got.reviewers)
        if changed.errors:
            self._say(changed.errors[0].message)
            return
        self.take(changed.plan, "The plan now names this workspace's "
                  "integrator and its reviewers. Confirm this version before "
                  "you start it.")

    def _pick_lead_reviewers(self) -> None:
        """Change its reviewers: the workspace's own list, which the plan on
        the board then follows. Only that: another integrator than the plan
        names stays a difference for the user to settle."""
        if not self.win._edit_workspace_reviewers(self.ws_id):
            return
        plan, run = self.shown()
        if plan is None or (run is not None and not self.going()):
            return
        plan = run.plan if run is not None else plan
        picked = self.win.manager.workspace_reviewers(self.ws_id,
                                                      "integrator")

        def follow(p):
            return plans.with_integrator(
                p, p.profile(p.integrator.agent).reviewer(), picked)
        if picked != plan.reviewer_list(plan.integrator.reviewers):
            self._recast(plan, follow(plan), follow=follow)

    def open_settings(self) -> None:
        """Open workspace settings: the reviewers when those differ, else
        the integrator's card. Any change there is the user's."""
        gap = self.integrator_gap()
        if gap is None or gap[1] is None:
            return
        if gap[3]:
            lead = self.win.manager.integrator(self.ws_id)
            self.win._reveal_agent(self.ws_id, lead.id)
            return
        self.win._edit_workspace_reviewers(self.ws_id)
        self.check_shown()
        self.changed.emit()

    def can_lead(self) -> list:
        """The agents Make Integrator is offered for: a plan ships its
        stages without a click (WorkspaceManager.click_only)."""
        ws = self.win.manager.workspace(self.ws_id)
        return [a for a in (ws.agents if ws else ())
                if a.spec.provider in providers.READABLE and a.is_pty
                and not self.win.manager.is_planner(a)]

    # --------------------------------------------------------- the models ---

    def with_picks(self, plan):
        """`plan` with the models the user picked for its tasks before."""
        kept = {k: v for k, v in self.picks.items() if plan.task(k)}
        got = plans.with_crew(plan, kept).plan if kept else None
        return got or plan

    def pick_models(self, parent, task: str = "") -> None:
        """The Models dialog, for every task that may still change."""
        plan, run = self.shown()
        if plan is None:
            return
        plan = run.plan if run is not None else plan
        board = self.win.plans.windows[self.ws_id].board
        free = [t for t in plan.tasks if board.can_pick(t.id)]
        if not free:
            self._say("Every task has started, so the models stay.")
            return
        dialog = CrewDialog(plan, free, task, parent)
        try:
            if dialog.exec() == QDialog.DialogCode.Accepted:
                picks = dialog.picks()
                if picks:
                    self._recast(plan, plans.with_crew(plan, picks), picks)
        finally:
            dialog.deleteLater()

    def _recast(self, old, got, picks=None, follow=None) -> None:
        """The user changed who does what in `old` by a click of their own.
        A plan they had confirmed needs no second look for that. A newer
        version that waits beside a paused plan goes on waiting: it gets the
        picks too, or what `follow` makes of it."""
        if got.errors:
            self._say(got.errors[0].message)
            return
        before = dict(self.picks)
        self.picks.update(picks or {})
        kept = self.runtime.load(self.ws_id)
        # never a proposal beside a running plan: that one was not read yet
        if old.revision == (self.run.plan.revision if self.going() else
                            kept.approved if kept else ""):
            waiting = self.plan if self.proposed() else None
            self._confirm(got.plan)
            refused = ""
            if self.going() and self.run.plan.revision != got.plan.revision:
                # the running plan could not take it, so nothing else does
                refused, self.picks = self.message, before
            if waiting is not None and self.plan is got.plan:
                self.take(waiting if refused else
                          (follow(waiting).plan if follow else None)
                          or self.with_picks(waiting))
                if refused:
                    self._say(refused)
        else:
            self.take(got.plan)

    def take(self, plan, message: str = "", check: bool = True) -> None:
        """Show `plan` as the workspace's latest file and keep it. It starts
        and approves nothing."""
        kept = self.runtime.load(self.ws_id)
        self.plan, self.readiness = plan, None
        # taken over by the run it came in beside, it is that run's plan
        self.fresh = not self.going()
        if not self.store.save_plan(self.ws_id, plan.source,
                                    kept.approved if kept else ""):
            message = ("AI Hive could not save this plan, so it is gone once "
                       "you close the app. Check the disk, then import it "
                       "again.")
        elif self.proposed():
            message = ("The running plan stays as you approved it. To go on "
                       "with this version, "
                       + ("" if self.run.status == pc.PAUSED else
                          "pause the plan, then ")
                       + "use Review changes.")
        elif self.going():
            message = "This is the plan that is running."
        self._say(message)
        if check:
            self.check_shown()

    def terms(self) -> list:
        """What starting the plan on screen allows, once it was checked."""
        plan, run = self.shown()
        if (plan is None or run is not None or self.readiness is None
                or self.readiness.revision != plan.revision):
            return []
        return self._terms(plan, self.runtime.seen)

    def confirm(self) -> None:
        """Confirm plan, under the page that shows all of it."""
        if self.plan is not None and self.terms():
            self._confirm(self.plan)

    def review(self, parent) -> None:
        """Review changes, while a plan is paused."""
        if self.plan is None or not self.going():
            return
        plan = self.plan
        with _busy():
            rows = self._terms(plan, self.dispatcher.capabilities(plan))
        if ApproveDialog(plan, self.run.plan, rows, parent).exec() \
                == QDialog.DialogCode.Accepted:
            self._confirm(plan)

    def _confirm(self, plan) -> None:
        """The user approved this very revision. A running plan goes on with
        it."""
        adopt = self.going()
        refused = self.runtime.approve(plan)
        if refused:
            self._say(refused)
            return
        self.win._store_audit(f"PLAN-APPROVE ws={self.ws_id} "
                              f"revision={plan.revision[:12]}")
        self.plan = self.approved = plan
        self.message = ""
        if adopt:
            self.act(pc.UserIntent(pc.ADOPT, plan=plan))
        else:
            self.fresh = True
            self.check()

    def _terms(self, plan, caps) -> list:
        """(name, text) rows of what approving `plan` allows."""
        ws = self.win.manager.workspace(self.ws_id)
        lead = self.win.manager.integrator(self.ws_id)
        n = len(plan.tasks)
        rows = [
            ("Branch", f"Every stage merges into {plan.target} by itself, as "
             "one pull request, once its reviews and tests pass. You are not "
             "asked again."),
            ("Agents", f"One new agent per task, {n} in all, each in its own "
             f"lane. Up to {plan.parallel} at once. Open in AI Hive now: "
             f"{caps.agents_open}."),
            ("Integrator", (f"{lead.spec.name}, " if lead else "")
             + profile_label(plan, plan.integrator.agent) + ", reviewed by "
             + ", ".join(profile_label(plan, r)
                         for r in plan.integrator.reviewers)),
            ("Permissions", "\n".join(
                f"{cli_name(p)}: {self._scope(caps.provider(p), ws)}"
                for p in dict.fromkeys(plan.profile(t.agent).provider
                                       for t in plan.tasks))),
        ]
        left = [f"{cli_name(c.provider)}: {c.usage_left:.0f}% left"
                for c in caps.providers if c.usage_left is not None]
        if left:
            rows.append(("Usage", "\n".join(left)))
        rows.append(("Auto-ship", "On in this workspace. Turn it off before "
                     "you start." if ws and auto_ship.owns(ws.auto_ship)
                     else "Off in this workspace. The plan ships its own "
                     "lanes only."))
        return rows

    def _scope(self, cap, ws) -> str:
        """How far an agent of this CLI goes without the user, by the user's
        own settings: a plan never asks for more."""
        mode = ""
        if cap.provider == "claude":
            default = self.win._agent_default
            mode = ((default.get("permission_mode", "")
                     if default.get("kind") == "claude" else "")
                    or providers.user_default_permission_mode(
                        ws.project_path if ws else ""))
            mode = f"{providers.permission_mode_display(mode)} mode, "
        return mode + ("works without asking you, by your own settings"
                       if cap.unattended.ok else "would stop to ask you")

    # ------------------------------------------------------------ clicks ---

    def act(self, intent) -> None:
        """One click on the board."""
        if intent.kind in pc.VIEW_INTENTS:
            self.runtime.submit(intent)     # comes back through `view`
            return
        with _busy():
            refused = self.runtime.submit(intent)
        if not refused:
            self.win._store_audit(f"PLAN-CLICK ws={self.ws_id} {intent.kind}")
            self.readiness = None       # it was about another moment
            if intent.kind == pc.START:
                self.fresh = False
        self._say(refused)
        if refused and intent.kind == pc.START:
            self.check()

    def _on_view(self, intent) -> None:
        parent = self.win.plans.windows.get(self.ws_id) or self.win
        plan, run = self.shown()
        if plan is None:
            return
        plan = run.plan if run is not None else plan
        if intent.kind == pc.PREVIEW:
            TextDialog(f"Assignment: {task_title(intent.task)}",
                       "The whole message this task's agent gets.",
                       plans.assignment(plan, intent.task), parent,
                       formatted=True).exec()
        elif intent.kind == pc.PICK_MODELS and intent.task:
            self.pick_models(parent, intent.task)
        elif intent.kind == pc.PICK_MODELS:
            self._pick_lead_reviewers()
        else:
            self._show_agent(intent, run)

    def _show_agent(self, intent, run) -> None:
        t = run.task(intent.task) if run is not None else None
        agent = self.dispatcher._task_agent(t)
        if agent is None:
            self._say(f"The agent of {intent.task} was closed.")
        elif intent.kind == pc.OPEN_DIFF:
            self.win._on_lane_action(self.ws_id, agent.id, "diff")
        else:
            self.win._reveal_agent(self.ws_id, agent.id)

    # -------------------------------------------------- the planning agent ---

    def planners(self) -> list:
        """The workspace's agents that can write a plan, the Planner first:
        every AI agent but the integrator and those with a plan's task."""
        ws = self.win.manager.workspace(self.ws_id)
        lead = self.win.manager.planner(self.ws_id)
        return [a for a in sorted(ws.agents if ws else (),
                                  key=lambda a: a is not lead)
                if a.spec.provider in providers.AI_PROVIDER_KEYS
                and not self.win.manager.is_integrator(a)
                and not self.win.plans.at_work(a)]

    def send_brief(self, agent) -> str:
        """Type the planning instructions into `agent`, on the user's click.
        "" when they went in, else why not."""
        name = agent.spec.name
        if agent.is_asleep():
            return f"{name} is asleep. Wake it on its card first."
        why = self.win.event_waits._hold(agent, None)
        if why:
            return f"{name} can't take it now: {why}."

        def entered(ok):
            if not ok:
                self._say(f"The instructions are in {name}'s input box, but "
                          "were not sent. Press Enter there.")
        if not agent.nudge(plan_interview.planning_brief(self.goal), entered):
            return f"{name} could not take it. Try again in a moment."
        self.folder = agent.spec.cwd
        return ""


# ----------------------------------------------------------- the window ---

class PlanWindow(QWidget):

    def __init__(self, desk: Desk, parent=None):
        super().__init__(parent, Qt.WindowType.Window)
        self.desk = desk
        self.setObjectName("PlanWindow")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.resize(1180, 820)
        box = QVBoxLayout(self)
        box.setContentsMargins(0, 12, 0, 0)
        box.setSpacing(8)
        row = QHBoxLayout()
        row.setContentsMargins(18, 0, 18, 0)
        row.setSpacing(8)
        box.addLayout(row)

        def button(text, tip, run):
            b = QPushButton(text, self)
            b.setToolTip(tip)
            b.setAutoDefault(False)
            b.clicked.connect(lambda _on=False: run())
            row.addWidget(b)
            return b
        self.new_btn = button(
            "New plan…", "Have an agent interview you and write the plan",
            self._new_plan)
        self.more_btn = button("More", "Plan files made by hand", lambda: None)
        self.more = QMenu(self.more_btn)
        self.more.setToolTipsVisible(True)
        self.more_btn.setMenu(self.more)

        def more(text, tip, run):
            act = self.more.addAction(text)
            act.setToolTip(tip)
            act.triggered.connect(lambda _on=False: run())
            return act
        self.import_act = more(
            "Import a plan file…", "Show a plan file here. Nothing starts.",
            lambda: desk.import_file(self))
        self.validate_act = more(
            "Check a plan file…", "Find its problems without importing it",
            lambda: desk.validate_file(self))
        self.brief_act = more(
            "Copy a brief for another model", "Instructions for a model "
            "outside AI Hive to look for open choices in this plan",
            self._copy_brief)
        row.addStretch(1)
        self.report_btn = button(
            "Report…", "Results, pull requests, reviews and what is left",
            self._report)
        self.check_btn = button(
            "Check again", "Look again at everything the plan needs",
            desk.check)
        self.models_btn = button(
            "Models…", "Who builds and who reviews, for all tasks or for one",
            lambda: desk.pick_models(self))
        self.read_btn = button("Read plan", "", self._turn_page)
        self.review_btn = button("Review changes…", "",
                                 lambda: desk.review(self))
        self.note = QLabel(self)
        self.note.setObjectName("PlanNote")
        self.note.setTextFormat(Qt.TextFormat.PlainText)
        self.note.setWordWrap(True)
        self.note.setContentsMargins(18, 0, 18, 0)
        box.addWidget(self.note)
        self.strip = IntegratorStrip(desk, self)
        inset = QHBoxLayout()
        inset.setContentsMargins(18, 0, 18, 0)
        inset.addWidget(self.strip)
        box.addLayout(inset)
        self.intro = QLabel(INTRO, self)
        self.intro.setObjectName("PlanIntro")
        self.intro.setTextFormat(Qt.TextFormat.PlainText)
        self.intro.setWordWrap(True)
        self.intro.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.intro.setContentsMargins(18, 10, 18, 18)
        box.addWidget(self.intro, 1)
        self.board = PlanBoard(self)
        self.board.intent.connect(desk.act)
        box.addWidget(self.board, 1)
        # the plan as a page, and the one button that confirms it
        self.page = QWidget(self)
        sheet = QVBoxLayout(self.page)
        sheet.setContentsMargins(18, 0, 18, 14)
        sheet.setSpacing(10)
        self.reader = PlanReader(self.page)
        sheet.addWidget(self.reader, 1)
        foot = QHBoxLayout()
        foot.setSpacing(12)
        self.allows = _text_label("", self.page)
        self.allows.setObjectName("PlanIntro")
        foot.addWidget(self.allows, 1)
        self.confirm_btn = QPushButton("Confirm plan", self.page)
        self.confirm_btn.setObjectName("PlanConfirm")
        self.confirm_btn.setAutoDefault(False)
        self.confirm_btn.clicked.connect(lambda _on=False: self._confirm())
        foot.addWidget(self.confirm_btn)
        sheet.addLayout(foot)
        box.addWidget(self.page, 1)
        self.reading = True
        self._read = ""             # the revision the page was opened for
        close_on_keys(self, "Esc")
        desk.changed.connect(self.refresh)
        self.refresh()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.refresh()

    def refresh(self) -> None:
        d = self.desk
        plan, run = d.shown()
        self.note.setText(d.message)
        self.note.setVisible(bool(d.message))
        self.intro.setVisible(plan is None)
        kept = d.store.load(d.ws_id) if plan is not None else None
        confirmed = run is not None or (
            kept is not None and plan is not None
            and kept.approved == plan.revision)
        now = (plan.revision if plan is not None else "", confirmed)
        if now != self._read:
            # a plan nobody confirmed opens as a page, any other as the board
            self._read, self.reading = now, not confirmed
        reading = plan is not None and self.reading
        self.board.setVisible(plan is not None and not reading)
        self.page.setVisible(reading)
        # it is about starting, so it stays off the page
        self.strip.refresh(not reading)
        if plan is not None:
            self.board.show_plan(plan, d.readiness, run)
        if reading:
            self.reader.show_plan(
                run.plan if run is not None else plan,
                None if confirmed else d.approved, d.terms())
        going, proposed = d.going(), d.proposed()
        self.brief_act.setEnabled(plan is not None
                                  and (run is None or proposed))
        self.report_btn.setVisible(d.run is not None)
        self.check_btn.setVisible(plan is not None and not reading and (
            run is None or run.status == pc.PAUSED))
        self.read_btn.setVisible(plan is not None)
        self.read_btn.setText("Show the board" if reading else "Read plan")
        self.read_btn.setToolTip(
            "The stages and tasks side by side" if reading else
            "The whole plan as a page")
        self.models_btn.setVisible(plan is not None
                                   and (run is None or going))
        held = going and run.status != pc.PAUSED
        self.models_btn.setEnabled(not held)
        self.models_btn.setToolTip(
            "Pause the plan first." if held else
            "Who builds and who reviews, for all tasks or for one")
        self.review_btn.setVisible(proposed)
        self.review_btn.setEnabled(not held)
        self.review_btn.setToolTip(
            "Pause the plan first." if held else
            "See what changed, and go on with this version")
        self.confirm_btn.setVisible(reading and not confirmed)
        self.allows.setVisible(reading and not confirmed)
        if reading and not confirmed:
            self._show_confirm(plan)

    def _show_confirm(self, plan) -> None:
        d = self.desk
        draft = plan.state != plans.FINAL
        self.confirm_btn.setEnabled(not draft and bool(d.terms()))
        self.confirm_btn.setToolTip(
            "The plan is still a draft. The Planner finishes it once nothing "
            "is open." if draft else "Next comes the board. Nothing starts "
            "yet.")
        self.allows.setText(
            "This plan is still a draft." if draft else
            f"Once you start it, {_count(len(plan.tasks), 'new agent')} "
            f"build{'s' if len(plan.tasks) == 1 else ''} this and each stage "
            f"merges into {plan.target} by itself. Confirming starts "
            "nothing.")

    def _turn_page(self) -> None:
        self.reading = not self.reading
        self.refresh()

    def _confirm(self) -> None:
        self.desk.confirm()

    def _new_plan(self) -> None:
        NewPlanDialog(self.desk, self).exec()

    def _copy_brief(self) -> None:
        if self.desk.plan is not None:
            QApplication.clipboard().setText(
                plan_interview.review_brief(self.desk.plan.source))
            self.desk._say("Copied. Paste it into another model, then settle "
                           "what it finds with the agent that wrote the "
                           "plan.")

    def _report(self) -> None:
        if self.desk.run is not None:
            ReportDialog(self.desk.run, self).exec()


# ---------------------------------------------------------- the dialogs ---

def _text_label(text: str, parent) -> QLabel:
    out = QLabel(text, parent)
    out.setTextFormat(Qt.TextFormat.PlainText)
    out.setWordWrap(True)
    return out


def _copy_button(buttons, get) -> QPushButton:
    btn = buttons.addButton("Copy", QDialogButtonBox.ButtonRole.ActionRole)
    btn.setAutoDefault(False)

    def copy(_on=False):
        QApplication.clipboard().setText(get())
        btn.setText("Copied")
    btn.clicked.connect(copy)
    return btn


class TextDialog(QDialog):
    """Text to read or copy, `formatted` when it is Markdown."""

    @perf_section("dialog")
    def __init__(self, title: str, intro: str, text: str, parent=None,
                 formatted: bool = False):
        super().__init__(parent)
        self.setObjectName("PlanText")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle(title)
        self.resize(720, 560)
        box = QVBoxLayout(self)
        box.setSpacing(8)
        box.addWidget(_text_label(intro, self))
        if formatted:
            self.text = MarkdownView(self)
            self.text.show_markdown(text)
        else:
            self.text = QPlainTextEdit(text, self)
            self.text.setReadOnly(True)
        self.text.setAccessibleName(title)
        box.addWidget(self.text, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close,
                                   parent=self)
        self.copy_btn = _copy_button(buttons, lambda: text)
        buttons.rejected.connect(self.reject)
        box.addWidget(buttons)


class ReportDialog(QDialog):

    @perf_section("dialog")
    def __init__(self, run, parent=None):
        super().__init__(parent)
        self.setObjectName("PlanReport")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle("Plan report")
        self.resize(760, 640)
        self.markdown = plan_report.report(run, time.time())
        box = QVBoxLayout(self)
        self.view = MarkdownView(self)
        self.view.setAccessibleName("Plan report")
        self.view.show_markdown(self.markdown)
        box.addWidget(self.view, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close,
                                   parent=self)
        self.copy_btn = _copy_button(buttons, lambda: self.markdown)
        buttons.rejected.connect(self.reject)
        box.addWidget(buttons)


class ApproveDialog(QDialog):
    """Review changes: another version of a plan that runs, and what going on
    with it allows."""

    @perf_section("dialog")
    def __init__(self, plan, base, terms: list, parent=None):
        super().__init__(parent)
        self.setObjectName("PlanApprove")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle("Review changes")
        self.resize(960, 780)
        box = QVBoxLayout(self)
        box.setSpacing(8)
        box.addWidget(_text_label(
            "The paused plan goes on with this version once you resume it. "
            "What is merged or already started can't change.", self))
        self.reader = PlanReader(self)
        self.reader.show_plan(plan, base, terms, only=True)
        box.addWidget(self.reader, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel,
                                   parent=self)
        self.approve = buttons.addButton(
            "Confirm changes", QDialogButtonBox.ButtonRole.AcceptRole)
        self.approve.setAutoDefault(False)
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setDefault(True)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        box.addWidget(buttons)


class IntegratorStrip(QFrame):
    """The integrator the plan asks for beside the one the workspace has,
    while they differ."""

    def __init__(self, desk: Desk, parent=None):
        super().__init__(parent)
        self.desk = desk
        self.setObjectName("ReviewerSection")
        box = QVBoxLayout(self)
        box.setContentsMargins(14, 10, 14, 10)
        box.setSpacing(6)
        grid = QGridLayout()
        grid.setHorizontalSpacing(18)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(2, 1)
        box.addLayout(grid)
        self.cells = {}
        for r, name in enumerate(("", "Integrator", "Its reviewers")):
            grid.addWidget(_text_label(name, self), r, 0)
            for c in (1, 2):
                cell = self.cells[r, c] = _text_label("", self)
                grid.addWidget(cell, r, c)
        self.cells[0, 1].setText("This plan")
        self.cells[0, 2].setText("This workspace")
        row = QHBoxLayout()
        box.addLayout(row)

        def button(text, tip, run):
            b = QPushButton(text, self)
            b.setToolTip(tip)
            b.setAutoDefault(False)
            b.clicked.connect(lambda _on=False: run())
            row.addWidget(b)
            return b
        self.match_btn = button(
            "Update plan to match workspace", "The plan then names the "
            "integrator and the reviewers you have here",
            desk.match_workspace)
        self.settings_btn = button(
            "Open workspace settings", "Change the workspace yourself",
            desk.open_settings)
        self.make_btn = button(
            "Make Integrator…", "Pick the agent that ships this workspace's "
            "work", self._make)
        row.addStretch(1)
        self.hide()

    def refresh(self, wanted: bool = True) -> None:
        gap = self.desk.integrator_gap() if wanted else None
        self.setVisible(gap is not None)
        if gap is None:
            return
        plan, got, _agent, _reviewers = gap
        want = plan.integrator
        self.cells[1, 1].setText(profile_label(plan, want.agent))
        self.cells[2, 1].setText(", ".join(profile_label(plan, r)
                                           for r in want.reviewers))
        self.cells[1, 2].setText("Nobody yet" if got is None else (
            f"{got.name}: " + collaborators.label(
                {"provider": got.provider, "model": got.model,
                 "effort": got.effort})))
        self.cells[2, 2].setText("" if got is None else ", ".join(
            reviewers.label(r) for r in got.reviewers))
        self.match_btn.setVisible(got is not None)
        self.settings_btn.setVisible(got is not None)
        self.make_btn.setVisible(got is None)

    def _make(self) -> None:
        desk = self.desk
        agents = desk.can_lead()
        if not agents:
            desk._say("No agent here can ship a plan. Open a Claude or "
                      "Codex agent, then make it the integrator.")
            return
        menu = QMenu(self)
        for a in agents:
            menu.addAction(a.spec.name, lambda _c=False, i=a.id: self._made(i))
        menu.exec(self.make_btn.mapToGlobal(
            self.make_btn.rect().bottomLeft()))

    def _made(self, agent_id: str) -> None:
        win, ws_id = self.desk.win, self.desk.ws_id
        agent = win.manager.agent(ws_id, agent_id)
        if agent is not None and not win.manager.is_integrator(agent):
            win._toggle_integrator(ws_id, agent)
            self.desk.changed.emit()


class NewPlanDialog(QDialog):
    """What the user wants, and who interviews them about it: the
    workspace's Planner when there is one, or any other agent the user
    picks."""

    @perf_section("dialog")
    def __init__(self, desk: Desk, parent=None):
        super().__init__(parent)
        self.desk = desk
        self.setObjectName("PlanNew")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle("New plan")
        self.resize(620, 420)
        box = QVBoxLayout(self)
        box.setSpacing(8)
        box.addWidget(_text_label(
            "Say what you want in a few words. The agent reads the project, "
            "asks you about what matters and writes the plan. It builds "
            "nothing.", self))
        self.goal = QPlainTextEdit(desk.goal, self)
        self.goal.setPlaceholderText("What do you want to build?")
        self.goal.setTabChangesFocus(True)
        self.goal.setAccessibleName("What do you want to build?")
        self.goal.textChanged.connect(self._keep)
        box.addWidget(self.goal, 1)
        row = QHBoxLayout()
        row.addWidget(_text_label("Planning agent", self))
        self.agents = QComboBox(self)
        self.agents.setAccessibleName("Planning agent")
        self.planner = desk.win.manager.planner(desk.ws_id)
        for a in desk.planners():
            self.agents.addItem(
                f"{a.spec.name} ({cli_name(a.spec.provider)})"
                + (", the Planner" if a is self.planner else ""), a.id)
        self.agents.currentIndexChanged.connect(lambda _i: self._picked())
        row.addWidget(self.agents, 1)
        self.new_agent = QPushButton("New agent…", self)
        self.new_agent.setAutoDefault(False)
        self.new_agent.setToolTip("Open an agent for this first. What you "
                                  "typed here stays.")
        self.new_agent.clicked.connect(self._new_agent)
        row.addWidget(self.new_agent)
        box.addLayout(row)
        crew = QHBoxLayout()
        self.crew = _text_label("", self)
        crew.addWidget(self.crew, 1)
        self.crew_btn = QPushButton("Collaborators…", self)
        self.crew_btn.setAutoDefault(False)
        self.crew_btn.setToolTip("Which models check the draft once you "
                                 "confirmed it in the chat")
        self.crew_btn.clicked.connect(self._collaborators)
        crew.addWidget(self.crew_btn)
        box.addLayout(crew)
        self.problem = _text_label("", self)
        self.problem.setObjectName("PlanNote")
        box.addWidget(self.problem)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel,
                                   parent=self)
        self.send = buttons.addButton("Send to agent",
                                      QDialogButtonBox.ButtonRole.ActionRole)
        self.send.clicked.connect(self._send)
        self.copy_btn = _copy_button(
            buttons, lambda: plan_interview.planning_brief(desk.goal))
        self.copy_btn.setText("Copy planning instructions")
        self.copy_btn.setToolTip("Paste them into any agent, in AI Hive or "
                                 "elsewhere")
        buttons.rejected.connect(self.reject)
        box.addWidget(buttons)
        none = not self.agents.count()
        self.agents.setEnabled(not none)
        self.send.setEnabled(not none)
        self._picked()
        if none:
            self._tell("No agent here is free to plan. Open one with New "
                       "agent, or copy the instructions.")

    def _keep(self) -> None:
        self.desk.goal = self.goal.toPlainText()

    def _to_planner(self) -> bool:
        return (self.planner is not None
                and self.agents.currentData() == self.planner.id)

    def _picked(self) -> None:
        """The Planner gets the draft's files and its advice in AI Hive. Any
        other agent writes a file the user imports."""
        planning = self.desk.win.planning
        mine = self._to_planner()
        self.crew.setVisible(mine)
        self.crew_btn.setVisible(mine)
        if mine:
            ws = self.desk.win.manager.workspace(self.desk.ws_id)
            own = planning.overrides.get(ws.id)
            self.crew.setText("Collaborators: " + collaborators.summary(
                planning.rows(ws) if own is None else own))
        why = planning.unavailable(self.planner) if mine else ""
        self._tell(f"{why} Send it once that is over, or pick another agent "
                   "for this plan." if why else "")

    def _collaborators(self, _on=False) -> None:
        self.desk.win.planning.edit_collaborators(
            self.desk.ws_id, self, next_plan=True)
        self._picked()

    def _tell(self, text: str) -> None:
        self.problem.setText(text)
        self.problem.setVisible(bool(text))

    def _send(self, _on=False) -> None:
        desk = self.desk
        agent = desk.win.manager.agent(desk.ws_id, self.agents.currentData())
        why = ("That agent was closed." if agent is None else
               desk.win.planning.begin(desk.ws_id, agent, desk.goal)
               if self._to_planner() else desk.send_brief(agent))
        if why:
            self._tell(why)
            return
        self.accept()
        desk.win._reveal_agent(desk.ws_id, agent.id)

    def _new_agent(self, _on=False) -> None:
        self.reject()
        # after this dialog is gone: the next one is modal too
        QTimer.singleShot(0, self.desk, lambda: self.desk.win.
                          _on_add_terminal_clicked(self.desk.ws_id))
