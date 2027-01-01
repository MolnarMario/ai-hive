"""Hive Plans in the app, end to end. Role G's module.

A real window on a real repository with an origin in a temp folder. Every
agent's child is a stub: the test commits, reviews and merges what the agents
would have. What this PC can do (`HiveDispatcher.capabilities`) is given, so
nothing asks GitHub or a CLI. test_plan_e_capabilities covers that part.
"""

from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from .event_waits import BOX, _flag
from .harness import check, outside_git, pump
from .lanes import _commit
from .plan_e import CODEX, OPUS, PLAN, _hive, _land, _reviewed, _swap


def test_plan_g_contract():
    """The published parts fit together by the types they name."""
    from app import plan_contracts as pc
    owners = {}
    for i in pc.INTERFACES:
        owners.setdefault(i.module, set()).add(i.role)
    check("plans: every module has one owner",
          all(len(roles) == 1 for roles in owners.values()), owners)
    plan, _caps, ready = pc.example_preflight()[0]
    check("plans: the example goes from file to a started run",
          ready.allows(plan) and pc.example_ready_run().plan == plan
          and pc.example_advance()[3].state.plan == plan)


ASK = "Ship the finished lanes"


class _App:
    """The window under test. `restart` closes it and opens a new one on the
    same session file."""

    def __init__(self, h, caps):
        self.r, self.pc, self.caps = h.r, h.pc, caps
        self.ws_id, self.first = h.ws.id, h.win
        self.names = {"lead": h.lead.spec.uid, "other": h.other.spec.uid}
        self.log = {}           # agent uid -> what was ever typed into it
        self._take(h.win)
        for a in (h.lead, h.other):
            self.seat(a)

    def _take(self, win):
        self.win = win
        # only the test itself ticks, polls and saves
        for timer in (win._save_timer, win._schedule_timer):
            timer.stop()
        win._sync_schedule_timer = lambda: None
        win._refresh_idle_lanes = lambda *_a: None
        win.plans._timer.setInterval(10 ** 9)
        self.audits = []
        real = win._store_audit
        win._store_audit = lambda line: (self.audits.append(line),
                                         real(line))[1]

    @property
    def page(self):
        return self.win._pages[self.ws_id]

    @property
    def desk(self):
        return self.win.plans.desk(self.ws_id)

    @property
    def window(self):
        return self.win.plans.windows.get(self.ws_id)

    @property
    def run(self):
        return self.desk.run

    @property
    def agents(self):
        return self.win.manager.workspace(self.ws_id).agents

    def agent(self, name):
        uid = self.names.get(name)
        if uid is None:
            ref = self.run.task(name).agent
            uid = ref.uid if ref else ""
        return next((a for a in self.agents if a.spec.uid == uid), None)

    def seat(self, a):
        """Its child is up, at an empty prompt."""
        writes = self.log.setdefault(a.spec.uid, [])
        w = a.worker
        w.is_running = lambda: True
        w.write = lambda data: (writes.append(data), True)[1]
        a._prompt_ready = True
        self.rest(a)
        return a

    def typed(self, a):
        return "".join(self.log.get(a.spec.uid, ()))

    def rest(self, a):
        a._busy = False
        a._close_awaited_turn()
        self.win._card_for_agent(a.id).terminal.feed(BOX)

    def enter(self, a):
        """The CLI draws the text, so its Enter goes in."""
        from app import terminal_agent as ta
        a._on_pty_output("", "[Pasted text #1 +20 lines]")
        pump(ta.TASK_SUBMIT_MS + 150)
        self.rest(a)

    def tick(self, reads=1, times=3):
        """plan_e's: `times` seconds, a lane poll in the first `reads`."""
        for n in range(times):
            if n < reads:
                self.win.lane_service.poll()
                self.win.lane_service.drain()
            self.desk.runtime._held.clear()
            self.win.plans.tick()
            for _q in range(3):
                self.win.lane_ops.drain()

    def begin(self, *tasks):
        """Seat the tasks' new agents and let each get its assignment."""
        for t in tasks:
            self.seat(self.agent(t))
        self.deliver(*tasks)

    def deliver(self, *tasks):
        """Each agent gets its assignment, then its Enter. A box that can't be
        read yet holds the text for another second (under load a restored
        card is laid out late), and an echo drawn before the text went in
        would release no Enter."""
        agents = [self.agent(t) for t in tasks]
        was = [len(self.typed(a)) for a in agents]
        for _n in range(6):
            held = [a for a, n in zip(agents, was)
                    if len(self.typed(a)) == n]
            if not held:
                break
            for a in held:
                self.rest(a)
            self.tick(0, 1)
        for a in agents:
            self.enter(a)

    def finish(self, task, *ran):
        a = self.agent(task)
        self.rest(a)
        _commit(a.spec.lane["root"], f"{task}.txt", task)
        _flag(a.spec.lane["root"])
        _reviewed(a.spec.lane["root"], *ran)

    def until(self, seen, most=6):
        """Seconds with a lane poll each, no more of them than it takes."""
        for _n in range(most):
            if seen():
                break
            self.tick(1, 1)

    def ship(self, *tasks):
        """The integrator, asked, merges these tasks. What it was asked."""
        lead, stage = self.agent("lead"), self.run.current().number
        self.rest(lead)
        was = self.typed(lead).count(ASK)
        self.until(lambda: self.typed(lead).count(ASK) > was)
        ask = self.typed(lead).split(ASK)[-1]
        self.enter(lead)
        _land(self, *map(self.agent, tasks))
        self.until(lambda: self.run.stage(stage).status
                   == self.pc.S_MERGED)
        self.tick(0, 1)         # the next stage's agents
        return ask

    def held(self):
        return [(b.kind, b.task) for b in self.run.blockers]

    def button(self):
        return self.page.plans_btn.property("plan") or ""

    def restart(self, crash=False):
        """`crash`: the session file stays as it is at this moment."""
        from app.session_store import SessionStore
        from main import create_main_window
        path = self.r.tmp / "s.json"
        if not crash:
            assert self.win._save_now()
        disk = path.read_bytes()
        self.win.close()
        self.win.lane_ops.drain()
        path.write_bytes(disk)
        self._take(create_main_window(SessionStore(path=path)))
        self.win.show()
        for a in self.agents:
            self.seat(a)
        self.win._sync_lane_service()


