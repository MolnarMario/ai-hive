"""Per-workspace shared coordination board.

Each workspace gets `<project>/.aihive/board.md`. AI Hive owns and regenerates
the `## Agents` roster block from live agent state; agents append to the
`## Activity log` section below a marker. Claude agents are launched with
`--add-dir <.aihive>` and an appended system prompt (system_prompt_text) that
tells them to read the board for peer awareness and post their own updates —
so agents in the same workspace coordinate and avoid duplicate work. The
board lives inside the workspace folder, so different workspaces are isolated.
A laned Codex agent gets lane instructions too (codex_lane_text), through
`-c developer_instructions=`, with Claude Opus 5.5 as its reviewer. So does
a laned Gemini agent (gemini_lane_text), through a rules file: agy has no
system-prompt flag, but it loads the AGENTS.md of every `--add-dir` folder
(write_gemini_rules). A laned Grok agent's (grok_lane_text) goes in grok's
`--rules`.

The board stays small. Every agent reads it before substantial work, so its
size is paid in tokens on every task: an unrotated board reached ~80 KB. Each
append keeps the newest LOG_KEEP entries in board.md and moves older ones to
board-archive.md next to it. The archive is append-only and written BEFORE the
board, so a rotation can never lose an entry; a failed board write truncates
the archive back, so it doesn't leave a copy in both files either.

Qt-free (pure filesystem) so the model layer and tests can use it headlessly.
"""

import datetime
import os
import subprocess

from . import lanes

# Every review an agent runs, lane or integrator, whatever a project's
# checklist names. Must equal session_hook.LANE_REVIEW_FLAGS (a smoke check
# holds them together), which pre-approves exactly this text; session_hook
# runs as a standalone hook script, so it keeps its own copy.
REVIEW_FLAGS = ("-c model=gpt-6.2-sol -c review_model=gpt-6.2-sol"
                " -c model_reasoning_effort=high -c sandbox_mode=read-only")

# How an agent acts on a Sol review, lane or integrator, written once here;
# docs/agents/integration.md points here. The agent that wrote the code is
# the judge: Sol only suggests. Agents treated every Sol finding as an
# order, and Sol always has one more, so the old exit ("until Sol finds
# nothing") never came. Keep this short: a rulebook here gives Sol more to
# pick at, which is the tedium the switch from Luna was not meant to add.
SOL_REVIEW_RULES = (
    "The reviewer's findings are suggestions for you to judge, not orders. "
    "Fix the ones that matter and review again. When nothing left is worth "
    "fixing, the review is clean, even if the reviewer still lists "
    "findings: write down each one you skipped and why.")

# The other direction: a Codex lane agent's review before its "Task done"
# flag, and the integrator's extra pass on a batch with a Codex lane, is
# Claude Opus 5.5 at high effort, headless. Read-only: the reviewer may only
# read files and run git's read commands. --tools leaves it no editing tool,
# `--setting-sources=` loads no settings file at all (`--allowedTools` only
# adds approvals, so an inherited Bash(git:*) let it run git writes;
# measured: with `--setting-sources local` a worktree's own
# settings.local.json still let it run `git tag`, with the empty value it
# was refused), dontAsk refuses everything else, and --strict-mcp-config
# loads no MCP server. The empty value is spelled with `=` in one token:
# Windows PowerShell 5.1 drops a separate empty `''` argument to a native
# program. What is left is the git read prefixes themselves, which a
# reviewer told to change nothing would have to misuse (git diff --output).
# --no-session-persistence:
# a saved review transcript in a lane
# folder would show up as a conversation to resume there (and, run by the
# integrator, could be taken for its own live conversation). A plain prompt,
# not the /code-review skill: under -p the skill reports its findings in a
# UI tool and prints only a summary (measured, claude 2.1.332). Single
# quotes, because Codex runs commands in PowerShell, and because a Codex
# prompt launched through a codex.cmd shim must survive cmd.exe (CMD_UNSAFE).
OPUS_REVIEW_MODEL = "claude-opus-5-5"
# the line a Codex, Gemini or Grok lane puts in its Task done commit, so an
# integrator asked by hand (no ship request to mark the lane) still finds
# the lanes that need the Opus pass
OPUS_REVIEW_MARK = "Reviewed by Claude Opus 5.5"
OPUS_REVIEW_TOOLS = ("Read,Grep,Glob,Bash(git diff:*),Bash(git log:*),"
                     "Bash(git show:*),Bash(git status:*)")
OPUS_REVIEW_PROMPT = (
    "Review every change this branch adds since {base} (git diff "
    "{base}...HEAD) for correctness bugs, at high effort. Change nothing. "
    "For each finding give the file and line, a severity (important, nit or "
    "pre_existing) and a concrete failure scenario. End with the line NO "
    "FINDINGS when there is nothing to fix.")
