"""`aihive-consult`: the Planner asks for a round of advice on its draft. And
`aihive-plan new`, with which it begins a plan the user asked for in its chat
(`new_plan`, run by plan_check.main). Both only ask AI Hive.

aihive-consult takes no arguments and runs no model. It finds the folder of
the Planner's newest draft in the file AI Hive keeps for that agent
(consult.CONSULT_ENV), leaves a request there, waits for AI Hive to have the
collaborators read the draft, and prints what it says (consult.reply). See
consult.py, THE COMMAND ASKS, AI HIVE ACTS.

An agent that is not the Planner has no such file, and gets told so. Because
nothing can be handed to either, Claude Code may run exactly these commands
without asking (session_hook.PLANNER_ALLOW_RULES).

The command's shim runs this file as a script (reviewers.write_shims), so it
puts AI Hive's own folder on the path first. Qt-free.
"""

from __future__ import annotations

import json
import os
import sys
import time
import uuid

if __package__ in (None, ""):
    # run as a script: this file's folder would shadow `app`
    _here = os.path.dirname(os.path.abspath(__file__))
    sys.path[:] = [os.path.dirname(_here)] + [
        p for p in sys.path if os.path.abspath(p or ".") != _here]

from app import collaborators, consult       # noqa: E402

PICKUP_S = 60.0                 # AI Hive looks every second
ANSWER_S = collaborators.TIMEOUT_S + 180.0
BRIEF_S = 60.0
POLL_S = 0.5
NOT_PLANNER = ("Only the workspace's Planner can, and the user gives that role "
               "with Make planner on an agent's card.")


def main(argv=None, pickup: float = PICKUP_S,
         answer: float = ANSWER_S) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    if args:
        print(f"usage: {consult.COMMAND} (it takes no arguments)")
        return 2
    got = _pointer()
    folder = got.get("folder")
    if not isinstance(folder, str) or not os.path.isdir(folder):
        print("You have no draft open in AI Hive, so nobody was asked. "
              + (f"Run `{consult.NEW_COMMAND}` first, and write the draft "
                 "where it says." if got else NOT_PLANNER))
        return 2
    return _ask(os.path.join(folder, consult.REQUEST_FILE), pickup, answer,
                "The Collaborators are reading the draft. This can take some "
                "minutes.")


def new_plan(pickup: float = PICKUP_S, answer: float = BRIEF_S) -> int:
    """`aihive-plan new` (plan_check.main)."""
    request = _pointer().get("new")
    if not isinstance(request, str) or not request:
        print("No plan was begun. " + NOT_PLANNER)
        return 2
    return _ask(request, pickup, answer)


def _pointer() -> dict:
    return consult.read_json(os.environ.get(consult.CONSULT_ENV, "")) or {}


def _ask(request: str, pickup: float, answer: float, busy: str = "") -> int:
    """Leave the request and print what AI Hive answers, beside it."""
    me = uuid.uuid4().hex
    back = consult.answer_path(os.path.dirname(request), me)
    try:
        consult.write(request, json.dumps({"id": me}))
    except OSError as exc:
        print(f"The request can't be written: {exc.strerror or exc}.")
        return 2
    if busy:
        print(busy, flush=True)
    began, taken = time.monotonic(), False
    while True:
        said = consult.read_json(back)
        if said is not None:
            break
        taken = taken or not os.path.exists(request)
        waited = time.monotonic() - began
        if waited > (answer if taken else pickup):
            if not taken:
                try:
                    os.remove(request)
                except OSError:
                    pass
            print("AI Hive gave no answer. Tell the user, and run this again "
                  "only when they say so.")
            return 3
        time.sleep(POLL_S)
    try:
        os.remove(back)
    except OSError:
        pass
    print(said.get("text", ""))
    return 0 if said.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
