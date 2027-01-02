# Changelog

What changed in each AI Hive version, newest first. The app shows these
sections in its update dialog, so write them for the person using AI Hive:
one line per change they would notice.

Every PR merged to `main` bumps `__version__` in `app/__init__.py` and adds a
`## x.y.z` section here with the same number (a smoke check enforces it). No
em dashes: this text is shown in the app.

## 0.95.0

- **Sleep or shut down after Auto-ship.** In the Auto-ship dialog, pick what
  the PC does once everything is merged and no agent is working: sleep,
  hibernate, log off or shut down. A 60 second countdown with a Cancel button
  comes first. It happens once, and closing AI Hive forgets it.
- **Any AI agent can be the integrator**: Claude, Codex, Gemini, Grok or Muse.
  Codex also works with Auto-ship, stages and plans. Gemini, Grok and Muse ship
  only when you click **Ship finished lanes**.
- **Tests** in the workspace header now opens one window with the Test PC
  switch, where this workspace tests and what the test PC runs.
- **Shorter waits.** Auto-ship asks 20 seconds after the last lane is done
  instead of a minute, the next stage starts sooner after a merge, and agents
  stopped by a usage limit continue sooner after it resets.
- In New Agent, **Make this the default** sits under its own line, apart from
  the role.

## 0.94.0

- **Run tests on another PC.** If you have a second Windows PC, your agents'
  tests can run there instead of slowing this one down. Turn on **Test PC** in
  Options, off by default: the first time, it walks you through the setup,
  which is then saved. It works for any Git project, with or without GitHub.
  This is new and has not had a long trial yet, so tell us what breaks.
- The **GitHub tests** switch in the workspace header is now a **Tests** menu:
  this PC, GitHub or your test PC. Your GitHub choice is kept.
- If the test PC is off or asleep, the agent stops and tells you. You can
  choose to test on this PC instead then.
- Fixed a crash when ticking a lane in Auto-ship's **Ship in stages**.

## 0.93.0

- **AI Hive opens right away.** It no longer waits for your AI tools to check
  for updates. Only the agents of a tool still being checked wait, and their
  cards say so. If a check takes longer than a minute, press a key on the card
  to start that tool's agents without waiting.
- **Busy agents slow the window down less.** Cards with a lot of output draw
  several times faster, and agents with long conversations need much less
  memory.

## 0.92.0

- **Search conversations** with Ctrl+Shift+F or the magnifier in the top bar.
  It starts in the selected agent's conversation, and **Whole workspace** and
  **All workspaces** widen it, closed agents included. A click on a result
  goes to the agent that has the conversation, or resumes a closed one.
- **Saved prompts.** Keep messages you use again and again under **Prompts**
  in the top bar (Ctrl+Shift+P). Give one its own shortcut to send it to the
  selected agent, or tick several agents in any workspace and send it to all
  of them. It waits instead of joining a half-typed draft or answering an open
  approval.
- New Agent has a **Role** row: start an agent as the workspace's Integrator
  or Planner right away. A role another agent has is greyed out.
- Deleting a workspace can take its project folder along: tick the box and the
  folder goes to the Recycle Bin. It is off unless you tick it, and a folder
  that another workspace uses or that holds unfinished lane work is kept.

## 0.91.0

- New **GitHub tests** switch in the workspace header, off by default. With it
  on, an agent's finished work is tested on GitHub's computers during its
  review instead of on your PC, which helps when several agents test at once.
  Work whose tests failed doesn't count as done.
- **GitHub tests in every workspace** in Options turns it on everywhere. Turn
  it off and each workspace goes back to its own switch.
- It asks before it turns on, because it puts unfinished work on GitHub: on a
  public project anyone can see it. The project needs a test workflow on
  GitHub, and the switch says so when there is none.

## 0.90.2

- No change you will notice in the app: AI Hive's own checks now also run on
  GitHub for every pull request.

## 0.90.1

- Tell the Planner in its chat what you want and it begins the plan there.
  Before, it sent you to New plan first. Everything you ask for goes into one
  plan unless you want a separate one.
- A Claude Planner from before this update knows it too, in the same
  conversation, once AI Hive has restarted.

## 0.90.0

- The Planner gets its draft checked by itself. Once you confirm the draft in
  its chat, your Collaborators read it side by side, and only what is yours to
  decide comes back to you, in one go and with a recommendation. A second round
  looks only at what changed.
- The finished plan shows up in Plans on its own, as a formatted page. Confirm
  plan, then Start implementation: there is no file to look for. Import and
  Validate moved into More.
- Models in the Plans window picks who builds and who reviews, for all tasks at
  once or one by one. New plans build with Claude Opus 5.6 and review with
  GPT-6.3-Astra, both at high effort. When your logins lack one, you are asked.
- Plans have fewer stages. Work waits for a later stage only when it needs
  something from an earlier one, and tasks in the same files run side by side.
- The Planner's card has a Collaborators button where other cards have
  Reviewers.
- Before a ship, an integrator whose conversation is large and no longer cached
  starts a new one, which costs less. You can still resume the old one.
- Ctrl+A in a Claude or Codex card selects the whole prompt, also when it has
  blank lines. Before, it took only the line you were on. Backspace, typing over
  the highlight, Schedule and undo cover the whole prompt too.
- A click in a prompt with several paragraphs puts the cursor where you clicked.

## 0.89.0

- Ship in stages: when lanes build on each other, approve the order once under
  Auto-ship on the integrator's lane chip. Each group of lanes ships as one pull
  request, after the group before it is merged, and the last one switches
  Auto-ship off. AI Hive can propose the groups from your scheduled messages.
- A stage never ships without all of its lanes. Newer work, an edited message, a
  closed lane or another integrator holds it and says why, and the integrator's
  chip shows how far it is.
- A Planner: make any agent of a workspace its Planner from the card's menu, in
  the same folder and conversation. It asks you about the open choices and writes
  the plans, and builds nothing.
- Collaborators: let other models read a plan's draft once, side by side, before
  you approve it. The Planner gets their advice and settles with you what changes
  the plan. You pick the models, and they can't change files.
- Replace integrator moves the role to another agent in one step. The old one
  keeps its lane and conversation.
- Validate plan in the Plans window checks a plan file without importing it.
- File links in Codex cards open when they stand at the end of a sentence, when
  Codex breaks the path over two lines, and when they name a range of lines. A
  path copied from two lines no longer gets a space in it.

## 0.88.0

- Hive Plans: write a job down as stages and tasks, and let a team of agents
  work through it while you are away. Click Plans in the workspace header,
  beside Reviewers. An agent asks you about the open choices and writes the
  plan, or you import a file. You read it and approve it, and nothing starts
  before you click Start.
- A started plan opens one agent per task in its own lane, has each one
  reviewed, and asks the integrator to merge a stage before the next one starts.
  The Plans window shows it as a board, and the button turns red when something
  needs you. Pause it, stop it after a stage, cancel it, or change it on the way.
- A plan goes on with its window closed and picks up where it was after a
  restart. A report lists the results, pull requests, reviews and what is left.
- Start stays off until everything it needs is there, and says what is missing:
  an integrator, a CLI that would stop to ask for permission, a PC that may go
  to sleep.
- Clicking an agent in the sidebar or the Agent/File Map shows it even when
  another agent's card is maximized. Before, it stayed hidden behind that card.

## 0.87.3

- The last parts underneath Hive Plans: running a plan's tasks, keeping its
  progress in your session so a restart can pick it up, and a report of the run.
  None of it is in the app yet, so nothing looks or works differently.

## 0.87.2

- More groundwork for Hive Plans: the board that will show a plan and its
  progress, the checks that say whether a plan is ready to start, and the logic
  that decides which task runs next. None of it is in the app yet, so nothing
  looks or works differently.

## 0.87.1

- Groundwork for Hive Plans, a way to write down a job in stages and have a team
  of agents work through it. This version only adds the parts underneath:
  nothing in the app looks or works differently yet.

## 0.87.0

- Start an agent when another agent's work is ready. In the schedule window
  (Ctrl+Shift+Enter) pick When... and one or more lanes, all of them or any one:
  your message goes out once their work is merged, marked done and verified, or
  just committed. For merged work, the agent's own lane is brought up to date
  first. The message never types over your draft, survives a restart and is
  never sent twice: if AI Hive can't tell whether it went out, it asks you.
- New Workspace can start a whole team. Tick Lanes and pick an integrator, how
  many agents of each CLI on which model and effort, and who reviews them, one
  setup for all or one each. OK opens every agent in its own lane. Make this the
  default for new workspaces opens every later one with the same team.
- Codex and Grok agents get an effort picker, in New Agent too.

## 0.86.4

- The update window at startup says "checking for updates" and names the version
  once it knows it is installing a newer one. A CLI that stays busy without
  naming a version says it is still working. Each row ends on the version that
  is up to date. Before, some CLIs said "installing, this can take a while" on
  every launch, even with nothing to install.
- In fullscreen, the header that slides in casts a shadow, so the agent cards
  fade out beneath it.

## 0.86.3

- Holding Esc now does the same as tapping it, however long you hold it. Before,
  a long press could close a window and then interrupt the agent behind it, or
  close a second window.
- In fullscreen, a gold line separates the header that slides in from the
  agent cards under it.

## 0.86.2

- The button that opened a window now closes it too: Log, Map, the "?" beside
  Lanes, Keyboard shortcuts, Accounts and Integrations, and the token history.
  Before, a second click only brought the window forward. If you minimized the
  window, the button brings it back.
- Ctrl+Shift+L closes the event log as well as opening it, also from inside the
  log.
