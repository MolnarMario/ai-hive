"""`aihive-test finish` and `aihive-test full`: run the project's tests on the
user's test PC (remote_tests.py) for the commit an agent is on.

`finish` is the check `aihive-review` also runs, `full` the slower, complete
run the user may have set beside it: what an integrator needs before it
merges. Both commands are the user's, from the workspace's Tests dialog, and
reach this through the agent's reviewers file (reviewers.write_file). An
agent can hand it no command, path or machine, so Claude Code may run exactly
these two without asking (session_hook.LANE_TEST_COMMANDS).

Exit codes: 0 passed, 1 failed, 2 wrong use, 3 could not run. Uncommitted
changes to tracked files are 3: the result would be for other code.

The command's shim runs this file as a script (reviewers.write_shims), so it
imports its neighbours from beside it. Qt-free.
"""

import os
import sys
import threading

if __package__:
    from . import remote_tests, reviewers
else:
    import remote_tests
    import reviewers

COMMAND = "aihive-test"
KINDS = ("finish", "full")
COULD_NOT = 3


def main(args=None) -> int:
    args = list(sys.argv[1:] if args is None else args)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    if len(args) != 1 or args[0] not in KINDS:
        print(f"usage: {COMMAND} finish, or {COMMAND} full. It takes nothing "
              f"else: the user sets what they run.")
        return 2
    cwd = os.getcwd()
    _rs, labels, _error = reviewers.read_file(
        os.environ.get(reviewers.REVIEWERS_ENV, ""))
    entry = remote_tests.clean_entry(labels.get("tests"))
    if not entry:
        return _cant("this workspace doesn't use a test PC. The user turns "
                     "that on in Options, Test PC, and under Tests in the "
                     "workspace's header")
    if args[0] == "full" and entry["commands"] and not entry["commands"]["full"]:
        # the field is optional: nothing is wrong with the test PC
        print(f"{COMMAND}: the user set no full tests for this workspace. "
              f"Run `{COMMAND} finish` instead: it runs all the tests they "
              f"set.")
        return COULD_NOT
    head = reviewers._git_out(["rev-parse", "HEAD"], cwd)
    if not head:
        return _cant("this folder is not a git repository with a commit")
    if reviewers._git_out(["status", "--porcelain",
                           "--untracked-files=no"], cwd):
        return _cant("there are uncommitted changes, and the test PC only "
                     "gets commits. Commit them first")
    stopped = threading.Event()
    run = remote_tests.Run(
        cwd, head, lambda tool: reviewers._tool_exe(tool, cwd), stopped,
        entry, args[0],
        say=lambda text: print(f"{COMMAND}: {text}.", flush=True))
    print(f"{COMMAND}: testing commit {head[:10]} on the test PC "
          f"({run.name}).", flush=True)
    thread = threading.Thread(target=run.start, daemon=True)
    thread.start()
    try:
        reviewers._wait([thread])
    except KeyboardInterrupt:
        run.stop()
        thread.join(30)
        print(f"\n{COMMAND}: interrupted, and the tests there were stopped.")
        return 130
    print(f"\n===== Tests on the test PC ({run.name}): {run.state} =====")
    if run.state == remote_tests.NOT_RUN:
        return _cant(run.text, entry)
    if run.text:
        print(run.text)
    if run.log:
        print(f"The full log on that PC: {run.log}")
    return 0 if run.state == remote_tests.PASSED else 1


def _cant(why: str, entry: dict | None = None) -> int:
    print(f"{COMMAND}: the tests could not run: {why}")
    if entry:
        here = entry["commands"].get("unreachable") == remote_tests.HERE
        print("This says nothing about your work. " + (
            "Run the tests that cover what you changed on this PC instead, "
            "and tell the user." if here else
            "The user chose to stop here then: tell them, and don't run the "
            "project's tests on this PC instead."))
    return COULD_NOT


if __name__ == "__main__":
    sys.exit(main())