# A Codex agent's lane prompt reaches it as one `-c developer_instructions=`
# argument. Through an npm codex.cmd shim that argument passes cmd.exe,
# which acts on these characters even inside quotes once an escaped quote
# has flipped its quote state, and ends the command line at a newline. Only
# a shim launch drops them (process_worker): a codex.exe gets the text as
# is, so a path like C:\R&D reaches it unchanged.
CMD_UNSAFE = '"%^&|<>' + chr(13) + chr(10)


def cmd_safe(text: str) -> str:
    """`text` without the characters cmd.exe would act on (CMD_UNSAFE)."""
    return "".join(ch for ch in str(text) if ch not in CMD_UNSAFE)


def opus_review_command(base_ref: str) -> str:
    """The exact Opus review command for a lane that starts from `base_ref`
    (e.g. origin/main)."""
    base = str(base_ref).replace("'", "")
    return (f"claude -p '{OPUS_REVIEW_PROMPT.format(base=base)}' "
            f"--model {OPUS_REVIEW_MODEL} --effort high "
            f"--setting-sources= --tools 'Read,Grep,Glob,Bash' "
            f"--strict-mcp-config --permission-mode dontAsk "
            f"--no-session-persistence "
            f"--allowedTools '{OPUS_REVIEW_TOOLS}'")


BOARD_DIRNAME = ".aihive"
BOARD_FILENAME = "board.md"
ARCHIVE_FILENAME = "board-archive.md"
# the roster alone, for laned agents: the Read tool returns a whole file, so
# "skim the top of board.md" still paid for every note in it
ROSTER_FILENAME = "roster.md"
# a laned Gemini agent's rules: <board dir>/gemini-rules/<uid>/AGENTS.md
GEMINI_RULES_DIRNAME = "gemini-rules"
GEMINI_RULES_FILENAME = "AGENTS.md"
TASK_CELL_MAX = 80      # a pasted multi-paragraph task stays one short cell
ROSTER_BEGIN = "<!-- AIHIVE:ROSTER:BEGIN -->"
ROSTER_END = "<!-- AIHIVE:ROSTER:END -->"
LOG_HEADER = "## Activity log"
LOG_KEEP = 40   # activity-log entries kept in board.md, newest last
# "only if": every agent reads the board before a task, and an agent told
# where the history is tends to go and read it, paying the tokens the archive
# exists to save
ARCHIVE_NOTE = (f"_Older entries are moved to {ARCHIVE_FILENAME} in this "
                f"folder. Read it only if you need history._")
ARCHIVE_HEADER = ("# AI Hive: board archive\n\n"
                  "Activity-log entries moved out of board.md, oldest first. "
                  "AI Hive only ever appends to this file.\n\n")

_STATUS_ICON = {
    "running": "🟢", "starting": "🟡", "idle": "⚪", "stopping": "🟡",
    "exited": "⚪", "exited-err": "🔴", "crashed": "🔴", "failed": "🔴",
    "asleep": "⚫",
}


