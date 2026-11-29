"""Sync every workspace's folder with GitHub in one click: the decisions,
with no Qt.

The sidebar's sync button (`MainWindow.sync_all_workspaces`) syncs every
workspace's folder off the GUI thread. The point is a user who works from
two or more computers: after pushing from one, a click on the other brings
every project up to date, without asking an agent in each workspace to
pull. Options > Sync workspaces with GitHub at launch (default off) runs the
same sync once per launch, only after the launch has settled
(`MainWindow.start_workspace_sync_at_launch`), so it never slows startup.
`progress` events drive the notice over each workspace
(`workspace_page.SyncNotice`).

FAST-FORWARD OR NOTHING
-----------------------
Each repository is fetched from the remote its current branch tracks, then
moved with `git merge --ff-only <the fetched commit>`. That is all a sync
ever writes. There is no reset, no stash, no rebase, no branch switch and
no commit, so it can never lose work:

* a branch with local commits GitHub lacks is left alone and reported
  (moving it would take a real merge, the user's call);
* a branch with no upstream (a new local branch, every agent lane) or a
  detached HEAD is skipped;
* uncommitted changes are fine as long as GitHub did not change the same
  files: git's fast-forward refuses before it writes anything when a local
  change or an untracked file would be overwritten, and that refusal is
  reported. That is exactly what `git pull --ff-only` in the folder does,
  which is what the user would otherwise ask an agent to run. Agents in a
  workspace without lanes always have some uncommitted work, so refusing
  any dirty folder would make the button useless there.
* an IGNORED file is protected too. Git's default for both `merge` and
  `checkout` silently replaces an ignored file that the incoming commits
  start tracking (a global ignore of `.vscode/` in a repo that later
  commits `.vscode/settings.json`), so every app-driven merge and checkout
  passes `--no-overwrite-ignore`, and the refusal names the first files.

Agent lanes are never touched: a lane branch has no upstream, and lanes
live in their own worktrees, not in the workspace folder. The fetch does
refresh the remote branches the lanes compare against.

NOBODY IS THERE TO ANSWER
-------------------------
A sync nobody clicked (the launch one) must never wait on a sign-in. Git
runs with its terminal prompt and Git Credential Manager's window both off,
so a private repo whose token expired fails with the reason instead. Each
git call has a timeout, and `sync_runner` kills the whole process tree when
it runs out, then reads output from a file rather than a pipe: a pipe that
a helper (`git-remote-https`, the credential manager) still holds would keep
the wait going past the timeout and leave the sync button busy for good.

WORKSPACES SHARING A REPOSITORY
-------------------------------
Two workspaces on one folder (or on two folders inside one checkout) sync
once. `plan` reads every folder in parallel and groups the checkouts by git
directory; `run_group` syncs one group's checkouts one after the other,
because two fetches into one repo race for the same ref locks. The window
runs each group on that repository's lane queue (`LaneOps.submit` with
`exclusive=False`, beside the lane service's base fetch), and the fast-
forward itself holds the repository's lane lock (`merge_lock`, the one
`LaneOps.lock_for` gives every lane create and remove), since it moves a
branch and the checkout. The fetch stays outside that lock, so a slow
network never makes a lane operation wait. Different repositories run in
parallel. `sync_all` is the same thing on a plain thread pool, for tests and
callers without a window.

A BRANCH SWITCHED MID-SYNC
--------------------------
`git merge` moves whatever is checked out when it runs, and the fetch
before it can take seconds, so an agent or the user may switch branches
meanwhile. Every read names the branch read first (`<branch>@{upstream}`,
`refs/heads/<branch>`), never HEAD. Inside `merge_lock`, right before the
merge, the checked-out branch and commit are read again, and any change
skips the sync. That lock only orders AI Hive's own git calls, so a switch
can still land in the milliseconds before git takes `index.lock`; the
check after the merge then reports which branch moved and where, rather
than a pull into the original one, and never undoes it. Closing that gap
with `update-ref` plus `read-tree -m -u` could leave a branch moved and its
files not, which is worse than a fast-forward on the wrong branch, which
loses no commits.

AI HIVE'S OWN FOLDER
--------------------
A workspace on the clone AI Hive runs from follows the version button's
rules, not the general ones: it moves only a clean `main` that GitHub's
main is ahead of (`self_update.blocked_reason`), and an update that changes
`requirements.txt` is left for the version button, which installs the
packages too. It is skipped altogether while AI Hive is updating itself
(`app_busy`), since both would fetch and merge in that one folder. The
pulled code runs from the next launch; the version button then offers the
restart.

ONLY CONNECTED FOLDERS
---------------------
A sync checks only the workspaces connected to a repository: a folder in a
git repository with at least one remote. `plan` reads that with the
folder (`git remote`) and leaves every other one out as `NOT_CONNECTED`,
with no fetch and no notice over its workspace. The results window lists
them with a Connect button each (`widgets/sync_results.py`), which runs
the workspace header's Connect to repo (`repo_activity.connect_origin`)
and then syncs that folder alone with `link=True`.

A FOLDER JUST CONNECTED
-----------------------
Connect only adds `origin`, so the folder's branch tracks nothing yet and
a plain sync would skip it. `link_upstream`, run only for a folder the user
connected from the results window, fetches the remote and then either:

* points a branch with commits at the remote's branch of the same name
  (`git branch --set-upstream-to`), then syncs as usual: fast-forward or
  report. A remote without that branch is reported, never pushed to;
* checks the remote's default branch out into a folder with no commits
  yet (`git checkout --track`), the only time a sync writes anything but a
  fast-forward. There are no commits to lose, and git refuses before it
  writes anything when a file already in the folder has the name of one
  the checkout brings. That is reported, and the folder stays as it was.

No em dash in any string below: `detail` is read by the user.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from enum import Enum

from . import self_update
from .cli_update import RC_TIMEOUT
from .lanes import overwrite_refusal, refusal_examples
from .self_update import _first_line, _git

FETCH_TIMEOUT_S = 60.0
GIT_TIMEOUT_S = 15.0
MERGE_TIMEOUT_S = 60.0
# folders read, and (in `sync_all`) repositories synced, at once
MAX_PARALLEL = 4
# a fetch that lost a ref lock to another fetch (the lane service's, an
# agent's) is tried once more after this pause
LOCK_RETRY_S = 1.5

_CREATE_NO_WINDOW = 0x08000000


class Outcome(str, Enum):
    UPDATED = "updated"
    UP_TO_DATE = "up_to_date"
    SKIPPED = "skipped"     # deliberately left alone, with the reason
    FAILED = "failed"       # git or the network said no
    # no repository or no remote: never synced, offered Connect instead
    NOT_CONNECTED = "not_connected"


NOT_A_REPO = "Not a git repository."
NOT_A_REPO_TEXT = "Not a git repository yet."
NO_REMOTE_TEXT = "Not connected to a repository on GitHub."


@dataclass
class Result:
    folder: str                     # the checkout's top folder
    outcome: Outcome
    detail: str = ""                # one sentence for the user
    names: list = field(default_factory=list)   # workspaces on this folder
    ids: list = field(default_factory=list)     # ...and their ids
    branch: str = ""
    upstream: str = ""              # what the branch tracks, "origin/main"
    behind: int = 0                 # commits GitHub had that this lacked
    ahead: int = 0                  # commits this had that GitHub lacked
    pulled: int = 0                 # commits the fast-forward brought
    old_head: str = ""
    new_head: str = ""


@dataclass
class Plan:
    """What `plan` found: every checkout to sync, grouped by git directory,
    and the folders that cannot sync at all, already decided."""
    order: list = field(default_factory=list)    # result keys, sidebar order
    names: dict = field(default_factory=dict)    # key -> workspace names
    ids: dict = field(default_factory=dict)      # key -> workspace ids
    results: dict = field(default_factory=dict)  # key -> Result
    groups: dict = field(default_factory=dict)   # git dir -> [(key, top)]

    def finish(self, results=()) -> list:
        """Every result in sidebar order, each naming its workspaces.
        `results` are the synced groups' (key, Result) pairs."""
        self.results.update(results)
        for key, res in self.results.items():
            res.names, res.ids = self.names[key], self.ids[key]
        return [self.results[key] for key in self.order
                if key in self.results]


