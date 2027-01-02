<p align="center">
  <img src="app/assets/icons/app_logo.png" alt="AI Hive logo" width="96">
</p>

<h1 align="center">AI Hive</h1>

<p align="center">
  <b>Every coding agent in one window.</b><br>
  A Windows desktop app that runs Claude Code, Codex, Gemini, Grok, Muse and
  plain shells side by side, tells you which agent needs you, keeps them from
  overwriting each other's work, and brings every conversation back after a
  restart.
</p>

<p align="center">
  <a href="https://thebarbellengineer.com/projects/ai-hive/">Project page</a> ·
  <a href="#install">Install</a> ·
  <a href="#install-it-with-an-agent">Install with an agent</a> ·
  <a href="CHANGELOG.md">Changelog</a> ·
  <a href="LICENSE">MIT license</a>
</p>

## What's new

The highlights of the last few releases (0.68 to 0.73). Every change is in
the [changelog](CHANGELOG.md), and AI Hive shows it when it updates.

- **More than one account per AI.** Add a second Claude, Codex, Grok or
  Muse login in Options > Accounts and Integrations, pick it in New Agent,
  or move running agents onto it. Nothing gets logged out, and each agent
  keeps its own conversation.
- **Token usage.** Accounts and Integrations > Token usage reads Claude
  Code's and Codex's own transcripts for the last 7, 30 or 90 days: a
  daily chart of cost or tokens, the tokens processed, cached and written,
  and a breakdown by model, effort or day, with what it would cost at API
  list prices.
- **Switch accounts when one runs out.** When a Claude or Codex agent hits
  its usage limit and another login of the same AI still has room, AI Hive
  offers to move it there, with the same model or the strongest one that login
  offers. It can move back by itself once its own limit resets.
- **Auto-ship.** Hand out tasks and walk away: once every lane (or the
  lanes you picked) is done and stays done for 20 seconds, the integrator
  merges them into one reviewed, tested pull request. In every-lane mode,
  an idle lane with nothing in it doesn't hold it up. Off until you turn
  it on.
- **Ship in stages.** When lanes build on each other, approve the order
  once: lane 3 first, then 4, 5 and 6 together, then 7 and 8. Each group
  ships as one pull request after the group before it is merged, and the
  last one switches Auto-ship off. AI Hive can read the order from your
  scheduled messages.
- **Sleep or shut down after the merge.** In the Auto-ship dialog, pick what
  the PC does once everything is merged and no agent is working: sleep,
  hibernate, log off or shut down. What your PC can't do is greyed out. A
  scheduled message or a usage limit's reset due in the next 12 hours keeps
  the PC on until then. A 60 second countdown with a Cancel button comes
  first. It happens once, and closing AI Hive forgets it.
- **You pick the reviewers.** Codex or Claude, with the model and effort
  you choose from each one's list, one or several, per workspace or per
  agent. Reviews are pragmatic: reviewers report only what affects real
  users, the agent fixes only that and notes what it ignored, and later
  rounds look at the fixes instead of starting over.
  With Resume on limit reset on, a review stopped by a usage limit
  runs again by itself once the limit resets.
- **Checked Task done.** AI Hive confirms a finished review saw exactly the
  files a lane flags as done. A flag it can't confirm shows `✓?` and holds
  Auto-ship.
