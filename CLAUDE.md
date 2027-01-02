# AI Hive rules for working on this codebase

Windows-first PySide6 desktop app. `README.md` covers features and layout.
Design rationale lives in module docstrings, next to the code it explains.
This file holds only the rules that protect user data or fail silently.

## Invariants

- Agents belong to the model. `TerminalAgent` objects are parented to
  `WorkspaceManager`, never to a widget. Cards `detach()` before deletion and
  teardown goes through the manager. That is what keeps hidden workspaces
  running.
- Never call `QProcess.terminate()`. Graceful stop is stdin EOF, hard kill is
  the Windows Job Object (`KILL_ON_JOB_CLOSE`) so grandchildren die too.
- A new persisted field needs three things: its mutation path emits `dirty` or
  saves, `load_session_dict` restores it, and `SESSION_VERSION` gets a bump and
  a migration if the shape changes. Never remove the `SAVE-SKIP`, `SAVE-FAIL`
  and `SAVE-DEGRADE` audit lines or `_agent_dict_safe`. A silent save failure
  is how agents vanished before.
- The session file is never deleted. Failed loads rename to `.json.bak`, saves
  are atomic and keep `session.json.1`. Never edit `session.json` with
  PowerShell `Set-Content` (it writes a BOM). Use Python, and copy the live
  file aside and re-read it right before writing. A hand edit from stale data
  once destroyed a user's new agents.
- Single instance is a kernel mutex (`main._single_instance_guard`) that fails
  closed. Don't replace it with anything that has a probe timeout.
- `main.py` sets `quit_on_close = True`. A process that outlives its window
  holds the mutex and can never save again. Tests must NOT set it.
- `log_activity` is the only agent-to-GUI operation, scoped by `AIHIVE_WS`.
  There is no orchestrator and agents cannot spawn or retask each other. A
  new bridge op must be scoped by workspace too.
- Agents launch with `CLAUDECODE` and `CLAUDE_CODE_*` stripped
  (`pty_worker.agent_environment`). A claude that inherits them thinks it is
  nested and stops writing transcripts. This bites whenever AI Hive runs from
  a Claude Code terminal, which is how the suite runs.
- The spawn clears the inherited ignore-Ctrl+C flag
  (`process_worker.enable_ctrl_c_for_children`), or Ctrl+C in a card reaches
  nobody. The self-protect console handler it installs is required, or a
  Ctrl+C kills AI Hive itself without a final save.
- Pinned agents resume with `--resume <id>`, never `--continue`. `--continue`
  picks the newest conversation in the folder, so two agents in one folder
  raced for the same one and a transcript got destroyed.
- Claude task delivery types the text, then sends Enter once Claude has drawn
  that text, never sooner than 350 ms after it (`_write_task_to_pty`). A CR
  that Claude reads in the same chunk as the text counts as part of the paste
  and the task never runs. A fixed beat alone lost every first task in a fresh
  git folder, where Claude stalls about 570 ms after its first frame.