@contextmanager
def _app(prefix):
    from app import plan_contracts as pc
    from app import plan_dispatch
    plan = pc.example_plan()
    caps = SimpleNamespace(more={}, asked=0)

    def capabilities(_self, p):
        caps.asked += 1
        good = pc.example_capabilities(p)
        good = replace(good, providers=tuple(
            replace(c, models=c.models + (pc.ModelCapability(
                "gpt-6.3-astra", ("high",)),)) if c.provider == "openai"
            else c for c in good.providers))
        return replace(good, agents_open=2, **caps.more)
    with _hive(prefix) as h, _swap(
            (plan_dispatch.HiveDispatcher, "capabilities", capabilities)):
        h.win.manager.set_workspace_reviewers(
            h.ws.id, "integrator",
            plan.reviewer_list(plan.integrator.reviewers))
        # Claude's folder is there, so a conversation it never wrote is one
        # nobody typed in
        (Path.home() / ".claude").mkdir(exist_ok=True)
        app = _App(h, caps)
        try:
            yield app
        finally:
            if app.win is not app.first:
                app.win.close()
                app.win.lane_ops.drain()


@contextmanager
def _dialogs(answer=True):
    """Every dialog of the plan window is answered at once. Yields them."""
    from app.widgets import plan_window as pw
    seen = []

    def run(dialog):
        seen.append(dialog)
        return pw.QDialog.DialogCode(1 if answer else 0)
    with _swap(*((cls, "exec", run) for cls in (
            pw.TextDialog, pw.ApproveDialog, pw.ReportDialog))):
        yield seen


def _import(app, text, name="plan.md"):
    from app.widgets import plan_window as pw
    path = app.r.tmp / name
    path.write_text(text, encoding="utf-8", newline="\n")
    with _swap((pw.QFileDialog, "getOpenFileName",
                staticmethod(lambda *_a, **_k: (str(path), "")))):
        app.window.import_act.trigger()


