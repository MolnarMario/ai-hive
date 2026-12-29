"""Hive Plans, the board (app/widgets/plan_board.py). Role B's module."""

from dataclasses import replace

from .harness import SHOTS, check
from .plan_a import check_interfaces


def test_plan_b_contract():
    """What the board is given to show belongs together."""
    from app import plan_contracts as pc
    check_interfaces("b")
    run = pc.example_run()
    check("plan board: the example run has every task and stage of its plan",
          [t.id for t in run.tasks] == [t.id for t in run.plan.tasks]
          and [s.number for s in run.stages]
          == [s.number for s in run.plan.stages])
    check("plan board: ...with a merged stage and a blocked task",
          run.stage(1).status == pc.S_MERGED and run.current().number == 2
          and run.task("index-cache").status == pc.T_BLOCKED
          and run.blockers[0].task == "index-cache" and run.holding)
    check("plan board: every click is a view or an engine intent, not both",
          not set(pc.VIEW_INTENTS) & set(pc.ENGINE_INTENTS)
          and set(pc.GATED) <= set(pc.ENGINE_INTENTS))


def _board(plan=None, readiness=None, run=None, show=True):
    """A shown board in the real sheet, and the list its intents go to."""
    from PySide6.QtWidgets import QApplication
    from app import ui_theme
    from app.widgets.plan_board import PlanBoard
    app = QApplication.instance() or QApplication([])
    app.setStyleSheet(ui_theme.build_qss())
    board, got = PlanBoard(), []
    board.intent.connect(got.append)
    board.resize(1120, 800)
    if plan is not None:
        board.show_plan(plan, readiness, run)
    if show:
        board.show()
        board.activateWindow()
        app.processEvents()
    return board, got


def _click(widget):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    QTest.mouseClick(widget, Qt.MouseButton.LeftButton)


def _key(widget, key):
    from PySide6.QtTest import QTest
    QTest.keyClick(widget, key)


def _notice(board, name):
    return [b for b in board.notice_buttons if b.text() == name]


def test_plan_b_before_start():
    """Start follows the readiness of this very revision."""
    from app import plan_contracts as pc
    plan = pc.example_plan()
    board, got = _board(plan)
    check("plan board: 3 stages and 6 cards",
          [[c.task_id for c in s.cards] for s in board.stages]
          == [[t.id for t in s.tasks] for s in plan.stages])
    check("plan board: not checked yet, so Start is off",
          board.start_btn.isVisible() and not board.start_btn.isEnabled()
          and board.notices.isVisible())
    _click(board.start_btn)
    for _plan, _caps, ready in pc.example_preflight()[1:]:
        board.show_plan(_plan, ready, None)
        _click(board.start_btn)
        _key(board.start_btn, 0x20)
        check("plan board: a blocker keeps Start off and is shown",
              not board.start_btn.isEnabled()
              and len(board._notices_shown) == len(ready.findings))
    board.show_plan(plan, pc.Readiness("another revision"), None)
    _click(board.start_btn)
    check("plan board: checks of another revision don't allow Start",
          not board.start_btn.isEnabled() and got == [], got)
    warn = pc.Finding(pc.WARNING, pc.USAGE, "Low on usage.")
    board.show_plan(plan, pc.Readiness(plan.revision, (warn,)), None)
    _click(board.start_btn)
    check("plan board: a warning doesn't, and one click is one Start",
          got == [pc.UserIntent(pc.START)], got)
    check("plan board: nothing to pause or cancel yet", not any(
        b.isVisible() for b in (board.pause_btn, board.resume_btn,
                                board.stop_btn, board.cancel_btn)))
    draft_ready = pc.example_preflight()[1][2]
    board.show_plan(plan, draft_ready, None)
    last = _notice(board, "Show task")[-1]
    _click(last)
    check("plan board: a finding leads to its task, with no intent",
          board.selected == draft_ready.findings[-1].task and len(got) == 1,
          board.selected)