- Esc closes the event log, the agent map and the notice that a lane was kept.
  In the event log, Esc clears your search first.
- Clicking Layout, or the event log's workspace filter, while its list is open
  now closes the list. Before, it closed and opened again.

## 0.86.1

- Keep the PC awake now keeps the screen on too, so Windows no longer turns it
  off or locks the PC because you are away. You come back to the PC as you left
  it. This applies at once if the switch is already on, also on battery: anyone
  near the PC can use it, so press Win+L when you want it locked. Before, the
  screen went dark and locked on its usual timer.

## 0.86.0

- Claude cards keep their scrollback after you resize them on a busy PC.
  Before, the wheel and the scrollbar could stop working, with only about
  one screen of the conversation left, until the next resize.
- The startup check now covers Muse too and shows its version. A newer Muse
  downloads in the background, so AI Hive's start does not wait for it.
- When Codex's sandbox can't start on the login you picked for reviews, the
  review no longer moves to a login that lacks the reviewer's model. The
  message now says which login failed and how to fix it, also when setting up
  one Codex login undid the setup of another.

## 0.85.0

- Claude cards show a small box beside the context percentage that says
  whether the conversation is still cached. An X in it means your next
  message re-reads all of it and uses more of your limit. Hover it to see
  why, or turn it off with Cache status in Options.
- Opening a workspace takes you back to the agent you last used there,
  instead of the first one.
- Keep the PC awake keeps working after you close the lid or put the PC to
  sleep. Before, the PC could fall asleep on its own afterwards although the
  switch was still on.
- Messages AI Hive types into a Codex agent are sent again. With recent
  Codex versions the text could stay in the input box.
- Ship finished lanes can be clicked right after a /clear: the request goes
  in once the integrator's prompt is ready. The lane chip's menu also stays
  up to date while it is open.
- The question sound rings only for a question that is still waiting for
  you.
- Reviews are more pragmatic: reviewers report only what affects real users,
  findings an agent decided to ignore stay ignored, and later rounds look
  only at what changed.
- Fixed a crash in the part of AI Hive that records when its window hangs.
- Smoother with long Claude conversations: AI Hive reads only what was added
  to them, and no longer in a way that holds up the window.

## 0.84.0

- View changes on a lane chip is a new window that reads like a GitHub pull
  request: a folder tree with a filter, line numbers, syntax colors, the
  changed words marked, and unified or side by side. Search it with Ctrl+F,
  tick files as Viewed, and copy code without the plus and minus signs. It
  also shows files not added to git yet, and one file with a very long
  change no longer hides the files after it.
- Copy diff no longer gives a patch git calls corrupt when the last change
  ends in blank lines.
- Codex agents stopped by their usage limit are flagged and continue by
  themselves again when it resets. Recent Codex versions draw that message
  in a way AI Hive could not read, so it now reads the conversation file.
- Codex agents a usage limit cut off before the PC was turned off are now
  continued at the next launch, as Claude and Gemini agents already were.

## 0.83.2

- No change you will notice in the app: two of AI Hive's own checks no longer
  fail when the PC is busy.

## 0.83.1

- No change you will notice in the app: a recommendation was removed from the
  performance notes in the project's docs.

## 0.83.0

- The integrator now has one list of reviewers. Reviewers on its card and
  Integrator under Reviewers in the workspace header edit the same list, so
  they can no longer disagree. If your integrator had reviewers of its own,
  they become the workspace's Integrator list.
- Changing the Implementers list in the workspace header now applies to
  every lane agent, including those you had given reviewers of their own.
  You can still give one agent others from its card afterwards.
- Delete workspace always asks first. Before, one click deleted a workspace
  at once when none of its agents was running.
- Watching lanes takes less work: when an agent finishes a turn, AI Hive
  checks only that agent's project, and a lane where nothing changed needs
  about half the git calls.
- A git command that times out no longer hides a lane's "Task done" check
  mark until the next commit.

## 0.82.5

- Closing /usage in a Claude card no longer leaves the input box stranded
  high on the card with blank rows below it, or the lines above it doubled in
  the scrollback. Recent Claude Code versions redraw later after a size
  change, and AI Hive now waits for that redraw.

## 0.82.4

- Closing an agent whose lane holds very long file paths, such as an Android
  build leaves behind, now removes the whole lane. Before, Windows refused
  to delete those files and half the folder stayed.
- If a lane is still only partly removed, because another program holds a
  file in it, the notice now says so and says what you can delete. It no
  longer offers to resume the agent in that folder.

## 0.82.3

- When a Claude agent shows you a question or a permission prompt to pick
  from, its "?" no longer goes out because you clicked away from the card.
- A question also lights its "?" when Claude is late writing it to the
  conversation file. Before, AI Hive took such a question for a false alarm
  and never showed the "?".

## 0.82.2

- In a Codex card, the date and time of a finished reply now sits under that
  reply's own "Worked for" line and moves with it when Codex scrolls. Before,
  it stayed on one row of the card, often around the input box, while the
  conversation moved past it.
- A Codex card no longer shows a reply time where no reply ended, such as
  after picking a model in a menu or interrupting a turn.

## 0.82.1

- The New Agent model picker lists Claude's current models: Opus 5.6,
  Sonnet 5.6 and Fable 5.2. The entries called Opus 5.5, Sonnet 5.5 and
  Fable 5.1 already started these newer models once Claude Code was up to
  date; now the names match what runs.
- Opus 5.5, Sonnet 5.5 and Fable 5.1 stay in the picker as entries of their
  own, and each starts exactly that model.
- Opus 5.6 and Sonnet 5.6 can be picked as reviewers, and a Claude reviewer
  you add starts on Opus 5.6. Reviewers you already picked stay as they are.
- Token usage now counts the cost of Opus 5.6 and Sonnet 5.6.

## 0.82.0

- An agent that Free up RAM put to sleep now stays asleep until you wake it,
  even after you close and reopen AI Hive or turn Sleep inactive agents off.
  Before, turning either Free up RAM switch off made every sleeping agent
  resume at the next start. As before, Ship finished lanes, a message you
  scheduled and a review waiting on a usage limit still wake the agent they
  are for.
- "Keep them asleep at startup" in Options is now called "Sleep inactive at
  startup". It decides only whether agents that were still running, but
  inactive, start asleep.

## 0.81.2

- Agent cards draw much faster: a card now redraws only the rows that
  changed instead of its whole screen each time, so typing, scrolling and
  watching several busy agents at once takes less work.
- Opening AI Hive with many agents is faster, and so is adding or closing an
  agent or workspace: only the cards that changed are laid out again.
- Checking agents for background commands no longer makes the window stutter
  when Windows is slow to answer.

## 0.81.1

- The workspace Reviewers window now says when an agent runs reviewers of
  its own instead of the list you are editing, and names them, including
  the integrator. The Reviewers button's tooltip names the integrator's
  own reviewers too.

## 0.81.0

- The New Agent dialog has a "Make this the default for new agents" box.
  Tick it and every new agent opens on the type, model, effort and mode
  you picked instead of Claude on Opus 5.5 at High.
- The agent type list shows the providers' real logos for Claude, OpenAI,
  Gemini, Grok and Meta instead of look-alikes.
- "Check for CLI updates at start-up" in Options now updates Codex and
  Grok too, and checks every CLI at the same time, so startup waits only
  for the slowest one.

## 0.80.1

- No change you will notice in the app: a new check makes sure a lane that
  already shipped can take new work and ship it again the usual way.

## 0.80.0

- Token usage says it is reading your transcripts while it counts, with a
  moving bar, instead of showing zeros until the numbers arrive. If the
  read fails, the page says so and Refresh tries again.
- Accounts and Integrations shows a "Checking your logins and usage"
  notice while it asks each provider, so a window still waiting no longer
  looks empty. The name is now written with a capital I everywhere.

## 0.79.6

- A card shows its agent has stopped as soon as it exits or you kill it,
  instead of up to several seconds later.

## 0.79.5

- No change you will notice in the app: the rest of AI Hive's test suite
  was tidied area by area, with checks that drive the app the way you do.

## 0.79.4

- No change you will notice in the app: AI Hive's own test suite was tidied,
  with fewer, broader checks that cover the same behavior.

## 0.79.3

- Lane chips refresh with fewer git calls per lane, so a workspace with
  many lanes puts less load on the machine while AI Hive watches them.

## 0.79.2

- A program that floods its card with unusual color codes no longer
  leaves AI Hive holding extra memory after the card closes.

## 0.79.1

- Agent cards keep up with busy terminals: output is processed about
  twice as fast, so long Claude replies and big redraws no longer freeze
  the window for a moment.

## 0.79.0

- Accounts and integrations shows each login as a card with its plan and
  a meter per usage window, in the colour of that AI's usage pill, with a
  mark for an even pace and the time until it resets. Its Show usage left
  is the same switch as the one in Options.
- New Token usage window, from Accounts and integrations: reads Claude
  Code's and Codex's own transcripts for the last 7, 30 or 90 days and
  shows a daily chart of cost or tokens, the tokens processed, cached and
  written, and a breakdown by model, effort or day, with what it would
  cost at API list prices.

## 0.78.0

- A lane chip's menu has View changes: what the lane changed, file by
  file, as a diff, its commits first and then anything not committed yet.
- A merged lane's chip is now purple, so it no longer looks like a done
  lane's green.

## 0.77.0

- New Agent and Reviewers grey out the models a login's plan does not
  offer (Codex's per-plan list, Fable on Claude Pro, Gemini's list), so
  you can no longer pick a model that would fail to start.
- Each type in New Agent's Type list shows its provider's icon.

## 0.76.3

