# Run tests on another PC

Status: built, the trial on the user's desktop is still to do

Written 2027-01-02 against `main` at 54347b7 (v0.93.0). Names are functions
and files, not line numbers, because those move.

## What the user wants

The user works on a laptop and owns a powerful Windows desktop. They want
any kind of test to run on the desktop, instead of on the laptop or on
GitHub. It must be a built-in feature that works for any project, not a
setup for this repository.

In the user's words: "i own a powerful desktop and i want the tests to be
ran there instead of locally on my laptop or online on github".

Already decided by the user:

- The desktop runs Windows.
- Tests run on this PC by default, in every workspace. Nothing about this
  repository's own shipping flow goes into the app.

Everything else below is a proposal by the agent that wrote this spec.
"Questions for the user" lists the ones worth asking before building.

## Words used here

- **This PC**: where AI Hive and the agents run (the laptop).
- **Test PC**: the other Windows PC (the desktop).
- **Finish check**: the test command a lane's finished work must pass.
- **Full tests**: an optional second command, for a slower, complete run.

## What the user sees

### Setting up the test PC, once

Options gets a **Test PC** row that opens a dialog:

1. Name or address, Windows user name, port (22).
2. **Copy setup script**: a PowerShell script the user reads and runs once on
   the test PC as administrator. See "The setup script".
3. **Connect**: shows the test PC's key fingerprint the first time and asks
   whether it matches the one the setup script printed. Then it checks Git,
   free disk space and the test folder, and says in plain words what is
   missing.
4. **Tests at once**: 1 to 4, default 2.
5. **Forget**: removes the connection and its key from this PC. It says that
   the test PC keeps its files and its copy of the key, and where they are.

One test PC in this version.

### Choosing where a workspace tests

The workspace header's **GitHub tests** switch becomes a **Tests** button
with a menu:

- **This PC** (default)
- **GitHub**: as today, with the same question before it turns on
- **<test PC name>**: greyed out with the reason until one is set up

The first time a workspace picks the test PC, a dialog asks for:

- **Finish check** (required), e.g. `npm test`
- **Full tests** (optional)
- **Prepare** (optional): installs what the tests need, e.g. `npm ci`
- **Time limit** for one run, default 60 minutes
- **If the test PC can't be reached**: *Stop and tell me* (default) or *Test
  on this PC instead*

The dialog says what will happen: committed but unfinished work is copied to
the test PC, and these commands run there as that Windows user. It saves only
on the user's OK.

The existing Options switch "GitHub tests in every workspace" stays. It moves
every workspace from This PC to GitHub and leaves those on the test PC alone.

### While it runs

`aihive-review` prints the same kind of lines as for GitHub: testing started,
waiting for a free place, preparing, running, then passed or failed with the
lines that say why, and where the full log is on the test PC.

## Behavior

1. A lane agent runs `aihive-review --base <ref>` as today. The reviewers and
   the finish check run at the same time.
2. The tested commit is exactly the reviewed one (`state["head"]`).
   Uncommitted files never go along.
3. **Passed**: as with GitHub, the receipt records it.
4. **Failed**: the review returns 1, the work is not ready for "Task done",
   and the lane chip says why.
5. **Could not run** (off, asleep, not reachable, prepare failed, time limit,
   connection lost): this is never a failed test. Then the workspace's choice
   decides:
   - *Test on this PC instead*: as GitHub's "could not run" today. The agent
     runs the tests that cover its change here and tells the user.
   - *Stop and tell me*: the review returns 1. The agent leaves the flag off
     and tells the user. Nothing heavy starts on this PC.
6. A commit that already passed the same command on the test PC is not
   tested again.
7. Stopping the review (Ctrl+C, a closed card, a reviewer that failed) ends
   the run on the test PC too, with every process it started.
8. If this PC sleeps or loses the network, the run ends and counts as "could
   not run".

The integrator's review runs no tests, as today. It uses the command below.

### `aihive-test`: tests on request

