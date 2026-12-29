"""Hive Plans in the app, end to end. Role G's module."""

from .harness import check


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