# --------------------------------------------------------------- runner ---

def sync_runner(argv, timeout: float = GIT_TIMEOUT_S) -> tuple:
    """Run git with nobody to answer it (see NOBODY IS THERE TO ANSWER):
    (rc, stdout + stderr), RC_TIMEOUT when it ran out of time, never
    raises. Never called from the smoke suite's own repo."""
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = _CREATE_NO_WINDOW
    with tempfile.TemporaryFile() as out:
        try:
            proc = subprocess.Popen(list(argv), stdout=out,
                                    stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, env=env,
                                    **kwargs)
        except FileNotFoundError:
            return 127, ""
        except (OSError, ValueError) as e:
            return 127, str(e)
        try:
            rc = proc.wait(timeout if timeout and timeout > 0 else None)
        except subprocess.TimeoutExpired:
            _kill_tree(proc)
            return RC_TIMEOUT, ""
        out.seek(0)
        return rc, out.read().decode("utf-8", errors="replace")


def _kill_tree(proc) -> None:
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                           capture_output=True, timeout=10,
                           creationflags=_CREATE_NO_WINDOW)
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        proc.kill()
        proc.wait(5)
    except (OSError, subprocess.SubprocessError):
        pass


# ------------------------------------------------------------------ git ---

def _git_error(what: str, rc: int, output: str) -> str:
    if rc == RC_TIMEOUT:
        return f"{what} took too long. Check your connection and try again."
    if rc == 127:
        return "Git was not found. Install Git for Windows to sync."
    reason = _first_line(output)
    if reason.lower().startswith(("error: ", "fatal: ")):
        reason = reason.split(": ", 1)[1]
    return f"{what} failed" + (f": {reason}" if reason else ".")