def system_prompt_text(workspace_name: str, agent_name: str,
                       board_path: str, lane: dict | None = None,
                       aware: bool = False, integrator: bool = False,
                       provider: str = "claude") -> str:
    """The board etiquette every Claude agent gets, plus a lane section for
    an agent with its own git worktree (app/lanes.py). The board path is
    always the workspace's own absolute one: a lane has no board of its own.

    `aware`: the lane machinery runs for this agent, so its overlap hooks
    are armed. The manager passes it for every laned agent, because the
    machinery follows the lanes, whatever the lanes toggles say.
    Only then does a laned agent
    swap "read the board first" for "read roster.md": AI Hive tells it
    about a real overlap when one exists, and reading every note is the
    token cost the feature exists to remove. roster.md (written next to
    board.md by `update_roster`) is the roster table alone, because the Read
    tool returns a whole file. Every other agent keeps the full instruction,
    because the board is its only awareness.

    `integrator`: this laned agent is the workspace's integrator. The
    prompt is the same for every repository, so anything project-specific
    (a version bump, a CHANGELOG, updating the main checkout) comes from the
    base branch's docs/agents/integration.md when the project has one. AI
    Hive's own does all three; another project's main checkout is the
    user's working copy, which a pull could change under their editor or
    dev server, so without the doc the integrator leaves it alone. Doc or
    no doc, it merges only its own pull request, only after a clean
    GPT-6.2-Sol review at high effort and passing tests on the head it
    merges (or the
    commit a checklist counts as tested, as AI Hive's does for a README-only
    count commit), and only by `--match-head-commit` with a merge commit.
    A lane conflict (the red lane chip) is the integrator's to resolve,
    oldest flag first, keeping both lanes' intent; only two changes that
    can't both hold go back to the user, so a red lane needs no special
    handling from them.
    Both the integrator and the lane prompt carry SOL_REVIEW_RULES word
    for word, so every agent judges a Sol review the same way.
    Every other laned agent flags finished work with a "Task
    done" commit line (lanes.DONE_MARK). The flag only marks the work
    ready: the integrator starts when the user asks it to, never because a
    lane was flagged."""
    laned = bool(lane and lane.get("root") and lane.get("branch"))
    if provider == "openai":
        return codex_lane_text(workspace_name, agent_name, board_path, lane)
    if provider == "gemini":
        return gemini_lane_text(workspace_name, agent_name, board_path, lane)
    if provider == "grok":
        return grok_lane_text(workspace_name, agent_name, board_path, lane)
    if laned and aware:
        roster = os.path.join(os.path.dirname(board_path), ROSTER_FILENAME)
        read = (f"Before starting substantial work, read the roster at "
                f"{roster} to see who is working on what. Do not read the "
                f"board's activity log: AI Hive tells you when another "
                f"agent's lane or the base branch changes a file you changed "
                f"(an \"AI Hive lane notice\" in your context), so act on "
                f"those notices.")
    else:
        read = ("BEFORE starting substantial work, read it to see what the "
                "other agents are doing and what is already done, so you "
                "avoid duplicating their work.")
    text = (
        f"You are the agent \"{agent_name}\", one of several AI Hive agents "
        f"working together in the \"{workspace_name}\" workspace. A shared "
        f"coordination board is at {board_path}. {read} When you start a "
        f"task, finish one, or change an important file, record it by calling "
        f"the `log_activity` MCP tool with a terse one-line message (e.g. "
        f"\"implementing auth in login.py\"). Do NOT edit board.md directly; "
        f"AI Hive serializes those writes through the tool so concurrent agents "
        f"can't clobber each other's entries.")
    if laned and integrator:
        base = lane.get("base") or "the base branch"
        text += (
            f" You are this workspace's INTEGRATOR, working in your own git "
            f"worktree at {lane['root']}. Other agents mark finished work "
            f"with a commit whose message has the line \"{lanes.DONE_MARK}\". "
            f"The user decides when there is enough finished work to ship. "
            f"Start only when the user asks you to, never on your own and "
            f"never because a lane was flagged. Then gather the lanes the "
            f"user names, or every lane with an unmerged "
            f"\"{lanes.DONE_MARK}\" commit if they name none, into one "
            f"integrate/ branch that starts from origin/{base}; its pull "
            f"request targets {base}. Merge the flagged commits oldest "
            f"first. When one conflicts, read both sides' commits on that "
            f"file and keep what each lane meant to do, never one side "
            f"whole; if the two can't both hold, leave that lane out of the "
            f"pull request and tell the user. If {base} has a checklist "
            f"for shipping lanes at docs/agents/integration.md, read it "
            f"from {base} and follow it: it says how this project tests, "
            f"versions and finishes a release, but not the reviewer or how "
            f"you act on its findings: "
            f"whatever model it names, every review is GPT-6.2-Sol at high "
            f"effort, run as a command of its own: `codex review --base "
            f"origin/{base} {REVIEW_FLAGS}`. {SOL_REVIEW_RULES} Put each "
            f"finding and what you did about it in the pull request body. "
            f"Without the doc, run the "
            f"project's tests, open the pull request, have GPT-6.2-Sol "
            f"review it at high effort, fix and review again that way "
            f"until the review is clean, then merge it yourself. Bump "
            f"a version or edit a CHANGELOG only when that doc asks for "
            f"it, and update the main checkout at {lane.get('repo', '')} "
            f"only when it says to (fast-forward only, never when it has "
            f"uncommitted changes). Otherwise leave it alone and tell the "
            f"user {base} moved, so they pull when they are ready. Whatever "
            f"the doc says, merge only your own pull request, only after a "
            f"clean GPT-6.2-Sol review at high effort (and, when the request "
            f"names a lane written by a Codex agent, by a Gemini agent or "
            f"by a Grok agent, "
            f"or a lane's {lanes.DONE_MARK} commit says {OPUS_REVIEW_MARK}, "
            f"a clean "
            f"Claude Opus 5.5 review at high effort too, as a command of its "
            f"own: {opus_review_command('origin/' + base)}) and passing "
            f"tests on the head you "
            f"merge or the commit your checklist counts as tested for it, "
            f"and only with a merge commit through "
            f"`gh pr merge --merge --match-head-commit <that head>`. If "
            f"{base} moved since you tested, merge it in and test again. "
            f"Never rebase or force-push, never squash, never edit other "
            f"worktrees, never edit files in the main checkout beyond the "
            f"fast-forward a checklist asks for, and never commit to {base} "
            f"directly. If something fails that you can't "
            f"fix, stop and tell the user.")
    elif laned:
        base = lane.get("base") or "the base branch"
        # The commit rule is explicit because Claude Code commits only when
        # asked: lane agents finished tasks and left them uncommitted, and
        # uncommitted work can't ship or be proven merged when the card
        # closes. The "Task done" line marks a lane ready to ship (the
        # chip's check mark); session_hook.lane_stop_decision backs the
        # rule for an agent that forgets. Before the flag the lane merges
        # the newest base and gets its own GPT-6.2-Sol review, so the agent
        # that wrote the lane fits it to what shipped and fixes its own
        # findings: on the integrator's PR each fix costs a full suite run
        # and a new review, and holds up every other lane in the batch. The
        # flag may sit on an empty commit (lanes._done_commit finds it), so
        # the reviewed content is exactly what gets flagged. The review
        # must run unchained: the lane settings allow only that exact
        # command (session_hook.LANE_ALLOW_RULES), and agents chained it
        # after `git commit ... &&`, which sent the whole line to the
        # auto-mode check and got every review refused. A `cd <lane> &&` in
        # front or a `2>&1 | tail` behind did the same: on 2026-11-18 four
        # of seven ADHD-tracker3 lanes were refused for exactly that, after
        # this prompt had told them both were fine. Only the bases
        # LANE_REVIEW_COMMANDS lists are pre-approved, so a lane on another
        # base is not told its review is.
        if lane.get("base") in ("main", "master"):
            review_approval = (
                "Only that exact text is pre-approved, and anything added "
                "to it goes to the permission check, which blocks it. ")
        else:
            review_approval = ""
        text += (
            f" You work in your own git worktree (your lane) at {lane['root']}, "
            f"on the branch {lane['branch']}, which starts from {base}. Commit "
            f"each finished task on your lane branch yourself, without asking "
            f"first. Then get it ready to ship, in this order. Run `git fetch "
            f"origin` (run it again if it fails on a locked ref: another "
            f"lane was fetching) and merge origin/{base} into your lane, so "
            f"your work fits what shipped since your lane started. In a "
            f"repo with no origin, use plain {base} here and in the review "
            f"below. Resolve a conflict by keeping what "
            f"both sides meant, never one side whole, and if they can't both "
            f"hold, stop and tell the user. Never rebase. Run the tests that "
            f"cover what you changed. Then have GPT-6.2-Sol review everything "
            f"your lane adds, at high effort: `codex review --base "
            f"origin/{base} {REVIEW_FLAGS}`. Run "
            f"that review as written (with plain {base} in a repo with no "
            f"origin), as a command of its own, "
            f"never chained after a commit or a test run with &&, ;, || or "
            f"a second line. Put nothing before or after it: no cd (if an "
            f"earlier command left your lane, cd back in a command of its "
            f"own first), no 2>&1 and no pipe "
            f"(Claude Code saves long output to a file you can read). "
            f"{review_approval}"
            f"{SOL_REVIEW_RULES} Commit each round's fixes and rerun those "
            f"tests before the next review. Once the review is clean, "
            f"make a commit whose message ends with a line of just "
            f"\"{lanes.DONE_MARK}\" (`git commit --allow-empty` when nothing "
            f"is left to commit), with the findings you skipped and why in "
            f"its body. That line marks your work ready to ship, "
            f"so never put it on unfinished or unreviewed work. If {base} "
            f"has docs/agents/integration.md, read its section for lane "
            f"agents first, as it can change these commands, but not the "
            f"reviewer or the rules above for acting on its findings: "
            f"whatever model it names, review with GPT-6.2-Sol "
            f"and the flags above. If Codex is "
            f"missing or keeps failing, leave the line off and tell the user "
            f"the work is not reviewed. The lane is private: "
            f"nothing in it reaches {base} until the user has the integrator "
            f"ship it. Don't finish a task with uncommitted "
            f"changes, unless the user asked you not to commit; the full "
            f"test suite runs once, when your work is integrated. Never "
            f"edit files in other "
            f"worktrees or in the main checkout at {lane.get('repo', '')} "
            f"(reading its board is fine), and never commit to {base}. Never "
            f"push your lane branch to {base}, even when git suggests it: "
            f"your work reaches {base} through a pull request. Any .venv, "
            f"venv or node_modules folder in your lane is a link to the main "
            f"checkout's copy, so installing packages there changes them for "
            f"every lane. Do not bump the version or edit the CHANGELOG or "
            f"a test count in the README: the integrator does that once per "
            f"pull request, in projects that keep them.")
    return text


