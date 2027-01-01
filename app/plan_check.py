"""Validate a Hive Plan file: what Plans' Validate shows and what the command
`aihive-plan validate <file>` prints, by the very rules of the import.

    check(data) -> Result       format errors, open choices, setup problems
    report(result, name)        as text
    main(argv)                  the command

THREE KINDS, KEPT APART. A format error means the file can't be read as a
plan. An open choice is a question or a need a draft still has, which is
fine in a draft. A setup problem is something in the text that would keep it
from starting. What only a live workspace can answer (models, logins, the
repository, the integrator, linked files) is named as not checked, so a clean
result here is never taken for "ready to start".

READ-ONLY. It approves, starts and changes nothing, and never writes.

`aihive-plan new` is the Planner's and shares only the command's name: it
asks AI Hive for the files of a new plan (consult_command.new_plan).

The command's shim runs this file as a script (`write_shims`), so it puts
AI Hive's own folder on the path first. Qt-free.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass

if __package__ in (None, ""):
    # run as a script: this file's folder would shadow `app`
    _here = os.path.dirname(os.path.abspath(__file__))
    sys.path[:] = [os.path.dirname(_here)] + [
        p for p in sys.path if os.path.abspath(p or ".") != _here]

from app import plan_contracts, plan_preflight, plans       # noqa: E402

COMMAND = "aihive-plan"
NOT_CHECKED = ("Not checked here: models and logins, the repository and its "
               "target branch, linked files, and the workspace's Integrator. "
               "Open the plan in Plans for those.")


@dataclass(frozen=True)
class Result:
    plan: object                # plans.Plan, None with errors
    errors: tuple = ()          # plans.PlanError
    open: tuple = ()            # plan_contracts.Finding
    setup: tuple = ()

    @property
    def ok(self) -> bool:
        """It can be imported. A draft may still have open choices."""
        return not self.errors


def check(data: bytes | str) -> Result:
    got = plans.parse(data)
    if got.plan is None:
        return Result(None, got.errors)
    return Result(got.plan, (), *plan_preflight.offline(got.plan))


def report(got: Result, name: str) -> str:
    if got.errors:
        n = len(got.errors)
        return (f"{name}: {n} format {'problem' if n == 1 else 'problems'}. "
                "It can't be imported.\n" + "\n".join(map(str, got.errors)))
    plan = got.plan
    out = [f"{name}: the format is right. \"{plan.title}\", "
           f"{plan.state}, {len(plan.stages)} "
           f"{'stage' if len(plan.stages) == 1 else 'stages'}, "
           f"{len(plan.tasks)} {'task' if len(plan.tasks) == 1 else 'tasks'}."]

    def lines(title: str, found) -> None:
        out.append(f"\n{title}")
        out.extend(f"Line {f.line}: {f.message}" if f.line else f.message
                   for f in found)
    if got.open:
        lines("Still open, so this stays a draft:", got.open)
    elif plan.state == plans.DRAFT:
        # not "set it to final": a Planner did that before anyone had read it
        out.append("\nNothing is open.")
    stops = [f for f in got.setup if f.level == plan_contracts.BLOCKER]
    if stops:
        lines("Would keep it from starting:", stops)
    if len(stops) < len(got.setup):
        lines("Worth a look:", [f for f in got.setup if f not in stops])
    out.append(f"\n{NOT_CHECKED}")
    return "\n".join(out)


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    if args == ["new"]:
        from app import consult_command
        return consult_command.new_plan()
    if len(args) != 2 or args[0] != "validate":
        print(f"usage: {COMMAND} validate <file>, or {COMMAND} new, which "
              "takes nothing else")
        return 2
    try:
        with open(args[1], "rb") as f:
            data = f.read(plans.MAX_BYTES + 1)
    except OSError as exc:
        print(f"{args[1]} can't be read: {exc.strerror or exc}.")
        return 2
    got = check(data)
    print(report(got, os.path.basename(args[1])))
    return 0 if got.ok else 1


if __name__ == "__main__":
    sys.exit(main())