- A Muse agent in its own lane now follows the project's CLAUDE.md too.
  Muse reads only the lane rules file AI Hive writes, so AI Hive copies
  the project rules into it, fresh each time it writes the file.

## 0.76.2

- A Grok week you have not used yet shows 0% with its reset time,
  instead of an unread pill.
- The usage of an AI you have no agent of, in any workspace, and no lane
  reviewer on, is checked every 30 minutes instead of every 6. Its pill is
  still read at launch, and retried every 6 minutes until it reads.
- Reviews on a Codex login whose sandbox was never set up (each extra
  login needs it once) run on the agent's own login instead, and the
  review says how to set that login up. Before, every command the
  reviewer tried failed and the review still counted.

## 0.76.1

- Picking another login on a usage pill now moves everything that reads
  it: the pill shows that login's usage, reviews by that AI (Claude or
  Codex) run on it, and the model lists in New Agent and Reviewers show
  what its plan offers.

## 0.76.0

- New Agent can open a plain terminal: Terminal opens your own PowerShell,
  profile and all, as a card in the workspace, and Terminal (Admin) opens
  an elevated one through gsudo or Windows sudo.
- Right-click a usage pill to pick which login new agents of that AI start
  on, with each login's usage beside it. Running agents stay where they
  are.
- A file path or link that wraps onto the next row in a narrow card stays
  clickable: both rows underline, and a Ctrl+click on either row opens the
  whole link.
- A path on a sleeping network drive no longer freezes the window while
  AI Hive checks whether it is a link. The check runs in the background
  and the path underlines once the answer arrives.
- Slow moments in session.log now name what the app was busy with, and
  tools/perf_summary.py sums them up, so freezes are easier to track down.

## 0.75.0

- Gemini agents run only on Google's Antigravity CLI (agy). An agent no
  longer launches the old npm `gemini` CLI by mistake when agy is off the
  PATH, and New Agent shows how to install agy when it is missing.
- The percent inside a compact usage ring is bigger and easier to read.
- The icons in a card's hover tray now match the Options panel's icons.
- A narrow workspace header trims button padding before it drops labels,
  and the folder, terminal and trash icons beside the path are larger.

## 0.74.2

- The install guide in the README now works on a brand-new Windows PC when an agent follows it: it handles the Microsoft Store Python stub and a stale PATH, warns about the large download, and includes a desktop shortcut with the AI Hive icon.

## 0.74.1

- The Muse usage pill keeps showing the weekly number after Muse's short
  window rolls over, instead of dropping to 0% until your next prompt.
  Its tooltip says when that number was read, and the Accounts dialog
  marks it as the last known reading.

## 0.74.0

- An agent that runs out of usage now moves by itself to another login
  of the same AI that still has room, with the same model (or the
  strongest that login offers) and the same effort, then carries on. The
  card says where it went and why. It never moves while you are typing in
  the card. Turn it off in Accounts and integrations to be asked first.
  Retrying a review that ran out of usage on another login is now on by
  default.
- The Accounts dialog is redesigned: each AI has its own panel with Add
  account in its header, usage turns yellow at 75% and red at 90%, and
  the buttons name the account they act on and only show when they
  apply.
- The Options panel's switches all lead with the same kind of icon,
  instead of a mix of colour emoji and thin symbols.
- New Agent's OK works right away after AI Hive starts, without waiting
  for the conversation list to load.

## 0.73.0

- When an agent runs out of usage, AI Hive offers to move it to another
  login of the same AI that still has room, with the same model or the
  strongest one that login offers. It carries on in its own conversation.
  Codex cut-offs are now caught too, with the hourglass and
  auto-continue. In Accounts and integrations you can have it move back
  by itself once its own login resets, and have a review that ran out of
  usage try the AI's other logins.
- A lane's Task done is now checked: AI Hive confirms a finished review
  saw exactly the flagged files against the lane's base. A flag it can't
  confirm shows a check mark with a question mark, says why in its
  tooltip, and holds Auto-ship.
- Muse agents can work in a lane of their own, with the lane rules
  waiting for them in the lane.
- Ctrl+Shift+J jumps to the next agent that needs you, in any
  workspace. Press it again for the one after that.

## 0.72.0

- More than one account per AI: Options > Accounts and integrations shows
  which AI CLIs are installed and signed in, with each login's plan and
  usage. Add a second Claude, Codex, Grok or Muse login, pick it in New
  Agent, or move running agents onto it when a limit runs low; each agent
  keeps its own conversation and nothing gets logged out.
- An expired Grok sign-in now renews by itself: when no Grok agent is
  running, AI Hive has Grok refresh it in the background at most once an
  hour, so the Grok pill keeps its number.
- Several Muse agents started at once in one folder now each keep their
  own conversation, instead of two cards picking up the same one.

## 0.71.0

- Muse Code by Meta is now an agent you can pick in New Agent. Its cards
  reopen the same conversation after a restart, show its first prompt and
  model in the header, and its usage gets a pill in the top bar.
- Options > Compact usage pills shrinks each usage pill to its percent,
  window and countdown, for a small screen.
- An expired Grok sign-in now says so on the Grok pill and tells you to
  start a Grok agent to renew it, instead of asking for a click that
  couldn't help.
- Auto-ship on the integrator's lane chip: turn it on, hand out tasks and
  walk away. Once every lane is done, or just the lanes you picked, and
  stays done for a minute, the integrator is asked to ship them. It is
  off until you turn it on.
- A review stopped by a reviewer's usage limit now runs again by itself
  once that limit resets (with Resume on limit reset on).
- Remote control in a Claude or Gemini card's menu hands that
  conversation to your phone or browser while the card keeps running.
- The workspace header has a button that opens a Windows Terminal in the
  workspace folder, and a + New Agent button.

## 0.70.0

- New Agent now starts Claude on Opus 5.5 at High effort instead of the
  CLI's default. Default is still one pick away, a resumed conversation
  keeps the model it was saved with, and Ctrl+Shift+T repeats your pick.
- A file path with spaces in it (an absolute path, or one like
  "docs/My Notes.md") is now one clickable link in a card, and clicking
  anywhere on it opens the whole path.
- The Reviewers dialog is easier to read: each list has its own panel
  with column labels, a card picks between the workspace's list and its
  own with two options, and a locked list looks grayed out. Long lists
  scroll so Save stays on screen, and the mouse wheel scrolls the dialog
  instead of changing a picker you didn't click.

## 0.69.0

- Several agents can now work in one lane. In New Agent, pick an existing
  lane under Share lane, or on a card without a lane click Restart in
  another agent's lane. They commit, review and mark Task done there as
  usual, the lane counts once everywhere, and it is removed only when the
  last of its agents closes. The integrator's lane is never shared.

## 0.68.0

- You pick who reviews your agents' work. The Reviewers button in a
  workspace's header (also in New Workspace) sets one list for
  implementers and one for the integrator, and a card can have its own
  from its tray button or lane chip menu. GPT-6.2-Sol at high effort is
  the default. A change applies at the agent's next review, with no
  restart.
- A lane chip now says "merged" once its work has shipped, instead of
  going blank like a lane that never did anything. Its tooltip names the
  commit, and the Activity panel shows it too.

## 0.67.1

- The Grok model menu in New Agent now lists the models your grok offers,
  such as Grok 4.7, Grok 4.7 Fast, Grok 4.6 and Grok 4.5, instead of the
  old grok-build. It reads grok's own model list, so new models show up
  without an AI Hive update.

## 0.67.0

- Grok usage pills show how much of your Grok plan's allowance is used
  and when it resets, the same way the Claude, Gemini and GPT pills do.
  A plan with pay-as-you-go gets a second pill for that cap.
- Each Grok card now keeps its own conversation, like Claude cards, so
  two Grok agents in one folder never swap chats. A Grok card from before
  this update resumes its folder's latest chat once more and is pinned to
  it from then on.
- Grok card headers show the chat title, model, reasoning effort,
  auto-approve state and how much context is in use.
- Grok agents can work in their own lane: tick Own lane in the New Agent
  dialog, or use Restart in own lane. Claude Opus 5.5 reviews a Grok
  lane's work before it is marked done.

## 0.66.1

- Gemini usage pills now follow the windows your Gemini plan reports. A
  plan with only a weekly limit shows one weekly pill instead of the same
  number twice, and the 5 hour pill and its menu entry appear only when
  the plan has a 5 hour limit.

## 0.66.0

- Gemini agents can work in their own lane like Claude and Codex agents:
  tick Own lane in the New Agent dialog, press Ctrl+Shift+T, or use
  Restart in own lane on the card. Claude Opus 5.5 reviews a Gemini lane's
  work before it is marked Task done.
- Ctrl+Shift+Tab now switches to the next workspace, top to bottom, and
  wraps back to the first. Ctrl+Tab still steps through the agents.

## 0.65.0

- The New Agent dialog's Gemini model list matches what agy offers today
  (Gemini 4 Hydrogen, Gemini 3.8 Flash and the rest). Models your signed-in
  plan doesn't include are greyed out at the bottom and say so.
- A Codex card's header shows the conversation's title from Codex's resume
  list, including a name you gave it, instead of your first prompt.
- Copying a Codex reply joins lines that only wrapped because the card was
  narrow, so pasted text reads as the paragraphs Codex wrote.

## 0.64.1

- A lane chip's menu has Copy branch name, which puts the lane's branch
  name on the clipboard.

## 0.64.0

- A workspace whose folder is missing at startup (a late drive, an offline
  share, a renamed folder) no longer moves to your home folder. Its agents
  wait with a note saying why, and start when you start them once the
  folder is back.
- An agent in a lane checks that its lane really is that lane before it
  starts, and a missing lane folder is repaired in place.
