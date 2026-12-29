"""Hive Plans, the board (app/widgets/plan_board.py). Role B's module."""

from .harness import check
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
