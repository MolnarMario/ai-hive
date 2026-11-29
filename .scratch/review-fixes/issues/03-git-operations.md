# Git operations that can lose local files

Status: ready-for-agent

Findings: #2 (P1), #13 (P2/P3), #8 (P2) and #1 (P2). Spec: `../spec.md`.

This ticket owns `app/workspace_sync.py`, the parts of `app/lanes.py`
listed below, and `clone_default_branch` with its dialog caller in
`app/widgets/main_window.py`. The self-update part of #2
(`app/self_update.py:352`) belongs to ticket 01, so don't touch
`self_update.py`. In `app/lanes.py`, ticket 02 owns `_is_worktree`,
`repair_lane` and the identity check. You own `directory_links`,
`_discard_fresh_lane`, the junction guard in `remove_lane` and
`refresh_lane`.

## A. #2: sync silently overwrites gitignored local files (P1)

### What happens now

- Git's default for both `merge` and `checkout` is to silently overwrite
  ignored files that the incoming tree tracks. Reproduced on the installed
  Git 2.51.2: a `.vscode/settings.json` ignored through `info/exclude`,
  then an upstream commit that force-adds that path.
  `git merge --ff-only --quiet origin/main` exited 0 and replaced the local
  file. With `--no-overwrite-ignore`, git aborted with "The following
  untracked working tree files would be overwritten by merge" and left the
  file alone.
- A common real case is a global gitignore holding `.vscode/` or `.idea/`
  in a repo that later starts tracking an editor settings file.
- The call sites:
  - `sync_folder`: `git merge --ff-only --quiet <target>`
    (`app/workspace_sync.py:376`);
  - `link_upstream`, the first checkout of a folder with no commits:
    `git checkout --quiet --track <remote>/<target>` (`:484-485`);
  - `lanes.refresh_lane`: `git merge --ff-only --quiet <base_ref>`
    (`app/lanes.py:1699`).
- `refresh_lane` also ignores `st.local` (`lanes.py:1691`), which lists
  changed or deleted `.worktreeinclude` files. Compare `remove_lane`, which
  refuses on `st.dirty or st.local` (`lanes.py:768`). `.worktreeinclude`
  local config is exactly the kind of ignored file the merge would
  overwrite.

### Fix (agreed)

- Add `--no-overwrite-ignore` to all three calls. `git checkout` supports
  the same flag.
- The existing handlers already match "would be overwritten"
  (`workspace_sync.py:380` and `:487`). Reword their messages so they also
  cover ignored files, which today read as "local changes" or "same
  names". Something like: "GitHub has N commits that would replace files
  here that git ignores (for example .vscode/settings.json). Move them
  aside, then sync again." Name the first file or two from git's output.
- In `refresh_lane`, refuse when `st.local` is non-empty. Use a LaneError
  code its two callers handle (`main_window.py:6410` "refresh" and `:7131`
  "auto-refresh"). Check what each does with a refusal, so auto-refresh
  doesn't nag on every poll.

## B. #13: sync can move a branch the user switched to mid-sync (P2/P3)

### What happens now

- `sync_folder` reads the branch (`workspace_sync.py:303`), its remote
  (`:310`) and `@{upstream}` (`:313`). Then it fetches, which can take
  seconds (`:321-325`), reads `HEAD^{commit}` and `@{upstream}^{commit}`
  (`:328`), and later merges `target` into whatever is checked out at that
  moment (`:375-377`).
- If an agent or the user switches branches during the fetch, the
  fast-forward can move the other branch while the result still names the
  original one. A switch between the early reads and `:328` mixes data
  from two branches.
- `--ff-only` never loses commits. The harm is that a branch moves
  unexpectedly, which changes what a later push or deploy sees.

### Fix (agreed)

- Resolve the upstream from the named branch, not from `HEAD`:
  `<branch>@{upstream}` and `<branch>^{commit}`.
- Inside `merge_lock`, right before the merge, re-read
  `symbolic-ref --short HEAD` and `rev-parse HEAD`. If the branch or the
  commit changed, return SKIPPED with a sentence like "The folder switched
  to '<new>' while syncing. Sync again."
- After the merge, verify `symbolic-ref --short HEAD` is still `branch`
  and `HEAD` is `target`. If not, report exactly which branch moved and
  where it is now, instead of "Pulled N commits into '<branch>'". Never
  undo it automatically.
- Do the same revalidation for `link_upstream`'s checkout if it applies.

What this does and doesn't close (GPT-6-Luna's review of this ticket):

- `merge_lock` only serializes AI Hive's own git calls. A user's or
  agent's `git checkout` doesn't take it.
- The recheck shrinks the window from the seconds-long fetch to the
  milliseconds between the recheck and git taking `index.lock`. Once the
  merge holds `index.lock`, a concurrent checkout can't interleave.