- Workspace sync and lane refresh no longer overwrite your gitignored local
  files (editor settings and the like). They stop and name the file.
- Removing a lane and a failed clone never delete files that were not
  theirs.
- A scheduled message that came due while the PC slept is marked missed
  instead of being sent hours late. Only one scheduled message goes into an
  agent at a time, and it counts as sent only once its Enter went in.
- Two Grok cards in one folder no longer reopen the same conversation: the
  first resumes it and the others start fresh.
  Gemini cards no longer pick up another card's conversation either.
- If Windows refuses to put an agent's processes under AI Hive's control,
  the card says so instead of failing quietly.

## 0.63.1

- Agents no longer go round and round on GPT-6.2-Sol reviews. They treat
  Sol's findings as suggestions, fix the ones that matter, and mark work
  Task done once nothing left is worth fixing, listing what they skipped.

## 0.63.0

- Codex agents can have their own lane now: tick Own lane in the New Agent
  dialog, or let the workspace's Lanes switch tick it for you.
- A Codex agent in a lane follows the same steps as a Claude one before it
  marks work Task done, with the review going the other way: Claude Opus
  5.5 reviews its work at high effort, as GPT-6.2-Sol reviews Claude's.
- When you ship a batch that includes a Codex lane, the integrator also gets
  an Opus review of the pull request before it merges.

## 0.62.0

- The model list for a new Codex agent now shows the models your Codex CLI
  offers (GPT-6.2-Sol, GPT-6.2-Astra and the rest), in Codex's own order,
  instead of an outdated built-in list.
- A second GPT usage pill can show your ChatGPT account's other usage
  window (for example the weekly one), named after the window it reports.
  Turn it on or off from the usage tracker menu like the others.

## 0.61.0

- A damaged or hand-edited session file no longer stops AI Hive from
  opening. The bad file is kept as session.json.bak, your previous save is
  restored with a notice, and that copy is also kept as
  session.json.1.keep so later saves can't replace it.
- Any error while AI Hive starts now shows a message naming the log file
  with the details, instead of AI Hive silently not opening. A missing
  Python package comes with the pip command that installs it.
- If installing an update's Python packages fails or is cut off, the next
  launch offers to install them before it loads the new code.
- An update never overwrites a local file it would start tracking, even a
  gitignored one. It names the file instead.
- The update dialog installs exactly the version its check showed.

## 0.60.7

- Code reviews now use GPT-6.2-Sol at high effort instead of GPT-6-Luna.
  Lane agents get it before they mark work Task done, and the integrator
  gets it on every pull request before it merges.

## 0.60.6

- Clicking a link that ends a sentence, like "it's live at
  https://example.app.", no longer opens the address with the period
  stuck on the end.
- Win+V (clipboard history) and Win+. (emoji) now open right under the
  cursor in a terminal card, instead of in the corner of the screen.

## 0.60.5

- Ship finished lanes no longer fails with "could not clear the text"
  when Claude shows its faint guess at your next prompt in the integrator's
  box. AI Hive treats that guess as an empty box and types the request
  over it.

## 0.60.4

- Agents in their own lane are also told to run their Codex review with
  nothing before or after it, no cd in front and no pipe behind, since
  Claude Code's auto mode blocked those too.

## 0.60.3

- Agents in their own lane are told to run their Codex review as a
  command of its own, so Claude Code's auto mode no longer blocks it when
  they would have chained it after a commit or a test run.

## 0.60.2

- A new agent whose Claude asks whether you trust its folder (every new
  lane does) shows that question right away instead of hiding it behind
  the starting loader for about 25 seconds.
- Agents in their own lane can run the Codex review they do before
  flagging their work as done, without Claude Code's auto mode blocking
  it.

## 0.60.1

- New Workspace's GitHub page can clone into a folder that doesn't exist
  yet: type its full path in Clone into and the button becomes Create
  folder and workspace. If the clone fails, AI Hive removes the empty
  folders it made.

## 0.60.0

- New Workspace can make the project folder for you: type the full path
  of a folder that doesn't exist yet and the button becomes Create folder
  and workspace. AI Hive creates the folder, and any missing folders
  above it, then opens the workspace there.

## 0.59.0

- Ctrl+Shift+T opens a new agent in the active workspace set up exactly
  like the last one you opened (kind, model, effort, mode, command, extra
  arguments and the Own lane tick), with the next free name and a fresh
  conversation, without the dialog. Before your first agent it opens the
  dialog. Ctrl+T still opens the dialog.
- The Add category button in the sidebar header is now a stacked folders
  icon, and the header icons are a little bigger.

## 0.58.0

- A workspace whose folder is not connected to GitHub shows Connect to
  repo in its header. Paste the repository's address and AI Hive checks
  that your git account can reach it, then sets the folder up (running
  git init first if needed). A private repository you can't read is
  refused and the folder is left as it was.
- Sync with GitHub now checks only workspaces connected to a repository.
  The others are listed as Not connected in the results window, each with
  a Connect button that connects the folder and then syncs it alone, so a
  new folder can pick up the repository's default branch in one step.
- The buttons at the top of the workspace list are now matching icons,
  the sync button a cloud whose arrows turn while it works, and the header
  fits narrow sidebars without clipping the title.
- A lane that merged another lane's finished work no longer shows as done
  itself. Only the lane's own Task done flag turns its chip green, so Ship
  finished lanes offers only lanes that really are finished.
- The Activity panel's task box shows each agent's conversation title, as
  the board does, and still takes a typed task for an agent without one.

## 0.57.1

- The Sync with GitHub results window is easier to read. Workspaces that
  need you come first, in red, then what was updated, what was not synced
  and why, and a single line of the workspaces already up to date. Each
  workspace has its own row with the reason underneath, branch names stand
  out, and Copy puts the whole report on the clipboard.

## 0.57.0

- A new sync button at the top of the workspace list brings every
  workspace's folder up to date with GitHub in one click, so after pushing
  from one computer you don't have to ask an agent in each workspace on the
  other to pull. A notice over each workspace says it is updating its code,
  then turns green with what it pulled. It only moves a branch forward:
  local commits, branches that track nothing (agent lanes included) and
  local changes to files GitHub also changed are left alone, and a list
  says what happened where.
- Options > Automation > Sync workspaces with GitHub at launch (off by
  default) runs that sync by itself once per launch, only after every
  restored agent is back and AI Hive has finished opening, so the launch
  never waits for it. Only a workspace it updates shows the notice.
- An emoji drawn with an emoji style selector, such as the crossed swords
  in Claude's agent view, no longer pushes the rest of a card's rows one
  column to the right. AI Hive now measures such emoji the way the Windows
  console does. This version needs one new Python package, so the update
  button installs it.

## 0.56.11

- Copying or cutting the text you typed into an agent's input box no longer
  pastes Claude's "> " prompt sign in front of it, and lines below the first
  no longer come out indented.

## 0.56.10

- Free up RAM no longer ends a background agent. These run inside Claude
  with no process of their own, so nothing showed they were working. AI
  Hive now reads Claude's own record of them, and one waiting out a plan
  limit stays safe too.
- Free up RAM no longer cancels a Claude cron job or a `/loop` wakeup.
  Claude keeps those in memory only, so a sleep lost them for good. The
  agent now stays awake until they fire or expire.
- An agent no longer stays awake for good, or shows the gear, because an
  MCP server came up late or got replaced. The gear's kill menu no longer
  offers that server either. A process started through a shell still counts
  as a command, since AI Hive can't tell it from one.
- Whatever keeps an agent past its idle hours awake now leaves one
  `SLEEP-HOLD` line in session.log saying why.

## 0.56.9

- Free up RAM no longer ends a command an agent is waiting on. For a few
  seconds after an agent printed anything, like the recap Claude shows
  when you come back to it, a running background shell didn't count, and
  a sleep landing in that gap stopped the shell with the agent. AI Hive
  now looks at the agent's actual processes right before a sleep, and
  waits two minutes after a command ends so the agent can act on it.

## 0.56.8

- An agent asleep to free memory, or one you stopped, no longer turns its
  workspace's count badge red. Stopping it ended with exit code 1 and AI
  Hive read that as an error. The card now says "[stopped]". Red is back
  to meaning an agent crashed or quit on its own with an error.
- A workspace where no agent is running shows a grey count badge instead
  of green, whether its agents are asleep, stopped or not started yet.
  Green now always means at least one agent is running. The row and rail
  tooltips count the sleeping agents.

## 0.56.7

- A lane whose agent flagged its work with an empty "Task done" commit no
  longer loses its check mark, and drops out of Ship finished lanes, once
  another lane's work ships. It stays flagged until its own work is in
  main.
- A card no longer shows a "?" when nothing asked you anything. Claude's
  prompt suggestion runs in the background and its question to itself
  looked like a sub-agent's. AI Hive now lights the "?" for a sub-agent
  only once its question shows up in that sub-agent's transcript.
- Running AI Hive's tests no longer breaks the agents of the AI Hive you
  have open. The tests used to overwrite and then delete its MCP config,
  and each agent's next /clear failed with "MCP config file not found".

## 0.56.6

- Ship finished lanes clears whatever unsent text sits in the integrator's
  input box before it types the ship request. Before, the request was
  added after the leftover text and the two went to Claude as one message.
  The confirm dialog says when there is text it will replace, so Cancel
  can still keep it, and Ctrl+Z in the card brings it back afterwards.
  A draft taller than about a third of the card comes back only in part.
- If you type into the integrator while AI Hive clears its box, a
  scheduled message comes due, the integrator restarts, or the box can't
  be cleared, nothing is sent and AI Hive tells you why.

## 0.56.5

