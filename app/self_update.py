"""Update AI Hive itself from GitHub `main`: the decisions, with no Qt.

Qt-free and stdlib-only, the same class of module as `cli_update.py`: every
function takes an injected `Runner` (argv, timeout -> (rc, output), never
raises), and the real one (`subprocess_runner`) is armed only from `main.py`
through `MainWindow.arm_self_update`. The offscreen suite shares
`create_main_window` and must never fetch, merge or pip install.

WHY GIT AND NOT A DOWNLOAD
--------------------------
AI Hive runs from a git clone (`AI Hive.bat` launches the clone's `.venv`), so
the clone already knows where it came from and how to move forward. A check is
`git fetch origin main` plus two `git show origin/main:<file>` reads; an
update is `git merge --ff-only origin/main`. No GitHub API, no token, no rate
limit, and nothing written anywhere git would not write it.

THE VERSION IS THE SIGNAL, NOT THE COMMIT
-----------------------------------------
Every PR merged to main bumps `app/__init__.py:__version__` (CLAUDE.md), so
"there is an update" means the remote version is HIGHER than the local one.
A remote with newer commits but the same version (a direct docs push) is not
offered, and a local clone AHEAD of main (a developer on this very folder) is
never told to "update" backwards.

THE CHANGELOG TRAVELS WITH THE CODE
-----------------------------------
`CHANGELOG.md` has one `## x.y.z` section per version, newest first, and is
read from `origin/main` by the same fetch, so the notes shown are exactly the
notes for what would be merged. Every section in (installed, remote] is shown,
so a user three versions behind reads all three. A smoke check keeps the top
section equal to `__version__`. If a section is missing (an older remote, or a
forgotten entry) the commit subjects stand in, so the dialog is never blank.

NOTHING HERE EVER OVERWRITES THE USER'S WORK
--------------------------------------------
This folder is also where the app is developed, often by several agents at
once, so an update is only attempted on a clean `main` that is an ancestor of
`origin/main`. Anything else (another branch, modified tracked files, local
commits not on GitHub) is reported as `blocked` with the reason, and no git
command that writes is run. There is no `reset`, no `stash`: fast-forward or
nothing. Untracked files are left alone; if the update would overwrite one,
git itself refuses the merge and that refusal is reported, naming the file.
That includes gitignored files (`--no-overwrite-ignore`): by default git
replaces an ignored file that an incoming commit starts tracking.

A PACKAGE INSTALL THAT FAILS IS REMEMBERED
------------------------------------------
An update that changes requirements.txt is a merge and then a pip install.
If pip fails or is interrupted, the next launch would import the new code
without its packages. So `apply` writes a marker into the checkout's git
dir before that merge (`PENDING_MARKER`: from, to, time) and clears it only
when pip succeeds or the merge is refused. main.py checks it before it
imports any app module and offers the pip step again.

THE LAUNCH NEVER WAITS ON GITHUB
--------------------------------
Starting AI Hive runs no git at all. It used to fetch and fast-forward
before the window existed, about a second of blank screen on every launch.
Now the Options switch "Update AI Hive in the background" (default on) runs
`background_update` off the GUI thread a minute after launch and then every
hour (`MainWindow.start_app_update_checks`). With it off, only the version
button checks. Either way the pulled files run from the next launch.

The background install is the version button's `apply`, pinned to the
commit `check` read its version and notes from (`Check.commit`), so an
agent's fetch landing in between cannot widen it. It skips an update that changes `requirements.txt`: pip would
replace packages this process has loaded (PySide6 among them) with no
dialog to report a failure, so that update waits for the user's click. It
never switches branches: an agent may be committing on the branch this
folder sits on, so a folder off main is only reported, on the button. The
integrator's main-checkout step (docs/agents/integration.md) moves a folder
left on a merged branch back to main.

THE USER RESTARTS, NEVER US
---------------------------
Python has already imported the running code, so the pulled files take effect
on the next launch. Restarting is the user's call (their agents are running),
so an applied update only ever says "restart to finish". The restart-pending
state is DERIVED, not stored: the version in the file on disk is higher than
the version this process imported. That also covers a user who ran `git pull`
by hand.

The "Restart to update" button restarts on the user's click. `relaunch`
starts a detached `main.py --restarted <pid>`, then the window closes as
usual. The new process cannot run beside the old one (the single-instance
mutex), so `--restarted` makes it wait for that mutex to come free, while
the old pid runs, before it loads the session the old process saves on its
way out. If the old one is gone and the mutex is still held, the user
opened AI Hive by hand meanwhile, and the new process exits quietly. Before restarting,
MainWindow names every agent a restart would interrupt and lets the user
wait for them instead.

No em dash in any string below: `detail` and `blocked` are read by the user.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from enum import Enum

from .cli_update import RC_TIMEOUT, needs_update, version_tuple

# The folder that holds `main.py`, `app/` and `.git`.
REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

REMOTE = "origin"
BRANCH = "main"
UPSTREAM = f"{REMOTE}/{BRANCH}"

FETCH_TIMEOUT_S = 30.0
GIT_TIMEOUT_S = 15.0
MERGE_TIMEOUT_S = 60.0
PIP_TIMEOUT_S = 600.0

# fallback notes are commit subjects; a clone far behind must not fill the
# dialog with hundreds of lines
MAX_FALLBACK_COMMITS = 40

_VERSION_ASSIGN_RE = re.compile(
    r"""^__version__\s*=\s*["']([^"']+)["']""", re.M)
_SECTION_RE = re.compile(r"^##\s+v?(\d+\.\d+\.\d+)\b.*$", re.M)


class Status(str, Enum):
    UPDATE_AVAILABLE = "update_available"
    UP_TO_DATE = "up_to_date"
    RESTART_PENDING = "restart_pending"
    ERROR = "error"


@dataclass
class Check:
    status: Status
    running: str = ""       # the version this process imported
    installed: str = ""     # the version in app/__init__.py on disk
    remote: str = ""        # the version on origin/main
    notes: str = ""         # markdown, the changes the user would get
    blocked: str = ""       # why an available update cannot be applied here
    detail: str = ""        # the error, for Status.ERROR
    # set by `background_update` alone: the update changes requirements.txt,
    # so it was left for the user's click
    needs_packages: bool = False
    commit: str = ""        # the origin/main commit the fetch brought
                            # ("" when git could not name it)


@dataclass
class Applied:
    ok: bool
    version: str = ""
    detail: str = ""
    deps_changed: bool = False
    deps_ok: bool = True
    log: list = field(default_factory=list)


# ------------------------------------------------------------- versions ---

def version_from_source(text) -> str:
    """The `__version__ = "x.y.z"` value in `app/__init__.py` source, or ""."""
    if not isinstance(text, str):
        return ""
    found = _VERSION_ASSIGN_RE.search(text)
    return found.group(1).strip() if found else ""


def read_installed_version(repo: str = REPO_DIR) -> str:
    """The version the NEXT launch will run: the file on disk, not memory."""
    try:
        with open(os.path.join(repo, "app", "__init__.py"),
                  encoding="utf-8") as f:
            return version_from_source(f.read())
    except OSError:
        return ""


# ------------------------------------------------------------ changelog ---

def parse_changelog(text) -> list:
    """`CHANGELOG.md` -> [(version, body)] in file order. Anything above the
    first `## x.y.z` heading (the title, a preamble) is dropped."""
    if not isinstance(text, str) or not text:
        return []
    heads = list(_SECTION_RE.finditer(text))
    sections = []
    for i, head in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(text)
        sections.append((head.group(1), text[head.end():end].strip()))
    return sections


def notes_between(changelog, low: str, high: str) -> str:
    """Markdown for every section with low < version <= high, newest first.
    "" when the changelog says nothing about that range."""
    lo, hi = version_tuple(low), version_tuple(high)
    if not lo or not hi:
        return ""
    picked = [(v, body) for v, body in parse_changelog(changelog)
              if lo < version_tuple(v) <= hi]
    picked.sort(key=lambda s: version_tuple(s[0]), reverse=True)
    return "\n\n".join(f"### v{v}\n\n{body}".rstrip() for v, body in picked)


def _fallback_notes(log_output: str) -> str:
    lines = [ln.strip() for ln in (log_output or "").splitlines()
             if ln.strip()]
    if not lines:
        return ""
    return ("### Changes\n\n"
            + "\n".join(f"- {ln}" for ln in lines[:MAX_FALLBACK_COMMITS]))


# ------------------------------------------------------------------ git ---

def _git(repo: str, *args) -> list:
    return ["git", "-C", repo, *args]


def _first_line(text) -> str:
    for line in (text or "").splitlines():
        if line.strip():
            return line.strip()
    return ""


def _git_error(what: str, rc: int, output: str) -> str:
    if rc == RC_TIMEOUT:
        return f"{what} took too long. Check your connection and try again."
    if rc == 127:
        return "Git was not found. Install Git for Windows to update AI Hive."
    reason = _first_line(output)
    return f"{what} failed" + (f": {reason}" if reason else ".")


def blocked_reason(runner, repo: str = REPO_DIR, target: str = UPSTREAM) -> str:
    """Why `git merge --ff-only <target>` must not run here, or "".

    Read-only. Run at check time so the dialog can say it up front, and again
    right before the merge because agents may have changed the folder since."""
    rc, out = runner(_git(repo, "rev-parse", "--abbrev-ref", "HEAD"),
                     GIT_TIMEOUT_S)
    if rc != 0:
        return _git_error("Reading the current branch", rc, out)
    branch = _first_line(out)
    if branch != BRANCH:
        return (f"This folder is on the branch '{branch}', not '{BRANCH}'. "
                "Switch to main to update from here.")
    rc, out = runner(_git(repo, "status", "--porcelain",
                          "--untracked-files=no"), GIT_TIMEOUT_S)
    if rc != 0:
        return _git_error("Reading local changes", rc, out)
    if out.strip():
        return ("This folder has local changes to AI Hive's files. Commit "
                "or discard them, then update.")
    rc, out = runner(_git(repo, "merge-base", "--is-ancestor", "HEAD",
                          target), GIT_TIMEOUT_S)
    if rc == 1:
        return ("This folder has commits that are not on GitHub's main, so "
                "it cannot simply move forward. Update it with git by hand.")
    if rc != 0:
        return _git_error("Comparing with GitHub", rc, out)
    return ""


def check(runner, repo: str = REPO_DIR, running: str = "") -> Check:
    """Fetch main and decide. Never raises; every failure is `Status.ERROR`
    with a sentence the user can act on."""
    installed = read_installed_version(repo)
    pending = needs_update(running, installed)
    base = Check(Status.UP_TO_DATE, running=running, installed=installed)

    def restart_or(err: Check) -> Check:
        # a pulled but not yet running update is still worth reporting when
        # the network is down, so a failed fetch falls back to it
        return _restart_pending(base, runner, repo) if pending else err

    rc, out = runner(_git(repo, "fetch", "--quiet", REMOTE, BRANCH),
                     FETCH_TIMEOUT_S)
    if rc != 0:
        return restart_or(Check(Status.ERROR, running, installed,
                                detail=_git_error("Checking GitHub", rc, out)))
    # every read below names the commit this fetch brought, not the ref: an
    # agent's fetch can move origin/main mid-check, and `background_update`
    # installs exactly what this check read
    rc, out = runner(_git(repo, "rev-parse", "--verify", "--quiet", UPSTREAM),
                     GIT_TIMEOUT_S)
    base.commit = _first_line(out) if rc == 0 else ""
    ref = base.commit or UPSTREAM
    rc, out = runner(_git(repo, "show", f"{ref}:app/__init__.py"),
                     GIT_TIMEOUT_S)
    remote = version_from_source(out) if rc == 0 else ""
    if not remote:
        return restart_or(Check(
            Status.ERROR, running, installed,
            detail="Could not read the version on GitHub's main."))
    base.remote = remote
    if not needs_update(installed, remote):
        return _restart_pending(base, runner, repo) if pending else base

    base.status = Status.UPDATE_AVAILABLE
    base.notes = _notes(runner, repo, installed, remote, "HEAD", ref)
    base.blocked = blocked_reason(runner, repo, ref)
    return base


def _restart_pending(base: Check, runner, repo: str) -> Check:
    base.status = Status.RESTART_PENDING
    # the notes for what the user will get on restart come from the files
    # already on disk, so no network is needed for them
    try:
        with open(os.path.join(repo, "CHANGELOG.md"), encoding="utf-8") as f:
            base.notes = notes_between(f.read(), base.running, base.installed)
    except OSError:
        base.notes = ""
    return base


def _notes(runner, repo, low, high, old_ref, new_ref) -> str:
    rc, out = runner(_git(repo, "show", f"{new_ref}:CHANGELOG.md"),
                     GIT_TIMEOUT_S)
    notes = notes_between(out, low, high) if rc == 0 else ""
    if notes:
        return notes
    rc, out = runner(_git(repo, "log", "--no-merges", "--format=%s",
                          f"-{MAX_FALLBACK_COMMITS}", f"{old_ref}..{new_ref}"),
                     GIT_TIMEOUT_S)
    return _fallback_notes(out) if rc == 0 else ""


# ---------------------------------------------------------------- apply ---

def apply(runner, repo: str = REPO_DIR, python: str = "",
          target: str = UPSTREAM, packages: bool = True) -> Applied:
    """Fast-forward to origin/main (or the commit `target` names), then
    install requirements if they changed.

    Assumes `check` fetched moments ago. Re-checks `blocked_reason` first, so
    a folder that changed since the dialog opened is refused, not merged.
    When requirements.txt changes, the pending-install marker is written
    before the merge and cleared only once pip succeeds (or the merge is
    refused).

    `packages=False` is the install nobody watches: it refuses, before the
    merge, an update that changes requirements.txt from the commit the merge
    moves from, and it never runs pip."""
    blocked = blocked_reason(runner, repo, target)
    if blocked:
        return Applied(False, detail=blocked)
    rc, out = runner(_git(repo, "rev-parse", "HEAD"), GIT_TIMEOUT_S)
    old_head = _first_line(out) if rc == 0 else ""
    if not old_head:
        return Applied(False, detail=_git_error("Reading the current commit",
                                                rc, out))
    # packages an earlier update could not install are still missing (the
    # user chose to start without them): they ride along with this update
    # whatever its own requirements.txt says
    pending = read_pending_install(repo)
    still_pending = bool(pending)
    # rc 1 is a change; anything else means git could not tell
    rc, _ = runner(_git(repo, "diff", "--quiet", old_head, target, "--",
                        "requirements.txt"), GIT_TIMEOUT_S)
    if (rc != 0 or still_pending) and not packages:
        # an install nobody watches only goes ahead on a clear no
        return Applied(False, deps_changed=True, detail=(
            "It needs new Python packages, so it waits for you."))
    marked = False
    if rc != 0 or still_pending:
        # the merge and pip are two steps, and only a marker on disk
        # survives a failed or interrupted pip (module docstring). It
        # names the commit, so the merge below moves to exactly that one,
        # and with no marker there is no merge.
        new_head = _resolve_commit(runner, repo, target)
        if not new_head:
            return Applied(False, detail=(
                "Could not read which version to install. Check for "
                "updates again."))
        target = new_head
        marked = write_pending_install(repo, old_head, new_head,
                                       owed=old_head if still_pending else "")
        if not marked:
            return Applied(False, deps_changed=True, detail=(
                "Updating stopped: AI Hive could not write its note in the "
                f".git folder ({PENDING_MARKER}) that lets it finish "
                "installing packages if that step is cut off. Check that "
                "the folder is writable, then update again."))
    # --no-overwrite-ignore: a gitignored local file that the update starts
    # tracking is refused, not silently replaced (git's default overwrites
    # it and exits 0)
    rc, out = runner(_git(repo, "merge", "--ff-only", "--no-overwrite-ignore",
                          "--quiet", target), MERGE_TIMEOUT_S)
    if rc != 0:
        # nothing to finish on the next launch, but only when HEAD really
        # stayed put: a merge that timed out may still have moved it
        if marked:
            hrc, hout = runner(_git(repo, "rev-parse", "HEAD"), GIT_TIMEOUT_S)
            # a fast-forward that wrote the files but not the ref (a stale
            # main.lock) leaves new requirements on disk under the old HEAD
            drc, _ = runner(_git(repo, "diff", "--quiet", old_head, "--",
                                 "requirements.txt"), GIT_TIMEOUT_S)
            if hrc == 0 and _first_line(hout) == old_head and drc != 0:
                write_pending_install(repo, old_head, target, owed=old_head)
            elif hrc == 0 and _first_line(hout) == old_head:
                if still_pending:   # the earlier install is still owed
                    _write_marker(repo, pending)
                else:
                    clear_pending_install(repo)
        return Applied(False, detail=merge_error(rc, out), log=[out])
    result = Applied(True, version=read_installed_version(repo), log=[out])

    rc, _ = runner(_git(repo, "diff", "--quiet", old_head, "HEAD", "--",
                        "requirements.txt"), GIT_TIMEOUT_S)
    result.deps_changed = rc != 0 or still_pending
    if result.deps_changed and not packages:
        # HEAD moved between the look above and the merge: the files are
        # in, the packages are not, and the text says what to run. The
        # marker lets the next launch offer to install them.
        result.deps_ok = False
        rc, out = runner(_git(repo, "rev-parse", "HEAD"), GIT_TIMEOUT_S)
        if rc == 0 and _first_line(out):
            write_pending_install(repo, old_head, _first_line(out))
    elif result.deps_changed:
        if not marked:
            # HEAD moved under the look above: mark before pip all the same
            rc, out = runner(_git(repo, "rev-parse", "HEAD"), GIT_TIMEOUT_S)
            if rc == 0 and _first_line(out):
                marked = write_pending_install(repo, old_head,
                                               _first_line(out))
        py = python or venv_python()
        rc, out = runner([py, "-m", "pip", "install", "--disable-pip-version-check",
                          "-r", os.path.join(repo, "requirements.txt")],
                         PIP_TIMEOUT_S)
        result.log.append(out)
        result.deps_ok = rc == 0
        if result.deps_ok:
            clear_pending_install(repo)
    elif marked:
        clear_pending_install(repo)
    result.detail = applied_text(result)
    return result


def _resolve_commit(runner, repo: str, target: str) -> str:
    """The full commit id `target` names now, or ""."""
    rc, out = runner(_git(repo, "rev-parse", "--verify", "--quiet",
                          f"{target}^{{commit}}"), GIT_TIMEOUT_S)
    return _first_line(out) if rc == 0 else ""


_OVERWRITE_RE = re.compile(r"would be overwritten by (?:merge|checkout)",
                           re.I)
_LOSE_UNTRACKED_RE = re.compile(r"would lose untracked files", re.I)


def merge_error(rc: int, output: str) -> str:
    """The sentence for a refused merge. A file in the way is named, with
    what to do about it; anything else is `_git_error`."""
    lines = (output or "").splitlines()
    for i, line in enumerate(lines):
        # git in another language words it differently, but keeps the
        # shape: a line ending in a colon, then the paths, indented
        if not (_OVERWRITE_RE.search(line) or line.rstrip().endswith(":")):
            continue
        names = []
        for follow in lines[i + 1:]:
            if not follow[:1].isspace() or not follow.strip():
                break
            names.append(follow.strip())
        if not names:
            continue
        shown = ", ".join(names[:3])
        if len(names) > 3:
            shown += f" and {len(names) - 3} more"
        one = len(names) == 1
        if _LOSE_UNTRACKED_RE.search(line):
            # a folder the update turns into a file: only what the user
            # added there is in the way, its tracked files must stay
            return (f"Updating stopped because it would remove files you "
                    f"added in {shown} in the AI Hive folder. Move those "
                    "files somewhere else, then update again.")
        return (f"Updating stopped because it would replace {shown} in the "
                f"AI Hive folder. Move {'that file' if one else 'those files'}"
                " somewhere else, then update again.")
    return _git_error("Updating", rc, output)


# ------------------------------------------------- interrupted installs ---
# A marker in the checkout's git dir records that the merge moved to new
# code whose packages are not installed yet. It is never tracked and stays
# with this checkout (the same idea as `lanes.INCLUDE_MANIFEST`). main.py
# reads it with the stdlib alone before it imports any app module, and
# offers the pip step again when HEAD is still the marker's `to` commit.
# main.py spells the name out too (it must not import this module).

PENDING_MARKER = "aihive-update-pending.json"


def git_dir(repo: str = REPO_DIR) -> str:
    """The checkout's own git dir, read from disk without git, or "". A
    worktree's `.git` is a file that points at it."""
    dot = os.path.join(repo, ".git")
    if os.path.isdir(dot):
        return dot
    try:
        with open(dot, encoding="utf-8") as f:
            head = f.readline().strip()
    except (OSError, ValueError):   # ValueError: a pointer not in UTF-8
        return ""
    if not head.startswith("gitdir:"):
        return ""
    path = head[len("gitdir:"):].strip()
    path = path if os.path.isabs(path) else os.path.join(repo, path)
    return os.path.normpath(path) if os.path.isdir(path) else ""