def test_plan_b_run():
    """The example halfway: a blocked task holds stage 2."""
    from app import plan_contracts as pc
    from app.widgets import plan_board as pb
    run = pc.example_run()
    plan = run.plan
    board, got = _board(plan, pc.Readiness(plan.revision), run)
    card = board.cards["index-cache"]
    check("plan board: the blocked task shows why and is selected first",
          card.status.text() == "Blocked"
          and card.note.text() == "Out of usage until 17:00"
          and board.selected == "index-cache")
    check("plan board: its stage is on hold",
          board.stages[1].merge.text() == "On hold: 1 blocker"
          and board.status.text() == "On hold"
          and "PR #7 merged" == board.stages[0].merge.text()
          and board.stages[2].merge.text() == "Waits for stage 2 to merge")
    check("plan board: the next merge is named",
          "stage 2, Search tools, into main" in board.next_merge.text())
    check("plan board: a run has no Start", not board.start_btn.isVisible())

    board.select("filters")
    lead, build = "Claude Opus 5.6 (high)", "Codex GPT-6.2-Sol (high)"
    check("plan board: both reviewers in the plan's order, with answers",
          board.rows["Review"][1].text()
          == f"{lead}: round 1 found something to fix\n"
             f"{build}: clean in round 1", board.rows["Review"][1].text())
    check("plan board: the card names both and the round it is in",
          board.cards["filters"].reviews.text()
          == "Reviewed by Claude, Codex"
          and board.cards["filters"].round.text() == "Round 2"
          and board.cards["filters"].round.isVisible())
    tr = run.task("filters")
    half = replace(tr, reviews=tr.reviews[:1])
    check("plan board: a round one reviewer still works on is not over",
          pb.review_round(plan.task("filters"), half) == 1)
    check("plan board: scope, checks and prompt of the selected task",
          all(board.rows[k][1].text() == v for k, v in (
              ("Scope", "Search filter control and filter tests"),
              ("Verify", "Run filter and keyboard tests."),
              ("Prompt", plan.task("filters").text))))

    # one intent per click, each about the selected task
    for btn, want in (
            (board.preview_btn, pc.UserIntent(pc.PREVIEW, "filters")),
            (board.terminal_btn, pc.UserIntent(pc.OPEN_TERMINAL, "filters")),
            (board.diff_btn, pc.UserIntent(pc.OPEN_DIFF, "filters")),
            (board.pause_btn, pc.UserIntent(pc.PAUSE)),
            (board.stop_btn, pc.UserIntent(pc.STOP_AFTER_STAGE))):
        got.clear()
        _click(btn)
        check(f"plan board: one click on {btn.text()}, one intent",
              got == [want], got)
    got.clear()
    check("plan board: Retry only for a blocked task",
          not board.retry_btn.isVisible())
    board.select("index-cache")
    _click(board.retry_btn)
    _click(_notice(board, "Retry")[0])
    check("plan board: Retry, in the panel and beside the blocker",
          got == [pc.UserIntent(pc.RETRY, "index-cache")] * 2, got)
    got.clear()
    board.reassign_menu.actions()[0].trigger()
    check("plan board: Reassign offers the other profile",
          got == [pc.UserIntent(pc.REASSIGN, "index-cache",
                                profile="build")], got)
    # a handler that redraws at once, from inside the click
    tasks = tuple(replace(t, profile="build", status=pc.T_STARTING)
                  if t.id == "index-cache" else t for t in run.tasks)
    after = replace(run, tasks=tasks, blockers=())
    redraw = board.intent.connect(lambda _i: board.show_plan(
        plan, pc.Readiness(plan.revision), after))
    board.reassign_menu.actions()[0].trigger()
    check("plan board: ...and survives the redraw it causes",
          len(got) == 2 and [a.data() for a in board.reassign_menu.actions()]
          == [("index-cache", "lead")] and board.notices.isHidden(), got)
    board.intent.disconnect(redraw)
    got.clear()
    board.select("help-and-shortcuts")
    _click(board.terminal_btn)
    _click(board.diff_btn)
    _click(board.reviewers_btn)
    check("plan board: no agent, no links, and no new reviewers mid-run",
          got == [] and board.picker is None, got)