@outside_git()
def test_plan_g_window():
    """From the header button to a plan that may start: importing has no
    side effect, only the user approves, and Start is off until every check
    passes."""
    from PySide6.QtWidgets import QApplication
    from app import plan_contracts as pc
    from app import plan_interview
    from app.widgets import plan_window as pw
    text = pc.EXAMPLE_PLAN
    with _app("ai-hive-plan-g-window-") as app:
        win, page = app.win, app.page
        check("plan window: Plans sits beside Reviewers in the header",
              page.lanes_box.layout().indexOf(page.plans_btn)
              == page.lanes_box.layout().indexOf(page.reviewers_btn) + 1
              and "Plans" in page.plans_btn.toolTip())
        page.plans_btn.click()
        w = app.window
        check("plan window: the button opens it, with a way to begin",
              w.isVisible() and w.intro.isVisible()
              and not w.board.isVisible() and w.new_btn.isEnabled())
        page.plans_btn.click()
        check("plan window: ...and closes it", not w.isVisible())
        page.plans_btn.click()

        # New plan
        desk = app.desk
        other = app.agent("other")
        check("plan window: the integrator is no planning agent",
              [a.spec.name for a in desk.planners()] == ["Other"])
        dialog = pw.NewPlanDialog(desk, w)
        dialog.goal.setPlainText("Search my chats")
        dialog.copy_btn.click()
        brief = plan_interview.planning_brief("Search my chats")
        check("plan window: the planning instructions can be copied",
              QApplication.clipboard().text() == brief
              and "Search my chats" in brief)
        other._busy = True
        dialog._send()
        check("plan window: a busy agent is left alone, and said",
              app.typed(other) == "" and not dialog.result()
              and "Other" in dialog.problem.text(), dialog.problem.text())
        other._busy = False
        done = []
        dialog.accepted.connect(lambda: done.append(1))
        dialog._send()
        app.enter(other)
        check("plan window: a free one gets them, once",
              app.typed(other).count("Search my chats") == 1
              and done == [1])

        # Import
        with _dialogs() as seen:
            _import(app, text.replace("- agent: build", "- agent: ghost", 1))
        check("plan window: a broken file is refused with its lines",
              len(seen) == 1 and "ghost" in seen[0].text.toPlainText()
              and "line" in seen[0].text.toPlainText().lower()
              and desk.plan is None and w.intro.isVisible(),
              [d.text.toPlainText() for d in seen])
        _import(app, text)
        plan = desk.plan
        check("plan window: importing shows the plan and does nothing else",
              plan is not None and plan.source == pc.example_plan().source
              and w.page.isVisible() and not w.board.isVisible()
              and desk.run is None
              and len(app.agents) == 2 and app.button() == ""
              and desk.store.load(app.ws_id).approved == "")
        start = w.board.start_btn
        check("plan window: not approved, no Start", not start.isEnabled())
        app.win.plans.tick()
        desk.act(pc.UserIntent(pc.START))
        check("plan window: ...not even when asked for", desk.run is None
              and desk.message, desk.message)
        w.brief_act.trigger()
        check("plan window: a second model's brief carries the plan",
              "### Task search-api" in QApplication.clipboard().text())

        # the page, and Confirm
        said = w.reader.view.toPlainText()
        check("plan window: the plan opens as a page, not as a file",
              all(x in said for x in (
                  plan.title, "Stage 1: Foundation", "Search api",
                  "Done when")) and "##" not in said and "- agent:" not in said
              and "**" not in said, said[:400])
        check("plan window: ...with branch, agents, limits, reviewers, usage, "
              "permissions and Auto-ship",
              all(x in said for x in (
                  "merges into main by itself", "6 in all", "Up to 3 at once",
                  "Claude Opus 5.6 (high), Codex GPT-6.2-Sol (high)",
                  "Codex: 80% left", "without asking you",
                  "Off in this workspace")), said)
        check("plan window: nothing is confirmed before the click",
              desk.store.load(app.ws_id).approved == ""
              and not start.isEnabled() and w.confirm_btn.isEnabled())
        w.read_btn.click()
        check("plan window: the board can be seen before that",
              w.board.isVisible() and not w.page.isVisible()
              and desk.store.load(app.ws_id).approved == "")
        w.read_btn.click()
        app.caps.more = {"stays_awake": pc.Check(False, "This PC may sleep.")}
        w.confirm_btn.click()
        check("plan window: confirming goes on to the board",
              w.board.isVisible() and not w.confirm_btn.isVisible()
              and w.read_btn.text() == "Read plan")
        check("plan window: confirmed, but a failed check keeps Start off",
              desk.store.load(app.ws_id).approved == plan.revision
              and not start.isEnabled() and desk.run is None
              and any("sleep" in f.message for f in desk.readiness.blockers))
        app.caps.more = {}
        asked = app.caps.asked
        for _n in range(3):
            app.win.plans.tick()
        check("plan window: the checks never run on a timer",
              app.caps.asked == asked)
        w.check_btn.click()
        check("plan window: Check again turns Start on, and starts nothing",
              start.isEnabled() and desk.run is None
              and len(app.agents) == 2)
        _import(app, text.replace("newest first", "oldest first"))
        check("plan window: another file is not approved by that",
              not start.isEnabled() and desk.run is None)
        changed = w.reader.text.toPlainText()
        check("plan window: its page can show only what changed",
              w.page.isVisible() and w.reader.only.isVisible()
              and "oldest first" in changed
              and "### Task index-cache" not in changed, changed)
        _import(app, text.replace("state: final", "state: draft"))
        check("plan window: a draft can't be approved",
              not w.confirm_btn.isEnabled()
              and "draft" in w.confirm_btn.toolTip())

        app.restart()
        check("plan window: the file is there after a restart, unstarted",
              app.desk.plan is not None and app.desk.run is None
              and len(app.agents) == 2)
        app.win.manager.remove_workspace(app.ws_id)
        pump(20)
        check("plan window: a deleted workspace takes its plan along",
              app.win.plans.desks == {} and app.win.plans.windows == {})