A second agent command, for laned agents and the integrator, only in
workspaces that use the test PC:

- `aihive-test finish` runs the finish check on the current commit.
- `aihive-test full` runs the full tests on the current commit.

It takes nothing else. An agent can't pass a command, a path or a machine.
Exit codes: 0 passed, 1 failed, 3 could not run. It refuses when tracked
files have uncommitted changes, because the result would be for other code.

This is what lets a project's integrator run its full suite on the desktop.

## How it works

### Overview

```
this PC                                       test PC
aihive-review / aihive-test
  app/remote_tests.py
    1. hello            --ssh-->  helper: Git, disk, which commits it has
    2. git bundle       --ssh-->  helper: stores the commit
    3. run              --ssh-->  helper: takes a slot, prepares, tests
       events           <-------  queued, preparing, running, ended
```

AI Hive isn't installed on the test PC, and neither is Python. It needs
only Git for Windows, the OpenSSH server that comes with Windows, and
whatever the project's tests need.

### Why SSH and not a GitHub runner

A GitHub self-hosted runner needs GitHub and a workflow in every project, and
GitHub advises against one for public repositories, where a stranger's pull
request could run code on the PC. This repository is public. SSH stays
between the two PCs and works for any Git project, with or without GitHub.

### This PC: `app/remote_tests.py`

New, Qt-free, stdlib only, no import from `app`, for the same reason as
`app/github_tests.py`: the `aihive-review` shim runs `reviewers.py` as a
script, which imports it from beside it.

Give it a `Run` with the shape `github_tests.Run` has (`start`, `stop`,
`state`, `text`, `url`, and `PASSED`, `FAILED`, `NOT_RUN`), so
`reviewers.main` treats both the same. Rename `_test_on_github` and
`_print_tests` to fit both. Every message that names GitHub must name the
place that was really used.

Rules for the connection:

- Use `%SystemRoot%\System32\OpenSSH\ssh.exe` by full path. Never take `ssh`
  from PATH: Git's own copy can come first, and a lane must not be able to
  supply one.
- Build an argv list, never a shell string. Check the host and the user
  against a strict pattern. Neither may start with `-`, or ssh reads it as an
  option.
- Options: `BatchMode=yes`, `StrictHostKeyChecking=yes`, `UserKnownHostsFile`
  and `IdentityFile` pointing at AI Hive's own files, `IdentitiesOnly=yes`,
  `ForwardAgent=no`, `ConnectTimeout=10`, `ServerAliveInterval=15`,
  `ServerAliveCountMax=4`, and `-F` with an empty config file so the user's
  own SSH config can't change any of it.
- No window may flash up (`CREATE_NO_WINDOW`).

Sending the commit, tried out on this PC with Git for Windows:

- `git bundle create <temp file> HEAD ^<commit the test PC has>` leaves the
  lane untouched. That matters: every lane Git mutation must go through
  `MainWindow.lane_ops`, and this command doesn't.
- A bundle needs a ref name. `git bundle create f <sha>` refuses, so use
  `HEAD`, then read `git bundle list-heads` and stop if it isn't the reviewed
  commit.
- A bundle with nothing new also refuses ("Refusing to create empty bundle").
  Skip the upload when the test PC already has the commit.
- Only exclude commits this PC has too, or Git can't build the bundle.
- Don't use `git push` over SSH. Git's quoting of the path is known to break
  with cmd.exe as the test PC's shell, and a push would need settings there.
- Git LFS files and submodules are not inside a bundle. In this version, a
  project that uses either "could not run", and the message says which.

### Test PC: the helper

`app/remote_test_helper.ps1`, for Windows PowerShell 5.1, which every Windows
10 and 11 has. AI Hive sends it over the connection and keeps it there under
its own hash, so an update never leaves an old one in use.

Start it with a short `powershell.exe -NoProfile -NonInteractive
-EncodedCommand <base64>`. That text has no quotes or spaces to break, so it
works whether the PC's SSH shell is cmd.exe, PowerShell or Git Bash. Keep it
short (cmd.exe allows 8191 characters), and send everything long, the helper,
the bundle and the request, through stdin.

