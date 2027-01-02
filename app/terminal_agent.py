"""TerminalAgent: the MODEL object behind one terminal card.

Owned by the workspace model (via WorkspaceManager), never by a widget —
cards merely subscribe to its signals. That ownership is what guarantees
hidden workspaces keep executing and collecting logs: destroying or
rebuilding a view can never touch the process.
"""

import os
import re
import time
import uuid
from collections import deque
from dataclasses import dataclass
from enum import Enum
from typing import Callable

from PySide6.QtCore import QObject, QTimer, Signal

from . import (accounts, prompt_cache, providers, scheduled_send,
               transcripts)
from .ansi_parser import _PARTIAL_RE as _ESC_PARTIAL_RE
from .coordination import sanitize_text
from .event_wait import SENDING, EventWait
from .scheduled_send import MISSED, PENDING, SENT, ScheduledMessage
from .process_worker import (AgentSpec, ProcessWorker, WorkerState,
                             describe_pid, is_job_tooling, is_shell_pid,
                             process_parent_id)
from .pty_worker import PtyWorker

LOG_CAP = 4000  # retained (stream, text) segments per agent
# a start held for a missing folder looks for it again at most this often:
# every keystroke on a stopped card is a start, and `isdir` on a network
# share that is offline can block the GUI thread for seconds
FOLDER_RECHECK_S = 3.0

# The providers whose CLI resumes a pinned conversation id, so an agent of
# theirs can be stopped to save memory and brought back exactly (see
# TerminalAgent.can_sleep).
SLEEP_PROVIDERS = ("claude", "gemini", "openai", "grok", "muse")


class AgentStatus(Enum):
    IDLE = "idle"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    EXITED_OK = "exited"
    EXITED_ERR = "exited-err"
    CRASHED = "crashed"
    FAILED = "failed"


class AssignmentState(Enum):
    """Orchestration lifecycle, distinct from process status: an interactive
    Claude process stays RUNNING even after finishing a task, so this is what
    says 'done / free for a new task'. Auto-created agents NEVER auto-close —
    they sit in COMPLETED/IDLE until the user closes or restarts them."""
    IDLE = "idle"                    # running, no assigned task
    AWAITING = "awaiting"            # spawned, waiting for its first task
    WORKING = "working"             # actively on an assigned task
    COMPLETED = "completed"         # finished its task, kept for review/reuse


ASSIGNMENT_LABEL = {
    AssignmentState.IDLE: "Idle",
    AssignmentState.AWAITING: "Awaiting Assignment",
    AssignmentState.WORKING: "Working",
    AssignmentState.COMPLETED: "Completed",
}


# Streams beyond the worker's stdout/stderr, rendered specially by cards.
STREAM_INPUT = "input"    # local echo of a submitted command
STREAM_SYSTEM = "system"  # lifecycle notices

# Handled locally: piped PS 5.1 can't Clear-Host ("host does not implement
# it"), so the console widget clears itself instead.
CLEAR_COMMANDS = {"cls", "clear", "clear-host"}

# Full-screen/TTY programs that cannot work over anonymous pipes.
TUI_PROGRAMS = {"vim", "vi", "nano", "htop", "top", "less", "ssh"}


PTY_BUFFER_CAP = 512 * 1024  # raw VT tail kept for fresh-card replay
PROMPT_MARK_CAP = 200        # prompt milestones kept per agent (FIFO)
PASTE_ON = "\x1b[200~"    # bracketed paste, opened by the view
PASTE_OFF = "\x1b[201~"   # ...and closed here (see submits_a_line)
NEWLINE_KEY = "\x1b\r"    # Shift/Alt+Enter: insert a newline, do not submit
REPLY_MARK_CAP = 200         # reply-finished milestones kept per agent (FIFO)

# "Busy" = the agent is actively streaming output (thinking, generating,
# running a command). An interactive process (Claude at its prompt, an idle
# shell) stays RUNNING indefinitely without doing anything, so process-alive is
# NOT a work signal — recent output is. If nothing streams for this long the
# agent is treated as standing by. Claude's working spinner ticks about once a
# second, so this window comfortably spans the gaps between token bursts.
BUSY_IDLE_MS = 2000

# The pty echoes the user's OWN keystrokes straight back as output — but that
# echo is not the agent working. Output arriving within this window of the last
# keystroke the user sent is treated as echo and does NOT light the "working"
# pulse (typing at an idle prompt made the sidebar row animate as if the agent
# were thinking). Genuine work outlasts the window, so a submitted prompt still
# pulses a beat later. Seconds, compared against time.time().
INPUT_ECHO_S = 0.8

# What the view sends for a focus change once the child asked for focus
# events (?1004, which Claude does). It goes through write() like a key and
# keeps the echo window, but it is not the user doing anything to the agent:
# counted as activity, every switch between cards, workspaces or apps gave
# the card left and the card landed on a fresh idle hour, and Free up RAM
# never slept an agent anyone looked at.
FOCUS_REPORTS = ("\x1b[I", "\x1b[O")

# A resize makes a full-screen TUI redraw its whole frame, and that redraw is
# not work either. Opening or closing the sidebar resizes every visible card,
# which used to light every idle workspace amber for the 2 s idle window.
# Output within this long of the last size change to the child does not start
# the "working" pulse. A pulse already running is untouched, and real work that
# outlasts the window still lights it, at most this much late. Claude waits
# about 520 ms for the size to settle before it redraws, and on a long
# conversation the redraw took up to 1.12 s to arrive (measured on claude
# 2.1.353 to 2.1.358). Seconds.
RESIZE_REDRAW_S = 1.5

# A resize leaves a Claude card's scrollback at the old size. Claude reprints
# the WHOLE conversation on every resize, but ConPTY forwards only what fits
# its own buffer, which is the card's height: it erases its rows and paints
# the last screenful. Everything above that stays wrapped at the old width,
# and its tail repeats at the top of the new screen. Measured on claude
# 2.1.296: a 40-row pty widened from 80 to 170 columns sent 40 rows, a
# 300-row pty sent the whole conversation, banner included. So once a resized
# Claude agent is idle, `_begin_reflow` gives the child this many extra rows
# for one reprint, and the card's own rows again once it has arrived. The
# same as TerminalView.HISTORY_LINES: rows past it scroll out of reach.
REFLOW_EXTRA_ROWS = 2000
# ...but never taller than this. Claude answers a resize to at most 2048 rows
# with the whole conversation, and one to 2049 rows or more with nothing at
# all (measured on claude 2.1.302 and 2.1.304, at 79, 100 and 120 columns).
# A card over 48 rows asked for its rows + REFLOW_EXTRA_ROWS, got no reprint,
# and lost its scrollback to the next hint Claude redrew (see
# _reprint_start).
REFLOW_MAX_ROWS = 2048
# Quiet after the last resize before a reflow starts, so dragging a window
# edge or a retile costs one reprint and not one per step. ms.
REFLOW_DELAY_MS = 600
# How often a due reflow looks again while the agent is not idle (a reply
# streaming, a turn open, the TUI still booting). ms.
REFLOW_RETRY_MS = 1000
# The tall reprint has arrived once its frame is drawn and the child is this
# quiet. ms.
REFLOW_QUIET_MS = 350
# ...and a child that never answers, or whose reprint never ends, gets its own
# rows back this long after the tall size went out, or after the reprint
# started. ms.
REFLOW_MAX_MS = 5000
# Written into the agent's own pty stream around a reflow, never by a child,
# so the live view and every replay of the stream act at the same byte. The
# view drops the old scrollback at BEGIN and lines its screen up with
# conhost's at END (see TerminalView._apply_reflow_marker).
REFLOW_BEGIN = "\x1b]7766;aihive-reflow-begin\x07"
REFLOW_END = "\x1b]7766;aihive-reflow-end\x07"
# conhost answers the tall resize by repainting its rows from the home
# position: ESC[H, then each row erased, then the reprint (captured from
# claude 2.1.296 to 2.1.358). A hint or spinner Claude redraws in place
# moves the cursor relative to where it is and never homes it.
_REPAINT_HOME = "\x1b[H"
# The home and the row erases after it. There is one erase per row of the size
# the frame answers, so their number tells the tall reprint (2003 to 2048)
# from a late answer to the resize before it (the card's rows).
_ERASE_RUN_RE = re.compile(r"\x1b\[H((?:\x1b\[2?K|\x1b\[1?B)*)")
# what a read can end on while such a run may still go on
_ERASE_PARTIAL_RE = re.compile(r"(?:\x1b(?:\[[12]?)?)?\Z")
# More erased rows than any card has, fewer than any tall size.
REFLOW_MIN_ERASED = REFLOW_EXTRA_ROWS // 2
_FRAME_START = "\x1b[?25l"      # conhost hides the cursor to start a frame
_FRAME_END = "\x1b[?25h"        # ...and shows it again to end one


def _home_prefix_len(text: str) -> int:
    """How many chars at the end of `text` could begin _REPAINT_HOME."""
    for n in range(len(_REPAINT_HOME) - 1, 0, -1):
        if text.endswith(_REPAINT_HOME[:n]):
            return n
    return 0


# the alternate screen: Claude's fullscreen renderer keeps no terminal
# scrollback there, so it has nothing to reflow
_ALT_SCREEN_RE = re.compile(r"\x1b\[\?(?:1049|1047|47)([hl])")

# The private modes TerminalView acts on. A TUI sets them once, at startup, so
# a replay of only the stream's tail has to be told them (see replay_modes).
_VIEW_MODES = frozenset(("1", "47", "1000", "1002", "1003", "1004", "1006",
                         "1047", "1049", "2004"))
_MODE_SET_RE = re.compile(r"\x1b\[\?([0-9;]+)([hl])")
_MODE_PARTIAL_RE = re.compile(r"\x1b(?:\[(?:\?[0-9;]{0,40})?)?\Z")


def _note_modes(modes: dict, text: str) -> None:
    """Take the mode switches in `text` into `modes`, the latest one last."""
    for params, hl in _MODE_SET_RE.findall(text):
        for mode in params.split(";"):
            if mode in _VIEW_MODES:
                modes.pop(mode, None)
                modes[mode] = hl

# While a submitted turn is open (`_awaiting_reply`: from the submit until
# Claude's Stop hook or the finished-reply chime), output in a redraw window
# counts as work, so a short reply, or a reply resuming after a tool's quiet
# spell, still lights the pulse and settles its turn. A turn that never ends
# that way (a submit whose only output was its echo) stops holding the check
# once it has been quiet this long, so it can't disable it for good. Seconds,
# from the later of the submit and the turn's last work.
TURN_QUIET_S = 120.0
# How long after the user's /clear output can still be its redraw. It normally
# ends at the first settle (_on_idle_timeout); this bounds a redraw that fell
# whole into the echo window, which arms no settle. Past it, output is Claude
# replying on its own (a background task finished).
CLEAR_REDRAW_S = 15.0

# Extra quiet, on top of BUSY_IDLE_MS, before a submitted turn of a provider
# WITHOUT a Stop hook (Codex, Gemini, Grok) counts as a finished reply and
# rings the reply chime. A settle alone is 2 s of silence, which every tool
# call longer than that also produces, so ringing on it would chime mid-reply.
# Claude needs none of this: its Stop hook marks the real end (note_turn_ended).
REPLY_QUIET_MS = 4000

# How long a job's process count must stay above this agent's learned resting
# level, while the agent itself is NOT busy, before it's flagged as "idle but
# a background command it started is still running." Debounced like
# BUSY_IDLE_MS so a process that comes and goes quickly (git, rg) never
# flickers the indicator.
BG_SHELL_DEBOUNCE_S = 5.0

# baseline learning is deliberately deferred for this long after (re)start:
# ConPTY's own helper processes (conhost/OpenConsole) can still be spinning up
# right when the job is first assigned, so a sample taken too early can read
# LOWER than true steady state -- and since the baseline only ever ratchets
# DOWN (see poll_bg_shell), one too-early low sample becomes a permanent
# floor a perfectly idle agent can never satisfy again (this was a live-
# reported bug: an agent with nothing running kept showing the gear badge).
# Giving the process tree a moment to settle before the first sample avoids
# seeding a baseline that is wrong for the agent's entire remaining lifetime.
BG_SHELL_WARMUP_S = 6.0

# ...but the warmup alone was not enough (live-reported again: an agent's job
# settled at count=3 while its baseline had locked onto 1). The board bridge
# every Claude agent gets (`log_activity`, spawned as a python child of the
# claude.exe process) itself double-forks a second interpreter, and on a slow
# machine -- e.g. right after a full reboot, cold disk caches, AV scanning --
# that second fork can still be missing when the FIRST post-warmup sample is
# taken. Since that single sample became a permanent floor, the badge could
# never clear again for the rest of that agent's life. So baseline learning
# gets a further settle window on top of the warmup: for this long AFTER
# warmup ends, a sample still sets the baseline outright (tracking the latest
# count, not just ratcheting it down) instead of being compared for "extra",
# so a late-arriving steady-state process is absorbed as normal rather than
# flagged forever. Only once BOTH windows have elapsed does the baseline
# switch to ratchet-down-only, which is what protects a genuine long-running
# background job started later from ever being silently absorbed as "the new
# normal". Even this window lost the bridge on a launch of 15 agents at once
# (it came up 25 to 39 s in), so the bridge is now left out of the count by
# name (process_worker.is_hive_bridge) and the window only covers other
# late children.
BG_SHELL_SETTLE_S = 10.0

# How long a command that just ended keeps its agent out of Free up RAM's
# sleep, and how long after it the agent's output counts as a reply. Claude
# answers the end of a background command on its own, so no submit moves the
# idle clock, and an agent long past its hours would otherwise be stopped as
# it picks the work back up. Seconds.
SLEEP_AFTER_COMMAND_S = 120.0

# Where a job member came from (_ShellJob._job_line)
_LINE_CLI = "cli"
_LINE_SHELL = "shell"
_LINE_BROKEN = "broken"

# `request_repaint` holds the child one row shorter until its redraw for that
# size starts (it homes the cursor, _REPAINT_HOME), then until it has been
# quiet this long. A long conversation's redraw comes in several reads, and a
# home left over from it would pass for the redraw after the row came back.
# Never a fixed hold from the resize: Claude redraws only
# once the size has stood still for about half a second (520 to 600 ms, at
# times over a second, on claude 2.1.353 to 2.1.358; 2.1.316 took ~100 ms).
# The row used to come back after a fixed 120 ms, so Claude saw no change,
# drew nothing, and a stranded input box stayed where it was. Short, because
# output that scrolls the shorter child meanwhile scrolls the card a row
# less. ms.
REPAINT_RESTORE_MS = 50
# ...and a child that never homes the cursor, or never goes quiet, gets its
# row back this long after it was taken. ms.
REPAINT_HOLD_MAX_MS = 2500
# Claude's redraw for the row that came back is in once it has started and the
# child is this quiet. Then REPAINT_DONE goes into the stream. ms.
REPAINT_QUIET_MS = 300
# ...and a child that never redraws, or never goes quiet, gets the marker this
# long after the row came back. ms.
REPAINT_MAX_MS = 2500
# At most one RENDER-DUP line and dump per agent this often
# (see note_render_dup). Seconds.
RENDER_DUP_REPORT_S = 600.0
# Written into the agent's own pty stream once a `request_repaint` redraw is
# in, like the REFLOW markers. The view takes the rows the redraw brought
# back onto the screen out of the scrollback there
# (TerminalView._pull_back_redrawn).
REPAINT_DONE = "\x1b]7766;aihive-repaint-done\x07"

# How long after a launch a Gemini agent's output can still be its previous
# conversation being redrawn (`agy --continue`). A quota message inside this
# window is treated as the cut-off that ENDED that conversation rather than a
# live one — see `_replay_cut_off`. Generous on purpose: mistaking a live
# refusal for a replayed one only probes the quota sooner, and a still-spent
# quota corrects the retry time itself.
LIMIT_REPLAY_S = 120.0

# How much of the settled screen counts as "the conversation ended here" for
# that replay. The message wraps over three rows and the prompt plus footer sit
# below it, so this is a handful of lines of CONTENT, not the 40 the detector
# searches: anything further up has real work after it and is history.
LIMIT_REPLAY_TAIL_LINES = 12

# How close to a latched cut-off's reset another banner naming the SAME clock
# still counts as that cut-off redrawn rather than a new one. See
# `_echoes_last_clock` for why 12 h is safe in both directions.
LIMIT_ECHO_WINDOW_S = 12 * 3600
# How far a banner's clock may sit from the latched reset epoch and still name
# it. The banner prints a minute while the account reading carries seconds
# (21:49:59.6 for "9:50pm"), and the next window can't reset within 5 hours.
LIMIT_ECHO_SLACK_S = 300