@outside_git()
def test_plan_g_end_to_end():
    """The fixture plan from Start to its report: three stages and six tasks
    on Codex and Claude agents, a review that is not finished, a question, a
    restart, and a lane of the user's own that merges meanwhile."""
    from app import plan_dispatch
    from app import plan_contracts as pc
    with _app("ai-hive-plan-g-run-") as app:
        plan = pc.example_plan()
        app.page.plans_btn.click()
        _import(app, pc.EXAMPLE_PLAN)
        app.window.confirm_btn.click()
        app.window.board.start_btn.click()
        check("plan e2e: Start is the user's click on the board",
              app.run is not None and app.run.status == pc.RUNNING
              and app.button() == "running"
              and app.win.plans._timer.isActive()
              and any(x.startswith("PLAN-START") or "PLAN-CLICK" in x
                      for x in app.audits), app.desk.message)
        app.tick(0, 1)
        api = app.agent("search-api")
        check("plan e2e: stage 1 opens its one agent in a lane of its own",
              api is not None and len(app.agents) == 3
              and api.spec.provider == "openai"
              and Path(api.spec.lane["root"]).is_dir()
              and app.desk.going(), app.run.actions)
        app.begin("search-api")
        check("plan e2e: ...and it gets its assignment, once",
              app.typed(api).count("## Goal") == 1
              and "Expose search(workspace_id, query)" in app.typed(api))

        # the window is only a view of it
        app.page.plans_btn.click()
        check("plan e2e: the run goes on with its window closed",
              not app.window.isVisible() and app.win.plans._timer.isActive())

        # finished without its reviewer
        app.finish("search-api", CODEX)
        app.tick(1, 3)
        with _swap((plan_dispatch, "IDLE_S", 0.0)):
            api._last_submit_ts = api._last_work_ts = 0.0
            app.tick(0, 1)
            check("plan e2e: a review that did not finish holds the stage",
                  app.held() == [(pc.B_REVIEW, "search-api")]
                  and app.button() == "held"
                  and "On hold" in app.page.plans_btn.toolTip()
                  and ASK not in app.typed(
                      app.agent("lead")), app.held())
        _reviewed(api.spec.lane["root"], CODEX, OPUS)
        other = app.agent("other")
        _land(app, other)       # the user's own lane, merged meanwhile
        ask = app.ship("search-api")
        check("plan e2e: reviewed, it ships, and only it",
              api.spec.lane["branch"] in ask
              and other.spec.lane["branch"] not in ask
              and app.run.stage(1).status == pc.S_MERGED, app.run.stage(1))

        # stage 2: three agents at once, on what is merged
        two = ("search-panel", "filters", "index-cache")
        check("plan e2e: stage 2 opens three agents on the merged work",
              len(app.agents) == 6 and all(
                  (Path(app.agent(t).spec.lane["root"])
                   / "search-api.txt").exists() for t in two),
              app.run.actions)
        app.begin(*two)
        check("plan e2e: each of the three gets its own task",
              all(f"the task {t}" in app.typed(app.agent(t)) for t in two))

        # a question
        panel = app.agent("search-panel")
        panel.set_turn_waiting(True)
        app.tick(0, 1)
        check("plan e2e: an agent's question holds the plan and names it",
              (pc.B_QUESTION, "search-panel") in app.held()
              and app.button() == "held", app.held())
        panel.set_turn_waiting(False)
        app.tick(0, 1)
        check("plan e2e: ...until it is over", app.held() == []
              and app.button() == "running", app.run.blockers)

        app.finish("search-panel")
        app.finish("filters")
        app.until(lambda: all(app.run.task(t).commit
                              for t in ("search-panel", "filters")))
        app.tick(0, 1)
        check("plan e2e: two of three done ship nothing",
              app.typed(app.agent("lead")).count(ASK) == 1)
        app.finish("index-cache")
        ask = app.ship(*two)
        check("plan e2e: the three go in one request",
              all(app.agent(t).spec.lane["branch"] in ask for t in two)
              and app.run.stage(2).status == pc.S_MERGED, app.run.stage(2))

        # AI Hive is closed and opened again, with two agents at work
        three = ("integration-tests", "help-and-shortcuts")
        app.begin(*three)
        app.restart()
        check("plan e2e: nothing of the plan runs before the first tick",
              app.win.plans.desks == {} and app.win.plans._timer.isActive())
        app.tick(1, 2)
        check("plan e2e: a restart sends nothing twice",
              all(app.typed(app.agent(t)).count("## Goal") == 1
                  for t in three) and app.held() == [],
              (app.run.blockers, app.run.actions[-3:]))
        for t in three:
            app.finish(t)
        app.ship(*three)
        kinds = [x.state for x in app.run.actions
                 if x.action.kind == pc.SHIP_STAGE]
        check("plan e2e: finished, with one merge asked per stage",
              app.run.status == pc.FINISHED and kinds == [pc.DONE] * 3
              and app.run.plan == plan, (app.run.status, app.run.blockers))
        check("plan e2e: the timer stops with it",
              not app.win.plans._timer.isActive() and app.button() == "")
        check("plan e2e: the user's own lane got not one key",
              app.typed(app.agent("other")) == "")

        app.page.plans_btn.click()
        with _dialogs() as seen:
            app.window.report_btn.click()
        report = seen[0].markdown
        check("plan e2e: the report has the tasks and pull requests",
              all(t.id in report for t in plan.tasks) and "#7" in report
              and "Finished" in report, report)
        check("plan e2e: a finished plan is shown, not offered again",
              app.window.board.run is app.run
              and not app.window.board.start_btn.isVisible())
        _import(app, pc.EXAMPLE_PLAN.replace("newest first", "by name"))
        check("plan e2e: the next plan starts over, unapproved",
              app.window.board.run is None
              and not app.window.board.start_btn.isEnabled())