def codex_lane_text(workspace_name: str, agent_name: str, board_path: str,
                    lane: dict | None) -> str:
    """The lane instructions a laned Codex agent gets, or "" for a Codex
    agent without a lane (it gets none, as before lanes took Codex).

    The same flow as a Claude lane (commit, merge the newest base, test,
    review, fix, then the "Task done" line) with the review going the other
    way: Claude Opus 5.5 at high effort (opus_review_command), as Claude
    lanes get GPT-6.2-Sol. Codex has no AI Hive hooks or board tool, so it
    hears of no overlaps and logs nothing; it skims the roster instead.

    It reaches Codex as one `-c developer_instructions=` argument
    (process_worker.AgentSpec.effective_args), so it is one line with no
    character cmd.exe acts on (CMD_UNSAFE) of its own: "Task done" goes unquoted, and the
    review command quotes with single quotes. User text (names, paths) is
    kept as is here; a shim launch strips it there."""
    if not (lane and lane.get("root") and lane.get("branch")):
        return ""
    text = _opus_lane_text(workspace_name, agent_name, board_path, lane) + (
        " Your sandbox keeps .git read-only, so git add, commit, merge and "
        "fetch in your lane ask for approval: ask for it, never work around "
        "it.")
    # one line: a newline would end a shim's command line
    return text.replace("\r", " ").replace("\n", " ")


