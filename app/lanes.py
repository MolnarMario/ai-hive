"""Agent lanes: a private git worktree ("lane") per agent.

The original specs are in git history (`.scratch/agent-lanes/`, removed in
0.35.0); this docstring and the code are current. Every agent in a
workspace used to share one checkout, one index and one branch, so agents
reset, restaged and committed each other's work. A laned agent works in its
own worktree on its own branch instead:

    folder  <parent>\\<repo>.lanes\\<slug>-<uid6>\\
    branch  hive/<slug>-<uid6>

`<uid6>` is the first 6 hex chars of `AgentSpec.uid`, so two agents with one
name still get different folders and branches. Both are recorded in
`AgentSpec.lane` when the lane is created and NEVER recomputed from the
agent's name: a rename (only ever by the user) moves nothing.

Qt-free and stdlib only. Every git call goes through `RUNNER` (tests inject a
recording one) with CREATE_NO_WINDOW and a timeout. Every MUTATING function
here (`create_lane`, `repair_lane`, `remove_lane`, `retire_lane`) must run
through `app.lane_ops.LaneOps`, which serializes them per repository: git
takes locks in the shared git dir and parallel calls fail on them.

Step 0 findings, measured here on 2026-10-02 (git 2.51.2, Claude Code
2.1.287), not assumed:

* `git worktree remove` (no --force) FOLLOWS a directory junction inside the
  worktree and deletes everything in its target. A lane with a `.venv`
  junction emptied the real `.venv` of the main checkout. So `remove_lane`
  unlinks its own junctions first (`os.rmdir` removes only the link) and then
  refuses while ANY directory link is left anywhere in the lane, or while
  any folder in it could not be read (`directory_links` fails closed).
* `git worktree add` took about 70 ms on a small repo.
* `git worktree remove` can't delete a path over about 260 characters
  ("Filename too long") unless `core.longpaths` is on, and Git for Windows
  leaves it off. An Android build's output reaches 295. By then git has
  already deleted other files, and it unregisters the worktree anyway, so
  what stays is a plain folder no git command can finish removing (measured
  2026-12-25, git 2.56.0). Every removal goes through `_worktree_remove`,
  which turns it on for that one command. A removal that still fails halfway
  (a locked file) is LaneError("partial").
* `claude --resume <id>` finds a conversation from ANY folder and keeps
  appending to its original transcript file, with the new cwd on the new
  records. So a lane's path stays fixed for AI Hive's own sake rather than
  the CLI's: every transcript reader (titles, context usage, the model chip,
  session sync, the resume picker) looks the conversation up by the agent's
  cwd, and the conversation itself says which checkout the agent works in.
  An agent moved back to the main checkout would edit it while believing it
  is in its lane.

Sharing a lane: the user can put more agents in an existing lane (New
Agent's Share lane, a laneless card's Restart in another agent's lane).
They all record the same lane dict, and nothing else changes for them:
each commits, reviews and flags "Task done" as usual. What counts lanes
counts that one once (`same_lane`): the overlap checks never pair it with
itself, Ship finished lanes lists it once, and only its last agent's close
retires it (MainWindow._retire_lane). The integrator's lane is never
shared: it merges the other lanes into its own branch.

Shared state never lives in a lane: the board and every later lane file stay
in the workspace's own `.aihive\\` folder, addressed by absolute path (see
"Where shared state lives" in the spec). `.aihive/` is also added to the
shared `info/exclude`, so a stray copy inside a lane can never be committed.

Junctions: `.venv`, `venv` and `node_modules` are linked into a new lane when
they exist at the repo root AND git ignores them, so the project's usual test
command works unchanged in a lane. They point at the main checkout's copy: an
install run inside a lane writes there. Other gitignored local files (a
`.env`) are COPIED into a new lane when the repo's `.worktreeinclude` names
them (gitignore syntax, the same file and rule Claude Code's own worktrees
use). The lane records which ones it got, in its own git folder, so closing
a card keeps a lane whose copy was edited OR deleted (`local_changes`), and
keeps it too when that check can't finish.

Awareness (Phase 2, bottom of this file): `snapshot_repo` reads every lane
of a repo (head, ahead/behind, committed and uncommitted files, what the
base changed since the fork) and finds overlaps: files two lanes both
changed, and files a lane changed that the base changed too. When both
sides committed, a real in-memory merge (`git merge-tree --write-tree`, git
2.38+) says whether they CONFLICT. All of it is read-only and lock-free, so
app/lane_service.py polls it off the LaneOps queue. The same read finds the
lane's newest commit whose message has a line saying just "Task done"
(`DONE_GREP`): the agent's flag that its slice of work is finished. A flag
that came in by merging another lane's branch is that lane's, not this
one's (`_own_flag`). The flag is only the agent's word, so AI Hive checks
it (`_done_issues`): a finished `aihive-review` must have seen exactly the
flagged commit's files, against a base the flag contains, with nothing
left uncommitted. A flag that fails shows as "done-unverified", and
Auto-ship waits for it. The
lane chip shows it, and the integrator ships it when the user asks, or
when the user's Auto-ship sees every lane it waits for done
(app/auto_ship.py, and app/staged_ship.py for groups in an approved order).
The integrator merges that commit, not the head, so a flagged lane's chip
takes its conflicts from the flagged commit (`_ship_overlaps`), while the
agent's own notices keep following its head, where it works.
A lane with nothing the base lacks also reports its agent's newest own
commit (from the branch's reflog) once the base has it (`_landed_commit`):
the lane chip says "merged" (`LaneView.merged`), and the integrator chip's
Close merged agents closes those agents.

A message waiting for lanes (app/event_wait.py) builds on the same reads:
`work_facts` answers what its LaneView can't, and `bring_in` updates the
recipient's lane before it is sent.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass, field, replace

LANES_SUFFIX = ".lanes"
BRANCH_PREFIX = "hive/"
JUNCTION_NAMES = (".venv", "venv", "node_modules")
EXCLUDE_LINE = ".aihive/"
SLUG_MAX = 24

READ_TIMEOUT = 15.0
# a worktree add checks out the whole tree, which on a big repo is not quick
WRITE_TIMEOUT = 300.0
# how long a retire waits for the closed agent's processes to exit: Windows
# refuses to delete a folder that is some process's working directory
EXIT_WAIT_S = 10.0

CREATE_NO_WINDOW = 0x08000000

# a lane agent's "my task is finished" flag: a commit message line holding
# only "Task done" (any case, an optional full stop). `git log --grep`
# matches it per line, so a subject that mentions it in passing doesn't count.
DONE_MARK = "Task done"
DONE_GREP = r"^[[:space:]]*task done[.!]?[[:space:]]*$"
# what AI Hive checks a flag for (_done_issues), worded for the chip
DONE_ISSUES = {
    "unreviewed": "no finished aihive-review saw these exact files",
    "base": "the base it was reviewed against was never merged in",
    "dirty": "uncommitted changes are left in the lane",
    "tests": "the tests failed on GitHub for these exact files",
    "tests_pc": "the tests failed on the test PC for these exact files",
    "tests_not_run": "the test PC could not run the tests for these exact "
                     "files",
}

# reflog actions that record a commit made in the lane. The branch's
# creation ("branch: Created from") and a fast-forward to the base ("merge
# origin/main: Fast-forward") point it at base commits nobody made there.
OWN_COMMIT_ACTIONS = ("commit", "cherry-pick", "revert")
# reflog actions that can bring in commits made somewhere else: a merge of
# another lane's branch put that lane's "Task done" flag in this one, and
# a reset (`branch -f`, `switch -C` and `checkout -B` log "branch: Reset
# to") can point the branch at another lane's. A rebase is left out: it
# rewrites the lane's own commits too, so its own flag would read as foreign
MERGED_IN_ACTIONS = ("merge", "pull", "reset", "branch: Reset to")
# how far back a done check reads a branch's reflog
REFLOG_SCAN = 500


class LaneError(Exception):
    """A lane operation that did not happen. `code` says why, for the audit
    line: exists, base, git, dirty, local, unmerged, links, missing,
    location, moved, partial, shared, absent."""

    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


@dataclass
class GitResult:
    rc: int
    out: str = ""
    err: str = ""

    @property
    def ok(self) -> bool:
        return self.rc == 0


# The lane poll's own commands. Each only reads this repository (merge-tree
# adds loose objects), so it needs nothing the launcher sets up.
_LOCAL_READS = frozenset((
    "rev-parse", "for-each-ref", "status", "rev-list", "merge-base", "log",
    "diff", "merge-tree", "show-ref"))
_direct_git: list = []          # [path or ""], found once


def _find_direct_git() -> str:
    """The git.exe behind Git for Windows' launcher, or "". `Git\\cmd\\git.exe`
    (and `Git\\bin\\git.exe`) only starts a second git.exe and waits, so each
    call costs two processes, and a timeout kills the launcher alone. The
    real one reads the same config and finds its own helpers and `sh`
    (compared on 2.56.0: `config --list --show-origin`, `--exec-path` and a
    child's environment). Fetches and every write keep the launcher."""
    if sys.platform != "win32":
        return ""
    folder = os.path.dirname(shutil.which("git") or "")
    if os.path.basename(folder).lower() not in ("cmd", "bin"):
        return ""
    for build in ("ucrt64", "mingw64", "clangarm64"):
        exe = os.path.join(os.path.dirname(folder), build, "bin", "git.exe")
        if os.path.isfile(exe):
            return exe
    return ""


def _git_exe(args: list) -> str:
    """What to run for `args`: the real git.exe for a local read, else the
    `git` on PATH. A Git update can move the real one, so it is looked up
    again when it is gone."""
    verb = next((a for a in args if not a.startswith("-")), "")
    if verb not in _LOCAL_READS:
        return "git"
    if not _direct_git or (_direct_git[0]
                           and not os.path.isfile(_direct_git[0])):
        _direct_git[:] = [_find_direct_git()]
    return _direct_git[0] or "git"


def _subprocess_git(args: list, cwd: str, timeout: float) -> GitResult:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"     # never wait on a credential prompt
    # Git Credential Manager ignores GIT_TERMINAL_PROMPT and can open a GUI
    # sign-in window from a background fetch
    env["GCM_INTERACTIVE"] = "never"
    try:
        proc = subprocess.run(
            [_git_exe(args), *args], cwd=cwd or None,
            capture_output=True, timeout=timeout, env=env,
            creationflags=CREATE_NO_WINDOW if sys.platform == "win32" else 0)
    except (OSError, subprocess.SubprocessError) as exc:
        return GitResult(-1, "", f"{type(exc).__name__}: {exc}")
    # Not text mode: it turns a carriage return inside a line into a line
    # break, and a diff's line then falls apart into pieces with no sign.
    out = proc.stdout.decode("utf-8", "replace").replace("\r\n", "\n")
    err = proc.stderr.decode("utf-8", "replace").replace("\r\n", "\n")
    return GitResult(proc.returncode, out.strip(),
                     err.replace("\r", "\n").strip())


# callable(args, cwd, timeout) -> GitResult. Replaced by tests.
RUNNER = _subprocess_git


# .failed: calls on this thread that gave no answer (see _remember)
_calls = threading.local()


def git(args: list, cwd: str, timeout: float = READ_TIMEOUT) -> GitResult:
    r = RUNNER(list(args), cwd, timeout)
    if r.rc not in (0, 1):      # 1 is an answer: "no", or "conflicts"
        _calls.failed = getattr(_calls, "failed", 0) + 1
    return r


def _norm(path: str) -> str:
    return os.path.normcase(os.path.normpath(path)) if path else ""


def same_path(a: str, b: str) -> bool:
    return bool(a) and bool(b) and _norm(a) == _norm(b)


# ------------------------------------------------------------ discovery ---

def find_repo_root(path: str) -> str:
    """The repository folder that contains `path`, or "" when there is none.

    Found by walking up to the first folder holding a `.git` entry (a folder
    in a main checkout, a file in a worktree or submodule), WITHOUT running
    git. The New Agent dialog and the workspace header ask this to decide
    whether to offer a lane, and with no lane anywhere AI Hive must start no
    git process at all. Like git, the walk never goes up into a folder named
    in GIT_CEILING_DIRECTORIES: a folder git calls no repository is none
    here either. With ceilings set, the walk follows the RESOLVED path, as
    Git for Windows resolves its cwd through junctions, and the root found
    comes back in the caller's spelling when one of `path`'s own parents
    resolves to it (lane cwd mapping compares the two forms)."""
    try:
        cur = os.path.abspath(path)
    except (TypeError, ValueError):
        return ""
    if not os.path.isdir(cur):
        return ""
    if not os.environ.get("GIT_CEILING_DIRECTORIES"):
        return _walk_up(cur, None)
    real = _real(cur)
    ceilings = _ceiling_dirs(os.path.splitdrive(real)[0])
    root = _walk_up(real, ceilings)
    if not root:
        return ""
    key = os.path.normcase(root)
    alias = cur
    while True:     # the caller's spelling of the same folder, if it has one
        if os.path.normcase(_real(alias)) == key:
            return alias
        parent = os.path.dirname(alias)
        if parent == alias:
            return root
        alias = parent


def _walk_up(cur: str, ceilings) -> str:
    """The first folder from `cur` up holding a `.git` entry, never going up
    into a ceiling (`ceilings` = (resolved, literal) from _ceiling_dirs)."""
    resolved, literal = ceilings or (set(), set())
    while True:
        if os.path.exists(os.path.join(cur, ".git")):
            return cur
        parent = os.path.dirname(cur)
        if (parent == cur or os.path.normcase(parent) in resolved
                or parent.replace("\\", "/") in literal):
            return ""
        cur = parent


def _real(path: str) -> str:
    """`path` resolved through junctions and symlinks, in the plain form
    (no extended-length prefix) so two spellings of one folder compare
    equal."""
    try:
        path = os.path.realpath(path)
    except (OSError, ValueError):
        pass
    if path.startswith(_EXTENDED_UNC):
        return "\\\\" + path[len(_EXTENDED_UNC):]
    if path.startswith(_EXTENDED):
        return path[len(_EXTENDED):]
    return path


_EXTENDED = "\\\\?\\"            # the extended-length prefix
_EXTENDED_UNC = _EXTENDED + "UNC\\"


def _ceiling_dirs(drive: str) -> tuple:
    """GIT_CEILING_DIRECTORIES read the way git reads it, as (resolved,
    literal). Entries before the first empty entry are resolved through
    junctions and symlinks, and one that starts with a single slash names
    a folder on `drive`, the drive being searched. Entries after an empty
    entry are compared verbatim with the walk's path in git's forward-slash
    form, as git compares them, give or take one trailing forward slash.
    Relative entries are ignored."""
    raw = os.environ.get("GIT_CEILING_DIRECTORIES", "")
    resolved, literal, resolve = set(), set(), True
    for p in raw.split(os.pathsep):
        if not p:
            resolve = False
            continue
        if not resolve:
            literal.add(p)
            if p.endswith("/"):
                literal.add(p[:-1])
            continue
        if p[:1] in ("\\", "/") and p[1:2] not in ("\\", "/"):
            p = drive + p
        if not os.path.isabs(p):
            continue
        resolved.add(os.path.normcase(_real(p)))
    return resolved, literal


repo_root = find_repo_root


def common_dir(path: str) -> str:
    """The shared git dir (`.git` of the main checkout) for any checkout of
    the repo, normalized for use as a key. "" when git can't say."""
    r = git(["rev-parse", "--path-format=absolute", "--git-common-dir"], path)
    return _norm(r.out) if r.ok and r.out else ""


def read_common_dir(path: str) -> str:
    """`common_dir` without running git, for callers on the GUI thread. A
    `.git` folder is the common dir. A `.git` file (a worktree) names its
    gitdir, whose `commondir` file, when present, points at the shared one,
    relative to the gitdir. "" when `path` is in no repo or a file is
    unreadable."""
    root = find_repo_root(path)
    if not root:
        return ""
    dot = os.path.join(root, ".git")
    if os.path.isdir(dot):
        return _norm(dot)
    try:
        with open(dot, encoding="utf-8", errors="replace") as fh:
            line = fh.readline().strip()
        if not line.startswith("gitdir:"):
            return ""
        gitdir = os.path.normpath(os.path.join(root, line[len("gitdir:"):]
                                               .strip()))
        common = os.path.join(gitdir, "commondir")
        if os.path.isfile(common):
            with open(common, encoding="utf-8", errors="replace") as fh:
                rel = fh.readline().strip()
            return _norm(os.path.join(gitdir, rel)) if rel else _norm(gitdir)
        return _norm(gitdir)
    except OSError:
        return ""


def ref_exists(repo: str, ref: str) -> bool:
    return git(["show-ref", "--verify", "--quiet", ref], repo).ok


def default_base(repo: str) -> str:
    """The branch lanes start from and merge back into: what origin/HEAD
    names, else `main` or `master`, else the main checkout's current branch.
    "" when the repo has no branch at all."""
    r = git(["symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"],
            repo)
    if r.ok and r.out.startswith("origin/"):
        return r.out[len("origin/"):]
    for name in ("main", "master"):
        if (ref_exists(repo, f"refs/remotes/origin/{name}")
                or ref_exists(repo, f"refs/heads/{name}")):
            return name
    r = git(["symbolic-ref", "--quiet", "--short", "HEAD"], repo)
    return r.out if r.ok else ""


def start_ref(repo: str, base: str) -> str:
    """Where a new lane branches from: `origin/<base>` when the remote has
    it (the shared truth, not a possibly stale local branch), else the local
    `<base>`. "" when neither exists."""
    if not base:
        return ""
    if ref_exists(repo, f"refs/remotes/origin/{base}"):
        return f"origin/{base}"
    if ref_exists(repo, f"refs/heads/{base}"):
        return base
    return ""


# ------------------------------------------------------------- planning ---

def slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    return s[:SLUG_MAX].strip("-") or "agent"


def lanes_dir_for(repo: str) -> str:
    """`<parent>\\<repo>.lanes`: beside the repo, never inside it, so a
    lane is not part of the main checkout's tree (tools that scan the
    project would otherwise index every lane too)."""
    repo = os.path.normpath(repo)
    return os.path.join(os.path.dirname(repo),
                        os.path.basename(repo) + LANES_SUFFIX)


@dataclass
class LanePlan:
    root: str
    branch: str
    repo: str
    cwd: str            # where the agent starts: root, or its subfolder

    def lane_dict(self) -> dict:
        # "base" is filled in by create_lane, which asks git for it
        return {"root": self.root, "branch": self.branch, "base": "",
                "repo": self.repo}


def plan_lane(repo: str, project_path: str, name: str, uid: str) -> LanePlan:
    """Folder, branch and starting folder for a new lane. Pure: no git, no
    filesystem writes. When the workspace is a subfolder of the repo, the
    agent starts in that same subfolder of its lane."""
    repo = os.path.normpath(repo)
    if not os.path.basename(repo):
        raise LaneError("location", f"no folder beside {repo} for lanes")
    tail = f"{slugify(name)}-{(uid or '')[:6] or '000000'}"
    root = os.path.join(lanes_dir_for(repo), tail)
    return LanePlan(root=root, branch=BRANCH_PREFIX + tail, repo=repo,
                    cwd=_mapped_cwd(root, repo, project_path))


def lane_cwd(lane: dict, project_path: str) -> str:
    """Where an agent of the workspace at `project_path` starts in an
    existing lane: its root, or the same subfolder of it. An agent that
    joins another agent's lane starts where that lane's own agent did."""
    return _mapped_cwd(lane["root"], lane["repo"], project_path)


def same_lane(a: dict, b: dict) -> bool:
    """True when two lane records name one worktree. The user can put more
    than one agent in a lane (New Agent's Share lane, the card's Restart in
    another agent's lane); every place that counts lanes counts it once."""
    return bool(a and b and a.get("root") and b.get("root")
                and same_path(a["root"], b["root"]))


def _mapped_cwd(root: str, repo: str, project_path: str) -> str:
    try:
        rel = os.path.relpath(os.path.normpath(project_path), repo)
    except ValueError:              # another drive
        rel = "."
    if rel in (".", "") or rel.startswith(".."):
        return root
    return os.path.join(root, rel)


def clean_lane(value) -> dict:
    """A persisted lane record, validated. Anything malformed is "no lane"
    rather than an exception on load."""
    if not isinstance(value, dict):
        return {}
    out = {k: value.get(k) for k in ("root", "branch", "base", "repo")}
    if not all(isinstance(out[k], str) and out[k]
               for k in ("root", "branch", "repo")):
        return {}
    if not isinstance(out["base"], str):
        out["base"] = ""
    return out


# ------------------------------------------------------------ junctions ---

def is_junction(path: str) -> bool:
    isj = getattr(os.path, "isjunction", None)
    if isj is not None:
        return isj(path)
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return bool(getattr(st, "st_file_attributes", 0) & 0x400) \
        and not os.path.islink(path)


def _make_junction(src: str, dst: str) -> None:
    try:
        import _winapi
        _winapi.CreateJunction(src, dst)
        return
    except (ImportError, AttributeError):
        pass
    proc = subprocess.run(["cmd", "/c", "mklink", "/J", dst, src],
                          capture_output=True, text=True,
                          creationflags=CREATE_NO_WINDOW)
    if proc.returncode != 0:
        raise OSError(proc.stderr.strip() or "mklink failed")


def link_junctions(repo: str, root: str) -> list:
    """Link the repo root's ignored `.venv` / `venv` / `node_modules` into
    the lane. Returns the names linked. Best-effort: a missing link costs a
    reinstall in the lane, never data."""
    made = []
    for name in JUNCTION_NAMES:
        src = os.path.join(repo, name)
        dst = os.path.join(root, name)
        if not os.path.isdir(src) or os.path.lexists(dst):
            continue
        # only an IGNORED folder: a tracked one is the lane's own business,
        # and an unignored link would show up in every `git status`
        if not git(["check-ignore", "-q", name], repo).ok:
            continue
        try:
            _make_junction(src, dst)
            made.append(name)
        except OSError:
            pass
    return made


def unlink_junctions(root: str) -> list:
    """Remove the lane's own junctions. `os.rmdir` on a junction removes the
    link and never touches its target. Raises LaneError if one can't go:
    removing the worktree with it in place would delete the target."""
    gone = []
    for name in JUNCTION_NAMES:
        path = os.path.join(root, name)
        if is_junction(path):
            try:
                os.rmdir(path)
            except OSError as exc:
                raise LaneError("links", f"could not unlink {path}: {exc}")
            gone.append(name)
    return gone


def _entry_is_junction(entry) -> bool:
    """`DirEntry.is_junction()` (3.12+), else the reparse attribute from an
    `lstat` that RAISES on error: `is_junction` maps an error to False, and
    the scan below must not read an unreadable entry as "no link"."""
    if hasattr(entry, "is_junction"):
        return entry.is_junction()
    st = os.lstat(entry.path)
    return bool(getattr(st, "st_file_attributes", 0) & 0x400) \
        and not entry.is_symlink()


def directory_links(root: str, limit: int = 20) -> list:
    """Every junction or directory symlink inside `root`, not followed.
    `git worktree remove` descends into these and deletes their targets.

    Fails closed: a folder or entry it can't inspect raises
    LaneError("links") naming the path, since an unread subtree may hold a
    link. Stopping at `limit` is fine, any link found already refuses."""
    found, stack = [], [root]
    while stack and len(found) < limit:
        folder = stack.pop()
        try:
            entries = list(os.scandir(folder))
        except OSError as exc:
            raise LaneError("links", f"could not inspect {folder}: {exc}")
        for entry in entries:
            try:
                junction = _entry_is_junction(entry)
                link = junction or (entry.is_symlink() and entry.is_dir())
                if link:
                    found.append(entry.path)
                elif entry.is_dir(follow_symlinks=False):
                    stack.append(entry.path)
            except OSError as exc:
                raise LaneError("links",
                                f"could not inspect {entry.path}: {exc}")
    return found


def ensure_exclude(repo: str) -> bool:
    """Add `.aihive/` to the shared `info/exclude` (it covers every worktree
    of the repo). A safety net for repos that don't gitignore `.aihive/`.
    Returns True when the line was added."""
    cd = common_dir(repo)
    if not cd:
        return False
    path = os.path.join(cd, "info", "exclude")
    try:
        text = ""
        if os.path.isfile(path):
            with open(path, encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        wanted = {".aihive", ".aihive/", "/.aihive", "/.aihive/"}
        if any(ln.strip() in wanted for ln in text.splitlines()):
            return False
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8", newline="\n") as fh:
            if text and not text.endswith("\n"):
                fh.write("\n")
            fh.write("# AI Hive shared coordination folder (agent lanes)\n"
                     f"{EXCLUDE_LINE}\n")
        return True
    except OSError:
        return False


# ------------------------------------------------------------ mutations ---

# git's headers over the files a merge or checkout refused to touch
_REFUSAL_HEADERS = ("would be overwritten", "would be removed by",
                    "would lose untracked files")


def overwrite_refusal(text: str) -> dict:
    """The files git refused to overwrite in a merge or checkout, by kind:
    {"local": [...], "untracked": [...]}, holding only the kinds it named,
    empty when it did not refuse. "local" is uncommitted changes to tracked
    files; "untracked" is files git does not track, ignored ones included:
    with `--no-overwrite-ignore` git lists those too, instead of silently
    replacing them, which is its default for ignored files a merge or
    checkout starts tracking. A directory the new commits replace while it
    holds untracked files is "untracked" too. One refusal can name both
    kinds. The paths are the tab-indented lines under each header."""
    found: dict = {}
    kind = ""
    for line in (text or "").splitlines():
        if line[:1] == "\t":
            # a path first: a file may be NAMED like a header. Only git's
            # indent goes: spaces at a name's ends are part of the name
            if kind and line[1:].strip():
                found[kind].append(line[1:])
        elif any(h in line for h in _REFUSAL_HEADERS):
            kind = "local" if "local changes" in line else "untracked"
            found.setdefault(kind, [])
        else:
            kind = ""
    return found


def refusal_examples(paths: list) -> str:
    """"a and b" or "a and b and others" for a user's sentence. A name with
    spaces at an end is quoted, so it reads as the file it is."""
    shown = [f'"{p}"' if p != p.strip() else p for p in paths[:2]]
    more = " and others" if len(paths) > 2 else ""
    return f"{' and '.join(shown)}{more}"


def _git_or_fail(args: list, cwd: str, timeout: float = WRITE_TIMEOUT) -> str:
    r = git(args, cwd, timeout)
    if not r.ok:
        raise LaneError("git", f"git {' '.join(args[:2])}: "
                               f"{r.err or r.out or r.rc}")
    return r.out


def _worktree_remove(root: str, repo: str) -> GitResult:
    """`git worktree remove`, able to delete paths over 260 characters (see
    the module docstring). Never `--force`. The caller has already unlinked
    the lane's junctions and refused any other directory link."""
    return git(["-c", "core.longpaths=true", "worktree", "remove", root],
               repo, WRITE_TIMEOUT)


def _half_removed(root: str, repo: str) -> bool:
    """After a failed `_worktree_remove`: the folder is still there but is
    no worktree any more. Its `.git` is gone, or git no longer lists it. A
    list git could not print proves nothing, so that is False."""
    if not os.path.isdir(root):
        return False
    if not os.path.lexists(os.path.join(root, ".git")):
        return True
    r = git(["worktree", "list", "--porcelain"], repo)
    return r.ok and not any(
        _same_dir(ln[len("worktree "):], root) for ln in _git_lines(r.out)
        if ln.startswith("worktree "))


def _same_dir(a: str, b: str) -> bool:
    """Two spellings of one folder: equal once normalized, or the same
    file on disk (a junction, a subst drive or a short name in one of them).
    Without the second test a lane reached through a junction would read as
    another repository's and never be repaired or started again."""
    if not a or not b:
        return False
    if _norm(a) == _norm(b):
        return True
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def is_worktree_of(root: str, repo: str) -> bool:
    """`root` is a checkout of `repo` (_is_worktree), for callers outside
    this module. False for an empty path."""
    return bool(root and repo) and _is_worktree(root, repo)


def _is_worktree(root: str, repo: str) -> bool:
    """`root` is a checkout of `repo`: its own top folder, with `repo`'s
    git common dir. The shape alone (a `.git` and a matching toplevel) also
    passed a standalone repository made at a kept lane path, and the old
    agent then resumed its lane conversation inside it while repair linked
    the shared junctions there. Repair, status, removal and the poll all go
    through here. One git call: the common dir comes with the toplevel, and
    `repo`'s is read from its files, with git asked only on a mismatch."""
    if not os.path.isdir(root) or not os.path.exists(os.path.join(root, ".git")):
        return False
    r = git(["rev-parse", "--path-format=absolute", "--show-toplevel",
             "--git-common-dir"], root)
    return r.ok and _checkout_of(_git_lines(r.out), root, repo)


def _git_lines(out: str) -> list:
    # git's own delimiter only: splitlines() also splits on U+2028 and the
    # like, which a Windows folder name may hold
    return [ln.rstrip("\r") for ln in out.split("\n")]


def _checkout_of(lines: list, root: str, repo: str) -> bool:
    """_is_worktree's test, on the toplevel and common dir `rev-parse`
    printed for `root` (the first two of `lines`)."""
    if len(lines) < 2 or not same_path(lines[0], root):
        return False
    mine = lines[1]
    return (_same_dir(mine, read_common_dir(repo))
            or _same_dir(mine, common_dir(repo)))


def _worktree_head(root: str, repo: str) -> tuple:
    """(_is_worktree(root, repo), the checkout's HEAD sha) for the lane
    poll, in one git call where it used to take two: HEAD rides on the
    rev-parse that reads the toplevel and common dir. The sha is None when
    that call failed (an unborn HEAD fails it whole), and then the answer
    is _is_worktree's own, so the caller reads HEAD the old way and an
    unreadable HEAD is still reported as one, never as a missing lane."""
    if not os.path.isdir(root) or not os.path.exists(os.path.join(root, ".git")):
        return False, None
    r = git(["rev-parse", "--path-format=absolute", "--show-toplevel",
             "--git-common-dir", "HEAD"], root)
    lines = _git_lines(r.out) if r.ok else []
    if len(lines) < 3 or not lines[2]:
        return _is_worktree(root, repo), None
    return _checkout_of(lines, root, repo), lines[2]


def _base_ref_sha(repo: str, base: str) -> tuple:
    """(start_ref(repo, base), the commit it names, the commit the LOCAL
    base branch names) in one git call where the poll used to take up to
    three (`show-ref` per candidate, then `rev-parse`). The local one is ""
    with no such branch and None when it wasn't read. for-each-ref prints
    only the refs that exist and never fails for a missing one. Its patterns
    also match below a name (refs/heads/main matches refs/heads/main/x), so
    only exact names count. Branch names can't hold the glob characters
    `*?[`. A failed call falls back to the separate reads."""
    if not base:
        return "", "", ""
    remote, local = f"refs/remotes/origin/{base}", f"refs/heads/{base}"
    r = git(["for-each-ref", "--format=%(objectname) %(refname)",
             remote, local], repo)
    if not r.ok:
        ref = start_ref(repo, base)
        if not ref:
            return "", "", None
        s = git(["rev-parse", ref], repo)
        return ref, (s.out if s.ok else ""), None
    found = {}
    for line in _git_lines(r.out):
        sha, _, name = line.partition(" ")
        found[name] = sha
    if remote in found:
        return f"origin/{base}", found[remote], found.get(local, "")
    if local in found:
        return base, found[local], found[local]
    return "", "", ""


def _foreign_checkout(root: str, repo: str) -> bool:
    """`root` is a git checkout whose git dir exists and is not `repo`'s
    (a standalone repository made at the lane path), as opposed to a broken
    or pruned worktree of `repo` itself."""
    if not os.path.exists(os.path.join(root, ".git")):
        return False
    mine = read_common_dir(root)
    return os.path.isdir(mine) and not _same_dir(mine, read_common_dir(repo))


def lane_folder_matches(lane: dict) -> bool:
    """The restore's identity check, on the GUI thread, so without git
    (`read_common_dir`): the folder at the lane's root is a checkout of the
    lane's repository. False when it has no `.git`, when either common dir
    can't be read, or when they differ. False only costs a repair on the
    lane queue, where `_is_worktree` asks git and passes an intact lane."""
    root, repo = lane.get("root") or "", lane.get("repo") or ""
    if not root or not os.path.exists(os.path.join(root, ".git")):
        return False
    return _same_dir(read_common_dir(root), read_common_dir(repo))


def create_lane(lane: dict, cwd: str = "") -> dict:
    """Create a NEW lane: `git worktree add --no-track -b <branch> <root>
    <start>`, then the junctions and the exclude line. Returns the lane
    record with its base filled in.

    Collisions fail and never reuse: an existing folder or branch raises
    LaneError("exists") and touches nothing. Attaching a new agent to an
    existing branch could hand it someone else's work.

    The branch gets NO upstream. Leaving out `--track` is not enough: from a
    remote-tracking start point git sets one anyway (`branch.autoSetupMerge`).
    With `origin/<base>` as its upstream, `git status` and a bare `git push`
    in the lane suggest `git push origin HEAD:<base>`, a push straight to the
    base that skips every review. `remove_lane` judges merged-ness itself.

    `cwd` is where the agent will start: the lane root, or the subfolder of
    it that matches a workspace in a subfolder of the repo. When the
    worktree doesn't contain that folder (it is untracked or ignored), the
    fresh lane is removed again and LaneError("location") raised, so the
    agent starts in the workspace folder rather than in a missing one."""
    root, branch, repo = lane["root"], lane["branch"], lane["repo"]
    if os.path.lexists(root):
        raise LaneError("exists", f"the folder {root} already exists")
    if not os.path.isdir(repo):
        raise LaneError("missing", f"the repository {repo} is gone")
    if ref_exists(repo, f"refs/heads/{branch}"):
        raise LaneError("exists", f"the branch {branch} already exists")
    base = default_base(repo)
    start = start_ref(repo, base)
    if not start:
        raise LaneError("base", "the repository has no branch to start from")
    try:
        os.makedirs(os.path.dirname(root), exist_ok=True)
    except OSError as exc:
        raise LaneError("location", f"could not create {os.path.dirname(root)}"
                                    f": {exc}")
    _git_or_fail(["worktree", "add", "--no-track", "-b", branch, root, start],
                 repo)
    if cwd and not os.path.isdir(cwd):
        kept = _discard_fresh_lane(root, branch, repo)
        raise LaneError("location", f"{os.path.relpath(cwd, root)} is not "
                                    f"tracked in the repository, so a lane "
                                    f"would not contain it"
                                    + (f" (the new lane {root} was kept: "
                                       f"{kept})" if kept else ""))
    link_junctions(repo, root)
    copy_worktree_includes(repo, root)
    ensure_exclude(repo)
    return {**clean_lane(lane), "base": base}


def _discard_fresh_lane(root: str, branch: str, repo: str) -> str:
    """Undo a create that turned out unusable. The lane is moments old and
    holds nothing, but the removal rules still apply: links first, no
    `--force`, and the branch only by compare-and-delete. Returns why the
    lane was kept, "" when git was asked to remove it."""
    head = git(["rev-parse", "HEAD"], root)
    try:
        unlink_junctions(root)
        links = directory_links(root)   # raises when the scan is incomplete
    except LaneError as exc:
        return str(exc)
    if links:
        return f"it contains links git would follow: {', '.join(links[:3])}"
    if _worktree_remove(root, repo).ok and head.ok:
        git(["update-ref", "-d", f"refs/heads/{branch}", head.out], repo)
    try:
        os.rmdir(os.path.dirname(root))     # only if it is now empty
    except OSError:
        pass
    return ""


def _drop_base_upstream(repo: str, branch: str, base: str) -> None:
    """Lanes made before `--no-track` track the base: unset that, so git
    stops suggesting a push to it. Any other upstream is the user's."""
    r = git(["rev-parse", "--abbrev-ref", f"{branch}@{{upstream}}"], repo)
    if r.ok and base and r.out in (base, f"origin/{base}"):
        git(["branch", "--unset-upstream", branch], repo)


def repair_lane(lane: dict) -> tuple:
    """Bring a recorded lane back at its IDENTICAL path: prune stale worktree
    records, then re-add the folder from the recorded branch, or recreate
    that branch from the base when it is gone (it was merged and deleted).
    Returns (lane record, recreated_branch). An intact lane is left alone.

    The one place that attaches to an existing branch on purpose: the branch
    is this agent's own, named in its persisted record."""
    root, branch, repo = lane["root"], lane["branch"], lane["repo"]
    if not os.path.isdir(repo):
        raise LaneError("missing", f"the repository {repo} is gone")
    git(["worktree", "prune"], repo, WRITE_TIMEOUT)
    base = lane.get("base") or default_base(repo)
    if _is_worktree(root, repo):
        _drop_base_upstream(repo, branch, base)
        link_junctions(repo, root)
        ensure_exclude(repo)
        return {**clean_lane(lane), "base": base}, False
    if os.path.lexists(root):
        if os.path.isdir(root) and not os.listdir(root):
            os.rmdir(root)
        elif _foreign_checkout(root, repo):
            # left exactly as it is, and the agent stays held
            raise LaneError("exists",
                            f"the folder at {root} belongs to another "
                            f"repository, so it was left alone")
        else:
            raise LaneError("exists",
                            f"{root} exists but is not this lane's worktree")
    os.makedirs(os.path.dirname(root), exist_ok=True)
    if ref_exists(repo, f"refs/heads/{branch}"):
        _git_or_fail(["worktree", "add", root, branch], repo)
        _drop_base_upstream(repo, branch, base)
        recreated = False
    else:
        start = start_ref(repo, base)
        if not start:
            raise LaneError("base", "the repository has no branch to start from")
        _git_or_fail(["worktree", "add", "--no-track", "-b", branch, root,
                      start], repo)
        recreated = True
    link_junctions(repo, root)
    copy_worktree_includes(repo, root)      # the re-added folder lost them
    ensure_exclude(repo)
    return {**clean_lane(lane), "base": base}, recreated


@dataclass
class LaneStatus:
    exists: bool
    head: str = ""
    ahead: int = 0
    behind: int = 0
    dirty: list = field(default_factory=list)
    # head is in the base, or its changes landed there as other commits
    # (_landed): removing loses nothing
    merged: bool = False
    base_ref: str = ""
    # ignored `.worktreeinclude` files changed or deleted in the lane, plus
    # LOCAL_UNCHECKED when they could not all be checked (local_changes)
    local: list = field(default_factory=list)

    def describe(self) -> str:
        """"3 unmerged commits and 2 modified files", for the close prompt."""
        parts = []
        if not self.merged and self.ahead:
            parts.append(f"{self.ahead} unmerged commit"
                         f"{'' if self.ahead == 1 else 's'}")
        elif not self.merged:
            parts.append("commits that are not in the base branch")
        if self.dirty:
            n = len(self.dirty)
            parts.append(f"{n} modified file{'' if n == 1 else 's'}")
        files = [p for p in self.local if p != LOCAL_UNCHECKED]
        if files:
            more = f" (+{len(files) - 3} more)" if len(files) > 3 else ""
            parts.append(f"local files changed: "
                         f"{', '.join(files[:3])}{more}")
        if len(files) < len(self.local):
            parts.append("local files that could not be checked")
        return " and ".join(parts)

    def dirty_paths(self) -> list:
        """The file names in `dirty`, which holds `status --porcelain` lines.
        The runner strips its output, so the first line may have lost the
        space in front of its status: split on whitespace instead of
        slicing. A rename gives its new name. A name git quoted (spaces at
        the ends, non-ASCII with core.quotePath) is unquoted back to UTF-8."""
        out = []
        for line in self.dirty:
            parts = line.strip().split(None, 1)
            if len(parts) < 2:
                continue
            path = parts[1].split(" -> ")[-1]
            if len(path) > 1 and path[0] == path[-1] == '"':
                path = _unquote_c(path[1:-1])
            out.append(path)
        return out


def _unquote_c(text: str) -> str:
    """git's C-style quoting undone: octal escapes back to the UTF-8 name,
    and `\\t`, `\\"` and `\\\\` back to themselves. The text as it was
    when it doesn't decode."""
    try:
        raw = text.encode("ascii").decode("unicode_escape")
        return raw.encode("latin-1").decode("utf-8")
    except (UnicodeError, ValueError):
        return text


def lane_status(lane: dict) -> LaneStatus:
    """Head, ahead/behind the base, dirty files and whether the head's work
    is already in the base (_in_base). Read-only: `status` runs with --no-optional-locks so
    it never writes the index."""
    root, branch, repo = lane["root"], lane["branch"], lane["repo"]
    base = lane.get("base") or default_base(repo)
    base_ref = start_ref(repo, base)
    present = _is_worktree(root, repo)      # once: both decisions read it
    if not present and _foreign_checkout(root, repo):
        # another repository at the lane path: the lane may only have moved
        # (`git worktree move`), so it is not "missing" and nothing may
        # retire it, or the branch it has checked out would be deleted
        raise LaneError("exists", f"the folder at {root} belongs to another "
                                  f"repository")
    if not present and lane_folder_matches(lane):
        # this lane's own checkout by its files, but git could not read it
        # (a timeout, a lock, a move in progress): unknown, never "missing"
        raise LaneError("git", f"could not read the lane at {root}")
    if not present:
        r = git(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"],
                repo)
        head = r.out if r.ok else ""
        st = LaneStatus(exists=False, head=head, base_ref=base_ref)
        st.merged = not head or _in_base(repo, head, base, base_ref)
        return st
    r = git(["rev-parse", "HEAD"], root)
    if not r.ok:
        raise LaneError("git", f"could not read the lane's HEAD: {r.err}")
    st = LaneStatus(exists=True, head=r.out, base_ref=base_ref)
    r = git(["--no-optional-locks", "status", "--porcelain"], root)
    if not r.ok:
        raise LaneError("git", f"could not read the lane's status: {r.err}")
    st.dirty = [ln for ln in r.out.splitlines() if ln.strip()]
    st.local = local_changes(repo, root)
    if base_ref:
        r = git(["rev-list", "--left-right", "--count", f"{base_ref}...HEAD"],
                root)
        if r.ok:
            try:
                behind, ahead = (int(x) for x in r.out.split())
                st.behind, st.ahead = behind, ahead
            except ValueError:
                pass
    st.merged = _in_base(root, st.head, base, base_ref)
    return st


def _in_base(cwd: str, head: str, base: str, base_ref: str) -> bool:
    """True when removing a lane at `head` loses no change the base lacks:
    `head` is in the base, or its work landed there as other commits."""
    refs = list(dict.fromkeys(r for r in (base_ref, base) if r))
    for ref in refs:
        if git(["merge-base", "--is-ancestor", head, ref], cwd).ok:
            return True
    return any(_landed(cwd, head, ref) for ref in refs)


def _landed(cwd: str, head: str, ref: str) -> bool:
    """`head`'s changes are already in `ref` under other commits. An
    integrator that cherry-picks a lane into a batch, a rebase merge and a
    squash merge all leave the lane's own commits out of the base, and an
    ancestry check alone then kept every such lane on close, forever.

    Either test is enough. Every lane commit has a patch-equivalent commit
    in `ref` (cherry-pick, rebase; survives later edits to those lines).
    Or merging `head` into `ref` leaves `ref`'s tree as it is (a squash).
    A lane holding a merge commit skips the first test, because a merge
    has no patch of its own and its conflict resolution could be the only
    copy of some change. The merge test still covers it.

    Like the ancestry check, the patch test reads the base's history, not
    its current tree: a landed commit the base later reverted still counts,
    and the base's history still holds it. Testing the tree instead would
    keep every landed lane again once the base edits the same lines."""
    r = git(["rev-list", "--merges", "--count", f"{ref}..{head}"], cwd)
    if not r.ok:
        return False
    if r.out == "0":
        r = git(["rev-list", "--right-only", "--cherry-pick",
                 f"{ref}...{head}"], cwd)
        if r.ok and not r.out:
            return True
    if not merge_tree_supported():
        return False
    merged = git(["merge-tree", "--write-tree", "--no-messages", ref, head],
                 cwd, MERGE_TIMEOUT)
    tree = git(["rev-parse", "--verify", "--quiet", f"{ref}^{{tree}}"], cwd)
    return (merged.rc == 0 and tree.ok and bool(tree.out)
            and merged.out.splitlines()[:1] == [tree.out])


@dataclass
class RemoveResult:
    status: LaneStatus
    branch_deleted: bool = False
    # the ignored files and folders (`dir/`) that went with the worktree
    ignored: list = field(default_factory=list)


def ignored_files(root: str) -> list:
    """The lane's ignored files, with an ignored folder listed once as
    `dir/` and never walked, leaving out the junctions. `git worktree remove`
    deletes these without asking, so the removal's audit line names them."""
    r = git(["ls-files", "-z", "--others", "--ignored", "--exclude-standard",
             "--directory", "--", ".",
             *(f":(exclude){name}" for name in JUNCTION_NAMES)], root)
    return [p for p in r.out.split("\0") if p] if r.ok else []


def remove_lane(lane: dict) -> RemoveResult:
    """Remove a lane that holds nothing: worktree and branch.

    Refuses unless the lane is clean AND both its head and its branch are in
    the base, by ancestry or because their changes landed there (_landed). Unlinks its junctions first and refuses while any directory
    link remains (see the module docstring: git follows them). Never
    `--force`, never `-D`: git's own refusal is the last line of defense,
    and it stays armed.

    The branch goes by compare-and-delete, `update-ref -d <ref> <sha>`, with
    the sha checked here. `branch -d` can't be used: it judges "merged"
    against the branch's upstream or the main checkout's HEAD, and lanes
    have no upstream (see create_lane). If the branch moved meanwhile, git
    refuses, the branch is kept, and LaneError("moved") says so.

    When git deletes only part of the folder, LaneError("partial") says so:
    the lane is no checkout any more, and the leftovers and the branch stay
    for the user to delete.

    Ignored files (`.env`, build output) go with the worktree. They are
    listed first, into RemoveResult.ignored, so nothing goes silently."""
    st = lane_status(lane)
    if st.dirty or st.local:
        raise LaneError("dirty", st.describe())
    if not st.merged:
        raise LaneError("unmerged", st.describe())
    root, branch, repo = lane["root"], lane["branch"], lane["repo"]
    ref = f"refs/heads/{branch}"
    r = git(["rev-parse", "--verify", "--quiet", ref], repo)
    branch_head = r.out if r.ok else ""
    # a lane whose agent switched branches: its own branch was not measured
    if (branch_head and branch_head != st.head and not _in_base(
            repo, branch_head, lane.get("base") or "", st.base_ref)):
        raise LaneError("unmerged", f"the branch {branch} has commits that "
                                    f"are not in the base branch")
    result = RemoveResult(status=st)
    if st.exists:
        result.ignored = ignored_files(root)
        unlink_junctions(root)
        links = directory_links(root)
        if links:
            raise LaneError("links", "the lane contains links git would "
                                     f"follow: {', '.join(links[:3])}")
        r = _worktree_remove(root, repo)
        if not r.ok:
            raise LaneError("partial" if _half_removed(root, repo) else "git",
                            f"git worktree remove: {r.err or r.out or r.rc}")
    else:
        git(["worktree", "prune"], repo, WRITE_TIMEOUT)
    if branch_head:
        r = git(["update-ref", "-d", ref, branch_head], repo)
        if not r.ok:
            raise LaneError("moved", f"the branch {branch} changed while its "
                                     f"lane was removed, so it was kept: "
                                     f"{r.err or r.out}")
        result.branch_deleted = True
    try:
        os.rmdir(os.path.dirname(root))     # only if it is now empty
    except OSError:
        pass
    return result


@dataclass
class RetireResult:
    removed: bool
    status: LaneStatus | None = None
    reason: str = ""
    code: str = ""          # the LaneError code, or "busy"
    ignored: list = field(default_factory=list)


def retire_lane(lane: dict, pids=(), wait_s: float | None = None) -> RetireResult:
    """Closing a laned card: remove the lane when it holds nothing, keep it
    otherwise.

    Waits for the closed agent's processes to exit first, since Windows
    won't delete a folder that is still a working directory, and a
    half-deleted worktree can no longer be removed cleanly. If one is still
    running when the wait ends, nothing is touched: the result is "busy",
    and the caller may try again later."""
    exited = wait_for_exit(pids, EXIT_WAIT_S if wait_s is None else wait_s)
    try:
        st = lane_status(lane)
    except LaneError as exc:
        return RetireResult(False, None, str(exc), exc.code)
    if st.dirty or st.local or not st.merged:
        return RetireResult(False, st, "")
    if not exited:
        return RetireResult(False, st, "a program is still running in it",
                            "busy")
    try:
        res = remove_lane(lane)
    except LaneError as exc:
        return RetireResult(False, st, str(exc), exc.code)
    return RetireResult(True, res.status, ignored=res.ignored)


def wait_for_exit(pids, timeout: float) -> bool:
    """Block until every pid has exited or `timeout` passed (Windows). True
    when all of them are gone."""
    pids = [p for p in (pids or ()) if p]
    if not pids or sys.platform != "win32":
        return True
    import ctypes
    import time
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    deadline = time.monotonic() + max(0.0, timeout)
    gone = True
    for pid in pids:
        handle = kernel32.OpenProcess(0x00100000, False, int(pid))  # SYNCHRONIZE
        if not handle:
            # ERROR_ACCESS_DENIED: it exists, we just may not wait on it
            if ctypes.get_last_error() == 5:
                gone = False
            continue
        try:
            left = max(0, int((deadline - time.monotonic()) * 1000))
            if kernel32.WaitForSingleObject(handle, left) != 0:  # WAIT_OBJECT_0
                gone = False
        finally:
            kernel32.CloseHandle(handle)
    return gone


# --------------------------------------------------- lane conversations ---

@dataclass
class LaneConversation:
    session_id: str
    mtime: float
    preview: str
    root: str           # the lane folder
    cwd: str            # where the conversation started (root or a subfolder)
    branch: str
    repo: str

    @property
    def lane_name(self) -> str:
        return os.path.basename(self.root)

    def lane_dict(self) -> dict:
        return {"root": self.root, "branch": self.branch, "base": "",
                "repo": self.repo}


def _transcript_origin(path: str, max_lines: int = 60) -> tuple:
    """(cwd, gitBranch) of a Claude transcript's first record that has a
    cwd: where the conversation started. Later records can name another cwd
    (a resume from elsewhere appends to this same file)."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for i, line in enumerate(fh):
                if i >= max_lines:
                    break
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict) and isinstance(obj.get("cwd"), str):
                    return obj["cwd"], str(obj.get("gitBranch") or "")
    except OSError:
        pass
    return "", ""


def lane_conversations(repo: str, exclude_roots=(), exclude_ids=()) -> list:
    """Claude conversations that started in one of this repo's lanes, newest
    first, for the New Agent dialog's resume picker. Needs no state of its
    own: `encode_project_dir` maps every non-alphanumeric char to "-", so
    each lane's transcript folder starts with the encoded lanes folder plus
    "-", and each transcript's first cwd gives the exact lane back. The
    prefix also matches unrelated folders (`<repo>-lanes`), which is why the
    cwd is checked. Lanes in `exclude_roots` (a live agent's) and ids in
    `exclude_ids` (a running agent's) are left out. Never raises."""
    from . import session_sync, transcripts
    if not repo:
        return []
    lanes_dir = lanes_dir_for(repo)
    prefix = transcripts.encode_project_dir(lanes_dir) + "-"
    skip_roots = {_norm(r) for r in exclude_roots if r}
    skip_ids = set(exclude_ids or ())
    out = []
    try:
        dirs = [e for e in os.scandir(transcripts.projects_root())
                if e.name.startswith(prefix) and e.is_dir()]
    except OSError:
        return []
    for d in dirs:
        try:
            files = [f for f in os.scandir(d.path) if f.name.endswith(".jsonl")]
        except OSError:
            continue
        for f in files:
            sid = f.name[:-len(".jsonl")]
            if not session_sync.is_session_id(sid) or sid in skip_ids:
                continue
            cwd, branch = _transcript_origin(f.path)
            if not cwd or transcripts.encode_project_dir(cwd) != d.name:
                continue
            try:
                rel = os.path.relpath(os.path.normpath(cwd), lanes_dir)
            except ValueError:
                continue
            first = rel.split(os.sep)[0]
            if not first or first.startswith(".."):
                continue
            root = os.path.join(lanes_dir, first)
            if _norm(root) in skip_roots:
                continue
            if not branch.startswith(BRANCH_PREFIX):
                branch = BRANCH_PREFIX + first
            try:
                mtime = f.stat().st_mtime
            except OSError:
                continue
            out.append(LaneConversation(
                session_id=sid, mtime=mtime,
                preview=session_sync._first_user_text(f.path),
                root=root, cwd=os.path.normpath(cwd), branch=branch,
                repo=os.path.normpath(repo)))
    out.sort(key=lambda c: c.mtime, reverse=True)
    return out


# --------------------------------------------- awareness (Phase 2) ---
# What each lane holds and where lanes overlap, for app/lane_service.py's
# poller. All read-only and lock-free, so the poller calls them directly,
# off the LaneOps queue: status and diff run with --no-optional-locks (no
# index refresh, so no index.lock), and `merge-tree --write-tree` only adds
# objects to the object store (atomic files; no index, no refs). Anything
# that writes refs (fetch, the fast-forward refresh) is further down and
# goes through LaneOps like every other mutation.

# `merge-tree --write-tree` (a real three-way merge with no checkout)
# arrived in git 2.38. Older git falls back to file overlap only.
MERGE_TREE_MIN = (2, 38)
# a lane with a huge untracked tree must not make every poll slow and every
# lanes.json huge: past this many paths the rest are ignored
PATHS_CAP = 2000
MERGE_TIMEOUT = 60.0
FETCH_TIMEOUT = 120.0

_git_version: list = []         # cached (major, minor); tests may clear it


def git_version() -> tuple:
    if not _git_version:
        r = git(["version"], "")
        m = re.search(r"(\d+)\.(\d+)", r.out or "")
        _git_version.append((int(m.group(1)), int(m.group(2))) if m
                            else (0, 0))
    return _git_version[0]


def merge_tree_supported() -> bool:
    return git_version() >= MERGE_TREE_MIN


def _z_list(out: str) -> list:
    return [p for p in (out or "").split("\0") if p][:PATHS_CAP]


LANE_EXCLUDES = "aihive-excludes"


def hide_in_lane(root: str, pattern: str) -> bool:
    """Make git ignore `pattern` (gitignore syntax, from the lane's root)
    in this one worktree, never in the main checkout or another lane. A
    Muse lane's rules file sits at the lane's root (coordination.
    write_muse_rules), and must never show in `git status` or a commit.

    `.git/info/exclude` is shared by every worktree of a repo, so the
    pattern goes in an excludes file in the lane's own git folder, named
    by `git config --worktree core.excludesFile`. That needs the repo's
    `extensions.worktreeConfig` (git 2.20+), set here once; it is refused
    for a bare repo or one with core.worktree, which that switch would
    change. A per-worktree core.excludesFile replaces the user's global
    one, so the file starts with a copy of that. Rewritten on every call,
    so a later edit to the global file is picked up at the next start.

    A config write outside LaneOps: it touches no branch, index or
    worktree, only the repo's config (once) and the lane's own admin
    folder. git locks the config for a write, so a clash with another
    write fails instead of mixing them, and the caller retries at the
    agent's next start. False when it could not be set up."""
    gd = git(["rev-parse", "--absolute-git-dir"], root)
    if not gd.ok or not gd.out:
        return False
    if (git(["config", "--get", "core.worktree"], root).out
            or git(["config", "--bool", "--get", "core.bare"],
                   root).out == "true"):
        return False
    path = os.path.join(gd.out, LANE_EXCLUDES)
    lines = []
    # the excludes file ours replaces in this worktree: read from the
    # repo's, the global and the system config by name, since the merged
    # value names ours once it is set
    source = ""
    for scope in ("--local", "--global", "--system"):
        r = git(["config", scope, "--includes", "--path", "--get",
                 "core.excludesFile"],
                root)
        if r.ok and r.out:
            source = r.out
            break
    named = bool(source)
    if not source:
        xdg = os.environ.get("XDG_CONFIG_HOME") or os.path.join(
            os.path.expanduser("~"), ".config")
        source = os.path.join(xdg, "git", "ignore")
    # git reads a relative excludesFile from the worktree's top
    source = os.path.join(root, os.path.expanduser(source))
    try:
        with open(source, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        pass
    except OSError:
        if named:
            # a file the user named that can't be read now: replacing it
            # would un-ignore whatever it lists (a .env, say)
            return False
    if pattern not in lines:
        lines.append(pattern)
    try:
        with open(path + ".tmp", "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(lines) + "\n")
        os.replace(path + ".tmp", path)
    except OSError:
        return False
    if git(["config", "--bool", "--get", "extensions.worktreeConfig"],
           root).out != "true":
        if not git(["config", "extensions.worktreeConfig", "true"],
                   root).ok:
            return False
    r = git(["config", "--worktree", "--path", "--get", "core.excludesFile"],
            root)
    if r.ok and _norm(r.out) == _norm(path):
        return True
    return git(["config", "--worktree", "core.excludesFile",
                path.replace("\\", "/")], root).ok


def status_paths(root: str) -> list:
    """Repo-relative paths with uncommitted changes in a checkout (modified,
    staged, untracked, the new name of a rename). Porcelain v2 with -z: no
    quoting, and no line starts with a space (the runner strips output)."""
    r = git(["--no-optional-locks", "status", "--porcelain=v2", "-z",
             "--untracked-files=all"], root)
    if not r.ok:
        raise LaneError("git", f"could not read the lane's status: {r.err}")
    toks, out, i = r.out.split("\0"), [], 0
    while i < len(toks) and len(out) < PATHS_CAP:
        tok = toks[i]
        i += 1
        if tok.startswith("1 "):
            parts = tok.split(" ", 8)
        elif tok.startswith("2 "):
            parts = tok.split(" ", 9)
            i += 1                      # the next token is the old name
        elif tok.startswith("u "):
            parts = tok.split(" ", 10)
        elif tok.startswith("? "):
            parts = ["", tok[2:]]
        else:
            continue                    # "! ignored" or noise
        if parts and parts[-1]:
            out.append(parts[-1])
    return out


def changed_paths(root: str, since: str, commit: str):
    """Paths `commit` changed since it forked from `since`, or None when git
    can't say. (base, head) is what the lane's own commits changed, (head,
    base) what a merge of the base into the lane would bring in."""
    r = git(["--no-optional-locks", "diff", "--name-only", "-z",
             f"{since}...{commit}"], root)
    return _z_list(r.out) if r.ok else None


def _ahead_behind(root: str, base: str, head: str):
    """(behind, ahead) of `head` against `base`, or None when git can't say."""
    r = git(["rev-list", "--left-right", "--count", f"{base}...{head}"], root)
    try:
        behind, ahead = (int(x) for x in r.out.split())
    except ValueError:
        return None
    return (behind, ahead) if r.ok else None


# The lane chip's View changes (app/widgets/diff_view.py): what the lane
# adds, the same `<base>...HEAD` range `aihive-review --base` reviews, so
# the user reads what was reviewed and what would ship. Read-only, run on
# the LaneOps queue (it holds the lane's folder lock). Each file carries its
# own patch, and the window decides which ones to draw at once
# (diff_view.AUTO_LOAD_CHARS). DIFF_MAX_CHARS only bounds the memory: past
# it the text is cut at a file boundary. At 2M chars it hid whole files
# behind one with baked data in it.
DIFF_MAX_CHARS = 30_000_000
DIFF_TIMEOUT = 60.0
# files not added to git: read by AI Hive itself, since git diff leaves them
# out. The rest past either cap are listed without their text.
NEW_FILES_MAX = 300
NEW_FILE_MAX_BYTES = 2_000_000


@dataclass
class DiffFile:
    path: str
    added: int | None = None        # None: a binary file
    removed: int | None = None
    old_path: str = ""              # a rename's old name
    patch: str = ""                 # its part of the diff, "" when left out


@dataclass
class LaneDiff:
    base: str = ""                  # the lane's base branch, by name
    base_ref: str = ""
    head: str = ""
    committed: list = field(default_factory=list)       # [DiffFile]
    committed_text: str = ""
    uncommitted: list = field(default_factory=list)     # [DiffFile]
    uncommitted_text: str = ""
    untracked: list = field(default_factory=list)       # [path]
    new_files: list = field(default_factory=list)       # untracked, DiffFile
    truncated: bool = False
    base_missing: bool = False      # no ref for the base: commits not read

    @property
    def empty(self) -> bool:
        return not (self.committed or self.uncommitted or self.untracked)


def _numstat(out: str) -> list:
    """`diff --numstat -z`: "added\\tremoved\\tpath" per file, or, for a
    rename, "added\\tremoved\\t" followed by the old and new name as two
    tokens of their own. A binary file counts "-"."""
    toks, files, i = (out or "").split("\0"), [], 0
    while i < len(toks):
        parts = toks[i].split("\t", 2)
        i += 1
        if len(parts) != 3:
            continue
        a, r, path = parts
        old = ""
        if not path and i + 1 < len(toks):
            old, path = toks[i], toks[i + 1]
            i += 2
        if not path:
            continue
        files.append(DiffFile(path, int(a) if a.isdigit() else None,
                              int(r) if r.isdigit() else None, old))
    return files


def _cap_diff(text: str, room: int) -> tuple:
    """`text` cut to at most `room` chars at a file boundary ("diff --git"
    line), and whether it was cut."""
    if len(text) <= room:
        return text, False
    mark = "\ndiff --git "
    # a marker that STARTS at or before `room`: rfind wants it whole
    cut = text.rfind(mark, 0, max(room, 0) + len(mark))
    return (text[:cut + 1] if cut > 0 else ""), True


_PATCH_START = re.compile(r"^(?=diff --git )", re.MULTILINE)
_HUNK_HEAD = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@",
                        re.MULTILINE)


def _mend_tail(patch: str) -> str:
    """`patch` with the blank context lines at its very end put back: the
    runner strips the output, and `git apply` calls a hunk shorter than its
    header says corrupt."""
    heads = list(_HUNK_HEAD.finditer(patch))
    if not heads:
        return patch
    m = heads[-1]
    left = int(m[1]) if m[1] is not None else 1
    for line in patch[m.end():].split("\n")[1:]:
        if line[:1] in (" ", "-"):
            left -= 1
    return patch + " \n" * max(0, left)


def _give_patches(files: list, text: str, total: int) -> None:
    """Hand each file its patch out of `text`, which holds the first of the
    `total` patches git printed. git lists both in the same order; when the
    counts differ (an unmerged path has a row and no patch), by name."""
    chunks = _PATCH_START.split(text)[1:]
    if total == len(files):
        for f, chunk in zip(files, chunks):
            f.patch = chunk
        return
    named = {}
    for chunk in chunks:
        head = chunk.split("\n@@", 1)[0].split("\n")
        for f in files:
            if head[0].endswith(f" b/{f.path}") or f"+++ b/{f.path}" in head:
                named[f.path] = chunk
    for f in files:
        f.patch = named.get(f.path, "")


def _new_file(root: str, path: str) -> DiffFile:
    """An untracked file as the patch git would show once it is added."""
    full = os.path.join(root, path)
    try:
        # never through a link: it can point anywhere, or at a device
        if os.path.islink(full) or not os.path.isfile(full):
            return DiffFile(path)
        with open(full, "rb") as fh:
            data = fh.read(NEW_FILE_MAX_BYTES + 1)
    except OSError:
        return DiffFile(path)
    if len(data) > NEW_FILE_MAX_BYTES:
        return DiffFile(path)
    head = (f"diff --git a/{path} b/{path}\nnew file mode 100644\n")
    if b"\0" in data[:8000]:
        return DiffFile(path, patch=head + f"Binary files /dev/null and "
                                           f"b/{path} differ\n")
    text = data.decode("utf-8", "replace").replace("\r\n", "\n")
    if not text:
        return DiffFile(path, 0, 0, patch=head)
    lines = text.split("\n")
    tail = "\\ No newline at end of file\n"
    if not lines[-1]:
        lines.pop()
        tail = ""
    return DiffFile(path, len(lines), 0, patch=(
        f"{head}--- /dev/null\n+++ b/{path}\n@@ -0,0 +1,{len(lines)} @@\n"
        + "".join(f"+{line}\n" for line in lines) + tail))


def lane_diff(lane: dict) -> LaneDiff:
    """What the lane adds over its base: the committed diff of
    `<base>...HEAD` (the fork point to HEAD, so what a merge of the base
    brought in is left out), the uncommitted diff against HEAD and the
    untracked files. Raises LaneError when the lane can't be read."""
    root, repo = lane["root"], lane["repo"]
    if not os.path.isdir(root):
        raise LaneError("missing", f"the lane folder is missing: {root}")
    base = lane.get("base") or default_base(repo)
    base_ref = start_ref(repo, base)
    r = git(["rev-parse", "HEAD"], root)
    if not r.ok:
        raise LaneError("git", f"could not read the lane's HEAD: {r.err}")
    out = LaneDiff(base=base, base_ref=base_ref, head=r.out,
                   base_missing=not base_ref)
    # one patch header per file, whatever diff.submodule says:
    # _give_patches pairs the numstat rows with them in order
    opts = ["--no-optional-locks", "-c", "core.quotePath=false", "diff",
            "--no-color", "--no-ext-diff", "--find-renames",
            "--submodule=short"]
    room = DIFF_MAX_CHARS
    for rng, files_attr, text_attr in (
            # the HEAD read above, not "HEAD": a commit landing between the
            # two calls would pair this head with the next one's files
            ([f"{base_ref}...{out.head}"] if base_ref else None,
             "committed", "committed_text"),
            (["HEAD"], "uncommitted", "uncommitted_text")):
        if rng is None:
            continue
        r = git(opts + ["--numstat", "-z", *rng], root, DIFF_TIMEOUT)
        if not r.ok:
            raise LaneError("git", f"could not read the lane's diff: {r.err}")
        setattr(out, files_attr, _numstat(r.out))
        if not getattr(out, files_attr):
            continue
        r = git(opts + [*rng], root, DIFF_TIMEOUT)
        if not r.ok:
            raise LaneError("git", f"could not read the lane's diff: {r.err}")
        # the runner strips the patch's final newline: a copied patch
        # without it is one `git apply` rejects
        full = _mend_tail(r.out + "\n")
        text, cut = _cap_diff(full, room)
        room -= len(text)
        _give_patches(getattr(out, files_attr), text,
                      len(_PATCH_START.findall(full)))
        out.truncated = out.truncated or cut
        setattr(out, text_attr, text)
    r = git(["--no-optional-locks", "-c", "core.quotePath=false",
             "ls-files", "--others", "--exclude-standard", "-z"], root)
    if r.ok:
        out.untracked = _z_list(r.out)
    for i, path in enumerate(out.untracked):
        f = _new_file(root, path) if i < NEW_FILES_MAX and room > 0 \
            else DiffFile(path)
        room -= len(f.patch)
        out.new_files.append(f)
    return out


def merge_conflicts(cwd: str, a: str, b: str):
    """Paths that would conflict if commits `a` and `b` were merged, from a
    real three-way merge done in memory (`git merge-tree --write-tree`). []
    when they merge cleanly, None when git can't say (old git, an error)."""
    r = git(["merge-tree", "--write-tree", "--name-only", "--no-messages",
             "-z", a, b], cwd, MERGE_TIMEOUT)
    if r.rc == 0:
        return []
    if r.rc == 1:
        return _z_list(r.out)[1:]       # the first entry is the tree id
    return None


@dataclass
class LaneSnap:
    """One lane at one poll. Paths are repo-relative with "/" separators."""
    uid: str
    agent: str
    ws_id: str
    branch: str
    root: str
    base: str = ""
    base_ref: str = ""
    base_head: str = ""     # the commit base_ref named at this poll
    exists: bool = True
    head: str = ""
    ahead: int = 0
    behind: int = 0
    dirty: list = field(default_factory=list)        # uncommitted
    committed: list = field(default_factory=list)    # own commits since fork
    base_changed: list = field(default_factory=list)  # base, since the fork
    # `git merge-base HEAD <base_ref>`: where this round of work forked from
    # the base. It moves when the lane merges or fast-forwards to the base.
    fork: str = ""
    # "integrator" for the workspace integrator's lane: it holds other
    # lanes' commits by design, so it is never anyone's overlap peer
    role: str = ""
    # the newest of the lane's own commits flagged "Task done" (DONE_GREP),
    # while the base lacks some change the lane made up to it, by ancestry
    # or as patch-equal commits (_done_commit)
    done: str = ""
    # with `done`: the paths that commit changed since its fork from the base
    done_paths: list = field(default_factory=list)
    # with `done`: what AI Hive could not verify about the flag, as
    # DONE_ISSUES keys (_done_issues). Empty for a flag that checks out.
    done_issues: list = field(default_factory=list)
    # with nothing ahead of the base: the newest commit made in the lane,
    # once the base has it (_landed_commit). Its agent's work is merged.
    landed: str = ""
    error: str = ""
    # wall time this read began: anything the agent was asked after it may
    # have changed the lane since (Close merged agents waits a poll)
    read_at: float = 0.0

    def files(self) -> dict:
        """path -> "committed" | "dirty" (uncommitted wins: it is newest)."""
        out = {p: "committed" for p in self.committed}
        out.update({p: "dirty" for p in self.dirty})
        return out


OVERLAP = "overlap"
CONFLICTS = "conflicts"
PLANNER_ROLE = "planner"
INTEGRATOR_ROLE = "integrator"


@dataclass
class Overlap:
    """A file this lane changed that someone else changed too. `peer_uid` is
    "" when the someone is the base branch (it moved since the lane forked).
    `state` is the peer's: "dirty" or "committed", or "conflicts" when a
    real merge of the two sides conflicts on this file."""
    path: str
    peer_uid: str
    peer: str
    peer_branch: str
    state: str
    fork: str = ""          # this lane's fork from the base (LaneSnap.fork)
    peer_fork: str = ""     # the peer lane's; "" for the base

    @property
    def level(self) -> str:
        return CONFLICTS if self.state == CONFLICTS else OVERLAP

    @property
    def key(self) -> str:
        """Dedupe key for notices and warnings, built exactly like the
        overlap hook's (session_hook.overlap_key). Uses the level, not the raw
        state: a peer committing a change it already had uncommitted is not
        news, the change turning into a conflict is. Carries both forks: the
        same file overlapping again in a later round of work is news too."""
        from .session_hook import overlap_key
        return overlap_key(self.path, self.peer_uid or "base", self.level,
                           self.fork, self.peer_fork)


@dataclass
class LaneView:
    """What the UI shows for one laned agent: the card chip, the Activity
    panel, the roster columns. Built from a RepoSnapshot."""
    uid: str
    branch: str
    root: str
    base: str = ""
    base_ref: str = ""
    base_head: str = ""
    exists: bool = True
    ahead: int = 0
    behind: int = 0
    dirty: list = field(default_factory=list)
    committed: list = field(default_factory=list)
    overlaps: list = field(default_factory=list)
    error: str = ""
    head: str = ""
    done: str = ""
    done_issues: list = field(default_factory=list)
    landed: str = ""
    read_at: float = 0.0

    @property
    def verified(self) -> bool:
        """A "Task done" flag that passed AI Hive's own checks."""
        return bool(self.done) and not self.done_issues

    def issues_text(self) -> str:
        """The failed checks of a done flag, for a tooltip or a log."""
        return "; ".join(DONE_ISSUES.get(k, k) for k in self.done_issues)

    @property
    def state(self) -> str:
        """"conflict", "overlap", "done-overlap", "done" or "clean", for the
        chip's colour. A "Task done" commit turns the chip green. A file
        another lane also changed keeps it green with a yellow border
        ("done-overlap"): the work is still ready, and a shared file that
        merges clean is something to know, not a blocker. A real conflict
        outranks done. On a done lane the overlaps' conflict levels come
        from the flagged commit, the one the integrator merges
        (RepoSnapshot.ship_overlaps). A flag AI Hive could not verify
        (`done_issues`) is "done-unverified": the agent said done, but
        skipped its review or left work uncommitted."""
        if any(o.level == CONFLICTS for o in self.overlaps):
            return "conflict"
        if self.done and self.done_issues:
            return "done-unverified"
        if self.overlaps:
            return "done-overlap" if self.done else "overlap"
        return "done" if self.done else "clean"

    @property
    def merged(self) -> str:
        """The lane's newest own commit once the base has it (`landed`),
        while the lane holds nothing newer: no commit ahead, no "Task done"
        waiting, no uncommitted file. Else "". After a ship the idle lane is
        fast-forwarded to the base, and without this its chip looked like
        a lane whose agent never did anything."""
        if self.landed and self.exists and not (
                self.ahead or self.done or self.dirty or self.error):
            return self.landed
        return ""

    def touching(self) -> list:
        """Every file this lane changed, committed or not, sorted."""
        return sorted(set(self.committed) | set(self.dirty))

    def can_refresh(self) -> bool:
        """A fast-forward to the base is safe and useful: nothing of its own
        (no commits, nothing uncommitted) and the base has moved on."""
        return (self.exists and not self.dirty and not self.ahead
                and self.behind > 0 and bool(self.base_ref))


@dataclass
class RepoSnapshot:
    repo: str
    lanes: list = field(default_factory=list)       # [LaneSnap]
    overlaps: dict = field(default_factory=dict)    # uid -> [Overlap]
    # uid -> [Overlap] for done lanes: `overlaps` with the conflict levels
    # of the flagged commit, the one that ships (_ship_overlaps). Views use
    # it; notices and lanes.json keep the head's, where the agent works.
    ship_overlaps: dict = field(default_factory=dict)
    merge_tree: bool = False
    ts: float = 0.0

    def lane(self, uid: str):
        return next((s for s in self.lanes if s.uid == uid), None)

    def view(self, uid: str):
        s = self.lane(uid)
        if s is None:
            return None
        ovs = (self.ship_overlaps[uid] if uid in self.ship_overlaps
               else self.overlaps.get(uid, []))
        return LaneView(uid=s.uid, branch=s.branch, root=s.root, base=s.base,
                        base_ref=s.base_ref, base_head=s.base_head,
                        exists=s.exists, ahead=s.ahead,
                        behind=s.behind, dirty=list(s.dirty),
                        committed=list(s.committed),
                        overlaps=list(ovs),
                        error=s.error, head=s.head, done=s.done,
                        done_issues=list(s.done_issues),
                        landed=s.landed, read_at=s.read_at)

    def index(self) -> dict:
        """repo path -> [{uid, agent, branch, state}] over every lane, for
        lanes.json (what the overlap hook reads). An owner's state is its own
        "dirty"/"committed", or "conflicts" when its side of that file
        conflicts with someone's."""
        conflicted = {(uid, o.path) for uid, ovs in self.overlaps.items()
                      for o in ovs if o.level == CONFLICTS}
        out: dict = {}
        listed: set = set()     # (path, worktree): a shared lane once
        for s in self.lanes:
            if s.role == INTEGRATOR_ROLE:
                continue
            for path, state in s.files().items():
                if (path, _norm(s.root)) in listed:
                    continue
                listed.add((path, _norm(s.root)))
                if (s.uid, path) in conflicted:
                    state = CONFLICTS
                out.setdefault(path, []).append(
                    {"uid": s.uid, "agent": s.agent, "branch": s.branch,
                     "state": state})
        return out


CACHE_MAX = 500         # answers kept per repo; heads move on, old ones die


def _remember(cache, key: tuple, read):
    """`read()`, kept in `cache` under `key`, which must name everything the
    answer depends on (commits, never a ref that moves). An answer git could
    not give is returned but never kept, so the next poll asks again: a None,
    or anything `read` made up while some git call in it failed. One timeout
    kept here used to hide a lane's "Task done" until a commit moved."""
    if cache is None:
        return read()
    if key in cache:
        return cache[key]
    failed = getattr(_calls, "failed", 0)
    value = read()
    if value is not None and getattr(_calls, "failed", 0) == failed:
        if len(cache) >= CACHE_MAX:
            cache.clear()
        cache[key] = value
    return value


def lane_snap(entry: dict, cache: dict | None = None) -> LaneSnap:
    """Read one lane for a poll. Never raises: a lane that can't be read
    comes back with `exists` False or an `error`. `cache` (the poller's, per
    repo) keeps every answer that depends only on commits (`_remember`), so a
    lane where nothing moved costs three git calls: its HEAD, the base's
    commit and `status`, which are always read live."""
    import time
    lane = entry["lane"]
    root, repo = lane["root"], lane["repo"]
    snap = LaneSnap(uid=entry["uid"], agent=entry.get("agent", ""),
                    ws_id=entry.get("ws_id", ""), branch=lane["branch"],
                    root=root, base=lane.get("base") or "",
                    role=entry.get("role", ""), read_at=time.time())
    try:
        # A poll reads every lane every few seconds, so its fixed git calls
        # are folded: HEAD comes with the worktree check, the base's sha
        # with its ref (_worktree_head, _base_ref_sha). Each is still read
        # live for this lane, never shared between lanes.
        is_checkout, head = _worktree_head(root, repo)
        if not is_checkout:
            snap.exists = False
            return snap
        snap.base = snap.base or default_base(repo)
        snap.base_ref, base_sha, local_sha = _base_ref_sha(repo, snap.base)
        if head is None:
            r = git(["rev-parse", "HEAD"], root)
            if not r.ok:
                raise LaneError("git",
                                f"could not read the lane's HEAD: {r.err}")
            head = r.out
        snap.head = head
        snap.dirty = status_paths(root)
        if snap.base_ref:
            # by commit, not by ref name: a branch that moves halfway through
            # this read can't put its answer under the old commit's key
            base = base_sha or snap.base_ref
            kept = cache if base_sha else None
            snap.behind, snap.ahead = _remember(
                kept, ("counts", head, base),
                lambda: _ahead_behind(root, base, head)) or (0, 0)
            if snap.ahead:
                snap.committed = list(_remember(
                    kept, ("paths", base, head),
                    lambda: changed_paths(root, base, head)) or ())
            if snap.behind:
                snap.base_changed = list(_remember(
                    kept, ("paths", head, base),
                    lambda: changed_paths(root, head, base)) or ())
            snap.base_head = base_sha
            snap.fork = _fork(root, snap.head, snap.base_head, cache)
            if snap.ahead and snap.role != INTEGRATOR_ROLE:
                snap.done = _done_commit(root, snap.head, snap.base_ref,
                                         cache, snap.branch,
                                         base_sha=snap.base_head)
                if snap.done == snap.head:      # the usual case
                    snap.done_paths = list(snap.committed)
                elif snap.done:
                    snap.done_paths = list(_remember(
                        kept, ("paths", base, snap.done),
                        lambda: changed_paths(root, base, snap.done)) or ())
                if snap.done:
                    snap.done_issues = _done_issues(root, snap, cache)
            elif snap.role != INTEGRATOR_ROLE:
                snap.landed = _landed_commit(root, repo, snap.branch,
                                             snap.base, base_sha, local_sha,
                                             cache)
    except LaneError as exc:
        snap.error = str(exc)
    return snap


def _fork(root: str, head: str, base_sha: str, cache) -> str:
    """`git merge-base <head> <base_sha>`, cached by that pair: both are
    commits, so the answer never changes for it."""
    if not base_sha:
        return ""

    def read():
        m = git(["merge-base", head, base_sha], root)
        return m.out if m.ok else ""
    return _remember(cache, ("fork", head, base_sha), read)


def _reflog_moves(root: str, branch: str) -> tuple:
    """(own, moves) from the branch's reflog: `own` is the set of commits
    made in the lane (OWN_COMMIT_ACTIONS), and `moves` lists each
    (new head, head before) of a move that can bring in commits made
    elsewhere: a merge, pull or reset, or a merge commit concluded with
    `git commit` after a conflict. (set(), []) with no reflog to read."""
    if not branch:
        return set(), []
    r = git(["log", "-g", f"--max-count={REFLOG_SCAN}",
             "--format=%H%x09%gs", f"refs/heads/{branch}"], root)
    if not r.ok or not r.out:
        return set(), []
    rows = [line.partition("\t") for line in r.out.splitlines()]
    own = {sha for sha, _t, action in rows
           if action.startswith(OWN_COMMIT_ACTIONS)}
    moves = []
    for i, (sha, _t, action) in enumerate(rows):
        if (action.startswith(MERGED_IN_ACTIONS)
                or action.startswith("commit (merge)")):
            # the reflog lists newest first: the next row is the head before
            moves.append((sha, rows[i + 1][0] if i + 1 < len(rows) else ""))
    return own, moves


def _own_flag(root: str, flags: list, reflog: tuple, base: str) -> str:
    """The first of `flags` (newest first) that did not reach the lane
    through a merge, pull or reset of another branch, or "". A commit the
    reflog records as made in the lane never did, so the flags after the
    newest own one are never looked at. A flag newer than that did when
    some move's new head reaches it and the head before that move did not
    (`rev-list new ^old`): a fast-forward to another lane's branch, or a
    merge commit taking it in. Without reflog evidence either way it did
    not. One git call per move at most, however many flags there are."""
    own, moves = reflog
    candidates = []
    for f in flags:
        if f in own:
            break
        candidates.append(f)
    if not candidates:
        return flags[0] if flags else ""
    pending, foreign = set(candidates), set()
    for new, old in moves:
        if not old:
            # the oldest row read: what the branch held before it is
            # unknown (expired, or past REFLOG_SCAN), so it is no evidence
            continue
        r = git(["rev-list", new, f"^{base}", f"^{old}"], root)
        if r.ok:
            foreign |= pending & set(r.out.split())
            pending -= foreign
        if not pending:
            break
    return next((f for f in flags if f not in foreign), "")


def _done_commit(root: str, head: str, base_ref: str, cache,
                 branch: str = "", base_sha: str = "") -> str:
    """The newest commit in `head` flagged "Task done", when the base lacks
    some change the lane made up to it, or "". The flag is often an empty
    commit (`--allow-empty`, the lane prompt's last step) that stands for
    the work before it, so the test is everything up to the flag, not the
    flag's own patch. `_landed` makes it, the same test that lets a lane
    go on close: a lane the base took as other commits (a cherry-pick,
    rebase or squash merge) stops asking, and a merge commit's own change
    keeps the flag up. Asking `--cherry-pick` about the flag alone lost
    lanes: git gives every empty commit the same patch id, so a lane's
    empty flag passed for landed as soon as the base held another lane's,
    and Ship finished lanes left that lane out. Only the newest flag is
    tested: an older one holds less of the lane's work. Cached by (head,
    base sha) like `_fork`.

    A flag the lane took in by merging another branch is not its own: an
    agent that merged a finished lane's branch into its lane (instead of
    the base) showed that lane's flag as its own done mark while it was
    still working, and Ship finished lanes would have offered it. The
    branch's reflog says how each commit arrived (`_own_flag`); the
    newest flag that did not arrive by a merge, pull or reset counts. With
    no reflog to tell (expired, or git without one) a flag still counts,
    the way it did before: a done lane left out of a ship loses work.

    `base_sha` is what `base_ref` resolved to in the caller's same read,
    which saves resolving it again; without it the ref is resolved here."""
    if not base_sha:
        r = git(["rev-parse", base_ref], root)
        if not r.ok:
            return ""
        base_sha = r.out

    def read():
        # the cheap read first: most lanes have no flag at all, and only a
        # flagged one is worth the reflog, patch ids and merge _landed
        # computes. --topo-order: a child before its parents even within one
        # second, so the first flag that passes is the newest
        m = git(["log", "--topo-order", "--format=%H", "-i", "-E",
                 f"--grep={DONE_GREP}", f"{base_sha}..{head}"], root)
        flags = m.out.split() if m.ok else []
        if not flags:
            return ""
        done = _own_flag(root, flags, _reflog_moves(root, branch), base_sha)
        return "" if done and _landed(root, done, base_sha) else done
    return _remember(cache, ("done", head, branch, base_sha), read)


def _done_issues(root: str, snap: LaneSnap, cache) -> list:
    """What AI Hive can't verify about a lane's "Task done" flag, as
    DONE_ISSUES keys. The flag is the agent's own word, and an agent that
    skipped its review (or never had the lane rules) used to light the
    chip green all the same. `aihive-review` records each review that ran
    to the end in the worktree's git folder (reviewers.write_receipt):
    - "unreviewed": no finished review saw exactly the flagged commit's
      files (its tree), so a fix made after the last review, or no review
      at all, shows.
    - "base": the newest such review ran against a base commit the flag
      does not contain: the lane never merged the base it was reviewed
      against.
    - "tests", "tests_pc": the newest such review also ran the tests on
      GitHub (app/github_tests.py) or on the user's test PC
      (app/remote_tests.py), and they failed.
    - "tests_not_run": the test PC could not run them, and the user chose to
      stop then.
    - "dirty": uncommitted changes while the flag is the head.
    Cached by (flag, receipt file's mtime); "dirty" is read fresh."""
    from . import reviewers
    issues = ["dirty"] if snap.done == snap.head and snap.dirty else []

    def read_git_dir():
        r = git(["rev-parse", "--absolute-git-dir"], root)
        return r.out if r.ok and r.out else None
    git_dir = _remember(cache, ("gitdir", _norm(root)), read_git_dir) or ""
    try:
        stamp = os.stat(reviewers.receipt_path(git_dir)).st_mtime_ns
    except (OSError, ValueError):
        stamp = 0

    def verify():
        t = git(["rev-parse", f"{snap.done}^{{tree}}"], root)
        # only a review against the lane's own base ref counts: `--base HEAD`
        # reviews an empty diff, and a stale local main passes for merged
        # while origin/main has moved on (base_ref is the local branch only
        # in a repo with no remote one)
        seen = [r for r in reviewers.read_receipts(git_dir)
                if t.ok and r.get("tree") == t.out and snap.base_ref
                and r.get("base") == snap.base_ref]
        if not seen:
            return ["unreviewed"]
        if seen[-1].get("tests") == "failed":
            return ["tests_pc" if seen[-1].get("tests_on") == "pc"
                    else "tests"]
        if seen[-1].get("tests") == "not run":
            return ["tests_not_run"]
        base_sha = seen[-1].get("base_sha")
        # passes only when git confirms the flag holds that base
        held = isinstance(base_sha, str) and base_sha and git(
            ["merge-base", "--is-ancestor", base_sha, snap.done], root).rc == 0
        return [] if held else ["base"]
    return issues + _remember(
        cache, ("done_issues", snap.done, git_dir, stamp, snap.base_ref),
        verify)


def _newest_own(root: str, repo: str, branch: str, cache) -> str:
    """The newest commit the branch's reflog says was made in the lane, or
    "". Kept while the reflog file is the same: git appends to it on every
    move of the branch, so a commit followed by a reset shows even though
    HEAD is back where it was. With no such file (a reftable repo) it is
    read every time."""
    def read():
        r = git(["log", "-g", "--max-count=200", "--format=%H%x09%gs",
                 f"refs/heads/{branch}"], root)
        for line in r.out.splitlines() if r.ok else ():
            sha, _tab, action = line.partition("\t")
            if action.startswith(OWN_COMMIT_ACTIONS):
                return sha
        return ""
    try:
        # stat BEFORE the read: a commit in between then only means one
        # more read, never an old answer under the new stamp
        st = os.stat(os.path.join(read_common_dir(repo), "logs", "refs",
                                  "heads", *branch.split("/")))
    except (OSError, ValueError):
        return read()
    return _remember(cache, ("own", branch, st.st_mtime_ns, st.st_size), read)


def _landed_commit(root: str, repo: str, branch: str, base: str,
                   base_sha: str, local_sha, cache) -> str:
    """The newest commit made in the lane, when the base has it (by ancestry
    or as other commits, _in_base), or "". The branch's reflog says which
    commits were made there: after the integrator merges a lane, the idle
    lane is fast-forwarded to the base, and its head alone can no longer
    tell its agent's work from a lane that never committed anything. A
    newer commit the agent dropped again (a reset) counts as its newest,
    so the lane doesn't qualify. Work merged into the LOCAL base counts too,
    even while the remote one stays put, so both tips are in the cache key;
    a local tip that wasn't read (None) is asked for by name, uncached."""
    own = _newest_own(root, repo, branch, cache) if base_sha else ""
    if not own:
        return ""
    known = local_sha is not None
    return _remember(
        cache if known else None, ("landed", own, base_sha, local_sha),
        lambda: own if _in_base(root, own, local_sha if known else base,
                                base_sha) else "")


# -------------------------------------------------- event waits ---
# What a message waiting for a lane (app/event_wait.py) needs to know that
# the poll's LaneView can't say: which commits were made in the lane since
# the wait was armed, and what became of one exact revision after the lane
# moved on or its card closed.


@dataclass
class WorkFacts:
    """One read of a source lane for a waiting message (work_facts)."""
    exists: bool = False    # the lane's checkout is there
    head: str = ""          # its HEAD at this read, "" without a checkout
    base_ref: str = ""
    base_head: str = ""     # the commit base_ref named
    # commits made in the lane since the wait's start that its head still
    # holds, newest first: all, those that did more than conclude a merge,
    # and those flagged "Task done"
    own: list = field(default_factory=list)
    plain: list = field(default_factory=list)
    flags: list = field(default_factory=list)
    flag_times: dict = field(default_factory=dict)  # flag -> when, whole s
    pin_kept: bool = False      # the head still holds the pinned revision
    pin_landed: bool = False    # the base has it
    # with pin_landed: what could not be verified about its flag
    pin_issues: list = field(default_factory=list)
    seen_landed: bool = False   # the base has the last work seen here
    head_landed: bool = False   # ...and everything at the lane's head


def _in_commit(cwd: str, sha: str, commit: str) -> bool:
    """`commit` has `sha`, by ancestry or as other commits (_landed)."""
    return (git(["merge-base", "--is-ancestor", sha, commit], cwd).rc == 0
            or _landed(cwd, sha, commit))


def all_in_base(rows) -> bool:
    """Every (repo, base, commit) of `rows` is in its base, as far as the
    last fetch knows. A git call that failed reads as not there."""
    for repo, base, sha in rows:
        _ref, head, _local = _base_ref_sha(repo, base or default_base(repo))
        if not head or not _in_commit(repo, sha, head):
            return False
    return bool(rows)


def _review_saw(root: str, flag: str, base_ref: str, sha: str) -> bool:
    """The review behind `flag` had `sha` in its diff: the base it ran
    against did not have that work yet. The next task's review, after `sha`
    shipped, says nothing about it."""
    from . import reviewers
    g = git(["rev-parse", "--absolute-git-dir"], root)
    t = git(["rev-parse", f"{flag}^{{tree}}"], root)
    if not (g.ok and t.ok):
        return False
    bases = [r.get("base_sha") for r in reviewers.read_receipts(g.out)
             if r.get("tree") == t.out and r.get("base") == base_ref]
    return bool(bases and isinstance(bases[-1], str) and bases[-1]
                and not _in_commit(root, sha, bases[-1]))


def work_facts(lane: dict, start: str = "", since: float = 0.0,
               pinned: str = "", seen: str = "") -> WorkFacts:
    """Read one source lane for a waiting message. `start` is the lane's
    head when the wait was armed and `since` the wall time (0.0: any time):
    only commits made in the lane after both count, by its branch's reflog.
    A fast-forward to the base, a merge of it and another lane's flag that
    came in with one were not made there, so none of them ever counts.

    The base is the one lanes branch from (origin's when there is one), not
    a local main that is ahead of it: a recipient's lane is updated from
    there. Read-only, but it runs inside the lane, so it goes through
    LaneOps. Raises LaneError when git gave no answer: a timeout must not
    read as "not merged" or "the flag is gone"."""
    root, repo, branch = lane["root"], lane["repo"], lane["branch"]
    failed = getattr(_calls, "failed", 0)
    f = WorkFacts()
    f.exists, head = _worktree_head(root, repo)
    if f.exists and not head:
        raise LaneError("git", f"could not read the lane's HEAD at {root}")
    cwd = root if f.exists else repo
    f.head = (head or "") if f.exists else ""
    f.base_ref, f.base_head, _local = _base_ref_sha(
        repo, lane.get("base") or default_base(repo))
    if f.head and start:
        r = git(["log", "-g", f"--max-count={REFLOG_SCAN}", "--date=unix",
                 "--format=%H%x09%gd%x09%gs", f"refs/heads/{branch}"], root)
        made, joins, times = set(), set(), {}
        for line in r.out.splitlines() if r.ok else ():
            sha, _tab, rest = line.partition("\t")
            when, _tab, action = rest.partition("\t")
            if not action.startswith(OWN_COMMIT_ACTIONS):
                continue
            stamp = when.rpartition("@{")[2].rstrip("}")
            # reflog times are whole seconds
            if since and stamp.isdigit() and int(stamp) < int(since):
                continue
            made.add(sha)
            times.setdefault(sha, int(stamp) if stamp.isdigit() else 0)
            if action.startswith("commit (merge)"):
                joins.add(sha)
        if made:
            r = git(["rev-list", "--topo-order", f.head, f"^{start}"], root)
            f.own = [c for c in r.out.split() if c in made] if r.ok else []
            f.plain = [c for c in f.own if c not in joins]
        if f.own:
            r = git(["log", "--topo-order", "--format=%H", "-i", "-E",
                     f"--grep={DONE_GREP}", f.head, f"^{start}"], root)
            f.flags = [c for c in r.out.split() if c in made] if r.ok else []
            f.flag_times = {c: times[c] for c in f.flags}
    if pinned:
        f.pin_kept = bool(f.head) and git(
            ["merge-base", "--is-ancestor", pinned, f.head], cwd).rc == 0
        f.pin_landed = bool(f.base_head) and _in_commit(cwd, pinned,
                                                        f.base_head)
        if f.pin_landed:
            r = git(["log", "--no-walk", "--format=%H", "-i", "-E",
                     f"--grep={DONE_GREP}", pinned], cwd)
            if not r.out:
                f.pin_issues = ["unflagged"]
            elif not f.exists:
                f.pin_issues = ["unreviewed"]   # its receipts went with it
            else:
                # a flag made on top of it that landed too can stand for it:
                # the usual fix after a first review
                for sha in [pinned, *reversed(f.flags)]:
                    if sha != pinned and not (
                            git(["merge-base", "--is-ancestor", pinned, sha],
                                root).rc == 0
                            and _in_commit(root, sha, f.base_head)
                            and _review_saw(root, sha, f.base_ref, pinned)):
                        continue
                    issues = _done_issues(root, LaneSnap(
                        uid="", agent="", ws_id="", branch=branch, root=root,
                        base_ref=f.base_ref, done=sha), None)
                    if sha == pinned or not issues:
                        f.pin_issues = issues
                    if not issues:
                        break
    if f.base_head:
        last = f.own[0] if f.own else seen
        f.seen_landed = bool(last) and _in_commit(cwd, last, f.base_head)
        f.head_landed = (bool(f.head) and f.seen_landed
                         and _in_commit(cwd, f.head, f.base_head))
    if getattr(_calls, "failed", 0) != failed:
        raise LaneError("git", f"could not read the lane at {root}")
    return f


def bring_in(lane: dict, work: list, shared: bool = False) -> str:
    """Make sure a lane holds finished work that landed on its base: `work`
    is [(revision, the base commit it was found in)]. A lane that has it
    already is left alone, whatever state it is in. Any other is
    fast-forwarded to its base (refresh_lane, with all its refusals), never
    while other agents share it, and checked again. Returns the ref it
    moved to, "" when nothing had to move. Runs through LaneOps."""
    root = lane["root"]

    def missing():
        for sha, landed_in in work:
            if not any(c and git(["merge-base", "--is-ancestor", c, "HEAD"],
                                 root).rc == 0 for c in (landed_in, sha)):
                return True
        return False
    if not missing():
        return ""
    if shared:
        raise LaneError("shared", "other agents work in this lane too")
    moved = refresh_lane(lane)
    if missing():
        raise LaneError("absent", "its base does not have the finished work "
                                  "yet")
    return moved


def _related(cache, cwd: str, a: str, b: str) -> bool:
    """Is one of the two commits an ancestor of the other (or the same)?
    Cached like the merge results: commits never change."""
    if a == b:
        return True
    return _remember(
        cache, ("related",) + ((a, b) if a <= b else (b, a)),
        lambda: (git(["merge-base", "--is-ancestor", a, b], cwd).ok
                 or git(["merge-base", "--is-ancestor", b, a], cwd).ok))


def _cached_conflicts(cache, cwd: str, a: str, b: str):
    return _remember(cache, (a, b) if a <= b else (b, a),
                     lambda: merge_conflicts(cwd, a, b))


def snapshot_repo(repo: str, entries: list, cache: dict | None = None,
                  now: float = 0.0, lock=None) -> RepoSnapshot:
    """Every lane of one repository, and every overlap between them and with
    their base. `entries` are {uid, agent, ws_id, lane} dicts.

    Two lanes overlap on a file both changed (committed or not). Two
    entries on one lane (agents sharing it) are one worktree, never peers. When both
    committed changes to it, a real merge of the two heads decides whether it
    CONFLICTS. A lane overlaps its base on a file it changed that the base
    also changed since the fork. A done lane also gets `ship_overlaps`, the
    same overlaps judged by its flagged commit. `cache` maps a head pair to
    its merge result
    (commits are immutable, so a result never goes stale); the poller keeps
    one per repo. The base is compared by the commit each lane's read found
    (`base_head`). `lock` (LaneOps.lock_for)
    is held around each lane read, so no git process sits inside a lane
    folder while a queued job removes it. Never raises for one bad lane."""
    import contextlib
    import time as _time
    snap = RepoSnapshot(repo=repo, merge_tree=merge_tree_supported(),
                        ts=now or _time.time())
    for e in entries:
        with lock if lock is not None else contextlib.nullcontext():
            snap.lanes.append(lane_snap(e, cache))
    # the integrator's lane is left out: it merges the submitted lanes, so
    # "it changed your files too" would be about the integrator itself
    live = [s for s in snap.lanes if s.exists and s.head and not s.error
            and s.role != INTEGRATOR_ROLE]
    files = {s.uid: s.files() for s in live}
    ovs: dict = {}
    # (uid, path, peer worktree): agents sharing a lane changed a file once,
    # so a peer hears of it once, from the first of them
    told: set = set()

    def add(uid, overlap):
        ovs.setdefault(uid, []).append(overlap)

    def add_peer(uid, overlap, peer_root):
        key = (uid, overlap.path, _norm(peer_root))
        if key not in told:
            told.add(key)
            add(uid, overlap)

    for i, a in enumerate(live):
        for b in live[i + 1:]:
            if same_path(a.root, b.root):
                continue        # two agents sharing one lane: one worktree
            shared = set(files[a.uid]) & set(files[b.uid])
            if not shared:
                continue
            conflicts = set()
            if (snap.merge_tree and a.head != b.head
                    and set(a.committed) & set(b.committed)):
                conflicts = set(_cached_conflicts(cache, repo, a.head,
                                                  b.head) or ())
            # one lane's commits already contain the other's (it merged that
            # lane): their committed changes are the same work, not news
            related = (set(a.committed) & set(b.committed)
                       and _related(cache, repo, a.head, b.head))
            for path in sorted(shared):
                if (related and files[a.uid][path] == "committed"
                        and files[b.uid][path] == "committed"):
                    continue
                hot = path in conflicts
                add_peer(a.uid, Overlap(path, b.uid, b.agent, b.branch,
                                        CONFLICTS if hot
                                        else files[b.uid][path],
                                        a.fork, b.fork), b.root)
                add_peer(b.uid, Overlap(path, a.uid, a.agent, a.branch,
                                        CONFLICTS if hot
                                        else files[a.uid][path],
                                        b.fork, a.fork), a.root)
    for s in live:
        shared = set(files[s.uid]) & set(s.base_changed)
        if not shared or not s.base_ref:
            continue
        conflicts = set()
        if snap.merge_tree and s.base_head and set(s.committed) & shared:
            conflicts = set(_cached_conflicts(cache, repo, s.head,
                                              s.base_head) or ())
        for path in sorted(shared):
            add(s.uid, Overlap(path, "", s.base_ref, s.base_ref,
                               CONFLICTS if path in conflicts else "committed",
                               s.fork))
    snap.overlaps = ovs
    if snap.merge_tree:
        snap.ship_overlaps = _ship_overlaps(repo, live, files, ovs, cache)
    return snap


def _ship_overlaps(repo: str, live: list, files: dict, ovs: dict,
                   cache) -> dict:
    """uid -> [Overlap] for every done lane, with conflict levels from its
    flagged commit instead of its head. The integrator merges that commit
    (docs/agents/integration.md), so work after the flag must not turn the
    chip red, and a flagged commit that conflicts must, even after the lane
    merged the fix in later. A peer counts with what it would ship: its own
    flagged commit, or its head. File-level overlaps stay the head's: work
    after the flag is still worth knowing about. Where git can't say (a
    merge-tree error), the head's level stands."""
    out: dict = {}
    by_uid = {s.uid: s for s in live}
    for a in live:
        if not a.done:
            continue
        mine = set(a.done_paths)
        hot: dict = {}              # peer uid ("" = base) -> paths or None
        roots = {_norm(a.root)}     # a shared lane counts once, its first
        for b in live:
            if _norm(b.root) in roots:
                continue
            roots.add(_norm(b.root))
            ship, paths = ((b.done, b.done_paths) if b.done
                           else (b.head, b.committed))
            if mine & set(paths) and ship != a.done:
                found = _cached_conflicts(cache, repo, a.done, ship)
                hot[b.uid] = None if found is None else set(found)
        if mine and a.base_head:
            found = _cached_conflicts(cache, repo, a.done, a.base_head)
            hot[""] = None if found is None else set(found)
        result, seen = [], set()
        for o in ovs.get(a.uid, []):
            seen.add((o.peer_uid, o.path))
            paths = hot.get(o.peer_uid, set())
            if paths is None:
                result.append(o)                    # unknown: the head's
            elif o.path in paths:
                result.append(replace(o, state=CONFLICTS))
            elif o.level == CONFLICTS:              # only the head clashes
                peer = files.get(o.peer_uid, {}).get(o.path, "committed")
                result.append(replace(o, state=peer))
            else:
                result.append(o)
        for peer_uid, paths in hot.items():
            for path in sorted(paths or ()):
                if (peer_uid, path) in seen:
                    continue
                if peer_uid:
                    b = by_uid[peer_uid]
                    result.append(Overlap(path, b.uid, b.agent, b.branch,
                                          CONFLICTS, a.fork, b.fork))
                else:
                    result.append(Overlap(path, "", a.base_ref, a.base_ref,
                                          CONFLICTS, a.fork))
        out[a.uid] = result
    return out


def describe_overlap(o: Overlap) -> str:
    """One sentence for the agent that owns the lane, as a notice or a hook
    warning. No em dashes: agents quote these back to the user."""
    if not o.peer_uid:
        if o.level == CONFLICTS:
            return (f"{o.peer} changed {o.path} in a way that CONFLICTS with "
                    f"your commits. Merge {o.peer} into your branch now and "
                    f"resolve it while it is small.")
        return (f"{o.peer} changed {o.path}, which you also changed. Merge "
                f"{o.peer} into your branch now, while any conflict is small.")
    who = f"{o.peer} ({o.peer_branch})"
    if o.level == CONFLICTS:
        return (f"Your commits and those of {who} both change {o.path} and "
                f"would CONFLICT when merged. Keep your change there minimal "
                f"and coordinate through the board.")
    how = "uncommitted" if o.state == "dirty" else "committed"
    return (f"{who} also changed {o.path} ({how}). Keep your change there "
            f"small and local; the integrator merges both.")


def to_repo_path(path: str, roots: dict) -> str:
    """The main checkout's path for a file inside a lane (`roots` maps lane
    root -> repo root); any other path comes back unchanged. Lets the File
    Map show one tree for a repo, however many lanes touched it."""
    if not path:
        return path
    norm = os.path.normpath(path)
    for root, repo in roots.items():
        try:
            rel = os.path.relpath(norm, root)
        except ValueError:                  # another drive
            continue
        if rel == os.curdir or rel == os.pardir or \
                rel.startswith(os.pardir + os.sep):
            continue
        return os.path.join(repo, rel)
    return path


def fetch_base(repo: str, base: str) -> bool:
    """`git fetch origin <base>`, so overlap checks see what landed on the
    base. Writes refs: runs through LaneOps. False when there is no origin
    or the fetch failed (offline is normal, not an error worth a dialog).
    An empty `base` is looked up here, on the LaneOps worker."""
    if not git(["remote", "get-url", "origin"], repo).ok:
        return False
    base = base or default_base(repo)
    if not base:
        return False
    return git(["fetch", "--quiet", "--no-tags", "origin", base], repo,
               FETCH_TIMEOUT).ok


def _local_in_the_way(root: str, st: LaneStatus) -> list:
    """The lane's changed `.worktreeinclude` files (`st.local`) that the
    commits a refresh brings in touch: the same path, a folder above it or
    a path inside it. A copy differs too when only the main checkout's
    source changed, so one the base leaves alone must not hold the lane. A
    copy deleted from the lane has nothing to lose, and moving one aside is
    how the user clears this, and a path the lane tracks is left to git.
    Fails closed: an unchecked listing, or a diff git can't give, returns
    LOCAL_UNCHECKED first and then every untracked entry, so the refusal
    says the check was incomplete instead of claiming an overlap."""
    names = [p for p in st.local if not p.endswith(" (deleted)")]
    real = [n for n in names if n != LOCAL_UNCHECKED]
    if real:
        # a path the lane TRACKS (the base started tracking a former
        # include file) is git's own business: its fast-forward refuses a
        # tracked edit by itself, and a clean one must not be held
        # in chunks, like _include_candidates: one call with every long
        # path can pass the Windows command-line limit
        tracked = set()
        for i in range(0, len(real), 50):
            t = git(["ls-files", "-z", "--", *real[i:i + 50]], root)
            if t.ok:
                tracked |= {p.rstrip("/") for p in _z_list(t.out) if p}
        names = [n for n in names if n.rstrip("/") not in tracked]
    if not names:
        return []
    r = git(["diff", "--name-only", "-z", "HEAD", st.base_ref], root)
    if LOCAL_UNCHECKED in st.local or not r.ok:
        return [LOCAL_UNCHECKED] + [n for n in names if n != LOCAL_UNCHECKED]
    incoming = [p for p in _z_list(r.out) if p]
    return [n for n in names
            if any(p == n or p.startswith(n.rstrip("/") + "/")
                   or n.startswith(p + "/") for p in incoming)]


def refresh_lane(lane: dict) -> str:
    """Fast-forward a lane that holds nothing of its own to its base, so the
    agent starts its next task from the current base. Refuses a dirty lane
    and a lane with commits of its own (only ever `--ff-only`: no merge
    commit, no rewrite, nothing to lose). Returns the ref it moved to, ""
    when it was already there. Writes refs: runs through LaneOps."""
    st = lane_status(lane)
    if not st.exists:
        raise LaneError("missing", f"the lane folder {lane['root']} is gone")
    if st.dirty:
        raise LaneError("dirty", st.describe())
    if st.ahead or not st.merged:
        raise LaneError("unmerged", "the lane has commits of its own")
    if not st.base_ref:
        raise LaneError("base", "the lane has no base branch to follow")
    if not st.behind:
        return ""
    held = _local_in_the_way(lane["root"], st)
    if held[:1] == [LOCAL_UNCHECKED]:
        known = held[1:]
        raise LaneError("local", (
            f"could not check whether {st.base_ref} changes the local files "
            f"{refusal_examples(known)}" if known else
            "local files that could not be checked"))
    if held:
        # the lane's own copies of .worktreeinclude files (.env, local
        # config) differ from the main checkout's and the base changes them
        raise LaneError("local", f"local files changed: "
                                 f"{refusal_examples(held)}, and "
                                 f"{st.base_ref} changes them")
    # --no-overwrite-ignore: git's default replaces an ignored file the base
    # starts tracking without a word
    r = git(["merge", "--ff-only", "--quiet", "--no-overwrite-ignore",
             st.base_ref], lane["root"], WRITE_TIMEOUT)
    if not r.ok:
        text = "\n".join(t for t in (r.err, r.out) if t)
        found = overwrite_refusal(text)
        if found:
            paths = [p for ps in found.values() for p in ps]
            raise LaneError("local", f"{st.base_ref} would replace files in "
                                     f"the lane that git does not track, "
                                     f"ignores or that have local changes: "
                                     f"{refusal_examples(paths) or '?'}")
        raise LaneError("git", f"git merge --ff-only: {text or r.rc}")
    return st.base_ref


# -------------------------------------------------- .worktreeinclude ---

WORKTREEINCLUDE = ".worktreeinclude"
INCLUDE_MAX_FILES = 200
INCLUDE_MAX_BYTES = 50 * 1024 * 1024
# the record of what copy_worktree_includes copied into a lane, kept in the
# lane's own git folder (_include_manifest_path)
INCLUDE_MANIFEST = "aihive-worktreeinclude.json"
# the local_changes entry for files it could not check. `<` and `>` can't be
# in a Windows file name, so no real path reads the same.
LOCAL_UNCHECKED = "<unchecked>"


def _include_candidates(cwd: str, spec: str) -> tuple:
    """(paths, complete): untracked files under `cwd` that `spec` (a
    `.worktreeinclude`) names AND git ignores, repo-relative. `complete` is
    False when git failed or there were more candidates than the walk checks:
    the list may then leave files out. The junction folders are pruned from
    the walk by pathspec exclusion. `--exclude=node_modules/` would not do
    it: it marks every file under node_modules ignored, so git lists all of
    them (10,001 paths on a 10,000-file node_modules, against 1 with the
    pathspec, measured)."""
    r = git(["ls-files", "-z", "--others", "--ignored",
             f"--exclude-from={spec}", "--", ".",
             *(f":(exclude){name}" for name in JUNCTION_NAMES)], cwd)
    if not r.ok:
        return [], False
    cands = [p for p in _z_list(r.out)
             if p.replace("\\", "/").split("/")[0] not in JUNCTION_NAMES]
    complete = len(cands) <= INCLUDE_MAX_FILES * 2
    cands = cands[:INCLUDE_MAX_FILES * 2]
    ignored = []
    for i in range(0, len(cands), 50):
        chunk = cands[i:i + 50]
        # -z needs --stdin, which the runner has no pipe for: read lines, and
        # keep only exact matches (a name git had to quote is skipped)
        r = git(["-c", "core.quotepath=off", "check-ignore", "--", *chunk],
                cwd)
        if r.rc in (0, 1):          # 1 = none of these is ignored
            wanted = set(chunk)
            ignored.extend(ln for ln in r.out.splitlines() if ln in wanted)
        else:
            complete = False
    return ignored, complete


def _include_manifest_path(root: str) -> str:
    """Where the lane at `root` records the files copied into it: its own
    git folder, `<repo>/.git/worktrees/<id>/`. No commit can reach it, and
    `git worktree remove` deletes it with the lane. "" when `root` is not
    the top folder of a linked worktree (its `.git` is then no file), so
    the main checkout's git folder is never written."""
    if not os.path.isfile(os.path.join(root, ".git")):
        return ""
    r = git(["rev-parse", "--show-toplevel", "--git-path", INCLUDE_MANIFEST],
            root)
    lines = r.out.splitlines() if r.ok else []
    if len(lines) != 2 or not same_path(lines[0], root):
        return ""
    return os.path.join(root, lines[1])     # --git-path may be cwd-relative


def _write_include_manifest(root: str, copied: list) -> bool:
    path = _include_manifest_path(root)
    if not path:
        return False
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"copied": copied}, fh)
        os.replace(tmp, path)
    except OSError:
        return False
    return True


def _read_include_manifest(root: str):
    """The repo paths copy_worktree_includes recorded copying into the lane
    at `root`, or None without a readable record: a lane made before AI Hive
    kept one, or git or the file failed."""
    path = _include_manifest_path(root)
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    paths = data.get("copied") if isinstance(data, dict) else None
    if not isinstance(paths, list) or not all(
            isinstance(p, str) and p for p in paths):
        return None
    return paths


def local_changes(repo: str, root: str) -> list:
    """The lane's `.worktreeinclude` files that differ from the main
    checkout's copy: a `.env` the agent edited in its lane, one the main
    checkout doesn't have, or a copy the agent deleted (listed as
    "<path> (deleted)"). They are ignored, so `git status` never shows
    them, and `git worktree remove` deletes ignored files without asking.

    A deletion is judged against the record copy_worktree_includes left, so
    a file the main checkout gained after the lane was made is not taken
    for one. A lane without a readable record counts every file the main
    checkout would copy as copied.

    Fails closed: when a listing can't be completed (git failed, or more
    files than the walk checks) the result holds LOCAL_UNCHECKED, which
    keeps the lane like any change does. [] when the repo has no
    `.worktreeinclude` and the lane recorded no copies."""
    import filecmp
    spec = os.path.join(repo, WORKTREEINCLUDE)
    copied = _read_include_manifest(root)
    present, complete = [], True
    if os.path.isfile(spec):
        present, complete = _include_candidates(root, spec)
        if copied is None:
            copied, main_complete = _include_candidates(repo, spec)
            complete = complete and main_complete
    out = []
    for rel in dict.fromkeys([*present, *(copied or ())]):
        mine, theirs = os.path.join(root, rel), os.path.join(repo, rel)
        name = rel.replace("\\", "/")
        try:
            if not os.path.lexists(mine):
                if os.path.lexists(theirs):
                    out.append(f"{name} (deleted)")
                continue
            same = (os.path.isfile(theirs)
                    and filecmp.cmp(mine, theirs, shallow=False))
        except OSError:
            same = False            # can't compare: keep the lane
        if not same:
            out.append(name)
    if not complete:
        out.append(LOCAL_UNCHECKED)
    return out


def copy_worktree_includes(repo: str, root: str) -> list:
    """Copy the repo's gitignored local files that `.worktreeinclude`
    (gitignore syntax, at the repo root) names into a new lane: a `.env`, a
    local config. Only files git IGNORES are copied (a tracked file is
    already in the lane), never anything under a junction, never over an
    existing file, and at most INCLUDE_MAX_FILES / INCLUDE_MAX_BYTES.
    Records what it copied in the lane's git folder, an empty record
    without a `.worktreeinclude`, so local_changes can tell a copy the agent
    deleted from a file the lane never got. Best-effort: returns the repo
    paths copied, never raises."""
    import shutil
    spec = os.path.join(repo, WORKTREEINCLUDE)
    ignored = (_include_candidates(repo, spec)[0] if os.path.isfile(spec)
               else [])
    copied, total = [], 0
    for rel in ignored:
        if len(copied) >= INCLUDE_MAX_FILES:
            break
        src, dst = os.path.join(repo, rel), os.path.join(root, rel)
        try:
            if not os.path.isfile(src) or os.path.lexists(dst):
                continue
            size = os.path.getsize(src)
            if total + size > INCLUDE_MAX_BYTES:
                continue
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)
            total += size
            copied.append(rel.replace("\\", "/"))
        except OSError:
            continue
    _write_include_manifest(root, copied)
    return copied