def _same_path(a: str, b: str) -> bool:
    return bool(a and b) and (os.path.normcase(os.path.realpath(a))
                              == os.path.normcase(os.path.realpath(b)))


def locate(runner, folder: str) -> tuple:
    """(top folder, git common dir, why not) for a workspace folder, in one
    git call. `why not` is a sentence when the folder cannot be synced."""
    if not folder or not os.path.isdir(folder):
        return "", "", "The folder is missing."
    rc, out = runner(_git(folder, "rev-parse", "--path-format=absolute",
                          "--show-toplevel", "--git-common-dir"),
                     GIT_TIMEOUT_S)
    if rc != 0 and "path-format" in (out or ""):
        # git before 2.31: the same question without the option, whose
        # common dir may come back relative to the folder
        rc, out = runner(_git(folder, "rev-parse", "--show-toplevel",
                              "--git-common-dir"), GIT_TIMEOUT_S)
        lines = [ln.strip() for ln in (out or "").splitlines() if ln.strip()]
        if rc == 0 and len(lines) > 1:
            out = "\n".join([lines[0], os.path.join(folder, lines[1])])
    if rc == 127 or rc == RC_TIMEOUT:
        return "", "", _git_error("Reading the folder", rc, out)
    lines = [ln.strip() for ln in (out or "").splitlines() if ln.strip()]
    if rc != 0 or not lines:
        from .lanes import find_repo_root
        if rc != 0 and find_repo_root(folder):
            # a repository git refuses to read (dubious ownership, a
            # broken .git): not one Connect could fix, so say git's reason
            return "", "", _git_error("Reading the folder", rc, out)
        return "", "", NOT_A_REPO
    top = os.path.normpath(lines[0])
    common = os.path.normpath(lines[1]) if len(lines) > 1 else top
    return top, common, ""


def _fetch(runner, top: str, remote: str) -> tuple:
    rc, out = runner(_git(top, "fetch", "--quiet", remote), FETCH_TIMEOUT_S)
    if rc != 0 and rc != RC_TIMEOUT and ".lock" in (out or ""):
        time.sleep(LOCK_RETRY_S)
        rc, out = runner(_git(top, "fetch", "--quiet", remote),
                         FETCH_TIMEOUT_S)
    return rc, out


