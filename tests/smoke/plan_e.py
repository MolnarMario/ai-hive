"""Hive Plans, the runtime (app/plan_dispatch.py,
app/widgets/plan_runtime.py). Role E's module.
"""

from .harness import check
from .plan_a import check_interfaces


def test_plan_e_contract():
    from app import plan_contracts as pc
    check_interfaces("e")
    run = pc.example_run()
    ids = [r.action.id for r in run.actions]
    check("plan runtime: no two actions share an identity",
          len(ids) == len(set(ids))
          and all(r.action.kind in pc.ACTION_KINDS for r in run.actions))
    ship = next(r.action for r in run.actions
                if r.action.kind == pc.SHIP_STAGE)
    check("plan runtime: a ship names the finished commit of each task",
          dict(ship.work) == {t.id: run.task(t.id).commit
                              for t in run.plan.stages[0].tasks})
