"""Test finished work on GitHub: a lane's tests on a GitHub machine, run by
`aihive-review` beside the reviewers.

Off by default. Only the user turns it on, in Options for every workspace or
in one workspace's header (WorkspaceManager.github_tests_on), and no bridge
op may: it pushes work that is not finished yet, and on a public repository
anyone can read that. AI Hive puts the answer in the agent's reviewers file
(reviewers.write_file), which `aihive-review` reads on every run, so a
switch needs no restart. The integrator never gets it: its pull request is
tested by GitHub anyway, and its own full run stays local.

WHY IN THE REVIEW. Every lane already runs `aihive-review` on the commit it
is about to flag, in whatever CLI it is, and that command is already
approved. So the tests need no command, rule or wait of their own, and a
receipt can hold both answers: work whose tests failed is recorded as
failed, and its "Task done" shows as not verified (lanes._done_issues).

WHAT A PROJECT NEEDS. A workflow on its default branch named like a test
workflow (WORKFLOW_NAMES) that can be started by hand (workflow_dispatch).
AI Hive can't guess how a project runs its tests.

WHAT IT DOES TO GITHUB. Pushes the reviewed commit to the lane's own branch,
never by force and never to another branch, starts the workflow on it, and
removes that branch again once the tests end, unless it was there before.
What it pushed and started is kept in the lane's git folder (STATE_FILE),
so after a review that was stopped halfway the next one removes the branch,
and a run it started on the same commit that passed or is still going is
used again. A run someone else started by hand is not: it may have tested
only a part. A project that tests every push is tested by that run.

Anything that keeps the tests from running (no gh, offline, no workflow) is
NOT a failure: the agent is told to run them here, as with the switch off.

Stdlib only, and no import from `app`: the `aihive-review` shim runs
reviewers.py as a script, which imports this beside it.
"""

import json
import os
import re
import subprocess
import time

WORKFLOW_DIR = os.path.join(".github", "workflows")
WORKFLOW_NAMES = ("tests.yml", "tests.yaml", "test.yml", "test.yaml",
                  "ci.yml", "ci.yaml")
# lanes.BRANCH_PREFIX, which can't be imported here (a smoke check holds
# them together): nothing but a lane's branch is ever pushed
BRANCH_PREFIX = "hive/"

PASSED, FAILED, NOT_RUN = "passed", "failed", "not run"

STATE_FILE = "aihive-github-tests.json"     # in the worktree's git folder

POLL_S = 15.0
PUSH_S = 4.0            # twice this for a run the push itself starts
START_S = 90.0          # for the started run to show up in the list
RUN_S = 60 * 60.0       # a run, its queue included
LOST_POLLS = 8          # polls in a row without an answer

_DISPATCH = re.compile(r"^[^#\n]*\bworkflow_dispatch\b", re.M)
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_STAMP = re.compile(r"^\ufeff?\d{4}-\d\d-\d\dT[\d:.]+Z ?")
_TELLS = re.compile(r"\b(fail(ed|ure|ures|ing)?|errors?|exception|traceback|"
                    r"assert\w*|panic(ked)?)\b|\w+Error\b", re.I)
_FINE = re.compile(r"^\W*(pass(ed)?|ok)\b", re.I)
_CREATE_NO_WINDOW = 0x08000000


def workflow(root: str) -> str:
    """The file name of the workflow that tests the project at `root`, or
    "" when it has none that can be started by hand."""
    for name in WORKFLOW_NAMES:
        try:
            with open(os.path.join(root, WORKFLOW_DIR, name),
                      encoding="utf-8", errors="replace") as f:
                if _DISPATCH.search(f.read()):
                    return name
        except OSError:
            continue
    return ""


def repo_slug(url: str) -> str:
    """HOST/OWNER/REPO of a remote's URL, as gh's --repo takes it, or ""."""
    m = re.fullmatch(r"(?:\w+://)?(?:[^@/]+@)?([\w.-]+)(?::\d+)?[:/]"
                     r"([\w.-]+)/([\w.-]+?)(?:\.git)?/?", (url or "").strip())
    return "/".join(m.groups()) if m else ""