- A Claude reply no longer shows up two or three times over in a card.
  AI Hive's repaint used to shrink the card by one column, and Claude's
  redraw at the narrower width pushed a copy of the top row into the
  scrollback each time. The repaint now shrinks it by a row instead.
- Closing Claude's '/' or '@' menu no longer leaves about 15 repeated rows
  above the prompt.
- If doubled rows still reach a card, AI Hive writes a RENDER-DUP line to
  session.log and saves the raw terminal output under render_dumps, so
  the next report comes with something to replay.

## 0.56.4

- Ctrl+Z and Ctrl+Y in a card's input box restore the earlier text even
  while Claude's '@' file list is open. Before, the old prompt stayed and
  the restored text was added after it.
- Undoing back to an empty prompt leaves it empty. It used to type in
  Claude's grey "Try ..." hint as if you had written it, and Schedule
  (Ctrl+Shift+Enter) on an empty prompt filled in that hint too.
- Double-clicking the first word you typed selects just that word, not
  the prompt arrow in front of it.

## 0.56.3

- Characters typed with AltGr, like '@' or '{' on a Hungarian or German
  keyboard, reach Claude as those characters. They used to arrive as an
  Alt key combination, so the '@' never showed up in the prompt.
- Pasting with Ctrl+V or the right-click menu replaces text you selected
  in the input box, the same way typing over it does.
- After Ctrl+A, typing, pasting or Backspace empties the whole prompt,
  every line of it, even while Claude's '@' file list is open. Typing
  used to leave the old prompt in place and drop the key.

## 0.56.2

- Free up RAM puts an idle agent to sleep on time again. Switching to a
  card, a workspace or another app used to count as activity and restart
  its idle clock, so an agent you only looked at never slept. Now only a
  key you type, a reply it gives or a start counts, and clicking away from
  a sleeping card no longer wakes it.
- Typing over text you selected in a card's input box replaces it, the
  way Backspace already deleted it. Before, the character went in at the
  caret and the selection stayed.

## 0.56.1

- Internal: the Claude model picker's labels and the per-model effort
  lookup read the model table through one function, and the Antigravity
  settings use the same cached reader as Claude's. No change to the app.

## 0.56.0

- Options > Automation > Keep the PC awake (off by default) stops Windows
  from going to sleep on its idle timer while AI Hive is open, so agents
  keep working overnight. The screen still turns off and locks.
- A sleeping agent's card shows Claude's last recap under the
  conversation's summary, when no work came after it.
- Ship finished lanes works on an integrator that is asleep: AI Hive
  resumes its conversation and types the request once it is ready. A
  scheduled message that comes due on a sleeping agent wakes it too,
  instead of being missed. Lane agents stay asleep through a ship.
- A new Claude card names the model and permission mode Claude really
  starts on, such as "Opus 5.5" and auto, instead of "Opus" and manual.
  In New Agent, the effort Default follows the model you pick, the mode
  Default names the mode Claude starts in, and a new Manual entry asks
  before each action. An agent set to ask before each action reopens
  that way instead of in auto mode.
- Clicking in Claude's input box after a collapsed paste such as
  "[Pasted text #1 +4 lines]" puts the caret where you clicked, and
  deleting a selection across one no longer eats the text before it.
- An empty Claude input box no longer counts as an unsent draft, so idle
  Claude agents fall asleep again.

## 0.55.1

- The Options panel lays its settings out in two columns, so the whole
  panel fits on a 1080p laptop screen. A window too short for it scrolls
  the panel, and one too narrow for two columns stacks them.
- The Options panel's labels and buttons use the same 13px text as the
  rest of the window instead of a smaller, blurrier size.
- The detected Claude Code install method moved from a caption in the
  Options panel to the tooltip of its Manage button.

## 0.55.0

- The New Workspace dialog has a Lanes box. Tick it and the workspace
  starts with Lanes on, so the first Claude agent you add gets its own
  lane and you can make it the integrator right away. It needs a git
  repository, and a GitHub clone always is one.
- In New Workspace, an existing folder no longer leaves an empty gap
  sized for the GitHub fields.

## 0.54.1

- A program a Claude agent starts through Git Bash, like a dev server,
  now ends when you stop or close the agent, or when it goes to sleep.
  Before, it kept running on its own, and the gear on the card never
  showed it.
- A background command an agent starts in its first 16 seconds now
  lights the gear, so sleep leaves that agent awake instead of ending
  the command.
- The time an agent was last active is saved as soon as it changes, not
  up to 20 seconds later.

## 0.54.0

- New in Options: Free up RAM. Sleep inactive agents stops an agent
  that has been idle for an hour, or for up to 24 hours if you set it,
  so its memory goes back to Windows. Its card turns black with the
  conversation's summary, its dot in the sidebar turns gray, and a click
  resumes the same conversation. An agent that is working, asking you
  something, running a command or holding a prompt you haven't sent is
  never put to sleep. It is off until you turn it on.
- Keep them asleep at startup, on as soon as you turn sleep on, leaves
  agents that were asleep or idle that long asleep when AI Hive opens
  instead of starting them all. Turn it off and every agent resumes at startup, as
  before.

## 0.53.2

- The context badge on a Claude card drops as soon as the conversation
  compacts, instead of showing the old, full reading until the next
  turn.

## 0.53.1

- Copying text from a Claude agent's window keeps a wrapped paragraph as
  one line, so a reply or prompt pastes the way Claude wrote it instead
  of breaking at every row. Tool output still keeps every line.

## 0.53.0

- Restart to update now restarts AI Hive for you. It saves, closes and
  opens the app again. If agents are still working, waiting on you or
  running a command, it lists them first: Restart now interrupts them,
  Wait keeps them running and the button counts down what is left. The
  update dialog has a Restart now button too.
- Shift+Arrow, Home and End grow a selection you made in an agent's
  history where it is, instead of jumping back to the live screen.
- The sidebar no longer leaves the gold name on a workspace you just
  switched away from.

## 0.52.0

- Dragging a selection past the top or bottom of an agent's window now
  scrolls through its history and keeps selecting, faster the further
  past the edge you hold the pointer. The selection also stays on its
  text when you scroll with the wheel or the scrollbar.
- Menus and dropdown lists open at once instead of fading or sliding in.

## 0.51.0

- Bold word starts is now called Bionic reading, and its tooltip explains
  how a bold start helps some readers keep their place in a line.
- Boldness is now called Contrast, and Options shows it only while Bionic
  reading is on.
- With Bionic reading on, the line you are typing no longer turns bold
  when its text fills a row and the caret moves to the row below.

## 0.50.0

- Changing the terminal font or letter spacing no longer flickers through
  the old screen in the new font. Each terminal on screen shows "applying
  the new font" until the agent has redrawn, at most 3 seconds.
- Options > Terminal font ends with "Load a custom font...". It takes
  .ttf, .otf and .ttc files, explains why it refused anything else, and
  keeps the font across restarts.
- Bold word starts has a Boldness setting from 1 to 5 under the switch.
  Level 1 is the old plain bold, level 2 draws a heavier bold, and levels
  3 to 5 also fade the rest of each word. It starts at 3, and each
  terminal font remembers its own level.
- Dropdowns open below their box instead of covering it.
- The New Agent dialog keeps one width while its conversation list loads.
  Long conversation previews are cut short in the list and show in full
  in their tooltip.

## 0.49.0

- Options > Appearance has a Terminal font picker and Letter spacing for
  the agent terminals. Pick Cascadia Mono, JetBrains Mono NL, IBM Plex
  Mono, Atkinson Hyperlegible Mono or OpenDyslexic Mono, or Theme font for
  the skin's own (Share Tech Mono in Adeptus Mechanicus). Default keeps
  Consolas, so nothing changes until you pick. Letter spacing adds 0 to 3
  px between letters, and box-drawing lines stay solid at any spacing.
- A new Bold word starts switch in Options > Appearance draws the first
  half of each word in bold in every terminal. Code, paths, links and the
  line you are typing keep their regular weight. It starts off.
- The New Agent model list matches Claude's own /model menu, older models
  included (Opus 4.8, Sonnet 4.6 and the rest). The "[1m]" entries are
  gone: Opus, Sonnet and Fable already run with a 1M context window.
  Agents saved on one still launch as before.
- The Default model and effort entries in New Agent say what Claude will
  run, for example "Default (high, saved by /effort)". Default uses the
  last pick /model or /effort saved in any terminal, which looked like
  the previous agent's settings carrying over.
- Answering one of Claude's question forms puts a dot on the terminal
  scrollbar, a yellower shade of your prompt dots, so you can scroll back
  to what you answered.

## 0.48.1

- An agent you closed before typing anything to it comes back as a fresh
  session. It used to show "No conversation found with session ID" above
  its prompt, and in a folder with other conversations it could come back
  holding another agent's chat.
- When the window stops responding for 3 seconds or more, AI Hive writes
  where it was stuck to hang.log, next to your session file. The next
  launch moves it to hang.log.1, so a freeze you had to close AI Hive in
  keeps its record. Attach both to a report of a freeze.

## 0.48.0

- At launch AI Hive starts the agents of the workspace it opens on first.
  Agents in your other workspaces wait until those have their prompt, then
  start two at a time, and opening one of those workspaces starts its
  waiting agents straight away. Starting all of them together used to
  freeze the window for up to 1.2 s while the agents in front of you
  loaded. A card still waiting shows its loader, and closing AI Hive
  before it starts brings it back next launch.

## 0.47.0