@outside_git()
def test_plan_g_crash():
    """AI Hive dies between typing three assignments and their Enters. What a
    conversation settles goes on by itself, exactly once. What nobody can
    tell is the user's to say."""
    from app import plan_contracts as pc
    text = PLAN.replace("## Stage 2 - Tools\n- pass: Both tools work.\n\n",
                        "").replace("parallel: 2", "parallel: 3")
    head, last = text.split("### Task filters")
    text = head + "### Task filters" + last.replace("agent: lead",
                                                    "agent: build", 1)
    three = ("api", "panel", "filters")
    with _app("ai-hive-plan-g-crash-") as app:
        app.page.plans_btn.click()
        _import(app, text)
        app.win.manager.set_workspace_reviewers(
            app.ws_id, "integrator", app.desk.plan.reviewer_list(("build",)))
        app.window.confirm_btn.click()
        app.window.board.start_btn.click()
        app.tick(0, 1)
        for t in three:
            app.seat(app.agent(t))
        app.tick(0, 1)
        check("plan crash: each delivery is on disk as begun",
              all(app.run.record(pc.action_id(
                  app.run.run_id, pc.SEND_TASK, t)).state == pc.STARTED
                  and "## Goal" in app.typed(app.agent(t)) for t in three),
              app.run.actions)
        app.log.clear()
        app.restart(crash=True)
        app.page.plans_btn.click()
        app.win.plans.tick()
        check("plan crash: the run is back, with the agents it had",
              app.run.status == pc.RUNNING and len(app.agents) == 5
              and all(map(app.agent, three)))
        check("plan crash: only what nobody can tell is asked",
              app.held() == [(pc.B_ACTION, "filters")]
              and app.button() == "held", app.run.blockers)
        next(b for b in app.window.board.notice_buttons
             if b.text() == "It did happen").click()
        pump(50)
        app.deliver("api", "panel")
        app.tick(0, 1)
        check("plan crash: the others get their assignment again, once, and "
              "the user's word is enough for the third",
              [app.typed(app.agent(t)).count("## Goal") for t in three]
              == [1, 1, 0],
              [app.typed(app.agent(t)).count("## Goal") for t in three])
        check("plan crash: ...and all three are at work",
              app.held() == [] and app.button() == "running"
              and all(app.run.task(t).status == pc.T_WORKING for t in three),
              app.run.actions)