def excerpt(log: str, tells: int = 60, tail: int = 20) -> str:
    """What `gh run view --log-failed` says went wrong: the lines that name
    a failure, then the end of the log."""
    lines = []
    for line in log.splitlines():
        line = _ANSI.sub("", line.split("\t", 2)[-1])
        line = _STAMP.sub("", line).rstrip()
        if line:
            lines.append(line[:400])
    told = [n for n, line in enumerate(lines)
            if _TELLS.search(line) and not _FINE.match(line)]
    keep = sorted({*told[:tells], *range(max(0, len(lines) - tail),
                                         len(lines))})
    out = [lines[n] for n in keep]
    if len(told) > tells:
        out.append(f"(and {len(told) - tells} more lines like these)")
    return "\n".join(out)


class _CantRun(Exception):
    """Why the tests can't run on GitHub, for the agent."""


class Run:
    """One lane commit tested on GitHub. `start` in a thread, then read
    `state`, `text` and `url`."""

    def __init__(self, cwd: str, head: str, exe, stopped):
        """`exe(name)`: the path of git or gh, or "" (reviewers._tool_exe).
        `stopped`: the Event that ends the wait."""
        self.cwd, self.head, self._exe = cwd, head, exe
        self._stopped = stopped
        self.state, self.text, self.url = NOT_RUN, "", ""
        self._file = ""             # STATE_FILE's path
        self._on: tuple = ()        # (repo, run id) being followed
        # the branch this command put on GitHub and the runs it started
        self._ours = {"branch": "", "runs": []}

    def start(self) -> None:
        try:
            self._go()
        except _CantRun as e:
            self.text = str(e)
        except Exception as e:      # never the review's end
            self.text = f"{type(e).__name__}: {e}"
        if self._on and self.state == NOT_RUN and self._stopped.is_set():
            # nobody reads this run any more, and it may not find its branch
            self._call("gh", "run", "cancel", self._on[1], "--repo",
                       self._on[0])
            self._keep(runs=[])
        if self._ours["branch"]:    # unfinished work doesn't stay
            code, _out, said = self._call(
                "git", "push", "--quiet", "origin", "--delete",
                f"refs/heads/{self._ours['branch']}")
            if code == 0 or "remote ref does not exist" in said:
                self._keep(branch="")

    # ------------------------------------------------------------ steps ---

    def _call(self, tool: str, *args, timeout: float = 120.0) -> tuple:
        """(exit code, stdout, last line of stderr) of git or gh."""
        exe = self._exe(tool)
        if not exe:
            return -1, "", f"{tool} was not found"
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0",
               "GCM_INTERACTIVE": "never", "GH_PROMPT_DISABLED": "1",
               "GH_NO_UPDATE_NOTIFIER": "1", "NO_COLOR": "1"}
        try:
            r = subprocess.run(
                [exe, *args], cwd=self.cwd, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=timeout, env=env,
                stdin=subprocess.DEVNULL,
                creationflags=_CREATE_NO_WINDOW if os.name == "nt" else 0)
        except (OSError, subprocess.SubprocessError) as e:
            return -1, "", type(e).__name__
        said = [x for x in (r.stderr or "").splitlines()
                if x.strip() and not x.startswith("hint:")]
        return r.returncode, (r.stdout or "").strip(), \
            said[-1].strip()[:300] if said else ""

    def stop(self) -> None:
        self._stopped.set()

    def _load(self) -> None:
        code, folder, _ = self._call("git", "rev-parse", "--absolute-git-dir")
        if code != 0:
            raise _CantRun("this folder is not a git worktree")
        self._file = os.path.join(folder, STATE_FILE)
        try:
            with open(self._file, encoding="utf-8") as f:
                got = json.load(f)
            self._ours = {"branch": str(got["branch"]),
                          "runs": list(got["runs"])}
        except (OSError, ValueError, KeyError, TypeError):
            pass                    # the first time, or not readable

    def _keep(self, **changes) -> None:
        self._ours.update(changes)
        try:
            with open(self._file, "w", encoding="utf-8") as f:
                json.dump(self._ours, f)
        except OSError:
            pass                    # the next review then starts afresh

    def _json(self, *args):
        code, out, _said = self._call("gh", *args)
        try:
            return json.loads(out) if code == 0 else None
        except ValueError:
            return None

    def _runs(self, repo: str, flow: str):
        """This commit's runs, by a push or by hand, newest first."""
        got = self._json("run", "list", "--repo", repo, "--workflow", flow,
                         "--commit", self.head, "--limit", "20", "--json",
                         "databaseId,status,conclusion,event,url")
        if not isinstance(got, list):
            return None
        return [r for r in got
                if r.get("event") in ("push", "workflow_dispatch")]

    def _go(self) -> None:
        # an agent's folder can be a subfolder of its lane
        root = self._call("git", "rev-parse", "--show-toplevel")[1]
        flow = workflow(root or self.cwd)
        if not flow:
            raise _CantRun("this project has no test workflow that can be "
                           "started by hand (.github/workflows/tests.yml "
                           "with workflow_dispatch)")
        code, branch, _ = self._call("git", "symbolic-ref", "--short", "HEAD")
        if code != 0 or not branch.startswith(BRANCH_PREFIX):
            raise _CantRun("only a lane's own branch is tested on GitHub")
        self._load()
        repo = repo_slug(self._call("git", "remote", "get-url", "origin")[1])
        if not repo:
            raise _CantRun("this repository has no GitHub remote")
        runs = self._runs(repo, flow)
        if runs is None:
            _code, _out, said = self._call(
                "gh", "run", "list", "--repo", repo, "--workflow", flow,
                "--limit", "1", "--json", "databaseId")
            raise _CantRun(said or "gh could not read this repository's runs")
        for run in runs:
            if (run["event"] == "push"
                    or run["databaseId"] in self._ours["runs"]) and (
                    run.get("status") != "completed"
                    or run.get("conclusion") == "success"):
                self._follow(repo, run)
                return
        code, there, said = self._call("git", "ls-remote", "origin",
                                       f"refs/heads/{branch}")
        if code != 0:
            raise _CantRun(said or "GitHub could not be reached")
        if not there:
            self._keep(branch=branch)   # before it is there, so never lost
        code, _out, said = self._call(
            "git", "push", "--quiet", "origin",
            f"{self.head}:refs/heads/{branch}", timeout=600.0)
        if code != 0:
            raise _CantRun(f"the branch could not be pushed: {said}")
        self._dispatch(repo, flow, branch, {r["databaseId"] for r in runs})

    def _dispatch(self, repo: str, flow: str, branch: str, old: set) -> None:
        for _ in range(2):
            if self._stopped.wait(PUSH_S):
                raise _CantRun("interrupted")
            for run in self._runs(repo, flow) or ():
                if run["event"] == "push" and run["databaseId"] not in old:
                    self._follow(repo, run)
                    return
        code, _out, said = self._call("gh", "workflow", "run", flow, "--repo",
                                      repo, "--ref", branch)
        if code != 0:
            raise _CantRun(f"the workflow could not be started: {said}")
        until = time.monotonic() + START_S
        while time.monotonic() < until and not self._stopped.wait(3.0):
            for run in self._runs(repo, flow) or ():
                if run["databaseId"] not in old:
                    self._keep(runs=[*self._ours["runs"][-19:],
                                     run["databaseId"]])
                    self._follow(repo, run)
                    return
        raise _CantRun("the workflow was started, but its run never showed up")

    def _follow(self, repo: str, run: dict) -> None:
        """Wait for `run` to end, and read how it went."""
        ident, self.url = str(run["databaseId"]), run.get("url") or ""
        self._on = (repo, ident)
        until, lost = time.monotonic() + RUN_S, 0
        while run.get("status") != "completed":
            if self._stopped.wait(POLL_S):
                raise _CantRun("interrupted")
            if time.monotonic() > until:
                raise _CantRun("the run took too long")
            got = self._json("run", "view", ident, "--repo", repo, "--json",
                             "status,conclusion")
            lost = 0 if isinstance(got, dict) else lost + 1
            if lost >= LOST_POLLS:
                raise _CantRun("GitHub stopped answering while they ran")
            run = got if isinstance(got, dict) else run
        ended = run.get("conclusion") or "nothing"
        if ended == "success":
            self.state = PASSED
        elif ended == "failure":
            self.state = FAILED
            log = self._call("gh", "run", "view", ident, "--repo", repo,
                             "--log-failed")[1]
            self.text = excerpt(log)
        else:       # cancelled, timed out: says nothing about the work
            raise _CantRun(f"the run ended as {ended}")