def test_plan_b_double_click():
    """Pause appears where Start was, under the second click."""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from app import plan_contracts as pc
    plan = pc.example_plan()
    ready = pc.Readiness(plan.revision)
    board, got = _board(plan, ready, None)
    running = pc.example_advance()[3].state
    board.intent.connect(lambda _i: board.show_plan(plan, ready, running))
    left = Qt.MouseButton.LeftButton
    QTest.mouseClick(board.start_btn, left)
    check("plan board: the run shows at once", board.pause_btn.isVisible())
    # what Qt sends for the second press of a double click
    QTest.mouseDClick(board.pause_btn, left)
    QTest.mouseRelease(board.pause_btn, left)
    check("plan board: a double click on Start doesn't pause it again",
          [i.kind for i in got] == [pc.START], got)
    QTest.mouseClick(board.pause_btn, left)
    check("plan board: ...and Pause works after it",
          [i.kind for i in got] == [pc.START, pc.PAUSE], got)


def test_plan_b_cancel_and_controls():
    from PySide6.QtWidgets import QApplication
    from app import plan_contracts as pc
    run = pc.example_run()
    plan, ready = run.plan, pc.Readiness(run.plan.revision)
    board, got = _board(plan, ready, run)

    def answer(text):
        _click(board.cancel_btn)
        asked = got == [] and board.confirm is not None
        _click(next(b for b in board.confirm.buttons() if b.text() == text))
        QApplication.processEvents()
        return asked
    check("plan board: Cancel asks first", answer("Keep it") and got == [])
    answer("Cancel the plan")
    check("plan board: ...then it is one intent",
          got == [pc.UserIntent(pc.CANCEL)] and board.confirm is None, got)
    got.clear()

    _click(board.cancel_btn)
    board.show_plan(plan, ready, replace(run, status=pc.CANCELLED))
    check("plan board: a run that ended closes the question unanswered",
          board.confirm is None and got == []
          and board.status.text() == "Cancelled"
          and not board.cancel_btn.isVisible()
          and not board.retry_btn.isVisible())

    board.show_plan(plan, ready, replace(run, status=pc.PAUSED))
    _click(board.resume_btn)
    check("plan board: a paused run resumes", got == [pc.UserIntent(
        pc.RESUME)] and not board.pause_btn.isVisible(), got)
    board.show_plan(plan, ready, replace(run, stop_after_stage=True))
    check("plan board: it says where it stops",
          board.stop_btn.text() == "Stops after stage 2"
          and not board.stop_btn.isEnabled())
    board.show_plan(plan, ready, replace(run, recovering=True))
    check("plan board: nothing is retried before the restart check ends",
          "restart" in board.status.text()
          and not _notice(board, "Retry")
          and not board.retry_btn.isVisible())
    done = replace(run, blockers=(), status=pc.FINISHED, stages=tuple(
        replace(s, status=pc.S_MERGED) for s in run.stages))
    board.show_plan(plan, ready, done)
    check("plan board: a finished run", board.status.text() == "Finished"
          and board.stages[2].merge.text() == "Merged into main")


def test_plan_b_unsure_and_ship():
    """What may have happened is settled by the user, a ship by its stage."""
    from app import plan_contracts as pc
    run = pc.example_run()
    ship = pc.Action(pc.action_id("run-1", pc.SHIP_STAGE, 2), pc.SHIP_STAGE, 2)
    run = replace(run, actions=(*run.actions, pc.ActionRecord(
        ship, pc.UNSURE)), blockers=(pc.Blocker(
            pc.B_ACTION, "It is not clear whether stage 2 was sent.",
            action_id=ship.id),))
    board, got = _board(run.plan, None, run)
    _click(_notice(board, "It did happen")[0])
    _click(_notice(board, "Retry")[0])
    check("plan board: confirm by action, retry by stage", got == [
        pc.UserIntent(pc.CONFIRM, action_id=ship.id),
        pc.UserIntent(pc.RETRY, stage=2)], got)