def pending_install_path(repo: str = REPO_DIR) -> str:
    folder = git_dir(repo)
    return os.path.join(folder, PENDING_MARKER) if folder else ""


def write_pending_install(repo: str, from_commit: str, to_commit: str,
                          owed: str = "") -> bool:
    """Record the interrupted-install marker. False when it could not be
    written (the in-memory restart latch still holds for this run).
    `owed` names the commit an earlier, skipped install is still due for:
    main.py accepts either commit, so an update cut off before its merge
    moved HEAD does not lose that earlier install."""
    path = pending_install_path(repo)
    if not path:
        return False
    import datetime
    body = {"from": from_commit, "to": to_commit,
            "time": datetime.datetime.now().isoformat(timespec="seconds")}
    if owed:
        body["owed"] = owed
    return _write_marker(repo, body)


def _write_marker(repo: str, body: dict) -> bool:
    path = pending_install_path(repo)
    if not path:
        return False
    import json
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(body, f)
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def read_pending_install(repo: str = REPO_DIR) -> dict:
    """The marker's contents, or {} when there is none (or it is unreadable)."""
    path = pending_install_path(repo)
    if not path:
        return {}
    import json
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def clear_pending_install(repo: str = REPO_DIR) -> None:
    path = pending_install_path(repo)
    if path:
        try:
            os.remove(path)
        except OSError:
            pass