Everything lives in one folder, default `%LOCALAPPDATA%\AIHiveTests`:

```
.aihive-tests            marker: the helper works only in a folder with it
helper\<hash>.ps1
locks\1.lock, 2.lock    one per slot, shared by all projects
projects\<key>\repo.git  bare repository the bundles are fetched into
projects\<key>\slot-1    a worktree, kept between runs
projects\<key>\slot-2
projects\<key>\results   what passed: commit + hash of the commands
projects\<key>\logs      newest 20
```

`<key>` is a hash of the repository's path on this PC and this PC's ID. Keep
folder names short: Windows' path limit bites in `node_modules`.

A run:

1. Take a free slot by opening its lock file with no sharing. Windows frees
   the lock when the process dies, so a crash never blocks a slot. The locks
   are for the whole test PC, so *Tests at once* holds across projects. A run
   holding lock 2 uses its project's `slot-2`, made when first needed.
2. With none free, send `queued` every 10 seconds. Give up after 60 minutes.
3. Check out the commit: `git reset --hard <sha>`, then `git clean -fd`.
   Never add `-x`: ignored files such as `node_modules`, `.venv` and a `.env`
   the user put there must stay.
4. Run Prepare when the slot is new, the last Prepare failed, its command
   changed, or a dependency file changed: `requirements*.txt`,
   `pyproject.toml`, `uv.lock`, `poetry.lock`, `package.json`,
   `package-lock.json`, `pnpm-lock.yaml`, `yarn.lock`, `Cargo.lock`, `go.sum`.
   A failed Prepare is "could not run", with its output.
5. Run the command in the slot through `cmd.exe /d /s /c`, with output going
   to a log file. Exit code 0 is passed, anything else is failed.
6. At the time limit, end the whole process tree. That is "could not run".
7. Keep the PC awake during the run (`SetThreadExecutionState`, as
   `app/keep_awake.py` does here). An SSH session alone doesn't stop Windows
   from going to sleep.

The helper talks back in lines of `<nonce> {json}`. The nonce is new for each
run, and test output only travels inside JSON strings. So nothing a test
prints can pass for a result. No `ended` event means "could not run",
whatever ssh's exit code says.

For the log, reuse `github_tests.excerpt`'s rules, so agents get the lines
that name a failure and the end. Move it somewhere both can import it from.

The first Connect creates the folder and its marker. A folder that exists with
other files in it and no marker is refused.

The helper never deletes a slot or a project. Windows junctions make that
dangerous (see the lanes rule in `CLAUDE.md`: deleting through a junction
emptied a real `.venv`). The dialog shows the folder and its size, and the
user deletes it.

### The setup script

Generated by the dialog with the public key filled in. It must be readable
and safe to run twice. It:

1. Installs the Windows OpenSSH Server feature and sets it to start with
   Windows.
2. Allows it through the firewall on **private** networks only.
3. Creates a normal, non-administrator Windows user for the tests. The user
   can choose an existing one instead.
4. Adds AI Hive's public key for that user. A new Windows user has no
   profile folder until it first signs in, so the script must create the
   profile first or keep the key somewhere else (`AuthorizedKeysFile` in a
   `Match User` block). Settle this in build step 1.
5. Turns off password sign-in over SSH, but only after asking, since the user
   may already use SSH on that PC.
6. Checks for Git, and prints the PC's key fingerprint.

Why a separate normal user: tests run whatever code the agents wrote, so this
limits what they can reach. Windows also reads an administrator's SSH keys
from a different file (`administrators_authorized_keys`), a common reason
for a key that is refused.

The key pair is made by AI Hive (`ssh-keygen`, ed25519) in its own folder
beside the session file, and used for nothing else. The private key never
goes into the session file, a log, a prompt or an agent's reviewers file. The
reviewers file holds only its path.