def sync_folder(runner, top: str, app_repo: str = "", updating=None,
                app_busy: bool = False, merge_lock=None,
                fetched: bool = False) -> Result:
    """Fetch and fast-forward one checkout. Never raises. `app_repo` is the
    folder AI Hive runs from and `app_busy` says AI Hive is updating itself
    (see AI HIVE'S OWN FOLDER). `updating(res)` is called right before the
    fast-forward, once it is known there is something to pull, so the
    window can say so while it runs. `merge_lock` is held around the
    fast-forward (see WORKSPACES SHARING A REPOSITORY). `fetched` says
    `link_upstream` fetched the remote a moment ago: no second fetch."""
    res = Result(top, Outcome.SKIPPED)
    is_app = bool(app_repo) and _same_path(top, app_repo)

    def done(outcome: Outcome, detail: str) -> Result:
        res.outcome, res.detail = outcome, detail
        return res

    if is_app and app_busy:
        return done(Outcome.SKIPPED,
                    "AI Hive is updating itself right now. Sync again once "
                    "it is done.")
    branch = _branch_now(runner, top)
    if not branch:
        return done(Outcome.SKIPPED,
                    "Not on a branch (detached HEAD), so there is nothing "
                    "to move forward.")
    res.branch = branch
    rc, out = runner(_git(top, "config", "--get", f"branch.{branch}.remote"),
                     GIT_TIMEOUT_S)
    remote = _first_line(out) if rc == 0 else ""
    # every read below names the branch, never HEAD: a switch during the
    # seconds-long fetch must not mix two branches' data
    rc, out = runner(_git(top, "rev-parse", "--abbrev-ref",
                          "--symbolic-full-name", f"{branch}@{{upstream}}"),
                     GIT_TIMEOUT_S)
    res.upstream = upstream = _first_line(out) if rc == 0 else ""
    if not remote or not upstream:
        return done(Outcome.SKIPPED,
                    f"The branch '{branch}' does not track a branch on "
                    "GitHub.")
    if remote != "." and not fetched:
        rc, out = _fetch(runner, top, remote)
        if rc != 0:
            return done(Outcome.FAILED,
                        _git_error(f"Fetching from {remote}", rc, out))
    # one call for both: every read below names these commits, not the
    # refs, so another fetch landing meanwhile cannot widen the merge
    rc, out = runner(_git(top, "rev-parse", f"refs/heads/{branch}^{{commit}}",
                          f"{branch}@{{upstream}}^{{commit}}"), GIT_TIMEOUT_S)
    shas = [ln.strip() for ln in (out or "").splitlines() if ln.strip()]
    if rc != 0 or len(shas) != 2:
        rc, out = runner(_git(top, "rev-parse", "--verify", "--quiet",
                              f"refs/heads/{branch}^{{commit}}"),
                         GIT_TIMEOUT_S)
        if rc != 0 or not _first_line(out):
            return done(Outcome.SKIPPED, f"The branch '{branch}' has no "
                                         "commits yet.")
        return done(Outcome.FAILED, f"Could not read {upstream} after the "
                                    "fetch.")
    head, target = shas
    res.old_head = res.new_head = head
    rc, out = runner(_git(top, "rev-list", "--left-right", "--count",
                          f"{head}...{target}"), GIT_TIMEOUT_S)
    parts = out.split() if rc == 0 else []
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        return done(Outcome.FAILED, _git_error("Comparing with GitHub",
                                               rc, out))
    ahead, behind = int(parts[0]), int(parts[1])
    res.behind, res.ahead = behind, ahead
    # the fetch took a while: a switch meanwhile must not get an answer
    # about the branch it left ("up to date") either. Counted first, so a
    # skip with commits waiting still needs_attention (a launch sync shows
    # it)
    moved = _moved_text(runner, top, branch, head)
    if moved:
        return done(Outcome.SKIPPED, moved)
    if behind == 0:
        if ahead:
            return done(Outcome.UP_TO_DATE,
                        f"Up to date. {commits_text(ahead)} on '{branch}' "
                        "not pushed yet.")
        return done(Outcome.UP_TO_DATE, "Up to date.")
    if ahead:
        return done(Outcome.SKIPPED,
                    f"'{branch}' has {commits_text(ahead)} GitHub lacks and "
                    f"GitHub has {commits_text(behind)} it lacks. Merge them "
                    "by hand.")
    if is_app:
        why = self_update.blocked_reason(runner, top, target)
        if why:
            return done(Outcome.SKIPPED, why)
        rc, _ = runner(_git(top, "diff", "--quiet", head, target, "--",
                            "requirements.txt"), GIT_TIMEOUT_S)
        if rc != 0:
            return done(Outcome.SKIPPED,
                        "This update of AI Hive needs new Python packages. "
                        "Use the update button beside the version.")
    if updating is not None:
        try:
            updating(res)
        except Exception:  # noqa: BLE001 - a notice never stops the sync
            pass
    with merge_lock if merge_lock is not None else contextlib.nullcontext():
        # the merge moves whatever is checked out NOW: make sure that is
        # still the branch and commit read above (see A BRANCH SWITCHED
        # MID-SYNC)
        moved = _moved_text(runner, top, branch, head)
        if moved:
            return done(Outcome.SKIPPED, moved)
        # --no-overwrite-ignore: by default git silently replaces an ignored
        # file (a global .vscode/ ignore, say) that the new commits track
        rc, out = runner(_git(top, "merge", "--ff-only", "--quiet",
                              "--no-overwrite-ignore", target),
                         MERGE_TIMEOUT_S)
    if rc != 0:
        text = out or ""
        refused = _overwrite_text(text, f"GitHub has {commits_text(behind)}")
        if refused:
            return done(Outcome.SKIPPED, refused)
        if "index.lock" in text:
            return done(Outcome.FAILED,
                        "Another git command was running in this folder. "
                        "Sync again in a moment.")
        return done(Outcome.FAILED, _git_error("Moving forward", rc, text))
    now_branch, now_head = _checked_out(runner, top)
    if now_branch != branch or now_head != target:
        # the checkout changed between the check above and git's index
        # lock. Say only what the refs prove; never undo anything
        rc, out = runner(_git(top, "rev-parse", "--verify", "--quiet",
                              f"refs/heads/{branch}^{{commit}}"),
                         GIT_TIMEOUT_S)
        res.new_head = _first_line(out) if rc == 0 else ""
        now = f"'{now_branch}'" if now_branch else "a detached HEAD"
        if res.new_head == target:
            res.pulled = behind
            return done(Outcome.UPDATED,
                        f"Pulled {commits_text(behind)} into '{branch}'. The "
                        f"folder is now on {now}.")
        if res.new_head == head:
            return done(Outcome.FAILED,
                        f"The folder's checkout changed during the sync, so "
                        f"which branch git moved is not certain. '{branch}' "
                        f"did not move; the folder is now on {now}. Check it "
                        f"before you push.")
        return done(Outcome.FAILED,
                    f"'{branch}' changed during the sync and is now at "
                    f"{res.new_head[:7] or 'an unreadable commit'}, neither "
                    f"where it was nor what GitHub has. The folder is on "
                    f"{now}. Check it before you push.")
    res.new_head, res.pulled = target, behind
    return done(Outcome.UPDATED, f"Pulled {commits_text(behind)} into "
                                 f"'{branch}'.")