# ----------------------------------------------------------- background ---

def background_update(runner, repo: str = REPO_DIR, running: str = "",
                      wanted=None):
    """The Options switch's check: `check`, then `apply` when the update can
    install with nobody watching. Returns `(Check, Applied or None)`; None
    means nothing was installed: no update, a blocked folder, an update
    that changes requirements.txt (`Check.needs_packages`), or `wanted()`
    saying no once the check is done (the switch went off, or the window is
    closing). Never raises."""
    found = check(runner, repo, running)
    target = found.commit
    if (found.status is not Status.UPDATE_AVAILABLE or found.blocked
            or not target):
        return found, None
    if wanted is not None and not wanted():
        return found, None
    applied = apply(runner, repo, target=target, packages=False)
    if not applied.ok and applied.deps_changed:
        found.needs_packages = True
        return found, None
    return found, applied


def applied_text(result: Applied) -> str:
    if not result.ok:
        return result.detail
    text = (f"Updated to v{result.version}. Restart AI Hive to use it. Your "
            "agents keep running until you do.") if result.version else (
            "Updated. Restart AI Hive to use it.")
    if result.deps_changed and not result.deps_ok:
        text += ("\n\nThe update needs new Python packages and installing "
                 "them failed. After closing AI Hive, run:\n"
                 ".venv\\Scripts\\python.exe -m pip install -r requirements.txt")
    return text