- **Shared lanes, and lanes for every agent.** Several agents can work in
  one lane, and Claude, Codex, Gemini, Grok and Muse agents can all have
  their own (Muse with a few limits, see
  [Shipping work with lanes](#shipping-work-with-lanes)).
- **Muse Code by Meta and Grok are first-class agents**, with pinned
  conversations, live card headers and usage pills.
- **Ctrl+Shift+J** jumps to the next agent that needs you, in any
  workspace. Plus remote control to your phone, compact usage pills, and
  a Windows Terminal button in the workspace header.

## Why

Running several coding agents at once usually means five terminal windows,
no idea which one is waiting on you, and two agents editing the same file.
AI Hive puts each project in a **workspace** and each agent in a **card**,
a real Windows console running the actual CLI. Nothing is emulated: what
works in a terminal works in a card. Hidden workspaces keep running, so
switching projects never pauses anything.

## What it does

### See every agent at once

- **Real terminals in a grid.** Each card runs Claude Code, Codex, Gemini,
  Grok, Muse, PowerShell, cmd, a Python script or any command you give it, in a
  real ConPTY console. Interactive TUIs, Ctrl+C, colors and mouse all work.
- **Plain terminals.** New Agent's Terminal and Terminal (Admin) open your own
  PowerShell, profile and all, as a card in the workspace, with none of the
  AI agent rules. The admin one elevates through gsudo or Windows sudo set to
  Inline (or directly when AI Hive itself runs as administrator).
- **A status light per project.** The sidebar badge pulses amber while an
  agent works, stays green when they are idle, turns red on a crash and grey
  when nothing runs. The taskbar icon counts how many agents are working.
- **"?" when an agent needs you.** A permission prompt or a question lights
  a "?" on the card, the sidebar row and the taskbar, and plays a chime.
  Ctrl+Shift+J jumps straight to the next agent showing one.
  An optional second chime rings when a reply finishes. Both sounds can be
  your own WAV or MP3.
- **A card header that tells the truth.** Conversation title, model,
  effort, permission mode and context-window fill, read live from the
  conversation, so `/model`, `/effort` and Shift+Tab changes show up within
  seconds. On Claude cards a small box beside the context percentage shows
  whether the conversation is still cached. An X in it means your next
  message re-reads all of it and uses more of your limit (Options > Cache
  status).
- **Event log** (Ctrl+Shift+L). One timeline across every workspace:
  prompts, questions and how long they waited, finished replies, limit
  cut-offs, crashes. Filter it to **Needs you** to see only what's blocked.

### Close it, and nothing is lost

- **Each card is pinned to its own conversation** and resumes it with
  `--resume <id>` at launch, following `/clear`, `/resume` and compaction.
  Two agents in one folder never swap or overwrite each other's chats.
  Grok cards are pinned the same way (grok `--session-id` and
  `--resume <id>`), and their headers show Grok's title, model, effort,
  auto-approve state and context use. Muse cards pin the session their
  own Muse process holds open, so several started at once in one folder
  each keep their own, and reopen it with `muse resume <id>`; their
  headers show its first prompt and model.
- **Everything that was running comes back.** Agents that were stopped come
  back showing their last screen, and start again on the first keypress.
- **Saves are atomic, with a backup**, and the session file is never
  deleted. Claude transcripts are snapshotted on every start and close.
  Only one copy of AI Hive can run at a time.

### Run agents in parallel without collisions

- **A shared board.** Agents in a workspace read `.aihive/board.md` before
  they start work and post one-line notes to it through a single
  `log_activity` tool, so they see what the others are doing. There is no
  hidden orchestrator: every agent is a terminal you drive.
- **Agent lanes** (off by default). Give an agent its own git worktree and
  branch, so it can't reset, restage or commit anyone else's work. A chip on
  each card shows commits ahead and uncommitted files, turns amber when two
  lanes touch the same file and red when they would conflict. Its
  **View changes** shows what the lane changed the way a GitHub pull request
  does: a file tree, line numbers, syntax colours, the changed words marked,
  unified or side by side, with search and a Viewed tick per file.
  Several agents can share one lane when they work on the same thing.
- **Ship finished lanes.** A laned agent marks finished work with a
  `Task done` commit after its own code review. You pick the reviewers
  (Codex or Claude, with the model and effort you pick, one or several) per workspace for
  the implementers and the integrator, and per agent from its card; the
  default is GPT-6.2-Sol at high effort. A change applies at the next
  review, with no restart. When you decide there is
  enough to ship, one click asks the integrator agent to merge the finished
  lanes into one branch, get a review, fix what matters, run the tests and
  merge a single pull request. Nothing ships until you click, or until
  you turn on **Auto-ship** on the integrator's chip: hand out tasks, walk
  away, and the integrator ships once every lane is done, or once just
  the lanes you picked are, after a 20-second wait and a second look. Its
  third way, **Ship in stages**, ships groups of lanes in an order you
  approve once. **Build from scheduled messages** proposes the groups from
  the merges your messages wait for. Before a ship, an integrator whose
  conversation is large and no longer cached starts a new one, which is
  cheaper. The old one can still be resumed. A stage never ships without all of its
  lanes, and lanes in no stage neither ship nor hold it up. An edited
  message, a closed lane, another integrator or another target branch holds
  it and says why. The integrator's chip shows how far it is, such as
  `Stage 2/4 · 2/3 ready`. It can't run beside a Hive Plan.
- **Hive Plans.** Write a job down as a few stages of tasks, and let a team
  of agents work through it while you are away. A new stage begins only where
  work needs something from the one before. Tasks in the same files run side
  by side, and the integrator merges them so that each still does its job. An agent interviews you and
  writes the plan, you read it as a formatted page and confirm it, and AI
  Hive opens a lane agent per task, has each one reviewed and asks the
  integrator to merge a stage before the next one starts. Pick who builds and
  who reviews with dropdowns, for all tasks at once or one by one. **Plans**
  in the workspace header shows where it stands and what needs you.
- **A Planner and its Collaborators.** Make any agent of a workspace its
  Planner, in place and in the same conversation. It interviews you and
  writes the plan. Once you confirm the draft in its chat, other models check
  it by themselves, technically and as a real person would use the result.
  They look again only at what changed, and only what is yours to decide
  comes back to you, with a recommendation. The final plan then waits in
  **Plans**, with no file to look for.
- **Agent/File Map.** A diagram of which agent read or edited which file.

### Keep working while you're away

- **Usage pills** in the top bar for Claude's 5-hour and 7-day windows,
  Gemini, Codex, Grok and Muse, with the reset time. They turn red at 85%.
  Every pill is read at launch, with no agent needed. An AI with no agent
  in any workspace, and no lane reviewer on it, is checked again every
  30 minutes, to catch use
  elsewhere (a terminal, the browser).
  Options > Compact usage pills shrinks each one to its percent, window
  and countdown, for a small screen.
- **More than one account per AI.** Options > Accounts and Integrations
  shows which AI CLIs are installed and signed in, each login as a card
  with its plan and a meter per usage window, in that AI's pill colour,
  with a mark for an even pace and the time to reset. Its Show usage
  left is the same switch as the one in Options. Add a second Claude, Codex, Grok or Muse login (each lives in
  its own folder, so nothing is logged out), pick it in New Agent, or move
  running agents onto it when a limit runs low; each keeps its own
  conversation. Right-click a usage pill to pick which login new agents of
  that AI start on, with each login's usage beside it; the pill then shows
  that login's usage, reviews run on it and the model lists show what its
  plan offers. Models a login's plan leaves out (Codex's per-plan list,
  Fable on Claude Pro, Gemini's `agy models`) stay listed in New Agent and
  Reviewers, greyed out and unselectable. Running agents stay where they are. Gemini's agy keeps one Google login per Windows user.
- **Switch accounts when one runs out.** When a Claude or Codex agent's
  login runs out of usage and another login of that AI still has room, AI
  Hive moves the agent there by itself and asks it to carry on, and the
  card says where it went and why. It keeps the model when that login
  offers it, else picks the strongest one it does, at the same effort. A
  review whose reviewer runs out is retried on another login too. Turn the
  move off in Accounts and Integrations to be asked first instead, and opt
  in to move agents back once their own limit resets.
- **Auto-continue after a limit resets.** Claude, Codex and Gemini agents
  cut off by a spent plan limit continue by themselves when the window
  reopens. They are also continued at the next launch if the PC was off.
  A review stopped by a reviewer's usage limit runs again by itself once
  that limit resets.
- **Scheduled messages.** Type a prompt and press Ctrl+Shift+Enter to send
  it in 20 minutes, or at 03:30. Chain agents while you sleep.
- **Saved prompts.** Keep the messages you type over and over under
  **Prompts** in the top bar. Give one a shortcut and a key press sends it to
  the selected agent, or tick several agents, in any workspace, and send it
  to all of them at once. It never joins a half-typed draft or answers an
  open approval: it waits, and the card says why. Sending to several works
  for Claude and Codex agents. Gemini, Grok and Muse agents take a prompt
  from its shortcut, in the card you have selected.
- **Start an agent when another's work is ready.** In the same window pick
  **When…** and one or more lanes: the message goes out once their work is
  merged, marked done and verified, or just committed. For merged work the
  agent's own lane is brought up to date first. It never types over a draft
  and never sends twice, also after a restart.
- **Remote control.** Remote control in a Claude or Gemini card's `⋯` hands that
  conversation to your phone or browser (the CLI's own `/remote-control`):
  carry on from the Claude app or claude.ai/code while the card keeps
  running here.
- **Keep the PC awake** and its screen on while AI Hive is open, so it doesn't
  sleep or lock when you step away, and **sleep inactive agents**
  to free memory. A sleeping agent stays asleep, also after a restart of AI
  Hive, until you wake it into the same conversation.

### Get around fast

- **Keyboard first.** Ctrl+T new agent, Ctrl+Shift+T another one like the
  last, Ctrl+Tab next agent, Ctrl+Up maximize, F11 shows only the grid.
- **Your own default agent.** Tick **Make this the default for new agents**
  in the New Agent dialog and every new agent opens on that type, model,
  effort and mode instead of Claude on Opus 5.6 at High.
- **A whole team from the New Workspace dialog.** Tick **Lanes** and pick an
  integrator, how many agents of each CLI on which model and effort, and who
  reviews them, one setup for all or one each. **Make this the default for
  new workspaces** opens every later one with the same team.
- **Layouts.** Auto tiling or any grid from 1x1 to 4x3. Drag cards to
  reorder them. Changing layout never restarts an agent.
- **Search conversations** with Ctrl+Shift+F or the magnifier in the top
  bar. It starts in the selected agent's conversation; tick **Whole
  workspace** or **All workspaces** to look in the others too, closed agents
  included. Every result says where it is, the closest ones come first, and
  a click goes to the agent or resumes the closed conversation.
- **Find in a conversation** with Ctrl+F, and a scrollbar with a dot at
  every prompt you sent, so you can jump back to any exchange.
- **Ctrl+click** a path or link in a reply to open it, right-click for
  Open with, Reveal in folder or Copy path.
- **A file explorer and repo menu** per workspace: recent pull requests and
  commits, Connect to repo, and a one-click **Sync with GitHub** for every
  workspace.
- **A terminal of your own.** The button beside the workspace path opens a
  new Windows Terminal in that folder, for anything you want to run
  yourself.
- **Delete a workspace, and its folder if you want.** The project folder
  stays on disk unless you tick the box that moves it to the Recycle Bin. A
  folder that another workspace uses, or whose lanes still hold unfinished
  work, is kept.

### Make it yours

- **Four themes**, switched live: Scriptorium (dark parchment and gold),
  Illuminated Manuscript (light), Adeptus Mechanicus (green phosphor CRT)
  and Obsidian (plain dark).
- **Terminal font and spacing.** Six bundled monospace fonts, including
  OpenDyslexic Mono and Atkinson Hyperlegible Mono, or your own `.ttf`, plus
  letter spacing and optional Bionic reading.
- **AI Hive updates itself** from GitHub in the background and shows what
  changed. It never restarts on its own.

## Requirements

AI Hive is a Python app for Windows. You run it from a clone of this
repository, which is also how it updates itself.

| What | Needed for | Install |
|---|---|---|
| **Windows 11** | Everything. Cards use ConPTY and Windows Job Objects. Windows 10 is untested. | |
| **Python 3.13** (64-bit) | Running AI Hive. Developed and tested on 3.13. | `winget install Python.Python.3.13` |
| **Git for Windows** 2.38 or newer | Cloning, self-update, lanes (lane conflict checks use `git merge-tree --write-tree`). Claude Code on Windows also needs its Git Bash. | `winget install Git.Git` |
| **At least one agent CLI, signed in** | The agents themselves. AI Hive starts the CLI you already use with your own account; it has no account or API key of its own. | see below |

Agent CLIs (install the ones you use; AI Hive marks any it can't find as
"CLI not detected" in the New Agent dialog):

| CLI | Command | Install | Sign in |
|---|---|---|---|
| **Claude Code** (best supported) | `claude` | `irm https://claude.ai/install.ps1 \| iex` in PowerShell | run `claude` once and log in |
| **OpenAI Codex CLI** | `codex` | `npm install -g @openai/codex` (needs Node.js: `winget install OpenJS.NodeJS.LTS`) | run `codex` once and log in |
| **Gemini** via Google's Antigravity CLI | `agy` | `irm https://antigravity.google/cli/install.ps1 \| iex` | run `agy` once and sign in with Google |
| **Grok** via the xAI CLI (Grok Build) | `grok` | `irm https://x.ai/cli/install.ps1 \| iex` | run `grok` once and log in (may need a paid xAI plan) |
| **Muse Code** by Meta | `muse` | Meta's Muse Code installer for Windows (puts `muse.cmd` in `%LOCALAPPDATA%\Programs\muse`) | run `muse` once and log in |

Optional, for the lane workflow:

| What | Needed for | Install |
|---|---|---|
| **GitHub CLI**, logged in | Ship finished lanes (the integrator opens and merges a pull request), GitHub tests | `winget install GitHub.cli`, then `gh auth login` |
| **Codex CLI** | A Codex reviewer, the default for lanes and the integrator (`codex review`) | as above |
| **Claude Code** | A Claude reviewer, if you pick one (`claude -p`) | as above |
| A GitHub remote on the project | Ship finished lanes, Sync with GitHub, the repo menu | |

Claude Code installed with the native installer above updates itself. A
winget or npm install doesn't, and an outdated CLI can't select newer
models. AI Hive's **⬇ Updates** panel can move you to the native install
and back.

## Install

In PowerShell:

```powershell
# 1. Prerequisites (skip what you already have)
winget install Python.Python.3.13
winget install Git.Git
irm https://claude.ai/install.ps1 | iex      # Claude Code; or any CLI from the table above
# open a NEW terminal so PATH picks these up, then sign in once:
claude

# 2. Get AI Hive (pick any folder; this is where it will live)
git clone https://github.com/MolnarMario/ai-hive
cd ai-hive

# 3. Install its Python packages into a local virtual environment
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt

# 4. Launch
.\"AI Hive.bat"
```

The packages are a large download (PySide6 alone is about 250 MB), so step 3
can take several minutes on a slow connection.

After that, double-click **`AI Hive.bat`** in the folder to start it (it
runs `pythonw`, so no console window). To keep it on the taskbar, right-click
its taskbar icon while it runs and choose **Pin to taskbar**; the pin opens
AI Hive, not Python.

For a desktop icon, run this once in the AI Hive folder (PowerShell):

```powershell
$s = (New-Object -ComObject WScript.Shell).CreateShortcut("$([Environment]::GetFolderPath('Desktop'))\AI Hive.lnk")
$s.TargetPath = "$PWD\AI Hive.bat"
$s.WorkingDirectory = "$PWD"
$s.IconLocation = "$PWD\app\assets\icons\app_icon.ico"
$s.WindowStyle = 7   # minimized, so the batch window doesn't flash
$s.Save()
```

Don't start `main.py` with the system Python (a plain double-click on the
`.py` does that). The packages live in `.venv`, and AI Hive tells you so in
a dialog if it happens.

## Install it with an agent

Paste this into Claude Code, Codex or any agent that can run PowerShell:

````text
Install AI Hive (https://github.com/MolnarMario/ai-hive) on this Windows machine.

1. Check what is already installed and only install what is missing:
   - Python 3.13: `py -3.13 --version` or `python --version`.
     On a fresh Windows, `python` is often a Microsoft Store stub that prints
     "Python was not found; run without arguments to install from the Microsoft
     Store". That means Python is missing: do not follow the Store prompt.
     If missing: `winget install Python.Python.3.13`.
   - Git 2.38 or newer: `git --version`. If missing or older: `winget install Git.Git`.
   - At least one agent CLI: `claude --version`, `codex --version`, `agy --version`, `grok --version`, `muse --version`.
     If none, ask me which ones I want, then install them in PowerShell:
     Claude Code `irm https://claude.ai/install.ps1 | iex`,
     Codex `npm install -g @openai/codex` (needs Node.js: `winget install OpenJS.NodeJS.LTS`),
     Gemini (Antigravity) `irm https://antigravity.google/cli/install.ps1 | iex`,
     Grok `irm https://x.ai/cli/install.ps1 | iex`.
   A shell that was already open does not see a fresh install on PATH, and you cannot
   open a new terminal yourself. Refresh PATH in the current PowerShell session:
   `$env:Path = [Environment]::GetEnvironmentVariable('Path','Machine') + ';' + [Environment]::GetEnvironmentVariable('Path','User')`
   If a command is still not found, call it by its full path (Python 3.13 lands in
   `%LOCALAPPDATA%\Programs\Python\Python313\python.exe`), and only then tell me to
   open a new terminal.
2. Ask me which folder AI Hive should live in (default: my user folder), then
   `git clone https://github.com/MolnarMario/ai-hive` there. If I point you at an
   empty folder that is meant to hold AI Hive itself, clone into it with
   `git clone https://github.com/MolnarMario/ai-hive .` instead of creating a nested
   `ai-hive` folder. Do not download a zip: AI Hive updates itself through git.
3. In the clone: `python -m venv .venv` (use `py -3.13 -m venv .venv` if `python`
   is another version), then `.venv\Scripts\python.exe -m pip install -r requirements.txt`.
   This downloads about 250 MB of packages (PySide6) and can take over ten minutes
   on a slow connection: run it in the background or with a long timeout, and wait
   for it to finish instead of starting a second copy.
4. Verify: `.venv\Scripts\python.exe -c "import PySide6, winpty, pyte, win32api; print('ok')"`
   must print ok.
5. Do not run the test suite and do not edit any file in the clone.
6. Offer to create a desktop shortcut to "AI Hive.bat" with the icon
   `app\assets\icons\app_icon.ico` (the snippet is in the README's Install section).
   Tell me to start it by double-clicking "AI Hive.bat" in that folder, and that each
   agent CLI must be signed in once (run `claude`, `codex`, ... in a terminal) before
   AI Hive can use it. If I want the lane workflow, also tell me to install the GitHub
   CLI (`winget install GitHub.cli`, then `gh auth login`).
````

## First ten minutes

1. **Add a workspace.** Click **+** in the sidebar (or Ctrl+Shift+N) and pick
   a project folder. You can also paste a GitHub URL to clone it, or type a
   path that doesn't exist yet to create it.
2. **Add agents.** Press **Ctrl+T** (or **+ New Agent** in the workspace
   header), pick **Claude Code** (each type in the list shows its
   provider's icon), choose model,
   effort and mode, set **Count** to 3 and click Create. To pick up an older
   conversation instead, choose it in the **Conversation** list.
3. **Give each one a task** by typing into its card. Watch the sidebar
   badge and the "?" to see who is working and who needs you.
4. **Turn on Lanes** in the workspace header (git projects) before adding
   agents if they will change code at the same time. Each new agent then
   works on its own branch.
5. **Close AI Hive and open it again.** Every agent comes back in its own
   conversation.

Open **⚙ Options** in the top bar for every setting, and **Options > Help >
Keyboard shortcuts** for the full list.

## Shipping work with lanes

Lanes are for git projects where several agents change code at once.

1. Tick **Lanes** in the New Workspace dialog to start with an integrator,
   implementers and their reviewers in one go. In a workspace you already
   have, turn on **Lanes** in its header, or tick **Own lane** in the
   New Agent dialog, for a Claude, Codex, Gemini, Grok or Muse agent. Each laned agent gets a
   worktree next to the repo
   (`<repo>.lanes\<name>-<id>`) on branch `hive/<name>-<id>`. To put
   another agent in a lane that already exists, pick that lane under
   **Share lane** in the New Agent dialog, or hover a card without a lane
   and click `⇉` **Restart in another agent's lane**. Agents sharing a lane
   commit, review and flag `Task done` there as usual; the lane is removed
   when the last of them closes. The integrator's lane is never shared.
2. Pick one agent as the **integrator**: tick **Integrator** under **Role**
   in the New Agent dialog, or hover a card's `⋯` and click
   `⚑` **Make integrator**. While another agent has the role the button is
   **Replace integrator**: both names are in the question, and both change
   together. **Remove role** ends it. A Claude, Codex, Gemini, Grok or Muse
   agent can have the role. Gemini, Grok and Muse ship only when you click
   **Ship finished lanes**: AI Hive can't see whether they are asking for an
   approval, so Auto-ship and plans need a Claude or Codex integrator. It
   needs a GitHub remote, a logged-in `gh`, and in Claude Code
   `Bash(git:*)` and `PowerShell(git:*)` allowed.
3. The other agents work as usual. When one finishes, it merges the newest
   `main`, gets a review from its reviewers (GPT-6.2-Sol at high effort
   unless you pick others: **Reviewers** beside the Lanes toggle for the
   workspace, Reviewers in a card's `⋯` or its lane chip's menu for one
   agent, until you change the workspace's list; the integrator's card edits
   the workspace's Integrator list),
   fixes what matters to real users, and commits `Task done`. Its chip gets a check mark
   and turns green, and **View changes** in the chip's menu shows the code
   it changed. AI Hive checks the flag itself: a `Task done` no
   finished review saw, or one with work left uncommitted, shows `✓?` on a
   dashed chip that says what is missing, and Auto-ship waits for it.
   Agents test on this PC unless you pick another place under **Tests** in
   the header. With **GitHub** (or the Options switch for every workspace;
   off by default), that review also runs the
   project's tests on GitHub instead of on this PC, and failed tests mean
   the work is not done. It needs a logged-in `gh` and a workflow on the
   main branch named `tests.yml`, `test.yml` or `ci.yml` that can be started
   by hand (`workflow_dispatch`). The lane's branch is on GitHub while the
   tests run, so on a public project anyone can see that work. With your own
   **test PC** they run on another Windows PC of yours, for any project (see
   below). A Codex lane gets no overlap notices, since those run
   on Claude Code hooks, and Codex's sandbox keeps `.git` read-only, so its
   commits and merges in the lane go through Codex's approval (answered by
   its auto-reviewer when you set `approvals_reviewer = "auto_review"`).
   A Muse lane's rules are an `AGENTS.md` at the lane's root that git
   ignores in that lane only, and the Muse card starts with
   `--trust-workspace` so Muse reads it. That file makes Muse skip a
   `CLAUDE.md` beside it, so AI Hive copies the lane's `CLAUDE.md` into it
   (only that file: no `@` imports, no `.claude/CLAUDE.md`). A Muse
   agent can't have a lane
   in a repository that tracks its own `AGENTS.md` or in a workspace below
   the repository's top folder, and never shares one.
4. When you want to ship, click the integrator's chip and choose **Ship
   finished lanes**. It merges the finished lanes into one `integrate/`
   branch, gets it reviewed until clean, tests it, opens a pull request and
   merges it with a merge commit.
5. **Close merged agents** on the same chip closes the agents whose work
   landed and removes their lanes.

A project can describe its own release steps in
`docs/agents/integration.md` on its base branch, and the integrator follows
them. AI Hive's own is in this repository. The **?** beside the Lanes
toggle explains lanes in terms of how a team worked before AI.

## Running a Hive Plan

A Hive Plan is one Markdown file: the goal, the decisions already made, and
stages of tasks, each with an agent profile, reviewers and how to check it.
It needs a git project with an integrator (above) and a logged-in `gh`.

1. Click **Plans** beside Reviewers in the workspace header. The button is
   there wherever the Lanes toggle is.
2. **New plan**: say what you want and pick the agent that plans it (the
   Planner, below, when there is one). It reads the project, asks you about
   every open choice and writes the plan.
3. The finished plan opens as a page: what gets built, the stages and tasks,
   and what it allows, such as the branch it merges into, its agents, their
   permissions and what is left of your usage limits.
4. **Models** picks who builds and who reviews, for all tasks at once or for
   each one. New plans use Claude Opus 5.6 at high effort to build and
   GPT-6.3-Astra at high effort to review. When your logins lack one of
   them, the Planner asks you who does what.
5. **Confirm plan** goes on to the board. **Read plan** there brings the page
   back. Confirming starts nothing.
6. **Start implementation** turns on once every check passes. What is missing
   is listed above the board, a CLI that would stop to ask you for
   permission, a PC that may go to sleep or Auto-ship left on among it. Fix
   it, then click **Check again**. When the plan names another integrator or
   other reviewers than the workspace has, both are shown side by side:
   update the plan to match, or change the workspace yourself.

**More** holds what you rarely need: **Import plan** for a file from
elsewhere, **Validate plan**, which checks a file without importing it as
`aihive-plan validate <file>` does for an agent, and the collaboration brief
to paste into a model by hand.

### With a Planner

1. Tick **Planner** under **Role** in the New Agent dialog, or hover an
   agent's `⋯` and click **Make planner**. Any AI CLI can have the
   role, one agent per workspace. It stays in its folder and its
   conversation. Claude and Codex restart for their new instructions, the
   others get them as a message.
2. Tell it in its chat what you want built. Talk it through there until the
   draft is what you want, and say so. Everything goes into one plan unless
   you ask for a separate one. **New plan** does the same from the Plans
   window.
3. The Planner then runs `aihive-consult`. Every Collaborator reads the draft
   at the same time, and none of them can change files. The Planner works in
   what is clearly right and brings you the decisions that are left in one
   go, each with a recommendation. When that changed the plan it asks them
   once more, about the changes only. What is settled stays settled.
4. It writes the final plan, and the **Plans** button lights up. Click it to
   read and confirm the plan, as above.

**Collaborators** on the Planner's card, where other cards have Reviewers,
picks who checks: any CLI you are signed in to, remembered per workspace or
kept to one plan. Without a pick it is GPT-6.3-Astra at high effort. They are
not your code reviewers. **Preview draft** on the planner badge shows the
draft, what changed and what each model said. If one gives no answer you can
retry just that one there or go on with the rest.

The plan then runs by itself, with the window closed too: up to its number
of agents at once, one pull request per stage, and other lanes in the
workspace left alone. When something needs you, the Plans button turns red
and the board says what, with **Retry** beside it. A reply that merely ends
on a question makes no sound; a permission prompt does. **Pause** and **Stop
after stage** hold it, **Cancel plan** ends it, and agents already working go
on. After a restart AI Hive looks up what had happened and asks you only
where it can't tell. **Report** lists results, pull requests, reviews and
what is left.

To change a running plan, have the Planner write it again (or import the new
version), pause, and click **Review
changes**: you see the diff, approve it, and resume. What is merged or
already started stays as it was. A workspace runs one plan at a time.

## Updating

AI Hive checks GitHub about a minute after it opens and then every hour
(**Options > Update AI Hive in the background**). When a newer version is
ready, the refresh button next to the version badge reads **Restart to
update** and shows the changelog. It restarts only when you click, and
offers to wait for working agents first.

It only ever fast-forwards `main`. A clone that is on another branch, has
local changes to tracked files or has local commits is left alone, and the
button says why. An update never replaces a local file it would start
tracking, even a gitignored one; it names the file instead. If installing
an update's Python packages fails or is cut off, the next launch offers to
install them before it loads the new code. By hand:

```powershell
git pull --ff-only
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## Where your data lives

| What | Where |
|---|---|
| Workspaces, agents, settings | `%APPDATA%\AIHive\AI Hive\session.json` (plus `session.json.1`, the previous save) |
| Forensic log of saves, launches, lanes | `%APPDATA%\AIHive\AI Hive\session.log` |
| Event log | `%APPDATA%\AIHive\AI Hive\event_log\` (one file per day, 30 days) |
| Transcript backups | `%APPDATA%\AIHive\AI Hive\transcripts\` |
| Shared board | `<project>\.aihive\board.md` and `board-archive.md` |
| Lanes | `<repo>.lanes\` next to each repository |

Your conversations stay where each CLI keeps them (for Claude Code,
`%USERPROFILE%\.claude\projects\`). To uninstall, close AI Hive and delete
its folder and `%APPDATA%\AIHive`. Add `.aihive/` to a project's
`.gitignore` if you don't want the board committed.

## Troubleshooting

| Symptom | Fix |
|---|---|
| Double-clicking does nothing, or "The project venv is missing" | Run step 3 of [Install](#install) in the AI Hive folder. |
| "CLI not detected" in the New Agent dialog | Install that CLI, open a new terminal and check `claude --version` (or `codex`, `agy`, `grok`, `muse`). AI Hive also looks in the usual install folders; if it still can't find it, restart AI Hive so it gets the new PATH. |
| An agent opens and asks you to log in | Each CLI uses its own sign-in. Log in once in the card, or in a normal terminal. |
| A second AI Hive won't open | Only one copy can run. Look for it in the taskbar, or in Task Manager as `pythonw.exe`. |
| Claude can't use a newer model | Your Claude Code is out of date. Use **⬇ Updates** to switch to the self-updating install, or reinstall with the native installer. |
| A console window flashes briefly | That is Antigravity (`agy`) checking Gemini usage. Close the two Gemini pills with their ✕ if you don't use Gemini. |
| Ship finished lanes fails | Check `gh auth status`, that the project has a GitHub remote, and that the integrator may run `git` without asking. |
| Something else | Look at the newest lines of `%APPDATA%\AIHive\AI Hive\session.log`, and open an issue with them. |

## Keyboard shortcuts

App shortcuts use Ctrl+Shift so every plain Ctrl and Alt key reaches the
focused terminal.

| Keys | Action |
|---|---|
| Ctrl+T | New agent |
| Ctrl+Shift+T | New agent set up like the last one, no dialog |
| Ctrl+Shift+N | New workspace |
| Ctrl+Tab | Next agent |
| Ctrl+Shift+Tab | Next workspace, top to bottom |
| Ctrl+Up, Ctrl+Down | Maximize the selected agent, show all again |
| Ctrl+Shift+B | Show or hide the sidebar |
| Ctrl+Shift+F | Search conversations, closed agents included |
| Ctrl+Shift+L | Open or close the event log |
| Ctrl+Shift+J | Jump to the next agent that needs you |
| Ctrl+Shift+P | Saved prompts; each can have its own Ctrl+Shift shortcut |
| F11 | Fullscreen, only the agent grid |
| Esc | Close the window or dialog in front; holding it does the same as a tap (the button that opened a window like Log or Map closes it too) |
| Ctrl+F | Find in the conversation |
| Ctrl+Shift+Enter | Send what you typed later |
| Ctrl+C | Copy the selection, or interrupt when nothing is selected |
| Ctrl+V, Ctrl+Shift+V | Paste (an image is pasted as a file path) |
| Ctrl+Plus, Ctrl+Minus | This agent's font size |
| Ctrl+click | Open a path or link |
| Shift+Tab | Cycle Claude Code's permission modes |

## How it works

- **Agents belong to the model, not the window.** Each agent is a process
  owned by the workspace manager; cards only display it. That is why hidden
  workspaces keep running and a layout change never restarts anything.
- **Real consoles.** Full-terminal cards run the CLI in a Windows
  pseudo-console via pywinpty and render it with pyte. Line-console cards
  are lighter piped shells for line-oriented commands.
- **Clean process trees.** Every card's process tree sits in a Windows Job
  Object, so closing a card, or AI Hive crashing, takes every child and
  grandchild with it. A graceful stop is end-of-input, never a kill.
- **One narrow bridge.** The only thing an agent can ask of AI Hive is
  `log_activity`, a stdlib MCP server talking to the app over a named pipe,
  scoped to its own workspace. Agents can't start, stop or retask each
  other.
- **Conversation tracking.** A Claude `SessionStart` hook reports each
  agent's live conversation id, so `/clear` or `/resume` inside a card
  moves the pin with it.

## Reliability rules

Each of these has a regression test:

- Adding or removing an agent or workspace saves immediately; other changes
  save within seconds, and a safety-net autosave catches anything missed.
- A save is never silent. Skipped and failed saves leave a line in
  `session.log`, and one broken agent can't stop the rest from saving.
- Saves are atomic (temp file, then rename). A file that fails to load is
  kept as `.json.bak`, never deleted, and the previous save
  (`session.json.1`) is restored with a notice. That copy is first kept
  as `session.json.1.keep`, so later saves can't rotate it away.
- Any error while AI Hive starts shows a message with the log file that
  holds the details, never a silent exit.
- A kernel mutex lets only one copy run, and fails closed.
- Pinned agents resume with `--resume <id>`, never `--continue`, so two
  agents in one folder can't race for the same conversation.
- Lane removal never uses `--force` or `-D`, and unlinks the lane's
  `.venv` and `node_modules` junctions first so git can't empty the real
  ones.
- The close and reopen journey is tested end to end against a real Claude
  Code agent.

## Run tests on another PC

If you have a second, stronger Windows PC, your agents' tests can run there
instead of slowing down the one you work on. It works for any Git project,
with or without GitHub. It is off until you set it up, once:

1. Turn on **Test PC** in Options. The first time, that opens the setup.
2. Type that PC's name and a Windows user name, and **Copy setup script**.
   Read the script, then paste it on the other PC into PowerShell opened as
   administrator. It installs the SSH server that comes with Windows, opens it
   on private networks only, and lets AI Hive's own key sign in.
3. **Connect**, and check that the key AI Hive shows is one the script printed.

The setup stays saved. Turning the switch off and on again asks nothing.
**Tests** in a workspace's header has the same switch. Nothing runs there until
you pick the PC in that window and type the workspace's commands:

- **Finish check**, e.g. `npm test`: what finished work must pass. It runs
  while the reviewers read.
- **Full tests**, optional: a slower, complete run. Agents start it with
  `aihive-test full`, the integrator for example.
- **Prepare**, optional, e.g. `npm ci`: runs the first time and when the
  project's dependencies change, or every time when it makes files Git doesn't
  ignore.

If that PC is off or asleep, the agent stops and tells you, and nothing heavy
starts on this PC. You can choose to test on this PC instead then.

The other PC needs Git for Windows and whatever your tests need. AI Hive sends
commits only, never uncommitted files or files Git ignores, and keeps
everything in `%LOCALAPPDATA%\AIHiveTests` of that user. Delete that folder to
free its space. The tests run what your agents wrote, so a normal Windows user
made for them is safer than your own. To use it away from home, put both PCs in
a private VPN such as Tailscale. Never open SSH to the internet. Projects with
Git LFS or submodules, and tests that need a visible desktop, don't work there
yet.

## Development

```powershell
.venv\Scripts\python.exe tests\smoke_test.py            # everything
.venv\Scripts\python.exe tests\smoke_test.py --quick    # skip the real-Claude e2e test
.venv\Scripts\python.exe tests\smoke_test.py -m lanes   # one area: tests/smoke/lanes.py
.venv\Scripts\python.exe tests\smoke_test.py -k NAME    # tests whose name matches
.venv\Scripts\python.exe tests\smoke_test.py -k NAME -j 1  # one process
```

The tests drive the real app headlessly with real child processes, in up
to eight worker processes, each in a throwaway Windows profile so a test can
never touch your real session. The final end-to-end test talks to a live
Claude Code agent for about two minutes, closes and reopens the app, and
checks the same conversation comes back on the same card. Any other test
that tries to start a real AI CLI fails the run. GitHub runs everything but
that one on each pull request, and a merge waits for it.

Contributor rules, mostly the ones that protect user data, are in
[`CLAUDE.md`](CLAUDE.md). Release steps are in
[`docs/agents/integration.md`](docs/agents/integration.md). Design notes
live in each module's docstring.

```
main.py                 entry point, single-instance guard, window factory
AI Hive.bat             launcher (pythonw from .venv)
app/
  workspace_manager.py  the model: workspaces, agents, spawn and retire
  terminal_agent.py     one agent: worker, buffer, lifecycle
  pty_worker.py         ConPTY engine (full-terminal cards)
  process_worker.py     QProcess engine and Job Object (line consoles)
  providers.py          Claude, Codex, Gemini, Grok, Muse: models, flags, detection
  session_store.py      atomic session persistence and the save audit
  coordination.py       the shared board and agent prompts
  lanes.py, lane_ops.py, lane_service.py   agent lanes
  lane_team.py          the team a new workspace starts with
  folder_delete.py      moving a deleted workspace's folder to the Recycle Bin
  plans.py, plan_contracts.py              the Hive Plan file, and what its
                        parts pass to each other
  plan_interview.py, plan_preflight.py, plan_engine.py   writing a Hive Plan,
                        its readiness, what runs next
  plan_store.py, plan_report.py            saving a run, picking it up after a
                        restart, and its report
  plan_dispatch.py      opens a plan's agents and asks for its ships
  collaborators.py, consult.py             the models that check a draft,
                        and the rounds of it
  consult_command.py    the Planner's commands, aihive-consult and
                        aihive-plan new
  plan_check.py         Validate plan, and the aihive-plan command
  mcp_server.py         the log_activity MCP server (stdlib only)
  claude_usage.py, codex_usage.py, gemini_usage.py, grok_usage.py,
  muse_usage.py
  usage_poll.py                            usage pills
  token_usage.py        token history and API-price cost, from transcripts
  conversation_search.py   search over what was said, from transcripts
  self_update.py        updating AI Hive from GitHub
  github_tests.py       a lane's tests on GitHub, run during its review
  remote_tests.py, remote_test_helper.ps1, test_pc_setup.py
                        the same on the user's test PC, over SSH
  test_command.py       aihive-test: those tests on request
  widgets/              the Qt UI: main_window.py wires it to the model,
                        top_bar.py and the dialogs are modules of their own
tests/
  smoke_test.py         test runner
  smoke/<area>.py       tests, one module per area
docs/agents/            integrator and planner notes, terminal rendering, issue tracker
tools/                  render capture and replay for terminal bugs,
                        perf_summary.py for the PERF lines in session.log,
                        bench_terminal_load.py for the speed of busy cards
```

## License

[MIT](LICENSE). Built by Mario Molnar, mostly by agents running inside AI
Hive itself.

The provider logos in `app/assets/icons/providers/` come from
[Lobe Icons](https://github.com/lobehub/lobe-icons) (MIT). The logos are
trademarks of their owners and only label which provider's CLI an agent
runs; AI Hive is not affiliated with or endorsed by any of them.