def _branch_now(runner, top: str) -> str:
    """The checked-out branch's name, "" on a detached HEAD. Read as the
    full ref and cut: `symbolic-ref --short` says "heads/main" when a tag is
    also named main, which no branch comparison or `refs/heads/` matches."""
    rc, out = runner(_git(top, "symbolic-ref", "--quiet", "HEAD"),
                     GIT_TIMEOUT_S)
    ref = _first_line(out) if rc == 0 else ""
    return ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else ""


def _moved_text(runner, top: str, branch: str, head: str) -> str:
    """Why the sync must stop when the folder is no longer on `branch` at
    `head`, else ""."""
    now_branch, now_head = _checked_out(runner, top)
    if now_branch != branch:
        where = (f"switched to '{now_branch}'" if now_branch
                 else f"left '{branch}'")
        return f"The folder {where} while syncing. Sync again."
    if now_head != head:
        return f"'{branch}' moved while syncing. Sync again."
    return ""


def _checked_out(runner, top: str) -> tuple:
    """(branch, commit) checked out right now, "" for each it can't read
    (a detached HEAD has no branch, an unborn branch no commit)."""
    branch = _branch_now(runner, top)
    rc, out = runner(_git(top, "rev-parse", "--verify", "--quiet",
                          "HEAD^{commit}"), GIT_TIMEOUT_S)
    return branch, _first_line(out) if rc == 0 else ""


def _examples(paths: list) -> str:
    """" (for example a and b)" naming the first one or two paths."""
    return f" (for example {refusal_examples(paths)})" if paths else ""