def test_plan_b_reviewers():
    from PySide6.QtWidgets import QApplication
    from app import plan_contracts as pc
    from app import plans
    plan = pc.example_plan()
    ready = pc.Readiness(plan.revision)
    board, got = _board(plan, ready, None)
    board.select("search-api")
    _click(board.reviewers_btn)
    pick = board.picker
    check("plan board: the picker starts on the plan's reviewers",
          pick.names() == ("lead",) and not pick.save.isEnabled())
    pick.boxes["lead"].setChecked(False)
    check("plan board: at least one reviewer", not pick.save.isEnabled()
          and bool(pick.problem.text()))
    pick.boxes["lead"].setChecked(True)
    pick.boxes["build"].setChecked(True)
    _click(pick.save)
    QApplication.processEvents()
    check("plan board: saving is one intent, the old one first",
          got == [pc.UserIntent(pc.SET_REVIEWERS, "search-api",
                                reviewers=("lead", "build"))]
          and board.picker is None, got)
    check("plan board: ...and changes nothing by itself",
          board.cards["search-api"].reviews.text() == "Reviewed by Claude")
    got.clear()
    _click(board.lead_btn)
    board.picker.boxes["lead"].setChecked(False)
    _click(board.picker.save)
    check("plan board: the integrator's go without a task", got == [
        pc.UserIntent(pc.SET_REVIEWERS, reviewers=("build",))], got)
    got.clear()
    _click(board.reviewers_btn)
    new = plans.with_reviewers(plan, "filters", ["lead"]).plan
    board.show_plan(new, None, None)
    check("plan board: a new plan closes the picker, which emits nothing",
          board.picker is None and got == [], got)

    gemini = plans.parse(pc.EXAMPLE_PLAN.replace(
        "- lead: claude", "- pro: gemini / Gemini 4 Hydrogen (High) / "
        "default\n- lead: claude")).plan
    board.show_plan(gemini, None, None)
    _click(board.reviewers_btn)
    check("plan board: a CLI that can't review is not offered",
          not board.picker.boxes["pro"].isEnabled())
    board.picker.reject()

    run = replace(pc.example_run(), status=pc.PAUSED)
    board.show_plan(plan, ready, run)
    board.select("filters")
    started = board.reviewers_btn.isEnabled()
    board.select("help-and-shortcuts")
    check("plan board: while paused only a task that hasn't started",
          not started and board.reviewers_btn.isEnabled())


def test_plan_b_keyboard():
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    from app import plan_contracts as pc
    run = pc.example_run()
    plan, ready = run.plan, pc.Readiness(run.plan.revision)
    board, got = _board(plan, ready, run)
    app = QApplication.instance()
    board.select("search-panel", True)
    seen = []
    for key in (Qt.Key.Key_Down, Qt.Key.Key_Down, Qt.Key.Key_Down,
                Qt.Key.Key_Right, Qt.Key.Key_Right, Qt.Key.Key_Left,
                Qt.Key.Key_Left, Qt.Key.Key_Up):
        QTest.keyClick(app.focusWidget(), key)
        seen.append(board.selected)
    check("plan board: arrows move between tasks and stages", seen == [
        "filters", "index-cache", "index-cache", "help-and-shortcuts",
        "help-and-shortcuts", "filters", "search-api", "search-api"], seen)
    check("plan board: moving asks for nothing", got == [], got)

    board.pause_btn.setFocus()
    order = []
    for _ in range(30):
        w = app.focusWidget()
        if w in order:
            break
        order.append(w)
        QTest.keyClick(w, Qt.Key.Key_Tab)
    cards = [w for w in order if w in board.cards.values()]
    check("plan board: Tab goes top to bottom, with one stop at the cards",
          cards == [board.cards["search-api"]]
          and order.index(board.cancel_btn) < order.index(
              board.notice_buttons[0]) < order.index(cards[0])
          < order.index(board.preview_btn) < order.index(board.details),
          [getattr(w, "text", lambda: "")() or w.objectName()
           for w in order])
    board.pause_btn.setFocus()
    QTest.keyClick(board.pause_btn, Qt.Key.Key_Space)
    check("plan board: Space presses a button",
          got == [pc.UserIntent(pc.PAUSE)], got)
    board.show_plan(plan, ready, replace(run, status=pc.PAUSED))
    check("plan board: focus never lands on the button that took its place",
          app.focusWidget() is board.cards["search-api"])
    nameless = [w.objectName() for w in order
                if not (w.accessibleName() or getattr(
                    w, "text", lambda: "")())]
    check("plan board: every stop has a name for a screen reader",
          nameless == [], nameless)
    card = board.cards["index-cache"]
    check("plan board: a card says its state and what it waits for",
          card.accessibleName() == "Index cache, Blocked"
          and "Out of usage until 17:00" in card.accessibleDescription())