def venv_python() -> str:
    """The console python next to the running interpreter. The app runs under
    `pythonw.exe`, which pip works with but whose output nobody could read."""
    exe = sys.executable or "python"
    folder, name = os.path.split(exe)
    if name.lower() == "pythonw.exe":
        candidate = os.path.join(folder, "python.exe")
        if os.path.exists(candidate):
            return candidate
    return exe


def audit_line(result, tag: str = "") -> str:
    """One `SELF-UPDATE` line for session forensics. `tag` names who ran it
    ("background"); the version button's lines carry none."""
    head = f"SELF-UPDATE {tag} " if tag else "SELF-UPDATE "
    if isinstance(result, Applied):
        return (f"{head}apply ok={result.ok} version={result.version} "
                f"deps_changed={result.deps_changed} deps_ok={result.deps_ok} "
                f"detail={_first_line(result.detail)!r}")
    if isinstance(result, Check):
        return (f"{head}check status={result.status.value} "
                f"running={result.running} installed={result.installed} "
                f"remote={result.remote} blocked={bool(result.blocked)} "
                f"needs_packages={result.needs_packages} "
                f"detail={_first_line(result.detail)!r}")
    return f"{head}?"


# ------------------------------------------------------------- restart ---

RESTART_FLAG = "--restarted"
CREATE_BREAKAWAY_FROM_JOB = 0x01000000