def _overwrite_text(text: str, lead: str) -> str:
    """The user's sentence for git refusing to overwrite files in the
    folder, or "" when it did not refuse. `lead` says what the incoming
    commits are ("GitHub has 2 commits"). Each kind of blocker gets its own
    advice: an ignored .env must not be "committed or discarded"."""
    found = overwrite_refusal(text)
    if not found:
        return ""
    local, other = found.get("local"), found.get("untracked")
    if local and other is not None:
        return (f"{lead}, but they change files with local changes "
                f"here{_examples(local)} and would replace files git does "
                f"not track or ignores{_examples(other)}. Commit or discard "
                "the changes and move the other files aside, then sync "
                "again.")
    if local is not None:
        return (f"{lead}, but they change files with local changes "
                f"here{_examples(local)}. Commit or discard those, then "
                "sync again.")
    return (f"{lead} that would replace files here that git does not track "
            f"or ignores{_examples(other)}. Move them aside, then sync "
            "again.")


def _remote_default(runner, top: str, remote: str) -> str:
    """The branch the remote's HEAD names ("main"), or ""."""
    rc, out = runner(_git(top, "ls-remote", "--symref", remote, "HEAD"),
                     FETCH_TIMEOUT_S)
    for line in (out or "").splitlines() if rc == 0 else ():
        if line.startswith("ref: refs/heads/") and line.endswith("HEAD"):
            return line[len("ref: refs/heads/"):].split()[0]
    return ""


def _has_ref(runner, top: str, ref: str) -> bool:
    rc, _ = runner(_git(top, "rev-parse", "--verify", "--quiet", ref),
                   GIT_TIMEOUT_S)
    return rc == 0


# link_upstream's answer when it tied the branch and fetched its remote:
# sync_folder carries on without fetching again
LINKED = "linked"


def link_upstream(runner, top: str, updating=None, merge_lock=None):
    """Tie a folder the user just connected to its remote (see A FOLDER
    JUST CONNECTED). None when `sync_folder` should carry on (the branch
    already tracks one, or there is nothing to tie), LINKED when it should
    carry on and the remote was just fetched, else the final Result. Never
    raises from git."""
    res = Result(top, Outcome.SKIPPED)

    def done(outcome: Outcome, detail: str) -> Result:
        res.outcome, res.detail = outcome, detail
        return res

    branch = _branch_now(runner, top)
    if not branch:
        return None                 # detached: sync_folder says so
    res.branch = branch
    rc, out = runner(_git(top, "config", "--get", f"branch.{branch}.remote"),
                     GIT_TIMEOUT_S)
    if rc == 0 and _first_line(out):
        return None                 # it tracks a branch already
    rc, out = runner(_git(top, "remote"), GIT_TIMEOUT_S)
    remotes = [ln.strip() for ln in (out or "").splitlines() if ln.strip()]
    remote = ("origin" if "origin" in remotes
              else remotes[0] if len(remotes) == 1 else "")
    if rc != 0 or not remote:
        return None
    rc, out = _fetch(runner, top, remote)
    if rc != 0:
        return done(Outcome.FAILED,
                    _git_error(f"Fetching from {remote}", rc, out))
    lock = merge_lock if merge_lock is not None else contextlib.nullcontext()
    if _has_ref(runner, top, "HEAD^{commit}"):
        if not _has_ref(runner, top, f"refs/remotes/{remote}/{branch}"):
            return done(Outcome.SKIPPED,
                        f"GitHub has no branch '{branch}' yet. Push it to "
                        "put this folder's code there.")
        with lock:
            rc, out = runner(_git(top, "branch", "--quiet",
                                  f"--set-upstream-to={remote}/{branch}",
                                  branch), GIT_TIMEOUT_S)
        if rc != 0:
            return done(Outcome.FAILED,
                        _git_error(f"Tracking {remote}/{branch}", rc, out))
        return LINKED
    # no commits here yet: bring down the remote's branch
    target = branch
    if not _has_ref(runner, top, f"refs/remotes/{remote}/{target}"):
        target = _remote_default(runner, top, remote)
        if target and not _has_ref(runner, top,
                                   f"refs/remotes/{remote}/{target}"):
            target = ""
    if not target:
        return done(Outcome.SKIPPED,
                    "The repository on GitHub is empty. Commit here and "
                    "push to fill it.")
    res.branch, res.upstream = target, f"{remote}/{target}"
    rc, out = runner(_git(top, "rev-list", "--count",
                          f"refs/remotes/{remote}/{target}"), GIT_TIMEOUT_S)
    count = _first_line(out) if rc == 0 else ""
    count = int(count) if count.isdigit() else 0
    res.behind = count
    if updating is not None:
        try:
            updating(res)
        except Exception:  # noqa: BLE001 - a notice never stops the sync
            pass
    with lock:
        # still the empty folder read above: once a commit or another
        # branch is checked out, a --track checkout would switch away
        now_branch, now_head = _checked_out(runner, top)
        if now_branch != branch or now_head:
            return done(Outcome.SKIPPED, "The folder changed while syncing. "
                                         "Sync again.")
        # --no-overwrite-ignore: see sync_folder's merge. -b names the
        # branch: bare --track derives it from the remote ref, and a custom
        # fetch refspec (refs/remotes/origin/vendor/*) makes that differ
        rc, out = runner(_git(top, "checkout", "--quiet",
                              "--no-overwrite-ignore", "-b", target,
                              "--track", f"{remote}/{target}"),
                         MERGE_TIMEOUT_S)
    if rc != 0:
        found = overwrite_refusal(out)
        if found:
            paths = [p for ps in found.values() for p in ps]
            return done(Outcome.SKIPPED,
                        "Files in this folder, ignored by git or not, have "
                        f"the same names as files on GitHub"
                        f"{_examples(paths)}. Move them aside, then sync "
                        "again.")
        return done(Outcome.FAILED,
                    _git_error(f"Checking out {remote}/{target}", rc, out))
    now_branch, res.new_head = _checked_out(runner, top)
    if now_branch != target:
        now = f"'{now_branch}'" if now_branch else "a detached HEAD"
        return done(Outcome.FAILED,
                    f"Brought down '{target}' from GitHub, but the folder is "
                    f"now on {now}. Check it before you commit.")
    res.pulled, res.behind = count, 0
    return done(Outcome.UPDATED, f"Brought down '{target}' from GitHub "
                                 f"({commits_text(count)}).")