# strips escape sequences so on-screen TEXT can be matched: the raw stream
# positions words individually ("trust\x1b[20Gthis\x1b[25Gfolder"), so a
# phrase can never be matched against raw bytes
_CSI_RE = re.compile(r"\x1b\[[0-9;?<>=]*[@-~]|\x1b[()][AB0]"
                     r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?")

# --- "waiting for the user" detection (Claude prompts/questions) ---
# Claude emits no machine-readable "I'm waiting" event, so we scrape the settled
# screen (gated on the idle timer so a half-drawn frame never trips it). A
# A real interactive menu (permission prompt OR AskUserQuestion) is TWO things
# together: a numbered-option list (`1. Yes` / `2. No…`) AND a SELECTION CARET
# (`❯`/`>`) drawn on the currently-highlighted option. The caret is the
# discriminator: an agent's OWN prose routinely contains numbered lists and
# "do you want…/proceed?" phrasing, but never a selection caret in front of a
# numbered option — so keying off the caret stops the "?"/chime from
# false-firing on ordinary output (which it did). Heuristic and non-blocking: a
# missed exotic prompt just doesn't light up.
_NUM_OPTION_RE = re.compile(r"(?m)^\s*[>❯❱│┃|]*\s*\d+\.\s+\S")
# a numbered option with a selection caret in front (optionally past box
# borders) — the highlighted row of a live menu, absent from plain prose lists
_OPTION_CARET_RE = re.compile(r"(?m)^[\s│┃|]*[>❯❱]\s*\d+\.\s+\S")

# The footers under a question's and a plan's menu, despaced (Claude 2.1.353 to
# 2.1.358): "↑/↓ to navigate · enter to select · esc to cancel" and "ctrl+g to
# edit in Notepad · <plan file> · esc to cancel". Both halves count: other
# numbered dialogs (the plan-limit menu, folder trust, the model picker) also
# end in "esc to cancel", under an "enter to confirm" or the like.
_TOOL_MENU_FOOTER_RE = re.compile(
    r"(?:entertoselect|ctrl\+gtoeditin).{0,300}esctocancel$")
# How far above that footer the menu's caret can sit. A fresh question has it
# on option 1, with every wrapped description below it.
_TOOL_MENU_LINES = 60

# Codex does say when it waits: the terminal title it sets (OSC 0) reads
# "[ ! ] Action Required | <thread> | <folder>" while an approval or question
# is open, and blinks to "[ . ] Action Required" once a second until the user
# answers (measured on codex-cli 0.162.0). The scrape above can't serve Codex.
# It draws with absolute cursor moves and never writes a newline, so the
# escape-stripped tail has no lines to match, and the blink is output every
# second, so the 2 s settle the scrape waits for never comes while it waits.
_OSC_TITLE_RE = re.compile(r"\x1b\][02];([^\x07\x1b]*)(?:\x07|\x1b\\)")
# Anchored on the marker Codex puts in front, because the thread name and
# the folder that follow it are free text and can say "Action Required" too.
_CODEX_ATTENTION_RE = re.compile(r"\s*\[ [!.] \] Action Required\b")
# Longest partial escape held for the next chunk, in case a read split it
# (see _on_pty_output). A title is far shorter; anything longer is not one.
_ESC_CARRY_MAX = 512

# Claude's input-box footer rotates through several hints; ANY of them means
# the prompt is live and will accept typing. Only "? for shortcuts" was matched
# originally, which made readiness a coin-flip on whatever the rotation happened
# to be showing (a restored agent sat "not ready" indefinitely — see
# _on_pty_output). Kept lowercase; matched against the lowered tail. Chosen to
# be footer-specific rather than words an agent might write in ordinary prose,
# since a false positive here would deliver a task into a dialog.
_CLAUDE_READY_HINTS = (
    "? for shortcuts",
    "shift+tab to cycle",
    "for agents",
    "auto mode on",
    "ctrl+t to show tasks",
)


def _despace(text: str) -> str:
    """Lowered, with every run of whitespace removed. Readiness matching runs
    through this on both sides -- see TerminalAgent._has_ready_hint for the
    renderer difference that makes it load-bearing."""
    return _WS_RE.sub("", text.lower())


_WS_RE = re.compile(r"\s+")
_READY_HINTS_DESPACED = tuple(_despace(h) for h in _CLAUDE_READY_HINTS)

# A dialog Claude can draw BEFORE its prompt, which waits for the user: the
# folder-trust dialog (every new lane is a folder Claude has not seen) and the
# --add-dir one after it. "Enter to confirm" is their footer from 2.1.290 on,
# "trust this folder" the option 2.1.283 drew without that footer. Lowered,
# matched despaced like the ready hints. Not readiness: a task typed into the
# dialog is lost (see _on_pty_output).
_CLAUDE_BOOT_DIALOG_HINTS = ("enter to confirm", "i trust this folder")
_BOOT_DIALOG_HINTS_DESPACED = tuple(_despace(h)
                                    for h in _CLAUDE_BOOT_DIALOG_HINTS)

# --- submitting a typed task ---
# A task is typed, then submitted with a SEPARATE Enter. Claude Code reads a
# CR that arrives in the same stdin chunk as the text as part of a paste: it
# inserts a newline into the input box and the task never runs. A fixed beat
# between the two writes is not enough on its own. Right after its first frame
# in a fresh git folder, Claude's event loop can stall for longer than the
# beat (measured 570 ms on CLI 2.1.288, 6 of 6 runs), so text and CR pile up
# unread and arrive as one chunk. So for Claude the Enter waits until Claude
# has drawn the typed text in its input box, which proves it consumed the text
# in an earlier read, and never goes sooner than TASK_SUBMIT_MS. If the echo
# matcher misses, the Enter goes after TASK_ECHO_TIMEOUT_MS anyway, which is
# the old fixed-beat behavior.
# Codex needs the same wait. It gets the text as single keys and takes a fast
# run of them for a paste, in which an Enter is a new line. Codex 0.180 drew a
# typed line 690-805 ms after it was written, so the Enter sent at 350 ms
# landed inside the run every time and the text stayed in the box. Its paste
# window stays open a moment after the last key, so the Enter also waits
# CODEX_ECHO_BEAT_MS past the echo. Other TUIs keep the plain beat.
# One typed submit is in flight at a time, for every provider (`nudge`
# refuses meanwhile): two bodies typed before either Enter reach the child as
# ONE prompt, which is how two scheduled sends due together used to combine.
TASK_SUBMIT_MS = 350
TASK_ECHO_TIMEOUT_MS = 5000
CODEX_ECHO_BEAT_MS = 300
# How much of the task's first line must show up. Short, so an input box that
# wraps the line still draws it in one piece.
TASK_ECHO_CHARS = 12
# What Claude and Codex draw instead of the text when they collapse a long
# paste ("[Pasted text #1 +12 lines]", "[Pasted Content 1234 chars]"),
# despaced like the output it is matched in.
_PASTED_PLACEHOLDERS = ("[pastedtext", "[pastedcontent")


def _echo_wait_ms(provider: str) -> int:
    """The longest a typed task's Enter waits for the CLI to draw the text,
    0 for a CLI whose Enter goes at the plain beat."""
    if provider == "claude":
        return TASK_ECHO_TIMEOUT_MS
    if provider == "openai":
        return TASK_ECHO_TIMEOUT_MS + CODEX_ECHO_BEAT_MS
    return 0


def _echo_needle(text: str) -> str:
    """The part of `text` the CLI's input box must show before Enter may
    follow: the start of its first non-blank line, despaced like the output
    it is compared with (the classic renderer moves the cursor instead of
    writing spaces, see TerminalAgent._has_ready_hint)."""
    for line in text.splitlines():
        if line.strip():
            return _despace(line)[:TASK_ECHO_CHARS]
    return ""


@dataclass(eq=False)
class _PendingSubmit:
    """One typed task waiting for its Enter. Compared by identity: two
    deliveries of the same text are still two Enters."""
    gen: int          # TerminalAgent._submit_gen when it was typed
    needle: str
    tail: str = ""    # escape-stripped output since it was typed
    seen: bool = False    # the text has been drawn
    echoed: bool = False  # ...and `beat_ms` has passed since
    floor: bool = False   # TASK_SUBMIT_MS has passed
    # Claude and Codex: the Enter also waits for the echo. Other TUIs submit
    # at the floor.
    wait_echo: bool = True
    beat_ms: int = 0      # Codex: how long after the echo the Enter goes
    # told once whether the Enter was written (True) or dropped (False)
    on_done: "Callable[[bool], None] | None" = None
    # walltime after which the Enter is dropped instead of written (0: none).
    # A PC that suspends between the text and its Enter must not submit it
    # hours later on wake.
    deadline: float = 0.0

# --- "this agent was cut off by the plan limit" detection ---
# WHICH agents to resume when the window reopens. The plan-usage reading
# (app/claude_usage.py) is ACCOUNT-wide — it says the account is out and until
# when, never which agents were mid-turn — so attribution comes from the
# screen, LATCHED THE MOMENT THE CUT-OFF IS DRAWN. The patterns themselves live
# in `limit_banner` because `transcripts` (Qt-free) must match the same thing
# off disk; see that module for which signal is authoritative and why.
#
# Two hard-won rules, both from live misses:
#  * Latch on the OUTPUT BURST, not on the idle-timer settle. The cut-off lands
#    right after the user submits a prompt — exactly when `_mark_busy` treats
#    output as keystroke echo and skips arming that timer — and a silently
#    parked agent then emits nothing more to arm it, so the settle never comes.
#  * Never re-derive it later from `_screen_tail`: that is a 4000-char ROLLING
#    buffer, and hours of idle redraws evict the banner entirely.
#  * The banner is not evidence that the cut-off is HAPPENING NOW, only that
#    one happened. It stays on screen (and is re-emitted by every frame
#    repaint) long after a resume, so it must never re-latch an agent that has
#    already been resumed off it — see `_scrape_limit`.
from .limit_banner import (LIMIT_MENU_RE, LIMIT_PROVIDERS,  # noqa: F401
                           banner_clock_key, banner_clock_text, banner_due_now,
                           banner_line, banner_reset_at, banner_window,
                           CODEX_LIMIT_RE, codex_banner_complete,
                           codex_banner_line, codex_reset_at,
                           gemini_banner_line, gemini_reset_at,
                           is_limit_screen, parse_reset_clock,
                           reset_is_dated, same_banner)


@dataclass
class PromptMark:
    """One "the user submitted a prompt here" milestone on the scrollbar.

    `pos` is a CHARACTER offset into this agent's pty stream, not a screen
    line, because screen lines do not survive a card rebuild: a new
    TerminalView starts with `pushed == 0` and re-feeds the replay buffer, so
    the only coordinate both sides can agree on is how far into the stream the
    submit happened (see TerminalCard._replay_with_marks).

    `uid` is the key any per-card map must use. `id(mark)` cannot be: marks are
    FIFO-capped, and CPython reuses an address once the object is collected, so
    a dropped mark can hand its id to a new one, which would then silently
    inherit the dropped marker's line. `pos` is not unique either (two submits
    with no output between them share an offset).

    `seq` orders it against a ScreenSize at the same `pos`: a resize changes
    the rows a mark anchors to, so a replay has to apply the two in the order
    they happened (see TerminalAgent._order_seq).

    `kind` is MARK_PROMPT for a prompt the user typed and MARK_ANSWER for the
    answers to one of Claude's AskUserQuestion forms (note_answer_submitted).
    They share the list, the cap and the `pos` reasoning. The kind picks the
    dot's colour and the anchor a replay uses
    (TerminalView.answer_echo_line)."""

    uid: int
    pos: int
    text: str
    ts: float
    seq: int = 0
    kind: str = "prompt"


MARK_PROMPT = "prompt"
MARK_ANSWER = "answer"
# an answer mark's tooltip when the hook carried no answers, and a recovered
# answer row's (TerminalCard._refresh_marks): one dot, one wording
ANSWER_TEXT = "Answered a question"


@dataclass
class ReplyMark:
    """One "a reply finished here" milestone, rendered inline in the terminal
    right above the input box (see TerminalView.reply_anchor_line) rather than
    on the scrollbar. Mirrors PromptMark's shape and the same `pos`/`uid`
    reasoning -- a character offset into the pty stream survives a card
    rebuild where a screen line does not, and `uid` (never `id()`) is the only
    safe FIFO-capped key. `seq` is PromptMark's tie-breaker."""

    uid: int
    pos: int
    ts: float
    seq: int = 0


@dataclass
class ScreenSize:
    """The card's terminal took this size at stream offset `pos`.

    The raw pty stream only means what it meant at the size it was drawn
    for. Claude's classic renderer erases its live frame by moving the cursor
    up one row per line it drew, counted at the width it was told. Replayed
    at another width, every frame wraps onto more or fewer rows than that
    count, the erase stops short, and each older frame of a streaming reply
    stays stacked above the next one. That is how a card rebuild or a width
    change used to show a reply's text doubled. Measured on a real capture
    (claude 2.1.296, a 40-line reply at 120 cols, then 60): replayed flat at
    60 cols it painted 210 rows, garbled; replayed with this resize at its
    offset, 93 rows, the same as the live screen.

    Recorded from `TerminalAgent.resize`, the view's own size request, so a
    replay repeats the live VIEW's feeds and resizes, not the child's internal
    screen. Bytes that were in flight when the size changed are counted on
    the new side, which is what the live view did with them too."""

    pos: int
    seq: int
    rows: int
    cols: int


def submits_a_line(data: str) -> bool:
    """Does this write actually SUBMIT what is in the child's input box?

    A BARE carriage return does, and nothing else here. Two lookalikes are
    dropped first because both INSERT a newline instead:

    * a CR inside a bracketed paste -- Claude Code reads it as part of the
      pasted text, which is the very trap `_write_task_to_pty` sends its own
      CR a beat later to avoid, and the reason a PromptMark is never minted
      from `agent.write`;
    * ESC-CR, what the view sends for Shift/Alt+Enter (see
      TerminalView._sequence_for), and a plain LF, what it sends for
      Ctrl+Enter. Those are how a multi-line prompt is typed."""
    while True:
        start = data.find(PASTE_ON)
        if start < 0:
            break
        end = data.find(PASTE_OFF, start)
        if end < 0:
            data = data[:start]
            break
        data = data[:start] + data[end + len(PASTE_OFF):]
    return "\r" in data.replace(NEWLINE_KEY, "")


@dataclass(frozen=True)
class _ShellJob:
    """A plain snapshot for the gear poll. Only the GUI thread touches
    the agent and its job handle. Process metadata can take seconds to
    read, so the timer hands these values to a worker."""
    ids: tuple[int, ...]
    root: int | None
    claude: bool
    submitted: bool
    settling: bool
    generation: int

    def classify(self):
        line = self._job_line()
        tooling = self.overhead(line)
        # During settle, before a first submit the agent hasn't run a
        # command. Afterwards never adopt a shell or anything under one,
        # even if a previous sample had already learned it as overhead.
        adopted = None
        if self.settling:
            adopted = {p for p in self.ids
                       if not self.submitted or line(p) != _LINE_SHELL}
        return tooling, adopted

    def _job_line(self):
        """A function telling where a member of `ids` came from, walking up
        its parents: _LINE_CLI when they reach the agent with no shell on the
        way, _LINE_SHELL when one is on the way, _LINE_BROKEN when the walk
        stops at a parent that can't be read or has left the job."""
        root = self.root
        members = set(self.ids)
        verdict: dict[int, str] = {}

        def line(pid: int, depth: int = 0) -> str:
            if pid == root:
                return _LINE_CLI
            if pid not in verdict:
                if is_shell_pid(pid):
                    verdict[pid] = _LINE_SHELL
                else:
                    parent = process_parent_id(pid)
                    verdict[pid] = (_LINE_BROKEN
                                    if parent not in members or depth > 32
                                    else line(parent, depth + 1))
            return verdict[pid]

        return line

    def overhead(self, line=None) -> set[int]:
        """The members of `ids` that are never work: tooling, and for Claude
        whatever its parents reach it through with no shell on the way.
        Claude runs every command through a shell (measured on 2.1.318:
        bash, or cmd then PowerShell), so those are its own: an MCP server
        that came up late or got replaced, a git it runs for itself. They
        lit the gear for good and kept the agent awake. A broken line is not
        overhead, since that can be a server whose shell has exited. The
        other CLIs' commands aren't known to go through a shell (`cmd /c`
        isn't one, see _SHELL_IMAGES), so nothing extra is theirs."""
        overhead = TerminalAgent._job_tooling_pids(self.ids)
        if self.claude:
            line = line or self._job_line()
            overhead |= {p for p in self.ids
                         if p != self.root and line(p) == _LINE_CLI}
        return overhead


class TerminalAgent(QObject):
    output_segment = Signal(str, str)   # stream, text (line mode)
    pty_output = Signal(str)            # raw VT stream (pty mode)
    status_changed = Signal(object)     # AgentStatus
    task_changed = Signal(str)          # current-task text
    font_changed = Signal(int)          # per-agent console font px
    assignment_changed = Signal(object)  # AssignmentState
    name_changed = Signal(str)          # user manual display-name rename
    cleared = Signal()                  # console was cleared locally
    activity_changed = Signal(bool)     # busy (streaming output) vs standby
    waiting_changed = Signal(bool)      # waiting for the user (prompt/question)
    summary_changed = Signal(str)       # displayed summary (AI title or task)
    tokens_changed = Signal(str)        # context-usage badge text ("" = hide)
    model_changed = Signal(str)         # live model/effort badge text ("" = hide)
    cache_changed = Signal(str)         # prompt_cache state ("" = unknown)
    limit_blocked_changed = Signal(bool)  # cut off by the plan limit (latched)
    # idle (not streaming output) but a background command it started is
    # still running -- see poll_bg_shell(). Transient, like activity/waiting.
    bg_shell_changed = Signal(bool)
    # the running child is outside its Windows Job Object (assign failed):
    # no crash cleanup of its tree, no gear count. Transient, never dirty.
    job_degraded_changed = Signal(bool)
    # the child TUI's input prompt went interactive (or was re-armed by a
    # (re)start). Purely a VIEW signal — the card uses it to lift its boot
    # veil — and, like activity/waiting, it must never mark the session dirty.
    prompt_ready_changed = Signal(bool)
    # the child drew a dialog that waits for the user before its prompt (the
    # folder-trust one). Once per fresh start, never on a resume (its replay
    # is old text, see _dialog_watch). VIEW only like prompt_ready_changed:
    # the card lifts its boot veil so the dialog can be answered.
    dialog_before_prompt = Signal()
    # `start_coming()` flipped: a held or queued agent that is about to start
    # (its card shows the loader) or one held for good (its card shows the
    # stopped banner). VIEW only, never persisted.
    start_coming_changed = Signal(bool)
    # the deferred-message queue changed (added/cancelled/sent/missed). NOT a
    # countdown tick: this list IS persisted, so the manager wires this to a
    # save, and a per-second tick on that would rewrite session.json all day.
    scheduled_changed = Signal()
    # a queued message went into or out of flight (ScheduledMessage.in_flight).
    # Transient, so it never reaches the manager's save: only an open list
    # listens.
    scheduled_flight_changed = Signal()
    # what a message waiting for lanes shows (EventWait.status/level). VIEW
    # only: a changed wait itself goes through scheduled_changed.
    event_status_changed = Signal()
    # a prompt milestone was added or the set was cleared. TRANSIENT like
    # activity_changed: milestones are never persisted (the transcript is the
    # durable record of a conversation, and a stored marker list would go stale
    # exactly the way a stored limit latch does), so this must NEVER be wired
    # to a save.
    prompt_marks_changed = Signal()
    # a reply-finished milestone was added or the set was cleared. Same
    # transient contract as prompt_marks_changed -- never persisted, never
    # wired to a save.
    reply_marks_changed = Signal()
    # a turn somebody asked for has ended and the agent is not asking anything
    # back: the reply chime's cue. At most once per submitted turn. Claude's
    # comes from its Stop hook (note_turn_ended), the others' from
    # REPLY_QUIET_MS of silence after a settle (_on_reply_quiet).
    reply_finished = Signal()
    # the open submitted turn ended (Claude's Stop hook, REPLY_QUIET_MS of
    # quiet for the others, or a submit no child received). Unlike
    # reply_finished it fires for a question too, and it is what tells a card
    # the turn's reply is final enough to look up in the transcript (see
    # TerminalCard._rescan_recovery). Transient view signal, never saved.
    turn_closed = Signal()
    # the user pressed Enter on a prompt of their own (note_prompt_submitted).
    # Transient, for the event log only; never wired to a save.
    user_prompted = Signal(str)
    # the agent's live conversation was REPLACED (/clear, or a /resume onto a
    # different session), so the scrollback behind the current screen belongs
    # to a conversation that is no longer on display. Transient view signal.
    conversation_replaced = Signal()
    # a Restart's new child is starting on a blank screen: the card must wipe
    # its view too, or the new TUI paints over the old frame from the old
    # cursor (see _on_worker_state). Transient view signal.
    screen_reset = Signal()
    # Options > Free up RAM put this agent to sleep (True) or something
    # started it again (False). The save reads is_asleep() through the
    # status change that comes with it, so this one is view only.
    asleep_changed = Signal(bool)
    # a start or restart got past every hold and is about to build the
    # child's command line: the manager gives the agent the workspace board
    # it could not have while the workspace folder was away
    starting = Signal()
    # the start hold's reason changed or the hold went: a terminal card
    # shows it on its stopped banner, since a notice reaches only line mode
    start_hold_changed = Signal()
    cli_wait_changed = Signal()       # cli_wait_text has other words

    def __init__(self, spec: AgentSpec, parent: QObject | None = None):
        super().__init__(parent)
        self.id = uuid.uuid4().hex
        self.spec = spec
        self.is_pty = bool(spec.pty)
        self.status = AgentStatus.IDLE
        self.current_task = ""              # user/agent-set, feeds the board
        self._ai_title = ""                 # Claude's live conversation title
        self._token_used = 0                # last-turn context occupancy (tokens)
        self._token_window = 0              # sized context window for the model
        # is the conversation still in Claude's prompt cache (prompt_cache).
        # Transient, like the badge it sits beside
        self._cache_reading = None
        self._cache_login = None            # the account that turn ran on
        self._cache_state = ""              # last state emitted
        # what the agent is ACTUALLY running on, which the user can change
        # mid-session with /model and /effort. Seeded from the launch flags so
        # the card is never blank, then kept true by the manager's transcript
        # poll. Transient: never written back to spec (that is the persisted
        # command line) and never marks the session dirty.
        self._seed_live_state()
        self.assignment = AssignmentState.IDLE  # task-assignment lifecycle
        self.auto_created = False  # only ever restored from older sessions
        self.autostart_on_restore = False  # set from persisted run state
        # ...and whether it was asleep (Options > Free up RAM) at that save
        self.restored_asleep = False
        self.log: deque = deque(maxlen=LOG_CAP)  # line-mode segments
        self._pty_buffer: list[str] = []         # pty raw tail (for replay)
        self._pty_bytes = 0
        # Stream coordinates for prompt milestones. _pty_total counts EVERY
        # character this agent has ever emitted and is never trimmed;
        # _pty_dropped counts what has aged out of the front of _pty_buffer.
        # The difference is what turns a mark's absolute stream position into
        # an offset within pty_replay() -- see replay_marks.
        self._pty_total = 0
        self._pty_dropped = 0
        # the private modes set by those aged-out bytes, and the start of an
        # escape the cut left at their end (see replay_modes)
        self._dropped_modes: dict[str, str] = {}
        self._dropped_tail = ""
        self._prompt_marks: list[PromptMark] = []
        self._mark_seq = 0     # monotonic; source of PromptMark.uid
        self._reply_marks: list[ReplyMark] = []
        self._reply_mark_seq = 0   # monotonic; source of ReplyMark.uid
        # the sizes the card's terminal took, in stream order (see ScreenSize)
        self._geometry: list[ScreenSize] = []
        self._view_size: tuple[int, int] | None = None
        # one counter across marks AND sizes: their `seq` breaks ties at one
        # stream offset
        self._order_seq = 0
        self._pty_seed = ""    # restored screen, until a child draws over it
        self._fresh_screen = False    # a Restart's child has not started yet
        self._launch_notices: list[str] = []   # held for it (_launch_notice)
        self._prompt_ready = False    # the TUI's input prompt is interactive
        self._ready_tail = ""         # rolling stripped tail (pre-ready only)
        # this start may still send dialog_before_prompt: armed by a FRESH
        # start, disarmed once sent. A resume replays the conversation before
        # its prompt, and text in it can read like a dialog.
        self._dialog_watch = False
        # typed tasks still waiting for their Enter (see TASK_SUBMIT_MS).
        # At most one, since `nudge` refuses while one is in flight; a list
        # only so the echo watch and the reflow gate read it the same way.
        self._pending_submits: list[_PendingSubmit] = []
        self._resume_attempt = False  # last start() launched with --continue
        self._resume_fallback_done = False  # already retried fresh once
        # set by the restore path (main.py): the NEXT resume start should
        # verify its pinned conversation still exists and start fresh if
        # Claude never wrote it (_recover_missing_resume_target).
        # One-shot, consumed alongside `resume`, so a plain unit-test start()
        # or a manual restart never touches the filesystem.
        self._verify_resume_target = False
        # walltime of the current process launch; lets session_sync tell which
        # transcript was written DURING this run when reconciling a drifted pin
        self._session_started = 0.0
        # the account it was launched on: spec.account moves before the
        # restart that applies it
        self._launch_login = spec.account
        # resolves sibling agents' pinned ids in this cwd (set by the manager),
        # so recovery never lands on a peer's conversation
        self._sibling_sessions = None
        # resolves the OTHER agents of this provider in this folder (set by
        # the manager). A resume that opens the folder's newest conversation
        # (Grok's --continue, an unpinned Gemini) asks it, so two cards never
        # reopen one conversation.
        self._folder_mates = None
        # a child of this agent reached RUNNING during this run of AI Hive.
        # A Grok folder-mate that has may have resumed or rewritten the
        # folder's latest conversation, so a second Grok resume would open
        # the same one.
        self._started_this_run = False
        # walltimes this agent's current child reached STARTING and ended.
        # Unlike _session_started (stamped before Restart kills the old
        # child) the window holds only this child, and a Gemini card's pin
        # keeps being reconciled for a while after it ends, so a switch just
        # before Stop is not lost.
        self._run_started_at = 0.0
        self._run_ended_at = 0.0
        self._launch_cwd = ""          # spec.cwd when the child started
        self._disposing = False       # teardown in progress (suppress retry)
        # why this agent may not start yet: its lane (git worktree) is being
        # created or repaired, or could not be restored. "" = free to start.
        # Transient, never persisted. See hold_start.
        self._start_hold = ""
        self._start_deferred = False  # a start was asked for while held
        # the hold is for a missing cwd (hold_for_missing_folder): every
        # start looks for the folder again and goes ahead once it is back.
        # `_folder_checked` is (cwd, monotonic time) of the last look
        self._hold_folder = False
        self._folder_checked = ("", 0.0)
        # held by the session restore (hold_at_restore) and not started
        # since: a save keeps an autostart intent it could not act on yet
        self._held_since_restore = False
        # the hold is a short wait for a start that WILL happen (a new lane's
        # worktree being made), not a stop: the card shows its loader, never
        # the "terminal not running" banner, for the whole wait
        self._start_coming = False
        # the launch restore owes this agent a start it has not made yet
        # (MainWindow's launch queue). Transient, see queue_start.
        self._start_queued = False
        # the start or restart asked for while the startup update check holds
        # this agent's CLI (_waits_for_cli). Transient. `cli_updates` is set
        # by the manager: a callable giving the check, or None without one
        self.cli_updates = None
        self._cli_wait = None
        # what AI Hive's lane poller last saw in this agent's lane
        # (lanes.LaneView: ahead, dirty, overlaps), for the board roster.
        # Transient: set by WorkspaceManager.set_lane_views, never persisted.
        self.lane_view = None
        # bumped on every (re)start so a queued task-submit Enter from a prior
        # session is never delivered into a fresh, not-yet-ready TUI
        self._submit_gen = 0
        # messages the user wrote now to be typed in later (app/scheduled_send).
        # Persisted (only the PENDING ones) because the whole point is
        # unattended operation, and an app restart must not silently drop a
        # queued hand-off.
        self._scheduled: list[ScheduledMessage] = []
        # ...and those that wait for other agents' lanes (app/event_wait.py)
        self._event_waits: list[EventWait] = []
        self._busy = False            # actively streaming output right now
        self._last_output_ts = 0.0    # walltime of the last output burst
        # walltime of the last burst that counted as WORK (not typing echo);
        # the usage poll's cadence follows it (see usage_poll.provider_active)
        self._last_work_ts = 0.0
        self._last_input_ts = 0.0     # walltime the user last sent keystrokes
        # ...and the two stamps the idle sleep reads (last_active_at): a key
        # that is not a focus report, and output while a submitted turn is
        # open or a command runs or just ended, or a Stop hook. Other output
        # outside a turn is a redraw or Claude's away recap, which nobody
        # asked for.
        self._last_key_ts = 0.0
        self._last_reply_ts = 0.0
        self._last_resize_ts = 0.0    # walltime the child was last resized
        # the last activity a previous run saved (see last_active_at), so an
        # agent idle since yesterday reads as idle before it starts today
        self._active_floor = 0.0
        # stopped by Options > Free up RAM, to be resumed by a click (see
        # put_to_sleep). Saved as running and asleep, and every later launch
        # keeps it asleep until something starts it.
        self._asleep = False
        self._awaiting_reply = False  # a submitted turn is open (TURN_QUIET_S)
        # (session id, reply time) of each STAMP-MISS a card of this agent
        # wrote, kept here so a card rebuild doesn't log the same reply again.
        # Transient, never saved.
        self.stamp_misses: set = set()
        # walltime a line last went in (typed, a task, a nudge): a lane read
        # older than it may predate work that line started (_note_submit)
        self._last_submit_ts = 0.0
        # the user's last submit was a /clear typed at an idle prompt and its
        # redraw has not settled yet, so what the child draws is no turn
        # (is_clearing).
        # `_idle_submit`: that submit found the prompt idle.
        self._idle_submit = False
        self._only_cleared = False
        # tasks and nudges typed so far (_write_task_to_pty): Ship's emptying
        # of the box (TerminalCard.empty_input_then) stops when one comes in,
        # or its next round would Backspace that text
        self._typed_tasks = 0
        # an Enter was dropped on a live child (_submit_pending: the give-up
        # deadline passed, or the write failed), so text AI Hive typed is
        # still in the box. No nudge until the user submits a line or the
        # child restarts: one more would join that text and submit both. A
        # cursor key or a clear doesn't count, since AI Hive can't see the
        # box of every TUI.
        self._typed_left = False
        # "a line has been submitted to this child since it launched", and the
        # mark that turn owns. See _note_submit / _on_idle_timeout: a settle is
        # only a REPLY when something was asked, and nothing else may stamp a
        # time onto the conversation.
        self._turn_open = False
        self._turn_mark_uid: int | None = None
        # when Claude's Stop hook said this turn's reply ended, and whether the
        # turn's mark has settled on that ending (see note_reply_stopped)
        self._turn_end_ts: float | None = None
        self._turn_mark_final = False
        self._turn_announced = False  # reply_finished already sent this turn
        # latched "the plan limit cut this agent off" + the reset time its own
        # banner stated. Transient like the waiting flags — never persisted.
        self._limit_blocked = False
        self._limit_resets_at: float | None = None
        # True when that reset is EXACT (a dated clock, the transcript's
        # quotaLimits epoch, or agy's countdown) rather than a bare wall clock,
        # which is only trustworthy for a window at most a day long
        self._limit_reset_exact = False
        self._limit_tries = 0          # resume attempts since the cut-off
        self._limit_last_try = 0.0
        self._limit_from_startup = False   # recovered from disk vs seen live
        self._limit_at = 0.0               # when the cut-off was NOTICED
        # ...and when it actually HAPPENED, which is not the same thing: a
        # cut-off reconstructed from the transcript at startup happened hours
        # before this process existed. The ledger records the real time.
        self._limit_cut_off_at = 0.0
        self._limit_window = ""            # "session" / "weekly" / ...
        self._limit_banner = ""            # the banner line itself
        # the banner line that produced the last latch — the identity of that
        # cut-off, kept ACROSS clear_limit_block so the same line still on
        # screen can't re-latch the agent we just resumed (see _scrape_limit)
        self._limit_last_banner = ""
        # Codex: when its limit message last ARRIVED in the stream, and the
        # arrival the current latch is on. Codex prints the same words for
        # two cut-offs of one window ("try again later", or a reset that
        # did not move), so for it a new arrival is the identity, not the
        # text (`_codex_fresh_limit`). 0.0 = none.
        self._codex_limit_drawn = 0.0
        self._codex_limit_seq = 0       # arrivals counted, in order
        self._codex_latched_draw = 0    # the arrival (seq) latched on
        self._codex_scan_carry = ""     # despaced end of the last read
        # ...and the reset clock that latch stated plus the epoch it resolved
        # to. A second line naming the same clock around that time is the same
        # cut-off drawn a different way (see `_echoes_last_clock`).
        self._limit_last_clock = ""
        self._limit_last_reset = 0.0
        # optional hook (set by WorkspaceManager._wire_agent): a line into
        # session.log. None is a no-op.
        self.audit = None
        self._job_degraded = False   # see is_job_degraded
        # optional hook (set by WorkspaceManager._wire_agent): save a render
        # dump, callable(agent, payload) -> path or "" (see note_render_dup).
        # None is a no-op.
        self.render_dump = None
        self._render_dup_at = 0.0
        # last (reason, banner) reported by _note_limit_skip, so a rejection
        # that persists across hundreds of repaints is recorded ONCE
        self._limit_last_skip = None
        # "waiting for the user" is the OR of four independent sources (see
        # _emit_waiting): _scrape_waiting (the settled screen shows a numbered
        # menu + selection caret — a permission prompt), _tool_waiting (an
        # AskUserQuestion/ExitPlanMode prompt is open, reported by a Claude
        # PreToolUse hook; it outlasts the prompt's own output, which the
        # scrape does not, and no Notification fires for these),
        # _turn_waiting (the agent ended a turn on a plain free-text
        # question, reported by the Stop hook), and
        # _title_waiting (Codex's title says "Action Required", see
        # _scan_codex_title). _waiting is the emitted effective value.
        self._scrape_waiting = False
        self._tool_waiting = False
        self._turn_waiting = False
        self._title_waiting = False
        # bumped by _reset_waiting (start/restart/exit). The manager drops a
        # tool prompt still waiting for its transcript line once this moves,
        # so a prompt from the old process can't light the new one's "?"
        self.waiting_gen = 0
        self._esc_carry = ""          # a Codex escape split across reads
        self._waiting = False
        self._screen_tail = ""        # rolling escape-stripped output tail
        # "idle, but a background command it started is still running" (see
        # poll_bg_shell): _bg_baseline is the quietest job-process-count ever
        # observed for this launch, CLI tooling left out (learned downward,
        # so a wrapper like the codex.CMD shim's cmd.exe is never mistaken
        # for "extra"); _bg_extra_since is when a count above baseline was
        # first seen, busy or not; _bg_shell is the debounced, emitted
        # effective value, dark while the agent prints.
        self._bg_baseline: int | None = None
        # the actual PIDs seen while learning the baseline above -- identity,
        # not just a count, so a later kill (see kill_bg_shell_extras) can
        # tell "known resting overhead" (keep) apart from "showed up on top
        # of that" (safe to kill) instead of only knowing there ARE extras.
        # Mirrors _bg_baseline's own rules: replaced outright during the
        # settle window, only ever intersected (never grown) after.
        self._bg_baseline_pids: set[int] | None = None
        # set by the launch's first submit: from then on the settle window
        # adopts no shell and nothing under one (see _ShellJob.classify)
        self._bg_submitted = False
        self._bg_extra_since: float | None = None
        self._bg_shell = False
        # the last poll that saw such a count outlast the debounce, busy or
        # not, since _bg_shell goes dark around every burst of output while
        # the command keeps running (SLEEP_AFTER_COMMAND_S)
        self._bg_seen_ts = 0.0
        # the kind of thing that last held the sleep (note_sleep_hold), so
        # one hold writes one audit line
        self._sleep_held = ""
        # every conversation this launch has been pinned to, as session id:
        # (transcript, where to start reading it). /clear and an in-TUI
        # /resume move the pin while the child runs, and background work
        # outlives them (Claude's /clear kills only what isn't backgrounded).
        self._launch_files: dict[str, tuple[str, int]] = {}
        # single-shot: (re)armed on each output burst; firing = output went
        # quiet, so the agent has dropped back to standby
        self._idle_timer = QTimer(self)
        self._idle_timer.setSingleShot(True)
        self._idle_timer.setInterval(BUSY_IDLE_MS)
        self._idle_timer.timeout.connect(self._on_idle_timeout)
        # hookless providers only: armed by a settle inside an open turn,
        # stopped by the next real output burst (see REPLY_QUIET_MS)
        self._reply_timer = QTimer(self)
        self._reply_timer.setSingleShot(True)
        self._reply_timer.setInterval(REPLY_QUIET_MS)
        self._reply_timer.timeout.connect(self._on_reply_quiet)
        # the scrollback reflow after a resize (see REFLOW_EXTRA_ROWS).
        # `_reflow_step` is "" between reflows, "tall" while the child has
        # the extra rows and its reprint has not started, "reprint" once it
        # has. `_reflow_open`: the reprint's frame is still being drawn, with
        # `_reflow_tail` the end of the last read, in case it cut the escape
        # that says so. `_reflow_hold` is the start of a frame a read cut in
        # two while tall, kept back for the next read (_on_pty_output).
        self._reflow_due = False
        self._reflow_step = ""
        self._reflow_hold = ""
        self._reflow_open = False
        self._reflow_tail = ""
        self._alt_screen = False      # the stream is on the alternate screen
        # stream offset of the newest REFLOW_BEGIN: a mark before it was
        # reprinted, so a card finds it again by text (_recover_marks)
        self.reflowed_at = 0
        self._reflow_timer = QTimer(self)
        self._reflow_timer.setSingleShot(True)
        self._reflow_timer.timeout.connect(self._reflow_tick)
        self._reflow_quiet = QTimer(self)
        self._reflow_quiet.setSingleShot(True)
        self._reflow_quiet.setInterval(REFLOW_QUIET_MS)
        self._reflow_quiet.timeout.connect(self._on_reflow_quiet)
        self._reflow_cap = QTimer(self)
        self._reflow_cap.setSingleShot(True)
        self._reflow_cap.setInterval(REFLOW_MAX_MS)
        self._reflow_cap.timeout.connect(self._end_reflow)
        # `request_repaint`: the size the child gets back while it is one row
        # short and the view's size when it asked, then True while its redraw
        # settles (see REPAINT_DONE), and whether another was asked for
        # meanwhile. `_repaint_drawn`: the redraw for the size the child has
        # now has started; `_repaint_tail`: the start of a home sequence the
        # last read cut short
        self._repaint_size = None
        self._repaint_view = None
        self._repaint_settling = False
        self._repaint_again = False
        self._repaint_drawn = False
        self._repaint_tail = ""
        self._repaint_hold_until = 0.0   # monotonic: REPAINT_HOLD_MAX_MS's end
        self._repaint_restore = QTimer(self)
        self._repaint_restore.setSingleShot(True)
        self._repaint_restore.timeout.connect(self._restore_after_repaint)
        self._repaint_quiet = QTimer(self)
        self._repaint_quiet.setSingleShot(True)
        self._repaint_quiet.setInterval(REPAINT_QUIET_MS)
        self._repaint_quiet.timeout.connect(self._end_repaint)
        self._repaint_cap = QTimer(self)
        self._repaint_cap.setSingleShot(True)
        self._repaint_cap.setInterval(REPAINT_MAX_MS)
        self._repaint_cap.timeout.connect(self._end_repaint)
        if self.is_pty:
            self.worker = PtyWorker(spec, parent=self)
            self.worker.output.connect(self._on_pty_output)
        else:
            self.worker = ProcessWorker(spec, parent=self)
            self.worker.output.connect(self._on_output)
        self.worker.state_changed.connect(self._on_worker_state)
        self.worker.finished.connect(self._on_finished)
        self.worker.failed.connect(self._on_failed)
        self.worker.job_assign_failed.connect(self._on_job_assign_failed)
        self.worker.state_changed.connect(self._reset_job_degraded)

    # ------------------------------------------------------------ control ---

    def hold_start(self, reason: str, coming: bool = False) -> None:
        """Keep every start (the dialog's, the launch autostart, a waking
        keystroke, a restart) from launching the child until `release_start`.
        Used while the agent's lane folder is being created or repaired: a
        child started before its cwd exists fails, and one started anywhere
        else would work in the wrong checkout. `reason` is shown as a notice
        when something tries to start it meanwhile. `coming` says the caller
        WILL release with a start, so the card covers the wait with its loader
        instead of the stopped banner. A hold that may stay (a lane that could
        not be restored) leaves it False."""
        self._start_hold = reason or "[waiting for this agent's folder]"
        self._hold_folder = False
        self._set_start_coming(coming)
        self.start_hold_changed.emit()

    def hold_at_restore(self, reason: str) -> None:
        """`hold_start` for the session restore, which may not start
        anything itself. Until the agent starts, `restore_held` is True, and
        a save keeps the agent's "running" (its autostart) instead of
        dropping it: one save while a drive is away would otherwise lose it
        for good."""
        self.hold_start(reason)
        self._held_since_restore = True

    def hold_for_missing_folder(self) -> None:
        """The restore found this agent's folder missing (a drive not
        mounted yet, a folder renamed or moved). The configured folder is
        kept, never swapped for another one, and every start looks for it
        again: once it is back the start goes ahead (`_held`). The restore
        just looked, so that look counts as the last one: the launch's
        autostart, moments later, doesn't stat a dead share again per card."""
        self.hold_at_restore(self._folder_reason())
        self._hold_folder = True        # hold_start clears it
        self._folder_checked = (self.spec.cwd, time.monotonic())

    def _folder_reason(self) -> str:
        # a line-mode card types into its input box, and a key there never
        # starts the agent: its retry is the card's Restart
        retry = "press a key" if self.is_pty else "press Restart"
        return (f"[folder not found: {self.spec.cwd}. Reconnect the drive or "
                f"put the folder back, then {retry} to try again]")

    def restore_held(self) -> bool:
        """Held since the session restore, never started since."""
        return self._held_since_restore and bool(self._start_hold)

    def folder_missing(self) -> bool:
        """Held because the agent's folder was missing when last looked."""
        return self._hold_folder and bool(self._start_hold)

    def release_start(self, run: bool = False) -> None:
        """Lift the hold. Starts the agent when `run`, or when a start was
        asked for while it was held."""
        deferred = self._start_deferred
        had = bool(self._start_hold)
        self._start_hold = ""
        self._hold_folder = False
        if had:
            self.start_hold_changed.emit()
        self._start_deferred = False
        try:
            if (run or deferred) and not self._disposing                     and not self.is_running():
                self.start()
        finally:
            # after the start, so the card goes from the wait straight to the
            # child's own loader with no stopped frame between. A start that
            # raises still ends the wait, or the card keeps its loader for good
            self._set_start_coming(False)

    def start_hold(self) -> str:
        return self._start_hold

    def start_coming(self) -> bool:
        return (self._start_coming or self._start_queued
                or self._cli_wait is not None)

    def _set_start_coming(self, coming: bool) -> None:
        before = self.start_coming()
        self._start_coming = coming
        if self.start_coming() != before:
            self.start_coming_changed.emit(not before)

    def queue_start(self) -> None:
        """The launch restore will start this agent soon, after the active
        workspace's agents are up (`MainWindow.autostart_active_workspace`).
        Until then the card shows its loader rather than the stopped banner,
        and a save still records the agent as running: a window closed before
        the queue reached it must bring it back next launch too. Any start
        ends the wait, whoever makes it (the queue, a waking keystroke, a
        workspace switch, the limit recovery)."""
        self._set_start_queued(True)

    def start_queued(self) -> bool:
        return self._start_queued

    def end_start_queue(self) -> None:
        """The launch queue is done with this agent without a child starting
        (a held start): from here the hold decides what the card shows."""
        self._set_start_queued(False)

    def _set_start_queued(self, queued: bool) -> None:
        before = self.start_coming()
        self._start_queued = queued
        if self.start_coming() != before:
            self.start_coming_changed.emit(not before)

    # ---- the startup update check (app/widgets/startup_updates.py) --------
    # A CLI being checked or updated must not be run: the file may be half
    # written, and a child of ours would hold it. The start waits, whoever
    # asked for it, and goes ahead by itself when that CLI's check ends.

    def cli_wait_text(self) -> str:
        """The line a card waiting for its CLI's check shows, "" when it
        waits for nothing."""
        if self._cli_wait is None:
            return ""
        updates = self.cli_updates() if self.cli_updates else None
        return updates.wait_text(self.spec.provider) if updates else ""

    def awaiting_cli(self) -> bool:
        return self._cli_wait is not None

    def _waits_for_cli(self, launch, replace: bool = False) -> bool:
        """Hold `launch` while this agent's CLI is being checked. A start
        asked for again changes nothing, and a Restart (`replace`) takes the
        place of a start that waits."""
        updates = self.cli_updates() if self.cli_updates else None
        if updates is None or self.worker.is_running():
            return False
        why = updates.wait_text(self.spec.provider)
        if not why:
            return False
        if self._cli_wait is None:
            self.notice(f"[{why}]")
            before = self.start_coming()
            self._cli_wait = launch
            if not before:
                self.start_coming_changed.emit(True)
            self.cli_wait_changed.emit()
        elif replace:
            self._cli_wait = launch
        return True

    def end_cli_wait(self) -> None:
        """This agent's CLI is free: make the start it was waiting for."""
        launch = self._cli_wait
        if launch is None:
            return
        try:
            if not self._disposing and not self.is_running():
                launch()
        finally:
            # after the start, as in release_start: no stopped frame between
            self._clear_cli_wait()

    def _clear_cli_wait(self) -> None:
        before = self.start_coming()
        self._cli_wait = None
        if self.start_coming() != before:
            self.start_coming_changed.emit(not before)

    def skip_cli_wait(self) -> None:
        """A key on a waiting card (StartupUpdates.skip)."""
        updates = self.cli_updates() if self.cli_updates else None
        if updates is not None:
            updates.skip(self.spec.provider)

    def _held(self) -> bool:
        if not self._start_hold:
            return False
        if self._hold_folder:
            return self._folder_still_missing()
        if not self._start_deferred:
            self.notice(self._start_hold)
        self._start_deferred = True
        return True

    def _folder_still_missing(self) -> bool:
        """The start check of a folder hold: look for the folder again, at
        most every FOLDER_RECHECK_S (sooner when the cwd changed, as Change
        folder does). Back: the hold goes and the start proceeds. Still
        missing: the reason again, so a retry is never silent."""
        cwd = self.spec.cwd
        now = time.monotonic()
        last_cwd, last_at = self._folder_checked
        self._start_deferred = True
        if cwd == last_cwd and now - last_at < FOLDER_RECHECK_S:
            return True
        back = bool(cwd) and os.path.isdir(cwd)
        # timed from the look's end: on a dead share the look itself can
        # outlast the interval, and keys queued meanwhile must not each
        # look again
        self._folder_checked = (cwd, time.monotonic())
        if back:
            self._start_hold = ""
            self._hold_folder = False
            self._start_deferred = False
            self.notice(f"[folder found: {cwd}]")
            self.start_hold_changed.emit()
            return False
        self._start_hold = self._folder_reason()
        self.notice(self._start_hold)
        self.start_hold_changed.emit()
        return True

    def start(self) -> None:
        if self._held():
            # a sleep screen would cover the banner that says why
            self._wake()
            return
        if self._waits_for_cli(self.start):
            self._wake()
            return
        self._held_since_restore = False
        self.starting.emit()
        self._wake()
        # The one place every start passes through (autostart, a wake, Resume
        # all, the limit recovery, a released hold, the fresh fallback), so
        # the launch's transcript backup is a precondition here and nowhere
        # else: a resume that began before the copy could truncate the only
        # transcript. restart() needs no wait: it gives a Claude agent a new
        # session id before its child spawns, so it never opens a backed-up
        # transcript.
        transcripts.wait_for_backup()
        self._set_prompt_ready(False)  # re-armed for the fresh TUI
        self._ready_tail = ""
        self._screen_tail = ""
        self._esc_carry = ""
        self._reset_waiting()
        self._reset_bg_shell()
        self.clear_limit_block()
        self._forget_limit_echo()      # a new screen: nothing is an echo yet
        self._submit_gen += 1  # invalidate any pending task-submit Enter
        self._drop_pending_submits()
        self._cancel_reflow()
        # first, because it can turn this launch into a fresh one. Grok's is
        # not gated on the restore flag: a Grok card with no pin of its own
        # resumes the folder's newest conversation (--continue).
        if (self.spec.provider == "grok" and self.spec.resume
                and not self.spec.session_id):
            self._guard_grok_folder_resume()
        if (self.spec.provider == "grok" and self.spec.resume
                and self.spec.session_id and self._verify_resume_target):
            self._recover_missing_grok_target()
        if (self.spec.provider in ("claude", "gemini") and self.spec.resume
                and self._verify_resume_target):
            self._recover_missing_resume_target()
        if (self.spec.provider == "muse" and self.spec.resume
                and self.spec.session_id and self._verify_resume_target
                and not transcripts.muse_session_exists(self.spec.session_id)):
            # `muse resume <id>` of a session muse never wrote fails
            self.notice("[no saved conversation found for this agent; "
                        "starting fresh]")
            self.spec.resume = False
            self.begin_fresh_screen()
        self._refresh_program()
        if (self.spec.account and accounts.find_account(
                self.spec.provider, self.spec.account) is None):
            # forgotten in Accounts and Integrations (or its file unreadable):
            # pty_worker launches it on the main login, and the card says so
            self.notice("[this agent's account is no longer in Accounts and "
                        "Integrations; it runs on the main login]")
        self._resume_attempt = self.spec.resume  # for the fast-fail fallback
        self._dialog_watch = not self.spec.resume
        self._turn_open = False        # nothing asked yet, so nothing to stamp
        self._awaiting_reply = False
        self._only_cleared = False
        self._turn_mark_uid = None
        self._turn_end_ts = None
        self._turn_mark_final = False
        # a NON-resume start is a new conversation, so it gets a new pinned
        # identity (rotating also avoids --session-id colliding with an
        # existing transcript); a resume keeps its pin
        if (self.spec.provider in ("claude", "gemini", "grok")
                and not self.spec.resume):
            self.spec.session_id = str(uuid.uuid4())
        elif (self.spec.provider in ("openai", "muse")
              and not self.spec.resume):
            # Codex and Muse create their session id themselves; the poll
            # binds the new id once the CLI has written the session.
            self.spec.session_id = ""
        self._session_started = time.time()
        self._launch_login = self.spec.account
        self._note_conversation(launch=True)
        self.worker.start()
        # resume + verify are one-shot restore aids: a manual restart later is
        # a deliberate fresh session
        self.spec.resume = False
        self._verify_resume_target = False

    def _recover_missing_resume_target(self) -> None:
        """Before a restore-resume, make sure the pinned conversation still
        exists on disk.

        Claude writes a conversation's transcript with its first message, so
        an agent closed before anyone typed to it holds a pin that no folder
        has. `--resume` on that printed "No conversation found with session
        ID" above the new TUI (Claude 2.1.307). Such an agent starts fresh on
        a blank screen. A pin found in any folder still resumes, because the
        CLI finds it from any cwd. A Claude agent is never moved onto another
        conversation: resuming the folder's newest one handed a never-used
        agent somebody else's chat, possibly one a claude outside AI Hive was
        still writing.

        Gemini resumes the most recent conversation attributed to this
        folder instead, excluding sibling agents' conversations so two agents
        sharing a folder never resume the same transcript (that once
        truncated one). With no pin and nothing attributed, a Gemini agent
        alone in its folder falls back to `--continue`; one with a
        folder-mate starts fresh."""
        from . import session_sync
        if self.spec.provider == "gemini":
            if session_sync.gemini_transcript_exists(self.spec.cwd, self.spec.session_id):
                return
            exclude = set(self._sibling_sessions() if self._sibling_sessions else ())
            exclude.add(self.spec.session_id)
            candidate = session_sync.best_gemini_recovery_id(self.spec.cwd, exclude=exclude)
            if candidate:
                self.notice("[pinned conversation missing; recovering the most "
                            "recent one in this folder]")
                self.spec.session_id = candidate
                return
            if not self.spec.session_id and self._mates():
                # effective_args would fall back to `--continue`, the folder's
                # newest conversation, which may be the folder-mate's. Alone in
                # the folder `--continue` is fine: the CLI scopes it there.
                self.notice("[this agent has no conversation of its own to "
                            "resume; starting fresh]")
                self.spec.resume = False  # start() mints the new pin
                self.begin_fresh_screen()
            return

        if not self.spec.session_id:
            # no pin of its own: WorkspaceManager._wire_agent cleared one a
            # folder-mate held too. `--resume` has nothing to open, and
            # effective_args would fall back to `--continue`, which opens the
            # folder's newest conversation, quite possibly that folder-mate's.
            self.notice("[this agent has no conversation of its own to "
                        "resume; starting fresh]")
            self.spec.resume = False  # start() mints the new pin
            self.begin_fresh_screen()
            return
        if session_sync.transcript_exists(self.spec.cwd, self.spec.session_id):
            return
        if not session_sync.written_nowhere(self.spec.session_id):
            return
        # never written, or deleted since (Claude purges old transcripts):
        # either way `--resume` can't open it
        self.notice("[no saved conversation found for this agent; "
                    "starting fresh]")
        self.spec.resume = False  # start() mints the new pin
        # the restored snapshot is the never-used TUI: the new one replaces it
        self.begin_fresh_screen()

    def _mates(self) -> list:
        """Other agents of this provider in this folder, [] when unwired."""
        if self._folder_mates is None:
            return []
        try:
            return list(self._folder_mates())
        except Exception:
            return []

    def _recover_missing_grok_target(self) -> None:
        """Before a restore-resume of a pinned Grok card, make sure grok
        wrote that conversation: one closed before its first frame holds a
        pin no session folder has, and `--resume` could not open it. Such a
        card starts fresh (start() mints the new pin); it is never moved
        onto another conversation."""
        if transcripts.grok_session_exists(self.spec.session_id):
            return
        self.notice("[no saved conversation found for this agent; "
                    "starting fresh]")
        self.spec.resume = False
        self.begin_fresh_screen()

    def _guard_grok_folder_resume(self) -> None:
        """A Grok card saved before Grok cards were pinned has no id of its
        own, so it resumes with `--continue`, the folder's most recent
        conversation. Two such cards in one folder would both reopen it (two
        agents on one conversation once truncated a Claude transcript), and
        a pinned folder-mate's conversation may be the newest. Only the
        first unpinned Grok card of a folder to start during this run
        resumes, and only while no folder-mate is running, has run, or
        holds a pin; otherwise it starts fresh. Its live id is pinned once
        it runs (WorkspaceManager.sync_live_sessions)."""
        mates = self._mates()
        if not mates:
            return
        taken = [m for m in mates
                 if m.is_running() or getattr(m, "_started_this_run", False)
                 or m.spec.session_id]
        if self.audit is not None:
            try:
                self.audit(f"GROK-SHARED-FOLDER agent={self.spec.name!r} "
                           f"mates={len(mates)} "
                           f"{'fresh' if taken else 'resume'}")
            except Exception:
                pass
        if not taken:
            return
        self.notice("[another Grok card in this folder already resumed the "
                    "folder's latest conversation; starting fresh]")
        self.spec.resume = False
        self.begin_fresh_screen()

    def stop(self) -> None:
        if self.worker.is_running():
            self._emit(STREAM_SYSTEM, "[stopping...]\n")
        self.worker.stop()

    def kill(self) -> None:
        self.worker.kill()

    def session_owner_pids(self) -> set[int]:
        """The processes in this card's Job Object, which hold every
        descendant of its child. A CLI that names its own session is
        matched to the session one of these holds open, so a folder-mate
        started a moment later can never take it (Muse:
        transcripts.latest_muse_session). Empty when unknown: the child
        alone is no answer, since a launcher or wrapper is not the
        process that holds the session. Never raises."""
        try:
            return {int(p) for p in (self.worker.job_process_ids() or ())
                    if p}
        except Exception:
            return set()

    # ---- sleep (Options > Free up RAM) -----------------------------------
    # Every running agent is a whole CLI process, 150 to 300 MB for Claude,
    # and a hive keeps them all alive. A sleeping agent has no child: its
    # card keeps the conversation's summary and resumes the same
    # conversation on a click. MainWindow decides when (_sleep_tick, and
    # autostart_active_workspace at launch); this class decides whether.

    def can_sleep(self) -> bool:
        """Would a later start bring this exact conversation back? Only for
        a CLI that resumes a pinned id: Claude (--resume), Antigravity
        (--conversation), Codex and Muse (resume <id>) and Grok (--resume). A shell
        has nothing to resume, so it never sleeps."""
        return (self.is_pty and bool(self.spec.session_id)
                and self.spec.provider in SLEEP_PROVIDERS)

    def is_asleep(self) -> bool:
        return self._asleep

    def sleep_kept(self) -> bool:
        """Asleep now, or asleep at the last close and held since the
        restore (its folder missing), which shows the hold's banner instead
        of the sleep screen. What a save records as "asleep"."""
        return self._asleep or (self.restored_asleep and self.restore_held())

    def last_active_at(self) -> float:
        """Wall time of this agent's last activity: a reply it printed, a
        key the user typed, a line submitted, or a start. Reads the time an
        earlier run saved until this run has something newer. 0.0 when
        nothing is known.

        Not every output burst or write is activity. A focus report is not
        a key (FOCUS_REPORTS), and output with no turn open and no command
        around it is a redraw or the recap Claude prints when the user comes
        back, so neither moves this. Both did once, and an idle agent never
        reached its sleep hour."""
        return max(self._active_floor, self._last_reply_ts,
                   self._last_key_ts, self._last_submit_ts,
                   self._session_started)

    def restore_last_active(self, when) -> None:
        """The last activity a saved session recorded (0 or junk: unknown)."""
        if isinstance(when, (int, float)) and when > 0:
            self._active_floor = float(when)

    def sleep_due(self, idle_s: float, now: float | None = None) -> bool:
        """Has this running agent been idle for `idle_s` with nothing that
        a stopped child would lose? _sleep_hold names what would be lost."""
        if (not self.can_sleep() or self._asleep or self._disposing
                or self.status is not AgentStatus.RUNNING):
            return False
        now = time.time() if now is None else now
        if now - self.last_active_at() < idle_s:
            self._sleep_held = ""
            return False
        try:
            why = self._sleep_hold(now)
        except Exception as exc:    # a stop can't be taken back
            why = f"check failed: {exc!r}"
        if why:
            self.note_sleep_hold(why)
        return not why

    def _sleep_hold(self, now: float) -> str:
        """What a stop would lose right now, "" for nothing. All of it lives
        only in the child, and what can't be read counts as something to
        lose: a needless hold costs memory, a wrong stop costs the work.

        Commands come from a fresh look at the job, not the gear, which
        waits out a debounce and goes dark while the agent prints. An empty
        job is a failed query (WinJob.process_ids). Sub-agents and timers
        run inside claude.exe, so no process shows for them: only Claude's
        own files do (transcripts.working_subagents, pending_timers)."""
        if not self._prompt_ready:
            return "prompt not up"
        if self._busy:
            return "working"
        if self._waiting:
            return "asking the user"
        if self._limit_blocked:
            return "plan limit"
        if self.turn_pending():
            return "turn open"
        return self._hold_in_child(now)

    def stop_would_lose(self, now: float | None = None) -> str:
        """`_sleep_hold` for the stop that moves this agent to another login
        (MainWindow._switch_agent_account). Parked on a plan limit's menu,
        the limit, its question and the cut turn are what is being left, so
        only what runs in the child counts."""
        now = time.time() if now is None else now
        try:
            if self._limit_blocked:
                return self._hold_in_child(now)
            return self._sleep_hold(now)
        except Exception as exc:    # a stop can't be taken back
            return f"check failed: {exc!r}"

    def _hold_in_child(self, now: float) -> str:
        # one waiting for lanes doesn't count: it may take days, and it
        # wakes the agent when it is ready
        if self.pending_scheduled() or any(
                w.state == SENDING for w in self._event_waits):
            return "scheduled message"
        ids = self.worker.job_process_ids()
        if not ids:
            return "job unreadable"
        extras = self._extras_in(ids)
        if extras:
            return f"commands: {[describe_pid(p) for p in extras]}"
        if now - self._bg_seen_ts < SLEEP_AFTER_COMMAND_S:
            return "command just ended"
        return self.work_in_claude(now)

    def work_in_claude(self, now: float) -> str:
        """The sub-agents and timers that run inside claude.exe, "" for none
        and for any other CLI (_sleep_hold)."""
        if self.spec.provider != "claude":
            return ""
        self._note_conversation()
        since, grace = self._session_started, SLEEP_AFTER_COMMAND_S
        files = list(self._launch_files.values())
        for path, _start in files:
            found = transcripts.working_subagents(path, since, now, grace)
            if found:
                return f"sub-agents: {found}"
        for path, start in files:
            found = transcripts.pending_timers(path, start, since, now, grace)
            if found:
                return f"timers: {found}"
        return ""

    def _note_conversation(self, launch: bool = False) -> None:
        """Remember the conversation this agent is pinned to now. Called at
        every poll, since the pin has six writers. At a launch nothing it
        wrote yet can matter, so reading starts at today's end of the file.
        A later pin may trail the switch it reports, so that one reads from
        the top."""
        sid = self.spec.session_id
        if (self.spec.provider == "claude" and sid
                and sid not in self._launch_files):
            path = transcripts.transcript_path(self.spec.cwd, sid)
            self._launch_files[sid] = (
                path, transcripts.transcript_size(path) if launch else 0)

    def note_sleep_hold(self, why: str) -> None:
        """Audit what keeps an agent past its idle hours awake, so "why
        didn't it sleep" has an answer in session.log. A silent hold is how a
        misread prompt box once kept every agent awake. One line per kind of
        hold, not one a minute. MainWindow._sleep_tick adds the one thing
        only the card knows: a prompt typed but not sent."""
        kind = why.partition(":")[0]
        if kind != self._sleep_held and self.audit is not None:
            try:
                self.audit(f"SLEEP-HOLD agent={self.spec.name!r} {why}")
            except Exception:
                pass
        self._sleep_held = kind

    def put_to_sleep(self) -> None:
        """Stop the child to give its memory back. The next start of any
        kind (a click on the card, a keystroke) resumes the same
        conversation, verified the way a launch restore is, so an agent
        nobody ever typed to starts fresh instead of failing its resume.
        A launch never starts it (MainWindow._keeps_asleep_at_launch)."""
        if not self.can_sleep():
            return
        # armed the way main.py arms a launch restore
        self.spec.resume = True
        self._verify_resume_target = (self.spec.provider
                                      in providers.RESUME_PROVIDERS)
        self._set_asleep(True)
        if self.worker.is_running():
            self.notice("[asleep to free memory; click to resume]")
            self.worker.stop()

    def arm_resume(self) -> None:
        """The next start reopens this agent's own conversation, verified the
        way a launch restore is (an agent nobody typed to starts fresh). Used
        by an account switch (MainWindow._switch_agent_account): the agent
        keeps its conversation on the other login."""
        self.spec.resume = bool(self.spec.session_id)
        self._verify_resume_target = (self.spec.resume
                                      and self.spec.provider
                                      in providers.RESUME_PROVIDERS)

    def mark_asleep(self) -> None:
        """A launch that keeps this agent asleep: it stays stopped,
        with the sleep screen instead of the stopped banner. main.py has
        already armed its resume."""
        if self.can_sleep() and not self.is_running():
            self._set_asleep(True)

    def _wake(self) -> None:
        self._set_asleep(False)

    def _set_asleep(self, asleep: bool) -> None:
        if asleep != self._asleep:
            self._asleep = asleep
            self.asleep_changed.emit(asleep)

    def _refresh_program(self) -> None:
        """Find the CLI again before a launch, for the providers whose saved
        path can be wrong. Muse's custom command is the user's and stays.
        Gemini's never picks its program: agy takes native flags, which
        build_invocation builds without the custom command."""
        if self.spec.provider == "muse" and not self.spec.custom_command:
            # the launcher swaps muse-bin-<version>.exe on an update and
            # deletes the old one, so the path baked at load can be gone
            self.spec.program = providers.resolve_muse()
        elif self.spec.provider == "gemini":
            # Gemini is agy only. An agent saved while the provider also
            # answered to the npm `gemini` CLI holds that path, and `gemini`
            # takes none of agy's flags (providers.PROVIDERS["gemini"]).
            self.spec.program = providers.resolve_program("gemini")
            if not providers.detected("gemini"):
                self._launch_notice(
                    "[Gemini agents run on Google's Antigravity CLI (agy), "
                    "which is not installed. "
                    + providers.GEMINI_INSTALL_HINT + "]")

    def restart(self, keep_mode: bool = False) -> None:
        """A new conversation. `keep_mode`: in the permission mode it is in
        now, for a restart the user did not ask for."""
        if self._held():
            return
        if self._waits_for_cli(lambda: self.restart(keep_mode), replace=True):
            self._wake()
            return
        self._held_since_restore = False
        self.starting.emit()
        self._wake()
        self._set_prompt_ready(False)
        self._ready_tail = ""
        self._dialog_watch = True       # a restart is a fresh conversation
        self._screen_tail = ""
        self._esc_carry = ""
        self._reset_waiting()
        self._reset_bg_shell()
        self.clear_limit_block()
        self._forget_limit_echo()      # a new screen: nothing is an echo yet
        self._submit_gen += 1  # invalidate any pending task-submit Enter
        self._drop_pending_submits()
        self._cancel_reflow()
        self._reset_to_launch_defaults(keep_mode)
        # a restart is a fresh session, so a restore's pending resume goes:
        # left armed, a Grok card ran `--continue` into a folder-mate's chat
        # and a Claude one `--resume` of the id minted below
        self.spec.resume = False
        self._verify_resume_target = False
        # deliberate fresh session
        if self.spec.provider in ("claude", "gemini", "grok"):
            self.spec.session_id = str(uuid.uuid4())
        elif self.spec.provider in ("openai", "muse"):
            self.spec.session_id = ""  # the CLI chooses its own new id
        self._session_started = time.time()
        self._launch_login = self.spec.account
        self._note_conversation(launch=True)
        # a restart is a fresh conversation: the next reply worth stamping is
        # the next one somebody asks for (see _note_submit)
        self._turn_open = False
        self._awaiting_reply = False
        self._only_cleared = False
        self._turn_mark_uid = None
        self._turn_end_ts = None
        self._turn_mark_final = False
        if self.is_pty:
            self.begin_fresh_screen()
        else:
            self._emit(STREAM_SYSTEM, "--- restarted ---\n")
        # as in start(), and after the fresh screen, so a notice it gives
        # waits for the new child's view instead of being reset away
        self._refresh_program()
        self.worker.restart()

    def begin_fresh_screen(self) -> None:
        """The next child begins a new conversation on a blank screen
        (Restart, Restart in own lane). The buffer goes now, a running old
        child's last frames are dropped as it dies (_on_pty_output), and
        the card's view is reset when the next child is STARTING
        (screen_reset)."""
        if not self.is_pty:
            return
        self._forget_pty_screen()
        self._fresh_screen = True
        self._launch_notices = []

    def _launch_notice(self, text: str) -> None:
        """A notice about the launch under way. With a fresh screen pending,
        the card resets its view when the child reaches STARTING
        (screen_reset), which would wipe it, so it waits for that reset."""
        if self._fresh_screen:
            self._launch_notices.append(text)
        else:
            self.notice(text)

    def _flush_launch_notices(self) -> None:
        held, self._launch_notices = self._launch_notices, []
        for text in held:
            self.notice(text)

    def _forget_pty_screen(self) -> None:
        """A restart is a deliberately fresh conversation, so the raw stream,
        its coordinates and every milestone anchored into them go."""
        self._pty_buffer = []
        self._pty_bytes = 0
        self._pty_total = 0
        self._pty_dropped = 0
        self._dropped_modes = {}
        self._dropped_tail = ""
        self.reflowed_at = 0
        self.clear_prompt_marks()
        self.clear_reply_marks()
        self._pty_seed = ""
        # the view keeps its size across a restart, and the new stream starts
        # at it
        self._geometry = []
        if self._view_size is not None:
            self._note_view_size(*self._view_size)

    # ---- pty-mode I/O (keystrokes / resize come straight from the view) ---

    def write(self, data: str) -> bool:
        # remember when the USER last typed, so _mark_busy can tell the pty's
        # echo of that typing apart from genuine agent output — echo must not
        # light the "working" pulse (see _mark_busy / INPUT_ECHO_S).
        self._last_input_ts = time.time()
        if data not in FOCUS_REPORTS:
            self._last_key_ts = self._last_input_ts
        submit = submits_a_line(data)
        if submit:
            self._note_submit()
        ok = self.worker.write(data)
        if (submit and ok and self._limit_blocked
                and self.spec.provider == "openai"
                and self._limit_resets_at
                and time.time() >= self._limit_resets_at):
            # The user carried on by hand after the reset. The conversation
            # file shows it too, but only the next watch tick reads that,
            # and a reset pass before it would type its continue line into
            # an agent that is already going. Before the reset an
            # Enter is more likely /status or a blank line, and the latch
            # stays. If the limit is still spent, the new message latches
            # again (`_codex_fresh_limit`).
            self.clear_limit_block()
        if submit and ok:
            self._typed_left = False   # the user sent what was in the box
            # ...including text AI Hive typed and had not submitted yet:
            # that Enter was the submit, so none follows it into the next
            # prompt, and its sender hears it went in. Not for text Claude
            # or Codex has not drawn yet: it may read this CR as part of the
            # paste (TASK_SUBMIT_MS), so AI Hive's own Enter still goes.
            for pending in [p for p in self._pending_submits
                            if p.echoed or not p.wait_echo]:
                self._pending_submits.remove(pending)
                self._finish_submit(pending, True)
        if submit and not ok:
            # nothing reached a child, so no reply will come to settle it
            self._close_awaited_turn()
        return ok

    def turn_pending(self) -> bool:
        """A submitted turn is still open: its end has not been seen and it
        has not been quiet for TURN_QUIET_S either."""
        return self.turn_pending_left() > 0

    def turn_pending_left(self) -> float:
        """Seconds until an open submitted turn counts as ended by
        TURN_QUIET_S of quiet, 0.0 when none is open. That ending emits no
        turn_closed (nothing runs at that moment), so a card waiting on the
        turn uses this to look again then."""
        if not self._awaiting_reply:
            return 0.0
        quiet = time.time() - max(self._last_submit_ts, self._last_work_ts)
        return max(0.0, TURN_QUIET_S - quiet)

    def _close_awaited_turn(self) -> None:
        if self._awaiting_reply:
            self._awaiting_reply = False
            self.turn_closed.emit()

    def _note_submit(self) -> None:
        """A line was just submitted to the child, so the reply to it is
        something this process is entitled to put a time on.

        This is the whole precondition for a reply stamp (see
        _on_idle_timeout), and it replaced a one-shot "the first settle of a
        --resume launch is the replay" guess that could not survive reopening
        the app. A settle is 2 s of quiet (BUSY_IDLE_MS) and nothing more, and
        a launch produces several that are not replies: Claude prints its
        banner and pauses while it loads the transcript, then reprints the
        whole past conversation and pauses again, and settle_layout hands the
        card its real width right afterwards, which makes a full-screen TUI
        redraw its frame. Every one of those looks exactly like a reply
        ending, so reopening the app stamped the CURRENT time over the last
        reply in every terminal -- the live-reported bug. Nobody asked those
        "replies" for anything, so none of them opens a turn; the times for
        turns this process never watched come off the transcript instead
        (TerminalCard._recover_reply_marks), which is the durable record.

        The latch is deliberately NOT cleared when a mark is minted. A turn can
        settle several times over (Claude goes quiet mid-reply whenever a tool
        runs longer than the idle window), and those later settles must keep
        MOVING that turn's one mark to where the reply really ended, rather
        than either falling silent or littering the turn with stamps. For
        Claude that movement ends at the Stop hook: see note_reply_stopped."""
        # read before this submit opens a turn of its own. A /clear still
        # redrawing is no turn either
        self._idle_submit = self._only_cleared or (
            not self._busy and not self.turn_pending())
        self._only_cleared = False
        self._last_submit_ts = time.time()
        self._bg_submitted = True
        self._awaiting_reply = True
        self._turn_open = True
        self._turn_mark_uid = None    # the next settle starts this turn's mark
        self._turn_end_ts = None
        self._turn_mark_final = False
        self._turn_announced = False  # ...and this turn has not chimed yet
        # the reply must not stream into the reflow's extra rows, which the
        # card does not have (see _end_reflow), nor into a child still short
        # of the row a repaint took
        self._end_reflow(cut_off=True)
        self._end_repaint_hold()

    def resize(self, rows: int, cols: int) -> None:
        if not self.is_pty:
            return
        self._note_view_size(rows, cols)
        if self._reflow_step:
            self._reflow_due = True     # _end_reflow sends the child this size
            return
        if self._resize_child(rows, cols) and self.spec.provider == "claude":
            self._reflow_due = True
            self._reflow_timer.start(REFLOW_DELAY_MS)

    def _reflow_tick(self) -> None:
        """A reflow is due: start it if the agent is idle, else look again."""
        if not self._reflow_due or self._reflow_step:
            return
        if not self.worker.is_running() or self._alt_screen:
            # the next child starts at the view's size, and the alternate
            # screen has no scrollback to reflow
            self._reflow_due = False
            return
        if not self._can_reflow():
            self._reflow_timer.start(REFLOW_RETRY_MS)
            return
        self._begin_reflow()

    def _can_reflow(self) -> bool:
        """Idle at its prompt. A reprint into the extra rows while a reply
        streams would erase each frame by more rows than the card has, which
        is how replies used to show up several times over (see ScreenSize)."""
        return (self.status is AgentStatus.RUNNING and self._prompt_ready
                and not self._busy and not self.turn_pending()
                and not self._pending_submits
                and not self._fresh_screen and not self.has_pristine_seed()
                and self._view_size is not None)

    def _begin_reflow(self) -> None:
        """Give the child REFLOW_EXTRA_ROWS more rows, up to REFLOW_MAX_ROWS,
        so its next reprint reaches the card whole. The old scrollback goes
        when the reprint starts (`_reprint_start`), so a child that never
        answers, or redraws only a hint in the meantime, costs nothing."""
        rows, cols = self._view_size
        tall = min(rows + REFLOW_EXTRA_ROWS, REFLOW_MAX_ROWS)
        self._reflow_due = False
        if tall <= rows:
            return
        # the reprint replaces the scrollback a repaint would have tidied,
        # and _end_reflow gives the child the card's rows back
        self._cancel_repaint()
        self._reflow_step = "tall"
        if not self._resize_child(tall, cols):
            self._reflow_step = ""
            return
        self._reflow_cap.start()

    @staticmethod
    def _reprint_start(text: str) -> "tuple[int | None, int]":
        """(where the tall reprint starts in `text` or None, how many chars
        at its end to keep back because the next read decides them).

        The reprint is conhost's answer to the tall resize: a frame that
        homes the cursor and erases every one of the tall size's rows
        (REFLOW_MIN_ERASED). A home alone is not enough. Claude redraws only
        once a size has stood still for a while (530 to 560 ms on claude
        2.1.358, and REFLOW_DELAY_MS is 600), so on a busy machine its answer
        to the CARD's resize arrives after the tall size went out. That frame
        homes the cursor too and erases only the card's rows. Taken for the
        reprint, it dropped the scrollback, and REFLOW_QUIET_MS later the
        child lost the tall size before the real reprint was due: the card
        kept one screenful until the next resize.

        Anything else the child draws meanwhile is a hint or a spinner
        redrawn in place, which never homes the cursor.

        The cut is the start of the home's frame when this read holds it,
        else the home itself, so REFLOW_BEGIN goes in between whole escape
        sequences. A frame that ended before the home was a hint's, and stays
        before the cut. A reprint that erased its rows some other way would
        be missed, and the old scrollback would stay above it."""
        for m in _ERASE_RUN_RE.finditer(text):
            at = m.start()
            start = text.rfind(_FRAME_START, 0, at)
            if start < 0 or _FRAME_END in text[start:at]:
                start = at
            if m.group(1).count("K") >= REFLOW_MIN_ERASED:
                return start, 0
            if _ERASE_PARTIAL_RE.match(text, m.end()):
                return None, len(text) - start      # the run may go on
        return None, _home_prefix_len(text)

    def _note_reprint_output(self, text: str) -> None:
        """Follow whether the reprint's frame is still open, across reads."""
        seen = self._reflow_tail + text
        start, end = seen.rfind(_FRAME_START), seen.rfind(_FRAME_END)
        if start >= 0 or end >= 0:
            self._reflow_open = start > end
        self._reflow_tail = seen[-(len(_FRAME_END) - 1):]
        self._reflow_quiet.start()

    def _on_reflow_quiet(self) -> None:
        """Quiet after reprint output. A pause inside its frame is a slow
        machine, not the end: ending there would leave the rest of the
        conversation outside the reflow (REFLOW_MAX_MS bounds the wait)."""
        if self._reflow_step == "reprint" and self._reflow_open:
            self._reflow_quiet.start()
            return
        self._end_reflow()

    def _end_reflow(self, cut_off: bool = False) -> None:
        """The reprint is in (or the child never sent one): mark where it
        ends and give the child the card's rows back. A size that changed
        meanwhile gets a reflow of its own, and so does a reflow that text
        going to the child cut off (`cut_off`) before its reprint was in."""
        if not self._reflow_step:
            return
        flush = getattr(self.worker, "flush", None)
        if flush is not None:
            flush()     # reprint bytes still batched belong before the marker
        self._reflow_quiet.stop()
        self._reflow_cap.stop()
        reprinted = self._reflow_step == "reprint"
        if cut_off and (not reprinted or self._reflow_open):
            self._reflow_due = True
        self._reflow_step = ""
        held, self._reflow_hold = self._reflow_hold, ""
        if held:
            self._read_pty(held)    # no home came after it
        if reprinted:
            self._append_stream(REFLOW_END)
        if self._view_size is not None:
            self._resize_child(*self._view_size)
        if self._reflow_due:
            self._reflow_timer.start(REFLOW_DELAY_MS)

    def _cancel_reflow(self, child_lives: bool = False) -> None:
        """A new child, or none: whatever reflow the old one owed is moot.
        A reprint already under way still gets its REFLOW_END. Without it
        the view reads everything after as reprint and never takes back a
        repaint's copies (TerminalView._drop_repaint_copies). A child that
        is stopping (`child_lives`) still writes its last frames, so the
        start of an escape it cut short goes on ahead of the rest."""
        if self._reflow_step == "reprint" and not self._disposing:
            flush = getattr(self.worker, "flush", None)
            if flush is not None:
                flush()     # reprint bytes still batched belong before it
            self._append_stream(REFLOW_END)
        self._reflow_due = False
        self._reflow_step = ""
        held, self._reflow_hold = self._reflow_hold, ""
        self._alt_screen = False
        self._reflow_timer.stop()
        self._reflow_quiet.stop()
        self._reflow_cap.stop()
        self._cancel_repaint(give_back=True)
        if held and child_lives:
            self._read_pty(held)

    def _resize_child(self, rows: int, cols: int) -> bool:
        """Resize the child and remember when, so the redraw it answers with
        is not mistaken for work (see RESIZE_REDRAW_S). Only a size a running
        child took counts: a same-size call, a child not started yet or a
        failed setwinsize draws nothing. True when it took one."""
        if self.worker.resize(rows, cols):
            self._last_resize_ts = time.time()
            return True
        return False

    def _next_seq(self) -> int:
        self._order_seq += 1
        return self._order_seq

    def _note_view_size(self, rows: int, cols: int) -> None:
        """Remember the view's size at this point of the stream, running child
        or not: the live view resized either way, so a replay has to as well.
        `request_repaint` bypasses this on purpose, since its one-column
        wiggle never resized the view.

        A resize storm with no output in between is kept whole, not collapsed
        to its last size: pyte drops rows off the top on every shrink, so the
        live view's screen depends on each step.

        Nothing is recorded over a pristine restored seed. It never recorded
        the size it was drawn at, and the card projects it again at every new
        width (`_reproject_on_size`). A size noted now would sit at the seed's
        END, and replaying a narrow-then-wide pair there cuts every seed line
        to the narrow width. The first bytes after the seed record the size
        they were drawn at (`_note_first_size`)."""
        self._view_size = (rows, cols)
        if self.has_pristine_seed():
            return
        self._record_size(rows, cols)

    def _note_first_size(self) -> None:
        """Before the first bytes of a stream with no recorded size: they are
        drawn at the size the view last asked for, or at the size the child
        was spawned at when no view has asked yet (a card in a workspace not
        shown since launch never resizes)."""
        if self._geometry:
            return
        size = self._view_size or (getattr(self.worker, "rows", 0),
                                   getattr(self.worker, "cols", 0))
        if size[0] and size[1]:
            self._record_size(*size)

    def _record_size(self, rows: int, cols: int) -> None:
        last = self._geometry[-1] if self._geometry else None
        if last is not None and (last.rows, last.cols) == (rows, cols):
            return
        self._geometry.append(ScreenSize(pos=self._pty_total,
                                         seq=self._next_seq(),
                                         rows=rows, cols=cols))

    def _trim_geometry(self) -> None:
        """Drop the sizes whose bytes aged out of the replay buffer, except the
        newest of them: the buffer still starts at that size."""
        old = 0
        while (old + 1 < len(self._geometry)
               and self._geometry[old + 1].pos <= self._pty_dropped):
            old += 1
        if old:
            del self._geometry[:old]

    def replay_geometry(self) -> list:
        """[(offset within pty_replay(), ScreenSize)]. Unlike a mark, a size
        from before the buffer start is clamped to 0, not discarded: the
        bytes after it were still drawn at that size."""
        return [(max(0, g.pos - self._pty_dropped), g) for g in self._geometry]

    def replay_modes(self, upto: int) -> str:
        """The mode switches in force `upto` characters into pty_replay(), as
        escapes to feed a view before it replays the stream from there. Codex
        enters the alternate screen once, at startup, and a rebuilt card that
        starts past that took it for a program on the normal screen."""
        modes = dict(self._dropped_modes)
        _note_modes(modes, self._dropped_tail + self.pty_replay()[:upto])
        return "".join(f"\x1b[?{mode}{hl}" for mode, hl in modes.items())

    def request_repaint(self) -> bool:
        """Ask the child TUI to redraw its whole frame. False if it can't.

        A size change is the only portable way to make a full-screen TUI repaint
        on demand, and it is what an ordinary terminal emitter does whenever its
        window is dragged. Sending one row shorter and back is a no-op for
        the user (the card re-sends its true size on the next `sizeChanged`
        anyway) but forces a fresh frame. The row stays away until Claude has
        redrawn without it: given back sooner, Claude sees no change and draws
        nothing (REPAINT_RESTORE_MS).

        This exists because a card in a workspace the user has not opened never
        gets one. Qt gives a QStackedWidget page NO resizeEvent until it is made
        current, so `TerminalView.sizeChanged` never fires, `resize` is never
        called, and nothing asks the child to redraw. If that child's prompt
        footer was missed on the way past (see `_on_idle_timeout`), the agent
        looks un-nudgeable until the user clicks the workspace — which is not a
        recovery mechanism. The card also asks for one when a dropdown left
        Claude's input box stranded (TerminalView._check_input_gap).

        The ROW, never a column. Claude answers any resize by clearing its
        screen from the home position and drawing it again at the new size.
        One column narrower, every row that reached the last column wraps onto
        one more, the redraw overflows the card's height, and each extra row
        pushes a copy of the screen's top row into the scrollback. Giving the
        column back draws the screen again, so the copies stay: one per
        repaint, which is how a reply's row showed up three times over in a
        card (measured on claude 2.1.316 at 30 and 36 rows). One row shorter
        wraps nothing and pushes nothing.

        Claude's redraw also brings back onto the screen the rows a dropdown
        had scrolled into the scrollback, so those were on screen and in the
        scrollback both. Once the redraw is in, REPAINT_DONE goes into the
        stream and the view takes them back out (_end_repaint).

        A request while one is still in flight is queued, not refused: it runs
        once that redraw is in. The view asks once per stranded box
        (TerminalView._check_input_gap), so a refusal there was never retried
        and the box stayed stranded.

        Deliberately a request and not a policy: the caller decides when an
        agent has waited long enough to be worth poking.
        """
        if not self.is_pty or not self.worker.is_running() or self._reflow_step:
            return False
        if self._repaint_size is not None or self._repaint_settling:
            self._repaint_again = True
            return True
        rows, cols = self.worker.rows, self.worker.cols
        if rows <= 2:       # already at PtyWorker's floor; nothing to give back
            return False
        if not self._resize_child(rows - 1, cols):
            return False
        self._repaint_size = (rows, cols)
        self._repaint_view = self._view_size
        self._repaint_drawn = False
        self._repaint_tail = ""
        self._repaint_hold_until = (time.monotonic()
                                    + REPAINT_HOLD_MAX_MS / 1000)
        self._repaint_restore.start(REPAINT_HOLD_MAX_MS)
        return True

    def repaint_in_flight(self) -> bool:
        """A `request_repaint` whose redraw is not in yet. The screen is
        between two frames until then: the one drawn a row short leaves a
        blank row more under the input box than Claude's own layout does, so
        the view doesn't judge the box now (TerminalView._check_input_gap)."""
        return self._repaint_size is not None or self._repaint_settling

    def _note_repaint_output(self, text: str) -> None:
        """A chunk of output while a repaint is in flight. The first home
        sequence starts the redraw it waits for; a spinner or hint redrawn in
        place never homes the cursor, so it doesn't count."""
        if not self._repaint_drawn:
            seen = self._repaint_tail + text
            if _REPAINT_HOME not in seen:
                keep = _home_prefix_len(seen)
                self._repaint_tail = seen[-keep:] if keep else ""
                return
            self._repaint_drawn = True
            self._repaint_tail = ""
        if self._repaint_size is not None:
            left = int((self._repaint_hold_until - time.monotonic()) * 1000)
            self._repaint_restore.start(max(0, min(REPAINT_RESTORE_MS, left)))
        if self._repaint_settling:
            self._repaint_quiet.start()

    def _end_repaint_hold(self) -> None:
        """Give the row back now: text is about to go to the child. The reply
        must not scroll a child one row shorter than its card, and a redraw
        still to come could show the typed words again and release a task's
        Enter early (_watch_task_echo). The marker still follows."""
        if self._repaint_size is not None:
            self._repaint_restore.stop()
            self._restore_after_repaint()

    def _repaint_owes_row(self, size) -> bool:
        """The child is still one row short of `size` and the view asked for
        no size since `request_repaint` took the row. A view that shrank by
        exactly that row leaves the child at the same size, so the worker's
        size alone can't tell."""
        rows, cols = size
        return ((self.worker.rows, self.worker.cols) == (rows - 1, cols)
                and self._view_size == self._repaint_view)

    def _restore_after_repaint(self) -> None:
        """Give the child back the row `request_repaint` took, then wait for
        its redraw to start and settle (REPAINT_DONE)."""
        size, self._repaint_size = self._repaint_size, None
        # a reflow started meanwhile or the view resized the child: either
        # one owns its size and redraws it, a queued request included
        if (size is None or self._reflow_step
                or not self._repaint_owes_row(size)
                or not self._resize_child(*size)):
            self._repaint_again = False
            return
        self._repaint_settling = True
        self._repaint_drawn = False
        self._repaint_tail = ""
        self._repaint_cap.start()

    def _end_repaint(self) -> None:
        """The redraw after the row came back is in: mark it in the stream so
        the live view and every replay pull back the same rows, then run a
        request that came in meanwhile."""
        if not self._repaint_settling:
            return
        self._repaint_settling = False
        self._repaint_quiet.stop()
        self._repaint_cap.stop()
        again, self._repaint_again = self._repaint_again, False
        if self._reflow_step or self._alt_screen:
            return
        flush = getattr(self.worker, "flush", None)
        if flush is not None:
            flush()     # redraw bytes still batched belong before the marker
        self._append_stream(REPAINT_DONE)
        if again:
            self.request_repaint()

    def _cancel_repaint(self, give_back: bool = False) -> None:
        """Forget a repaint in flight: a new child, or a reflow taking over
        the child's size and the scrollback. `give_back` returns the row the
        child is still short of. The next spawn takes the worker's size, so
        without it a Restart before the row came back started Claude one row
        shorter than its card. A reflow passes False, since it resizes the
        child itself."""
        size, self._repaint_size = self._repaint_size, None
        self._repaint_settling = False
        self._repaint_again = False
        self._repaint_restore.stop()
        self._repaint_quiet.stop()
        self._repaint_cap.stop()
        if (give_back and size is not None and not self._disposing
                and self._repaint_owes_row(size)):
            self._resize_child(*size)

    def pty_replay(self) -> str:
        return "".join(self._pty_buffer)

    def note_render_dup(self, info: dict) -> None:
        """The card's view saw doubled rows reach the scrollback
        (TerminalView._scan_for_copies): one RENDER-DUP line in session.log,
        naming the Claude version, and a dump of the stream with the sizes it
        was drawn at (app/render_dump.py). At most once per
        RENDER_DUP_REPORT_S, since a stream that doubles rows tends to keep
        doing it, and one dump holds the bytes."""
        now = time.time()
        if self._render_dup_at and now - self._render_dup_at < RENDER_DUP_REPORT_S:
            return
        self._render_dup_at = now
        version = (transcripts.latest_cli_version(self.spec.cwd,
                                                  self.spec.session_id)
                   if self.spec.provider == "claude" else "") or "?"
        path = ""
        if self.render_dump is not None:
            payload = {
                "agent": self.spec.name,
                "provider": self.spec.provider,
                "claude_version": version,
                "detected": dict(info),
                "geometry": [[off, g.rows, g.cols]
                             for off, g in self.replay_geometry()],
                "stream": self.pty_replay(),
            }
            try:
                path = self.render_dump(self, payload) or ""
            except Exception:
                path = ""
        if self.audit is not None:
            try:
                self.audit(
                    f"RENDER-DUP agent={self.spec.name} claude={version} "
                    f"size={info.get('rows')}x{info.get('cols')} "
                    f"period={info.get('period')} run={info.get('run')} "
                    f"text={str(info.get('text', ''))[:60]!r}"
                    + (f" dump={path}" if path else ""))
            except Exception:
                pass

    # ------------------------------------------------- prompt milestones ---

    def note_prompt_submitted(self, text: str):
        """Record that the user submitted `text` at the current stream
        position. Returns the mark, or None if it was not recorded.

        Called from TerminalCard, off TerminalView.promptSubmitted -- which
        fires ONLY on a bare Enter in the terminal, so AI Hive's own writes
        (nudge, scheduled sends) can never land here."""
        self.user_prompted.emit(text)
        if not self.is_pty:
            return None
        return self._add_mark(text, MARK_PROMPT)

    def note_clear_submitted(self, text: str) -> None:
        """The user just submitted `text`, a line typed in the card (its
        Enter already went through `write`). A /clear at an idle prompt
        starts no turn (is_clearing). One typed while a turn is open is only
        queued behind that turn, so it doesn't count. A /clear picked from a
        half typed command reads as that half and isn't recognized either."""
        self._only_cleared = (self._idle_submit
                              and self.spec.provider == "claude"
                              and text.split()[:1] == ["/clear"])

    def is_clearing(self) -> bool:
        """Claude is redrawing after the user's /clear. It reads as busy
        until BUSY_IDLE_MS of quiet, but no turn is running."""
        return (self._only_cleared and self.is_busy()
                and time.time() - self._last_submit_ts < CLEAR_REDRAW_S)

    def note_answer_submitted(self, answers):
        """Record that the user submitted an AskUserQuestion form, at the
        current stream position. `answers` is the hook's ["<header>:
        <answer>", ...] for the tooltip ([] when the payload had none).
        Returns the mark, or None if it was not recorded.

        Called from WorkspaceManager.sync_prompt_events off the form's
        PostToolUse edge, which fires only for a form the user answered (a
        cancelled one ends on Stop). Not gated on a card existing, like a
        reply mark: a hidden workspace's card places it on its next replay.
        The edge arrives up to a poll after the answer, by which time Claude
        has printed its "User answered" line above the stream position, and
        that line is what the card anchors the dot to."""
        if not self.is_pty:
            return None
        text = ("Answered: " + "; ".join(answers) if answers
                else ANSWER_TEXT)
        return self._add_mark(text, MARK_ANSWER)

    def _add_mark(self, text: str, kind: str) -> PromptMark:
        self._mark_seq += 1
        mark = PromptMark(uid=self._mark_seq, pos=self._pty_total,
                          text=text, ts=time.time(), seq=self._next_seq(),
                          kind=kind)
        self._prompt_marks.append(mark)
        while len(self._prompt_marks) > PROMPT_MARK_CAP:
            self._prompt_marks.pop(0)
        self.prompt_marks_changed.emit()
        return mark

    def prompt_marks(self) -> list:
        return list(self._prompt_marks)

    def clear_prompt_marks(self) -> bool:
        """Drop every milestone (the conversation was cleared or replaced).
        Guarded so a no-op stays silent."""
        if not self._prompt_marks:
            return False
        self._prompt_marks = []
        self.prompt_marks_changed.emit()
        return True

    def note_conversation_replaced(self) -> None:
        """The pinned conversation changed under us (a /clear or an in-TUI
        /resume). Drop the milestones and tell the card to drop the scrollback
        they were anchored in.

        This is the PRIMARY reset signal, not the ED 3 escape: measured on a
        live classic-renderer session, /clear emits no ED 3 at all and simply
        reprints the banner, so the old conversation would otherwise sit in the
        scrollbar behind a screen that has moved on."""
        if not self.is_pty:
            return
        self.clear_prompt_marks()
        self.clear_reply_marks()
        self.conversation_replaced.emit()

    def replay_marks(self) -> list:
        """[(offset within pty_replay(), mark)] for the marks whose bytes are
        still in the replay buffer.

        A mark older than `_pty_dropped` is discarded rather than clamped: its
        content has aged out of the buffer too, so there is no line left for it
        to point at and a clamped marker would just lie."""
        return [(m.pos - self._pty_dropped, m) for m in self._prompt_marks
                if m.pos >= self._pty_dropped]

    # -------------------------------------------------- reply milestones ---

    def note_reply_settled(self):
        """Record that a reply just finished (busy -> idle) at the current
        stream position -- the inline reply-time stamp shown right above the
        input box (see TerminalView.reply_anchor_line). Returns the mark, or
        None if it was not recorded.

        ONE mark per turn: a turn that settles again (Claude falls quiet
        whenever a tool runs longer than the idle window, so a single long
        reply settles several times) MOVES its existing mark to the new
        position and time instead of appending another. Otherwise one reply
        wears a stamp at every pause it happened to take rather than one at
        its end. `_note_submit` is what starts the next turn's mark.

        Called from `_on_idle_timeout` and NOT gated on a card existing
        (unlike a typed prompt, which can only ever originate from one): a
        hidden workspace keeps executing per the model-owns-processes
        invariant, and its reply history must still be there — via
        reply_replay_marks() — whenever a card is next built for it.

        Once Claude's Stop hook has ended the turn, the time is the hook's,
        not the clock's, and the first settle after it is the LAST one the
        mark follows (see note_reply_stopped). None once the mark is final."""
        if not self.is_pty or self._turn_mark_final:
            return None
        ts = self._turn_end_ts if self._turn_end_ts is not None else time.time()
        if self._turn_end_ts is not None:
            self._turn_mark_final = True   # the settle that closes this reply
        mark = self._turn_mark()
        if mark is not None:
            mark.pos = self._pty_total
            mark.seq = self._next_seq()
            mark.ts = ts
            self.reply_marks_changed.emit()
            return mark
        self._reply_mark_seq += 1
        mark = ReplyMark(uid=self._reply_mark_seq, pos=self._pty_total, ts=ts,
                         seq=self._next_seq())
        self._turn_mark_uid = mark.uid
        self._reply_marks.append(mark)
        while len(self._reply_marks) > REPLY_MARK_CAP:
            self._reply_marks.pop(0)
        self.reply_marks_changed.emit()
        return mark

    def _turn_mark(self):
        """The open turn's reply mark, or None if it has not settled yet."""
        if (self._turn_mark_uid is not None and self._reply_marks
                and self._reply_marks[-1].uid == self._turn_mark_uid):
            return self._reply_marks[-1]
        return None

    def note_reply_stopped(self, ts: float) -> None:
        """Claude's Stop hook fired at `ts`: the reply of the open turn ended
        then, whether on a statement or a question. Called for every Stop by
        workspace_manager.sync_prompt_events.

        Without this a turn's mark followed EVERY later settle, and a settle is
        only 2 s of quiet after any output at all. A card resized by a
        workspace switch makes the full-screen TUI redraw its frame, and Claude
        prints a "recap" block when the user comes back to an idle session;
        both settle like a reply ending. Measured live: a reply that finished
        at 18:21 wore "22:27", the moment its workspace was next opened, while
        the Stop hook's own line right above it said 18:21:47.

        So the hook's time IS the stamp time, and the mark moves once more, to
        the settle that follows the hook (the reply's footer is drawn by
        then), and never again. If the agent has already settled when the hook
        is polled in, that settle was the last one and the mark is final now.
        A later Stop with no submit in between is Claude replying on its own
        (a background task finished), which is a new ending for the same
        turn, so it reopens the mark to follow that one instead."""
        self._close_awaited_turn()      # the turn ended (TURN_QUIET_S)
        # a reply ended then, even one Claude gave on its own after a
        # background task, whose output opened no turn (last_active_at).
        # max(): a Stop polled in late or replayed must not move it back.
        if isinstance(ts, (int, float)) and ts <= time.time():
            self._last_reply_ts = max(self._last_reply_ts, float(ts))
        if not self.is_pty or not self._turn_open:
            return
        self._turn_end_ts = ts
        self._turn_mark_final = False
        mark = self._turn_mark()
        if mark is None:
            return      # the next settle mints it, with this time
        mark.ts = ts
        if not self._busy:
            self._turn_mark_final = True
        self.reply_marks_changed.emit()

    def reply_marks(self) -> list:
        return list(self._reply_marks)

    def clear_reply_marks(self) -> bool:
        """Drop every reply milestone. Guarded so a no-op stays silent."""
        if not self._reply_marks:
            return False
        self._reply_marks = []
        self._turn_mark_uid = None   # nothing left for this turn to move
        self.reply_marks_changed.emit()
        return True

    def reply_replay_marks(self) -> list:
        """Same shape and same discard rule as replay_marks(), for reply
        milestones."""
        return [(m.pos - self._pty_dropped, m) for m in self._reply_marks
                if m.pos >= self._pty_dropped]

    def seed_pty_replay(self, text: str) -> bool:
        """Preload the screen a previous run left behind, so a RESTORED but
        not-yet-started card paints its conversation instead of a black
        rectangle (see app/screen_snapshot.py).

        Only ever seeds a pty agent that has produced nothing this run —
        never a live one, whose buffer is the real thing. It goes into
        `_pty_buffer` rather than straight to the view because that is the
        one source every card already replays from (`TerminalCard.__init__`),
        so a card built later (a retile, a workspace switch) shows the same
        screen instead of only the card that happened to exist at launch.

        `restart()` clears the buffer, so a deliberate fresh session drops the
        old screen. `start()` deliberately does NOT: waking a stopped card
        resumes its conversation, and the replayed screen scrolling up out of
        the way is exactly what a real terminal would do."""
        if not self.is_pty or self._pty_buffer or not text:
            return False
        self._pty_buffer = [text]
        self._pty_bytes = len(text)
        self._pty_total = len(text)
        self._pty_dropped = 0
        self._pty_seed = text
        # the previous run never recorded the size it drew this at
        self._geometry = []
        return True

    def seed_written_over(self) -> bool:
        """True when this buffer STARTED as a restored snapshot and a live
        child has since written past it.

        The distinction the card's settled-size projection needs. Re-projecting
        the buffer at the real width is right for an ordinary rebuild (a
        retile, a workspace switch), where the buffer IS the live conversation.
        It is wrong for a snapshot a child has drawn over: that seed is the
        previous run's screen, and a running agent is supposed to get a clean
        terminal it fills itself (see `drop_seeded_screen`). Comparing the
        buffer to the snapshot is the only way to tell those apart -- the agent
        being RUNNING is not, since the launch autostart starts agents
        synchronously, well before any card has a settled size."""
        return bool(self._pty_seed) and self._pty_buffer != [self._pty_seed]

    def has_pristine_seed(self) -> bool:
        """The inverse: the buffer is EXACTLY a restored snapshot and nothing
        has been drawn over it.

        True only while a card is being built at launch over last session's
        screen, since `_pty_seed` is set by `seed_pty_replay` alone (called
        from `create_main_window`, before the window exists) and cleared by
        `drop_seeded_screen`/`restart`. That is what lets the card tell a
        LAUNCH build from a REBUILD of a live agent (a retile, a workspace
        switch), which must keep painting instantly -- see
        `TerminalCard.__init__` and the boot veil it raises here.
        """
        return bool(self._pty_seed) and self._pty_buffer == [self._pty_seed]

    def drop_seeded_screen(self) -> bool:
        """Forget a restored screen that no live child has drawn over.

        A snapshot exists to keep a card the user left STOPPED from reading
        as a dead black rectangle. The moment a child is launching behind
        that card the snapshot has no job left: the TUI paints its own frame
        within seconds, and until it does the seeded copy is WORSE than an
        empty terminal, because it was fed before the tiling grid gave the
        card a real size and pyte cannot reflow it (see
        `TerminalCard._on_status`, which is what calls this).

        Only ever drops the seed itself: once the child has written a single
        byte the buffer is the real screen and must survive."""
        if not self._pty_seed:
            return False
        dropped = self._pty_buffer == [self._pty_seed]
        self._pty_seed = ""
        if not dropped:
            return False
        self._pty_buffer = []
        self._pty_bytes = 0
        # those bytes left the front of the buffer like any aged-out tail, so
        # offsets into pty_replay() (marks, sizes) must stop counting them
        self._pty_dropped = self._pty_total
        self._trim_geometry()
        return True

    def dispose(self) -> None:
        """Final teardown on card close / workspace delete / app quit."""
        self._disposing = True
        self._cancel_reflow()
        self.worker.dispose()

    def notice(self, text: str) -> None:
        """Append a system-stream notice to the log (and any live cards)."""
        self._emit(STREAM_SYSTEM, text.rstrip("\n") + "\n")

    def set_task(self, text: str) -> None:
        # sanitize at the model boundary: task text can arrive from MCP tool
        # calls / session JSON carrying lone surrogates, which strict UTF-8
        # sinks (board file, pty pipe) refuse to encode
        text = sanitize_text(text).strip()
        if text != self.current_task:
            before = self.summary()
            self.current_task = text
            self.task_changed.emit(text)
            if self.summary() != before:
                self.summary_changed.emit(self.summary())

    def summary(self) -> str:
        """One-line conversation summary, matching the provider's resume menu.

        The live conversation title is the authoritative summary for the
        header; an AI Hive task is only a fallback until the provider reports
        that title (or for agents without one).
        """
        return self._ai_title or self.current_task

    def recap(self) -> str:
        """Claude's newest recap of this conversation, unless work followed
        it (transcripts.latest_recap). "" for other providers, which write
        none. Read when the sleep screen shows, so it is never stored."""
        spec = self.spec
        if spec.provider != "claude" or not spec.session_id:
            return ""
        return sanitize_text(
            transcripts.latest_recap(spec.cwd, spec.session_id)).strip()

    def ai_title(self) -> str:
        """The provider's live conversation title, "" until it reports one."""
        return self._ai_title

    def set_ai_title(self, text: str) -> None:
        """Adopt the provider's latest conversation summary.
        Transient — never persisted; refreshed by the manager's poll."""
        text = sanitize_text(text or "").strip()
        if text == self._ai_title:
            return
        before = self.summary()
        self._ai_title = text
        if self.summary() != before:   # only when the DISPLAYED summary changes
            self.summary_changed.emit(self.summary())

    def set_token_usage(self, used: int, window: int) -> None:
        """Adopt the latest context-window occupancy read from the session log.
        Transient — never persisted, never marks the session dirty (like the AI
        title); emits only when the DISPLAYED badge text actually changes."""
        if used == self._token_used and window == self._token_window:
            return
        before = self.token_badge()
        self._token_used = max(0, int(used))
        self._token_window = max(0, int(window))
        if self.token_badge() != before:
            self.tokens_changed.emit(self.token_badge())

    def token_badge(self) -> str:
        """Compact context-usage string for the card header, e.g. "20% of 1M".
        Empty until a provider reports actual context usage."""
        if self._token_used <= 0 or self._token_window <= 0:
            return ""
        pct = min(100, round(self._token_used * 100 / self._token_window))
        if self._token_window >= 1_000_000:
            win = f"{self._token_window // 1_000_000}M"
        else:
            win = f"{self._token_window // 1000}K"
        return f"{pct}% of {win}"

    def set_cache_reading(self, reading) -> None:
        """Adopt what the transcript says about the last turn's prompt cache
        (transcripts.latest_cache_reading), and which account that turn ran
        on: the running child's, unless the turn is older than the child. A
        turn that ended just before an account switch can be read only after
        it, so an older one keeps the account known until then."""
        if reading is not None and (self._cache_login is None
                                    or reading.at >= self._session_started):
            self._cache_login = self._launch_login
        self._cache_reading = reading
        self.refresh_cache_state()

    def refresh_cache_state(self) -> None:
        """Re-judge the cache by the clock; emits only when it changed."""
        state = self.cache_state()
        if state != self._cache_state:
            self._cache_state = state
            self.cache_changed.emit(state)

    def _cache_reason(self, now: float) -> str:
        reading = self._cache_reading
        if reading is None:
            return ""
        model = prompt_cache.model_now(
            reading, self._session_started,
            transcripts.claude_model_label(self.spec.model))
        return prompt_cache.reason(reading, now, model,
                                   self._cache_login != self.spec.account)

    def context_tokens(self) -> int:
        """How much its conversation held at the last turn, 0 when unknown."""
        return max(0, self._token_used)

    def cache_state(self) -> str:
        """prompt_cache.CACHED, UNCACHED, or "" when nothing says."""
        return prompt_cache.state(self._cache_reason(time.time()))

    def cache_tip(self) -> str:
        """The header icon's tooltip as of now."""
        now = time.time()
        return prompt_cache.tip(self._cache_reason(now), self._cache_reading,
                                now, self._token_used)

    def _seed_live_state(self) -> None:
        """Set the live model, effort and permission mode from the launch spec,
        which is what a brand-new agent of this kind shows.

        A Claude flag left on Default is filled from what the CLI will pick
        without it: the saved effort for that model and the mode a new
        conversation starts in. Claude writes no transcript until the first
        prompt, so a new card said "Opus · manual" over a terminal that was
        on Opus 5.5 at xhigh in auto mode until the user typed something."""
        spec = self.spec
        self._live_effort = (spec.effort or "").strip()
        self._live_mode = (getattr(spec, "permission_mode", "") or "").strip()
        self._live_model = self._seed_model()
        if spec.provider == "claude":
            if not self._live_effort:
                self._live_effort = providers.user_default_effort(
                    (spec.model or "").strip())
            if not self._live_mode:
                self._live_mode = providers.user_default_permission_mode(
                    spec.cwd)
        if spec.provider == "openai" and not self._live_effort:
            _, configured_effort = transcripts.codex_user_defaults()
            self._live_effort = configured_effort.strip()
        if spec.provider == "grok":
            # grok writes nothing until its first frame: what a new
            # conversation starts on, as grok's own settings say
            default_model, default_effort, mode = (
                transcripts.grok_user_defaults())
            if not self._live_effort and not (spec.model or "").strip():
                self._live_effort = default_effort
            if "--always-approve" in (spec.args or []):
                mode = transcripts.GROK_AUTO_APPROVE    # the card's own flag
            if not self._live_mode:
                self._live_mode = mode

    def restart_moves_model(self) -> bool:
        """A restart would come up on another model or effort than the one
        picked with /model or /effort since."""
        chosen = (self.spec.model or "").strip()
        effort = ((self.spec.effort or "").strip()
                  or (providers.user_default_effort(chosen)
                      if self.spec.provider == "claude" else ""))
        return (not prompt_cache._same_model(self._live_model,
                                             self._seed_model())
                # "max" is never saved, so it is a pick of this session even
                # where nothing says what the CLI starts on
                or bool(self._live_effort and effort != self._live_effort
                        and (effort or self._live_effort == "max")))

    def _reset_to_launch_defaults(self, keep_mode: bool = False) -> None:
        """Drop what the old conversation left on this agent, so a restart
        reads like closing the card and opening a new agent of the same kind.

        What stays is what the user set up: name, folder, lane, model,
        effort and permission mode as launched, font size. What goes is state
        that belonged to the conversation: a permission mode the user shifted
        into (the manager writes it back to the spec, so without this a
        restart would come up in plan or auto mode), a /model or /effort
        override, the AI title, the context badge and the assigned task."""
        if not keep_mode:       # the manager writes the live one to the spec
            self.spec.set_permission_mode(self.spec.launch_permission_mode)
        before = self.model_badge()
        self._seed_live_state()
        if self.model_badge() != before:
            self.model_changed.emit(self.model_badge())
        self.set_ai_title("")
        self.set_token_usage(0, 0)
        self.set_task("")
        self.set_assignment(AssignmentState.IDLE)

    def _seed_model(self) -> str:
        """The model label to show before the transcript has said anything.
        Claude agents launched on "Default" pass no --model, so the CLI falls
        back to the user's own saved setting: read that rather than show
        nothing. Gemini agents do the same from ~/.gemini/antigravity-cli/settings.json,
        Grok agents from grok's settings and model catalog under ~/.grok.
        Other providers show spec.model verbatim."""
        chosen = (self.spec.model or "").strip()
        if self.spec.provider == "claude":
            return transcripts.claude_model_label(
                chosen or providers.user_default_model())
        if self.spec.provider == "gemini":
            raw = chosen or providers.gemini_user_default_model()
            model, effort = transcripts.parse_gemini_model_effort(raw)
            if effort and not self._live_effort:
                self._live_effort = effort
            return model or raw
        if self.spec.provider == "openai":
            raw = chosen or transcripts.codex_user_defaults()[0]
            return transcripts.codex_model_display(raw)
        if self.spec.provider == "grok":
            raw = chosen or transcripts.grok_user_defaults()[0]
            return transcripts.grok_model_display(raw)
        if self.spec.provider == "muse":
            # muse keeps no default model in its settings: until the
            # session names one, Default shows no model chip
            return transcripts.muse_model_display(chosen)
        return chosen

    def set_live_model(self, model: str, effort: str, mode: str = "") -> None:
        """Adopt the model/effort/permission mode the conversation is actually
        on, as read from the transcript. The BADGE is transient like the AI
        title and the token badge: never marks the session dirty here, and emits
        only when the DISPLAYED text changes (this polls every couple of
        seconds). An empty reading is ignored rather than blanking a good label:
        a fresh conversation has no evidence yet, and the launch seed is still
        right. Persisting the mode is the manager's job, deliberately kept out
        of here so this stays a pure display update."""
        model = (model or "").strip()
        effort = (effort or "").strip()
        mode = (mode or "").strip()
        if not model and not effort and not mode:
            return
        before = self.model_badge()
        if model:
            self._live_model = model
        if effort:
            self._live_effort = effort
        if mode:
            self._live_mode = mode
        if self.model_badge() != before:
            self.model_changed.emit(self.model_badge())

    def permission_mode(self) -> str:
        """The raw permission-mode token this agent is in, as the CLI names it
        ("", "default", "auto", "plan", ...). "" for a Claude agent means
        nothing says what the CLI starts in (providers.
        user_default_permission_mode) and reads as manual; for anything else
        it means the concept does not apply."""
        return self._live_mode

    def permission_mode_label(self) -> str:
        """That mode as it reads on the card, e.g. "auto" / "plan" / "manual".
        "" for a non-AI agent, which has no such mode at all."""
        if self.spec.provider == "claude":
            return providers.permission_mode_display(self._live_mode)
        if self.spec.provider == "gemini":
            return providers.gemini_permission_mode_display(self._live_mode)
        if self.spec.provider == "openai":
            return self._live_mode
        if self.spec.provider == "grok":
            # only auto-approve is worth a word: grok's ask-each-time is
            # its plain state, as "default" names it in its events
            return (self._live_mode
                    if self._live_mode == transcripts.GROK_AUTO_APPROVE
                    else "")
        return ""

    def model_badge(self) -> str:
        """Compact "what am I running on" string for the card header, e.g.
        "Opus 5 · high · plan" (model, effort, permission mode). Effort is
        dropped when it is the CLI's own default and the mode when the agent
        has none; "" when even the model is unknown (a non-Claude agent on a
        bare command), which hides the chip entirely."""
        if not self._live_model:
            return ""
        parts = [self._live_model]
        if self._live_effort:
            parts.append(self._live_effort)
        mode = self.permission_mode_label()
        if mode:
            parts.append(mode)
        return " · ".join(parts)

    def live_model(self) -> tuple[str, str]:
        return (self._live_model, self._live_effort)

    def set_assignment(self, state) -> None:
        if state is not self.assignment:
            self.assignment = state
            self.assignment_changed.emit(state)

    def set_name(self, name: str) -> None:
        """User-facing rename of the display NAME.

        custom_name is still set, and still persisted, even though nothing
        renames an agent behind the user's back any more: it is what a restore
        reads to know the name was chosen rather than generated."""
        name = sanitize_text(name or "").strip()
        if name and name != self.spec.name:
            self.spec.name = name
            self.spec.custom_name = True
            self.name_changed.emit(name)

    def set_font(self, px: int) -> None:
        px = int(px)
        if px != self.spec.font_px:
            self.spec.font_px = px
            self.font_changed.emit(px)

    def roster_row(self) -> dict:
        row = {
            "name": self.spec.name, "role": self.spec.role,
            "provider": self.spec.provider,
            # match the Activity panel's fallback so both roster views agree
            "model": self.spec.model or self.spec.provider or self.spec.kind.value,
            # the same text the card header shows: the live conversation
            # title, else the assigned task. An assigned task goes stale once
            # it is done, while the title follows the work. With only the task
            # this column read "-" for almost every agent.
            "status": "asleep" if self._asleep else self.status.value,
            "task": self.summary(),
            "assignment": ASSIGNMENT_LABEL.get(self.assignment, ""),
        }
        # the roster's lane columns (coordination._with_lane_columns): a laned
        # agent is told to skim this table instead of the whole log
        lane = getattr(self.spec, "lane", None) or {}
        if lane.get("branch"):
            row["lane"] = lane["branch"]
            view = self.lane_view
            if view is not None:
                parts = [f"+{view.ahead}" if view.ahead else "",
                         f"{len(view.dirty)} dirty" if view.dirty else ""]
                row["ahead_dirty"] = " ".join(p for p in parts if p)
                files = view.touching()
                shown = ", ".join(files[:3])
                row["touching"] = (shown + f" (+{len(files) - 3})"
                                   if len(files) > 3 else shown)
        return row

    def nudge(self, text: str,
              on_done: "Callable[[bool], None] | None" = None,
              deadline: float = 0.0) -> bool:
        """Type `text` at the agent's prompt and submit it, WITHOUT touching any
        persisted metadata. Returns False when the agent can't take it: not
        ready, another typed submit still in flight (`submit_in_flight`), or
        the text could not be written.

        True means the text was typed, not that it was submitted. The Enter
        follows later (`_write_task_to_pty`) and a restart can drop it.
        `on_done` hears which, once, after this returns: True when the Enter
        was written, False when it was dropped. A `deadline` (walltime) drops
        an Enter that would go after it; the text stays in the box. Closer
        to its deadline than the Enter may take, nothing is typed at all:
        TASK_SUBMIT_MS, or for Claude and Codex `_echo_wait_ms`, since
        their Enter waits for the echo and an Enter dropped there leaves the
        text in the box, blocking every later nudge.

        A nudge is a message inside work the agent already has (the
        auto-continue after a plan-limit reset, a scheduled send), so it never
        overwrites `current_task` or the assignment: both are persisted and
        shown in the sidebar and on the board.

        Unlike `write`, this does NOT stamp `_last_input_ts`: the work it
        kicks off must still light the sidebar's "working" pulse.
        """
        text = sanitize_text(text or "").strip()
        if not text or not self.is_pty:
            return False
        if not (self._prompt_ready and self.worker.is_running()):
            return False
        if self._pending_submits or self._typed_left:
            return False
        reach_ms = _echo_wait_ms(self.spec.provider) or TASK_SUBMIT_MS
        if deadline and time.time() + reach_ms / 1000 >= deadline:
            return False    # its Enter might not go out in time: type nothing
        return self._write_task_to_pty(text, on_done, deadline)

    def remote_control_command(self) -> str:
        """What the card's Remote control button types, or "" when this
        agent's CLI has no per-session remote control
        (providers.REMOTE_CONTROL_COMMANDS)."""
        if not self.is_pty:
            return ""
        return providers.remote_control_command(
            self.spec.provider, self.spec.name, self.spec.program)

    def start_remote_control(self) -> bool:
        """Type the provider's remote-control command, on the user's click.
        It goes through `nudge`, so it is refused rather than joined to a
        task still waiting for its Enter, and Claude gets its Enter only
        once it has drawn the text. The CLI shows the link (and, for
        Claude, the QR code) in the card itself. Nothing is persisted: a
        restarted agent starts without remote control, as the CLI would."""
        command = self.remote_control_command()
        return bool(command) and self.nudge(command)

    def launched_at(self) -> float:
        """Walltime this agent's current child was started, 0.0 before."""
        return self._session_started

    def submit_in_flight(self) -> bool:
        """A typed task or nudge is still waiting for its Enter. Typing
        another now would join it into one prompt."""
        return bool(self._pending_submits)

    def typed_text_left(self) -> bool:
        """A dropped Enter left typed text in the box (`_typed_left`)."""
        return self._typed_left

    # ------------------------------------------------- deferred messages ---
    # A scheduled message is a submit the user deferred: they typed it now and
    # chose when it should go in. Everything here is bookkeeping — the actual
    # send is `nudge` above, driven by MainWindow's tick, for the same reason
    # the plan-limit auto-continue lives there rather than in the model.

    def schedule_message(self, text: str, due_ts: float) -> ScheduledMessage | None:
        """Queue `text` to be typed in at `due_ts`. Returns the entry, or None
        when the text is empty or this agent is already at its cap."""
        text = sanitize_text(text or "").strip()
        if not text or len(self.pending_scheduled()) >= scheduled_send.MAX_PER_AGENT:
            return None
        msg = ScheduledMessage(text=text, due_ts=float(due_ts))
        self._scheduled.append(msg)
        self.scheduled_changed.emit()
        return msg

    def scheduled_messages(self) -> list[ScheduledMessage]:
        """Everything still held, soonest first. Sent entries are dropped as
        they go out, so in practice this is the pending ones plus any missed
        entry still waiting for the user to notice it."""
        return sorted(self._scheduled, key=lambda m: m.due_ts)

    def pending_scheduled(self) -> list[ScheduledMessage]:
        return [m for m in self.scheduled_messages() if m.is_pending()]

    def next_scheduled(self) -> ScheduledMessage | None:
        """The soonest pending message — what the card's countdown shows."""
        pending = self.pending_scheduled()
        return pending[0] if pending else None

    def due_scheduled(self, now: float | None = None) -> list[ScheduledMessage]:
        return [m for m in self.scheduled_messages() if m.is_due(now)]

    def missed_scheduled(self) -> list[ScheduledMessage]:
        return [m for m in self.scheduled_messages() if m.state == MISSED]

    def find_scheduled(self, mid: str) -> ScheduledMessage | None:
        return next((m for m in self._scheduled if m.id == mid), None)

    def cancel_scheduled(self, mid: str) -> bool:
        """Drop a message entirely (the user cancelled it, or dismissed a
        missed one). Removes rather than marks so it stops being persisted."""
        msg = self.find_scheduled(mid)
        if msg is None or msg.in_flight:
            # in flight: its text is already typed and its Enter will follow,
            # so dropping the entry would only hide a message that still runs
            return False
        self._scheduled.remove(msg)
        self.scheduled_changed.emit()
        return True

    def reschedule(self, mid: str, text: str, due_ts: float) -> bool:
        """Edit an already-queued message's text and/or fire time in place,
        keeping its identity -- the alternative (cancel + re-create) loses its
        spot silently. A MISSED entry given a future time is revived to
        PENDING: MISSED only means "was due and nobody acted on it", not a
        dead end."""
        msg = self.find_scheduled(mid)
        text = sanitize_text(text or "").strip()
        if msg is None or msg.in_flight or not text:
            return False
        msg.text = text
        msg.due_ts = float(due_ts)
        if msg.due_ts > time.time():
            msg.state = PENDING
            msg.attempts = 0
            msg.saved = ""      # it has a time of its own now
        self.scheduled_changed.emit()
        return True

    def retry_scheduled(self, mid: str) -> bool:
        """Queue a missed message again, due now, for the tick and its
        checks to deliver."""
        msg = self.find_scheduled(mid)
        if msg is None or msg.state != MISSED:
            return False
        msg.state, msg.due_ts, msg.attempts = PENDING, time.time(), 0
        self.scheduled_changed.emit()
        return True

    def mark_scheduled_sent(self, mid: str) -> bool:
        """It went in. The entry is DROPPED, not kept: the conversation itself
        is the record of what was said, and this is a queue, not a ledger."""
        msg = self.find_scheduled(mid)
        if msg is None:
            return False
        msg.state = SENT
        self._scheduled.remove(msg)
        self.scheduled_changed.emit()
        return True

    def mark_scheduled_missed(self, mid: str) -> bool:
        """Give up on delivering it, but KEEP it visible. The user chose a time
        and it did not happen; silently discarding that is how an unattended
        hand-off disappears without trace."""
        msg = self.find_scheduled(mid)
        if msg is None or msg.state == MISSED:
            return False
        msg.state = MISSED
        self.scheduled_changed.emit()
        return True

    def set_scheduled_in_flight(self, mid: str, flag: bool) -> None:
        """Mark a message typed and waiting for its Enter, or not any more.
        Emits `scheduled_flight_changed`, never `scheduled_changed`: nothing
        persisted changes."""
        msg = self.find_scheduled(mid)
        if msg is not None and msg.in_flight != bool(flag):
            msg.in_flight = bool(flag)
            self.scheduled_flight_changed.emit()

    def note_scheduled_attempt(self, mid: str) -> None:
        """Record a delivery attempt that the agent refused (its TUI is not
        ready yet). Deliberately does NOT emit: this happens on the tick, and
        the queue's shape has not changed."""
        msg = self.find_scheduled(mid)
        if msg is not None:
            msg.attempts += 1

    def scheduled_dicts(self) -> list[dict]:
        """The PENDING queue, for the session file. Missed entries are left out
        on purpose: on the next launch they would be re-derived as missed
        anyway, and a stale one would linger on the card forever."""
        return [m.to_dict() for m in self.pending_scheduled()]

    def restore_scheduled(self, rows) -> None:
        """Rebuild the queue from a session record.

        CRITICAL: anything whose time has already passed comes back MISSED, and
        is never sent. A message set for 3am that the app was closed for must
        not fire at 10am into a conversation that has moved on — the agent may
        have been restarted, the work it was chaining onto may be long done, and
        an unexpected prompt hours late is both a surprise and real quota spent.
        The user sees it on the card and decides.
        """
        if not rows:
            return
        now = time.time()
        for row in rows or []:
            if len(self._scheduled) >= scheduled_send.MAX_PER_AGENT:
                break
            if not isinstance(row, dict):
                continue
            msg = ScheduledMessage.from_dict(row)
            if msg is None:
                continue
            if msg.state == PENDING and msg.due_ts <= now:
                msg.state = MISSED
            self._scheduled.append(msg)
        if self._scheduled:
            self.scheduled_changed.emit()

    # ---------------------------------------- messages waiting for lanes ---
    # The same bookkeeping for app/event_wait.py. MainWindow's EventWaits
    # looks at the lanes and delivers.

    def event_waits(self) -> list[EventWait]:
        return list(self._event_waits)

    def find_event_wait(self, wid: str) -> EventWait | None:
        return next((w for w in self._event_waits if w.id == wid), None)

    def add_event_wait(self, wait: EventWait) -> bool:
        """Hold `wait`. False when it is empty or this agent is at its cap."""
        wait.text = sanitize_text(wait.text or "").strip()
        if (not wait.text or not wait.sources or len(self._event_waits)
                >= scheduled_send.MAX_PER_AGENT):
            return False
        self._event_waits.append(wait)
        self.scheduled_changed.emit()
        return True

    def replace_event_wait(self, wid: str, wait: EventWait) -> bool:
        """The user edited a wait: `wait` takes its place and its id. False
        when it was delivered or is being typed in meanwhile."""
        old = self.find_event_wait(wid)
        wait.text = sanitize_text(wait.text or "").strip()
        if (old is None or old.state == SENDING or not wait.text
                or not wait.sources):
            return False
        wait.id = old.id
        self._event_waits[self._event_waits.index(old)] = wait
        self.scheduled_changed.emit()
        return True

    def drop_event_wait(self, wid: str, sent: bool = False) -> bool:
        """Cancelled, or `sent`. One being typed in can't be cancelled: its
        text is in the box and its Enter follows."""
        wait = self.find_event_wait(wid)
        if wait is None or (wait.state == SENDING and not sent):
            return False
        self._event_waits.remove(wait)
        self.scheduled_changed.emit()
        return True

    def event_waits_edited(self) -> None:
        """Something saved in a wait changed in place."""
        self.scheduled_changed.emit()

    def set_event_status(self, wait: EventWait, status: str,
                         level: str) -> None:
        if (wait.status, wait.level) != (status, level):
            wait.status, wait.level = status, level
            self.event_status_changed.emit()

    def event_wait_dicts(self) -> list[dict]:
        return [w.to_dict() for w in self._event_waits]

    def restore_event_waits(self, rows) -> None:
        """Rebuild the waits from a session record. They have no expiry, so
        each goes on waiting, except one that was being sent
        (EventWait.from_dict)."""
        for row in rows if isinstance(rows, list) else []:
            if len(self._event_waits) >= scheduled_send.MAX_PER_AGENT:
                break
            wait = EventWait.from_dict(row)
            if wait is not None:
                self._event_waits.append(wait)
        if self._event_waits:
            self.scheduled_changed.emit()

    def _write_task_to_pty(self, text: str,
                           on_done: "Callable[[bool], None] | None" = None,
                           deadline: float = 0.0) -> bool:
        """Type `text`, then queue its Enter. False when the text itself
        could not be written: then no Enter is queued, because it would
        submit whatever draft sat in the box."""
        # A reflow's reprint of the whole conversation can hold the same
        # words, and the echo watch would read them as the task drawn and
        # release the Enter early. The child gets the card's rows back first.
        # A repaint's redraw can hold them too.
        self._end_reflow(cut_off=True)
        self._end_repaint_hold()
        # counted even when the write fails: part of it may have gone in, and
        # Ship's emptying must not Backspace over that (`typed_tasks`)
        self._typed_tasks += 1
        body = text.replace("\r\n", "\r").replace("\n", "\r")
        if "\r" in body:  # multi-line: bracketed paste, then submit
            body = "\x1b[200~" + body + "\x1b[201~"
        if not self.worker.write(body):
            return False
        # submit AFTER a beat, and for Claude and Codex only once they have
        # drawn the text: a CR read along with it counts as part of a paste
        # (see TASK_SUBMIT_MS). Guard on the submit generation so a restart
        # inside the window (which bumps _submit_gen) can't fire this stray CR
        # into a fresh session. We deliberately do NOT also gate on
        # _prompt_ready: in the normal path it is always True here, and adding
        # it only risks suppressing a legitimate submit on this timing-
        # sensitive path. The generation check alone covers the restart race.
        # Every provider's Enter is tracked the same way, so `nudge` can see
        # it in flight and a restart can tell `on_done` it was dropped.
        echo_ms = _echo_wait_ms(self.spec.provider)
        pending = _PendingSubmit(self._submit_gen,
                                 _echo_needle(text) if echo_ms else "",
                                 wait_echo=bool(echo_ms), on_done=on_done,
                                 beat_ms=(CODEX_ECHO_BEAT_MS
                                          if self.spec.provider == "openai"
                                          else 0),
                                 deadline=deadline)
        self._pending_submits.append(pending)
        # bound to self: a card closed meanwhile deletes the agent, and its
        # timers go with it
        QTimer.singleShot(TASK_SUBMIT_MS, self,
                          lambda: self._submit_floor(pending))
        if echo_ms:
            QTimer.singleShot(echo_ms, self,
                              lambda: self._submit_pending(pending))
        return True

    def _submit_typed(self, gen: int) -> bool:
        """The Enter that submits a typed task, unless a restart came first.
        True when it was written."""
        if (self._submit_gen == gen and self.worker.is_running()
                and self.worker.write("\r")):
            # a delivered task and an auto-continue nudge are submits like
            # any other: their replies get a stamp
            self._note_submit()
            return True
        return False

    def _submit_floor(self, pending: _PendingSubmit) -> None:
        pending.floor = True
        if pending.echoed or not pending.wait_echo:
            self._submit_pending(pending)

    def _submit_pending(self, pending: _PendingSubmit) -> None:
        """Send `pending`'s Enter once. Called by the echo, after the floor,
        or by the fallback timer, whichever is first; a restart has already
        dropped it from the list."""
        if pending not in self._pending_submits:
            return
        self._pending_submits.remove(pending)
        if pending.deadline and time.time() >= pending.deadline:
            ok = False
        else:
            ok = self._submit_typed(pending.gen)
        if (not ok and pending.gen == self._submit_gen
                and self.worker.is_running()):
            self._typed_left = True     # same child: the text is still there
        self._finish_submit(pending, ok)

    def _drop_pending_submits(self) -> None:
        """A (re)start: no queued Enter may reach the fresh child, and each
        one's sender hears it was dropped."""
        dropped, self._pending_submits = self._pending_submits, []
        self._typed_left = False      # a fresh child has an empty box
        for pending in dropped:
            self._finish_submit(pending, False)

    @staticmethod
    def _finish_submit(pending: _PendingSubmit, ok: bool) -> None:
        done, pending.on_done = pending.on_done, None
        if done is not None:
            done(ok)

    def _watch_task_echo(self, stripped: str) -> None:
        """Mark typed tasks whose text the CLI has now drawn. Only output that
        arrived AFTER the text was typed counts, so a screen that already
        showed the same words can't release the Enter early."""
        for pending in list(self._pending_submits):
            if pending.seen or not pending.wait_echo:
                continue
            pending.tail = (pending.tail + stripped)[-2000:]
            low = _despace(pending.tail)
            if (pending.needle and pending.needle in low) \
                    or any(p in low for p in _PASTED_PLACEHOLDERS):
                pending.seen = True
                if pending.beat_ms:
                    QTimer.singleShot(pending.beat_ms, self,
                                      lambda p=pending: self._echo_done(p))
                else:
                    self._echo_done(pending)

    def _echo_done(self, pending: _PendingSubmit) -> None:
        pending.echoed = True
        if pending.floor:
            self._submit_pending(pending)

    def send_command(self, text: str) -> None:
        if self.is_pty:  # pty terminals take raw keystrokes, not line commands
            self.worker.send_line(text)
            return
        text = text.rstrip("\n")
        if not text:
            return
        if text.strip().lower() in CLEAR_COMMANDS:
            self.log.clear()
            self.cleared.emit()
            return
        self._emit(STREAM_INPUT, f"> {text}\n")
        self._hint_if_tty_only(text.strip())
        if not self.worker.send_line(text):
            self._emit(STREAM_SYSTEM,
                       "[not running; hover the ⋯ on the card header and click ↻ to restart]\n")

    def _hint_if_tty_only(self, command: str) -> None:
        parts = command.split()
        if not parts:
            return
        program = parts[0].lower().replace("\\", "/").rsplit("/", 1)[-1]
        program = program.removesuffix(".exe").removesuffix(".cmd")
        if program == "claude" and not {"-p", "--print"} & set(parts[1:]):
            self._emit(STREAM_SYSTEM,
                       "[This is a line-mode terminal, so interactive Claude "
                       "Code can't run here. Add a \"Claude Code "
                       "(interactive)\" terminal (+ New Agent), or tick \"Full "
                       "terminal\" when adding one. For a one-shot in this "
                       'card, use:  claude -p "your prompt"]\n')
        elif program in TUI_PROGRAMS:
            self._emit(STREAM_SYSTEM,
                       f"[{program} is a full-screen terminal app, so it won't "
                       "render in this line-mode console. Add it in a \"Full "
                       "terminal (interactive)\" card instead.]\n")

    def is_running(self) -> bool:
        return self.worker.is_running()

    def is_busy(self) -> bool:
        """True while the agent is actively producing output — the accurate
        'working' signal, as opposed to is_running() which stays True for an
        interactive process idling at its prompt."""
        return self._busy

    def last_work_at(self) -> float:
        """Wall time this agent last produced output that counted as work
        (keystroke echo excluded), or 0.0 if it never has."""
        return self._last_work_ts

    def session_started_at(self) -> float:
        """Wall time the current child process was started, or 0.0."""
        return self._session_started

    def last_key_at(self) -> float:
        """Wall time the user last sent a key to the child (a focus report
        aside), 0.0 if never."""
        return self._last_key_ts

    def last_submit_at(self) -> float:
        """Wall time a line was last submitted to this agent's child (typed,
        a task or a nudge), or 0.0 if none was this run."""
        return self._last_submit_ts

    def typed_tasks(self) -> int:
        """How many tasks and nudges AI Hive has typed into the child's
        input box (_write_task_to_pty). Only a change in it means anything."""
        return self._typed_tasks

    def _has_stop_hook(self) -> bool:
        """Claude reports each turn's end through its Stop hook, which is
        exact. Everything else has only the output going quiet to go on."""
        return self.spec.provider == "claude"

    def _announce_reply(self) -> None:
        """Emit reply_finished for the open turn, once, unless the agent is
        asking the user something (the question chime covers that) or the plan
        limit parked it (there is no reply to look at)."""
        # a plain shell / custom command has no "reply" to announce
        if self.spec.provider not in providers.AI_PROVIDER_KEYS:
            return
        if (not self._turn_open or self._turn_announced or self._waiting
                or self._limit_blocked
                or self.status is not AgentStatus.RUNNING):
            return
        self._turn_announced = True
        self.reply_finished.emit()

    def note_turn_ended(self) -> None:
        """Claude's Stop hook said the turn ended on a statement, not a
        question (workspace_manager.sync_prompt_events). Deliberately NOT gated
        on is_busy(): the hook fires the moment the reply ends, which is inside
        the 2 s idle window, while _busy is still True."""
        self._announce_reply()

    def _on_reply_quiet(self) -> None:
        # a background command still running means the agent kicked off work
        # and is waiting on it, which is not a finished reply. Neither is an
        # open Codex approval: its title blink is not work (_on_pty_output),
        # so the quiet would otherwise close the turn while Codex waits.
        if not self._busy and not self._bg_shell and not self._title_waiting:
            self._close_awaited_turn()      # the turn ended (TURN_QUIET_S)
            self._announce_reply()

    def is_bg_shell_busy(self) -> bool:
        """True when the agent itself is quiet (not is_busy()) but a
        background command it started is still running -- see
        poll_bg_shell()."""
        return self._bg_shell

    def is_job_degraded(self) -> bool:
        """True while the running child sits outside its Job Object (see
        _on_job_assign_failed). The card's warning mark follows it."""
        return self._job_degraded

    def _set_job_degraded(self, degraded: bool) -> None:
        if degraded != self._job_degraded:
            self._job_degraded = degraded
            self.job_degraded_changed.emit(degraded)

    def _reset_job_degraded(self, state: WorkerState) -> None:
        """A new child gets a new job, and its own assign decides afresh."""
        if state is WorkerState.STARTING:
            self._set_job_degraded(False)

    def is_waiting(self) -> bool:
        """True when the agent needs the user: it has settled on a numbered
        prompt, an interactive AskUserQuestion/ExitPlanMode prompt is open,
        it ended a turn on a free-text question, or Codex's title says
        "Action Required". The OR of four sources, see _emit_waiting."""
        return self._waiting

    def only_asks_in_words(self) -> bool:
        """is_waiting() for no other reason than that its last reply ended on
        a question: no menu, no permission prompt, no approval is open."""
        return self._turn_waiting and not (
            self._scrape_waiting or self._tool_waiting or self._title_waiting)

    def _emit_waiting(self) -> None:
        """Recompute the effective waiting state from its four sources and emit
        only on a genuine change. No single source is complete: the screen
        scrape loses a menu to any later output and never sees plain
        questions; the hook edges miss classic permission menus; Codex has
        neither hooks nor a screen the scrape can read, only its title.
        Together they cover every 'needs the user' case."""
        eff = (self._scrape_waiting or self._tool_waiting
               or self._turn_waiting or self._title_waiting)
        if eff != self._waiting:
            self._waiting = eff
            self.waiting_changed.emit(eff)

    def _scan_codex_title(self, data: str) -> None:
        """Follow the "Action Required" marker in the titles Codex sets (see
        _CODEX_ATTENTION_RE). The newest title in `data` decides. Sticky
        against other output, like _tool_waiting: the approval menu redraws
        while the user moves through it, and only a title without the marker
        (Codex went back to work, or the user cancelled) clears it. `data`
        holds whole escapes only: _on_pty_output keeps a partial one back
        for the next read (_esc_carry)."""
        titles = _OSC_TITLE_RE.findall(data)
        if titles:
            waiting = bool(_CODEX_ATTENTION_RE.match(titles[-1]))
            if waiting != self._title_waiting:
                self._title_waiting = waiting
                self._emit_waiting()

    def set_tool_waiting(self, waiting: bool) -> None:
        """Authoritative Claude-hook edge: a PreToolUse for AskUserQuestion/
        ExitPlanMode opened an interactive prompt (True), or a PostToolUse/Stop
        for the same closed it (False). STICKY against output — the tool draws
        its own UI, so an output burst must NOT clear it (that is exactly why the
        screen scrape alone missed these); only the matching hook clears it."""
        if waiting != self._tool_waiting:
            self._tool_waiting = waiting
            self._emit_waiting()

    def set_turn_waiting(self, waiting: bool) -> None:
        """Authoritative Claude-hook edge: the agent ended a turn on a free-text
        question (Stop hook, last message ends with '?'). Unlike a tool prompt
        this clears on the next output burst (the user engaged / the agent
        resumed), as well as on a following non-question turn end."""
        if waiting != self._turn_waiting:
            self._turn_waiting = waiting
            self._emit_waiting()

    def _reset_waiting(self) -> None:
        """Clear every waiting source (start/restart/exit) and emit if needed."""
        self.waiting_gen += 1
        self._scrape_waiting = False
        self._tool_waiting = False
        self._turn_waiting = False
        self._title_waiting = False
        self._emit_waiting()

    def _reset_bg_shell(self) -> None:
        """Clear the background-shell latch and its learned baseline
        (start/restart/exit) and emit if it was set. A fresh launch's job
        starts from a clean slate, and a dead agent isn't waiting on
        anything."""
        self._bg_baseline = None
        self._bg_baseline_pids = None
        self._bg_submitted = False
        self._bg_extra_since = None
        self._bg_seen_ts = 0.0
        self._sleep_held = ""
        self._launch_files = {}
        if self._bg_shell:
            self._bg_shell = False
            self.bg_shell_changed.emit(False)

    def _shell_job(self, ids, settling=False) -> _ShellJob:
        return _ShellJob(tuple(ids), self.worker.pid(),
                         self.spec.provider == "claude", self._bg_submitted,
                         settling, self.waiting_gen)

    def bg_shell_sample(self) -> _ShellJob | None:
        """Take one membership snapshot after warmup. A failed job query
        never counts as an empty job or lowers the learned resting level."""
        if self.status not in (AgentStatus.RUNNING, AgentStatus.STARTING):
            return None
        elapsed = time.time() - self._session_started
        if elapsed < BG_SHELL_WARMUP_S:
            return None
        ids = self.worker.job_process_ids()
        if not ids:
            return None
        settling = (elapsed < BG_SHELL_WARMUP_S + BG_SHELL_SETTLE_S
                    or self._bg_baseline_pids is None)
        return self._shell_job(ids, settling)

    def owns_bg_shell_sample(self, job: _ShellJob) -> bool:
        """Whether a sample classified off the GUI thread still speaks for
        this launch: not after a restart or exit, nor across the first
        submit, which changes what may be learned as resting. Members that
        came or went meanwhile don't matter. A build starts and ends
        processes all the time, so asking for the same pids would drop every
        sample and the gear would never light."""
        return (self.status in (AgentStatus.RUNNING, AgentStatus.STARTING)
                and job == self._shell_job(job.ids, job.settling))

    def poll_bg_shell(self) -> None:
        """Synchronous equivalent of the manager's two-stage timer poll."""
        job = self.bg_shell_sample()
        if job is not None:
            self.apply_bg_shell_sample(job, *job.classify())

    def apply_bg_shell_sample(self, job: _ShellJob, tooling, adopted) -> None:
        """A sustained count above the resting level while the agent is
        quiet lights the gear. Apply on the GUI thread only."""
        ids = job.ids
        count = len(ids) - len(tooling)
        self._note_conversation()
        if job.settling:
            # still settling, or a launch whose polls all missed the window
            # (a stalled GUI, a suspend): with no resting set the kill menu
            # lists nothing and the sleep reads what rests here as a command.
            # Track the latest count outright (up or down)
            # rather than only ratcheting down, so a steady-state process
            # that spawns a little late (see BG_SHELL_SETTLE_S) is learned as
            # baseline instead of being locked in as "extra" forever. Same
            # replace-outright treatment for the PID identities behind it.
            # A command the agent already runs is never learned
            # (_ShellJob.classify).
            self._bg_baseline = len(adopted - tooling)
            self._bg_baseline_pids = adopted
            self._bg_extra_since = None
            if self._bg_shell:
                self._bg_shell = False
                self.bg_shell_changed.emit(False)
            return
        # learn the resting size down over time: only a count ABOVE the
        # quietest one ever seen for this launch counts as "extra" -- this is
        # what keeps a ConPTY wrapper process (conhost/OpenConsole) or any
        # other fixed overhead from being mistaken for background work. This
        # can ONLY move the floor down, never up, so it can never absorb a
        # genuine background job (which raises the count) as "the new
        # normal" -- the risk is entirely in the other direction (see
        # BG_SHELL_WARMUP_S/BG_SHELL_SETTLE_S), which is why those exist.
        if self._bg_baseline is None or count < self._bg_baseline:
            self._bg_baseline = count
        # the PID identities mirror that same one-way rule: intersect only
        # (drop a baseline pid that has since exited), never grow past
        # settling -- so a process that shows up AFTER settling is always
        # "extra" for kill_bg_shell_extras, never silently adopted as normal.
        if self._bg_baseline_pids is not None:
            self._bg_baseline_pids &= set(ids)
        extra = count > self._bg_baseline
        now = time.time()
        # the clock survives a busy tick, so the gear relights on the first
        # poll after the output ends, not a whole debounce later. Everything
        # that reads the gear would otherwise miss a live command for 6 to 8 s
        # after each burst (the update dialog's list, _on_reply_quiet).
        if not extra:
            self._bg_extra_since = None
        elif self._bg_extra_since is None:
            self._bg_extra_since = now
        lasted = (self._bg_extra_since is not None
                  and now - self._bg_extra_since >= BG_SHELL_DEBOUNCE_S)
        if lasted:
            self._bg_seen_ts = now
        if self.is_busy() or not extra:
            if self._bg_shell:
                self._bg_shell = False
                self.bg_shell_changed.emit(False)
            return
        if lasted and not self._bg_shell:
            self._bg_shell = True
            self.bg_shell_changed.emit(True)
            # forensic trail: if the baseline is ever wrong (a live report
            # already happened once), this is what lets it be diagnosed from
            # session.log instead of reconstructed by elimination
            if self.audit is not None:
                try:
                    self.audit(f"BG-SHELL agent={self.spec.name} "
                               f"count={count} baseline={self._bg_baseline}")
                except Exception:
                    pass

    @staticmethod
    def _job_tooling_pids(ids) -> set[int]:
        """The members of `ids` that are machinery (Codex's app-server
        daemon, its MCP servers, console hosts, AI Hive's own log_activity
        bridge), never a command the agent started. See
        process_worker.is_job_tooling."""
        return {p for p in ids if is_job_tooling(p)}

    def _bg_shell_keep_pids(self, ids=None) -> set[int]:
        """Pids that must never be treated as 'extra': the agent's own root
        process, everything seen while the baseline was learned, and the
        tooling in the job now (a kill there would take down Codex's daemon
        or the log_activity bridge). Shared by every
        read/kill path below so they can never disagree about what's safe
        to touch. `ids` is the job's current members when the caller has
        them already."""
        keep = set(self._bg_baseline_pids or ())
        root = self.worker.pid()
        if root:
            keep.add(root)
        if ids is None:
            ids = self.worker.job_process_ids()
        # A kill or sleep decision always checks the live job afresh.
        return keep | self._shell_job(ids).overhead()

    def bg_shell_extra_pids(self) -> list[int]:
        """The actual extra processes behind the gear badge right now -- a
        fresh query, not the last poll's snapshot -- so a kill menu can list
        exactly what's there and let the user choose, instead of an
        all-or-nothing kill. Empty before a baseline exists to compare
        against (i.e. before poll_bg_shell has ever settled)."""
        if self._bg_baseline_pids is None:
            return []
        return self._extras_in(self.worker.job_process_ids())

    def _extras_in(self, ids) -> list[int]:
        """The members of `ids` that are not safe overhead: what the gear's
        kill menu lists and what the sleep won't stop."""
        keep = self._bg_shell_keep_pids(ids)
        return [p for p in ids if p not in keep]

    def kill_bg_shell_pid(self, pid: int) -> bool:
        """Kill exactly one process bg_shell_extra_pids() listed -- the
        per-item action in the kill menu, for when killing everything at
        once risks taking down a command the agent is actually waiting on.
        Refuses anything not CURRENTLY a genuine extra (re-checked here, not
        trusted from a menu built a moment ago), so it can never be used to
        kill the agent's own process or something from its baseline."""
        if pid not in self.bg_shell_extra_pids():
            return False
        self.worker.kill_pid(pid)
        if self.audit is not None:
            try:
                self.audit(f"BG-SHELL-KILL agent={self.spec.name} "
                           f"pids=[{pid}]")
            except Exception:
                pass
        if not self.bg_shell_extra_pids():
            self._bg_extra_since = None
            if self._bg_shell:
                self._bg_shell = False
                self.bg_shell_changed.emit(False)
        return True

    def kill_bg_shell_extras(self) -> list[int]:
        """Hard-kill every extra at once (the menu's "kill all" action) --
        see kill_bg_shell_pid for the per-item equivalent and what "extra"
        excludes. A no-op (returns []) unless the badge is actually lit, so
        a stray click on a just-cleared marker can't kill anything."""
        if not self._bg_shell:
            return []
        killed = self.worker.kill_extra_processes(self._bg_shell_keep_pids())
        if killed and self.audit is not None:
            try:
                self.audit(f"BG-SHELL-KILL agent={self.spec.name} "
                           f"pids={killed}")
            except Exception:
                pass
        self._bg_extra_since = None
        if self._bg_shell:
            self._bg_shell = False
            self.bg_shell_changed.emit(False)
        return killed

    def _mark_busy(self, drew: bool = True) -> None:
        """Output arrived. `drew` is False when it put no text on the
        screen."""
        # only a live agent can be working; guard on status (not worker state)
        # so this is unit-testable without a real child process
        if self.status not in (AgentStatus.RUNNING, AgentStatus.STARTING):
            return
        now = time.time()
        self._last_output_ts = now
        # read once, before this burst stamps _last_work_ts, which would keep
        # any turn ever opened pending; the TURN_QUIET_S bound covers a
        # Claude whose Stop hook never comes
        pending = self.turn_pending()
        # A redraw answering a resize (RESIZE_REDRAW_S) is not work, and it
        # answers no question either, so it lights nothing and keeps the
        # waiting flags. It still arms the settle: `_on_idle_timeout`
        # re-scrapes the redrawn screen for a menu, a limit banner and prompt
        # readiness, the very things `request_repaint` asks a redraw for. Only
        # when it would START the pulse (once busy, output keeps it alive),
        # and never while a submitted turn is open (TURN_QUIET_S), whose
        # output inside the window would otherwise be lost. A reflow's
        # reprint is such a redraw for as long as it takes.
        if (not self._busy and not pending
                and (self._reflow_step
                     or now - self._last_resize_ts < RESIZE_REDRAW_S)):
            self._idle_timer.start()
            return
        # producing output => not waiting on a scrape menu, and any free-text
        # turn-question is resolved (the user engaged / the agent resumed). A
        # tool prompt (AskUserQuestion) renders its OWN output, so _tool_waiting
        # is deliberately NOT cleared here — only its PostToolUse/Stop hook does.
        # A focus change is no answer to a menu either. Claude replies to a
        # focus-out with 12 bytes that draw nothing (2.1.357 and 2.1.358), and
        # inside the echo window no settle is armed to find the menu again, so
        # clicking away from a card used to put out its "?" for good. Output
        # that does draw text is the agent moving on, however close to a focus
        # change it lands.
        focus_only = (not drew
                      and now - self._last_input_ts < INPUT_ECHO_S
                      and now - self._last_key_ts >= INPUT_ECHO_S)
        # The same goes for a question asked in plain text: switching to
        # another window right after it appeared must not silence its chime.
        if not focus_only:
            self._scrape_waiting = False
            self._turn_waiting = False
        self._emit_waiting()
        # Local echo of the user's own typing comes straight back through the
        # pty as output, but it is NOT the agent working. If this burst lands
        # within the echo window of the last keystroke the user sent, don't
        # light the "working" pulse for it (and don't re-arm the idle timer, so
        # a pulse left over from real work still drops on schedule instead of
        # being held alive by the typing). Genuine work outlasts the window.
        if now - self._last_input_ts >= INPUT_ECHO_S:
            # output around a command is the agent acting on it, with no
            # submit to open a turn
            if pending or now - self._bg_seen_ts < SLEEP_AFTER_COMMAND_S:
                self._last_reply_ts = now
            self._last_work_ts = now
            if not self._busy:
                self._busy = True
                self.activity_changed.emit(True)
            self._idle_timer.start()  # (re)arm; fires once output falls quiet
            self._reply_timer.stop()  # still replying, so not finished yet

    def _on_idle_timeout(self) -> None:
        if self._busy:
            self._busy = False
            if self._only_cleared:
                # the /clear is drawn. It fires no Stop hook, so the turn its
                # submit opened ends here
                self._only_cleared = False
                self._close_awaited_turn()
            # A settle is only 2 s of quiet, which is not the same thing as a
            # reply ending: a --resume launch reprints the WHOLE past
            # conversation as real terminal output, pausing on the way, and
            # every card is resized into its real width right afterwards,
            # which makes the child redraw its entire frame. Stamping those
            # "now" is exactly the live-reported bug -- reopen the app and the
            # last reply in every terminal reads the moment it was opened. So
            # a stamp needs a turn somebody actually asked for (_note_submit),
            # and the rest are left to the transcript, which knows when they
            # really happened.
            if self._turn_open:
                self.note_reply_settled()
                if not self._has_stop_hook():
                    self._reply_timer.start()
            self.activity_changed.emit(False)
        # the screen has settled (2 s quiet) — is it a prompt awaiting the user?
        self._scrape_waiting = self._screen_waiting()
        self._emit_waiting()
        # ...and is this the plan-limit banner? Latch it NOW, while the frame is
        # current; by reset time the rolling tail no longer holds it.
        self._scrape_limit(settled=True)
        # ...and did we MISS the prompt going live? _on_pty_output decides
        # readiness once per burst against a 600-char tail, so a footer followed
        # by more than that in the same burst is never seen — and if the child
        # then falls quiet (a resumed conversation parked at its prompt) nothing
        # ever looks again. The agent stays "not ready" forever: `nudge` refuses
        # it, so a plan-limit resume is declined every minute. Observed live
        # 2026-08-07: nine consecutive "WAIT (TUI not ready)" ticks on an agent whose child
        # had been up for ten minutes, ending only when the user happened to
        # click that workspace.
        #
        # Re-checking here can only ever flip readiness LATE (this fires 2 s
        # after output settles, never before the burst path has had its go), so
        # it cannot perturb launch or first-task-submit timing — the one thing
        # the SessionStart invariant is about. It reads the 4000-char screen
        # tail rather than the 600-char one for the same reason as above.
        if not self._prompt_ready and self.spec.provider == "claude":
            if self._has_ready_hint(self._screen_tail):
                self._became_prompt_ready()
            else:
                # the boot dialog can be missed the same way, and the child
                # then sits quiet in it until the user answers
                self._watch_boot_dialog(self._screen_tail)

    def _tail_lines(self, n: int, skip_blank: bool = False) -> str:
        """The last `n` lines of the escape-stripped screen tail, joined.

        `skip_blank` COUNTS ONLY LINES WITH CONTENT, and the difference is not
        cosmetic. Claude's TUI pads its frame with blank rows, so a raw
        `[-40:]` slice can span as little as 432 characters and 5 non-blank
        lines — measured on real screen snapshots, against a median ~900
        characters per frame repaint. That is less than half a frame, which is
        how a plan-limit banner went unseen by BOTH the per-burst scrape and
        the settle scrape 2 s later, and stranded an agent overnight
        (2026-08-07, CVsummer2026).

        Callers that hunt for something NOT anchored to the bottom of the frame
        (the limit banner, which renders above the menu, the input box and the
        footer) pass skip_blank=True. The two callers that do NOT are
        deliberate, and must stay that way:

          * `_screen_waiting` wants the drawn menu just above the input box,
            and its 18-line bound plus the caret requirement is the tuning that
            keeps the "?" chime off an agent's own numbered prose.
          * `recheck_limit` wants the menu that is TORN DOWN on a resume. The
            raw tail still holds that menu's earlier renders, so reaching
            further back would find it forever and report "still blocked" on an
            agent that is already going again.
        """
        lines = self._screen_tail.splitlines()
        if skip_blank:
            lines = [ln for ln in lines if ln.strip()]
        return "\n".join(lines[-n:])

    def _screen_waiting(self) -> bool:
        # ground-truth on the drawn box; suppress for a mode that shows no
        # prompts. bypassPermissions skips ALL prompts; other modes (incl.
        # acceptEdits) still surface questions, so only bypass is suppressed.
        # Codex reports its prompts through its title instead
        # (_scan_codex_title).
        if getattr(self.spec, "permission_mode", "") == "bypassPermissions":
            return False
        return self._menu_in_tail()

    def tool_menu_open(self) -> bool:
        """Whether the last thing Claude drew is a question's or a plan's
        menu, down to its footer. The manager takes this as proof that a
        tool prompt's hook is real (WorkspaceManager._confirm_tool_prompts),
        so it is stricter than `_screen_waiting`: the tail is a log of what
        was drawn, and an answered menu with a short reply under it is still
        in there. Any permission mode counts: bypassPermissions skips
        permission prompts, but a question still opens its menu."""
        # a focus-out's answer leaves a lone control byte behind the footer
        drawn = "".join(c for c in self._screen_tail[-400:]
                        if c.isprintable() or c.isspace())
        return (bool(_TOOL_MENU_FOOTER_RE.search(_despace(drawn)))
                and self._menu_in_tail(_TOOL_MENU_LINES))

    def _menu_in_tail(self, lines: int = 18) -> bool:
        if self.spec.provider != "claude":
            return False
        # raw lines on purpose — see _tail_lines
        region = self._tail_lines(lines)
        if not region:
            return False
        # a live menu = 2+ numbered options AND a selection caret on one of
        # them. Requiring the caret is what keeps the agent's own numbered
        # prose (which has no caret) from lighting the "?" and ringing the bell.
        n_opts = len(_NUM_OPTION_RE.findall(region))
        has_caret = bool(_OPTION_CARET_RE.search(region))
        return has_caret and n_opts >= 2

    def is_limit_blocked(self) -> bool:
        """True when this agent was cut off by the plan limit and hasn't been
        resumed yet. LATCHED when the banner was drawn (see _scrape_limit), not
        re-derived on demand — by reset time the banner is long gone from the
        rolling screen tail. Says WHICH agents to resume, which the
        account-wide usage reading cannot know."""
        return self._limit_blocked

    def limit_resets_at(self) -> float | None:
        """Epoch seconds the banner said this agent's limit resets, or None if
        it didn't say. The network-free half of the auto-continue trigger."""
        return self._limit_resets_at

    def _scrape_limit(self, settled: bool = False) -> None:
        """Latch the plan-limit banner off the screen tail.

        Called on EVERY output burst, not only on the idle-timer settle. The
        settle gate is right for `_screen_waiting` (a half-drawn menu is
        ambiguous), but it is wrong here and cost a second live miss: the
        banner lands immediately after the user submits a prompt, which is
        exactly when `_mark_busy` treats output as keystroke echo and SKIPS
        arming the idle timer — and once the agent parks silently there is no
        further output to arm it, so the settle never comes and the cut-off is
        never seen. "You've hit your … limit" is unambiguous the moment it
        appears, so it needs no settle.

        Sticky once set: the agent is parked and its own redraws must not clear
        it, which is what a rolling-buffer re-scrape got wrong. It is cleared
        explicitly instead — on start/restart, and by `clear_limit_block` once
        the agent has genuinely resumed.
        """
        if self.spec.provider not in LIMIT_PROVIDERS or self._limit_blocked:
            return
        # Only a LIVE cut-off counts. On `--resume` Claude redraws the whole
        # prior conversation, so a banner from a previous session scrolls past
        # as history — latching that would schedule a phantom Continue for the
        # next time that clock came round. The input-box footer marks the end
        # of the replay, and a real cut-off can only happen after it, so
        # gating on prompt-readiness separates the two exactly. (This is
        # checked before _on_pty_output sets the flag, so the burst that ends
        # the replay is itself excluded.)
        if not self._prompt_ready:
            self._note_limit_skip("prompt not ready (launch or resume replay)")
            return
        # Deliberately a WIDER region than _screen_waiting's last 18 lines.
        # That bound is right for a selection menu, which is anchored just
        # above the input box; the banner is NOT bottom-anchored — the options
        # menu, the input box and the footer all render below it, so 18 lines
        # can push it out of view on a full frame. Both patterns are specific
        # enough to search a wider window safely.
        #
        # skip_blank is what makes "40 lines" mean 40 lines of CONTENT. Counting
        # the TUI's blank padding rows instead shrank this window to a handful
        # of characters on a real frame and lost a genuine cut-off — see
        # _tail_lines.
        region = self._tail_lines(40, skip_blank=True)
        menu, banner, window, resets_at, exact = \
            self._read_limit_screen(region, settled)
        from_replay = False
        if (banner and self.spec.provider == "openai"
                and self._last_submit_ts < self._session_started):
            # Codex reaches the model only in a turn someone submitted, so a
            # message before any submit in this process is history that
            # `codex resume` redrew: often the very cut-off an account switch
            # just moved this agent off. Remembered, so its later repaints
            # stay history too.
            self._limit_last_banner = banner
            self._note_limit_skip("a Codex usage message redrawn from the "
                                  "conversation, before anything was "
                                  "submitted", banner)
            return
        fresh = banner and self._codex_fresh_limit()
        if fresh:
            # a message that arrived after the last submit is a cut-off of
            # that turn, whatever its words: past the echo guard below
            menu = True
        elif banner and self.spec.provider == "openai":
            # Codex answers a turn with a new error cell, which counts as an
            # arrival; one in view without that is a redraw of an old one
            self._limit_last_banner = banner
            self._note_limit_skip("a Codex usage message that did not "
                                  "arrive after the last submit", banner)
            return
        if banner and self.spec.provider == "gemini" and self._in_launch_replay():
            ok, resets_at = self._replay_cut_off(banner)
            if not ok:
                return
            from_replay = True
        if not menu:
            # A BANNER ON ITS OWN IS NOT PROOF OF A LIVE CUT-OFF. It is ordinary
            # output that stays in view — and is re-emitted by every frame
            # repaint — long after the agent has been resumed off it, so the
            # moment `recheck_limit` clears the latch the very next burst
            # re-latched on the SAME historical line. Worse, `parse_reset_clock`
            # then dated it a full day out (its clock had just passed), which
            # muted the agent's "?" chime for a day and later typed a stray
            # Continue into an agent that was working fine. Observed twice on
            # 2026-08-04: re-BLOCKED 13 s after RESUMED, and again five hours
            # later, both with `resets` exactly 24 h ahead of the latch.
            #
            # The menu is the discriminator, exactly as in `recheck_limit`: it
            # is torn down on the resume, and on a genuine cut-off it renders
            # directly BELOW the banner, so it is in view whenever the banner
            # is. A new cut-off also states a different clock — successive
            # 5-hour windows never end at the same wall time — so an identical
            # line with no menu can only be the echo of one we already handled.
            # Compared by `same_banner`, not `==`: the same row comes back
            # spaced on one repaint and cursor-positioned (despaced) on the
            # next, and a plain compare read those as two different cut-offs.
            if not banner:
                return
            if same_banner(banner, self._limit_last_banner):
                self._note_limit_skip("no menu, and the same banner line "
                                      "already produced a latch", banner)
                return
            if self._echoes_last_clock(banner_clock_text(region) or banner):
                self._note_limit_skip("no menu, and the banner names the "
                                      "reset clock of the cut-off already "
                                      "latched", banner)
                return
        self._limit_blocked = True
        self._limit_at = time.time()
        self._limit_cut_off_at = self._limit_at   # seen as it happened
        self._codex_latched_draw = self._codex_limit_seq
        self._remember_limit_echo(banner, banner_clock_text(region) or banner,
                                  resets_at)
        self._limit_banner = banner
        self._limit_window = window
        # The reset clock lives in the banner, not the menu, so it may be
        # absent (the banner can have scrolled while the menu is still up).
        # None simply means "no network-free due time" — the watchdog then
        # leaves this one to the plan-usage edge rather than guessing.
        self._limit_resets_at = resets_at
        self._limit_reset_exact = bool(exact and resets_at)
        # A cut-off read off a launch REPLAY is a startup recovery in every
        # sense but the source, so it answers to the toggle that owns those.
        self._limit_from_startup = from_replay
        self.limit_blocked_changed.emit(True)

    def _note_codex_limit_arrival(self, stripped: str) -> None:
        """Count a Codex limit message arriving in this read, including one
        whose words a read boundary split (the end of the last read is
        carried over, and only a match reaching into this read counts)."""
        carry = self._codex_scan_carry
        text = carry + _despace(stripped)
        if any(m.end() > len(carry) for m in CODEX_LIMIT_RE.finditer(text)):
            self._codex_limit_drawn = time.time()
            self._codex_limit_seq += 1
        self._codex_scan_carry = text[-40:]

    def _codex_fresh_limit(self) -> bool:
        """A Codex limit message arrived after the last line submitted and
        after the one the current latch is on: Codex answered that submit
        with a cut-off."""
        drawn = self._codex_limit_drawn
        return bool(drawn and drawn >= self._last_submit_ts > 0.0
                    and self._codex_limit_seq > self._codex_latched_draw)

    def _remember_limit_echo(self, banner: str, clock_text: str,
                             resets_at: float | None) -> None:
        """Arm the echo guard with the cut-off just latched: its banner line,
        and the reset clock it stated with the epoch that clock resolved to."""
        self._limit_last_banner = banner
        self._limit_last_clock = banner_clock_key(clock_text)
        self._limit_last_reset = resets_at or 0.0

    def _forget_limit_echo(self) -> None:
        """Disarm the echo guard. Only for a screen that starts over
        (start/restart); `clear_limit_block` must NOT call this."""
        self._limit_last_banner = ""
        self._limit_last_clock = ""
        self._limit_last_reset = 0.0
        self._limit_last_skip = None   # ...so a skip is reported again too

    def _echoes_last_clock(self, clock_text: str) -> bool:
        """Whether a banner naming this clock is the last latched cut-off drawn
        another way (see `limit_banner.banner_clock_key`).

        Bounded in time because a wall clock does come round again. The echo
        shows up around the reset itself, when the CLI continues on its own.
        A genuine new cut-off naming the same clock resets a day after the old
        one, so it latches at least 19 h after that reset (a session window is
        at most 5 h long). LIMIT_ECHO_WINDOW_S sits between the two, and the
        transcript sweep still catches anything this lets pass.

        The clock is also compared by the EPOCH it names, not only by its
        text, because the latched banner may have stated no clock this can
        read. On 2026-10-11 Agent 15 latched on "Usagelimit reached \xb7
        wrapping up \xb7 limit reses 9:50pm" (a torn repaint), so its clock key
        was empty and the reset came from the account reading instead. Claude
        Code's "while you were away" recap redrew the screen 12 minutes after
        the resume, the old "continuing automatically at 9:50pm" row came back
        into view, and with no clock to compare it latched again, dated a day
        out. So a banner whose clock, read from just before the latched
        reset, lands on that reset is the same cut-off too."""
        clock = banner_clock_key(clock_text)
        if (not clock or not self._limit_last_reset
                or abs(time.time() - self._limit_last_reset)
                > LIMIT_ECHO_WINDOW_S):
            return False
        if clock == self._limit_last_clock:
            return True
        at = parse_reset_clock(clock_text,
                               now=self._limit_last_reset - LIMIT_ECHO_SLACK_S)
        return (at is not None
                and abs(at - self._limit_last_reset) <= LIMIT_ECHO_SLACK_S)

    def _in_launch_replay(self) -> bool:
        """Whether output arriving now can still be a previous session being
        redrawn rather than anything happening live.

        Deliberately generous. A quota message that is genuinely live inside
        this window is handled correctly anyway — `_replay_cut_off` only makes
        the reset EARLIER, and an early probe that turns out to be premature
        draws a fresh refusal whose countdown is exact. Being late is the
        expensive mistake here; being early costs one message.
        """
        return (self._session_started > 0.0
                and time.time() - self._session_started <= LIMIT_REPLAY_S)

    def _replay_cut_off(self, banner: str) -> tuple:
        """`(latch_it, resets_at)` for a quota message drawn during the replay.

        This is Gemini's startup recovery, and it exists because the two
        mechanisms that rescue a Claude agent both refuse to work here: the live
        latch is gone (it is never persisted) and there is no conversation on
        disk to reconstruct it from. What agy DOES have is the message itself,
        still on screen, because `--continue` redraws the conversation it ended
        on. Verified live (2026-08-09, Agent 10): the cut-off latched 5 s after
        launch, entirely off the replay.

        TWO corrections make that usable.

        (1) THE COUNTDOWN IS STALE, and by an unknowable amount. "Resets in
        1h39m56s" is frozen at the moment it was printed, so resolving it
        against the clock at launch dates the reset late by EXACTLY THE AGE OF
        THE MESSAGE. Measured end to end on 2026-08-09: agy printed it at ~17:25
        (reopening ~19:05), the app was restarted at 20:15:02 and dated the
        reset 21:54, and the nudge went out at 21:57:58 — 2h50m of an idle agent
        for a quota that had been back for nearly three hours. There is nothing
        on screen to date it with, so the countdown is DISCARDED and the agent
        is probed straight away. That is safe precisely because a refusal is
        self-correcting: a quota that is still spent answers with a WHOLE NEW
        message, and `recheck_limit` adopts its countdown, which is exact
        because it was printed just now. So the cost of guessing early is one
        message; the cost of guessing late is hours of an idle agent.

        (2) IT MUST BE THE LAST THING THAT HAPPENED. A message with real work
        after it belongs to a cut-off the conversation already recovered from,
        and continuing that would interrupt finished work — the same rule
        `transcripts.ended_on_limit` applies to a Claude transcript, read off
        the screen instead. The agent's own prompt and footer sit below it, so
        the window is a handful of lines rather than one.
        """
        tail = self._tail_lines(LIMIT_REPLAY_TAIL_LINES, skip_blank=True)
        if not gemini_banner_line(tail):
            # Judged history — so ARM THE ECHO GUARD with it, or the judgement
            # only holds until the launch window lapses: the message stays in
            # the rolling tail long after, and the next repaint would read it as
            # live and latch it with its stale countdown. This is where the old
            # `_seed_limit_history` belonged all along — applied to a message we
            # have positively decided about, rather than to whatever happened to
            # be on screen at the readiness edge.
            self._limit_last_banner = banner
            self._note_limit_skip("a replayed quota message with work after "
                                  "it (the conversation carried on)", banner)
            return False, None
        return True, time.time()

    def _read_limit_screen(self, region: str, settled: bool = True) -> tuple:
        """`(menu, banner, window, resets_at, exact)` for whichever CLI this
        agent is. `exact` says the reset can be trusted as stated (see
        `_limit_reset_exact`).

        The two providers cut an agent off in different shapes and only the
        latch itself is common, so the reading is the one place they diverge —
        see the Gemini section of `limit_banner` for what each difference costs.
        Two of them show up right here:

          * agy renders NO menu, so `menu` is always False and a Gemini cut-off
            always goes through the identity guard below. That is the intended
            outcome, not a degradation: the guard is what the weak scrollback
            signal needs, and agy's message carries a far sharper identity than
            Claude's (a per-message Error ID rather than a wall clock).
          * its countdown is RELATIVE, so it must be resolved to an epoch here,
            once, at the moment the message is read. It is parsed from the
            joined banner rather than the whole region for the same reason the
            identity is: the countdown sits on a continuation row, and reading
            the region would let an older message's countdown win.

        There is no `weekly` ambiguity on the Gemini side either — a duration is
        equally correct for a window days out — so its window is simply
        "quota", which `_check_limit_resets` treats as ordinary and due on its
        own clock.
        """
        if self.spec.provider == "gemini":
            banner = gemini_banner_line(region)
            return False, banner, ("quota" if banner else ""), \
                gemini_reset_at(banner), True
        if self.spec.provider == "openai":
            # Codex: no menu either, and the message names no window. Its
            # clock is dated whenever the reset is on another day, so it is
            # exact; "try again in ..." is resolved now, like agy's.
            banner = codex_banner_line(region)
            if banner and not settled and not codex_banner_complete(banner):
                # the rest of the message (its clock's AM/PM) is still on
                # its way: the next read, or the settle, finishes it
                banner = ""
            return False, banner, ("usage" if banner else ""), \
                (codex_reset_at(banner, time.time()) if banner else None), \
                True
        menu = bool(LIMIT_MENU_RE.search(region))
        banner = banner_line(region)
        if not banner:
            return menu, "", "", None, False
        if banner_due_now(region):
            # "press enter to continue" / "continuing shortly": the window has
            # already reopened, so there is no clock to wait for
            return menu, banner, banner_window(banner), time.time(), True
        # The clock comes from the BANNER (plus its wrapped continuation row),
        # never from the whole region: an unrelated "resets ..." anywhere in
        # 40 lines of prose once dated a cut-off four days out.
        return (menu, banner, banner_window(banner),
                parse_reset_clock(banner_clock_text(region)),
                reset_is_dated(region))

    def _note_limit_skip(self, reason: str, banner: str = "") -> None:
        """Record that a plan-limit banner was ON SCREEN and nothing latched.

        Everything AFTER a latch is audited (BLOCKED / NUDGE / WAIT / PHANTOM
        / RESUMED), but the decision NOT to latch was invisible, and that is
        the one that strands work: a cut-off nobody saw looks exactly like a
        cut-off that never happened. It cost a real diagnosis — an agent was
        found sitting on a spent limit hours later with no trace anywhere of
        why the live scrape had passed over it, and the cause could only be
        narrowed by elimination, never identified.

        Bounded twice over, because `_scrape_limit` runs on EVERY output burst
        and this must not become a log flood: it says nothing at all unless a
        banner is actually visible (the overwhelmingly common case is that
        there is none), and it repeats only when the (reason, banner) pair
        CHANGES, so a state that persists across hundreds of repaints of the
        same frame is written once. `_limit_last_skip` is reset by
        start/restart, so a fresh screen reports again.
        """
        try:
            if not banner:
                # the SAME window AND the same reading the detector used, or
                # this reports "nothing to see" for exactly the frames it is
                # meant to explain
                banner = self._read_limit_screen(
                    self._tail_lines(40, skip_blank=True))[1]
            if not banner:
                return
            state = (reason, banner)
            if state == self._limit_last_skip:
                return
            self._limit_last_skip = state
            if self.audit is not None:
                self.audit(f"LIMIT NO-LATCH agent={self.spec.name} ({reason}) "
                           f"banner={banner[:80]!r}")
        except Exception:
            pass    # forensics must never break the feature they observe

    def mark_limit_blocked(self, resets_at: float | None,
                           from_startup: bool = True,
                           cut_off_at: float = 0.0, window: str = "",
                           banner: str = "", exact: bool = False) -> None:
        """Seed the latch from OUTSIDE the live screen — startup recovery,
        which reconstructs the cut-off from the transcript on disk because the
        screen shows a replayed conversation rather than a live banner.

        `from_startup` records which toggle owns this latch, so the two
        preferences stay independent: a cut-off found at startup is resumed
        only if startup recovery is on, one observed live only if
        resume-on-reset is on.

        `cut_off_at` is when the limit ACTUALLY stopped the agent (the
        transcript record's own timestamp), which is what the ledger files and
        what the user is shown — not `time.time()`, which here is only "when
        this process got round to looking".
        """
        if self._limit_blocked:
            return
        self._limit_blocked = True
        self._limit_at = time.time()
        self._limit_cut_off_at = cut_off_at or self._limit_at
        self._limit_resets_at = resets_at
        self._limit_reset_exact = bool(exact and resets_at)
        self._limit_from_startup = bool(from_startup)
        self._limit_window = window
        self._limit_banner = banner
        # ARM THE ECHO GUARD, exactly as a live latch does. Without this a
        # disk-recovered latch left `_limit_last_banner` empty, so the moment
        # `recheck_limit` cleared the latch on a successful resume, the very
        # next output burst re-latched on the SAME banner still sitting on
        # screen — and `parse_reset_clock` dated it a full day out, because
        # that clock had just passed. Observed live on 2026-08-07: RESUMED at
        # 22:29:42, BLOCKED again at 22:29:43 with a reset 24 h ahead, which
        # mutes the agent's chime for a day and later types a stray Continue
        # into an agent that is working fine.
        #
        # The comparison goes through `limit_banner.same_banner` (despaced,
        # and prefix-tolerant once the clock is in), so the transcript's whole
        # spaced line and the screen's cursor-positioned, possibly wrapped
        # first row of the same banner are recognised as one cut-off.
        if banner:
            self._remember_limit_echo(banner, banner, resets_at)
        self.limit_blocked_changed.emit(True)

    def limit_window(self) -> str:
        """Which limit window stopped this agent ("session" / "weekly" / ...).

        A weekly cut-off must not be resumed on its banner's clock alone: that
        clock is a bare wall time for a reset that can be days out. See
        `limit_banner.banner_window`.
        """
        return self._limit_window

    def limit_reset_exact(self) -> bool:
        """True when `limit_resets_at()` is exact rather than a bare wall
        clock (see `_limit_reset_exact`). A 7-day window may only be resumed
        on its own clock when this holds."""
        return self._limit_reset_exact

    def limit_cut_off_at(self) -> float:
        """When the limit actually stopped this agent (epoch), as opposed to
        `limit_latched_at()` — when AI Hive noticed."""
        return self._limit_cut_off_at

    def limit_banner_text(self) -> str:
        """The banner line that evidenced this cut-off (for the ledger)."""
        return self._limit_banner

    def limit_summary(self) -> str:
        """One line describing this agent's cut-off, for the marker's tooltip.
        "" when it is not cut off.

        Lives on the model rather than in either view because both the card
        header and the sidebar row show the same thing, and every fact in it
        (when it stopped, when the window reopens, how many resumes have been
        tried) is state only the agent holds.
        """
        if not self._limit_blocked:
            return ""
        parts = ["Stopped by the usage limit"]
        if self._limit_cut_off_at:
            parts[0] += time.strftime(
                " on %Y-%m-%d at %H:%M", time.localtime(self._limit_cut_off_at))
        if self._limit_resets_at:
            parts.append(time.strftime("limit resets %H:%M",
                                       time.localtime(self._limit_resets_at)))
        else:
            parts.append("reset time unknown")
        if self._limit_tries:
            parts.append(f"auto-continue tried {self._limit_tries}x")
        else:
            parts.append("waiting to auto-continue")
        return " · ".join(parts)

    def limit_from_startup(self) -> bool:
        """True when this latch was recovered from disk rather than seen live."""
        return self._limit_from_startup

    def limit_latched_at(self) -> float:
        """When this cut-off was noticed (epoch). Backstop for a latch whose
        reset time is unknown — a 5-hour window cannot outlast it forever."""
        return self._limit_at

    def set_limit_reset(self, at: float | None) -> None:
        """Supply a reset time the SCREEN could not give.

        The menu ("Stop and wait for limit to reset") carries no clock, and the
        banner that does may have scrolled out of the region we search — so a
        latch can end up with no due time, which strands the network-free
        watchdog and leaves only the flaky usage API to trigger it. Observed
        live: an agent cut off at 05:10 with `resets=unknown` sat for five
        hours. The account-level reading knows the answer even when the screen
        doesn't, so it is filled in from there.
        """
        if self._limit_blocked and self._limit_resets_at is None and at:
            self._limit_resets_at = at
            self._limit_reset_exact = True     # an epoch, not a wall clock
            # The echo guard was armed at the latch with no reset, so it
            # could not recognise this cut-off's clock when it is redrawn
            # after the resume (see `_echoes_last_clock`).
            self._limit_last_reset = at

    def prompt_ready(self) -> bool:
        """True once the TUI's input prompt is live and will accept typing."""
        return self._prompt_ready

    def _set_prompt_ready(self, ready: bool) -> None:
        """Flip readiness and announce a real change (never a repeat).

        The only consumer is the card's boot veil, so this stays edge-only for
        the same reason `activity_changed` does: readiness is re-armed on every
        (re)start and settled once per launch, and a signal per output burst
        would be pure churn."""
        if bool(ready) is self._prompt_ready:
            return
        self._prompt_ready = bool(ready)
        self.prompt_ready_changed.emit(self._prompt_ready)

    def clear_limit_block(self) -> None:
        """Forget the latched cut-off (it resumed, or it restarted).

        `_limit_last_banner` deliberately SURVIVES this: it is the only thing
        stopping the banner still on screen from instantly re-latching the
        agent we just resumed. It is reset by `start`/`restart` alone, where
        the screen genuinely starts over.

        Emits the FALLING edge (guarded, so start()/restart() calling this
        on an agent that was never blocked stays silent) — the card header's
        hourglass and the sidebar's blocked-count badge are both signal-driven,
        not polled, and without this emit they never noticed a resume; the
        marker used to sit there forever after auto-continue or a manual
        restart had already put the agent back to work.
        """
        was_blocked = self._limit_blocked
        self._limit_blocked = False
        self._limit_resets_at = None
        self._limit_reset_exact = False
        self._limit_tries = 0
        self._limit_last_try = 0.0
        self._limit_from_startup = False
        self._limit_at = 0.0
        self._limit_cut_off_at = 0.0
        self._limit_window = ""
        self._limit_banner = ""
        if was_blocked:
            self.limit_blocked_changed.emit(False)

    def note_limit_attempt(self) -> None:
        """Record that we just tried to resume this agent."""
        self._limit_tries += 1
        self._limit_last_try = time.time()

    def limit_attempts(self) -> int:
        return self._limit_tries

    def limit_retry_ready(self, retry_after_s: float, max_tries: int) -> bool:
        """Whether a resume may be (re)tried now. A nudge can land while the
        window is still shut — clock skew, or a reset that isn't exactly on the
        stated minute — so one attempt is not enough; but it must not become a
        Continue every 60 s forever either."""
        if self._limit_tries >= max_tries:
            return False
        return (self._limit_tries == 0
                or time.time() - self._limit_last_try >= retry_after_s)

    def limit_menu_visible(self) -> bool:
        """Whether the OLD "Stop and wait for limit to reset" menu is on
        screen right now, i.e. whether an Esc has a menu to close. Raw lines
        and the same 40-line window as `recheck_limit`, for the same reason:
        the menu is torn down on a resume, and reaching further back would
        find its earlier renders."""
        if self.spec.provider != "claude":
            return False
        region = self._tail_lines(40)
        return bool(region and LIMIT_MENU_RE.search(region))

    def recheck_limit(self, on_disk: dict | None = None) -> bool:
        """After a resume attempt: is the agent STILL parked? True means retry.

        Keys on the MENU alone, deliberately — it is the interactive element
        that actually blocks input, so it is present exactly while the agent is
        stuck and gone the moment it is going again. The banner must NOT be
        used here: it is scrollback, so it lingers in the tail well after a
        successful resume and would report a false "still blocked" forever.

        agy has no menu to key on, so the Gemini half asks the same question a
        different way: a quota that is still spent answers the nudge with a
        FRESH message (its own countdown and Error ID), so a banner that differs
        from the one we latched on is the proof, and the unchanged one still
        sitting in the scrollback is not. Same discriminator as the latch's
        identity guard, read from the other direction. The newer message also
        REPLACES the latched reset time: its countdown is the current answer to
        "when can this be tried again", and keeping the spent one would have the
        watchdog retry immediately and burn the whole budget in a minute.

        Codex has no menu either. Its conversation file says it outright, so
        the caller passes that verdict in as `on_disk`
        (`transcripts.codex_limit_cut_off`): ending on a cut-off is still
        blocked, by the reset it names now, and a turn begun since the
        cut-off is not. Without one (None) the screen is asked as agy's is.
        """
        if not self._limit_blocked:
            return False
        if on_disk is not None and self.spec.provider == "openai":
            if on_disk["cut_off"]:
                if on_disk["at"] > self._limit_cut_off_at:
                    self._limit_cut_off_at = on_disk["at"]
                    self._limit_banner = on_disk["banner"]
                    self._limit_last_banner = on_disk["banner"]
                    self._limit_resets_at = on_disk["resets_at"] or None
                    self._limit_reset_exact = bool(on_disk["resets_at"])
                    self._limit_at = time.time()
                return True
            if on_disk["carried_on_at"] > self._limit_cut_off_at:
                self.clear_limit_block()
                return False
        if self.spec.provider in ("gemini", "openai"):
            region = self._tail_lines(40, skip_blank=True)
            if self.spec.provider == "gemini":
                banner = gemini_banner_line(region)
                new = banner and not same_banner(banner,
                                                 self._limit_last_banner)
            else:
                banner = codex_banner_line(region)
                new = banner and self._codex_fresh_limit()
                if new:
                    self._codex_latched_draw = self._codex_limit_seq
            if new:
                self._limit_last_banner = banner
                self._limit_banner = banner
                resets_at = (gemini_reset_at(banner)
                             if self.spec.provider == "gemini"
                             else codex_reset_at(banner, time.time()))
                if resets_at is not None:
                    self._limit_resets_at = resets_at
                return True
            self.clear_limit_block()
            return False
        # raw lines on purpose — see _tail_lines
        region = self._tail_lines(40)
        if region and LIMIT_MENU_RE.search(region):
            return True
        self.clear_limit_block()
        return False

    # -------------------------------------------------------------- slots ---

    def _emit(self, stream: str, text: str) -> None:
        self.log.append((stream, text))
        self.output_segment.emit(stream, text)

    def _on_output(self, stream: str, text: str) -> None:
        self._mark_busy()  # real process output => the agent is working
        self._emit(stream, text)

    def _buffer_pty(self, text: str) -> None:
        """Keep a bounded raw tail so a freshly created card can rebuild the
        screen; the live TerminalView is fed directly via the signal."""
        self._note_first_size()
        self._pty_buffer.append(text)
        self._pty_bytes += len(text)
        self._pty_total += len(text)
        while self._pty_bytes > PTY_BUFFER_CAP and len(self._pty_buffer) > 1:
            dropped = self._pty_buffer.pop(0)
            self._pty_bytes -= len(dropped)
            self._pty_dropped += len(dropped)
            seen = self._dropped_tail + dropped
            _note_modes(self._dropped_modes, seen)
            cut = _MODE_PARTIAL_RE.search(seen)
            self._dropped_tail = cut.group(0) if cut else ""
        self._trim_geometry()

    def _append_stream(self, text: str) -> None:
        """Add bytes of AI Hive's own to the stream (a REFLOW marker): into
        the buffer, so a replay meets them at the same offset, and to the
        view. None of the output scans see them."""
        self._buffer_pty(text)
        self.pty_output.emit(text)

    def _on_pty_output(self, _stream: str, text: str) -> None:
        if self._fresh_screen:
            # a Restart's old child drawing its last frames while it dies.
            # They belong to the conversation restart() wiped: buffered they
            # would paint under the new child, and scraped they could read
            # as its prompt or latch a plan limit it never hit.
            return
        if self._reflow_step == "tall":
            text = self._reflow_hold + text
            self._reflow_hold = ""
            cut, keep = self._reprint_start(text)
            if cut is None:
                # a frame this read cut before its erases told whose it is
                # waits for the next one, so REFLOW_BEGIN never lands inside
                # an escape and always goes ahead of the reprint
                if keep:
                    self._reflow_hold = text[-keep:]
                    text = text[:-keep]
                    if not text:
                        return
            else:
                if cut:
                    # what the child drew before the reprint's frame
                    self._read_pty(text[:cut])
                    text = text[cut:]
                # the reprint starts: the scrollback it replaces goes now
                self._reflow_step = "reprint"
                self._reflow_open = True
                self._reflow_tail = ""
                self._reflow_cap.start()
                self.reflowed_at = self._pty_total
                self._append_stream(REFLOW_BEGIN)
        if self._reflow_step == "reprint":
            self._note_reprint_output(text)
        if self.repaint_in_flight():
            self._note_repaint_output(text)
        self._read_pty(text)

    def _read_pty(self, text: str) -> None:
        """Take in a chunk of the child's output: the scans, the buffer and
        the view."""
        modes = _ALT_SCREEN_RE.findall(text)
        if modes:
            self._alt_screen = modes[-1] == "h"
        data = text
        if self.spec.provider == "openai":
            # Codex's title is its waiting signal, so an escape a read cut in
            # two (down to a lone trailing ESC) must neither be lost nor leak
            # its tail into `stripped` as text, where it would count as work.
            # Only the scans wait for the rest: the buffer and the view still
            # get the raw chunk.
            data = self._esc_carry + text
            self._esc_carry = ""
            m = _ESC_PARTIAL_RE.search(data)
            if m and len(data) - m.start() <= _ESC_CARRY_MAX:
                self._esc_carry = data[m.start():]
                data = data[:m.start()]
            self._scan_codex_title(data)
        stripped = _CSI_RE.sub("", data)
        # streaming VT output => the agent is working. Except Codex's
        # once-a-second title blink while it waits on the user: a chunk that
        # draws nothing would hold the pulse lit and the settle off for as
        # long as the question stays open.
        if not (self._title_waiting and not stripped.strip()):
            self._mark_busy(drew=any(
                c.isprintable() and not c.isspace() for c in stripped))
        self._buffer_pty(text)
        # rolling escape-stripped tail for waiting-for-input detection (the idle
        # timer scans it once output settles — see _screen_waiting)
        self._screen_tail = (self._screen_tail + stripped)[-4000:]
        if self.spec.provider == "openai" and not self._reflow_step:
            # a reflow reprints the scrollback: old messages, not new ones
            self._note_codex_limit_arrival(stripped)
        if self._pending_submits:
            self._watch_task_echo(stripped)
        # latch a plan-limit cut-off the INSTANT it is drawn — see _scrape_limit
        # for why this must not wait for the idle-timer settle
        # (a reflow's reprint is the whole conversation again, old banners
        # and all, so it is history exactly like a --resume replay)
        if not self._limit_blocked and not self._reflow_step:
            self._scrape_limit()
        # readiness to receive a task. For Claude the signal is the input-box
        # footer: the folder-trust dialog also enables bracketed paste (and
        # does NOT disable it on dismissal — both verified live), so 2004h
        # alone would deliver the task into the dialog. The footer renders
        # exactly when the prompt is truly interactive, including after trust
        # dialogs and resume replays. Other TUIs (pty PowerShell via
        # PSReadLine, agy) keep the paste-enable signal.
        #
        # CRITICAL: match the whole footer-hint FAMILY, not just "? for
        # shortcuts". That hint is only ONE member of a rotating set — the
        # footer may instead be showing "auto mode on(shift+tab to cycle) ...
        # <- for agents" — so keying on it alone leaves an agent permanently
        # "not ready" whenever the rotation sits elsewhere. Verified live: a
        # restored agent parked on a spent plan limit sat un-nudged through
        # repeated watchdog ticks for exactly this reason. If a future CLI
        # renames these, this tuple is the one place to fix.
        if not self._prompt_ready:
            if self.spec.provider == "claude":
                self._ready_tail = (self._ready_tail + stripped)[-600:]
                ready = self._has_ready_hint(self._ready_tail)
                if not ready:
                    self._watch_boot_dialog(self._ready_tail)
            else:
                ready = "\x1b[?2004h" in text
            if ready:
                self._became_prompt_ready()
        self.pty_output.emit(text)

    @staticmethod
    def _has_ready_hint(text: str) -> bool:
        """Whether `text` shows Claude's input-box footer, in any of its
        rotating forms.

        Matched with ALL WHITESPACE REMOVED from both sides, which is not
        cosmetic: the classic main-screen renderer (`tui: "default"`, the one
        AI Hive selects to own the scrollback) lays the footer out by MOVING
        THE CURSOR between segments instead of emitting literal spaces. Strip
        the escapes -- which is exactly what `_ready_tail`/`_screen_tail` do --
        and "? for shortcuts" arrives as "?forshortcuts", so a spaced match
        never fires. Measured on a live classic-renderer session: the hint was
        present and correctly spaced on the rendered pyte screen from the first
        frame, and matched the escape-stripped stream NEVER. Since readiness
        gates `nudge`, that silently refuses every nudge and leaves the
        BootVeil up until its timeout.
        Despacing both sides is a superset of the old comparison, so the
        alt-screen renderer keeps matching exactly as before."""
        low = _despace(text)
        return any(h in low for h in _READY_HINTS_DESPACED)

    def _watch_boot_dialog(self, tail: str) -> None:
        """Announce a dialog Claude drew before its prompt, once per fresh
        start (`_dialog_watch`). The dialog waits for the user, so the boot
        veil must not cover it until its backstop (25 s): it did, and every
        new lane seemed to take that long to start."""
        if self._dialog_watch and self._has_boot_dialog_hint(tail):
            self._dialog_watch = False
            self.dialog_before_prompt.emit()

    @staticmethod
    def _has_boot_dialog_hint(text: str) -> bool:
        """Whether `text` shows one of the dialogs Claude draws before its
        prompt (_CLAUDE_BOOT_DIALOG_HINTS), matched despaced for the same
        renderer reason as _has_ready_hint."""
        low = _despace(text)
        return any(h in low for h in _BOOT_DIALOG_HINTS_DESPACED)

    def _became_prompt_ready(self) -> None:
        """The TUI's prompt just went live: announce it."""
        self._set_prompt_ready(True)

    def _set_status(self, status: AgentStatus) -> None:
        if status is not self.status:
            self.status = status
            # leaving the live states ends any "working" pulse immediately,
            # even if the idle timer hasn't fired yet (stop/crash/exit)
            if status not in (AgentStatus.RUNNING, AgentStatus.STARTING):
                self._idle_timer.stop()
                self._reply_timer.stop()
                if self._busy:
                    self._busy = False
                    self.activity_changed.emit(False)
                self._reset_waiting()  # a dead/stopped agent isn't waiting
                self._reset_bg_shell()  # ...nor waiting on a shell to finish
                # ...nor owed a reprint
                self._cancel_reflow(child_lives=status is AgentStatus.STOPPING)
            self.status_changed.emit(status)

    def _on_worker_state(self, state: WorkerState) -> None:
        if state is WorkerState.STARTING:
            # a child is on its way by whatever path, so the launch queue
            # owes this agent nothing more (restart() never calls start())
            self._set_start_queued(False)
            self._clear_cli_wait()
            if self._fresh_screen:
                # Restart's new child. _on_pty_output dropped the old one's
                # last frames while it died, so the buffer is still the
                # blank one restart() left. The card resets its view on
                # screen_reset; without that the new Claude paints its
                # banner over the old frame, starting wherever the old
                # cursor was.
                self._fresh_screen = False
                self.screen_reset.emit()
                self._flush_launch_notices()
            # this child's run window (Gemini live sync, run end)
            self._run_started_at = time.time()
            self._set_status(AgentStatus.STARTING)
        elif state is WorkerState.RUNNING:
            # a child really runs: from here it may have opened or rewritten
            # its folder's latest conversation (a failed spawn never gets
            # here, so it never costs a Grok folder-mate its resume), in
            # this folder, which a later workspace move doesn't change
            self._started_this_run = True
            self._launch_cwd = self.spec.cwd
            self._set_status(AgentStatus.RUNNING)
        elif state is WorkerState.STOPPING:
            self._set_status(AgentStatus.STOPPING)
        elif state is WorkerState.IDLE:
            self._set_status(AgentStatus.IDLE)
        # DEAD is refined by _on_finished/_on_failed
        if (state in (WorkerState.IDLE, WorkerState.DEAD)
                and self._run_ended_at < self._run_started_at):
            # when this run ended, so live sync can reconcile its pin one
            # last time (WorkspaceManager.sync_live_sessions)
            self._run_ended_at = time.time()
        if self._fresh_screen and state in (WorkerState.IDLE,
                                            WorkerState.DEAD):
            # the old child is gone; its successor starts in this same call
            # stack (PtyWorker._on_exit) unless the start failed
            QTimer.singleShot(0, self, self._settle_fresh_screen)

    def _settle_fresh_screen(self) -> None:
        """A Restart whose new child never reached STARTING (a failed
        start, a dispose) stops dropping output, so a later start shows
        what it prints."""
        if self._fresh_screen and not self.worker.is_running():
            self._fresh_screen = False
            self._flush_launch_notices()

    def _on_finished(self, code: int, crashed: bool) -> None:
        # A resume (--continue) launch that dies before the interactive prompt
        # ever came up means there was no conversation to continue: Claude Code
        # prints "No conversation found to continue" and exits immediately,
        # leaving a black, dead terminal. Relaunch once, fresh, so the user
        # always gets a live terminal — it keeps its cwd, MCP tools and the
        # shared board, so it still has the prior work's context.
        if (self._resume_attempt and self.is_pty and not self._prompt_ready
                and not self._resume_fallback_done and not self._disposing
                and self.status is not AgentStatus.STOPPING):
            self._resume_fallback_done = True
            self._resume_attempt = False
            self.spec.resume = False
            self.notice("[no earlier session to resume; starting fresh]")
            self.start()
            return
        if self.status is AgentStatus.STOPPING:
            # An exit AI Hive asked for (Stop, Restart, sleep to free memory)
            # is not an error. The stop's grace kill ends the job with code 1
            # (WinJob.terminate_tree), and Claude at its prompt never quits
            # on the one Ctrl+C before it, so every sleep read EXITED_ERR and
            # turned its workspace badge red with nothing wrong. The code is
            # the kill's own number, so it tells the user nothing.
            self._emit(STREAM_SYSTEM, "[stopped]\n")
            self._set_status(AgentStatus.EXITED_OK)
            return
        if crashed:
            self._emit(STREAM_SYSTEM, "[process crashed]\n")
            self._set_status(AgentStatus.CRASHED)
        else:
            self._emit(STREAM_SYSTEM, f"[exited with code {code}]\n")
            self._set_status(AgentStatus.EXITED_OK if code == 0
                             else AgentStatus.EXITED_ERR)

    def _on_failed(self, msg: str) -> None:
        self._emit(STREAM_SYSTEM, f"[{msg}]\n")
        self._set_status(AgentStatus.FAILED)

    def _on_job_assign_failed(self, pid: int, error: int,
                              exited: bool = False) -> None:
        """The child started outside its Job Object (WinJob.assign failed).
        It keeps running, but the gear can't count its background processes
        and an AI Hive crash leaves its tree alive. Rare on Windows 8+, so
        it gets a session.log line to diagnose from and a card notice: the
        line in a line-mode card, a header mark in a pty one, whose screen
        belongs to the child."""
        self._set_job_degraded(True)
        if self.audit is not None:
            try:
                self.audit(f"JOB-ASSIGN-FAIL agent={self.spec.name!r} "
                           f"pid={pid} error={error} exited={int(exited)}")
            except Exception:
                pass
        self.notice("[could not put this agent in a Windows job object: "
                    "processes it started may keep running after it stops "
                    "or if AI Hive crashes, and background processes are "
                    "not counted]")
