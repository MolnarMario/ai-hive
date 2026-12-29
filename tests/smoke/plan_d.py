"""Hive Plans, the engine (app/plan_engine.py). Role D's module."""

from .harness import check
from .plan_a import check_interfaces


def test_plan_d_contract():
    from app import plan_contracts as pc
    check_interfaces("d")
    before, inputs, now, step = pc.example_advance()
    check("plan engine: the example starts from a ready run",
          before.status == pc.READY and not before.actions
          and inputs[0].kind == pc.START
          and inputs[0].readiness.allows(before.plan))
    check("plan engine: ...and opens only stage 1's agent",
          [a.task for a in step.actions] == ["search-api"]
          and step.state.status == pc.RUNNING and not step.refused
          and step.state.record(step.actions[0].id).state == pc.PLANNED)
    check("plan engine: the start time is when it happened",
          step.state.started_at == now and before.started_at == 0.0)