def commits_text(n: int) -> str:
    return f"{n} commit" if n == 1 else f"{n} commits"


# ----------------------------------------------------------- many folders ---

def connection(runner, folder: str) -> tuple:
    """`locate` plus whether the checkout has a remote: (top, git common
    dir, why not, connected). A folder outside any repository, or one whose
    repository has no remote, is not connected (see ONLY CONNECTED
    FOLDERS); `why not` then says which. A `git remote` that fails says
    nothing either way, so the folder counts as connected and its sync
    gives the reason."""
    top, common, why = locate(runner, folder)
    if why == NOT_A_REPO:
        return "", "", NOT_A_REPO_TEXT, False
    if why:
        return top, common, why, True
    rc, out = runner(_git(top, "remote"), GIT_TIMEOUT_S)
    if rc == 0 and not (out or "").strip():
        return top, common, NO_REMOTE_TEXT, False
    return top, common, "", True


def plan(runner, workspaces, parallel: int = MAX_PARALLEL) -> Plan:
    """Read every workspace folder (in parallel) and group what can sync.
    `workspaces` is [(ws id, name, folder)] in sidebar order. A folder that
    is not connected gets a NOT_CONNECTED result and is never synced. Never
    raises."""
    def look(folder):
        try:
            return connection(runner, folder)
        except Exception as e:  # noqa: BLE001 - one folder never stops all
            return "", "", f"Could not read the folder: {e}", True

    items = list(workspaces)
    if items:
        with ThreadPoolExecutor(max_workers=max(1, min(parallel,
                                                       len(items)))) as ex:
            found = list(ex.map(look, [folder for _i, _n, folder in items]))
    else:
        found = []
    p = Plan()
    for (ws_id, name, folder), (top, common, why, linked) in zip(items,
                                                                 found):
        key = (os.path.normcase(os.path.realpath(top)) if top
               else "?" + (folder or name))
        if key not in p.names:
            p.order.append(key)
            p.names[key], p.ids[key] = [], []
            if not linked:
                p.results[key] = Result(top or folder, Outcome.NOT_CONNECTED,
                                        why)
            elif why:
                p.results[key] = Result(top or folder, Outcome.SKIPPED, why)
            else:
                p.groups.setdefault(common, []).append((key, top))
        p.names[key].append(name)
        p.ids[key].append(ws_id)
    return p