- The check after the merge makes the remaining case visible: it can no
  longer be reported as a pull into the original branch.
- Fully closing the race would need plumbing: `update-ref
  refs/heads/<branch> <target> <head>` compare-and-swap plus `read-tree -m
  -u`. That can leave a branch moved with its working tree not updated,
  which is worse than the bug for a P2/P3 that loses no commits. Don't go
  that way unless you find a git command that fast-forwards only a named
  branch and its worktree in one step.

## C. #8: lane removal proceeds when the junction scan is incomplete (P2)

### What happens now

- `directory_links(root)` (`app/lanes.py:402-423`) walks the lane looking
  for junctions and directory symlinks, because `git worktree remove`
  follows them and deletes their targets (CLAUDE.md, "Agent lanes",
  measured).
- The walk swallows `OSError` from `os.scandir` (`:409-410`) and from each
  entry (`:421-422`), and returns what it found. An unreadable subtree
  therefore reads as "no links".
- Both callers take an empty list as clearance to run git:
  `_discard_fresh_lane` (`:528`) and `remove_lane` (`:785-789`).
- On Python 3.13 the scan uses `DirEntry.is_junction()`. The fallback
  `is_junction()` (`:338-347`) also maps an `lstat` error to False. That
  fallback isn't used on this venv, but it's part of the same contract.

### Fix (agreed)

- Fail closed. Make the scan say whether it was complete. Either return
  `(links, complete)`, or raise `LaneError("links", f"could not inspect
  {path}: {exc}")` on the first error. Count any error from `scandir`,
  `is_junction`, `is_symlink` or `is_dir` as incomplete.
- Both callers keep the lane on an incomplete scan, and the error names
  the path that couldn't be inspected.
- The early stop at `limit` is fine (any link found means refuse).
- Never pass `--force` to `worktree remove` and never `-D` to `branch`
  (CLAUDE.md). Nothing here should need them.

## D. #1: a failed clone can delete a folder another process created (P2)

### What happens now

- The New Workspace dialog checks that the destination doesn't exist
  (`app/widgets/main_window.py:8671-8676`), then clones on a worker thread
  (`:8692-8702`).
- `clone_default_branch` (`:2931-2953`) runs
  `shutil.rmtree(destination, ignore_errors=True)` on ANY clone error
  whenever the destination is a directory (`:2951-2952`).
- If another process creates or fills that folder after the check, git
  refuses the non-empty destination and the cleanup deletes files it never
  created.
- The window is small, so it ranks P2. The result would be deleting
  someone else's files.

### Fix (agreed)

- Clone into a staging folder this operation owns: a sibling of the
  destination in the same parent, e.g.
  `<parent>\.<name>.aihive-clone-<random>`, created by this code. Then
  publish it with `os.rename(staging, destination)`, which on Windows fails
  if the destination exists.
- Recursive cleanup only ever touches the staging folder.
- If the rename fails because the destination appeared meanwhile, remove
  the staging folder and report that the destination appeared during the
  clone.
- A rename can also fail for a moment because an antivirus or indexer
  holds a handle in the fresh folder. Retry briefly before reporting.
- Keep the "topmost folder made here" cleanup (`made` and
  `_remove_empty_folders`, `:8677-8697`) working as it does now.

## Tests

- `tests/smoke/updates.py` (`test_workspace_sync`,
  `test_workspace_sync_connect`), using scratch repos:
  - an upstream commit that starts tracking a locally ignored file: sync
    returns SKIPPED with the new message and the local file is unchanged.
    Cover both the merge path and the first-checkout path;
  - a branch switch between the reads and the merge, with both branches
    at the same commit: SKIPPED, and neither branch moved.
- `tests/smoke/lanes.py`:
  - `refresh_lane` refuses with a `.worktreeinclude` file changed;
  - `directory_links` meets an `OSError` on a nested folder (monkeypatch
    `os.scandir` for that path): `remove_lane` and `_discard_fresh_lane`
    keep the lane, and `git worktree remove` never runs;
  - the lane folder and any junction target are intact.
- `tests/smoke/sidebar.py` (`test_workspace_clone_default_branch`,
  `test_new_workspace_clone_creates_missing_folder`):
  - a failing clone leaves no staging folder and never touches a
    destination created during the clone;
  - a successful clone ends at the destination with no staging folder
    left.
- Never run git on a real project folder. Use temp repos only.

## Done when

- No app-driven fast-forward or checkout can overwrite an ignored local
  file, and the user is told which file blocked the sync.
- Lane refresh won't move a lane whose `.worktreeinclude` files changed.
- Sync never moves a branch other than the one it read.
- Lane retirement and fresh-lane cleanup never call git after an
  incomplete link scan.
- A failed clone only ever deletes its own staging folder.