@outside_git()
def test_plan_g_changes():
    """A running plan stays as approved: a new file is a proposal, taken
    over only paused, after its diff. And what a plan's workspace refuses."""
    from app import plan_contracts as pc
    from app import plans
    from app.widgets import plan_window as pw
    with _app("ai-hive-plan-g-change-") as app:
        plan = pc.example_plan()
        app.page.plans_btn.click()
        _import(app, pc.EXAMPLE_PLAN)
        app.window.confirm_btn.click()
        w, board, desk = app.window, app.window.board, app.desk
        board.start_btn.click()
        _import(app, pc.EXAMPLE_PLAN.replace("Cache the index", "Cache it"))
        check("plan change: a file imported meanwhile changes no run",
              app.run.plan == plan and board.run is app.run
              and not w.review_btn.isEnabled()
              and w.review_btn.toolTip() == "Pause the plan first."
              and not w.models_btn.isEnabled(), w.review_btn.toolTip())
        board.pause_btn.click()
        check("plan change: paused", app.run.status == pc.PAUSED
              and app.button() == "paused" and w.review_btn.isEnabled())
        with _dialogs(answer=False) as seen:
            w.review_btn.click()
        shown = seen[0].reader.text.toPlainText()
        check("plan change: the diff is against the plan that runs",
              "-Cache the index" in shown and "+Cache it" in shown
              and app.run.plan == plan, shown)
        with _dialogs():
            w.review_btn.click()
        check("plan change: approved, the paused plan has it, still paused",
              app.run.plan == desk.plan != plan
              and app.run.status == pc.PAUSED, desk.message)
        ASTRA = {"provider": "openai", "model": "gpt-6.3-astra",
                 "effort": "high"}

        def pick(dialog):
            seen.append(dialog)
            box = dialog.boxes["filters"]
            box.set_value(box.value()[0], [ASTRA])
            return pw.QDialog.DialogCode.Accepted
        seen = []
        with _swap((pw.CrewDialog, "exec", pick)):
            desk.act(pc.UserIntent(pc.PICK_MODELS, task="filters"))
        plan = app.run.plan
        check("plan change: models the user picks go in without a second look",
              len(seen) == 1 and plan == desk.plan
              and plan.reviewer_list(plan.task("filters").reviewers)
              == [ASTRA] and app.run.status == pc.PAUSED, desk.message)

        # the integrator's reviewers, through the workspace's own dialog
        had, answer = app.run.plan, [None]
        with _swap((app.win, "_ask_reviewers", lambda *_a: answer[0])):
            desk.act(pc.UserIntent(pc.PICK_MODELS))
            check("plan change: a cancelled reviewers dialog changes nothing",
                  app.run.plan == had and desk.plan == had)
            # a newer version waits to be looked at
            desk.take(plans.parse(had.source.replace(
                "up to", "at most", 1) + "\n").plan
                or pc.example_plan())
            newer = desk.plan
            waits = desk.proposed()
            answer[0] = {"integrator": [ASTRA]}
            desk.act(pc.UserIntent(pc.PICK_MODELS))
            check("plan change: a newer version goes on waiting, with the "
                  "same reviewers", waits and desk.proposed()
                  and desk.plan.goal == newer.goal
                  and desk.plan.reviewer_list(
                      desk.plan.integrator.reviewers) == [ASTRA]
                  and app.window.review_btn.isVisible(), desk.message)
            # one the running plan can't take, with that version waiting
            runs, waiting, kept = app.run.plan, desk.plan, dict(desk.picks)
            app.caps.more = {"repository": pc.Check(False, "Not today.")}

            def refuse(dialog):
                dialog.boxes["filters"].set_value(
                    {"provider": "claude", "model": "claude-opus-5-6",
                     "effort": "low"}, [ASTRA])
                return pw.QDialog.DialogCode.Accepted
            with _swap((pw.CrewDialog, "exec", refuse)):
                desk.act(pc.UserIntent(pc.PICK_MODELS, task="filters"))
            app.caps.more = {}
            check("plan change: a refused pick says why, and changes neither "
                  "version", "Not today" in desk.message
                  and app.run.plan == runs and desk.plan == waiting
                  and desk.picks == kept, desk.message)
            desk.take(app.run.plan)
        check("plan change: a saved one reaches the paused plan",
              app.run.plan.reviewer_list(app.run.plan.integrator.reviewers)
              == [ASTRA] and app.run.plan.integrator.agent
              == had.integrator.agent and app.run.status == pc.PAUSED,
              desk.message)
        board.resume_btn.click()
        check("plan change: Resume goes on", app.run.status == pc.RUNNING,
              desk.message)

        # what a plan at work keeps from happening
        app.tick(0, 1)
        api = app.seat(app.agent("search-api"))
        check("plan change: a planning agent is never one with a task",
              api not in desk.planners() and app.win.plans.at_work(api))
        said = []
        app.win._lane_message = lambda title, text: said.append(text)
        path = app.win.manager.workspace(app.ws_id).project_path
        app.win._change_workspace_folder(app.ws_id)
        check("plan change: the folder stays while a plan is at work",
              said and "plan" in said[0] and path == app.win.manager
              .workspace(app.ws_id).project_path, said)

        said.clear()
        asked = []
        app.win._ask_auto_ship = lambda *a: asked.append(a)
        lead = app.agent("lead")
        app.win._edit_auto_ship(app.ws_id, lead)
        check("plan change: Auto-ship can't be turned on beside a plan",
              said and "ships its own" in said[0] and not asked, said)
        from app.widgets import main_window as mw
        ws, picks = app.win.manager.workspace(app.ws_id), []
        ws.project_path = str(app.r.tmp / "moved-away")
        with _swap((mw.QFileDialog, "getExistingDirectory", staticmethod(
                lambda *a, **_k: (picks.append(a), "")[1]))):
            app.win._change_workspace_folder(app.ws_id)
        ws.project_path = path
        check("plan change: a folder that was moved can be found again",
              len(picks) == 1, picks)

        # the chime
        app.audits.clear()

        def rang(agent):
            app.win._ring_question(app.ws_id, agent.id)
            got = [x for x in app.audits if x.startswith("CHIME question")]
            app.audits.clear()
            return bool(got)
        api._turn_waiting = True
        api._emit_waiting()
        check("plan chime: a reply that ends on a question stays quiet",
              api.is_waiting() and not rang(api))
        api._tool_waiting = True
        check("plan chime: a real prompt still rings", rang(api))
        api._turn_waiting = api._tool_waiting = False
        api._emit_waiting()
        other = app.agent("other")
        other._turn_waiting = True
        other._emit_waiting()
        check("plan chime: so does an agent that is not the plan's",
              rang(other))

        _import(app, desk.run.plan.source)
        board.intent.emit(pc.UserIntent(pc.CANCEL))
        check("plan change: once over, the plan it took over is not offered "
              "as a new one", board.run is app.run
              and not board.start_btn.isVisible())
        app.win._edit_auto_ship(app.ws_id, lead)
        check("plan change: ...and Auto-ship is there again",
              len(asked) == 1)
        check("plan change: cancelled, its agents stay",
              app.run.status == pc.CANCELLED and len(app.agents) == 3
              and not app.win.plans.going(app.ws_id)
              and not app.win.plans.at_work(api))