- Opening AI Hive no longer waits on GitHub. It used to fetch and install
  updates before showing a window, which took about a second on every
  launch. Now a new Options switch, Update AI Hive in the background (on
  by default), checks a minute after the window opens and then every hour.
  It installs a newer version while you work, the button by the version
  number reads "Restart to update", and the next launch runs it. An update
  that needs new Python packages waits for your click, and so does a
  folder that is off `main` or has local changes. Switched off, only the
  button checks.
- The launch no longer copies your agents' conversations or scans them
  for plan-limit stops on the window's thread. Both run in the background
  while the window builds, which took about 0.6 s of freezing off the
  launch. Agents still wait for the backup copy before they start.

## 0.46.1

- The New Agent dialog opens without waiting for its list of past
  conversations. The list loads in the background while the resume picker
  says "Loading conversations", and OK stays off for a Claude agent until
  it arrives, so Enter can't start a fresh conversation you meant to
  resume. Over a folder with 131 conversations, the first opening went
  from about 400 ms to about 80 ms.

## 0.46.0

- AI Hive opens much faster when you have many workspaces and agents. The
  saved theme and console font now apply before the window is built,
  instead of restyling every widget and redrawing every terminal after it,
  and the sidebar builds once instead of once per workspace. On a copy of
  a 15 workspace, 18 agent session, building the window went from 14 to
  18 seconds down to 2 to 3.
- A new agent starts at its card's real size. It used to start at 100
  columns by 30 rows and redraw when the card's size caught up, and a
  conversation resumed from the New Agent dialog stayed wrapped at 100
  columns in the scrollback.
- Each launch writes a `PERF startup` line to session.log with how long
  every step took, and a `PERF stall` line whenever the window freezes for
  more than 150 ms, naming the terminal output or redraw behind it. Nothing
  changes on screen.
- Claude's install is looked up once per launch instead of once per agent,
  and the tooltip handler starts after the window appears, which trims a
  little more off the launch.

## 0.45.3

- The Adeptus Mechanicus theme has a new aquila crest: a double-headed
  eagle in phosphor green on a dark glass plate with a green edge. The old
  grey crest was hard to make out. The new one stays sharp at 150%
  display scaling.

## 0.45.2

- A Claude card taller than 48 rows keeps its scrollback when the card
  changes size. It used to lose everything above the last screenful, in
  resumed conversations and open ones alike, so the scrollbar went away
  and the mouse wheel did nothing.

## 0.45.1

- A long Claude reply no longer shows up two or three times over in a
  card's scrollback. When Claude redraws a reply taller than the card
  (after the idle recap, closing Ctrl+O, or coming back to the
  terminal), the rows that scrolled off a second time are copies, and
  AI Hive now drops them.

## 0.45.0

- Ctrl+F in a terminal opens a find box in its top right corner, like
  Chrome's page search. It searches the agent's whole history as you
  type, ignoring case, paints every match yellow and the current one
  orange, shows how many there are and marks each one on the scrollbar.
  Enter or F3 goes to the next match, Shift+Enter or Shift+F3 to the
  previous one, and Esc closes the box. Text you selected becomes the
  search. A phrase the agent wrapped onto two rows is not found. In a
  full-screen program such as less or vim, Ctrl+F still goes to the
  program.
- A mouse wheel over a terminal's scrollbar reaches an agent that tracks
  the mouse at the spot under the pointer. It used to reach it at the
  terminal's left edge.

## 0.44.3

- In the Illuminated Manuscript and Adeptus Mechanicus themes, the top
  bar's buttons and pills sit in the middle of the header. They used to
  sit closer to its bottom edge.
- The Adeptus Mechanicus aquila plaque is smaller and stays on the top
  border, so it no longer hangs over the usage pills.

## 0.44.2

- The + that picks which usage pills to show sits in the middle of its
  square. It used to sit low and to one side.
- The sidebar collapse and expand button in the top bar is bigger, so
  its panel and arrow are easier to make out.

## 0.44.1

- The usage pills say "checking..." at launch instead of "unreadable"
  when the Claude login expired during a long break. AI Hive checks again
  every 2 seconds and fills the pill in as soon as the first Claude agent
  renews the login, instead of waiting up to 6 minutes.
- The gear on an agent card no longer lights up from launch on for nearly
  every agent. It counted AI Hive's own activity log helper, which Claude
  starts a little later, as a background process.
- With a terminal focused, the Win+V clipboard panel and the Win+. emoji
  panel now take the arrow keys, Enter and Esc. Before, those keys went to
  the agent and the panel couldn't be driven or closed from the keyboard.
  An emoji picked in the panel is typed into the agent. The panels open
  at the terminal's cursor, and a Japanese, Chinese or Korean input method
  works in a terminal, showing what you compose at the cursor until you
  commit it.

## 0.44.0

- Ctrl+Tab moves to the next agent in the workspace, left to right along
  a row and then down to the next row, wrapping back to the first.
  Ctrl+Shift+Tab goes the other way. If an agent is maximized, the next
  one takes its place.
- Options > Help > Keyboard shortcuts lists every shortcut AI Hive has.
- The button at the top left that hides the sidebar now shows which way
  it will go: an arrow pointing left while the sidebar is open, right
  while it is hidden. Its tooltip names the action and the shortcut.
- Fullscreen (F11) no longer leaves a thin strip of wallpaper at the
  window's edges, and neither does the maximized window you return to.

## 0.43.3

- Hovering a category in the sidebar now shows plainly which one the
  pointer is on: the header gets a visible tint, its arrow lights up in
  the accent colour and its count brightens. The category's outline
  stays visible under the tint instead of disappearing.
- An agent no longer shows a "?" when it hasn't asked anything. Claude
  sometimes signals a question it never asks, and the "?" then stayed
  lit on an agent that was done. AI Hive now waits until the question is
  actually in the conversation before it shows the "?".

## 0.43.2

- A narrow card header no longer cuts its chips off mid-word, such as
  "Opus 5.5 · high ·" or "10% of 1". As the card narrows, the header
  drops whole words in a fixed order: the task summary shrinks to a
  clipboard icon, then the word integrator goes, then the model's mode and effort,
  then the " of 1M" of the context badge, then the lane counts.

## 0.43.1

- A crowded card header no longer shortens the integrator's lane chip to
  "int...tor". The chip drops whole words instead, the word integrator
  first since its icon already says it, then the counts. The chip's
  tooltip still lists the role and every count.

## 0.43.0

- Giving an agent its own lane, from the New Agent dialog or Restart in
  own lane, now turns the workspace's Lanes toggle on, so the header no
  longer says Lanes is off beside a laned card.
- Make integrator works on an agent without a lane once the workspace has
  a lane. After you confirm, the agent restarts in its own lane in a new
  conversation and becomes the integrator.
- The + that brings back closed usage readouts is now a square button with
  the same bold + as the add workspace button.

## 0.42.1

- After a usage limit, Claude Code's own "continuing automatically" gets
  to go first. AI Hive used to type Continue a few seconds after the
  reset, which cancelled Claude's own continuation. Now it waits until 7.5
  minutes past the reset and steps in only if Claude hasn't continued.
- Pressing Esc on Claude's automatic continue now also tells AI Hive not
  to resume that agent.
- Before it continues a Claude agent whose reset time has passed, AI Hive
  checks the account's usage reading and keeps waiting while the limit is
  still spent. With no fresh reading, it waits up to 10 minutes, then goes
  by the clock as before.

## 0.42.0

- The Close merged agents dialog has a "Don't ask again" box, with a
  switch under Options > Agents (Confirm Close merged agents) that brings
  the dialog back.
- Closing several merged agents at once fades their cards out in turn and
  rearranges the grid once, instead of once per agent.
- Pressing F11 to leave fullscreen goes straight back to a maximized
  window, without flashing at half size first.

## 0.41.2

- The usage pills keep loading at startup when the first read fails and
  say "retrying..." while they try again within seconds. They only show
  that usage could not be read after 3 minutes of failures, or right away
  for an expired login.
- A new agent in its own lane shows the loading animation while AI Hive
  creates its git worktree, instead of "terminal not running".

## 0.41.1

- An agent that writes about the usage-limit menu in its own reply no
  longer gets the hourglass. Only the real menu counts.

## 0.41.0

- Ctrl+Up maximizes the selected agent and Ctrl+Down shows every agent
  again. A focused terminal no longer receives these two keys.
- A Claude card's usage-limit hourglass no longer comes back after a
  resume when Claude redraws the old limit message. A limit the
  conversation never recorded clears after 10 idle minutes.

## 0.40.0

- Resizing a Claude terminal re-wraps its whole scrollback at the new size,
  not just the bottom screenful. The reflow waits until the agent is idle.
- A reply paragraph no longer shows up twice in a Claude card's scrollback
  after Claude redraws its screen while idle.
- Closing a Codex agent no longer kills the Codex daemon that your other
  Codex windows share.
- Codex's own daemon and MCP servers no longer light the gear badge, and
  the gear's kill menu no longer offers them.
- Clicking a workspace in the sidebar or in the event log puts the cursor
  in its top-left agent (or the maximized one), so you can type right away.
- The New Agent dialog shows the Full terminal box only for shells, scripts
  and custom commands. It was a forced, greyed-out tick for AI agents.
- A task summary squeezed down to a lone ellipsis in a card's header turns
  into a clipboard icon that shows the whole task on hover. The close button
  is square and the usage text next to it is larger.

## 0.39.1

- A Codex card now shows the "?" when Codex asks for approval or asks a
  question, and stops pulsing as busy while it waits for your answer.

## 0.39.0

- Before a laned agent marks its work Task done, it merges the newest main
  into its lane and gets a GPT-6-Luna code review, fixing what the review
  finds. Lanes reach the integrator already up to date and reviewed.
