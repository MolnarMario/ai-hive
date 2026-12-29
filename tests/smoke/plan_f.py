"""Hive Plans, storage, recovery and the report (app/plan_store.py,
app/plan_report.py). Role F's module.
"""

from .harness import check
from .plan_a import check_interfaces


def test_plan_f_contract():
    from app import plan_contracts as pc
    from app import plans
    check_interfaces("f")
    plan = pc.example_run().plan
    check("plan store: a plan comes back whole from its own text",
          plans.parse(plan.source).plan == plan)
    run, evidence, inputs = pc.example_reconcile()
    open_ = {r.action.id for r in run.actions if r.state == pc.UNSURE}
    check("plan store: evidence and an answer for each unsure action",
          run.recovering and open_ == {e.action_id for e in evidence}
          == {r.action_id for r in inputs[:-1]})
    check("plan store: no evidence stays unsure, and it ends reconciled",
          [r.outcome for r in inputs[:-1]] == [pc.DONE, pc.HELD, pc.UNSURE]
          and inputs[-1] == pc.Reconciled())