def test_plan_b_redraw():
    """show_plan every second keeps the user's place."""
    from PySide6.QtWidgets import QApplication, QLineEdit, QVBoxLayout, QWidget
    from app import plan_contracts as pc
    from app import plans
    run = pc.example_run()
    plan, ready = run.plan, pc.Readiness(run.plan.revision)
    board, _got = _board(plan, ready, run)
    board.select("search-panel", True)
    card = board.cards["search-panel"]
    tasks = list(run.tasks)
    tasks[1] = replace(tasks[1], status=pc.T_DONE)
    board.show_plan(plan, ready, replace(run, tasks=tuple(tasks)))
    check("plan board: a new state keeps cards, selection and focus",
          board.cards["search-panel"] is card
          and card.status.text() == "Verified"
          and board.selected == "search-panel"
          and QApplication.focusWidget() is card)
    draft = plans.parse(pc.EXAMPLE_PLAN.replace(
        "### Task filters", "### Task sieve")).plan
    board.show_plan(draft, None, run)
    check("plan board: a run shows its own plan, not the edited file",
          "filters" in board.cards and "sieve" not in board.cards
          and any("keeps the version" in n[1]
                  for n in board._notices_shown))
    board.show_plan(draft, None, None)
    check("plan board: without a run, the file",
          "sieve" in board.cards and "filters" not in board.cards)

    host = QWidget()
    box, lay = QLineEdit(host), QVBoxLayout(host)
    lay.addWidget(box)
    lay.addWidget(board)
    host.show()
    host.activateWindow()
    QApplication.processEvents()
    board.show_plan(plan, ready, None)
    board.start_btn.setFocus()
    box.setFocus()
    board.show_plan(plan, ready, run)
    check("plan board: a redraw never takes the focus from elsewhere",
          QApplication.focusWidget() is box)


def test_plan_b_text_is_text():
    """A plan is somebody's file: no markup of it is ever drawn."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QLabel
    from app import plan_contracts as pc
    from app import plans
    evil = "<img src='file:///x.png'>"
    plan = plans.parse(pc.EXAMPLE_PLAN.replace(
        "# Workspace search", f"# {evil}").replace(
        "- pass: Existing", f"- pass: {evil} Existing")).plan
    board, _got = _board(plan)
    check("plan board: every label is plain text", all(
        w.textFormat() == Qt.TextFormat.PlainText
        for w in board.findChildren(QLabel)) and board.title.text() == evil)
    check("plan board: tooltips are escaped",
          "&lt;img" in board.stages[0].head.toolTip()
          and "<img" not in board.stages[0].head.toolTip())


def test_plan_b_themes():
    """It follows the skin, live, and fits a narrow window."""
    from PySide6.QtWidgets import QApplication
    from app import plan_contracts as pc
    from app import ui_theme
    run = pc.example_run()
    app = QApplication.instance() or QApplication([])
    board, _got = _board(run.plan, pc.Readiness(run.plan.revision), run)
    board.select("filters")
    try:
        for tid in ui_theme.THEMES:
            ui_theme.apply_theme(tid)
            app.setStyleSheet(ui_theme.build_qss())
            app.processEvents()
            check(f"plan board: {tid} colors it",
                  f"#PlanBoard {{ background: {ui_theme.Palette.BG_ROOT}; }}"
                  in board.styleSheet())
            board.grab().save(str(SHOTS / f"plan_board_{tid}.png"))
    finally:
        ui_theme.apply_theme(ui_theme.DEFAULT_THEME_ID)
        app.setStyleSheet(ui_theme.build_qss())
    app.processEvents()
    cut = [c.task_id for c in board.cards.values()
           if c.height() < c.layout().totalHeightForWidth(c.width())]
    check("plan board: no card is cut", cut == [], cut)
    check("plan board: ...and a stage that fits doesn't scroll",
          not board.columns.verticalScrollBar().isVisible())
    board.show_plan(run.plan, None, None)
    app.processEvents()
    board.grab().save(str(SHOTS / "plan_board_before.png"))
    board.resize(700, 600)
    app.processEvents()
    board.grab().save(str(SHOTS / "plan_board_narrow.png"))
    check("plan board: a narrow window scrolls the stages, not the buttons",
          board.width() == 700 and board.lead_btn.isVisible(), board.width())