def _opus_lane_text(workspace_name: str, agent_name: str, board_path: str,
                    lane: dict) -> str:
    """The lane flow Codex and Gemini lanes share: commit, merge the newest
    base, test, the Opus review, then the "Task done" line with
    OPUS_REVIEW_MARK in its body. One line of its own, for a Codex shim."""
    base = lane.get("base") or "main"
    roster = os.path.join(os.path.dirname(board_path), ROSTER_FILENAME)
    review = opus_review_command(f"origin/{base}")
    return (
        f"You are the agent {agent_name}, one of several AI Hive agents "
        f"working together in the {workspace_name} workspace. Before "
        f"starting substantial work, read the roster at {roster} to see who "
        f"is working on what. You work in your own git worktree (your lane) "
        f"at {lane['root']}, on the branch {lane['branch']}, which starts "
        f"from {base}. Commit each finished task on your lane branch "
        f"yourself, without asking first. Then get it ready to ship, in this "
        f"order. Run git fetch origin and merge origin/{base} into your "
        f"lane, so your work fits what shipped since your lane started. In "
        f"a repo with no origin, use plain {base} here and in the review "
        f"below. Resolve a conflict by keeping what both sides meant, never "
        f"one side whole, and if they cannot both hold, stop and tell the "
        f"user. Never rebase. Run the tests that cover what you changed. "
        f"Then have Claude Opus 5.5 review everything your lane adds, at "
        f"high effort, by running this exactly as written, as a command of "
        f"its own: {review} It only reads, and prints its findings. Commit a "
        f"fix for every finding that holds up and review again, until Opus "
        f"finds nothing you accept as a real problem. Only then make a "
        f"commit whose message ends with a line of just Task done (git "
        f"commit --allow-empty when nothing is left to commit). In its body "
        f"put the line {OPUS_REVIEW_MARK}, and name each finding you "
        f"rejected and why. That line marks your "
        f"work ready to ship, so never put it on unfinished or unreviewed "
        f"work. If {base} has docs/agents/integration.md, read its section "
        f"for lane agents first, but keep Claude Opus 5.5 and the command "
        f"above as your reviewer, whatever reviewer that section names. If "
        f"the claude command is missing or keeps failing, leave the Task "
        f"done line off and tell the user the work is not reviewed. The "
        f"lane is private: nothing in it reaches {base} until the user has "
        f"the integrator ship it. Never edit files in other worktrees or in "
        f"the main checkout at {lane.get('repo', '')}, never commit to "
        f"{base}, never push and never open a pull request: your work "
        f"reaches {base} through the integrator. Any .venv, venv or "
        f"node_modules folder in your lane is a link to the main checkout's "
        f"copy, so installing packages there changes them for every lane. "
        f"Do not bump the version or edit the CHANGELOG or a test count in "
        f"the README: the integrator does that once per pull request, in "
        f"projects that keep them.")


def grok_lane_text(workspace_name: str, agent_name: str, board_path: str,
                   lane: dict | None) -> str:
    """The lane instructions a laned Grok agent gets, or "" for a Grok agent
    without a lane (it gets none, as before lanes took Grok).

    The Codex lane's flow and reviewer: Claude Opus 5.5 at high effort
    (opus_review_command), never Grok judging its own work. Grok has no AI
    Hive hooks or board tool, so it skims the roster. It reaches grok as
    one `--rules` argument, which grok appends to its own system prompt
    (verified, grok 1.0.92), so like Codex's it is one line with no
    CMD_UNSAFE character of its own. Grok runs its commands in Windows
    PowerShell 5.1, which keeps the single-quoted review command whole."""
    if not (lane and lane.get("root") and lane.get("branch")):
        return ""
    text = _opus_lane_text(workspace_name, agent_name, board_path, lane)
    # one line: a newline would end a shim's command line
    return " ".join(text.splitlines())


