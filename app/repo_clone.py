"""Cloning a GitHub repository's default branch for New Workspace.

Qt-free. `clone_default_branch` blocks on git, so the window calls it on a
worker thread. It deletes only a folder it made itself.
"""

import os
import shutil
import subprocess


def _folder_id(path: str):
    """(device, file id) of a folder, None when it can't be read: tells the
    folder this code made from one put at the same path later."""
    try:
        st = os.stat(path, follow_symlinks=False)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def clone_default_branch(remote: str, destination: str) -> str:
    """Clone `remote`'s default branch into `destination`; return git's error
    text, or "" on success. A failed clone leaves no folder behind.

    No `--branch`: git then checks out whatever the remote's HEAD points at,
    so `main`, `master`, `trunk` or any other default name all work. Naming
    `main` here made every repo whose default is `master` fail with "Remote
    branch main not found". `--single-branch` still fetches only that branch.

    The destination is created here first, with `os.mkdir`, which fails
    when anything is already there; git then clones into that empty
    folder. Cleaning up a failure deleted the destination before, so a
    folder another process made there after the dialog's check (git then
    refuses it as not empty) lost its files. Now a destination that
    appeared is reported and left alone, and a failure only removes the
    folder this call made, checked by its identity, not just its path.
    Once git has written its `.git` there (its config names `remote` as
    origin, which git writes before it fetches, so another process's `git
    init` is not taken for it), all of it goes: git leaves a
    partial clone behind when the checkout fails ("Clone succeeded, but
    checkout failed": a path too long, a required filter) or when the
    timeout kills it, and a folder left there would block every retry with
    the same name. Without a `.git`, git wrote nothing (it refuses a folder
    something else wrote into first, and cleans up its own early failures),
    so the folder goes only while empty and anything in it stays. Git clones
    straight to the real path, so config keyed to it (`includeIf
    "gitdir:..."`: a URL rewrite, a credential helper, an LFS filter) and
    the clone's hooks work as they always did. A staging folder renamed
    into place broke all of those.
    """
    destination = os.path.abspath(destination)
    try:
        os.mkdir(destination)
    except FileExistsError:
        return (f"{destination} appeared before the clone started, so the "
                f"repository was not cloned there.")
    except OSError as exc:
        return f"Could not create {destination}: {exc}"
    made = _folder_id(destination)
    error = ""
    try:
        result = subprocess.run(
            ["git", "clone", "--single-branch", remote, destination],
            capture_output=True, text=True, timeout=900,
            # git writes UTF-8: the locale code page can fail to decode a
            # non-ASCII path, and that error would end the clone thread
            # with its progress dialog still open
            encoding="utf-8", errors="replace",
            creationflags=0x08000000)
        if result.returncode:
            error = (result.stderr or result.stdout or
                     "Git could not clone the repository.").strip()
    except (OSError, subprocess.SubprocessError) as exc:
        error = str(exc)
    if error and os.path.lexists(destination):
        if made is None or _folder_id(destination) != made:
            error += (f"\nThe folder at {destination} is not the one made "
                      f"for the clone, so it was left alone.")
        elif _is_clone_of(destination, remote):
            _remove_own_tree(destination)
            if os.path.lexists(destination):
                error += (f"\nThe partial clone at {destination} could not "
                          f"be removed completely. Delete it before you try "
                          f"again.")
        else:
            try:
                os.rmdir(destination)       # only while empty
            except OSError:
                error += (f"\nFiles that git did not write were found in "
                          f"{destination}, so the folder was left as it is.")
    return error


def _is_clone_of(destination: str, remote: str) -> bool:
    """Whether `destination` holds git's (partial) clone of `remote`: its
    `.git/config` names that remote, under any name (clone.defaultRemoteName
    can make it other than origin). A local path is stored absolute, so
    paths compare normalized."""
    config = os.path.join(destination, ".git", "config")
    if not os.path.isfile(config):
        return False
    try:
        result = subprocess.run(
            ["git", "config", "--file", config, "--get-regexp",
             r"^remote\..*\.url$"],
            capture_output=True, text=True, timeout=30,
            encoding="utf-8", errors="replace",     # see clone_default_branch
            creationflags=0x08000000)
    except (OSError, subprocess.SubprocessError):
        return False
    if result.returncode:
        return False

    def norm(p):
        return os.path.normcase(os.path.abspath(p))
    for line in result.stdout.splitlines():
        url = line.partition(" ")[2].strip()
        if url and (url == remote or norm(url) == norm(remote)):
            return True
    return False


def _remove_own_tree(path: str) -> None:
    """Delete a folder this code made, read-only files too: git writes its
    pack files read-only, and plain rmtree stops at them on Windows."""
    def retry(func, target, _exc):
        try:
            os.chmod(target, 0o700)
            func(target)
        except OSError:
            pass
    try:
        shutil.rmtree(path, onexc=retry)
    except TypeError:                   # Python before 3.12
        shutil.rmtree(path, onerror=retry)