### Settings and saving

- `ui["test_pc"]`: id, name, host, user, port, slots. No secrets.
- `Workspace.tests_on`: `""` (this PC), `"github"` or `"pc"`.
- `Workspace.test_commands`: finish, full, prepare, limit, when unreachable.

`Workspace.github_tests` exists today. When `tests_on` is missing, read the
old value, and keep writing `github_tests` too, so an older AI Hive that
opens the file still gets it right. These are added keys read with a check.
If the shape of an existing one changes, bump `SESSION_VERSION` and migrate
(`CLAUDE.md`). An unreadable value means This PC, with an audit line.

The agent's reviewers file (`reviewers.write_file`, `read_file`) gets a
`tests` entry with the place, the connection, the commands and what to do
when unreachable. It is rewritten on every change, so a running agent's next
review uses it without a restart. Keep the existing `github_tests` key: it
also tells an agent that the switch was turned off.

### Receipts and the lane chip

`reviewers.write_receipt` already stores how the tests went. Add where they
ran, and a new value for "could not run, and the user said stop".

In `lanes._done_issues` and `DONE_ISSUES`:

- `tests`: its text says "on GitHub" today. Name the real place.
- New `tests_not_run`: the test PC couldn't run the tests. Like every other
  issue it shows `✓?` and holds Auto-ship. So with *Stop and tell me*, a
  desktop that is off also stops Auto-ship. The dialog must say that.

### What agents are told

`coordination._tests_text` gets the place instead of a yes or no. For the test
PC: the review runs the finish check there, so run only single tests here.
`aihive-test` is named only where it works. The text must stay free of
`CMD_UNSAFE` characters, since a Codex lane gets it on a command line. So it
says "the user's test PC" and leaves out the name the user typed.

Pre-approve exactly `aihive-test finish` and `aihive-test full` in
`session_hook`, beside `LANE_REVIEW_COMMANDS`. Write its shim with
`reviewers.write_shims`, where the other commands are written.

## Safety rules

1. Off by default. Only the user's clicks set up a test PC, pick it for a
   workspace or change a command. No bridge op and no agent command may.
2. The commands come only from the user's dialog, never from a file in the
   repository or from an agent.
3. What could not run is never a failed test, and never a passed one.
4. Never fall back to this PC or GitHub unless the user chose that.
5. Never accept a new or changed host key by itself. A changed one stops the
   run and tells the user.
6. AI Hive never copies a login, a `.env` file or any other ignored file to
   the test PC. A project that needs one gets it from the user, by hand, in
   each slot.
7. The helper writes only inside its marked folder.
8. Never tell the user to open SSH to the internet. Away from home, they need
   a private VPN.

One limit to be honest about in the setup dialog: agents run as the user on
this PC, so they could use AI Hive's key themselves. The normal Windows user
on the test PC is what limits the harm.

## Build order

Each step is its own commit, and leaves the app working.

1. **Try it by hand first.** No app code. Needs the user's desktop, so ask
   for it. Write the answers under "Comments":
   - How long do this project's tests take on the desktop, on the laptop and
     on GitHub? If the desktop isn't clearly faster, ask the user whether to
     go on.
   - Do they pass over SSH at all? SSH runs without a visible desktop, so
     tests that open real windows may fail. This suite is headless and uses
     ConPTY, which is worth checking.
   - Does cutting the connection end every process the tests started? The
     OpenSSH project says so. If it doesn't here, give the helper a Job Object
     with kill-on-close.
   - Does keeping the PC awake work from an SSH session?
   - Do cmd.exe and PowerShell as the SSH shell both work?
   - Does key sign-in work for a new Windows user that never signed in?
2. **The helper**, tested here without SSH.
3. **`app/remote_tests.py`**: connection, bundle, events, result.
4. **The review**: `reviewers.py`, receipts, `lanes._done_issues`, prompts.
5. **Settings and windows**: the Test PC dialog, the setup script, the Tests
   menu, the commands dialog, saving and restoring.