- Agent lanes (`app/lanes.py`): `git worktree remove` FOLLOWS directory
  junctions and empties their targets (measured: a lane's `.venv` junction
  wiped the real `.venv`). `remove_lane` unlinks the lane's junctions first
  and refuses while any directory link is left. Never pass `--force` to
  `worktree remove` or `-D` to `branch`. Lane branches have no upstream
  (`worktree add --no-track`; plain `-b` still sets one): with the base as
  upstream, git tells the agent to `push origin HEAD:main`. A lane branch is
  deleted only by `update-ref -d` with the head `remove_lane` verified. A
  laned agent's cwd never leaves its lane: a missing folder is repaired in
  place, never swapped for the workspace folder. Every lane git mutation goes
  through `MainWindow.lane_ops` (one queue per repo). A lane is created
  only by the user's tick in the New Agent dialog (its Integrator tick
  ticks Own lane too), Ctrl+Shift+T repeating
  that tick (`_repeat_last_agent`, top-level repo folders only), the team
  the user picked in New Workspace (`app/lane_team.py`,
  `MainWindow._start_team`), the card's Restart in own lane (Make integrator on a laneless agent goes
  through Restart in own lane), or a Hive Plan the user approved and started
  (below); `lane_default(ws)` (the Options switch or
  the workspace toggle) only sets where the tick starts. Giving an agent a lane turns its
  workspace's toggle on (`_lanes_now_on`). The lane machinery (service, hooks,
  queue) follows the lanes, never a toggle (`_sync_lane_service`), so no
  toggle may silence or pause an existing lane. Restart in own lane holds
  the start, waits for the worker to end, and clears `session_id` BEFORE
  `set_agent_lane`: otherwise a crash in between resumes the main-folder
  conversation inside the lane. A lane operation in flight owns its
  lane: if the card closes meanwhile, the operation's callback retires the
  lane, never the close. Lane reads off the queue (`app/lane_service.py`)
  hold `lane_ops.lock_for(repo)` around each lane: Windows won't delete a
  folder that is some process's cwd, so a poll inside a lane being removed
  leaves a half-deleted worktree. Agents can share one lane (New Agent's
  Share lane, Restart in another agent's lane): `_retire_lane` refuses
  while any agent still records that lane (`_lane_in_use`), so only the
  last one's close retires it, and the integrator's lane is never shared.
- Shipping lanes (`docs/agents/integration.md`): a laned agent flags
  finished work with a commit line of just `Task done` (`lanes.DONE_GREP`),
  after it merges the newest base and its own review comes back clean.
  The flag is the agent's word: AI Hive verifies it (`lanes._done_issues`)
  against the receipts `aihive-review` leaves in the lane's git folder
  (`reviewers.write_receipt`), and Auto-ship waits for an unverified one.
  Every review, lane or integrator, is the one command
  `aihive-review --base <ref>` (`app/reviewers.py`, pre-approved exactly by
  `session_hook.LANE_REVIEW_COMMANDS`). It runs the reviewers the user
  picked for that agent (workspace lists per role; an implementer's card may
  hold its own, dropped when the user changes the "lane" list, while the
  integrator's card edits the workspace's "integrator" list;
  default GPT-6.2-Sol at high effort), read from a file AI Hive rewrites on
  every change, so a change needs no restart. Reviewers run read-only from
  argv lists: Codex with `sandbox_mode=read-only`, Claude with `--tools`,
  `--setting-sources=` and `dontAsk`. Only the user picks reviewers; no
  bridge op may. Test finished work on GitHub (`app/github_tests.py`) is
  part of that command: off by default, turned on only by the user's Options
  or workspace switch after a yes, no bridge op may, since it pushes
  unfinished work. It pushes only the lane's own `hive/` branch, never by
  force, and a run that could not happen is never a failed one. A Gemini lane's
  instructions reach agy as the `AGENTS.md` of its own `--add-dir` folder
  (`coordination.write_gemini_rules`): agy has no system-prompt flag. A
  Grok lane's go in one grok `--rules` argument (`coordination.grok_lane_text`).
  A Muse lane's are the `AGENTS.md` at its lane root, which git ignores in
  that lane only (`lanes.hide_in_lane`, a per-worktree `core.excludesFile`),
  launched with `--trust-workspace` (`coordination.write_muse_rules`): that
  file makes muse ignore a `CLAUDE.md` beside it, so it carries a copy of
  the lane's `CLAUDE.md` below the lane rules, read fresh on every write
  (an unreadable one fails the write). Never
  over a tracked or foreign `AGENTS.md`, never for a workspace nested in
  the repo (muse reads rules at its cwd), and a Muse lane is never shared. How an agent acts on a
  review (the agent judges, the reviewer suggests) is written once, in
  `reviewers.REVIEW_RULES`, beside the brief every reviewer gets
  (`reviewers.review_prompt`, on stdin, never in argv); docs point there.
  Both hold findings to one bar, `REVIEW_BAR`: real users in normal use.
  No round cap, by the user's choice. A Codex lane's
  instructions reach it as one `-c developer_instructions=` argument:
  `coordination.codex_lane_text` stays one line, and a `.cmd`/`.bat` shim
  launch drops every `CMD_UNSAFE` character, since cmd.exe parses it.
  AI Hive only shows the flag on the lane chip and logs it
  (`MainWindow._log_done_lanes`). A flag on its own never types into the
  integrator. The user decides when there is enough to ship and asks the
  integrator, by hand or with the integrator chip's Ship finished lanes
  (`MainWindow._ship_lanes`), or ahead of time with its Auto-ship
  (`app/auto_ship.py`, `MainWindow._check_auto_ship`): off by default,
  only the user's dialog turns it on, it goes off with the integrator
  role, it waits `SETTLE_S` plus a fresh lane read, never clears a draft
  in the integrator's box and asks once per flagged commit (`sent`, kept
  in the session). Auto-ship's stages are the next rule. Those two are the only paths that type into it. A note
  on every flag had the integrator shipping work the moment it landed.
  Only the user picks the integrator, and no bridge op may pick one, turn
  on auto-ship, merge or start an integration. The integrator, and no other agent, merges, and
  only its own PR after a clean review from each of its reviewers and
  passing tests on the PR head (here GitHub's, plus the ones only this PC can
  run), with `--merge --match-head-commit`
  (never a squash: lanes clear their flag and fast-forward by ancestry).
  Just before a ship, never after a merge, an integrator whose conversation
  is over `FRESH_SHIP_TOKENS` and out of the prompt cache starts a new one
  (`MainWindow._fresh_to_ship`), unless something it was asked to ship has
  not landed or a message waits for lanes in it. The request then waits for
  the new prompt.
  Any AI CLI can be the integrator. One outside `providers.READABLE` (Gemini,
  Grok, Muse) ships only on the user's click, after a dialog that is never
  skipped (`WorkspaceManager.click_only`): an open approval looks like a quiet
  prompt there, and the request's Enter would answer it. Auto-ship, its stages
  and a Hive Plan refuse it. Only Claude's box is ever cleared for a request.