- Agents already running keep the old instructions until they restart.
- After a restart, the newest reply of a reopened conversation gets its
  time stamp again, even when the reply was reprinted slowly or the card
  was cleared.

## 0.38.1

- Opening or closing the sidebar no longer lights every idle agent as
  working for two seconds.
- The README explains the lane chip's counts, untracked files and its
  hover tooltip.

## 0.38.0

- Tooltips wrap at one readable width instead of stretching into a thin
  strip across the window. A new Tooltips switch in Options turns them
  all off.
- Options has a Fullscreen switch that does the same as F11.
- F11 no longer opens a black console window when pressed right after
  AI Hive starts.
- In fullscreen, resting the cursor on the top or left edge brings the
  bars back in 0.75 s instead of 1.5 s, and the floating top bar leaves
  out the logo, name and version.
- A Claude reply no longer shows up several times over in a card after
  the card changes width.
- Close merged agents closes every merged agent in one click, not one
  per click.
- A finished lane's chip judges conflicts by the commit it flagged as
  done, so later unfinished work no longer turns a shippable lane red.
- The Claude model list says Haiku 5.5 instead of Haiku 4.5.

## 0.37.2

- The icons in a card's hover tray are now one size, the maximize
  button included, and the "⋯" that opens the tray is bigger.
- Make integrator is no longer offered while the workspace already has
  an integrator. Stop the current one first to hand the role on.
- The lane chip on a card shows a drawn branch icon instead of the small
  "⎇" glyph. The integrator's chip shows two lanes merging into one.
- The folder and trash beside the workspace path are line icons that
  match Lanes, Layout, Map and Activity, and the path is easier to read.

## 0.37.1

- The new terminal shortcut is now Ctrl+T instead of Ctrl+N, so Ctrl+N
  goes back to the program running in the terminal.
- The maximize and restore button on a card is now four plain arrows,
  a little larger than before.

## 0.37.0

- F11 goes fullscreen with only the agent grid on screen. Rest the
  pointer on the top edge for a moment to float the top bar and the
  workspace header over the grid, or on the left edge for the sidebar.
  Terminals never resize when they appear. F11 again puts the window
  back as it was.
- Ctrl+N opens a new terminal, also while a terminal has focus.
- Reply time stamps no longer vanish when a card is resized, retiled or
  rebuilt. They now work for Codex and Gemini agents, and a reopened
  Codex conversation gets its stamps back. Options > Reply times hides
  them.
- The card's maximize button draws corner arrows, pointing out to
  maximize and in to restore, in the theme's header colors.

## 0.36.1

- Restart now gives the new agent a blank screen. The new Claude used to
  draw its banner and input box over the old one's last frame.
- The card's maximize button uses the Windows caption icons: one square
  to maximize, two stacked squares to restore. They are larger than the
  old arrows, which looked alike.

## 0.36.0

- Close merged agents on the integrator's lane chip closes, after you
  confirm, every agent whose lane work is now on main and that holds
  nothing else: no commit ahead, no uncommitted file, not mid-turn. Their
  lanes go too. The integrator and every other agent stay open.
- The Ship finished lanes confirmation has a Don't ask again box. Options
  > Agents > Confirm Ship finished lanes turns the question back on.
- Stop is gone from a terminal card's hover tray. Ctrl+C in the terminal
  does the same. Line-console cards, which have no Ctrl+C, keep it. Restart on a running agent now shows a restarting veil until
  the new prompt is live, instead of a frozen old frame.
- A finished lane that shares a file with another lane keeps its green
  chip and gets a yellow border, instead of turning amber. Lane chips
  have squarer corners.
- The model badge no longer shows backticks or a cut-off name like
  "Sonnet 5" after a /model pick.
- The agent map's hub colors match the sidebar: green when idle, yellow
  while working.
- Show usage moved to the left column in Options, under the chime rows.

## 0.35.0

- Click the integrator's lane chip and pick Ship finished lanes to ask it
  to ship. The item counts the lanes with a Task done commit, shows you
  the list to confirm, then types the request into the integrator. It
  stays greyed out while the integrator works or no lane is finished.
- The test suite runs in parallel worker processes and finishes in about
  a minute and a half instead of six. It also stops leaving test folders
  behind in your Temp folder.
- Old plan and review documents are gone from the project folder.

## 0.34.1

- Removes the old task hand-off code that 0.34.0 left without a button.
  Nothing you can see changes: scheduled sends and the auto-continue
  after a plan limit still type into agents the same way.
- The collapsed sidebar rail and the workspace count badges now share
  one "working" pulse, so they breathe in step.

## 0.34.0

- Restart now gives you a fresh agent, as if you closed the card and
  opened a new one of the same kind. It drops a permission mode you
  switched into, a /model or /effort override, the AI title, the
  context badge and the assigned task. Name, folder, lane, font and
  the model, effort and permission mode you created it with stay.
- The Start and Assign buttons are gone from the card's hover tray.
  Restart or any keystroke starts a stopped agent.
- A collapsed sidebar now leaves a thin rail with one strip per
  workspace, colored like its count badge: amber while an agent
  works, green when idle, red on an error. Hover a strip for the name
  and counts, click it to open that workspace.
- New "Show usage left" switch under Options, Appearance. Usage pills
  then read "Claude 79% left" instead of "Claude 21% used", and the
  ring empties as you use up the window. Red still means 85% used.

## 0.33.0

- The integrator no longer pulls main into your project's own folder
  after it merges. That folder is your working copy, and a pull could
  change files under your editor or dev server. It tells you main moved
  instead, so you pull when you're ready.
- The integrator no longer bumps a version or edits a CHANGELOG in
  every project. It does both only when the project's
  docs/agents/integration.md asks for it, the way AI Hive's own does.

## 0.32.0

- You decide when finished work ships. AI Hive no longer types a note
  into the integrator each time a lane's agent commits "Task done".
  The lane chip still gets its ✓ and turns green. When you think
  there is enough for a pull request, ask the integrator to ship it,
  naming the lanes you want or none for everything marked done.
- The integrator starts only when you ask it to, never on its own.

## 0.31.0

- A lane's chip on its card turns green once its agent commits "Task
  done". Amber or red for files another lane also changed still wins
  over green.
- The workspace header's buttons are evenly spaced again. Change and
  Layout had a 20px gap between them while every other pair sat 6px
  apart.
- The header's Change… button is now called Change folder.

## 0.30.0

- Finished work now ships without any clicks. When a laned agent finishes
  its task, it commits with a last line of just "Task done". AI Hive sees
  that commit, puts a ✓ on the lane's chip and tells the integrator. The
  integrator combines every finished lane into one pull request, runs the
  tests, gets a GPT-6-Luna code review, fixes what it finds and reviews
  again until the review is clean. Then it merges and updates your main
  folder, so the next launch runs the new version.
- The integration queue is gone: no more Submit to integrator, Approve
  merge, Mark merged or the Activity panel's Integration section. Your
  integrator stays the integrator. Queue items saved by an older version
  are dropped when the session loads.
- A laned agent now commits each finished task on its own, without asking.
  If it ends a turn with uncommitted changes anyway, it gets one reminder to
  commit them.
- When a closed card's lane is kept only because of uncommitted files, the
  notice names up to three of them.

## 0.29.0

- The card actions that lived in the header's right-click menu (start, stop,
  restart, assign a task, scheduled send, Restart in own lane, Make
  integrator) are now buttons in the tray that opens when you hover the ⋯ in
  a card header, next to A- / A+ / maximize. Each has a tooltip naming it.
  The right-click menu is gone. A lane action AI Hive can't do right now
  shows disabled, and its tooltip says why.
- The hover tray closes when you move the pointer slowly off it, up or down.
  Before, it could stay stuck open on a display with fractional scaling.
- A second click on a dropdown's button now closes the dropdown. Before, it
  closed and opened again at once. This affects the repo activity arrow, the
  usage "+" picker, the chime rows' note button in Options, and the
  background-shell and lane chips.
- A click anywhere on a sidebar category row expands or collapses it, not
  only on the arrow. A double-click on the name still renames it.
- The Activity panel's "No integrator yet" hint points at the ⚑ button in
  the card's hover tray instead of the right-click menu that is gone.

## 0.28.5

- Closing an agent no longer says "Lane kept" with an unmerged commit when
  that work is already on main as a different commit. This happened when the
  integrator cherry-picked a lane into a batch, and after a squash or rebase
  merge. AI Hive now removes the lane once every change in it is on main. A
  lane with even one change main lacks is still kept.

## 0.28.4

- AI Hive pulls what merged on GitHub every time it starts, so a restart
  always runs the latest approved changes. Before, nothing moved your folder
  after a merge, and a folder left on an old branch never updated at all.
  It still never touches local changes or commits that are not on GitHub.
- The integrator now gets a second code review from GPT-6-Luna (through
  your Codex CLI) before it opens a pull request, and lists each finding
  and what it did about it in the PR.

## 0.28.3

- No change to the app itself. The release test that drives a real Claude
  Code agent works again with Claude Code 2.1.290, which changed how its
  "do you trust this folder" question marks the selected answer.

## 0.28.2

- The A- / A+ / maximize buttons that appear when you hover the ⋯ in a card
  header now touch each other and the tray edge, with no dead gaps, and fill
  the full header height.
- Moving the pointer above or below those buttons now hides them, instead of
  leaving them open until you leave sideways.
- Layout, Map, Activity and Lanes in the workspace header have line icons
  instead of font symbols, which some systems drew as colour emoji.
- Open folder and Change... look like the other header buttons, and the
  Lanes toggle sits before them.
- On a window too narrow for the terminals plus the Activity panel, the panel
  now slides over the terminals instead of pushing the window wider than the
  screen.