def relaunch_argv(repo: str = REPO_DIR) -> list:
    """The command that starts AI Hive again: the clone's windowless venv
    python, which is what `AI Hive.bat` starts, else the running interpreter
    without its console. It passes this process's pid, the one holding the
    mutex, so the new one waits exactly as long as this one runs."""
    main_py = os.path.join(repo, "main.py")
    exe = os.path.join(repo, ".venv", "Scripts", "pythonw.exe")
    if not os.path.isfile(exe):
        exe = sys.executable or "pythonw"
        folder, name = os.path.split(exe)
        windowless = os.path.join(folder, "pythonw.exe")
        if name.lower() == "python.exe" and os.path.isfile(windowless):
            exe = windowless
    return [exe, main_py, RESTART_FLAG, str(os.getpid())]


def job_kills_on_close() -> bool:
    """This process sits in a Windows job that kills its processes when the
    job closes. A child that cannot break away from it may die with us."""
    if os.name != "nt":
        return False
    import ctypes
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    query = k32.QueryInformationJobObject
    query.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                      wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    query.restype = wintypes.BOOL
    info = BasicLimits()
    # a NULL job is the calling process's own; the call fails outside one.
    # 2 is JobObjectBasicLimitInformation, 0x2000 KILL_ON_JOB_CLOSE
    if not query(None, 2, ctypes.byref(info), ctypes.sizeof(info), None):
        return False
    return bool(info.LimitFlags & 0x2000)