- What the PC does after Auto-ship (`app/widgets/after_ship.py`,
  `app/power_actions.py`): sleep, hibernate, log off or shut down, picked
  only in the user's Auto-ship dialog, never by a bridge op. It happens once
  and is never saved: a saved one could turn the PC off right after the user
  started it. Only the target having every requested commit sets it off, no
  AI agent may be working, and a countdown the user can cancel comes first.
  Never force a shutdown (other programs' unsaved work). The test harness
  replaces `power_actions.perform`: no test may reach the real one.
- Ship in stages (`app/staged_ship.py`, run by
  `app/widgets/staged_ships.py`): Auto-ship's third way, one request per
  group of lanes in an order only the user approves, changes, resumes or
  ends, in the Auto-ship dialog; no bridge op may. The record is
  `auto_ship["stages"]`. While it is on or paused the other two ways are off
  (`auto_ship.owns`), and one that can't be read is kept as BROKEN and ships
  nothing: never fall back to every lane. A stage waits for every lane in it
  and is never made smaller; a lane that is gone keeps its place and pauses
  it. An approval is for one task (a commit, the work under way, the next
  task or one scheduled message by its `mark`): newer work, an edited or a
  cancelled message holds it. A flag may still move while its agent is on
  that task, never once the lane was sent something new (`_seal`). Only the target having every requested commit
  moves it on, never a reply, a closed PR or an idle integrator. A request
  is ASKING on disk BEFORE it is typed (`_save_now`); one that comes back
  ASKING is settled by evidence or is UNSURE for the user, never typed again
  on a guess. It never runs beside a Hive Plan, in either direction.
- Tests on the user's test PC (`app/remote_tests.py`, `app/widgets/test_pc.py`):
  off until the user turned it on and its setup went through, then saved.
  Only the user's clicks set it up, switch it, pick it for a workspace or
  change a command. No bridge op or agent command may, and the commands never
  come from the repository. What could not run is never a failed test and
  never a passed one, and only an `ended` line with the run's nonce says
  either. Nothing falls back to this PC or GitHub unless the user chose that
  (`unreachable`). A new or changed host key needs the user's yes
  (`StrictHostKeyChecking=yes`, AI Hive's own `known_hosts`). The private key
  stays in its own file, never in the session, a log, a prompt or a reviewers
  file. Only commits go there, never an ignored or uncommitted file (a login,
  a `.env`). The helper (`app/remote_test_helper.ps1`) writes only inside its
  marked folder, never deletes a slot or a project (junctions, see the lanes
  rule) and never cleans with `-x`. Never tell the user to open SSH to the
  internet.
- Hive Plans (`app/widgets/plan_window.py`; the contract and its rules are in
  `app/plan_contracts.py`): only the user's clicks in the Plans window
  confirm, start or change a plan. A Planner's final file is shown there by
  itself (`Planning._take_final`, `Plans.receive`) and, like an import, does
  nothing else: a yes in a chat confirms nothing. Models the user picks in
  the Models dialog need no second confirm, any other change does. No bridge
  op may do any of it, and Start stays off until `plan_preflight` has no
  blocker (an unknown blocks). A started plan opens
  one laned agent per task and types each stage's ship request into the
  integrator, for that run's own lanes only (`plan_dispatch._ship_lanes`):
  beside the two paths above, the only other one. It never runs beside
  Auto-ship, and never asks for more permissions than the user's own
  settings give. Each action is STARTED on disk before it happens, and one
  that comes back STARTED is settled by evidence or the user, never done
  again on a guess. `Workspace.plan` holds the run, and the run belongs to
  the main window (`MainWindow.plans`), never to its window.
- The Planner (`app/widgets/planning.py`, `docs/agents/planner.md`): one per
  workspace at most, kept as `Workspace.planner_uid`, never on the
  integrator's card. Only the user's click on a card gives, moves or removes
  a role, or their Role tick in New Agent, which only fills a free one and is
  set before the first launch. No bridge op may, and closing a card promotes
  nobody. A role
  change keeps the folder and the conversation, so its new instructions
  arrive by a resume (Claude needs `--system-prompt-snapshot off` for that,
  `AgentSpec.fresh_prompt`) or as one typed message (`Workspace.role_notes`,
  only into the conversation it names). An integrator that got a new lane
  gets such a note only when the user ticked and read it in that dialog.
  The user begins a plan by asking for it in the Planner's chat, never by
  having to find a button: the Planner's `aihive-plan new` only asks, takes
  nothing else, and AI Hive makes the files (`Planning._begin_in_chat`).
  The Planner's lane is never shipped, never an event source and never told
  to commit. A replaced integrator keeps the role until the other one's
  lane exists.
- Collaborators (`app/collaborators.py`, `app/consult.py`) advise on a draft
  plan and are not reviewers: the two lists share no data, and advice
  leaves no receipt. A model is asked only for the Planner's own
  `aihive-consult` (`app/consult_command.py`) or the user's Consult or Retry
  click. The command only leaves a request: AI Hive picks the draft and the
  models, and it takes no argument, since Claude may run it unasked. One
  revision is never sent twice to a model that answered, and a later round
  gets the changes and what was settled, never a fresh look at it all. The
  calls are ASKED on disk before the first starts, and one that comes back
  ASKED is UNSURE and never asked again by code. They run without write or
  command tools. Advice reaches the Planner as data, never as typed text.
  Only the user picks who advises. Without a pick it is
  `collaborators.DEFAULT_ADVISER`, and when this PC lacks that the user is
  asked: no other model stands in.
- Messages waiting for lanes (`app/event_wait.py`, delivered by
  `app/widgets/event_waits.py`): only the user arms one, in the schedule
  dialog, and no bridge op may. The wait is SENDING on disk BEFORE its text
  is typed (`_save_now`, which says whether it reached the disk) and is
  dropped and saved right after its Enter; one that comes back SENDING, or
  whose Enter was dropped, is UNSURE and only the user sends it again. Never
  resend by code. A source remembers the finished revision (`pinned`,
  `met`): the agent's next task never replaces it, and only commits the
  lane's own reflog records count (`lanes.work_facts`), never a
  fast-forward or an idle terminal. The recipient's lane moves only by
  `lanes.bring_in` on `lane_ops`, fast-forward only, never a shared one. A
  message goes only into the conversation it was armed for (`session`), and
  Send now skips the condition, never a hold.
- Saved prompts (`app/saved_prompts.py`, `app/widgets/saved_prompts.py`) go
  out only on the user's shortcut or Send click, and no bridge op may send,
  add or change one. They go through the scheduled queue as due now
  (`ScheduledMessage.saved`), never straight to `nudge`: that is what holds
  them off a draft or an open approval (`SavedPrompts.hold`). Gemini, Grok
  and Muse screens don't show either for sure, so there a prompt is only
  typed on its shortcut into the card on screen (`_type_seen`), never queued
  and never part of a send to several.
- `request_repaint` takes a ROW away and gives it back, never a column.
  Claude redraws a width change from the home position with its old line
  choice, so one column narrower writes past the screen and leaves a copy
  of the top row in the scrollback per repaint. The take-back rules and
  `RENDER-DUP` (doubled rows in session.log, with a replayable dump) are
  in `docs/agents/terminal-rendering.md`; read it after a Claude Code
  update or a doubled-text report.
- Nothing renames an agent except the user.
- Accounts (`app/accounts.py`): each extra login is its own folder, moved
  by one variable per CLI (`HOME_VAR`). Never run a logout, never sign in
  over an existing login, never copy, write or delete a login file: Codex
  revokes the old refresh token on its server, so an agent still running on
  it fails its next refresh. An account folder links the main folder's
  conversation folders (junctions), so it is never deleted (Forget keeps
  it). Codex's Windows sandbox is set up per folder (a UAC prompt), and
  setting up one login undoes the others' setup while their markers stay:
  a review on such a login fails every command yet exits 0, so
  `aihive-review` checks the marker, never counts a shell-less review and
  never moves one to a login without its model
  (`reviewers` CODEX'S SANDBOX); never copy the marker or the sandbox
  folders between logins. Gemini's agy has one Credential Manager slot
  per Windows user and is never switched. An account fallback (`app/account_fallback.py`) moves a
  cut-off agent to another login with room by itself when the user's
  option is on (default on; off, it only offers and the agent moves on the
  user's Switch), never mid-turn (a cut-off agent is not mid-turn) and
  never while the user is typing in the card. It moves back by itself only
  when the user opted in, and never mid-turn.
- A review a reviewer's usage limit stopped leaves a note beside the
  agent's reviewers file, and AI Hive types that agent's own
  `aihive-review --base <ref>` back in once the limit resets
  (`app/review_limits.py`, behind Resume on limit reset), the integrator
  included: never another agent, never anything but that one line, and
  never a request to ship.
- No em dash in any string the user sees. `test_no_em_dashes_in_visible_text`
  enforces it for non-docstring literals.

## Verifying changes

```powershell
.venv\Scripts\python.exe tests\smoke_test.py             # full, real claude included
.venv\Scripts\python.exe tests\smoke_test.py --quick     # skips the real-claude e2e
.venv\Scripts\python.exe tests\smoke_test.py -m lanes      # one area: tests/smoke/lanes.py
.venv\Scripts\python.exe tests\smoke_test.py -k scrollbar  # tests whose name matches
.venv\Scripts\python.exe tests\smoke_test.py -k NAME -j 1  # one process, to chase a
                                                           # parallel-only failure
```

The runner uses up to 8 worker processes, each with its own sandbox. A test
must not depend on another test having run first in the same process.

Every bug fix gets a regression check in `tests/smoke/<area>.py`. Any
`test_*` function there runs; `tests/smoke_test.py` is only the runner. Import
`tests/smoke/harness.py` before `app`, it sets up the sandbox. The suite is
headless and uses only temp `SessionStore` paths. A test that touches the real
`%APPDATA%` session wipes the user's workspaces. Keep check names ASCII
(cp1252 console). The final e2e test launches a real claude for about two
minutes. Don't shorten its timeouts, it guards close/reopen data loss.

The suite runs under a throwaway profile (`USERPROFILE`, `APPDATA`,
`LOCALAPPDATA` and `TEMP` point into one temp dir, deleted at exit) and every
test agent's cwd is `SCRATCH_CWD`. It also refuses to start any AI CLI
outside `real_profile()`, which only the e2e test uses, and a blocked launch
fails the run. Don't route around either one: stub the worker instead.
`restart()` from IDLE and a keypress on a stopped card both START a real
child.

Never run test Claude sessions inside the user's real project folders. They
pollute resume ordering. Use a scratch cwd.

## Conventions

- Every PR merged to `main` bumps `__version__` in `app/__init__.py` and adds
  a matching `## x.y.z` section to `CHANGELOG.md`, written for users (the
  in-app updater shows it). A smoke check fails if the two disagree. An agent
  working in a lane doesn't: the integrator does it once per PR
  (`docs/agents/integration.md`).
- Keep README.md's feature list current. It holds no test count: updating one
  would restart GitHub's tests on every pull request.
- In this repo GitHub's tests must pass before a merge, and the integrator runs
  on this PC only what GitHub can't (`docs/agents/integration.md`, steps 6 and
  7). That is this project's rule, not the app's: never build it into AI Hive,
  where tests run on the user's PC by default.
- `app/providers.py` and `app/mcp_server.py` stay Qt-free, and so do
  `reviewers.py`, `github_tests.py`, `remote_tests.py` and `test_command.py`,
  which run as scripts and import each other from beside them. `mcp_server` must
  not import PySide6 at all.
- Comments explain constraints the code can't show. Update module docstrings
  when behavior changes.

## Agent docs

Issues live as markdown under `.scratch/<feature-slug>/`, see
`docs/agents/issue-tracker.md`. Triage labels are in
`docs/agents/triage-labels.md`, domain docs in `docs/agents/domain.md`.
Doubled text in Claude cards, its known shapes and the capture and replay
tools (`tools/render_capture.py`, `tools/render_replay.py`) are in
`docs/agents/terminal-rendering.md`. The
integrator's checklist is `docs/agents/integration.md`; the integrator reads
it from the base branch every time the user asks it to ship.
