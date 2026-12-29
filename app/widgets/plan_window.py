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

THE PLANNER (planning.py) is the agent New plan goes to once the workspace
has one: it gets exact file paths, and its final file comes in here through
the same import as any other. Without one, any agent can be asked.

THE RUN IS NOT THE WINDOW'S. A Desk belongs to Plans, which belongs to the
main window, so a run goes on with its window closed and its workspace hidden.
A Desk is made when somebody needs it: the user opens the window, or the
session came back with a plan. That second case waits for the first tick, a
second after launch: loading a run saves the session, and a save before the
agents are started again would record them as stopped.

ONLY THE USER ACTS. Every way to approve, start or change a plan begins at a
click in this file. Importing a file, or writing one, changes nothing but the
text that is shown. No bridge op reaches any of it.

THE FILE AND THE RUN. `Desk.plan` is the user's latest plan. A run holds the
revision that was approved, so a file imported meanwhile is a proposal: with
the plan paused, Review changes shows the diff, and approving it is the ADOPT.

CHECKS ask Git, the CLIs' settings and GitHub on the GUI thread, a second or
so. They run when the user opens, imports, approves or presses something,
never on a timer.
"""

from __future__ import annotations

import difflib
import os
import time
from contextlib import contextmanager

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QSyntaxHighlighter, QTextDocument
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDialog,
                               QDialogButtonBox, QFileDialog, QFrame,
                               QGridLayout, QHBoxLayout, QLabel, QMenu,
                               QPlainTextEdit,
                               QPushButton, QScrollArea, QTextBrowser,
                               QVBoxLayout, QWidget)

from .. import auto_ship, plan_contracts as pc
from .. import (collaborators, plan_check, plan_interview, plan_preflight,
                plan_report, plans, providers, reviewers)
from ..perf_sections import perf_section
from ..ui_theme import Palette
from .plan_board import PlanBoard, cli_name, profile_label, task_title
from .plan_runtime import PlanRuntime
from .window_toggle import bring_up, close_if_open, close_on_keys

TICK_MS = 1000
GOING = (pc.RUNNING, pc.PAUSED)

HEADER_TIP = ("Plans: write a job down in stages and let a team of agents "
              "work through it, one merge per stage.")
INTRO = (
    "A plan is one Markdown file: stages, the tasks in each stage, and which "
    "agent does and reviews each task. AI Hive opens an agent in its own "
    "lane for every task, and asks your integrator to merge a stage before "
    "the next one starts.\n\n"
    "1. New plan gives an agent the instructions to interview you and write "
    "the file.\n"
    "2. Import plan shows the file here. Nothing starts.\n"
    "3. Read and approve it. Start stays off until every check passes.")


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

    def open_file(self, ws_id: str, path: str, parent) -> None:
        """The Planner's final file, by the user's Open in Plans: the same
        import as Import plan. A file with problems stays where it is."""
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
        """Update plan to match workspace: a new revision, not approved."""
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
        else:
            self.take(changed.plan, "The plan now names this workspace's "
                      "integrator and its reviewers. Read and approve this "
                      "version before you start it.")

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
        """The agents Make Integrator is offered for."""
        ws = self.win.manager.workspace(self.ws_id)
        return [a for a in (ws.agents if ws else ())
                if a.spec.provider == "claude" and a.is_pty
                and not self.win.manager.is_planner(a)]

    def take(self, plan, message: str = "") -> None:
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
        self.check_shown()

    def review(self, parent) -> None:
        """Read and approve, or Review changes while a plan is paused."""
        if self.plan is None:
            return
        self._approve(self.plan, parent)

    def _approve(self, plan, parent) -> None:
        adopt = self.going()
        base = self.run.plan if adopt else self.approved
        with _busy():
            rows = self._terms(plan)
        if ApproveDialog(plan, base, rows, adopt, parent).exec() \
                != QDialog.DialogCode.Accepted:
            return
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

    def _terms(self, plan) -> list:
        """(name, text) rows of what approving `plan` allows."""
        caps = self.dispatcher.capabilities(plan)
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
            ("Tasks", "\n".join(
                f"{task_title(t.id)}: {profile_label(plan, t.agent)}, "
                "reviewed by " + ", ".join(profile_label(plan, r)
                                           for r in t.reviewers)
                for t in plan.tasks)),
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
                     "you start." if ws and auto_ship.is_on(ws.auto_ship)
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
                       plans.assignment(plan, intent.task), parent).exec()
        elif intent.kind == pc.SET_REVIEWERS:
            got = plans.with_reviewers(plan, intent.task, intent.reviewers)
            if got.errors:
                self._say(got.errors[0].message)
            elif self.going():
                self._approve(got.plan, parent)
            else:
                self.take(got.plan, "The reviewers changed, so read and "
                          "approve this version before you start it.")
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
        self.import_btn = button(
            "Import plan…", "Show a plan file here. Nothing starts.",
            lambda: desk.import_file(self))
        self.validate_btn = button(
            "Validate plan…", "Check a plan file without importing it",
            lambda: desk.validate_file(self))
        self.brief_btn = button(
            "Copy collaboration brief", "Instructions for a second model to look "
            "for open choices in this plan", self._copy_brief)
        row.addStretch(1)
        self.report_btn = button(
            "Report…", "Results, pull requests, reviews and what is left",
            self._report)
        self.check_btn = button(
            "Check again", "Look again at everything the plan needs",
            desk.check)
        self.approve_btn = button("Read and approve…", "",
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
        self.strip.refresh()
        self.intro.setVisible(plan is None)
        self.board.setVisible(plan is not None)
        if plan is not None:
            self.board.show_plan(plan, d.readiness, run)
        going, proposed = d.going(), d.proposed()
        self.brief_btn.setVisible(plan is not None
                                  and (run is None or proposed))
        self.report_btn.setVisible(d.run is not None)
        self.check_btn.setVisible(plan is not None and (
            run is None or run.status == pc.PAUSED))
        self.approve_btn.setVisible(plan is not None
                                    and (run is None or proposed))
        self.approve_btn.setText("Review changes…" if proposed
                                 else "Read and approve…")
        why = ("" if plan is None else
               "The plan is still a draft. Set state to final in the file, "
               "then import it again." if d.plan is not None
               and d.plan.state != plans.FINAL else
               "Pause the plan first." if going
               and run.status != pc.PAUSED else "")
        self.approve_btn.setEnabled(not why)
        self.approve_btn.setToolTip(why or (
            "See what changed, and go on with this version" if proposed else
            "Read the plan and what it is allowed to do"))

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
    """Text to read or copy."""

    @perf_section("dialog")
    def __init__(self, title: str, intro: str, text: str, parent=None):
        super().__init__(parent)
        self.setObjectName("PlanText")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle(title)
        self.resize(720, 560)
        box = QVBoxLayout(self)
        box.setSpacing(8)
        box.addWidget(_text_label(intro, self))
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
        self.view = QTextBrowser(self)
        self.view.setOpenExternalLinks(True)
        self.view.setAccessibleName("Plan report")
        self.view.document().setMarkdown(
            self.markdown,
            QTextDocument.MarkdownFeature.MarkdownDialectGitHub
            | QTextDocument.MarkdownFeature.MarkdownNoHTML)
        box.addWidget(self.view, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close,
                                   parent=self)
        self.copy_btn = _copy_button(buttons, lambda: self.markdown)
        buttons.rejected.connect(self.reject)
        box.addWidget(buttons)


class _DiffColors(QSyntaxHighlighter):
    on = True

    def highlightBlock(self, text: str) -> None:
        ink = {"+": Palette.GREEN, "-": Palette.RED,
               "@": Palette.TEXT_DIM}.get(text[:1])
        if self.on and ink:
            self.setFormat(0, len(text), QColor(ink))


def changes(old, new) -> str:
    """What `new` changes in `old`, as a unified diff without file names."""
    return "\n".join(list(difflib.unified_diff(
        old.source.split("\n"), new.source.split("\n"), lineterm=""))[2:])


class ApproveDialog(QDialog):
    """The whole plan, or what changed in it since `base`, over what
    approving it allows. The only place a plan gets approved."""

    @perf_section("dialog")
    def __init__(self, plan, base, terms: list, adopt: bool, parent=None):
        super().__init__(parent)
        self.setObjectName("PlanApprove")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle("Review changes" if adopt
                            else "Read and approve")
        self.resize(860, 760)
        self.plan = plan
        self.diff = changes(base, plan) if base is not None else ""
        box = QVBoxLayout(self)
        box.setSpacing(8)
        box.addWidget(_text_label(
            "The paused plan goes on with this version once you resume it. "
            "What is merged or already started can't change." if adopt else
            "Approving starts nothing. Start is a button of its own.", self))
        # a plan of many tasks must leave the text below room
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        body = QWidget(scroll)
        body.setObjectName("SyncBody")      # the theme's see-through one
        grid = QGridLayout(body)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(5)
        grid.setColumnStretch(1, 1)
        for i, (name, text) in enumerate(terms):
            key = _text_label(name, body)
            key.setWordWrap(False)
            grid.addWidget(key, i, 0, Qt.AlignmentFlag.AlignTop)
            grid.addWidget(_text_label(text, body), i, 1)
        scroll.setWidget(body)
        self.terms = body
        box.addWidget(scroll, 1)
        self.only = QCheckBox("Show only what changed since the version you "
                              "approved", self)
        self.only.setChecked(bool(self.diff))
        self.only.setVisible(bool(self.diff))
        self.only.toggled.connect(self._show)
        box.addWidget(self.only)
        self.text = QPlainTextEdit(self)
        self.text.setReadOnly(True)
        self.text.setAccessibleName("The plan")
        self._colors = _DiffColors(self.text.document())
        box.addWidget(self.text, 2)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel,
                                   parent=self)
        self.approve = buttons.addButton(
            "Approve", QDialogButtonBox.ButtonRole.AcceptRole)
        self.approve.setAutoDefault(False)
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setDefault(True)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        box.addWidget(buttons)
        self._show()

    def _show(self, *_a) -> None:
        self._colors.on = self.only.isChecked()
        self.text.setPlainText(self.diff if self.only.isChecked()
                               else self.plan.source)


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
            "Update plan to match workspace", "A new version of the plan, "
            "which you read and approve again", desk.match_workspace)
        self.settings_btn = button(
            "Open workspace settings", "Change the workspace yourself",
            desk.open_settings)
        self.make_btn = button(
            "Make Integrator…", "Pick the agent that ships this workspace's "
            "work", self._make)
        row.addStretch(1)
        self.hide()

    def refresh(self) -> None:
        gap = self.desk.integrator_gap()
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
            desk._say("No agent here can be the integrator. Open a Claude "
                      "agent, then make it the integrator.")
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
            "asks you about every open choice and writes the plan file. It "
            "builds nothing.", self))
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
        self.crew_btn.setToolTip("Which models may advise on the draft. "
                                 "Nothing is sent until you ask them.")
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
                ws.collaborators if own is None else own))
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