@outside_git()
def test_plan_g_crew():
    """Who builds and who reviews: for every task at once, or one by one, and
    a confirmed plan stays confirmed."""
    from app import collaborators as co
    from app import plan_contracts as pc
    from app.widgets import plan_window as pw
    SOL_LOW = {"provider": "openai", "model": "gpt-6.2-sol", "effort": "low"}
    real = co.model_choices
    offered = {"claude": [("Opus 5.6", "claude-opus-5-6", True),
                          ("Gone", "claude-gone", False)],
               "openai": [("Sol", "gpt-6.2-sol", True),
                          ("Astra", "gpt-6.3-astra", True)]}
    with _app("ai-hive-plan-g-crew-") as app, _swap(
            (co, "model_choices", lambda p: offered.get(p) or real(p)),
            (co, "cant_run", lambda p: "")):
        app.page.plans_btn.click()
        _import(app, pc.EXAMPLE_PLAN)
        w, desk = app.window, app.desk
        plan, todo, got = desk.plan, [], []

        def run(dialog):
            got.append(dialog)
            todo.pop(0)(dialog)
            return pw.QDialog.DialogCode(1)

        def every(dialog):
            dialog.every.set_value(co.DEFAULT_DOER, [co.DEFAULT_ADVISER])
            dialog.all_btn.click()
            one = dialog.boxes["filters"]
            one.set_value({"provider": "openai", "model": "gpt-6.2-sol",
                           "effort": "low"}, one.value()[1])
        with _swap((pw.CrewDialog, "exec", run)):
            todo.append(every)
            w.models_btn.click()
            new = desk.plan

            def crew(t):
                return (new.profile(t.agent).reviewer(),
                        new.reviewer_list(t.reviewers))
            check("plan models: one pick for all tasks, and one task apart",
                  len(got[0].boxes) == len(plan.tasks) and all(
                      crew(t) == (co.DEFAULT_DOER, [co.DEFAULT_ADVISER])
                      for t in new.tasks if t.id != "filters")
                  and crew(new.task("filters"))[0]["model"] == "gpt-6.2-sol"
                  and new.integrator == plan.integrator, desk.message)
            check("plan models: picking them confirms nothing",
                  desk.store.load(app.ws_id).approved == ""
                  and w.page.isVisible())
            w.confirm_btn.click()

            def one(dialog):
                box = dialog.boxes["filters"]
                box.set_value(co.DEFAULT_DOER, box.value()[1])
            todo.append(one)
            w.board.select("filters")
            w.board.models_btn.click()
            check("plan models: on a confirmed plan they need no second yes",
                  desk.plan != new and w.board.isVisible()
                  and desk.store.load(app.ws_id).approved
                  == desk.plan.revision and w.board.start_btn.isEnabled()
                  and desk.run is None, desk.message)

        loose = {"provider": "claude", "model": "", "effort": ""}
        from app import plans
        other = plans.with_crew(desk.plan, {"filters": (
            loose, [co.DEFAULT_ADVISER])}).plan
        dialog = pw.CrewDialog(other, other.tasks)
        box = dialog.boxes["filters"]
        box.set_value(box.value()[0], [SOL_LOW])
        check("plan models: a builder left to the CLI's default stays that "
              "when only its reviewer changes",
              dialog.picks() == {"filters": (loose, [SOL_LOW])},
              dialog.picks())
        dialog.deleteLater()

        dialog = pw.CrewDialog(desk.plan, desk.plan.tasks)
        box = dialog.boxes["filters"]
        check("plan models: nothing changed is no change", dialog.picks()
              == {})
        box.set_value({"provider": "claude", "model": "claude-gone",
                       "effort": "high"}, box.value()[1])
        done = []
        dialog.accepted.connect(lambda: done.append(1))
        dialog._save()
        check("plan models: a model this login lacks can't be saved",
              not done and "Filters" in dialog.problem.text(),
              dialog.problem.text())
        dialog.deleteLater()