def relaunch(repo: str = REPO_DIR, popen=None) -> str:
    """Start a new AI Hive that outlives this one. Returns "" once it has
    started, else why it could not. Never called from the smoke suite.

    Detached, and out of any job this process sits in: a job that closes
    with this process would take the new one down too. A job that forbids
    breakaway refuses that flag. The start is retried inside the job only
    when the job does not kill its processes on close. `popen` is for
    tests."""
    argv = relaunch_argv(repo)
    popen = popen or subprocess.Popen
    if os.name == "nt":
        base = (subprocess.DETACHED_PROCESS
                | subprocess.CREATE_NEW_PROCESS_GROUP)
        attempts = (base | CREATE_BREAKAWAY_FROM_JOB, base)
    else:
        attempts = (0,)
    why = ""
    for flags in attempts:
        if flags != attempts[0] and job_kills_on_close():
            return ("AI Hive runs inside a job that would close the new "
                    "copy along with this one")
        try:
            popen(argv, cwd=repo, stdin=subprocess.DEVNULL,
                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                  close_fds=True, creationflags=flags)
            return ""
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            why = str(e) or type(e).__name__
    return why


# --------------------------------------------------------------- runner ---

def subprocess_runner(argv, timeout: float = GIT_TIMEOUT_S) -> tuple:
    """The one place this module touches the machine; never called from the
    smoke suite. No console window, closed stdin, and git is told never to
    prompt in a terminal nobody can see."""
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW",
                                          0x08000000)
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        res = subprocess.run(
            list(argv), capture_output=True, text=True, encoding="utf-8",
            errors="replace", stdin=subprocess.DEVNULL, env=env,
            timeout=(timeout if timeout and timeout > 0 else None), **kwargs)
    except subprocess.TimeoutExpired:
        return RC_TIMEOUT, ""
    except FileNotFoundError:
        return 127, ""
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        return 127, str(e)
    return res.returncode, (res.stdout or "") + (res.stderr or "")