def gemini_lane_text(workspace_name: str, agent_name: str, board_path: str,
                     lane: dict | None) -> str:
    """The lane instructions a laned Gemini agent gets, or "" for a Gemini
    agent without a lane (it relies on the project's own context files, as
    before lanes took Gemini).

    The Codex lane's flow and reviewer: Claude Opus 5.5 at high effort
    (opus_review_command), never Gemini judging its own work. Gemini has no
    AI Hive hooks or board tool either, so it skims the roster. agy has no
    system-prompt flag: the text reaches it as the AGENTS.md of a folder of
    its own that it launches with `--add-dir` (write_gemini_rules), and agy
    loads that file as rules on every turn (verified, agy 1.5.20). The
    review command quotes with single quotes, which PowerShell, where agy
    runs its commands on Windows, keeps as one argument."""
    if not (lane and lane.get("root") and lane.get("branch")):
        return ""
    return ("# AI Hive lane rules\n\nAI Hive writes this file for you. It is "
            "not part of the project: never edit or commit it.\n\n"
            + _opus_lane_text(workspace_name, agent_name, board_path, lane)
            + "\n")


def gemini_rules_dir(board_dir: str, uid: str) -> str:
    """The folder whose AGENTS.md carries one laned Gemini agent's rules.
    A folder per agent, holding nothing else: agy gets the whole folder
    through --add-dir, and loads only the AGENTS.md at its top, never one
    in a subfolder (verified), so no agent reads another's rules."""
    return os.path.join(board_dir, GEMINI_RULES_DIRNAME, uid)


def write_gemini_rules(board_dir: str, uid: str, text: str) -> str:
    """Write `text` as the agent's AGENTS.md (gemini_rules_dir) and return
    the folder, or "" when it could not be written. Empty `text` removes
    the file instead, so an agent that left its lane keeps no stale rules.
    Written only when it changed, so a restore doesn't touch every lane's
    file."""
    uid = str(uid or "")
    # the uid comes from the session file: only a plain folder name, so a
    # hand-edited one can never reach a file outside gemini-rules
    if not uid or uid in (".", "..") or os.path.basename(uid) != uid \
            or os.path.isabs(uid) or ":" in uid:
        return ""
    folder = gemini_rules_dir(board_dir, uid)
    path = os.path.join(folder, GEMINI_RULES_FILENAME)
    try:
        if not text:
            if os.path.isfile(path):
                os.remove(path)
            return ""
        try:
            with open(path, encoding="utf-8") as f:
                if f.read() == text:
                    return folder
        except (OSError, ValueError):
            pass    # missing, or not ours any more (UTF-16, say): rewrite it
        os.makedirs(folder, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, path)
        return folder
    except OSError:
        return ""


def _with_lane_columns(lines: list, rows: list) -> list:
    """Add Lane, Ahead/Dirty and Touching to a rendered roster table, for a
    workspace with laned agents (app/lanes.py). A laned agent is told to
    skim this roster instead of reading the log, so the columns say who is
    changing what. Without lanes the table keeps its old shape."""
    head, sep, body = lines[:2], lines[2:4], lines[4:]
    out = head + [sep[0] + " Lane | Ahead/Dirty | Touching |",
                  sep[1] + "---|---|---|"]
    for line, r in zip(body, rows):
        cells = [(r.get(k) or "").replace("|", "/").strip() or "-"
                 for k in ("lane", "ahead_dirty", "touching")]
        out.append(line + " " + " | ".join(cells) + " |")
    return out


def sanitize_text(text: str) -> str:
    """Drop lone UTF-16 surrogates from a string. JSON (session files, MCP
    tool calls) legally carries them, but strict UTF-8 files and pipes REFUSE
    to encode them — an unsanitized task string once crashed the app at
    startup while rewriting the board roster."""
    try:
        return text.encode("utf-8", "replace").decode("utf-8")
    except Exception:
        return text


def split_log(text: str, keep: int = LOG_KEEP) -> tuple[str, list[str]]:
    """Split board text into (the board keeping its newest `keep` log
    entries, the lines moved out of it, oldest first). Nothing to move gives
    (text, []).

    An entry is a top-level "- " line plus every line under it up to the next
    one, so an entry an agent wrote by hand over several lines moves whole.
    The roster and the log's preamble (the lines above its first entry) stay.
    Every input line lands in exactly one output; the only line added is
    ARCHIVE_NOTE, put in the preamble the first time anything moves."""
    if LOG_HEADER not in text:
        return text, []
    head, log = text.split(LOG_HEADER, 1)
    # lines[0] is the rest of the header's own line, never an entry
    lines = log.split("\n")
    starts = [i for i, ln in enumerate(lines) if i and ln.startswith("- ")]
    keep = max(1, keep)
    if len(starts) <= keep:
        return text, []
    first, cut = starts[0], starts[-keep]
    preamble = lines[:first]
    if not any(ARCHIVE_FILENAME in ln for ln in preamble):
        last = max((i for i, ln in enumerate(preamble) if i and ln.strip()),
                   default=0)
        preamble.insert(last + 1, ARCHIVE_NOTE)
    kept = head + LOG_HEADER + "\n".join(preamble + lines[cut:])
    return kept, lines[first:cut]