6. **`aihive-test`**: command, shim, pre-approval, prompts.
7. **Docs**: README, and one `CLAUDE.md` rule holding the safety rules above.

Steps 2 to 4 are useful only with step 5, so ship 1 to 5 together. Step 6 can
follow in its own release.

## Tests

In a new `tests/smoke/remote_tests.py`, added to `MODULES`. No test may open a
real SSH connection or need a second PC. Replace only the step that starts
ssh with one that starts the real helper on this PC, in a sandbox folder, so
the helper, the bundle and the events are all really tested.

At least:

- A lane that passes, and one that fails with the lines that say why.
- The commit tested is the reviewed one, and an uncommitted change stays home.
- The second run sends only what is new, and one that passed isn't run again.
- Not reachable, prepare failed, time limit, connection cut halfway and a
  missing `ended` event: each "could not run", for both choices of what to do
  then.
- A test that prints a fake `ended` line changes nothing.
- Two runs at once get different slots, a third waits, and a killed one frees
  its slot.
- Ignored files survive a run, and Prepare runs again only when it should.
- Stopping the review ends the test's grandchildren.
- A changed host key stops the run.
- A host or user starting with `-` is refused.
- LFS and submodule projects get their message.
- `aihive-test` refuses other arguments and uncommitted changes.
- Settings survive a restart, an old session with `github_tests` on stays on
  GitHub, and a broken value falls back to This PC.
- No private key in the session file, the reviewers file or the log.
- The GitHub tests in `tests/smoke/github_tests.py` still pass.

Then one real run against the user's desktop before it ships: pass, fail,
desktop asleep, and the cable pulled halfway.

## Done when

- A new workspace still tests on this PC, and nothing changes for anyone who
  doesn't set up a test PC.
- On the user's two PCs, a lane's finished work is tested on the desktop and
  the result shows on the lane chip, with no test load on the laptop.
- With the desktop off, the user is told and nothing heavy starts here.
- It works for a project that isn't on GitHub.

## Not in this version

- A test PC with macOS or Linux, or more than one.
- Waking the test PC up.
- Tests that need a visible desktop, such as a browser window on screen.
- Running agents or reviewers on the test PC.
- Git LFS and submodules.
- Changing this repository's own checklist (`docs/agents/integration.md`).
  Once this works, the user may want `aihive-test full` there. Ask first.

## Questions for the user

Ask these before step 2. The default applies if they have no opinion.

1. Desktop off: stop and tell you, or test on the laptop? Default: stop.
2. Is a separate Windows user on the desktop all right? Default: yes. Tests
   that need a signed-in tool, such as the real Claude test, need you to sign
   in once as that user.
3. Only at home, or also when away? Default: home. Away needs a private VPN on
   both PCs. The app stays the same.

## Comments

2027-01-02, the agent that built steps 2 to 7:

The user's answers: build first, trial on the desktop later. Desktop off:
stop and tell me. Tests run as the user's own Windows user there. Also used
away from home, so the script offers a firewall rule for Tailscale's
addresses. Later the same day: the whole feature is a switch that is off by
default, turning it on goes through the setup, and the setup stays saved
(Options, Test PC).

Built differently from above:

- One SSH connection per run instead of three, and the helper runs from
  memory instead of from `helper\<hash>.ps1`.
- The helper doesn't rely on sshd to end a cut run: it watches stdin for a
  heartbeat (90 s) and its end, and each command runs in a Job Object.
- A new Windows user gets a profile from the setup script (`CreateProfile`).

Step 1 is still open. Before this ships, on the user's desktop:

- The setup script itself. It was only parsed here, never run.
- How long this project's tests take there, here and on GitHub, and whether
  they pass over SSH at all.
- Pass, fail, desktop asleep, the cable pulled halfway.
- Whether the PC stays awake during a run, and cmd.exe and PowerShell as the
  SSH shell. Here the helper was started through cmd.exe only.