- The model dropdown labels Sonnet as 5.5.

## 0.28.1

- The ⚙ badge in a card header (a background command is still running) is
  now as narrow as the gear itself, instead of a wide pill that pushed the
  task summary aside.
- The workspace header's delete button is now a 🗑 trash can, and it turns
  red on hover like the other delete buttons.
- Hovering Open repo now outlines the whole button, right edge included.
- The Open repo ▾ list of recent pull requests and commits loads in the
  background a few seconds after AI Hive starts, so it opens with the list
  already there. Opening it refreshes the list in place when it is more than
  3 minutes old, and a refresh that fails keeps the list you had.

## 0.28.0

- Lanes can now be turned on per workspace. Each git workspace's header has
  a ⎇ Lanes toggle (off for new workspaces): on, the New Agent dialog ticks
  Own lane for that workspace's new Claude agents.
- The Options switch is now "Lanes in every workspace". On, it turns every
  workspace's toggle on and locks it. Off, each workspace decides.
- The New Agent dialog offers Own lane in every git workspace, so one agent
  can have a lane while the rest of the workspace shares the folder.
- An existing agent can move into a lane with Restart in own lane in its
  card's right-click menu. It starts a new conversation in its own worktree,
  and the old conversation stays in the New Agent picker.
- Turning lanes off no longer pauses anything. A lane keeps its warnings,
  its chip and its way to the integrator until you close its card, and a
  pull request awaiting approval can be merged even after its lane is gone.
- New "What are lanes?" explainer, from the ? beside the header toggle and
  from the New Agent dialog, and a one-time hint when a workspace gets two
  lanes without an integrator.
- Fixed: right after a restart, an agent could briefly be pinned back to its
  previous conversation.

## 0.27.1

- Closing a laned agent now keeps its lane when the agent deleted one of the
  local files that `.worktreeinclude` copied in (a `.env`), the same as when
  it edited one. Before, the lane was removed and the deletion with it.
- When AI Hive can't finish checking a lane's local files, it now keeps the
  lane and says so, instead of taking the lane for clean and removing it.

## 0.27.0

- Agent lanes get an integration queue. Right-click a laned Claude agent's
  header and pick Make integrator, then choose Submit to integrator on
  another lane's chip. One lane at a time, AI Hive sends the integrator a
  short brief: it merges the newest base branch into that lane's work, bumps
  the version, runs the tests on exactly that commit and opens a pull request
  that names it. It never merges.
- The Activity panel's new Integration section lists every submitted lane.
  Approve merge there is the only way a pull request gets merged, and AI Hive
  does it itself: it refuses if the pull request changed since it was tested
  or the base branch can't be confirmed with GitHub, and sends it back to the
  integrator if the base branch moved since then. Anything unexpected waits
  for you with the reason and the "?" chime, and is never approved again by
  itself.
- A pull request merged on GitHub instead of with Approve merge waits for you:
  Mark merged checks with GitHub, then moves the queue on. A lane whose work
  was squash-merged can be removed from its "lane kept" notice.
- A lane with no work of its own now catches up with the base branch by
  itself while its agent is idle, and the agent is told.
- The integration queue needs a GitHub remote and a logged-in GitHub CLI
  (gh). It pauses while Agent lanes is off and survives a restart.

## 0.26.1

- A task given to a Claude agent as it starts is now always submitted. In a
  fresh git folder (every new agent lane is one) Claude could take the task's
  text and its Enter as one paste, so the task sat typed in the input box and
  never ran. AI Hive now presses Enter only once Claude shows the text.

## 0.26.0

- Agent lanes now keep agents aware of each other without reading the whole
  board. Each laned agent's card shows its branch, commits ahead and
  uncommitted files, and turns amber when another agent's lane (or the base
  branch) changed one of the same files, red when the two would conflict.
- A laned agent is warned the moment it edits a file another lane changed,
  or edits outside its own lane, and is told on its next prompt when the base
  branch changed a file it changed. Each warning comes once per round of
  work. Laned agents read a small roster file instead of the whole board.
- The board roster shows each agent's lane, how far ahead it is and which
  files it is touching. The Activity panel lists lanes and their changed
  files, the Agent/File Map shows one tree for the whole repository, and new
  overlaps and conflicts appear in the event log.
- The lane chip's menu opens the lane folder, and updates a lane with no work
  of its own to the newest base branch.
- A `.worktreeinclude` file in the repository names ignored local files (like
  a `.env`) to copy into every new lane. A lane whose copy you edited is kept
  when its agent closes, not deleted with it.
- Turning Agent lanes off now always reaches agents that are running, even
  when one of them is reading the lane file at that moment.

## 0.25.0

- New in Options: Agent lanes, off by default. Turned on, every new Claude
  agent in a git workspace works in its own copy of the repository (a git
  worktree on its own branch, next to your project folder), so agents can no
  longer overwrite, reset or accidentally commit each other's changes. Untick
  "Own lane" in the New Agent dialog to keep an agent in the workspace folder.
- Closing a laned agent cleans its lane up only when nothing in it is
  unsaved or unmerged, and only once no program is still running in it (AI
  Hive tries again for a minute). Otherwise the lane is kept and AI Hive tells
  you what is in it; its conversation stays in the New Agent dialog's
  Conversation list, and picking it brings the lane back where it was.
- A workspace inside a larger repository starts with "Own lane" unticked,
  since its lane would copy the whole repository. A workspace folder that is
  not part of the repository's files gets no lane at all.
- Turning Agent lanes off stops new lanes. Agents that already have one keep
  working in it.

## 0.24.0

- The New Agent dialog has a Count stepper: pick Claude Code (or any type),
  press + to choose how many, and that many agents open at once, numbered on
  from the name you gave. It starts at 1 and can't go past the workspace's
  free slots. Resuming a past conversation keeps it at 1.
- New Workspace can start from a GitHub repository: paste its URL and AI Hive
  clones its default branch (main, master or any other name) into a new folder
  and opens a workspace there.

## 0.23.2

- The shared board now keeps only its newest 40 activity notes. Older ones
  move to board-archive.md next to it, so agents spend fewer tokens reading
  the board before each task. Nothing is deleted.
- The board's agent list shows what each agent is working on (its
  conversation title) instead of "-" when it has no assigned task.

## 0.23.1

- Terminals restored after a reopen keep the width they started at, also on a
  small or heavily scaled screen. Before, a resumed conversation there could
  be wrapped narrower than its card.

## 0.23.0

- Codex cards now resume their own conversation when you reopen AI Hive, and
  show the model, reasoning level and context-window usage live in the header.
- A card's summary is now the conversation title you see in the CLI's resume
  list. A task assigned in AI Hive shows only until that title exists.
- A Codex card's summary stays on the conversation's opening prompt instead of
  jumping to a later message once the conversation gets long.

## 0.22.6

- When Claude Code continues on its own after a usage limit resets, the
  hourglass no longer comes back and stays for a day. Any leftover hourglass
  also clears within a minute once the conversation shows new work.
- An agent stopped by a usage limit is now resumed even if a background task
  hit the same limit again later. Before, AI Hive could decide there was
  nothing to resume and leave it idle.

## 0.22.5

- A reply's date and time stamp now shows when Claude actually finished the
  reply. It used to jump to whenever the terminal was next redrawn, for
  example when you switched to its workspace hours later.
- Reply stamps no longer go missing in terminals where a Stop hook prints a
  line under every reply (such as a hook that echoes the time).

## 0.22.4

- The update button beside the version is a cleaner refresh icon.
- "Up to date" now shows for 4 seconds and then the button returns on its
  own. While it shows it is just a message, not something to click.

## 0.22.3

- Internal: the test suite is split into one file per area of the app, and a
  test can no longer be left out of the run by mistake.

## 0.22.2

- The model list in the New Terminal dialog is current: Fable 5.1, Opus 5.5,
  Sonnet 5 and Haiku 4.5, plus the 1M-context versions and Opus Plan (Opus
  plans, Sonnet executes).

## 0.22.1

- Conversations are found when Claude Code keeps its data somewhere other
  than your user folder (the CLAUDE_CONFIG_DIR setting).
- Fixed an error that could be logged when a label was removed right after
  its text changed.
- Internal: the test suite runs in a throwaway profile, can never start a
  real Claude in your project folders, and finishes in about a third of the
  time. Unused code for spawning agents automatically was removed.

## 0.22.0

- Update AI Hive from inside the app. The button beside the version badge
  checks GitHub, shows what changed, and updates this folder when you click
  Update. You restart AI Hive yourself when your agents are at a good point.
- This changelog.

## 0.21.1

- Internal: shorter project notes for the agents working on AI Hive. No
  change to the app.

## 0.21.0

- Event log window (Log button or Ctrl+Shift+L): what every agent in every
  workspace did, with unanswered questions highlighted.
- Usage pills share one poller: faster while agents work, slower when idle,
  and a pill only greys out when its reading is really stale.
- Pick your own WAV or MP3 for each chime in Options, preview it, or go back
  to the built-in sound.
- A second click on Options now closes the panel.

## 0.19.7

- New question chime, and an optional chime when a reply finishes.
- Usage pills: per-agent colours, red from 85%, Claude and GPT labels, and a
  new Codex / ChatGPT usage pill.
- Gemini agents get the full card header: model, effort, mode, summary and
  context.
- Usage-limit cut-offs are caught more reliably, and the reset time is read
  correctly across time zones and daylight saving.
- Card font and maximize buttons collapse into a hover tray.
- Right-click menu on links, and the input box no longer gets stranded after
  a menu closes.
- Reveal in folder opens the file's own folder.