def _tell(progress, p: Plan, event: str, res: Result, key) -> None:
    if progress is None:
        return
    res.names, res.ids = p.names[key], p.ids[key]
    try:
        progress(event, res)
    except Exception:  # noqa: BLE001 - a notice never stops the sync
        pass


def tell_unsyncable(p: Plan, progress) -> None:
    """A "done" event for each folder `plan` already decided."""
    for key, res in list(p.results.items()):
        _tell(progress, p, "done", res, key)


def run_group(runner, p: Plan, items, app_repo: str = "", progress=None,
              app_busy: bool = False, merge_lock=None,
              link: bool = False) -> list:
    """Sync one group's checkouts, one after the other: [(key, Result)].

    `progress(event, result)` runs on this (worker) thread: "checking" as a
    checkout's sync starts, "updating" right before its fast-forward and
    "done" with its final result. The window turns these into the notice
    over each workspace. `link` first ties a folder the user just connected
    to its remote (`link_upstream`). Never raises."""
    out = []
    for key, top in items:
        _tell(progress, p, "checking", Result(top, Outcome.SKIPPED), key)
        try:
            res = None
            if link:
                res = link_upstream(
                    runner, top,
                    lambda r, k=key: _tell(progress, p, "updating", r, k),
                    merge_lock)
            if res is None or res is LINKED:
                res = sync_folder(
                    runner, top, app_repo,
                    lambda r, k=key: _tell(progress, p, "updating", r, k),
                    app_busy, merge_lock, fetched=res is LINKED)
        except Exception as e:  # noqa: BLE001
            res = Result(top, Outcome.FAILED,
                         f"The sync stopped unexpectedly: {e}")
        _tell(progress, p, "done", res, key)
        out.append((key, res))
    return out


def sync_all(runner, workspaces, app_repo: str = "",
             parallel: int = MAX_PARALLEL, progress=None,
             app_busy: bool = False, link: bool = False) -> list:
    """`plan`, then every group on a thread pool: the results in sidebar
    order, one per checkout (workspaces sharing one carry all their names
    and ids). Never raises."""
    p = plan(runner, workspaces, parallel)
    tell_unsyncable(p, progress)
    pairs = []
    if p.groups:
        workers = max(1, min(parallel, len(p.groups)))
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for got in ex.map(lambda items: run_group(
                    runner, p, items, app_repo, progress, app_busy,
                    None, link),
                    p.groups.values()):
                pairs += got
    return p.finish(pairs)


def needs_attention(res: Result) -> bool:
    """A result the user should hear about even from a sync nobody clicked:
    GitHub has commits this folder could not take, or git failed. A folder
    that simply has nothing to track (no upstream, not a repo) is quiet."""
    return (res.outcome is Outcome.FAILED
            or (res.outcome is Outcome.SKIPPED and res.behind > 0))


def summary(results) -> str:
    """One line: "2 updated, 3 up to date, 1 skipped"."""
    counts = {o: 0 for o in Outcome}
    for r in results:
        counts[r.outcome] += 1
    words = {Outcome.UPDATED: "updated", Outcome.UP_TO_DATE: "up to date",
             Outcome.SKIPPED: "skipped", Outcome.FAILED: "failed",
             Outcome.NOT_CONNECTED: "not connected"}
    parts = [f"{counts[o]} {words[o]}" for o in Outcome if counts[o]]
    return ", ".join(parts) or "No workspaces to sync."


def audit_line(res: Result, how: str = "click") -> str:
    """The session audit line for one result. `how` is what started the
    sync: "click" (the sidebar button) or "launch" (the Options switch)."""
    names = ", ".join(res.names) or "?"
    moved = (f" {res.old_head[:10]}..{res.new_head[:10]}"
             if res.outcome is Outcome.UPDATED else "")
    return (f"WS-SYNC {how} {res.outcome.value} [{names}] {res.folder}"
            f"{' on ' + res.branch if res.branch else ''}{moved}: "
            f"{res.detail}")
