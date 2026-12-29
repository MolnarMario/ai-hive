"""Hive Plans, the interview and the readiness checks (app/plan_preflight.py,
app/plan_interview.py). Role C's module.
"""

from .harness import check
from .plan_a import check_interfaces


def test_plan_c_contract():
    from app import plan_contracts as pc
    check_interfaces("c")
    good, broken, draft = pc.example_preflight()
    check("plan preflight: the example is ready", good[2].allows(good[0]))
    check("plan preflight: a reviewer that can't run blocks each of its uses",
          len(broken[2].blockers) == 6 and not broken[2].ready
          and all(f.line and f.field == "reviewers"
                  for f in broken[2].blockers))
    check("plan preflight: a draft is blocked by what is open",
          [f.kind for f in draft[2].blockers] == [pc.APPROVAL] * 3)
    check("plan preflight: a judgment is for one revision",
          not good[2].allows(draft[0]))
    check("plan preflight: what was not observed is not a yes",
          pc.Check().ok is None and pc.Capabilities().integrator is None)