class WorkspaceBoard:
    """Owns board.md for one workspace: roster (app-written) + log (agents)."""

    def __init__(self, project_path: str):
        self.project_path = project_path

    @property
    def dir(self) -> str:
        return os.path.join(self.project_path, BOARD_DIRNAME)

    @property
    def path(self) -> str:
        return os.path.join(self.dir, BOARD_FILENAME)

    @property
    def archive_path(self) -> str:
        return os.path.join(self.dir, ARCHIVE_FILENAME)

    @property
    def roster_path(self) -> str:
        return os.path.join(self.dir, ROSTER_FILENAME)

    def ensure(self) -> bool:
        """Create the board scaffold if missing. Returns False on failure
        (e.g. read-only or non-existent project dir).

        Never creates the project folder itself, only `.aihive` inside it.
        A `makedirs` here brought a renamed, moved or unmounted project
        folder back as an empty one whenever its parent existed, and agents
        then started in it as if nothing had happened."""
        if not os.path.isdir(self.project_path):
            return False
        try:
            # an existing .aihive needs no mkdir: in a project folder that
            # denies creating entries, mkdir fails with PermissionError even
            # though the board folder is already there and writable
            if not os.path.isdir(self.dir):
                try:
                    os.mkdir(self.dir)
                except FileExistsError:
                    if not os.path.isdir(self.dir):     # a file in its place
                        return False
            if not os.path.isfile(self.path):
                self._write(self._scaffold())
            return True
        except OSError:
            return False

    def _scaffold(self) -> str:
        return (f"# AI Hive: workspace coordination board\n\n"
                f"{ROSTER_BEGIN}\n{ROSTER_END}\n\n"
                f"{LOG_HEADER}\n\n_Agents append their activity below._\n"
                f"{ARCHIVE_NOTE}\n")

    def update_roster(self, rows: list[dict]) -> bool:
        """rows: [{name, role, provider, model, status, task}]. Rewrites only
        the roster block, preserving the agent-written activity log.

        The manager calls this on every status or title tick, so an unchanged
        roster is not written again: board.md is replaced only when its
        roster block actually differs.

        A board whose markers were lost (an agent edited it by hand) gets the
        roster back at the top, and every other line is kept. Rebuilding the
        scaffold here once dropped the whole activity log.

        The same table also goes to roster.md, in this same (serialized)
        call, for laned agents to read instead of the whole board."""
        if not self.ensure():
            return False
        block = self._render_roster(rows)
        self._write_roster_file(block)
        try:
            # tolerant read: a foreign agent writing mangled bytes to the
            # board must degrade its own entry, never break the roster
            with open(self.path, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except (OSError, UnicodeError):
            return False
        fresh = f"{ROSTER_BEGIN}\n{block}\n{ROSTER_END}"
        if ROSTER_BEGIN in text and ROSTER_END in text.split(ROSTER_BEGIN, 1)[1]:
            head, rest = text.split(ROSTER_BEGIN, 1)
            current, tail = rest.split(ROSTER_END, 1)
            if current == f"\n{block}\n":
                return True
            text = f"{head}{fresh}{tail}"
        elif not text.strip():
            text = self._scaffold().replace(f"{ROSTER_BEGIN}\n{ROSTER_END}",
                                            fresh)
        else:
            # a lone marker is AI Hive's own line, not content: drop it, or
            # the next split would pair it with the wrong partner
            body = "\n".join(ln for ln in text.split("\n")
                             if ln.strip() not in (ROSTER_BEGIN, ROSTER_END))
            if body.startswith("# "):     # keep the title line on top
                title, _, rest = body.partition("\n")
                rest = rest.lstrip("\n")
                text = f"{title}\n\n{fresh}\n\n{rest}"
            else:
                text = f"{fresh}\n\n{body}"
        return self._write(text)

    def _render_roster(self, rows: list[dict]) -> str:
        if not rows:
            return "## Agents\n\n_No agents yet._"
        lines = ["## Agents", "",
                 "| Agent | Role | Model | Status | Current task |",
                 "|---|---|---|---|---|"]
        for r in rows:
            icon = _STATUS_ICON.get(r.get("status", ""), "⚪")
            model = r.get("model") or r.get("provider") or ""
            # one line: a delivered task can span several, which would end
            # the table row early
            task = " ".join((r.get("task") or "").split()).replace("|", "/") or "-"
            if len(task) > TASK_CELL_MAX:
                task = task[:TASK_CELL_MAX - 3].rstrip() + "..."
            lines.append(f"| {r.get('name','?')} | {r.get('role','')} | "
                         f"{model} | {icon} {r.get('status','')} | {task} |")
        if any(r.get("lane") for r in rows):
            lines = _with_lane_columns(lines, rows)
        return "\n".join(lines)

    def _write_roster_file(self, block: str) -> bool:
        """roster.md: the roster table alone. Rewritten only when it changed."""
        text = sanitize_text(block + "\n")
        try:
            with open(self.roster_path, encoding="utf-8",
                      errors="replace") as f:
                if f.read() == text:
                    return True
        except OSError:
            pass
        try:
            tmp = self.roster_path + ".tmp"
            with open(tmp, "w", encoding="utf-8", errors="replace") as f:
                f.write(text)
            os.replace(tmp, self.roster_path)
            return True
        except (OSError, UnicodeError):
            return False

    def _write(self, text: str) -> bool:
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8", errors="replace") as f:
                f.write(sanitize_text(text))
            os.replace(tmp, self.path)
            return True
        except (OSError, UnicodeError):
            return False

    def append_activity(self, agent_name: str, message: str) -> bool:
        """Append one dated activity line to the ## Activity log section, via
        the app's serialized atomic write. Agents call this through the
        log_activity MCP tool instead of editing board.md directly, so
        concurrent writers can't interleave or clobber each other. The roster
        block (above the log) is never touched — the entry always lands at the
        end of the file, after all prior log content.

        The rotation to the archive happens here too, so it is serialized by
        the same thing that serializes the append: every caller (the bridge's
        log_activity executor, the auto-continue note) runs on the GUI
        thread."""
        message = " ".join(sanitize_text(message or "").split())  # one clean line
        name = sanitize_text(agent_name or "agent").strip() or "agent"
        if not message:
            return False
        if not self.ensure():
            return False
        try:
            with open(self.path, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except (OSError, UnicodeError):
            return False
        stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
        entry = f"- [{name}] {stamp} {message}"
        if not text.strip():
            text = self._scaffold()
        elif LOG_HEADER not in text:
            # the board lost its log heading (edited by hand): start a fresh
            # log at the end and keep everything above it. Replacing the file
            # with the scaffold here once dropped the whole board.
            text = text.rstrip("\n") + f"\n\n{LOG_HEADER}\n"
        text = text.rstrip("\n") + "\n" + entry + "\n"
        return self._write_rotated(text)

    def _write_rotated(self, text: str) -> bool:
        """Write the board keeping only its newest LOG_KEEP entries, after the
        older ones are safely in the archive. A rotation that can't reach the
        archive is skipped, never the append: the board just stays longer
        until the next one."""
        kept, moved = split_log(text)
        if not moved:
            return self._write(text)
        size = self._archive_append(moved)
        if size is None:
            return self._write(text)
        if self._write(kept):
            return True
        self._archive_truncate(size)   # the board still holds those entries
        return False

    def _archive_append(self, lines: list[str]) -> int | None:
        """Append `lines` to the archive, with its header when the file is new.
        Returns the archive's size before the append (what _archive_truncate
        restores), or None when nothing was appended."""
        path = self.archive_path
        try:
            size = os.path.getsize(path) if os.path.isfile(path) else 0
        except OSError:
            return None
        body = "\n".join(lines) + "\n"
        if size == 0:
            body = ARCHIVE_HEADER + body
        try:
            with open(path, "a", encoding="utf-8", errors="replace") as f:
                f.write(sanitize_text(body))
                f.flush()
                # on disk before board.md is replaced without these lines
                os.fsync(f.fileno())
            return size
        except (OSError, UnicodeError):
            self._archive_truncate(size)   # never leave half an append behind
            return None

    def _archive_truncate(self, size: int) -> None:
        try:
            with open(self.archive_path, "r+b") as f:
                f.truncate(size)
        except OSError:
            pass   # the entries are then in both files: duplicated, not lost

    def read_log_tail(self, max_lines: int = 40) -> list[str]:
        try:
            with open(self.path, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except (OSError, UnicodeError):
            return []
        if LOG_HEADER not in text:
            return []
        log = text.split(LOG_HEADER, 1)[1]
        entries = [ln.strip() for ln in log.splitlines()
                   if ln.strip().startswith("- ")]
        return entries[-max_lines:]


def git_changed_files(project_path: str, limit: int = 30,
                      timeout: float = 1.5) -> list[str]:
    """Best-effort repo-wide changed-file list (not per-agent attribution).

    NOTE: this spawns `git` and blocks — call it off the GUI thread's hot
    path (e.g. only from a slow timer, never on every status change).
    """
    from itertools import islice
    try:
        out = subprocess.run(
            ["git", "-C", project_path, "status", "--porcelain"],
            capture_output=True, text=True, timeout=timeout,
            creationflags=0x08000000)  # CREATE_NO_WINDOW
        if out.returncode != 0:
            return []
        # cap before materializing (avoid holding a huge untracked tree in a list)
        rows = (ln.rstrip() for ln in out.stdout.splitlines() if ln.strip())
        return list(islice(rows, limit))
    except (OSError, subprocess.SubprocessError):
        return []
