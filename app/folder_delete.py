"""Deleting a workspace's project folder along with the workspace.

Only the user's tick in the Delete workspace dialog asks for it
(`MainWindow._confirm_delete_workspace`), and it is off every time the dialog
opens. Three rules keep a tick from costing more than the project:

- The folder goes to the Recycle Bin, never through `shutil.rmtree`. The shell
  moves it as a whole: a file some program holds open makes it refuse with
  nothing touched, and a junction inside (a linked `.venv`) goes as a link,
  its target left alone. Both measured on Windows 11. A drive without a
  Recycle Bin refuses too, and the folder stays.
- `why_not` names the folders the dialog never offers: one another workspace
  works in, and one that holds the user's home, Documents, a CLI's login
  (CLAUDE.md "Accounts": a login file is never deleted), AI Hive itself or
  the like.
- A lane is a git worktree BESIDE the project, and its commits live in the
  project's `.git`. While any worktree outside the folder is still there
  (`outside_worktrees`), or a lane of the workspace is, the folder is kept.
  The second covers a workspace on a subfolder of its repository, whose
  `.git` lies above the folder.

Paths are compared resolved, so a junction or another spelling of a folder is
still that folder. Nothing here runs git.
"""

from __future__ import annotations

import os
from pathlib import Path

from PySide6.QtCore import QFile, QStandardPaths

from . import accounts
from . import lanes
from . import session_sync

# `delete_folder`'s answers
DONE = ""
LANES = "lanes"         # a worktree outside the folder needs its .git
IN_USE = "in_use"       # the shell refused to move it


def _key(path: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.realpath(path)))


def holds(folder: str, path: str) -> bool:
    """Whether `path` is `folder` or lies anywhere inside it."""
    if not folder or not path:
        return False
    top, inner = _key(folder), _key(path)
    return inner == top or inner.startswith(top.rstrip(os.sep) + os.sep)


def _personal_folders() -> list:
    where = QStandardPaths.StandardLocation
    return [os.path.expanduser("~")] + [
        QStandardPaths.writableLocation(w)
        for w in (where.DesktopLocation, where.DocumentsLocation,
                  where.DownloadLocation, where.PicturesLocation,
                  where.MusicLocation, where.MoviesLocation)]


def _login_folders() -> list:
    """Each CLI's own folder and the file its main login is in."""
    found = [session_sync.gemini_dir()]
    for provider in accounts.SWITCHABLE:
        found += [accounts.main_home(provider),
                  accounts.login_file(accounts.main_account(provider))]
    return found


def why_not(folder: str, used: list, own: list = ()) -> str:
    """Why `folder` can't be deleted with its workspace, as the end of a
    sentence for the user, or "" when it can. `used` is (workspace name,
    its paths) for every OTHER workspace, `own` the folders AI Hive needs."""
    key = _key(folder)
    if os.path.dirname(key) == key:
        return "it is a whole drive"
    if any(holds(folder, p) for p in _personal_folders()):
        return "it is one of your personal folders, or holds one"
    # the extra logins: every folder in there, a forgotten account's too
    extra = accounts.root_dir()
    if (holds(folder, extra) or holds(extra, folder)
            or any(holds(folder, p) for p in _login_folders())):
        return "it holds the login of an AI CLI"
    if any(holds(folder, p) for p in own):
        return "AI Hive runs from it or keeps its data there"
    for name, paths in used:
        if any(holds(folder, p) for p in paths):
            return f"the workspace “{name}” works in it too"
    return ""


def outside_worktrees(folder: str) -> list:
    """The worktrees of the repository in `folder` that lie outside it and
    are still on disk. Empty when the repository's git dir is not in
    `folder`: then deleting the folder takes no commits along."""
    common = lanes.read_common_dir(folder)
    if not common or not holds(folder, common):
        return []
    found = []
    for entry in sorted(Path(common, "worktrees").glob("*/gitdir")):
        dot_git = entry.read_text(encoding="utf-8", errors="replace").strip()
        # relative with git's worktree.useRelativePaths
        dot_git = os.path.normpath(os.path.join(entry.parent, dot_git))
        root = os.path.dirname(dot_git)
        if os.path.exists(dot_git) and not holds(folder, root):
            found.append(root)
    return found


def move_to_trash(path: str) -> bool:
    return QFile(path).moveToTrash()


def delete_folder(folder: str, pids=(), lane_roots=()) -> tuple:
    """Move `folder` to the Recycle Bin once the closed agents' processes
    have exited: (DONE, LANES or IN_USE, the worktrees in the way).
    `lane_roots` are the closed workspace's lanes, in the way while their
    folders exist: a retire removes the ones that hold nothing. Runs on a
    lane_ops worker thread, after the retires queued before it."""
    lanes.wait_for_exit(pids, lanes.EXIT_WAIT_S)
    if not os.path.lexists(folder):
        return DONE, []
    kept = outside_worktrees(folder)
    kept += [r for r in lane_roots if os.path.isdir(r)
             and not any(lanes.same_path(r, k) for k in kept)]
    if kept:
        return LANES, kept
    if move_to_trash(folder) and not os.path.lexists(folder):
        return DONE, []
    return IN_USE, []
