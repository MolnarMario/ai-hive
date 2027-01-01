"""MainWindow: the shell — top bar, sidebar, page stack, and ALL wiring.

This is the only module that imports both the model and the view layers.
Every dialog lives here so the model API stays headless-testable.
"""

import contextlib
import dataclasses
import functools
import os
import json
import re
import shutil
import subprocess
import sys
import threading
import time
from urllib.parse import urlparse

from PySide6.QtCore import QEvent, QPoint, QProcess, Qt, QTimer, Signal
from PySide6.QtGui import (QColor, QCursor, QGuiApplication, QKeySequence,
                           QShortcut)
from PySide6.QtWidgets import (QButtonGroup, QCheckBox, QComboBox, QDialog,
                               QDialogButtonBox, QFileDialog, QFormLayout,
                               QFrame, QHBoxLayout, QLabel, QLineEdit,
                               QMainWindow, QMenu,
                               QMessageBox, QPlainTextEdit, QPushButton,
                               QProgressDialog, QScrollArea, QSizePolicy, QSplitter,
                               QStackedWidget, QToolButton, QVBoxLayout, QWidget)

from .. import __version__
from .. import account_fallback
from .. import accounts
from .. import auto_ship
from .. import event_wait
from .. import chime
from .. import custom_fonts
from .. import claude_usage
from .. import consult
from .. import consult_command
from .. import codex_usage
from .. import grok_usage
from .. import keep_awake
from .. import lane_team
from .. import folder_delete
from .. import fsopen
from .. import github_tests
from .. import lanes
from .. import limit_ledger
from .. import plan_check
from .. import prompt_cache
from .. import providers
from .. import repo_activity
from .. import reviewers
from .. import review_limits
from .. import limit_banner
from ..limit_banner import LIMIT_PROVIDERS, SEVEN_DAY_WINDOWS
from .. import scheduled_send
from .. import session_hook
from .. import terminals
from .. import esc_hold
from .. import tooltips
from .. import transcripts
from .. import ui_theme
from .. import usage_poll
from ..process_worker import (AI_KINDS, PTY_ONLY_KINDS, TERMINAL_KINDS,
                              AgentKind, build_spec, clean_agent_default,
                              enable_ctrl_c_for_children, setup_template,
                              spec_from_template)
from ..pty_worker import HAS_CONPTY, agent_environment
from ..session_store import SessionStore
from ..terminal_agent import AgentStatus
from ..workspace_manager import (INTEGRATOR_GAPS, MAX_AGENTS_PER_WORKSPACE,
                                 Workspace, WorkspaceManager)
from .. import coordination
from .. import conversation_search
from .. import event_log
from ..event_hub import QUESTION_SETTLE_MS, EventHub
from ..lane_ops import LaneOps
from .. import lane_service as lane_svc
from ..lane_service import LaneService
from .event_wait_panel import WhenPanel
from .event_waits import EventWaits
from .saved_prompts import SavedPrompts
from .staged_ships import StagedShips
from .plan_window import HEADER_TIP as PLANS_TIP, Plans
from .planning import Planning, RoleDialog, handoff_text
from ..orchestrator_bridge import OrchestratorBridge
from .activity_panel import PANEL_WIDTH as ACTIVITY_PANEL_WIDTH, ActivityPanel
from .agent_file_map import AgentFileMapWindow
from .diff_view import DiffWindow
from .conversation_search_window import (Action, ConversationSearchWindow,
                                         Snapshot)
from .event_log_window import EventLogWindow
from .fullscreen import FullscreenController
from .lane_team_panel import LaneTeamPanel
from .lanes_help import help_link as lanes_help_link
from .shortcuts_help import show_shortcuts_help
from .window_toggle import bring_up, close_if_open
from . import ornaments
from .ornaments import (DropDownComboBox, LogoRoundel,
                        PageBorder, PlanUsageBadge, RefreshGlyphButton,
                        ToggleSwitch, close_on_anchor_press)
from .header_icons import IconToolButton, PlusButton, SidebarToggleButton
from .kind_icons import kind_icon
from . import options_panel as op
from .options_panel import OptionLabel, OptionsPanel
from .sidebar import SIDEBAR_WIDTH, Sidebar, WorkspaceRail

SIDEBAR_MIN, SIDEBAR_MAX = 170, 700  # drag bounds (ultrawide-friendly)
from .terminal_card import TerminalCard, _snippet
from .terminal_view import (DEFAULT_WORD_STRENGTH, WORD_STRENGTHS,
                            TerminalView)
from .workspace_page import WorkspacePage
from ..perf_sections import perf_section

SAVE_DEBOUNCE_MS = 800
HEARTBEAT_SAVE_MS = 20000  # safety-net autosave: caps worst-case loss to ~20s
# how often to reconcile each Claude agent's pinned session id with the
# transcript it is really writing, so a conversation the user switched to
# (via /resume, a fork) is what comes back on reopen — not a stale pin
SESSION_SYNC_MS = 5000

# how often to apply the Claude hooks' "needs the user" edges (drives the "?"
# badge + chime). Faster than the session sync so a chime feels prompt; the poll
# is a cheap incremental read of a small append-only file.
PROMPT_SYNC_MS = 750

# how often to re-read each running Claude agent's current model/effort from its
# transcript, so the card header follows a /model or /effort typed in the
# terminal. Deliberately its own timer rather than the 5s session sync: that
# tick does full-file title/usage scans, while this one is a stat per agent
# while nothing changed, and a tail-only read when it did.
MODEL_SYNC_MS = 1500

# how often to poll each running agent's Job Object process count, to notice
# a background command still running after the agent itself has gone quiet
# (drives the gear badge). The slower per-process reads run on a worker.
BG_SHELL_POLL_MS = 2000

# Options > Terminal font: the data of the dropdown's last item, which opens
# a file picker instead of being a font (never a valid font id)
LOAD_CUSTOM_FONT = "load-custom-font"

# Options > Free up RAM: how many hours without activity put an agent to
# sleep, and how often the window looks. A minute late on a one-hour
# threshold costs nothing, and the look is a few attribute reads per agent.
SLEEP_HOURS_DEFAULT = 1
SLEEP_HOURS_MAX = 24
SLEEP_TICK_MS = 60_000

# Every usage pill polls on ONE shared policy, in `app.usage_poll`: 90 s while
# that provider's agents are working, 30 s from 90% used, 6 minutes while none
# are. The cadence, the quick retry, the 429 backoff, the wake-from-sleep poll
# and the reset poll all live there, so a pill added later cannot get its own.
# how often the pills re-render their countdowns from the clock alone (no
# network). Repaints only when the displayed string changes. The pollers ride
# the same tick to follow agent activity and to notice the machine waking.
USAGE_TICK_MS = 20000
# The agent kinds the New Agent dialog and Ctrl+Shift+T may give a lane.
# A Codex, Gemini, Grok or Muse lane has no AI Hive hooks (overlap
# notices, the Stop reminder): it gets its lane instructions and the
# review step through coordination.codex_lane_text, gemini_lane_text,
# grok_lane_text or muse_lane_text. Muse takes no per-run instructions, so
# its rules are the AGENTS.md at its lane's root: not in a repository
# that tracks its own AGENTS.md (_muse_lane_blocked), and never in a
# shared lane, where another CLI would read them as its own.
LANE_KINDS = (AgentKind.CLAUDE, AgentKind.OPENAI, AgentKind.GEMINI,
              AgentKind.GROK, AgentKind.MUSE)
LANE_KINDS_TEXT = "Lanes are for Claude, Codex, Gemini, Grok and Muse agents."


def _muse_lane_blocked(repo_root: str) -> bool:
    """Whether the repository tracks its own AGENTS.md, where a Muse lane's
    rules would have to go (coordination.write_muse_rules)."""
    from .. import coordination
    if not repo_root:
        return False
    r = lanes.git(["ls-files", "--", coordination.MUSE_RULES_FILENAME],
                  repo_root)
    return bool(r.ok and r.out)
# The kinds Restart in own lane is offered on. Codex isn't, yet: its move
# into a lane has not been tried against a live codex.
# A Grok agent moves like a Claude one: Restart in own lane clears its
# pinned id, and the start in the lane mints a new one (--session-id).
ADOPT_KINDS = (AgentKind.CLAUDE, AgentKind.GEMINI, AgentKind.GROK)

# The usage readouts the top bar can show, and the order they sit in. PER PILL
# rather than per provider: each window (Claude 5h/7d, Gemini 5h/7d, Grok's
# reported allowance, Muse's rolling and weekly windows) is its own pill on the bar, so anything coarser would
# leave the X on one of them closing another. Persisted per key under
# ui.usage_trackers, so a user who runs only Claude (or only Gemini) is not
# made to look at a readout that can never say anything.
# The primary Codex tracker keeps its original saved key across plan changes.
GEMINI_TRACKER_KEYS = ("gemini_five_hour", "gemini_weekly")
CODEX_TRACKER_KEYS = ("codex_five_hour", "codex_secondary")
GROK_TRACKER_KEYS = ("grok_primary", "grok_secondary")
MUSE_TRACKER_KEYS = ("muse_primary", "muse_secondary")
DYNAMIC_TRACKER_KEYS = (*GEMINI_TRACKER_KEYS, *CODEX_TRACKER_KEYS,
                        *GROK_TRACKER_KEYS, *MUSE_TRACKER_KEYS)
USAGE_TRACKER_KEYS = ("claude_five_hour", "claude_weekly",
                      *GEMINI_TRACKER_KEYS, *CODEX_TRACKER_KEYS,
                      *GROK_TRACKER_KEYS, *MUSE_TRACKER_KEYS)
# Before the first reading the second tracker has no menu entry and no X,
# and still counts for polling. Switching the first off takes it along, or
# the poller keeps running and a pill appears later. A saved session that
# predates the second key follows the first.
USAGE_TRACKER_FOLLOWS = (
    ("codex_five_hour", "codex_secondary"),
    ("grok_primary", "grok_secondary"),
    ("muse_primary", "muse_secondary"),
)
USAGE_TRACKER_LABELS = {
    "claude_five_hour": "Claude 5 hour usage",
    "claude_weekly": "Claude weekly usage",
    "gemini_five_hour": "Gemini 5 hour usage",
    "gemini_weekly": "Gemini weekly usage",
}
DEFAULT_USAGE_TRACKERS = {k: True for k in USAGE_TRACKER_KEYS}

# --- launch restore: the active workspace first ---
# The launch starts the active workspace's agents at once and queues every
# other workspace's (see MainWindow.autostart_active_workspace). The queue
# looks this often and starts at most one agent per look.
LAUNCH_QUEUE_TICK_MS = 200
# Queued agents still booting (child started, prompt not up yet) at once. A
# boot is a CLI start plus a resumed conversation that pyte parses on the GUI
# thread. Fourteen of them at once stalled the visible cards for up to 1.2 s.
LAUNCH_BOOT_LIMIT = 2
# A boot stops counting after this long without a prompt. A trust dialog
# waits for the user, and a plain shell never draws a prompt we can detect.
LAUNCH_BOOT_MAX_S = 8.0

# --- auto-continue after a plan-limit reset ---
# Beat between closing the limit's options menu and typing into the prompt
# underneath it: the menu tears down on the next render, and typing into the
# frame before that would land in the dying menu instead of the input box.
AUTO_CONTINUE_ESC_MS = 400
# Gap between successive agents. They all unblock on the same edge, so without
# this they would submit simultaneously into a window that just reopened.
AUTO_CONTINUE_STAGGER_MS = 2000
# What gets typed. Still one short line — the agent holds the whole
# conversation, so it needs a go-ahead, not a restatement of the work — but it
# NAMES the reason: a bare "Continue" landing hours after the last exchange is
# ambiguous, and saying the limit reset removes the ambiguity for free.
AUTO_CONTINUE_TEXT = ("The usage limit has reset. Continue the task you were "
                      "working on.")
# typed into an agent an account fallback just moved off a spent login
# (app/account_fallback.py), once its prompt is back
ACCOUNT_CONTINUE_TEXT = ("You ran out of usage, so you now run on another "
                         "account. Continue the task you were working on.")
# how often, and how many times, the carry-on line is tried while the
# restarted agent boots
ACCOUNT_CONTINUE_POLL_MS = 1000
# a cut-off whose other logins could not be read (a 429, a timeout) asks
# again this often, this many times
ACCOUNT_OFFER_RETRY_MS = 60_000
ACCOUNT_OFFER_TRIES = 3
# an automatic move the agent refused for now (the user is typing, a
# carry-on is in flight, Codex has not pinned its conversation yet) is tried
# again this often while the same cut-off stands, on the same readings while
# they are younger than ACCOUNT_AUTO_FRESH_S and on new ones after that
ACCOUNT_AUTO_RETRY_MS = 5000
ACCOUNT_AUTO_FRESH_S = 60
# a key typed this recently may not be drawn in the box yet (a paste still
# echoing): an empty-looking box is not trusted to hold no draft until then
ACCOUNT_KEY_ECHO_S = 2.0
# a switch back waits this long after any line went in, so a turn that has
# not drawn anything yet is never stopped
SWITCH_BACK_QUIET_S = 60
ACCOUNT_CONTINUE_TRIES = 120
# How often to check whether a cut-off agent's OWN stated reset time has
# passed. This is the network-free trigger and the one that actually has to be
# reliable: the usage endpoint 429s intermittently and its "cleared" edge can
# be missed entirely, which is exactly how a night's work was lost. Pure
# in-memory comparison, so a minute costs nothing.
LIMIT_WATCH_MS = 60000
# How long after a nudge to check whether the agent actually got going. Long
# enough for the TUI to redraw without the banner, short enough that a failed
# attempt is retried while it still matters.
AUTO_CONTINUE_VERIFY_MS = 20000
# How long after a LIVE latch to cross-check it against the transcript, to
# catch a cut-off that was Claude Code's own background-task-notification
# auto-continuing rather than real work (see `_dismiss_if_phantom`). The
# screen shows the identical menu either way, so this is the earliest point
# the two can be told apart. Short: the transcript record behind the banner
# is normally flushed within a second or two of it being drawn, and a miss
# here is never fatal -- the identical check runs again at nudge time.
LIMIT_PHANTOM_CHECK_MS = 3000
# A resume can land while the window is still shut, so one attempt is not
# enough — but it must not become a Continue every minute forever either.
LIMIT_RETRY_S = 300
LIMIT_MAX_TRIES = 4

# The transcript sweep (`_sweep_transcript_cut_offs`) only adopts cut-offs that
# happened while THIS process was running. Anything older belongs to startup
# recovery, which deliberately arms only the newest window; a sweep that
# ignored the boundary would revive exactly the conversations it skipped. The
# slack covers a cut-off written in the seconds before the window came up.
LIMIT_SWEEP_SLACK_S = 30

# How many consecutive "TUI not ready" watchdog ticks (LIMIT_WATCH_MS apart) a
# latched agent may spend before we stop waiting for a frame and ask for one —
# see TerminalAgent.request_repaint. Three minutes is well past any real TUI
# launch, so a genuinely booting agent is never poked, while an agent whose
# card has never been on screen no longer waits for the user to click it.
LIMIT_REPAINT_AFTER_WAITS = 3

# How long a live Claude latch may stand with the conversation on disk NOT
# ending on a cut-off before `_clear_carried_on_latches` drops it as a repaint
# of history. The record behind a real banner lands within seconds, so ten
# minutes leaves wide margin while the hourglass still goes soon after.
LIMIT_UNCORROBORATED_S = 600

# --- taskbar working-count overlay ---
# `workspaceStatsChanged` fires every couple of seconds PER BUSY AGENT, and each
# push costs a COM round trip plus a fresh HICON, so the recompute is coalesced
# behind a single-shot timer and then edge-guarded on the rendered key. Short
# enough that "everything went quiet" still reaches the taskbar promptly, which
# is half the point of the feature.
TASKBAR_BADGE_MS = 400

# --- deferred ("send later") messages ---
# The countdown is shown to the second, so the tick is a second. It runs ONLY
# while something is actually queued (see `_sync_schedule_timer`), the same way
# a workspace row's spinner stops at zero, so a hive with nothing scheduled
# pays nothing for this feature.
SCHEDULE_TICK_MS = 1000
# How long past its time a message keeps trying before it is given up on as
# MISSED. It is retried rather than dropped because the usual reason for a
# refusal is temporary (the agent is stopped, or its TUI is still booting), and
# it is bounded because a message that lands far from its intended moment is a
# surprise, not a hand-off. The user still sees the missed entry and can send it
# by hand.
SCHEDULE_GIVE_UP_S = 900
# --- waking a sleeping agent to type into it (`_wake_agent`) ---
# Ship finished lanes on an asleep integrator wakes it, then sends the request
# once its resumed conversation sits at a free prompt. A resume boots in a few
# seconds; a long conversation replays through pyte for longer, and a prompt
# that never frees up (a menu left on screen) must not hold the request for
# good. Past the timeout the user is told and nothing is sent.
# The same wait serves a click right after the user's /clear (_wait_to_ship):
# Claude's redraw reads as busy for a few seconds, with no turn running.
SHIP_WAKE_POLL_MS = 500
SHIP_WAKE_TIMEOUT_S = 120
# an integrator's conversation this big is left for a new one before a ship,
# once it fell out of the prompt cache (_stale_for_ship). A new one starts at
# about 88k, so below this there is nothing to win
FRESH_SHIP_TOKENS = 120_000
# Slack past a reset time READ OFF THE SCREEN before acting on it. The account
# does not free up on the exact second its banner named — the clock is printed
# to the minute, the server rounds, and a nudge into a still-shut window costs
# one of the few retries above. The account READING needs no such slack: when
# it reports headroom the window is provably open already.
LIMIT_RESET_GRACE_S = 120
# Once a Claude agent's own clock says its window reopened, the account reading
# gets the last word before anything is typed (`_account_verdict`): a reading
# taken after the reset that still shows a limit out holds the agent, at no
# cost to its retries. But the endpoint 429s and can go quiet for long
# stretches, so waiting for a fresh reading is bounded: this long past the due
# time, the clock alone decides again, exactly as it did before the check.
LIMIT_ACCOUNT_WAIT_S = 600
# The account limits that stop a Claude agent whatever model it runs. A model's
# own weekly limit stops only an agent cut off on that window, so a spent Opus
# week must not hold a Sonnet agent whose session just reopened.
ACCOUNT_WIDE_LIMITS = ("five_hour", "seven_day")
MODEL_LIMIT_OF_WINDOW = {"opus": "seven_day_opus", "sonnet": "seven_day_sonnet"}
# How long past the reset a Claude agent whose OWN auto-continue is armed is
# left to it (`_leave_to_claude`). Claude fires 30 to 90 s after the server's
# reset, and the clock AI Hive reads is that reset printed to the minute, so
# Claude's continuation is due by 150 s past it. AI Hive gives it 5 minutes
# beyond that before sending its own. Typing first is what this prevents: the
# account's cleared edge used to nudge 8 s after the reset, which Claude
# counts as a manual submit, so its own hidden continuation never ran.
CLAUDE_OWN_CONTINUE_S = 150 + 300
# An Esc AI Hive itself sent cancels Claude's timer with the same notice a
# person's Esc does. A cancel notice this soon after one of ours is ours.
APP_ESC_WINDOW_S = 15
# Backstop for a cut-off whose reset time nothing could supply — neither the
# screen nor the usage API. A 5-hour window cannot outlast this, so waiting it
# out is always eventually right, and it guarantees a latch can never become
# permanent for want of a timestamp.
LIMIT_UNKNOWN_WAIT_S = 5 * 3600 + 600
# How far back startup recovery will reach. Sized for the real pattern it
# serves: work started during one day, the limit spent, and the machine not
# touched again until well into the NEXT day. Still finite, so a conversation
# abandoned last week isn't revived just because the app was opened to look at
# something else.
# (There is deliberately NO age bound on startup recovery. One asks the wrong
# question — how OLD a cut-off is — when what decides whether to act is whether
# it was the LAST thing that happened. `limit_ledger.latest_window` answers
# that instead, and a fixed bound had already begun silently skipping real
# cut-offs.)

# Grouped agent types for the creation dialog.
KIND_GROUPS = [
    ("AI agents", [
        ("Claude Code", AgentKind.CLAUDE),
        ("OpenAI (Codex CLI)", AgentKind.OPENAI),
        ("Gemini (agy)", AgentKind.GEMINI),
        ("Grok CLI", AgentKind.GROK),
        ("Muse Code (Meta)", AgentKind.MUSE),
    ]),
    # the user's own shell as a card (app/terminals.py), right under the AIs
    ("Terminals", [
        ("Terminal", AgentKind.TERMINAL),
        ("Terminal (Admin)", AgentKind.TERMINAL_ADMIN),
    ]),
    ("Shells", [
        ("PowerShell", AgentKind.POWERSHELL),
        ("Command Prompt (cmd)", AgentKind.CMD),
    ]),
    ("Scripts", [
        ("Python script", AgentKind.PYTHON_SCRIPT),
        ("Custom command", AgentKind.CUSTOM),
    ]),
]


# A CAP on the width the top bar's extras row may demand of the window, not a
# floor: whatever QAbstractScrollArea asks for is used when it is smaller
# (measured 54px), and this only stops a future style with a chunkier
# scrollbar or frame from quietly raising the whole window's minimum width -
# which is the property the scroll area exists to protect.
_EXTRAS_MIN_W = 120


class _AutoSizingScrollContent(QWidget):
    """A QScrollArea content widget that keeps itself sized to its own
    layout's sizeHint, for a QScrollArea built with `setWidgetResizable(False)`.

    Verified live: Qt does NOT do this automatically for such a widget. A
    usage pill starts hidden and only gains its real (much wider) size once a
    reading arrives; without this, `_extras` stayed frozen at the narrower
    size it happened to have when it was last laid out, and its own QHBoxLayout
    crammed the newly-widened pill into that stale rect, overlapping its
    neighbour (reported live - two usage pills drawing on top of each other).
    Catching `QEvent.LayoutRequest` - the event Qt already sends this widget
    whenever ITS OWN layout invalidates - covers every cause of a size change
    (a pill's reading, a pill closed or reopened, a theme's font swap)
    without having to remember each call site."""

    def event(self, e):
        if e.type() == QEvent.Type.LayoutRequest:
            # The MINIMUM is the belt to `adjustSize`'s braces. Resizing to
            # the sizeHint is a one-shot: anything that sizes this widget
            # afterwards (a scroll area rebuilding its layout, a future caller
            # that means well) can still leave it narrower than the row it
            # holds, and then the pills at its right-hand end are simply cut
            # off by its edge - the shape of the overlap bug this class was
            # written for. `resize()` and `setGeometry()` are both clamped to
            # `minimumWidth`, so pinning it to the row's real width takes that
            # state off the table instead of relying on nobody reaching for
            # it. The WINDOW stays free to be narrower than the row, because
            # the scroll area's own minimum is capped separately (see
            # `_HWheelScrollArea.minimumSizeHint`) and the row just scrolls.
            lay = self.layout()
            if lay is not None:
                self.setMinimumWidth(lay.sizeHint().width())
            self.adjustSize()
            # ...and tell the scroll area, because the area's own sizeHint is
            # a function of THIS widget's (see `_HWheelScrollArea.sizeHint`).
            # Without this the row would keep whatever width the outer layout
            # gave it before the pill arrived and scroll instead of growing.
            host = self.parentWidget()
            while host is not None and not isinstance(host, QScrollArea):
                host = host.parentWidget()
            if host is not None:
                host.updateGeometry()
        return super().event(e)


class _HWheelScrollArea(QScrollArea):
    """A QScrollArea whose ordinary (vertical) mouse wheel scrolls this row
    HORIZONTALLY. There is no vertical scrollbar here - the row is one line
    tall - so the plain wheel gesture would otherwise do nothing at all,
    leaving a 10px scrollbar handle as the ONLY way to reach whatever scrolled
    out of view (reported live as controls simply "disappearing"). Just
    hovering the row and scrolling reaches them instead, no precision
    drag-and-hunt required.

    It also ASKS FOR ITS CONTENT'S FULL WIDTH, which is the whole point of
    putting the row in a scroll area rather than a plain widget and is the one
    thing the first cut of this got wrong. `QAbstractScrollArea.sizeHint()` is
    a SMALL CONSTANT that has nothing to do with what is inside it (measured:
    468px whatever the row's real 1860px content), so with a bare stretch
    holding the layout's slack, EVERY pixel of a wider window went to that
    stretch and this row stayed frozen at 468px - identically on a 1280px
    laptop and a 3440px ultrawide. Reported live on a 1440p monitor as most of
    the top bar's controls simply being gone, behind a permanent scrollbar
    that looked like a stray divider. (The row carried every settings control
    then; it holds only the usage pills and their picker now, which is what
    the Options popup was for - but four pills at their real widths still
    outrun a laptop's spare bar width, so all of this still applies.)

    So `sizeHint` reports the content's natural width and `minimumSizeHint`
    stays small. A QHBoxLayout satisfies size HINTS before handing anything to
    a stretch, so the row now gets its full width whenever the window can
    afford it and the bar's own `addStretch(1)` absorbs the slack, keeping the
    cluster right-aligned exactly as it was before the scroll area existed.
    When the window cannot afford it, the layout shrinks towards minimums -
    the stretch to nothing first, then this row, which grows its scrollbar.
    That is what keeps the WINDOW's minimum width a small constant instead of
    the sum of everything the bar can show."""

    def sizeHint(self):
        hint = super().sizeHint()
        content = self.widget()
        if content is not None:
            hint.setWidth(max(content.sizeHint().width(),
                              content.minimumSizeHint().width()))
        return hint

    def minimumSizeHint(self):
        # deliberately NOT the content's: this is the number that decides how
        # narrow the whole window may be
        hint = super().minimumSizeHint()
        hint.setWidth(min(hint.width(), _EXTRAS_MIN_W))
        return hint

    def wheelEvent(self, event) -> None:
        delta = event.angleDelta().y() or event.angleDelta().x()
        if delta:
            bar = self.horizontalScrollBar()
            bar.setValue(bar.value() - delta)
            event.accept()
        else:
            super().wheelEvent(event)


class PageStack(QStackedWidget):
    """A page stack that gives EVERY workspace a real size, not just the one on
    screen.

    Qt's `QStackedLayout` lays out the CURRENT page only, so a workspace the
    user has not opened yet never gets a geometry: its cards keep
    `TerminalView`'s pre-layout default column count (100), and since the
    launch autostart brings back EVERY workspace's agents, each of those
    children paints its whole resumed conversation at a width its card does
    not have. Nothing downstream can repair that — Claude hard-wraps its own
    text, so re-projecting the raw stream at the real width (what
    `TerminalCard._reproject_on_size` does) cannot re-flow lines the child
    already broke. Opening that workspace a minute later therefore revealed a
    conversation wrapped for a screen that never existed, using a fraction of
    the card's width, with the live tail below it in full width.

    Laying a hidden page out needs Qt to consider it visible, and
    `WA_DontShowOnScreen` grants exactly that without the page ever reaching
    the screen — it is shown and hidden again inside one call, so nothing
    paints and the stack's own idea of which page is current is untouched.
    Debounced, because the trigger is a window drag."""

    LAYOUT_DEBOUNCE_MS = 120

    def __init__(self, parent=None):
        super().__init__(parent)
        self._hidden_layout_timer = QTimer(self)
        self._hidden_layout_timer.setSingleShot(True)
        self._hidden_layout_timer.setInterval(self.LAYOUT_DEBOUNCE_MS)
        self._hidden_layout_timer.timeout.connect(self.layout_hidden_pages)
        self._batching = False      # see layout_batched
        self._layout_owed = False

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._hidden_layout_timer.start()

    @contextlib.contextmanager
    def layout_batched(self):
        """Hidden-page layouts asked for inside the block become one pass,
        run when it ends. A session restore adds its pages one at a time
        (`MainWindow._adopt_existing_model`), and a pass per page went over
        every page added before it."""
        self._batching = True
        self._layout_owed = False
        try:
            yield
        finally:
            self._batching = False
            owed, self._layout_owed = self._layout_owed, False
            if owed:
                self.layout_hidden_pages()

    def layout_pending(self) -> bool:
        """A resize's hidden-page layout is still waiting out its debounce,
        so a hidden card's size is about to change."""
        return self._hidden_layout_timer.isActive() or self._layout_owed

    @perf_section("hidden_layout")
    def layout_hidden_pages(self) -> None:
        """Hand every off-screen page the current page's rect."""
        self._hidden_layout_timer.stop()
        if self._batching:
            self._layout_owed = True
            return
        for i in range(self.count()):
            self.layout_hidden_page(self.widget(i))

    def layout_hidden_page(self, page) -> None:
        """A local edit resizes only its page. Leave any pending stack
        resize armed so the other pages still get their new geometry."""
        if self._batching:
            self._layout_owed = True
            return
        if page is self.currentWidget() or page.isVisible():
            return
        rect = self.contentsRect()
        if rect.isEmpty():
            return          # not laid out yet; the next resize does it
        page.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        page.setGeometry(rect)
        page.show()     # the layout pass never reaches the screen
        page.hide()
        page.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, False)


def usage_sources() -> tuple:
    """Every polled usage readout, and the only place one is declared.

    A NEW PILL GOES HERE: its fetch, the agent providers whose work moves its
    number, and its tracker keys. `usage_poll.UsagePoller` then gives it the
    same cadence, retries, backoff, wake poll, reset poll and grey rule as
    every other pill. `MainWindow.__init__` refuses to build if a key in
    USAGE_TRACKER_KEYS has no source here, so a pill cannot reach the bar
    with no poll behind it.

    The fetches are looked up at call time, so a test that swaps a module's
    `fetch` sees its stub used.

    A switchable provider's pill reads the login new agents start on
    (usage_poll WHICH LOGIN): `fetch` is its main login's, `fetch_on` any
    other's (`accounts.fetch_usage`, the reader the pill menu uses)."""
    from .. import gemini_usage, muse_usage

    def picked(provider):
        return lambda: accounts.active_account(provider).id

    def fetch_on(provider):
        def fetch(acc_id):
            acc = accounts.find_account(provider, acc_id)
            # forgotten since the poll began: no reading, the next poll
            # follows the main login
            return accounts.fetch_usage(acc) if acc is not None else None
        return fetch
    return (
        usage_poll.UsageSource(
            name="claude", fetch=lambda: claude_usage.fetch(),
            agent_providers=("claude",),
            tracker_keys=("claude_five_hour", "claude_weekly"),
            always=True,
            login=picked("claude"), fetch_on=fetch_on("claude")),
        usage_poll.UsageSource(
            name="gemini", fetch=lambda: gemini_usage.fetch(),
            agent_providers=("gemini",),
            tracker_keys=GEMINI_TRACKER_KEYS),
        usage_poll.UsageSource(
            name="codex", fetch=lambda: codex_usage.fetch(),
            agent_providers=("openai",),
            tracker_keys=CODEX_TRACKER_KEYS,
            login=picked("openai"), fetch_on=fetch_on("openai")),
        usage_poll.UsageSource(
            name="grok", fetch=lambda: grok_usage.fetch(renew=True),
            agent_providers=("grok",),
            tracker_keys=GROK_TRACKER_KEYS,
            login=picked("grok"), fetch_on=fetch_on("grok")),
        usage_poll.UsageSource(
            name="muse", fetch=lambda: muse_usage.fetch(),
            agent_providers=("muse",),
            tracker_keys=MUSE_TRACKER_KEYS,
            login=picked("muse"), fetch_on=fetch_on("muse")),
    )


class _FontComboBox(DropDownComboBox):
    """The Terminal font dropdown. `stepping` is True while the wheel or a
    key on the closed box changes the pick, which QComboBox does for every
    enabled item, "Load a custom font..." included. A key in the open list
    goes to the list, not here, so a pick made there never counts as a
    step."""

    stepping = False

    def wheelEvent(self, event) -> None:
        self.stepping = True
        try:
            super().wheelEvent(event)
        finally:
            self.stepping = False

    def keyPressEvent(self, event) -> None:
        self.stepping = True
        try:
            super().keyPressEvent(event)
        finally:
            self.stepping = False


class TopBar(QFrame):
    sidebarToggleClicked = Signal()
    globalFontDelta = Signal(int)
    themeChanged = Signal(str)   # theme id
    terminalFontChanged = Signal(str)   # ui_theme.terminal_fonts() id
    customFontRequested = Signal()      # the "Load a custom font" item
    letterSpacingDelta = Signal(int)    # -1 / +1 px between letters
    soundToggled = Signal(bool)  # question chime enabled/muted
    replySoundToggled = Signal(bool)  # reply-finished chime enabled/muted
    # the chime rows' note-button menu, each carrying the chime kind
    # (chime.QUESTION / chime.REPLY). TopBar only asks; MainWindow opens the
    # file dialog, copies the file and persists it.
    chimeSoundChooseRequested = Signal(str)
    chimeSoundResetRequested = Signal(str)
    chimePreviewRequested = Signal(str)
    # show/hide ONE usage readout: (tracker key, wanted). One signal for both
    # affordances - the X on a pill and the + menu - so the two controls of the
    # same preference can never disagree.
    usageTrackerToggled = Signal(str, bool)
    # should Claude agents run the classic renderer, so their scrollback (and
    # therefore the terminal scrollbar and its prompt milestones) is ours?
    terminalScrollbackToggled = Signal(bool)
    taskbarBadgeToggled = Signal(bool)     # show/hide the taskbar count overlay
    usageLeftToggled = Signal(bool)        # usage pills say "% left", not "% used"
    usageCompactToggled = Signal(bool)     # short usage pills, number in the ring
    replyStampsToggled = Signal(bool)      # date/time under each finished reply
    cacheMarksToggled = Signal(bool)       # prompt cache icon on Claude cards
    tooltipsToggled = Signal(bool)         # hover tooltips, app-wide
    boldWordStartsToggled = Signal(bool)   # first half of each word in bold
    wordStrengthDelta = Signal(int)        # -1 / +1 Contrast level
    # install newer Claude Code / agy CLIs at the NEXT startup, before any
    # agent launches (the only moment those binaries are not locked)
    autoUpdateToggled = Signal(bool)
    # "Update AI Hive in the background": the hourly check that installs a
    # newer AI Hive while the app runs (MainWindow.start_app_update_checks)
    appAutoUpdateToggled = Signal(bool)
    workspaceAutoSyncToggled = Signal(bool)
    # "Keep the PC awake": no idle sleep, dark screen or lock while AI Hive
    # runs (MainWindow._apply_keep_awake, app/keep_awake.py)
    keepAwakeToggled = Signal(bool)
    # "Lanes in every workspace": does every new agent start with Own lane
    agentLanesToggled = Signal(bool)
    githubTestsToggled = Signal(bool)
    # "Confirm Ship finished lanes": ask before typing the request (True)
    shipConfirmToggled = Signal(bool)
    # "Confirm Close merged agents": ask before closing them (True)
    closeMergedConfirmToggled = Signal(bool)
    # Free up RAM: "Sleep inactive agents", its hours, and "Sleep inactive
    # at startup" (MainWindow._sleep_tick, autostart_active_workspace)
    sleepIdleToggled = Signal(bool)
    sleepHoursChanged = Signal(int)
    sleepAtStartupToggled = Signal(bool)
    # the down-arrow button: open the Updates panel (the install-method control
    # and the startup-check checkbox live there, so the bar gains no button)
    updatesPanelRequested = Signal()
    autoContinueToggled = Signal(bool)     # resume cut-off agents at the reset
    startupRecoveryToggled = Signal(bool)  # recover cut-off agents on startup
    usageRefreshRequested = Signal()       # user clicked the readout
    # user right-clicked a readout: (its tracker key, global QPoint)
    usageAccountMenuRequested = Signal(str, object)
    searchClicked = Signal()               # search the conversations
    eventLogClicked = Signal()             # open the event log window
    savedPromptsClicked = Signal()         # open the Saved prompts window
    fullscreenToggled = Signal()           # the Options switch twin of F11
    appUpdateClicked = Signal()            # check for / show an AI Hive update
    shortcutsHelpRequested = Signal()      # Options > Help > Keyboard shortcuts
    accountsRequested = Signal()           # Options > Agents > Accounts

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("TopBar")
        self.setFixedHeight(42)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 0, 8, 0)
        lay.setSpacing(8)

        self.toggle_btn = SidebarToggleButton(self)
        self.toggle_btn.setObjectName("SidebarToggle")
        self.toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.toggle_btn.clicked.connect(self.sidebarToggleClicked)

        self._logo = LogoRoundel(self)  # gilt roundel in illuminated themes, ⬡ else
        self._logo.setObjectName("Logo")
        self._name = QLabel("AI Hive", self)
        self._name.setObjectName("AppName")
        self._version = QLabel(f"v{__version__}", self)
        self._version.setObjectName("VersionBadge")
        self.app_update_btn = RefreshGlyphButton(self)
        self.app_update_btn.setObjectName("AppUpdateBtn")
        self.app_update_btn.setAccessibleName("Check for AI Hive updates")
        # as tall as the 42px bar allows while keeping 4px clear above and
        # below, so the hover frame never touches the bar's gilt bottom rule
        self.app_update_btn.setFixedHeight(self.APP_UPDATE_BTN_SIDE)
        self.app_update_btn.setMinimumWidth(self.APP_UPDATE_BTN_SIDE)
        self.app_update_btn.clicked.connect(self.appUpdateClicked)
        self.set_app_update_state()

        def font_btn(text, tip, delta):
            b = QToolButton(self)
            b.setText(text)
            b.setToolTip(tip)
            b.setObjectName("GlobalFontBtn")
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda: self.globalFontDelta.emit(delta))
            return b

        self.font_dec_btn = font_btn("A−", "Decrease font size (all agents)",
                                     -1)
        self.font_inc_btn = font_btn("A+", "Increase font size (all agents)", +1)

        # "Terminal font" and "Letter spacing": the agent terminals' family
        # and the extra px between their letters, for every agent at once.
        # A per-agent font size stays that agent's own.
        self.terminal_font_select = _FontComboBox(self)
        self.terminal_font_select.setObjectName("TerminalFontSelect")
        self.terminal_font_select.setCursor(Qt.CursorShape.PointingHandCursor)
        self.terminal_font_select.setToolTip(
            "The font of the agent terminals. Default keeps Consolas, as "
            "before. Theme font uses the skin's own terminal font, Share "
            "Tech Mono in Adeptus Mechanicus. OpenDyslexic Mono is drawn "
            "for dyslexic readers, Atkinson Hyperlegible Mono for low vision. "
            "Load a custom font adds your own .ttf, .otf or .ttc file.")
        self._font_pick = ui_theme.TERMINAL_FONT
        self.fill_terminal_fonts()
        self.terminal_font_select.currentIndexChanged.connect(
            self._on_terminal_font_picked)

        def step_btn(text, tip, signal, delta):
            b = QToolButton(self)
            b.setText(text)
            b.setToolTip(tip)
            b.setObjectName("GlobalFontBtn")
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda: signal.emit(delta))
            return b

        self.letter_dec_btn = step_btn(
            "−", "Less space between letters", self.letterSpacingDelta, -1)
        self.letter_inc_btn = step_btn(
            "+", "More space between letters", self.letterSpacingDelta, +1)
        self.letter_px_label = QLabel(self)
        self.letter_px_label.setObjectName("OptionsRowLabel")
        self.letter_px_label.setToolTip(
            "Extra space between the letters in the agent terminals, 0 to "
            f"{ui_theme.MAX_LETTER_PX} px. Wider spacing helps some dyslexic "
            "readers.")
        self.set_letter_spacing(ui_theme.TERMINAL_LETTER_PX)

        # Every switch below is one row of the Options panel: a plain-words
        # label (icon + name) on the left, an actual track-and-thumb
        # `ToggleSwitch` on the right — green/slid-right when armed, grey/
        # slid-left when off. This replaced a whole-row button carrying an
        # LED glyph in its own text: it read as a clickable link rather than
        # a switch (reported live), and a real switch says on/off in a shape
        # everyone already recognizes without reading the row at all.
        # `ToggleSwitch` mirrors `QAbstractButton`'s API (`isChecked`,
        # `setChecked`, `click`, `clicked`), so every caller below is
        # unchanged beyond the type.

        def toggle_label(icon: str) -> OptionLabel:
            # the caption text is set by each row's `_refresh_*`
            return OptionLabel(icon, "", self)

        # notification-chime mute toggle: rings when an agent raises "?"
        # (settles on a question). The bell glyph carries the state too.
        self._sound_on = True
        self.sound_label = toggle_label(op.ICON_BELL)
        self.sound_btn = ToggleSwitch(self)
        self.sound_btn.clicked.connect(self._on_sound_clicked)
        self._refresh_sound_btn()

        # reply-finished chime: the second, rising-then-held sound, for "an
        # agent finished what you asked". OFF by default, since a busy hive
        # finishes replies far more often than it asks questions.
        self._reply_sound_on = False
        self.reply_sound_label = toggle_label(op.ICON_BELL)
        self.reply_sound_btn = ToggleSwitch(self)
        self.reply_sound_btn.clicked.connect(self._on_reply_sound_clicked)
        self._refresh_reply_sound_btn()

        # ...and a note button beside each of those two switches, for picking
        # the user's own sound. The file name behind each (empty = built-in)
        # is only for the tooltips; MainWindow owns the real path.
        self._custom_sound_names = {chime.QUESTION: "", chime.REPLY: ""}
        self.chime_sound_btns = {}
        for kind in chime.KINDS:
            btn = QToolButton(self)
            btn.setObjectName("OptionsAction")
            btn.setProperty("compact", True)
            btn.setFixedHeight(18)
            btn.setText("♪")
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(
                lambda _c=False, k=kind: self._open_chime_sound_menu(k))
            self.chime_sound_btns[kind] = btn
        self._refresh_chime_sound_btns()

        # taskbar working-count overlay toggle. Sits next to the chime because
        # both are the same kind of thing: a signal that reaches the user when
        # the window is NOT the one they are looking at.
        self._taskbar_badge = True
        self.taskbar_label = toggle_label(op.ICON_TASKBAR)
        self.taskbar_btn = ToggleSwitch(self)
        self.taskbar_btn.clicked.connect(self._on_taskbar_clicked)
        self._refresh_taskbar_btn()

        # startup CLI auto-update. Default OFF and one click to arm, like the
        # two recovery switches: it mutates installed software unattended, so
        # it is the user's decision, made once and persisted.
        self._auto_update = False
        self._install_state = ""
        self.auto_update_label = toggle_label(op.ICON_DOWNLOAD)
        self.auto_update_btn = ToggleSwitch(self)
        self.auto_update_btn.clicked.connect(self._on_auto_update_clicked)
        self._refresh_auto_update_btn()

        # AI Hive's own background update. Default ON: the launch stopped
        # pulling from GitHub, so this is what keeps a clone current, and it
        # never runs before the window is up.
        self._app_auto_update = True
        self.app_auto_update_label = toggle_label(op.ICON_UPDATE)
        self.app_auto_update_btn = ToggleSwitch(self)
        self.app_auto_update_btn.clicked.connect(
            self._on_app_auto_update_clicked)
        self._refresh_app_auto_update_btn()

        # "Sync workspaces with GitHub at launch". Default OFF: it moves the
        # user's project folders forward unattended, so the user arms it.
        self._workspace_auto_sync = False
        self.workspace_auto_sync_label = toggle_label(op.ICON_SYNC)
        self.workspace_auto_sync_btn = ToggleSwitch(self)
        self.workspace_auto_sync_btn.clicked.connect(
            self._on_workspace_auto_sync_clicked)
        self._refresh_workspace_auto_sync_btn()

        # "Keep the PC awake". Default OFF: it changes how the whole machine
        # behaves, so the user arms it.
        self._keep_awake = False
        self.keep_awake_label = toggle_label(op.ICON_COFFEE)
        self.keep_awake_btn = ToggleSwitch(self)
        self.keep_awake_btn.clicked.connect(self._on_keep_awake_clicked)
        self._refresh_keep_awake_btn()

        # "Lanes in every workspace". Default OFF: armed, it ticks "Own lane" for every new
        # Claude agent in every git workspace, so it is the user's decision,
        # made once and persisted. Each workspace has its own toggle too.
        self._agent_lanes = False
        self.agent_lanes_label = toggle_label(op.ICON_BRANCH)
        self.agent_lanes_btn = ToggleSwitch(self)
        self.agent_lanes_btn.clicked.connect(self._on_agent_lanes_clicked)
        self._refresh_agent_lanes_btn()

        # "GitHub tests in every workspace" (app/github_tests.py). Default
        # OFF: it puts unfinished work on GitHub.
        self._github_tests = False
        self.github_tests_label = toggle_label(op.ICON_CLOUD)
        self.github_tests_btn = ToggleSwitch(self)
        self.github_tests_btn.clicked.connect(self._on_github_tests_clicked)
        self.set_github_tests(False)

        # "Confirm Ship finished lanes". Default ON. The dialog's "Don't ask
        # again" turns it off, and this switch is the way back.
        self._ship_confirm = True
        self.ship_confirm_label = toggle_label(op.ICON_SHIP)
        self.ship_confirm_btn = ToggleSwitch(self)
        self.ship_confirm_btn.clicked.connect(self._on_ship_confirm_clicked)
        self._refresh_ship_confirm_btn()

        # "Confirm Close merged agents": the same shape, its own switch, so
        # trusting one chip item never switches the other's dialog off.
        self._close_merged_confirm = True
        self.close_merged_confirm_label = toggle_label(op.ICON_CLOSE)
        self.close_merged_confirm_btn = ToggleSwitch(self)
        self.close_merged_confirm_btn.clicked.connect(
            self._on_close_merged_confirm_clicked)
        self._refresh_close_merged_confirm_btn()

        # Free up RAM. "Sleep inactive agents" stops an agent that has been
        # idle for the hours below, and its card resumes the conversation
        # on a click. Default OFF: it stops processes the user started.
        # "Sleep inactive at startup" only means something while the
        # first is on, so it and the hours show only then.
        self._sleep_idle = False
        self._sleep_hours = SLEEP_HOURS_DEFAULT
        self._sleep_at_startup = True
        self.sleep_idle_label = toggle_label(op.ICON_MOON)
        self.sleep_idle_btn = ToggleSwitch(self)
        self.sleep_idle_btn.clicked.connect(self._on_sleep_idle_clicked)

        def hours_btn(text, tip, delta):
            b = QToolButton(self)
            b.setText(text)
            b.setToolTip(tip)
            b.setObjectName("GlobalFontBtn")
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda: self._step_sleep_hours(delta))
            return b

        self.sleep_hours_dec_btn = hours_btn(
            "−", "Put agents to sleep sooner", -1)
        self.sleep_hours_inc_btn = hours_btn(
            "+", "Let agents stay idle longer before they sleep", +1)
        self.sleep_hours_label = QLabel(self)
        self.sleep_hours_label.setObjectName("OptionsRowLabel")
        self.sleep_hours_label.setToolTip(
            "Hours without activity before an agent is put to sleep, 1 to "
            f"{SLEEP_HOURS_MAX}. Activity is a reply it prints, a key you "
            "type into it, or a start. Looking at an agent is not.")
        self.sleep_startup_label = toggle_label(op.ICON_LOCK)
        self.sleep_startup_btn = ToggleSwitch(self)
        self.sleep_startup_btn.clicked.connect(
            self._on_sleep_startup_clicked)
        self._refresh_sleep_btns()

        # The everything-about-updates door. Separate from the switch above
        # because the two do different things: one arms the startup gate, the
        # other opens the install-method control. Its tooltip names the
        # detected install method (`note_install_state`), and the Updates
        # panel behind it states it in full.
        self.updates_manage_btn = QToolButton(self)
        self.updates_manage_btn.setObjectName("OptionsAction")
        self.updates_manage_btn.setText("Manage...")
        self._refresh_updates_manage_tip()
        self.updates_manage_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.updates_manage_btn.clicked.connect(self.updatesPanelRequested)

        # ...and the quiet report from the LAST gated startup. Hidden unless
        # something needs saying (an update that could not apply), never a
        # chime: it answers "why am I still seeing the update banner?" without
        # interrupting, the same principle as the usage badge's can't-read pill.
        # It lives inside the panel, so `note_update_pending` also lights the
        # Options button: a warning nobody can see is not a warning.
        self.update_pill = QLabel("", self)
        self.update_pill.setObjectName("UpdatePill")
        self.update_pill.setVisible(False)

        # The usage readouts: "21% used, resets in 1h20m at 14:49". All
        # start hidden and EMPTY - no cached figure is ever painted (see
        # `MainWindow.start_usage_polling`), so a pill appears when polling puts
        # it into its loading state and stays only while it has something to
        # say and the user wants it.
        self.usage_badge = PlanUsageBadge(self, window="five_hour")
        self.usage_weekly_badge = PlanUsageBadge(self, window="weekly")
        self._scrollback_wanted = True  # AI Hive owns the terminal scrollback

        # Gemini rate-limit usage readout (5-hour limit and weekly limit pills)
        from .gemini_usage_badge import GeminiUsageBadge
        self.gemini_badge = GeminiUsageBadge(self, window="five_hour")
        self.gemini_weekly_badge = GeminiUsageBadge(self, window="weekly")
        from .codex_usage_badge import CodexUsageBadge
        self.codex_badge = CodexUsageBadge(self)
        self.codex_secondary_badge = CodexUsageBadge(self, secondary=True)
        from .grok_usage_badge import GrokUsageBadge
        self.grok_badge = GrokUsageBadge(self)
        self.grok_secondary_badge = GrokUsageBadge(self, secondary=True)
        from .muse_usage_badge import MuseUsageBadge
        self.muse_badge = MuseUsageBadge(self)
        self.muse_secondary_badge = MuseUsageBadge(self, secondary=True)

        self._usage_pills = {
            "claude_five_hour": self.usage_badge,
            "claude_weekly": self.usage_weekly_badge,
            "gemini_five_hour": self.gemini_badge,
            "gemini_weekly": self.gemini_weekly_badge,
            "codex_five_hour": self.codex_badge,
            "codex_secondary": self.codex_secondary_badge,
            "grok_primary": self.grok_badge,
            "grok_secondary": self.grok_secondary_badge,
            "muse_primary": self.muse_badge,
            "muse_secondary": self.muse_secondary_badge,
        }
        self._trackers = dict(DEFAULT_USAGE_TRACKERS)
        # "Show usage left": every pill states what remains instead of what
        # is spent. Default OFF, the wording the pills always had.
        self._usage_left = False
        self.usage_left_label = toggle_label(op.ICON_PIE)
        self.usage_left_btn = ToggleSwitch(self)
        self.usage_left_btn.clicked.connect(self._on_usage_left_clicked)
        self._refresh_usage_left_btn()
        # "Compact usage pills": percent in the ring, window and countdown
        # beside it, for a bar too narrow for the sentences. Default OFF.
        self._usage_compact = False
        self.usage_compact_label = toggle_label(op.ICON_SHRINK)
        self.usage_compact_btn = ToggleSwitch(self)
        self.usage_compact_btn.clicked.connect(self._on_usage_compact_clicked)
        self._refresh_usage_compact_btn()
        # "Reply times": the date and time each finished reply is stamped with,
        # drawn inside every terminal. Default ON, the way it has always been.
        self._reply_stamps = True
        self.reply_stamps_label = toggle_label(op.ICON_CLOCK)
        self.reply_stamps_btn = ToggleSwitch(self)
        self.reply_stamps_btn.clicked.connect(self._on_reply_stamps_clicked)
        self._refresh_reply_stamps_btn()
        # "Cache status": the icon beside a Claude card's context badge that
        # says whether the conversation is still cached. Default ON.
        self._cache_marks = True
        self.cache_marks_label = toggle_label(op.ICON_BOX)
        self.cache_marks_btn = ToggleSwitch(self)
        self.cache_marks_btn.clicked.connect(self._on_cache_marks_clicked)
        self._refresh_cache_marks_btn()
        # "Fullscreen": the same toggle as F11, for whoever looks for it in
        # the menu. MainWindow's FullscreenController reflects its state.
        self._fullscreen = False
        self.fullscreen_label = toggle_label(op.ICON_FULLSCREEN)
        self.fullscreen_btn = ToggleSwitch(self)
        self.fullscreen_btn.clicked.connect(self._on_fullscreen_clicked)
        self._refresh_fullscreen_btn()
        # "Tooltips": the hover explanations on nearly every control. Default
        # ON. The switch is read by `app.tooltips`, which every tooltip goes
        # through, so one flag silences all of them.
        self._tooltips = True
        self.tooltips_label = toggle_label(op.ICON_MESSAGE)
        self.tooltips_btn = ToggleSwitch(self)
        self.tooltips_btn.clicked.connect(self._on_tooltips_clicked)
        self._refresh_tooltips_btn()
        # "Bionic reading": every terminal draws the first half of each
        # prose word in bold (TerminalView._word_starts_enabled). Default
        # OFF, an opt-in comfort setting.
        self._bold_word_starts = False
        self.bold_word_starts_label = toggle_label(op.ICON_BOOK)
        self.bold_word_starts_btn = ToggleSwitch(self)
        self.bold_word_starts_btn.clicked.connect(
            self._on_bold_word_starts_clicked)
        self._refresh_bold_word_starts_btn()
        # "Contrast": how far the bold start of each word stands out from
        # the rest of it, 1 to len(WORD_STRENGTHS). The row shows only while
        # Bionic reading is on. MainWindow keeps a level per terminal font,
        # since every font's Bold sits at its own distance from Regular.

        self.word_strength_dec_btn = step_btn(
            "−", "Less contrast between the bold start and the rest of "
            "each word", self.wordStrengthDelta, -1)
        self.word_strength_inc_btn = step_btn(
            "+", "More contrast between the bold start and the rest of "
            "each word", self.wordStrengthDelta, +1)
        self.word_strength_label = QLabel(self)
        self.word_strength_label.setObjectName("OptionsRowLabel")
        self.word_strength_label.setToolTip(
            "How far the bold start of each word stands out from the rest "
            f"of it, 1 to {len(WORD_STRENGTHS)}. 1 is the font's plain "
            "bold. Higher levels thicken the start and fade the rest. "
            "Each terminal font keeps its own level.")
        self.set_word_strength(DEFAULT_WORD_STRENGTH)
        for key, pill in self._usage_pills.items():
            pill.setVisible(False)
            pill.refreshRequested.connect(self.usageRefreshRequested)
            pill.accountMenuRequested.connect(
                lambda pos, k=key: self.usageAccountMenuRequested.emit(k, pos))
            pill.closeRequested.connect(
                lambda k=key: self.usageTrackerToggled.emit(k, False))

        # The pill picker, immediately RIGHT of the readouts it governs. It is
        # the ONLY way back once a pill has been closed, so it is never hidden:
        # not by a missing reading, not by every tracker being off, and (unlike
        # the two recovery switches) not by `set_recovery_available` either - a
        # machine with no Claude login still has Gemini pills to manage.
        self.usage_add_btn = PlusButton(self)
        self.usage_add_btn.setObjectName("UsageTrackerAdd")
        self.usage_add_btn.setText("+")
        self.usage_add_btn.setToolTip("Choose which usage readouts to show")
        # square, at the height its old padded pill had, so the row does not
        # shift; the QSS drops the side padding that made it wide
        self.usage_add_btn.setFixedSize(self.USAGE_ADD_BTN_SIDE,
                                        self.USAGE_ADD_BTN_SIDE)
        self.usage_add_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.usage_add_btn.clicked.connect(self._open_tracker_menu)

        # The two auto-recovery switches. Both act on agents the plan limit cut
        # off; they differ only in WHEN the cut-off is discovered - on opening
        # the app, or while it runs. They decide whether unattended work
        # resumes, which is why "will my work resume by itself?" has to be
        # answerable at a glance from the switch alone, not a border colour.
        self._startup_recovery = True
        self._auto_continue = True
        self.recover_label = toggle_label(op.ICON_POWER)
        self.recover_btn = ToggleSwitch(self)
        self.recover_btn.clicked.connect(self._on_recover_clicked)
        self.resume_label = toggle_label(op.ICON_REFRESH)
        self.resume_btn = ToggleSwitch(self)
        self.resume_btn.clicked.connect(self._on_resume_clicked)
        self._refresh_recovery_btns()

        # skin selector (Winamp-style): swaps the whole chrome palette live
        self.theme_select = DropDownComboBox(self)
        self.theme_select.setObjectName("ThemeSelect")
        self.theme_select.setToolTip("Theme")
        self.theme_select.setCursor(Qt.CursorShape.PointingHandCursor)
        for tid, theme in ui_theme.THEMES.items():
            self.theme_select.addItem(theme.name, tid)
        self.theme_select.currentIndexChanged.connect(
            lambda _i: self.themeChanged.emit(self.theme_select.currentData()))

        # ---- the Options panel -------------------------------------------
        # Every setting that used to compete for room on the bar, stacked with
        # a label each. `TopBar` still constructs and drives all of these; the
        # panel supplies only the rows (see options_panel.py).
        self.options_panel = OptionsPanel(self)
        self.options_panel.add_section("Automation")
        self.options_panel.add_switch_row(self.recover_label, self.recover_btn)
        self.options_panel.add_switch_row(self.resume_label, self.resume_btn)
        self.options_panel.add_switch_row(self.keep_awake_label,
                                          self.keep_awake_btn)
        self.options_panel.add_switch_row(
            self.sound_label, self.sound_btn,
            self.chime_sound_btns[chime.QUESTION])
        self.options_panel.add_switch_row(
            self.reply_sound_label, self.reply_sound_btn,
            self.chime_sound_btns[chime.REPLY])
        self.options_panel.add_switch_row(self.usage_left_label,
                                          self.usage_left_btn)
        self.options_panel.add_switch_row(self.usage_compact_label,
                                          self.usage_compact_btn)
        self.options_panel.add_switch_row(self.taskbar_label, self.taskbar_btn)
        self.options_panel.add_switch_row(self.app_auto_update_label,
                                          self.app_auto_update_btn)
        self.options_panel.add_switch_row(self.workspace_auto_sync_label,
                                          self.workspace_auto_sync_btn)
        self.options_panel.add_switch_row(self.auto_update_label,
                                          self.auto_update_btn)
        self.options_panel.add_row("", self.update_pill,
                                   self.updates_manage_btn)
        self.options_panel.add_separator()
        self.options_panel.add_section("Agents")
        self.options_panel.add_switch_row(self.agent_lanes_label,
                                          self.agent_lanes_btn)
        self.options_panel.add_switch_row(self.github_tests_label,
                                          self.github_tests_btn)
        self.options_panel.add_switch_row(self.ship_confirm_label,
                                          self.ship_confirm_btn)
        self.options_panel.add_switch_row(self.close_merged_confirm_label,
                                          self.close_merged_confirm_btn)
        self.accounts_btn = QToolButton(self)
        self.accounts_btn.setObjectName("OptionsAction")
        self.accounts_btn.setText("Manage...")
        self.accounts_btn.setToolTip(
            "Which AI CLIs are installed and signed in, and more than one "
            "login per provider to switch agents between")
        self.accounts_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.accounts_btn.clicked.connect(self.accountsRequested)
        self.options_panel.add_row("Accounts and Integrations",
                                   self.accounts_btn)
        # the right column: about as tall as the left with every row shown
        self.options_panel.add_column()
        self.options_panel.add_section("Free up RAM")
        self.options_panel.add_switch_row(self.sleep_idle_label,
                                          self.sleep_idle_btn)
        self._sleep_hours_row = self.options_panel.add_row(
            "Asleep after", self.sleep_hours_dec_btn,
            self.sleep_hours_label, self.sleep_hours_inc_btn)
        self._sleep_startup_row = self.options_panel.add_switch_row(
            self.sleep_startup_label, self.sleep_startup_btn)
        self._refresh_sleep_rows()
        self.options_panel.add_separator()
        self.options_panel.add_section("Appearance")
        self.options_panel.add_switch_row(self.fullscreen_label,
                                          self.fullscreen_btn)
        self.options_panel.add_switch_row(self.reply_stamps_label,
                                          self.reply_stamps_btn)
        self.options_panel.add_switch_row(self.cache_marks_label,
                                          self.cache_marks_btn)
        self.options_panel.add_switch_row(self.tooltips_label,
                                          self.tooltips_btn)
        self.options_panel.add_switch_row(self.bold_word_starts_label,
                                          self.bold_word_starts_btn)
        self._word_strength_row = self.options_panel.add_row(
            "Contrast", self.word_strength_dec_btn,
            self.word_strength_label, self.word_strength_inc_btn)
        self._refresh_word_strength_row()
        self.options_panel.add_row("Theme", self.theme_select)
        self.options_panel.add_row("Font size", self.font_dec_btn,
                                   self.font_inc_btn)
        self.options_panel.add_row("Terminal font", self.terminal_font_select)
        self.options_panel.add_row("Letter spacing", self.letter_dec_btn,
                                   self.letter_px_label, self.letter_inc_btn)
        self.options_panel.add_separator()
        self.options_panel.add_section("Help")
        self.shortcuts_btn = QToolButton(self)
        self.shortcuts_btn.setObjectName("OptionsAction")
        self.shortcuts_btn.setText("Show...")
        self.shortcuts_btn.setToolTip("Every keyboard shortcut AI Hive has")
        self.shortcuts_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.shortcuts_btn.clicked.connect(self.shortcutsHelpRequested)
        self.options_panel.add_row("Keyboard shortcuts", self.shortcuts_btn)

        self.options_btn = QToolButton(self)
        self.options_btn.setObjectName("OptionsBtn")
        # deliberately NOT the hamburger: it reads as "menu", and the far-left
        # `toggle_btn` once wore it for the sidebar. A gear says settings.
        self.options_btn.setText("⚙ Options")
        self.options_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.options_btn.clicked.connect(self._open_options)
        self._refresh_options_btn()

        self.search_btn = IconToolButton("search", self, text_height=True)
        self.search_btn.setObjectName("ConversationSearchBtn")
        self.search_btn.setToolTip("Search conversations (Ctrl+Shift+F)")
        self.search_btn.setAccessibleName("Search conversations")
        self.search_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.search_btn.clicked.connect(self.searchClicked)

        # the event log: every agent's prompts, questions, replies and limit
        # cut-offs across all workspaces. It counts the questions nobody has
        # answered yet, so a "?" in a workspace you are not looking at still
        # shows up here.
        self.log_btn = QToolButton(self)
        self.log_btn.setObjectName("EventLogBtn")
        self.log_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.log_btn.clicked.connect(self.eventLogClicked)
        self.set_log_attention(0)
        # saved prompts go to agents in any workspace, so their button sits
        # on the bar too
        self.prompts_btn = QToolButton(self)
        self.prompts_btn.setObjectName("PromptsBtn")
        self.prompts_btn.setText("\u270e Prompts")
        self.prompts_btn.setToolTip(
            "Saved prompts: messages you reuse, for one agent or several "
            "(Ctrl+Shift+P)")
        self.prompts_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.prompts_btn.clicked.connect(self.savedPromptsClicked)

        # The usage readouts are the one thing left on the bar that keeps
        # changing and is worth glancing at, so they stay - inside a scroll
        # area, because the pills at their real widths still outrun a laptop's
        # spare bar width. `QAbstractScrollArea.minimumSizeHint()` is a small
        # constant regardless of what is inside it (unlike a plain
        # QWidget-with-layout, whose minimum is the sum of every child's own
        # minimum), so the WINDOW is free to shrink; the row just grows a thin
        # horizontal scrollbar instead of forcing the window wider. Nothing is
        # reparented out of the visible tree: an earlier overflow popup did
        # that and both crashed (a QWidgetAction deletes its widget once
        # released from a menu) and broke every `pill.isVisible()` check in the
        # smoke suite. The Options panel sidesteps that trap by holding its
        # widgets permanently rather than borrowing them per click.
        self._extras = _AutoSizingScrollContent(self)
        self._extras.setObjectName("TopBarExtras")
        extras_lay = QHBoxLayout(self._extras)
        extras_lay.setContentsMargins(0, 0, 0, 0)
        extras_lay.setSpacing(8)
        # The pills and their picker are ONE group and sit on the layout's own
        # spacing with nothing added between them, which reads as one readout
        # with a control rather than unrelated widgets.
        extras_lay.addWidget(self.usage_badge)
        extras_lay.addWidget(self.usage_weekly_badge)
        extras_lay.addWidget(self.gemini_badge)
        extras_lay.addWidget(self.gemini_weekly_badge)
        extras_lay.addWidget(self.codex_badge)
        extras_lay.addWidget(self.codex_secondary_badge)
        extras_lay.addWidget(self.grok_badge)
        extras_lay.addWidget(self.grok_secondary_badge)
        extras_lay.addWidget(self.muse_badge)
        extras_lay.addWidget(self.muse_secondary_badge)
        extras_lay.addWidget(self.usage_add_btn)

        self._extras_scroll = _HWheelScrollArea(self)
        self._extras_scroll.setObjectName("TopBarExtrasScroll")
        self._extras_scroll.setWidget(self._extras)
        self._extras_scroll.setWidgetResizable(False)
        self._extras_scroll.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        self._extras_scroll.setFixedHeight(42)
        self._extras_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._extras_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._extras_scroll.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        # Transparent so it reads as part of the bar, not a separate panel.
        # Scoped by object name rather than left selector-less so it cannot
        # reach the row's own scrollbar as this grows; the themed groove and
        # handle come from `build_qss` and the row must not fight them.
        self._extras_scroll.setStyleSheet(
            "#TopBarExtrasScroll { background: transparent; border: none; }")
        self._extras_scroll.viewport().setStyleSheet("background: transparent;")

        lay.addWidget(self.toggle_btn)
        lay.addWidget(self._logo)
        lay.addWidget(self._name)
        lay.addWidget(self._version)
        lay.addWidget(self.app_update_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        lay.addSpacing(12)
        # A bare stretch keeps the identity block left-anchored and the extras
        # row does NOT get one, which only works because
        # `_HWheelScrollArea.sizeHint()` reports the row's real content width:
        # a QHBoxLayout satisfies size hints first and only then hands the
        # leftover to the stretch, so the row gets every pill it can afford
        # and the stretch absorbs what remains. Giving the stretch to the row
        # instead would left-anchor the whole cluster against the identity
        # block and leave the gap on the right, beside Options.
        lay.addStretch(1)
        lay.addWidget(self._extras_scroll)
        lay.addSpacing(8)
        lay.addWidget(self.prompts_btn)
        lay.addWidget(self.search_btn)
        lay.addWidget(self.log_btn)
        lay.addWidget(self.options_btn)

    def _open_options(self) -> None:
        self.options_panel.toggle_under(self.options_btn)

    def set_identity_visible(self, visible: bool) -> None:
        """Show or hide the left block: sidebar toggle, logo, name, version and the
        update button. F11 hides it while the bar floats in fullscreen."""
        for w in (self.toggle_btn, self._logo, self._name, self._version,
                  self.app_update_btn):
            w.setVisible(visible)

    APP_UPDATE_BTN_SIDE = 34
    USAGE_ADD_BTN_SIDE = 26
    APP_UPDATE_IDLE_TIP = "Check GitHub for a newer AI Hive"

    def set_app_update_state(self, text: str = "", tooltip: str = "",
                             attention: bool = False,
                             interactive: bool = True) -> None:
        """The button beside the version badge. No arguments is the idle
        refresh glyph (painted by `RefreshGlyphButton` when the text is
        empty); anything else is what the last check found. A
        non-interactive state is a notice, not a control: disabled, no hand
        cursor, and only the tooltip the caller passes."""
        btn = self.app_update_btn
        idle = not text
        btn.setText(text)
        btn.setToolTip(tooltip or (self.APP_UPDATE_IDLE_TIP if idle else ""))
        btn.setProperty("attention", bool(attention))
        btn.setEnabled(interactive)
        btn.setCursor(Qt.CursorShape.PointingHandCursor if interactive
                      else Qt.CursorShape.ArrowCursor)
        ui_theme.repolish(btn)

    def set_log_attention(self, open_questions: int) -> None:
        """The log button reads "Log", or "Log ? 2" while two agents are
        waiting on an answer."""
        n = max(0, int(open_questions))
        self.log_btn.setText("\u2630 Log" + (f"  ? {n}" if n else ""))
        tip = ("Event log: what every agent in every workspace did "
               "(Ctrl+Shift+L)")
        if n:
            tip += f"\n{n} question{'s' if n != 1 else ''} waiting for you"
        self.log_btn.setToolTip(tip)
        self.log_btn.setProperty("attention", bool(n))
        ui_theme.repolish(self.log_btn)

    def _refresh_options_btn(self) -> None:
        """The button names what is behind it, and LIGHTS UP when the update
        pill inside has something to report. That pill used to sit on the bar
        where it could not be missed; moving it into a panel without this would
        turn a warning into a secret."""
        pending = self.update_pill.text()
        self.options_btn.setToolTip(
            "Settings: auto-recovery, notifications, updates, theme and font "
            "size." + ("\n" + pending if pending else ""))
        self.options_btn.setProperty("attention", bool(pending))
        ui_theme.repolish(self.options_btn)

    def _on_sound_clicked(self) -> None:
        self.set_sound_enabled(not self._sound_on)
        self.soundToggled.emit(self._sound_on)

    def _on_reply_sound_clicked(self) -> None:
        self.set_reply_sound_enabled(not self._reply_sound_on)
        self.replySoundToggled.emit(self._reply_sound_on)

    def _on_taskbar_clicked(self) -> None:
        self.set_taskbar_badge(not self._taskbar_badge)
        self.taskbarBadgeToggled.emit(self._taskbar_badge)

    def set_taskbar_badge(self, on: bool) -> None:
        """Reflect the taskbar-overlay preference (no signal emitted)."""
        self._taskbar_badge = bool(on)
        self._refresh_taskbar_btn()

    def _refresh_taskbar_btn(self) -> None:
        self.taskbar_btn.setChecked(self._taskbar_badge)
        self.taskbar_label.setText("Taskbar count")
        tip = (
            "Taskbar count: ON. The taskbar icon carries a badge with the "
            "number of agents working, blue when one of them is waiting on a "
            "question, and nothing at all when the hive is idle.\n"
            "Click to turn off."
            if self._taskbar_badge else
            "Taskbar count: OFF. The taskbar icon stays plain, so you cannot "
            "tell from other apps whether agents are still working.\n"
            "Click to turn on.")
        self.taskbar_btn.setToolTip(tip)
        self.taskbar_label.setToolTip(tip)

    def _on_usage_left_clicked(self) -> None:
        self.set_usage_left(not self._usage_left)
        self.usageLeftToggled.emit(self._usage_left)

    def set_usage_left(self, on: bool) -> None:
        """Reflect the "Show usage left" switch onto itself and every usage
        pill (no signal emitted)."""
        self._usage_left = bool(on)
        self._refresh_usage_left_btn()
        for pill in self._usage_pills.values():
            pill.set_show_left(self._usage_left)

    def _refresh_usage_left_btn(self) -> None:
        self.usage_left_btn.setChecked(self._usage_left)
        self.usage_left_label.setText("Show usage left")
        tip = (
            "Show usage left: ON. Each usage pill counts down what remains of "
            "its window, \"Claude 79% left\", and its ring empties as you "
            "use it.\nClick to show the share used instead."
            if self._usage_left else
            "Show usage left: OFF. Each usage pill counts up what you have "
            "used of its window, \"Claude 21% used\".\n"
            "Click to show what is left instead.")
        self.usage_left_btn.setToolTip(tip)
        self.usage_left_label.setToolTip(tip)

    def _on_usage_compact_clicked(self) -> None:
        self.set_usage_compact(not self._usage_compact)
        self.usageCompactToggled.emit(self._usage_compact)

    def set_usage_compact(self, on: bool) -> None:
        """Reflect the "Compact usage pills" switch onto itself and every
        usage pill (no signal emitted)."""
        self._usage_compact = bool(on)
        self._refresh_usage_compact_btn()
        for pill in self._usage_pills.values():
            pill.set_compact(self._usage_compact)

    def _refresh_usage_compact_btn(self) -> None:
        self.usage_compact_btn.setChecked(self._usage_compact)
        self.usage_compact_label.setText("Compact usage pills")
        tip = (
            "Compact usage pills: ON. Each pill shows its percent inside the "
            "ring, then its window and the time to the reset, \"5h 1h20m\". "
            "The colour tells the providers apart, and hovering a pill shows "
            "the full line.\nClick for the full sentence on the bar."
            if self._usage_compact else
            "Compact usage pills: OFF. Each pill spells out its provider, "
            "percent and reset, \"5h Claude 21% used, resets in 1h20m at "
            "14:49\".\nClick for short pills that leave room on a small "
            "screen.")
        self.usage_compact_btn.setToolTip(tip)
        self.usage_compact_label.setToolTip(tip)

    def _on_reply_stamps_clicked(self) -> None:
        self.set_reply_stamps(not self._reply_stamps)
        self.replyStampsToggled.emit(self._reply_stamps)

    def set_reply_stamps(self, on: bool) -> None:
        """Reflect the "Reply times" switch (no signal emitted)."""
        self._reply_stamps = bool(on)
        self._refresh_reply_stamps_btn()

    def _refresh_reply_stamps_btn(self) -> None:
        self.reply_stamps_btn.setChecked(self._reply_stamps)
        self.reply_stamps_label.setText("Reply times")
        tip = (
            "Reply times: ON. Each finished reply in a Claude, Codex or "
            "Gemini terminal carries the date and time it ended, on the row "
            "under the reply.\nClick to hide them."
            if self._reply_stamps else
            "Reply times: OFF. Terminals show no date or time under finished "
            "replies. They are still tracked, so turning this on brings them "
            "back.\nClick to show them.")
        self.reply_stamps_btn.setToolTip(tip)
        self.reply_stamps_label.setToolTip(tip)

    def _on_cache_marks_clicked(self) -> None:
        self.set_cache_marks(not self._cache_marks)
        self.cacheMarksToggled.emit(self._cache_marks)

    def set_cache_marks(self, on: bool) -> None:
        """Reflect the "Cache status" switch (no signal emitted)."""
        self._cache_marks = bool(on)
        self._refresh_cache_marks_btn()

    def _refresh_cache_marks_btn(self) -> None:
        self.cache_marks_btn.setChecked(self._cache_marks)
        self.cache_marks_label.setText("Cache status")
        tip = (
            "Cache status: ON. A box beside each Claude agent's context "
            "percentage shows whether its conversation is still cached. A "
            "box with an X means it is not, so your next message re-reads "
            "the whole conversation and uses more of your limit.\n"
            "Click to hide the icon."
            if self._cache_marks else
            "Cache status: OFF. Claude agents don't show whether their "
            "conversation is still cached.\nClick to show an icon beside "
            "the context percentage.")
        self.cache_marks_btn.setToolTip(tip)
        self.cache_marks_label.setToolTip(tip)

    def _on_fullscreen_clicked(self) -> None:
        # the panel would float over a window that is changing size under
        # it, and entering moves this bar into the fullscreen overlay
        self.options_panel.hide()
        self.fullscreenToggled.emit()

    def set_fullscreen(self, on: bool) -> None:
        """Reflect the "Fullscreen" switch (no signal emitted)."""
        self._fullscreen = bool(on)
        self._refresh_fullscreen_btn()

    def _refresh_fullscreen_btn(self) -> None:
        self.fullscreen_btn.setChecked(self._fullscreen)
        self.fullscreen_label.setText("Fullscreen (F11)")
        tip = (
            "Fullscreen: ON. Only the agent grid shows. Rest the cursor on "
            "the top or left edge to bring the bars back.\n"
            "Click or press F11 to leave."
            if self._fullscreen else
            "Fullscreen: OFF.\nClick or press F11 to show only the agent "
            "grid.")
        self.fullscreen_btn.setToolTip(tip)
        self.fullscreen_label.setToolTip(tip)

    def _on_tooltips_clicked(self) -> None:
        self.set_tooltips(not self._tooltips)
        self.tooltipsToggled.emit(self._tooltips)

    def set_tooltips(self, on: bool) -> None:
        """Reflect the "Tooltips" switch (no signal emitted)."""
        self._tooltips = bool(on)
        self._refresh_tooltips_btn()

    def _refresh_tooltips_btn(self) -> None:
        self.tooltips_btn.setChecked(self._tooltips)
        self.tooltips_label.setText("Tooltips")
        tip = (
            "Tooltips: ON. Hovering a control explains what it does.\n"
            "Click to turn every tooltip off."
            if self._tooltips else
            "Tooltips: OFF. Hovering shows nothing.\n"
            "Click to turn the explanations back on.")
        self.tooltips_btn.setToolTip(tip)
        self.tooltips_label.setToolTip(tip)

    def _on_bold_word_starts_clicked(self) -> None:
        self.set_bold_word_starts(not self._bold_word_starts)
        self.boldWordStartsToggled.emit(self._bold_word_starts)

    def set_bold_word_starts(self, on: bool) -> None:
        """Reflect the "Bionic reading" switch (no signal emitted)."""
        self._bold_word_starts = bool(on)
        self._refresh_bold_word_starts_btn()
        self._refresh_word_strength_row()

    def _refresh_word_strength_row(self) -> None:
        """The Contrast row has nothing to adjust while Bionic reading is
        off, so it shows only when the switch is on."""
        self.options_panel.set_row_visible(self._word_strength_row,
                                           self._bold_word_starts)

    def _refresh_bold_word_starts_btn(self) -> None:
        self.bold_word_starts_btn.setChecked(self._bold_word_starts)
        self.bold_word_starts_label.setText("Bionic reading")
        # an opt-in comfort setting: the tests published so far show no
        # reading-speed gain, so the tip promises none
        why = (
            "The bold start gives the eye an anchor in each word, so the "
            "eye can jump from start to start and the mind fills in the "
            "rest. Some readers, people with dyslexia or ADHD among them, "
            "report that this keeps their place in a line. Studies have "
            "not shown a reading speed gain, so treat it as a comfort "
            "setting.")
        tip = (
            "Bionic reading: ON. The terminals draw the first half of each "
            "word in bold. Code, paths, links and the line you are typing "
            "keep their regular weight.\n" + why + "\nClick to turn it off."
            if self._bold_word_starts else
            "Bionic reading: OFF.\nClick to draw the first half of each "
            "word in the terminals in bold.\n" + why)
        self.bold_word_starts_btn.setToolTip(tip)
        self.bold_word_starts_label.setToolTip(tip)

    def _on_agent_lanes_clicked(self) -> None:
        self.set_agent_lanes(not self._agent_lanes)
        self.agentLanesToggled.emit(self._agent_lanes)

    def set_agent_lanes(self, on: bool) -> None:
        """Reflect the "Lanes in every workspace" switch (no signal)."""
        self._agent_lanes = bool(on)
        self._refresh_agent_lanes_btn()

    def _refresh_agent_lanes_btn(self) -> None:
        self.agent_lanes_btn.setChecked(self._agent_lanes)
        self.agent_lanes_label.setText("Lanes in every workspace")
        # "off" must read as safe for agents that already have a lane: the
        # switch sets the default for NEW agents only, and never moves,
        # deletes or silences an existing lane
        tip = (
            "Lanes in every workspace: ON. Every workspace's lanes toggle is "
            "forced on, and the New Agent dialog ticks Own lane for every new "
            "Claude agent in a git workspace: its own git worktree and "
            "branch, so agents cannot overwrite or reset each other's work. "
            "The dialog can still untick it.\n"
            "Click to turn off. Each workspace's own toggle decides again; "
            "existing lanes are never touched."
            if self._agent_lanes else
            "Lanes in every workspace: OFF. Each workspace's ⎇ Lanes toggle "
            "(in its header) decides whether its new agents get a lane. "
            "Existing lanes are never touched.\nClick to turn on.")
        self.agent_lanes_btn.setToolTip(tip)
        self.agent_lanes_label.setToolTip(tip)

    def _on_github_tests_clicked(self) -> None:
        # the window asks first and sets the switch to what was decided
        self.githubTestsToggled.emit(not self._github_tests)

    def github_tests_on(self) -> bool:
        """What the user confirmed: the switch itself already shows on while
        the question is open."""
        return self._github_tests

    def set_github_tests(self, on: bool) -> None:
        """Reflect "GitHub tests in every workspace" (no signal)."""
        self._github_tests = bool(on)
        self.github_tests_btn.setChecked(self._github_tests)
        self.github_tests_label.setText("GitHub tests in every workspace")
        tip = (
            "GitHub tests in every workspace: ON. Before an agent flags work "
            "in its lane as done, its review also runs the project's tests on "
            "GitHub, so they don't slow this PC down. A project without a "
            "test workflow is still tested on this PC.\n"
            "Click to turn off. Each workspace's own switch decides again."
            if self._github_tests else
            "GitHub tests in every workspace: OFF. Each workspace's GitHub "
            "tests switch (in its header) decides where finished work is "
            "tested.\nClick to turn on everywhere. That puts unfinished work "
            "on GitHub while the tests run.")
        self.github_tests_btn.setToolTip(tip)
        self.github_tests_label.setToolTip(tip)

    def _on_ship_confirm_clicked(self) -> None:
        self.set_ship_confirm(not self._ship_confirm)
        self.shipConfirmToggled.emit(self._ship_confirm)

    def set_ship_confirm(self, on: bool) -> None:
        """Reflect the "Confirm Ship finished lanes" switch (no signal)."""
        self._ship_confirm = bool(on)
        self._refresh_ship_confirm_btn()

    def _refresh_ship_confirm_btn(self) -> None:
        self.ship_confirm_btn.setChecked(self._ship_confirm)
        self.ship_confirm_label.setText("Confirm Ship finished lanes")
        tip = (
            "Confirm Ship finished lanes: ON. Ship finished lanes on the "
            "integrator's chip lists the lanes and waits for your OK before "
            "it types the request.\nClick to ship on the click alone."
            if self._ship_confirm else
            "Confirm Ship finished lanes: OFF. Ship finished lanes types the "
            "request into the integrator as soon as you click it.\n"
            "Click to be asked first again.")
        self.ship_confirm_btn.setToolTip(tip)
        self.ship_confirm_label.setToolTip(tip)

    def _on_close_merged_confirm_clicked(self) -> None:
        self.set_close_merged_confirm(not self._close_merged_confirm)
        self.closeMergedConfirmToggled.emit(self._close_merged_confirm)

    def set_close_merged_confirm(self, on: bool) -> None:
        """Reflect the "Confirm Close merged agents" switch (no signal)."""
        self._close_merged_confirm = bool(on)
        self._refresh_close_merged_confirm_btn()

    def _refresh_close_merged_confirm_btn(self) -> None:
        self.close_merged_confirm_btn.setChecked(self._close_merged_confirm)
        self.close_merged_confirm_label.setText(
            "Confirm Close merged agents")
        tip = (
            "Confirm Close merged agents: ON. Close merged agents on the "
            "integrator's chip lists the agents and waits for your OK before "
            "it closes them.\nClick to close on the click alone."
            if self._close_merged_confirm else
            "Confirm Close merged agents: OFF. Close merged agents closes the "
            "merged agents and removes their lanes as soon as you click it.\n"
            "Click to be asked first again.")
        self.close_merged_confirm_btn.setToolTip(tip)
        self.close_merged_confirm_label.setToolTip(tip)

    def _on_sleep_idle_clicked(self) -> None:
        on = not self._sleep_idle
        if on and not self._sleep_at_startup:
            # turning sleep on starts its startup switch on, every time
            self.set_sleep_at_startup(True)
            self.sleepAtStartupToggled.emit(True)
        self.set_sleep_idle(on)
        self.sleepIdleToggled.emit(on)

    def _on_sleep_startup_clicked(self) -> None:
        self.set_sleep_at_startup(not self._sleep_at_startup)
        self.sleepAtStartupToggled.emit(self._sleep_at_startup)

    def _step_sleep_hours(self, delta: int) -> None:
        hours = max(1, min(SLEEP_HOURS_MAX, self._sleep_hours + delta))
        if hours != self._sleep_hours:
            self.set_sleep_hours(hours)
            self.sleepHoursChanged.emit(hours)

    def set_sleep_idle(self, on: bool) -> None:
        """Reflect "Sleep inactive agents" (no signal)."""
        self._sleep_idle = bool(on)
        self._refresh_sleep_btns()
        self._refresh_sleep_rows()

    def set_sleep_hours(self, hours: int) -> None:
        """Reflect the hours before an idle agent sleeps (no signal)."""
        self._sleep_hours = max(1, min(SLEEP_HOURS_MAX, int(hours)))
        self._refresh_sleep_btns()

    def set_sleep_at_startup(self, on: bool) -> None:
        """Reflect "Sleep inactive at startup" (no signal)."""
        self._sleep_at_startup = bool(on)
        self._refresh_sleep_btns()

    def _refresh_sleep_rows(self) -> None:
        # built after the switches, so the first refresh has no rows yet
        if hasattr(self, "_sleep_startup_row"):
            self.options_panel.set_row_visible(self._sleep_hours_row,
                                               self._sleep_idle)
            self.options_panel.set_row_visible(self._sleep_startup_row,
                                               self._sleep_idle)

    def _refresh_sleep_btns(self) -> None:
        hours = self._sleep_hours
        span = f"{hours} hour" + ("" if hours == 1 else "s")
        self.sleep_idle_btn.setChecked(self._sleep_idle)
        self.sleep_idle_label.setText("Sleep inactive agents")
        tip = (
            f"Sleep inactive agents: ON. An agent with no activity for {span} "
            "is stopped to give its memory back. Its card turns black with "
            "the conversation's summary, and a click resumes the same "
            "conversation. An agent that is working, asking you something, "
            "running a background command or background agent, or holding "
            "a scheduled message or a cron job is never put to sleep. A "
            "sleeping agent wakes on its own only "
            "when AI Hive has to type into it: Ship finished lanes into the "
            "integrator, or a message you scheduled for it.\nClick to turn "
            "off. Agents asleep now stay asleep until you click them, also "
            "after AI Hive is closed and opened again."
            if self._sleep_idle else
            "Sleep inactive agents: OFF. Every agent keeps running, and "
            "using memory, until you stop or close it.\nClick to stop agents "
            "that have been idle for a while. A click on the card brings "
            "the conversation back.")
        self.sleep_idle_btn.setToolTip(tip)
        self.sleep_idle_label.setToolTip(tip)
        self.sleep_hours_label.setText(f"{hours} h")
        self.sleep_hours_dec_btn.setEnabled(hours > 1)
        self.sleep_hours_inc_btn.setEnabled(hours < SLEEP_HOURS_MAX)
        self.sleep_startup_btn.setChecked(self._sleep_at_startup)
        self.sleep_startup_label.setText("Sleep inactive at startup")
        tip = (
            "Sleep inactive at startup: ON. When AI Hive opens, an agent "
            f"that was running but had no activity for {span} starts asleep "
            "instead of resuming. A click on its card resumes it.\nClick to "
            "resume every agent that was running."
            if self._sleep_at_startup else
            "Sleep inactive at startup: OFF. When AI Hive opens, every "
            "agent that was running resumes.\nClick to start the inactive "
            "ones asleep.")
        tip += (" An agent already asleep when AI Hive closed stays asleep "
                "either way, until you click it.")
        self.sleep_startup_btn.setToolTip(tip)
        self.sleep_startup_label.setToolTip(tip)

    def _on_auto_update_clicked(self) -> None:
        """Arm or disarm the startup update gate, like every other row here.

        On the bar this button could not be a toggle: there was room for ONE
        update control, so it had to be the door to the Updates panel and the
        preference lived on a checkbox inside. The panel has room for both, so
        the switch is a switch again and `updates_manage_btn` is the door.

        This is not a second control for one setting. `open_updates_panel`
        already wires the Updates panel's checkbox to BOTH `set_auto_update`
        and the window's handler, so the two are driven from the same signal
        and cannot disagree."""
        self.set_auto_update(not self._auto_update)
        self.autoUpdateToggled.emit(self._auto_update)

    def set_auto_update(self, on: bool) -> None:
        """Reflect the CLI auto-update preference (no signal emitted)."""
        self._auto_update = bool(on)
        self._refresh_auto_update_btn()

    def auto_update(self) -> bool:
        return self._auto_update

    def note_install_state(self, text: str) -> None:
        """Name the detected Claude Code install state on the Manage button's
        tooltip. It sat under the switch as a two-line caption, which cost
        the Options panel about 40px on a laptop screen it already filled.
        The Updates panel the button opens states it in full."""
        self._install_state = text or ""
        self._refresh_updates_manage_tip()
        self._refresh_auto_update_btn()

    def _refresh_updates_manage_tip(self) -> None:
        tip = ("Open the Updates panel: how Claude Code is installed, and "
               "whether it may update itself in the background.")
        if self._install_state:
            tip = f"{self._install_state}\n\n{tip}"
        self.updates_manage_btn.setToolTip(tip)

    def _refresh_auto_update_btn(self) -> None:
        self.auto_update_btn.setChecked(self._auto_update)
        self.auto_update_label.setText("Check for CLI updates at start-up")
        # the tooltip states plainly what the armed switch does, because it
        # changes software on the user's machine rather than anything inside
        # the app. The detected install state is on the tooltip of the
        # Manage button, on the row below (`note_install_state`).
        tip = (
            "Startup check: ON. Next time AI Hive starts, it checks every "
            "installed CLI (Claude Code, Codex, Gemini (agy), Grok and Muse) "
            "for a newer version, all at the same time, and installs it "
            "BEFORE any agent launches, which is the only moment those files "
            "are not locked. Muse is a large download that locks nothing, so "
            "it arrives in the background instead.\n"
            "Click to turn off."
            if self._auto_update else
            "Startup check: OFF. Startup is untouched, so you keep whatever "
            "CLI version is installed and may keep seeing Claude's own "
            "'update available' banner. Turning it on lets AI Hive install "
            "CLI updates at startup, which changes installed software on "
            "your machine.\nClick to turn on.")
        self.auto_update_btn.setToolTip(tip)
        self.auto_update_label.setToolTip(tip)

    def _on_app_auto_update_clicked(self) -> None:
        self.set_app_auto_update(not self._app_auto_update)
        self.appAutoUpdateToggled.emit(self._app_auto_update)

    def set_app_auto_update(self, on: bool) -> None:
        """Reflect the AI Hive background-update preference (no signal)."""
        self._app_auto_update = bool(on)
        self._refresh_app_auto_update_btn()

    def app_auto_update(self) -> bool:
        return self._app_auto_update

    def _refresh_app_auto_update_btn(self) -> None:
        self.app_auto_update_btn.setChecked(self._app_auto_update)
        self.app_auto_update_label.setText(
            "Update AI Hive in the background")
        tip = (
            "Background updates: ON. A minute after AI Hive opens, and every "
            "hour after that, it checks GitHub for a newer AI Hive and "
            "installs it while you work. The new version runs the next time "
            "you open AI Hive. An update that needs new Python packages "
            "waits for you to click the button next to the version. Opening "
            "AI Hive never waits for any of this.\nClick to turn off."
            if self._app_auto_update else
            "Background updates: OFF. AI Hive never checks GitHub on its "
            "own. Click the button next to the version number to check and "
            "update.\nClick to turn on.")
        self.app_auto_update_btn.setToolTip(tip)
        self.app_auto_update_label.setToolTip(tip)

    def _on_workspace_auto_sync_clicked(self) -> None:
        self.set_workspace_auto_sync(not self._workspace_auto_sync)
        self.workspaceAutoSyncToggled.emit(self._workspace_auto_sync)

    def set_workspace_auto_sync(self, on: bool) -> None:
        """Reflect the sync-at-launch preference (no signal)."""
        self._workspace_auto_sync = bool(on)
        self._refresh_workspace_auto_sync_btn()

    def workspace_auto_sync(self) -> bool:
        return self._workspace_auto_sync

    def _refresh_workspace_auto_sync_btn(self) -> None:
        self.workspace_auto_sync_btn.setChecked(self._workspace_auto_sync)
        self.workspace_auto_sync_label.setText(
            "Sync workspaces with GitHub at launch")
        tip = (
            "Sync at launch: ON. Once AI Hive has finished opening and your "
            "agents are back, it checks every workspace's folder against "
            "GitHub and pulls newer commits into it, the way the sync "
            "button at the top of the workspace list does. It only ever "
            "moves a branch forward: local commits and changes to the same "
            "files are left alone and reported. A notice over each "
            "workspace it updates says so. Opening AI Hive never waits for "
            "this.\nClick to turn off."
            if self._workspace_auto_sync else
            "Sync at launch: OFF. Workspaces sync with GitHub only when you "
            "click the sync button at the top of the workspace list.\n"
            "Click to turn on.")
        self.workspace_auto_sync_btn.setToolTip(tip)
        self.workspace_auto_sync_label.setToolTip(tip)

    def _on_keep_awake_clicked(self) -> None:
        self.set_keep_awake(not self._keep_awake)
        self.keepAwakeToggled.emit(self._keep_awake)

    def set_keep_awake(self, on: bool) -> None:
        """Reflect the Keep the PC awake preference (no signal)."""
        self._keep_awake = bool(on)
        self._refresh_keep_awake_btn()

    def keep_awake(self) -> bool:
        return self._keep_awake

    def _refresh_keep_awake_btn(self) -> None:
        self.keep_awake_btn.setChecked(self._keep_awake)
        self.keep_awake_label.setText("Keep the PC awake")
        tip = (
            "Keep the PC awake: ON. While AI Hive is open, Windows does not "
            "sleep, turn the screen off or lock because you are away, the "
            "way it stays on for a playing video. Agents keep working and "
            "you come back to the PC as you left it. The screen stays lit, "
            "on battery too, and anyone near the PC can use it: press Win+L "
            "to lock it yourself. Closing the lid or pressing the power "
            "button still does what Windows is set to do, and the PC is "
            "kept awake again once you wake it.\nClick to turn off."
            if self._keep_awake else
            "Keep the PC awake: OFF. Windows turns the screen off, locks and "
            "sleeps on its normal timers, and sleep stops every agent until "
            "the PC wakes.\nClick to turn on.")
        self.keep_awake_btn.setToolTip(tip)
        self.keep_awake_label.setToolTip(tip)

    def note_update_pending(self, text: str, tooltip: str = "") -> None:
        """Show (or hide, on an empty text) the last gate's report.

        The pill lives inside the Options panel now, so this also lights the
        Options button. Without that, an update that could not apply would be
        reported somewhere nobody has open, which is the same as not reporting
        it at all."""
        self.update_pill.setText(text or "")
        self.update_pill.setToolTip(tooltip or text or "")
        self.update_pill.setVisible(bool(text))
        self._refresh_options_btn()

    def set_sound_enabled(self, on: bool) -> None:
        """Reflect the chime on/off state in the button (no signal emitted)."""
        self._sound_on = bool(on)
        self._refresh_sound_btn()

    def _refresh_sound_btn(self) -> None:
        # the switch itself says on/off; the bell/muted-bell icon in the
        # label is still a second, always-visible tell.
        self.sound_btn.setChecked(self._sound_on)
        self.sound_label.set_icon(
            op.ICON_BELL if self._sound_on else op.ICON_BELL_OFF)
        self.sound_label.setText("Question chime")
        tip = (
            "Question chime: ON. A rising \"bweep?\" plays when an agent "
            "settles on a question and needs you, even from another "
            "workspace.\nClick to mute."
            if self._sound_on else
            "Question chime: OFF. An agent waiting on a question raises "
            "its \"?\" silently.\nClick to turn on.")
        tip += self._sound_tip_line(chime.QUESTION)
        self.sound_btn.setToolTip(tip)
        self.sound_label.setToolTip(tip)

    def set_reply_sound_enabled(self, on: bool) -> None:
        """Reflect the reply chime on/off state in the button (no signal)."""
        self._reply_sound_on = bool(on)
        self._refresh_reply_sound_btn()

    def _refresh_reply_sound_btn(self) -> None:
        self.reply_sound_btn.setChecked(self._reply_sound_on)
        self.reply_sound_label.set_icon(
            op.ICON_BELL if self._reply_sound_on else op.ICON_BELL_OFF)
        self.reply_sound_label.setText("Reply finished chime")
        tip = (
            "Reply finished chime: ON. A short \"ta-da!\" plays when an agent "
            "finishes a reply you asked for, even from another workspace.\n"
            "Click to mute."
            if self._reply_sound_on else
            "Reply finished chime: OFF. Agents finish replies silently.\n"
            "Click to turn on.")
        tip += self._sound_tip_line(chime.REPLY)
        self.reply_sound_btn.setToolTip(tip)
        self.reply_sound_label.setToolTip(tip)

    def set_custom_sound(self, kind: str, name: str) -> None:
        """Reflect which sound a chime plays: a custom file's name, or "" for
        the built-in one (no signal emitted)."""
        if kind in self._custom_sound_names:
            self._custom_sound_names[kind] = name or ""
            self._refresh_chime_sound_btns()
            self._refresh_sound_btn()
            self._refresh_reply_sound_btn()

    def custom_sound_name(self, kind: str) -> str:
        """The custom file name shown for this chime, "" when built-in."""
        return self._custom_sound_names.get(kind, "")

    def _sound_tip_line(self, kind: str) -> str:
        name = getattr(self, "_custom_sound_names", {}).get(kind, "")
        return (f"\nSound: {name} (your own)." if name
                else "\nSound: the built-in one.")

    def _refresh_chime_sound_btns(self) -> None:
        for kind, btn in self.chime_sound_btns.items():
            name = self._custom_sound_names.get(kind, "")
            btn.setToolTip(
                (f"Playing your own sound: {name}" if name
                 else "Playing the built-in sound")
                + "\nClick to preview it, choose a WAV or MP3 of your own, "
                "or go back to the built-in one.")

    def build_chime_sound_menu(self, kind: str) -> QMenu:
        """The note button's menu for one chime. Built fresh per click, like
        the tracker menu, so "Use built-in sound" is never stale. Public so
        the smoke suite can trigger the entries without a modal popup."""
        menu = QMenu(self)
        menu.addAction("Play preview").triggered.connect(
            lambda: self.chimePreviewRequested.emit(kind))
        menu.addAction("Choose sound file...").triggered.connect(
            lambda: self.chimeSoundChooseRequested.emit(kind))
        reset = menu.addAction("Use built-in sound")
        reset.setEnabled(bool(self._custom_sound_names.get(kind)))
        reset.triggered.connect(
            lambda: self.chimeSoundResetRequested.emit(kind))
        return menu

    def _open_chime_sound_menu(self, kind: str) -> None:
        btn = self.chime_sound_btns[kind]
        menu = self.build_chime_sound_menu(kind)
        close_on_anchor_press(menu, btn)
        menu.exec(btn.mapToGlobal(QPoint(0, btn.height())))

    def _on_recover_clicked(self) -> None:
        self.set_startup_recovery(not self._startup_recovery)
        self.startupRecoveryToggled.emit(self._startup_recovery)

    def _on_resume_clicked(self) -> None:
        self.set_auto_continue(not self._auto_continue)
        self.autoContinueToggled.emit(self._auto_continue)

    def set_startup_recovery(self, on: bool) -> None:
        """Reflect the startup-recovery preference (no signal emitted)."""
        self._startup_recovery = bool(on)
        self._refresh_recovery_btns()

    def startup_recovery(self) -> bool:
        return self._startup_recovery

    def set_auto_continue(self, on: bool) -> None:
        """Reflect the resume-on-reset preference (no signal emitted)."""
        self._auto_continue = bool(on)
        self._refresh_recovery_btns()

    def auto_continue(self) -> bool:
        return self._auto_continue

    def _refresh_recovery_btns(self) -> None:
        # the switch itself (green/slid-right when armed, grey/slid-left when
        # off) is the whole tell now - "will my work resume by itself?" is
        # answerable at a glance without reading a border colour or an LED.
        self.recover_btn.setChecked(self._startup_recovery)
        self.recover_label.setText("Recover at start-up")
        recover_tip = (
            "Recover at startup: ON. When AI Hive opens, agents whose work "
            "stopped because the plan limit ran out are continued "
            "automatically.\nClick to turn off."
            if self._startup_recovery else
            "Recover at startup: OFF. Agents left stuck on a spent plan "
            "limit stay stopped when AI Hive opens.\nClick to turn on.")
        self.recover_btn.setToolTip(recover_tip)
        self.recover_label.setToolTip(recover_tip)
        self.resume_btn.setChecked(self._auto_continue)
        self.resume_label.setText("Resume on usage reset")
        resume_tip = (
            "Resume on limit reset: ON. While AI Hive is running, agents cut "
            "off mid-work by the plan limit are continued the moment the "
            "limit resets.\nClick to turn off."
            if self._auto_continue else
            "Resume on limit reset: OFF. Agents cut off by the plan limit "
            "wait for you.\nClick to turn on.")
        self.resume_btn.setToolTip(resume_tip)
        self.resume_label.setToolTip(resume_tip)

    def build_tracker_menu(self) -> QMenu:
        """The pill picker's menu: one checkable entry per usage readout.

        Built fresh on every click (rather than kept as an `InstantPopup` menu)
        so its checkmarks can never be stale. Public because the smoke suite
        asserts the entries without opening a modal popup.
        """
        menu = QMenu(self)
        for key in USAGE_TRACKER_KEYS:
            label = (self._usage_pills[key].tracker_label()
                     if key in DYNAMIC_TRACKER_KEYS
                     else USAGE_TRACKER_LABELS[key])
            if label is None:
                continue
            act = menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(bool(self._trackers.get(key, True)))
            act.toggled.connect(
                lambda on, k=key: self.usageTrackerToggled.emit(k, on))
        return menu

    def _open_tracker_menu(self) -> None:
        menu = self.build_tracker_menu()
        close_on_anchor_press(menu, self.usage_add_btn)
        menu.exec(self.usage_add_btn.mapToGlobal(
            QPoint(0, self.usage_add_btn.height())))

    def usage_pills_for(self, keys) -> list:
        """The pills behind these tracker keys, for the poller that feeds
        them (`usage_poll.UsagePoller` reports poll health to them directly)."""
        return [self._usage_pills[k] for k in keys if k in self._usage_pills]

    def set_usage_reading(self, keys, reading) -> None:
        """Push a reading into the pills behind these tracker keys. Each pill
        picks its own window out of it."""
        for pill in self.usage_pills_for(keys):
            pill.set_usage(reading)
        self._sync_usage_pills()

    def set_usage(self, usage) -> None:
        """Push a plan-usage reading into both Claude pills (5h and 7d)."""
        self.set_usage_reading(("claude_five_hour", "claude_weekly"), usage)

    def sync_usage_pills(self) -> None:
        """Re-decide visibility after a poll changed what a pill has to say
        (a can't-read pill appearing, or a readout going absent)."""
        self._sync_usage_pills()

    def tick_usage(self) -> None:
        """Re-render every pill's countdown from the clock alone (no network)."""
        for pill in self._usage_pills.values():
            pill.tick()

    def set_usage_trackers(self, trackers: dict) -> None:
        """Reflect the per-pill show/hide preference (no signal emitted)."""
        self._trackers = {k: bool(trackers.get(k, True))
                          for k in USAGE_TRACKER_KEYS}
        self._sync_usage_pills()

    def usage_trackers(self) -> dict:
        return dict(self._trackers)

    def _sync_usage_pills(self) -> None:
        """The ONE place a usage pill's visibility is decided, and it is the
        product of TWO independent facts: does the user want this pill (the
        tracker preference), and does it have anything to say (`has_content` —
        a reading, the can't-read pill, or the loading state).

        Keeping them separate is what lets a CLOSED pill vanish, which is the
        point of the X, without regressing the rule that a FAILED read must
        never make the readout look deleted. Neither state can be mistaken for
        the other, and no badge class calls `setVisible` on itself.
        """
        for key, pill in self._usage_pills.items():
            pill.setVisible(bool(self._trackers.get(key, True))
                            and pill.has_content())

    def mark_usage_loading(self, key: str | None = None) -> None:
        """Put the enabled pills (or just one) into their loading state and show
        them. This is what fills the bar at startup and the moment a tracker is
        switched back on, so a fetch in flight is never a blank gap."""
        for k, pill in self._usage_pills.items():
            if (key is None or k == key) and self._trackers.get(k, True):
                pill.mark_loading()
        self._sync_usage_pills()

    def mark_usage_absent(self, key: str) -> None:
        """This readout has nothing to show and never will this run (no login).
        Clears its content, so no later re-sync can resurrect it."""
        pill = self._usage_pills.get(key)
        if pill is not None:
            pill.mark_absent()
        self._sync_usage_pills()

    def set_recovery_available(self, on: bool) -> None:
        """Show/hide both recovery toggles. They act only on Claude agents cut
        off by a plan limit, so with no Claude login there is nothing for them
        to do — hide them with the readout rather than offer dead switches.

        `usage_add_btn` is deliberately NOT hidden with them: it is the only way
        to bring a closed pill back, and a Gemini-only user (who by definition
        has no Claude login) would otherwise be left with no control at all."""
        self.recover_label.setVisible(bool(on))
        self.recover_btn.setVisible(bool(on))
        self.resume_label.setVisible(bool(on))
        self.resume_btn.setVisible(bool(on))

    def set_terminal_scrollback(self, on: bool) -> None:
        """Reflect the scrollback-ownership preference (no signal emitted)."""
        self._scrollback_wanted = bool(on)

    def terminal_scrollback(self) -> bool:
        return self._scrollback_wanted

    def contextMenuEvent(self, event):
        """Right-click anywhere on the bar: the set-once display preferences.

        Context-menu items rather than more buttons — the bar is already busy,
        and these are set-once preferences. The two RECOVERY switches are
        deliberately NOT here: they decide whether unattended work resumes, so
        they get visible buttons instead (and each setting has exactly one
        control, never two that can disagree).

        The usage readouts used to live here too, as a single "Show plan usage"
        that hid all three at once. They moved to the + button, per pill: the
        same one-setting-one-control rule, applied the other way round — a
        master toggle sitting on top of three per-pill checkboxes is two
        controls for the same preference, and a pill checked in one but hidden
        by the other is not explainable.
        """
        menu = QMenu(self)
        act2 = menu.addAction("Scrollback lives in AI Hive")
        act2.setCheckable(True)
        act2.setChecked(self._scrollback_wanted)
        act2.setToolTip(
            "Claude agents run the classic renderer, so their conversation "
            "scrolls into AI Hive's own scrollbar. Applies to agents started "
            "from now on.")
        act2.toggled.connect(self.terminalScrollbackToggled)
        menu.exec(event.globalPos())

    def set_theme(self, theme_id: str) -> None:
        """Reflect the active theme in the dropdown without re-emitting."""
        i = self.theme_select.findData(theme_id)
        if i >= 0:
            self.theme_select.blockSignals(True)
            self.theme_select.setCurrentIndex(i)
            self.theme_select.blockSignals(False)

    def set_terminal_font(self, font_id: str) -> None:
        """Reflect the terminal font in the dropdown without re-emitting."""
        i = self.terminal_font_select.findData(font_id)
        if i >= 0:
            self._font_pick = font_id
            self.terminal_font_select.blockSignals(True)
            self.terminal_font_select.setCurrentIndex(i)
            self.terminal_font_select.blockSignals(False)

    def fill_terminal_fonts(self) -> None:
        """(Re)build the terminal font dropdown: the built-in fonts, the
        user's own, then the item that loads another. The pick stays, and
        nothing is emitted."""
        sel = self.terminal_font_select
        sel.blockSignals(True)
        sel.clear()
        for fid, (label, _families) in ui_theme.terminal_fonts().items():
            sel.addItem(label, fid)
        sel.insertSeparator(sel.count())
        sel.addItem("Load a custom font…", LOAD_CUSTOM_FONT)
        sel.blockSignals(False)
        self.set_terminal_font(self._font_pick)

    def _on_terminal_font_picked(self, _index: int) -> None:
        fid = self.terminal_font_select.currentData()
        if fid == LOAD_CUSTOM_FONT:
            # the dropdown keeps showing the font in use until a file loads,
            # and the wheel or an arrow key stepping onto the item never
            # opens the file picker: only a pick from the open list does
            self.set_terminal_font(self._font_pick)
            if not self.terminal_font_select.stepping:
                self.customFontRequested.emit()
        elif fid:
            self._font_pick = fid
            self.terminalFontChanged.emit(fid)

    def set_letter_spacing(self, px: int) -> None:
        """Reflect the letter spacing between its two buttons."""
        self.letter_px_label.setText(f"{int(px)} px")

    def set_word_strength(self, level: int) -> None:
        """Reflect the Contrast level between its two buttons."""
        self.word_strength_label.setText(
            f"{int(level)} of {len(WORD_STRENGTHS)}")
        self.word_strength_dec_btn.setEnabled(level > 1)
        self.word_strength_inc_btn.setEnabled(level < len(WORD_STRENGTHS))


class AddTerminalDialog(QDialog):
    """Configure a new agent: type, and for AI agents provider/model/effort.

    Model stays dialog-free — the dialog only produces AgentSpecs via
    result_spec() / result_specs(); headless tests build specs directly.

    The Count stepper launches several identical agents in one go. It is
    capped at the workspace's free slots (max_count) and pinned to 1 while a
    past conversation is picked: two agents resuming one transcript race for
    it and one of them destroys it.

    Agent lanes (app/lanes.py): the "Own lane (git
    worktree)" checkbox exists in any git workspace (`repo_root`), whatever
    the lanes toggles say, so one agent can opt in alone. It starts ticked
    for Claude when `lane_default` (the Options switch or the workspace's
    own toggle) is on. The Conversation picker also lists conversations
    that started in one of the repo's lanes: picking one revives that lane
    at its identical path (`revive_lane`). Lanes of agents that still have
    a card (`live_lane_roots`) are left out.

    Share lane (`join_lanes`, MainWindow._joinable_lanes): put the new
    agent in a lane another agent of this workspace already works in,
    instead of a new one. A fresh conversation only: a picked past one
    resumes where it started, so it turns the choice off.

    Role (`role_holders`, {"integrator" or "planner": the name of the agent
    that has it}): the new agent starts as the workspace's integrator or
    Planner, never both. A role somebody holds is greyed out until that card
    is closed or gives it up; taking it over is the card's Replace button,
    which asks first. The integrator needs a lane of its own, so its tick
    ticks Own lane too, and unticking Own lane takes it away again. A role
    goes to one agent, so it pins Count to 1.

    Make this the default (`agent_default`, process_worker.
    clean_agent_default): ticked, OK saves this dialog's Type, Model,
    Effort and Mode, and every later New Agent opens on them instead of the
    built-in start pick (Claude on providers.CLAUDE_START_*). A saved
    model the picked login doesn't offer falls back to that start pick.

    The picker's list is read on a worker thread: over a folder with a
    hundred transcripts the read took 60 ms warm and 230 ms cold, on every
    opening, before the dialog appeared. Until it arrives the picker says
    "Loading conversations" and can't be opened, but OK works and starts a
    new conversation, the picker's own default. OK used to wait for the
    list, and on the first opening after AI Hive starts (cold caches, every
    restored agent replaying its screen) that wait was seconds. `busy_ids` and
    `live_lane_roots` may be callables. The read starts with what they say
    then, so it skips parsing those transcripts, and they are asked again
    when the list arrives: an agent that started meanwhile holds its
    conversation by then. `audit` takes one line for session.log when the
    read fails.

    `resume` (conversation_search.Conversation) opens the dialog for that
    one closed conversation, found by the conversation search: its Type and
    Conversation are set and can't be changed, and no list is read. It works
    for every AI kind, and the agent starts on Default, so the CLI keeps the
    model the conversation was on.
    """

    @perf_section("dialog")
    def __init__(self, default_name: str, parent=None,
                 cwd: str = "", busy_ids=(),
                 max_count: int = MAX_AGENTS_PER_WORKSPACE,
                 lane_default: bool = False, repo_root: str = "",
                 live_lane_roots=(), audit=None, join_lanes=(),
                 agent_default=None, role_holders=None, resume=None,
                 resume_title: str = ""):
        super().__init__(parent)
        self.setWindowTitle("Resume conversation" if resume else "New Agent")
        self._resume = resume
        self._role_holders = dict(role_holders or {})
        # the setup the user made the default ({} = the built-in start pick)
        self._default = clean_agent_default(agent_default)
        self.setMinimumWidth(480)
        self._cwd = cwd
        self._audit = audit or (lambda _line: None)
        # conversations a running agent holds
        self._busy_ids = self._supplier(busy_ids)
        self._resume_loaded = False     # the read has started (once per dialog)
        # `agy models` has been asked, once per dialog, for the Gemini picker
        self._gemini_check = None       # None, "running" or "done"
        # Codex logins whose `codex debug models` has been asked, once per
        # login per dialog (_ensure_codex_checked); the one asking now
        self._codex_checked: set = set()
        self._codex_checking = ""
        self._resume_job = None         # the read in flight
        self._count = 1
        # the user chose Model / Effort by hand (_follow_resume_pick)
        self._model_picked = False
        self._effort_picked = False
        self._max_count = max(1, max_count)
        self._repo_root = repo_root
        self._live_lane_roots = self._supplier(live_lane_roots)
        # resumable lane conversations by session id (lanes.LaneConversation)
        self._lane_convs: dict = {}
        # the user's own tick, kept while Type is flipped away and back. It
        # starts at the workspace's lane default. A workspace inside a larger
        # repository starts unticked whatever the default: its lane would
        # copy the whole repository (a dotfiles repo in the home folder,
        # say), which the user should choose knowingly.
        self._nested_in = ("" if not repo_root or lanes.same_path(repo_root, cwd)
                           else repo_root)
        self._lane_wanted = bool(lane_default) and not self._nested_in

        form = QFormLayout()
        self.name_edit = QLineEdit(default_name, self)

        self.kind_combo = QComboBox(self)
        first = True
        for group_name, entries in KIND_GROUPS:
            if not first:
                self.kind_combo.insertSeparator(self.kind_combo.count())
            first = False
            for label, kind in entries:
                # each provider's mark, so the one wanted stands out
                self.kind_combo.addItem(kind_icon(kind), label, kind)
        # Claude, unless the user made another Type the default
        self.kind_combo.setCurrentIndex(max(0, self.kind_combo.findData(
            AgentKind(self._default["kind"]) if self._default
            else AgentKind.CLAUDE)))

        # AI provider fields
        self.provider_note = QLabel(self)
        self.provider_note.setObjectName("ProviderNote")
        self.provider_note.setWordWrap(True)
        self.model_combo = QComboBox(self)
        # Qt's 10 rows hid the greyed models at the end of the Gemini list
        # behind a scrollbar, where nobody saw why they were missing
        self.model_combo.setMaxVisibleItems(20)
        self.effort_combo = QComboBox(self)
        # startup permission mode: the modes the Claude TUI cycles through
        # with Shift+Tab (Claude only). Default omits the flag.
        self.mode_combo = QComboBox(self)
        self.mode_combo.setToolTip(
            "Which permission mode this Claude agent starts in: the same modes "
            "you flip through with Shift+Tab in the terminal. Default is the "
            "mode Claude starts in on its own; the agent can still switch "
            "modes once running.")
        # resume an existing conversation from this workspace folder (Claude)
        self.resume_combo = QComboBox(self)
        self.resume_combo.setToolTip(
            "Start this Claude agent by resuming a past conversation from this "
            "workspace's folder, instead of a fresh one.")
        # its list arrives after the first show. Sized to its text, the box
        # (and the dialog with it) opened at the width of "Loading
        # conversations" and jumped wider when a preview came in. A fixed
        # contents length and the other rows' stretch keep the width the
        # same before and after; a long row is elided, its tooltip is whole
        self.resume_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.resume_combo.setMinimumContentsLength(24)
        self.resume_combo.setSizePolicy(QSizePolicy.Policy.Expanding,
                                        QSizePolicy.Policy.Fixed)
        self.command_edit = QLineEdit(self)
        self.command_edit.setPlaceholderText("full launch command (editable)")

        # script/shell fields
        self.program_edit = QLineEdit(self)
        self.program_edit.setPlaceholderText("script path / executable")
        self.browse_btn = QPushButton("Browse…", self)
        prog_row = QHBoxLayout()
        prog_row.addWidget(self.program_edit, 1)
        prog_row.addWidget(self.browse_btn)
        self.args_edit = QLineEdit(self)
        self.args_edit.setPlaceholderText("extra arguments (optional)")

        self.pty_check = QCheckBox(
            "Full terminal (interactive: TUIs, colors, Ctrl+C)", self)
        self.pty_check.setToolTip(
            "Run inside a real pseudo-console (ConPTY). Uncheck for a "
            "lightweight line-only console.")
        self.pty_check.setChecked(HAS_CONPTY)
        self.pty_check.setEnabled(HAS_CONPTY)

        # outside a git repository there is no checkbox at all: there is
        # nothing a lane could be made from
        self.lane_check = None
        self.lanes_help = None
        if repo_root:
            self.lane_check = QCheckBox("Own lane (git worktree)", self)
            self.lane_check.toggled.connect(self._on_lane_toggled)
            self.lanes_help = lanes_help_link(self)
        # existing lanes a new agent can share: (label, lane record)
        self.join_combo = None
        if repo_root and join_lanes:
            self.join_combo = QComboBox(self)
            self.join_combo.addItem("No", None)
            for label, lane in join_lanes:
                self.join_combo.addItem(label, dict(lane))
                self.join_combo.setItemData(
                    self.join_combo.count() - 1,
                    f"{lane['root']}" + chr(10) + f"branch {lane['branch']}",
                    Qt.ItemDataRole.ToolTipRole)

        self.role_checks = {
            "integrator": QCheckBox("Integrator", self),
            "planner": QCheckBox("Planner", self)}
        for role, box in self.role_checks.items():
            if self._role_holders.get(role):
                box.setText(f"{box.text()} (taken)")
            box.toggled.connect(
                lambda on, r=role: self._on_role_toggled(r, on))

        # how many agents to open: [-] n [+]
        self.count_minus = QPushButton("-", self)
        self.count_value = QLabel(self)
        self.count_plus = QPushButton("+", self)
        for btn in (self.count_minus, self.count_plus):
            btn.setObjectName("CountStepBtn")
            # a dialog's QPushButtons are autoDefault, so Enter would step
            # the count instead of pressing OK
            btn.setAutoDefault(False)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.count_value.setObjectName("CountValue")
        self.count_value.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.count_value.setMinimumWidth(28)
        count_row = QHBoxLayout()
        count_row.setSpacing(6)
        count_row.addWidget(self.count_minus)
        count_row.addWidget(self.count_value)
        count_row.addWidget(self.count_plus)
        count_row.addStretch(1)
        self.count_minus.clicked.connect(lambda: self._set_count(self._count - 1))
        self.count_plus.clicked.connect(lambda: self._set_count(self._count + 1))

        form.addRow("Name", self.name_edit)
        form.addRow("Type", self.kind_combo)
        self._note_row = self.provider_note
        form.addRow("", self.provider_note)
        form.addRow("Count", count_row)
        self._model_label = QLabel("Model", self)
        form.addRow(self._model_label, self.model_combo)
        self._effort_label = QLabel("Effort", self)
        form.addRow(self._effort_label, self.effort_combo)
        self._mode_label = QLabel("Mode", self)
        form.addRow(self._mode_label, self.mode_combo)
        self._resume_label = QLabel("Conversation", self)
        form.addRow(self._resume_label, self.resume_combo)
        # which login the agent runs on (app/accounts.py): only for a
        # provider with an account added in Accounts and Integrations
        self.account_combo = QComboBox(self)
        self.account_combo.setToolTip(
            "Which of this provider's logins the agent runs on. Add and sign "
            "in accounts under Options > Accounts and Integrations.")
        self._account_label = QLabel("Account", self)
        form.addRow(self._account_label, self.account_combo)
        self._account_widgets = (self._account_label, self.account_combo)
        # Codex and Grok list what the picked login's plan offers
        self.account_combo.activated.connect(
            lambda _i: self._follow_account_pick())
        if self.lane_check is not None:
            lane_row = QHBoxLayout()
            lane_row.addWidget(self.lane_check)
            lane_row.addStretch(1)
            lane_row.addWidget(self.lanes_help)
            form.addRow("", lane_row)
        if self.join_combo is not None:
            self._join_label = QLabel("Share lane", self)
            form.addRow(self._join_label, self.join_combo)
        self._role_row = QHBoxLayout()
        self._role_row.setSpacing(18)
        for box in self.role_checks.values():
            self._role_row.addWidget(box)
        self._role_row.addStretch(1)
        form.addRow("Role", self._role_row)
        self._cmd_label = QLabel("Command", self)
        form.addRow(self._cmd_label, self.command_edit)
        self._prog_label = QLabel("Program", self)
        form.addRow(self._prog_label, prog_row)
        self._args_label = QLabel("Args", self)
        form.addRow(self._args_label, self.args_edit)
        form.addRow("", self.pty_check)
        self.default_check = QCheckBox(
            "Make this the default for new agents", self)
        self.default_check.setToolTip(
            "New Agent opens on this Type, Model, Effort and Mode from now "
            "on. Tick it again on another setup to change the default.")
        form.addRow("", self.default_check)
        self._form = form

        self._ai_widgets = (self._model_label, self.model_combo,
                            self._effort_label, self.effort_combo)
        # Claude-only, so kept out of _ai_widgets (which is every AI provider)
        self._mode_widgets = (self._mode_label, self.mode_combo)
        self._resume_widgets = (self._resume_label, self.resume_combo)
        self._script_widgets = (self._prog_label, self.program_edit,
                                self.browse_btn, self._args_label, self.args_edit)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                                   | QDialogButtonBox.StandardButton.Cancel,
                                   parent=self)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        self._ok_btn = buttons.button(QDialogButtonBox.StandardButton.Ok)

        root = QVBoxLayout(self)
        root.addLayout(form)
        root.addWidget(buttons)

        self.kind_combo.currentIndexChanged.connect(self._on_kind_changed)
        # claude saves /effort per model, so the effort Default follows it
        self.model_combo.currentIndexChanged.connect(
            lambda _i: self._name_effort_default())
        # a Grok model takes the efforts its catalog lists
        self.model_combo.currentIndexChanged.connect(
            lambda _i: self._follow_grok_efforts())
        self.program_edit.textChanged.connect(self._validate)
        self.command_edit.textChanged.connect(self._validate)
        self.browse_btn.clicked.connect(self._browse)
        self.resume_combo.currentIndexChanged.connect(
            lambda _i: self._set_count(self._count))
        self.resume_combo.currentIndexChanged.connect(
            lambda _i: self._refresh_lane_check())
        self.resume_combo.currentIndexChanged.connect(
            lambda _i: self._follow_resume_pick())
        # a pick the user made by hand is theirs: _follow_resume_pick keeps it
        self.model_combo.activated.connect(
            lambda _i: setattr(self, "_model_picked", True))
        # High is the start effort for Opus only: another model the user
        # picks starts on its own saved effort (Default)
        self.model_combo.activated.connect(
            lambda _i: self._follow_resume_pick())
        self.effort_combo.activated.connect(
            lambda _i: setattr(self, "_effort_picked", True))
        if self.join_combo is not None:
            self.join_combo.currentIndexChanged.connect(
                lambda _i: self._refresh_lane_check())
        if resume is not None:
            self._preset_resume(resume, resume_title)
        self._on_kind_changed(0)

    def _preset_resume(self, conv, title: str) -> None:
        """Lock Type and Conversation on the one closed conversation this
        dialog was opened for."""
        self._resume_loaded = True      # never read the folder's list
        if conv.lane is not None:
            self._lane_convs[conv.session_id] = conv.lane
        kind = next(k for k, key in AI_KINDS.items() if key == conv.provider)
        when = time.strftime("%b %d %H:%M", time.localtime(conv.mtime))
        for combo in (self.kind_combo, self.resume_combo):
            combo.blockSignals(True)
        self.kind_combo.setCurrentIndex(self.kind_combo.findData(kind))
        self.resume_combo.addItem(f"{when}  ·  {title}", conv.session_id)
        for combo in (self.kind_combo, self.resume_combo):
            combo.blockSignals(False)
            combo.setEnabled(False)
        self.resume_combo.setToolTip(title)

    def count(self) -> int:
        """How many agents OK opens (1 unless the stepper was used)."""
        return self._count

    def _count_cap(self) -> int:
        # a resumed conversation can only be held by one agent, and so can
        # a role
        if self.role():
            return 1
        if not self.resume_combo.isHidden() and self.resume_combo.currentData():
            return 1
        return self._max_count

    def _set_count(self, n: int) -> None:
        cap = self._count_cap()
        self._count = max(1, min(n, cap))
        self.count_value.setText(str(self._count))
        self.count_minus.setEnabled(self._count > 1)
        self.count_plus.setEnabled(self._count < cap)
        if cap == 1 and self._max_count > 1:
            self.count_plus.setToolTip(
                f"Only one agent can be the {self.role()}." if self.role()
                else "A past conversation can only be resumed by one agent.")
        elif self._count >= cap:
            self.count_plus.setToolTip(
                f"This workspace has room for {cap} more agent"
                f"{'' if cap == 1 else 's'}.")
        else:
            self.count_plus.setToolTip("")

    def _kind(self) -> AgentKind:
        return self.kind_combo.currentData()

    def _is_ai(self) -> bool:
        return self._kind() in AI_KINDS

    def _needs_program(self) -> bool:
        return self._kind() in (AgentKind.PYTHON_SCRIPT, AgentKind.CUSTOM)

    def _on_kind_changed(self, _index: int) -> None:
        kind = self._kind()
        if kind is None:  # a separator got selected — snap to next real item
            self.kind_combo.setCurrentIndex(self.kind_combo.currentIndex() + 1)
            return
        is_ai = self._is_ai()
        needs_program = self._needs_program()

        for w in self._script_widgets:
            w.setVisible(needs_program)

        # AI provider fields
        self.provider_note.setVisible(is_ai or kind in TERMINAL_KINDS)
        if kind == AgentKind.TERMINAL:
            self.provider_note.setText(terminals.TERMINAL_NOTE)
        elif kind == AgentKind.TERMINAL_ADMIN:
            _, how = terminals.admin_route()
            self.provider_note.setText(
                terminals.ADMIN_NOTE + "\n"
                + (f"✓ {how}" if how else f"⚠ {terminals.ADMIN_SETUP_HINT}"))
        self._cmd_label.setVisible(False)
        self.command_edit.setVisible(False)
        for w in (self._ai_widgets + self._mode_widgets + self._resume_widgets
                  + self._account_widgets):
            w.setVisible(False)

        # resume picker: Claude-only, shown while its list loads and then
        # only when the folder has a resumable conversation that isn't
        # already held by a running agent
        if kind == AgentKind.CLAUDE:
            # startup permission mode (Shift+Tab modes) — Claude only
            self._populate_modes(providers.get("claude"))
            for w in self._mode_widgets:
                w.setVisible(True)
            self._ensure_resume_loaded()
            if self.resume_pending() or self.resume_combo.count() > 1:
                for w in self._resume_widgets:
                    w.setVisible(True)
        if self._resume is not None:
            for w in self._resume_widgets:
                w.setVisible(True)

        if is_ai:
            # a hand pick belongs to the Type it was made in: another
            # provider starts on its own start pick or saved default
            self._model_picked = self._effort_picked = False
            prov = providers.get(AI_KINDS[kind])
            detected = providers.detected(AI_KINDS[kind])
            if AI_KINDS[kind] == "gemini":
                self._ensure_gemini_checked(detected)
            if self._populate_accounts(AI_KINDS[kind]):
                for w in self._account_widgets:
                    w.setVisible(True)
            self._populate_models(prov)
            self._model_label.setVisible(True)
            self.model_combo.setVisible(True)
            if prov.efforts:
                self._populate_efforts(prov)
                self._effort_label.setVisible(True)
                self.effort_combo.setVisible(True)
            if kind != AgentKind.CLAUDE:
                # Claude's start pick is _follow_resume_pick's
                default = self._default_for(kind)
                if default:
                    self._select_enabled(self.model_combo, default["model"])
                    self._select_enabled(self.effort_combo, default["effort"])
            # template providers (and any undetected AI) expose an editable command
            if not prov.native_flags or not detected:
                self._cmd_label.setVisible(True)
                self.command_edit.setVisible(True)
                if not self.command_edit.text().strip() and prov.base_cmd:
                    tmpl = prov.base_cmd + (" " + prov.model_flag if prov.model_flag else "")
                    self.command_edit.setPlaceholderText(tmpl + "  (edit to taste)")
            status = "✓ detected" if detected else "⚠ CLI not detected; install it or edit the command"
            if not detected and prov.install_hint:
                status += "\n" + prov.install_hint
            self.provider_note.setText(f"{prov.note}\n{status}")

        # AI agents are always interactive (ConPTY), so the box is hidden
        # for them (it would only show a checked, disabled choice).
        # Shells/scripts choose.
        if kind in PTY_ONLY_KINDS:
            self.pty_check.setChecked(True)
            self.pty_check.setEnabled(False)
        else:
            self.pty_check.setEnabled(HAS_CONPTY)
        self._form.setRowVisible(self.pty_check, kind not in PTY_ONLY_KINDS)
        self._form.setRowVisible(self._role_row, is_ai)
        self._validate()
        self._set_count(self._count)  # the resume picker may have come or gone
        self._refresh_lane_check()

    def _populate_accounts(self, key: str) -> bool:
        """Fill the Account picker for provider `key`, starting on the
        account Accounts and Integrations picked for new agents. True when
        there is a choice to show (more than the main login)."""
        self.account_combo.clear()
        registry = accounts.load()
        rows = registry.accounts(key)
        if key not in accounts.SWITCHABLE or len(rows) < 2:
            return False
        active = registry.active(key)
        for acc in rows:
            text = acc.label
            if not accounts.has_login(acc):
                text += " (not signed in)"
            self.account_combo.addItem(text, acc.id)
            if acc.id == active:
                self.account_combo.setCurrentIndex(
                    self.account_combo.count() - 1)
        return True

    def _picked_account(self, key: str):
        """The login the Account picker names, or the main one when it
        shows no choice."""
        acc_id = (self.account_combo.currentData()
                  if self.account_combo.count() else "") or ""
        return accounts.find_account(key, acc_id) or accounts.main_account(key)

    def _follow_account_pick(self) -> None:
        """Another login picked: list its catalog, keeping the model when
        that login offers it too."""
        kind = self._kind()
        key = AI_KINDS.get(kind)
        if (key not in account_fallback.PER_LOGIN_CATALOG
                and key not in account_fallback.PLAN_GATED):
            return
        self._redraw_models(providers.get(key))

    def _redraw_models(self, prov) -> None:
        """Fill the Model picker again, keeping the pick when the picked
        login offers it. A default model the first list greyed out wins
        when this login offers it, unless the user picked by hand."""
        was = self.model_combo.currentData()
        picked = self._model_picked
        default = self._default_for(self._kind())
        self.model_combo.blockSignals(True)
        self._populate_models(prov)
        if ((picked or not default or prov is None or prov.key == "claude"
                or not self._select_enabled(self.model_combo,
                                            default["model"]))
                and self._select_enabled(self.model_combo, was)):
            self._model_picked = picked
        self.model_combo.blockSignals(False)
        if prov is not None and prov.key == "claude":
            # a pick the new login lacks falls back to the start model
            self._follow_resume_pick()

    def _populate_models(self, prov) -> None:
        self.model_combo.clear()
        if prov and prov.key == "gemini":
            self._populate_gemini_models()
            return
        if prov and prov.key in account_fallback.PLAN_GATED:
            self._populate_plan_models(prov)
            return
        if prov and prov.key in account_fallback.PER_LOGIN_CATALOG:
            # the picked login's own catalog: its plan decides what it lists
            models = account_fallback.model_catalog(
                prov.key, self._picked_account(prov.key))
        else:
            models = prov.models if prov else ()
        for label, value in models:
            self.model_combo.addItem(label, value)

    def _populate_plan_models(self, prov) -> None:
        """Codex and Claude rows for the picked login: what its plan
        includes, then a separator and the models it lacks, greyed out and
        unselectable, each saying why (account_fallback.model_choices)."""
        account = self._picked_account(prov.key)
        if prov.key == "openai":
            self._ensure_codex_checked(account)
        combo = self.model_combo
        model = combo.model()
        faint = QColor(ui_theme.Palette.TEXT_FAINT)
        separated = False
        for label, value, state in account_fallback.model_choices(
                prov.key, account):
            if state == providers.MODEL_OK:
                combo.addItem(label, value)
                continue
            if not separated:
                combo.insertSeparator(combo.count())
                separated = True
            combo.addItem(f"{label} ({providers.UNAVAILABLE_NOTE})", None)
            item = model.item(combo.count() - 1)
            item.setEnabled(False)
            item.setForeground(faint)
            item.setToolTip(self._plan_tip(prov.key, label))
        if prov.key == "claude":
            self._name_claude_default(
                combo, self._claude_default_model(), "/model",
                "--model", "run /model in a terminal and choose Default")
            self._model_picked = False

    @staticmethod
    def _plan_tip(key: str, label: str) -> str:
        if key == "openai":
            return (f"{label} is in Codex's model list, but the login "
                    "picked under Account doesn't include it (OpenAI "
                    "leaves it out of that plan's models). Upgrade the "
                    "plan or pick another account to use it.")
        return (f"The Claude subscription picked under Account doesn't "
                f"include {label}. Upgrade the plan, turn on extra usage "
                "or pick another account to use it.")

    def _ensure_codex_checked(self, account) -> None:
        """Ask `codex debug models` which models `account`'s plan includes,
        once per login per dialog, off the GUI thread. The picker opens on
        the login's cached list (or, with none, every model) and
        `_on_codex_checked` redraws it. Asked every dialog, like agy: a plan
        changed while AI Hive runs shows up on the next New Agent."""
        home = accounts.home_of(account)
        if (not home or home in self._codex_checked or self._codex_checking
                or not providers.detected("openai")):
            return
        self._codex_checked.add(home)
        self._codex_checking = home
        from .self_update_dialog import Job
        self._codex_job = Job(lambda: providers.fetch_codex_models(home),
                              self, name="ai-hive-codex-models", poll_ms=50)
        self._codex_job.finished.connect(self._on_codex_checked)
        self._codex_job.start()

    def _on_codex_checked(self, _result) -> None:
        self._codex_checking = ""
        if self._kind() != AgentKind.OPENAI:
            return
        # another login picked meanwhile asks for its own list now
        self._redraw_models(providers.get("openai"))

    def _ensure_gemini_checked(self, detected: bool) -> None:
        """Ask `agy models` which models the signed-in plan includes, once per
        dialog. It answers in about a second, so the picker opens on the last
        answer (or the plain catalog) and `_on_gemini_checked` redraws it. A
        new ask every dialog: a plan changed while AI Hive runs shows up on
        the next New Agent."""
        if self._gemini_check is not None or not detected:
            return
        self._gemini_check = "running"
        from .self_update_dialog import Job
        self._gemini_job = Job(providers.fetch_gemini_models, self,
                               name="ai-hive-gemini-models", poll_ms=50)
        self._gemini_job.finished.connect(self._on_gemini_checked)
        self._gemini_job.start()

    def _on_gemini_checked(self, _result) -> None:
        self._gemini_check = "done"
        if self._kind() != AgentKind.GEMINI:
            return
        # keep the user's pick unless their plan turned out not to have it.
        # A default model that waited for this answer wins when the plan has
        # it and nothing was picked by hand.
        keep = self.model_combo.currentData()
        default = self._default_for(AgentKind.GEMINI)
        self.model_combo.blockSignals(True)
        self.model_combo.clear()
        self._populate_gemini_models()
        if (self._model_picked or not default
                or not self._select_enabled(self.model_combo,
                                            default["model"])):
            self._select_enabled(self.model_combo, keep)
        self.model_combo.blockSignals(False)

    def _populate_gemini_models(self) -> None:
        """Gemini rows: what the plan includes, then a separator and the
        catalog models it lacks, greyed out and unselectable, each saying
        why. With nothing known about the plan, the plan-only families stay
        greyed without a verdict: while `agy models` is being asked a faint
        row above them says so, after a failed ask they say it wasn't
        checked."""
        combo = self.model_combo
        model = combo.model()
        faint = QColor(ui_theme.Palette.TEXT_FAINT)

        def add_grey(text: str, tip: str) -> None:
            combo.addItem(text, None)
            item = model.item(combo.count() - 1)
            item.setEnabled(False)
            item.setForeground(faint)
            item.setToolTip(tip)

        checking = self._gemini_check == "running"
        separated = False
        for label, value, state in providers.gemini_model_choices():
            if state == providers.GEMINI_OK:
                combo.addItem(label, value)
                continue
            if not separated:
                combo.insertSeparator(combo.count())
                separated = True
                if state == providers.GEMINI_UNKNOWN and checking:
                    add_grey("Checking which models your subscription "
                             "includes…",
                             "Asking `agy models`. Models your plan "
                             "doesn't include will be greyed out in a "
                             "moment.")
            if state == providers.GEMINI_UNAVAILABLE:
                add_grey(f"{label} ({providers.GEMINI_UNAVAILABLE_NOTE})",
                         f"{label} is in agy's model list, but the "
                         "Google account agy is signed in with doesn't "
                         "include it (`agy models` leaves it out). Upgrade "
                         "the plan or sign in with another account to use "
                         "it.")
            elif checking:
                add_grey(label, "Waiting for `agy models` to say whether "
                         "your plan includes it.")
            else:
                add_grey(f"{label} (subscription not checked)",
                         "AI Hive couldn't ask `agy models` which models "
                         "your subscription includes, and this model's "
                         "launch name comes from that list. Check that "
                         "agy is installed and signed in, then open New "
                         "Agent again.")

    def _follow_grok_efforts(self) -> None:
        if self._kind() != AgentKind.GROK or not self.effort_combo.count():
            return
        was = self.effort_combo.currentData()
        self._populate_efforts(providers.get("grok"))
        self._select_enabled(self.effort_combo, was)

    def _populate_efforts(self, prov) -> None:
        self.effort_combo.clear()
        home = (accounts.home_of(self._picked_account("grok"))
                if prov.key == "grok" else "")
        for tok in providers.provider_efforts(
                prov.key, self.model_combo.currentData() or "", home):
            self.effort_combo.addItem(tok.capitalize() if tok else "Default", tok)
        if prov.key == "claude":
            self._effort_picked = False
            self._follow_resume_pick()
        # Ultracode isn't a launch flag (claude --effort only takes
        # low/medium/high/xhigh/max); it's an in-session mode. Show it, greyed
        # out, so users know to enable it manually in the terminal.
        if prov.native_flags and prov.key == "claude":
            self.effort_combo.addItem(
                "Ultracode (activate manually in terminal, model-dependent)", None)
            model = self.effort_combo.model()
            item = model.item(self.effort_combo.count() - 1)
            item.setEnabled(False)  # visible but non-selectable

    def _follow_resume_pick(self) -> None:
        """Claude starts a fresh conversation on its start pick
        (`_claude_start`): Opus 5.6 at High unless the user made another
        setup the default. The CLI's own default can be xhigh, more than
        most tasks need. A resumed conversation starts on Default
        instead, so claude restores the model it was saved with rather than
        being switched by a flag nobody asked for. A Model or Effort the
        user picked by hand stays. The start effort goes with the start
        model only: a model the user picked by hand starts on its own saved
        effort (Default), since claude saves /effort per model."""
        if self._kind() != AgentKind.CLAUDE:
            return
        fresh = not self._resume_id()
        start_model, start_effort = self._claude_start()
        if not self._model_picked:
            self.model_combo.setCurrentIndex(max(0, self.model_combo.findData(
                start_model if fresh else "")))
        if not self._effort_picked:
            on_start = (fresh and self.model_combo.currentData()
                        == start_model)
            self.effort_combo.setCurrentIndex(max(0, self.effort_combo.findData(
                start_effort if on_start else "")))
        self._name_effort_default()

    def _default_for(self, kind) -> dict:
        """The saved default when it is for `kind`, else {}. None for a
        conversation the search found, which keeps the model it was on;
        Claude's (`_follow_resume_pick`) already knows a resume."""
        if self._resume is not None and kind != AgentKind.CLAUDE:
            return {}
        if self._default and kind is not None and \
                self._default["kind"] == AgentKind(kind).value:
            return self._default
        return {}

    def _claude_start(self) -> tuple:
        """(model, effort) a fresh Claude agent starts on: the saved
        default's, or Opus 5.6 at High (providers.CLAUDE_START_*) with no
        default or when the picked login doesn't offer its model."""
        default = self._default_for(AgentKind.CLAUDE)
        if default and self.model_combo.findData(default["model"]) >= 0:
            return default["model"], default["effort"]
        return providers.CLAUDE_START_MODEL, providers.CLAUDE_START_EFFORT

    @staticmethod
    def _select_enabled(combo, value) -> bool:
        """Select the row holding `value` when there is one the user could
        pick (not greyed out). True when it did."""
        i = combo.findData(value) if value is not None else -1
        if i < 0 or not combo.model().item(i).isEnabled():
            return False
        combo.setCurrentIndex(i)
        return True

    def default_setup(self) -> dict:
        """What OK makes the default for new agents, or {} when the box
        is not ticked. A resume's automatic Default is saved as the fresh
        start pick, like Ctrl+Shift+T repeats it (`repeat_pick`)."""
        if not self.default_check.isChecked():
            return {}
        model, effort = self.repeat_pick() or ("", "")
        mode = (self.mode_combo.currentData() or ""
                if not self.mode_combo.isHidden() else "")
        return clean_agent_default({
            "kind": AgentKind(self._kind()).value, "model": model, "effort": effort,
            "permission_mode": mode})

    def repeat_pick(self) -> tuple:
        """(model, effort) for Ctrl+Shift+T to repeat. That always starts a
        new conversation, so a resume's automatic Default becomes the fresh
        start pick again; a hand pick is kept. () for a non-AI agent."""
        if not self._is_ai():
            return ()
        model = self.model_combo.currentData() or ""
        effort = (self.effort_combo.currentData() or ""
                  if not self.effort_combo.isHidden() else "")
        if self._kind() == AgentKind.CLAUDE and self._resume_id():
            start_model, start_effort = self._claude_start()
            if not self._model_picked:
                model = start_model
            if not self._effort_picked:
                effort = start_effort if model == start_model else ""
        return model, effort

    def _name_effort_default(self) -> None:
        """Name the effort Default for the model picked above it. claude
        2.1.316 saves /effort per model, so Opus at xhigh and Sonnet at high
        are both "the saved effort" (providers.user_default_effort)."""
        if self._kind() != AgentKind.CLAUDE:
            return
        model = self.model_combo.currentData() or ""
        self._name_claude_default(
            self.effort_combo, providers.user_default_effort(model),
            "/effort", "--effort", "run /effort auto in a terminal")

    @staticmethod
    def _claude_default_model() -> str:
        """The saved /model pick as the picker labels it ("opus" -> "Opus
        5.5"), or "" when nothing is saved."""
        return transcripts.claude_model_label(providers.user_default_model())

    @staticmethod
    def _name_claude_default(combo, saved: str, command: str, flag: str,
                             reset: str) -> None:
        """Say on the Default entry what Claude will run. Default launches
        without `flag`, so the CLI uses the pick `command` last saved from
        ANY terminal, not Anthropic's recommendation; users read it as the
        previous agent's settings carrying over. No launch flag undoes a
        saved pick (providers.user_default_effort), so the label says it."""
        i = combo.findData("")
        if i < 0:
            return
        if saved:
            combo.setItemText(i, f"Default ({saved}, saved by {command})")
            tip = (f"Launches without {flag}, so Claude uses the pick "
                   f"{command} last saved in any terminal. To go back to "
                   f"the recommended default, {reset}.")
        else:
            combo.setItemText(i, "Default (recommended)")
            tip = (f"Launches without {flag}, so Claude picks its "
                   f"recommended default. A {command} pick in any terminal "
                   f"becomes the new default.")
        combo.setItemData(i, tip, Qt.ItemDataRole.ToolTipRole)

    def _populate_modes(self, prov) -> None:
        # populate once so a user's choice survives toggling Type away and back
        if self.mode_combo.count() or prov is None:
            return
        for label, value in prov.permission_modes:
            self.mode_combo.addItem(label, value)  # index 0 = "" = default
        default = self._default_for(AgentKind(prov.key))
        if default:
            self._select_enabled(self.mode_combo, default["permission_mode"])
        # Default launches with no --permission-mode, which claude 2.1.316
        # starts in auto, not ask-each-time: name what it resolves to
        mode = providers.permission_mode_display(
            providers.user_default_permission_mode(self._cwd))
        i = self.mode_combo.findData("")
        if i >= 0:
            self.mode_combo.setItemText(i, f"Default ({mode})")
            self.mode_combo.setItemData(
                i, "Launches without --permission-mode, so Claude starts in "
                   "the mode your Claude settings name "
                   "(permissions.defaultMode), else its own default. Pick "
                   "Manual to be asked before each action.",
                Qt.ItemDataRole.ToolTipRole)

    @staticmethod
    def _supplier(value):
        """`value` when it is a callable, else one that returns it."""
        if callable(value):
            return value
        fixed = frozenset(value or ())
        return lambda: fixed

    def resume_pending(self) -> bool:
        """True while the resume list is being read."""
        return self._resume_job is not None

    def _ensure_resume_loaded(self) -> None:
        """Start reading the resume picker's list, once per dialog: every past
        conversation in this workspace's folder and in the repo's lanes. The
        worker returns plain tuples and `_on_resume_read` fills the picker
        on the GUI thread."""
        if self._resume_loaded:
            return
        self._resume_loaded = True
        self.resume_combo.clear()
        self.resume_combo.addItem("Loading conversations…", None)
        self.resume_combo.setEnabled(False)
        cwd, repo = self._cwd, self._repo_root
        # what is busy now never makes the list, so the read skips parsing
        # it. `_on_resume_read` filters again for what turned busy meanwhile
        skip_ids = frozenset(self._busy_ids())
        skip_roots = tuple(r for r in self._live_lane_roots() if r)

        def read() -> list:
            # no Qt in here. lane_conversations reads transcripts under
            # ~/.claude and never a lane folder, so it needs no lane lock
            from app import session_sync
            rows = []              # (mtime, preview, session id, lane or None)
            if cwd:
                rows += [(c.mtime, c.preview, c.session_id, None)
                         for c in session_sync.conversation_previews(cwd)]
            if repo:
                rows += [(c.mtime, c.preview, c.session_id, c)
                         for c in lanes.lane_conversations(
                             repo, exclude_roots=skip_roots,
                             exclude_ids=skip_ids)]
            return rows

        from .self_update_dialog import Job
        # the user waits on this one with OK off: poll faster than the
        # update check's 80 ms, for the 0.1 to 0.3 s the read takes
        self._resume_job = Job(read, self, name="ai-hive-resume-list",
                               poll_ms=15)
        self._resume_job.finished.connect(self._on_resume_read)
        self._resume_job.start()

    def _on_resume_read(self, rows) -> None:
        """Fill the picker: 'New conversation' plus the conversations read,
        newest first. The busy ids and live lanes are asked for now, not when
        the read started: resuming a conversation a running agent holds
        races it and truncates its transcript, and a lane that still has a
        card isn't up for revival."""
        if self._resume_job is None:
            return              # the dialog closed first
        self._resume_job = None
        if not isinstance(rows, list):
            # both readers promise never to raise, so this is a bug. Offer a
            # fresh conversation, and leave a trace: an empty picker alone
            # looks like a folder with nothing to resume
            self._audit(f"RESUME-LIST-FAIL {type(rows).__name__}: {rows}")
            rows = []
        busy = set(self._busy_ids())
        live = [r for r in self._live_lane_roots() if r]
        self.resume_combo.clear()
        self.resume_combo.addItem("New conversation", "")
        for mtime, preview, sid, conv in sorted(rows, key=lambda r: r[0],
                                                reverse=True):
            if sid in busy:
                continue  # a running agent holds it, and two would race it
            if conv is not None:
                if any(lanes.same_path(conv.root, r) for r in live):
                    continue
                self._lane_convs[sid] = conv
            when = time.strftime("%b %d %H:%M", time.localtime(mtime))
            full = preview or "(empty session)"
            preview = full if len(full) <= 48 else full[:47] + "…"
            where = f"lane {conv.lane_name}  ·  " if conv is not None else ""
            self.resume_combo.addItem(f"{when}  ·  {where}{preview}", sid)
            self.resume_combo.setItemData(
                self.resume_combo.count() - 1, f"{where}{full}",
                Qt.ItemDataRole.ToolTipRole)
        self.resume_combo.setEnabled(True)
        if self._kind() == AgentKind.CLAUDE and self.resume_combo.count() <= 1:
            for w in self._resume_widgets:
                w.setVisible(False)
        self._validate()
        self._set_count(self._count)
        self._refresh_lane_check()
        if self.isVisible():
            self._refit()

    def _refit(self) -> None:
        """Size the open dialog to its contents again, around the same
        center. It opened sized for "Loading conversations"; the list
        widens the picker, or its row goes, and a shown window keeps its
        size on its own."""
        center = self.frameGeometry().center()
        self.layout().activate()    # adjustSize alone reads the stale hint
        self.adjustSize()
        self.move(self.pos() + center - self.frameGeometry().center())

    def done(self, r: int) -> None:
        # a list that arrives after the dialog closed is dropped: its Job
        # goes now, timer and all
        job, self._resume_job = self._resume_job, None
        if job is not None:
            job.deleteLater()
        super().done(r)

    def _resume_id(self) -> str:
        return (self.resume_combo.currentData() or ""
                if not self.resume_combo.isHidden() else "")

    def revive_lane(self):
        """The lane conversation picked under Conversation
        (lanes.LaneConversation), or None. Works whatever the lanes toggles
        say: it restores existing work, it creates no new isolation."""
        return self._lane_convs.get(self._resume_id())

    def wants_lane(self) -> bool:
        """True when OK should give each new agent its own lane."""
        return (self.lane_check is not None and self.lane_check.isEnabled()
                and self.lane_check.isChecked() and self.revive_lane() is None
                and self.join_lane() is None)

    def join_lane(self):
        """The existing lane picked under Share lane (a lane record), or
        None for no sharing."""
        cb = self.join_combo
        if cb is None or not cb.isEnabled():
            return None
        return cb.currentData() or None

    def _on_lane_toggled(self, on: bool) -> None:
        if self.lane_check is not None and self.lane_check.isEnabled():
            self._lane_wanted = bool(on)
            if not on and self.role() == "integrator":
                self.role_checks["integrator"].setChecked(False)

    def role(self) -> str:
        """The role OK gives the new agent: "integrator", "planner" or ""."""
        return next((r for r, box in self.role_checks.items()
                     if box.isEnabled() and box.isChecked()), "")

    def _on_role_toggled(self, role: str, on: bool) -> None:
        if on:
            for other, box in self.role_checks.items():
                if other != role:
                    box.blockSignals(True)
                    box.setChecked(False)
                    box.blockSignals(False)
        self._refresh_lane_check()

    def _role_gap(self, role: str, resume_id: str, conv, join) -> str:
        """Why the agent set up here can't have `role`, "" when it can."""
        holder = self._role_holders.get(role)
        if holder:
            return (f"{holder} is this workspace's {role}. The role is free "
                    "again once that agent is closed or its role is removed "
                    "on its card.")
        if not self._is_ai():
            return "Only an AI agent can have a role."
        if conv is not None:
            # its lane may hold work that a role would keep from shipping,
            # and nobody has read it yet (Planning.lane_hold)
            return ("This conversation comes back in its own lane, which may "
                    "hold work that is not shipped yet. Open it first, then "
                    "give it the role on its card.")
        if role == "planner":
            return ""
        gap = INTEGRATOR_GAPS.get(AI_KINDS[self._kind()])
        if gap:
            return gap
        if self.lane_check is None:
            return ("The integrator needs its own lane, and this folder is "
                    "not a git repository.")
        if join is not None:
            return ("The integrator needs a lane of its own, not the one "
                    "picked under Share lane.")
        if resume_id:
            return ("The integrator needs its own lane, and a past "
                    "conversation from the workspace folder resumes there, "
                    "without one.")
        return ""

    def _refresh_roles(self, resume_id: str, conv, join) -> None:
        """Offer each role where it can apply; one that can't loses its
        tick."""
        tips = {
            "integrator": "Starts this agent as the workspace's integrator, "
                          "in its own lane. When you ask it to, it merges the "
                          "finished lanes and ships them in one pull "
                          "request.",
            "planner": "Starts this agent as the workspace's Planner. Tell "
                       "it in its chat what you want built: it asks you what "
                       "matters, writes the plan and has your Collaborators "
                       "check it. It builds nothing."}
        for role, box in self.role_checks.items():
            gap = self._role_gap(role, resume_id, conv, join)
            box.blockSignals(True)
            if gap:
                box.setChecked(False)
            box.setEnabled(not gap)
            box.blockSignals(False)
            box.setToolTip(gap or tips[role])
        self._set_count(self._count)

    def _refresh_lane_check(self) -> None:
        cb = self.lane_check
        resume_id = self._resume_id()
        conv = self._lane_convs.get(resume_id) if resume_id else None
        join = self._refresh_join(resume_id)
        self._refresh_roles(resume_id, conv, join)
        if cb is None:
            return
        cb.blockSignals(True)
        if join is not None:
            cb.setText("Own lane (git worktree)")
            cb.setChecked(False)
            cb.setEnabled(False)
            tip = (f"This agent shares the lane {join['root']} (branch "
                   f"{join['branch']}) picked under Share lane.")
        elif conv is not None:
            cb.setText("Resumes in its own lane")
            cb.setChecked(True)
            cb.setEnabled(False)
            tip = (f"This conversation started in the lane {conv.root} "
                   f"(branch {conv.branch}) and resumes there.")
        else:
            cb.setText("Own lane (git worktree)")
            if self._kind() not in LANE_KINDS:
                reason = LANE_KINDS_TEXT
            elif self._kind() == AgentKind.MUSE and self._nested_in:
                reason = ("Muse reads its lane rules at its workspace's "
                          "top folder, so a Muse agent gets a lane only in "
                          "a workspace at the repository's top folder.")
            elif (self._kind() == AgentKind.MUSE
                  and _muse_lane_blocked(self._repo_root)):
                reason = ("This repository tracks its own AGENTS.md, the "
                          "file Muse reads its rules from, so a Muse agent "
                          "can't be given its lane rules here.")
            elif resume_id:
                reason = ("A past conversation from the workspace folder "
                          "resumes there, without a lane.")
            else:
                reason = ""
            cb.setChecked(not reason and (self._lane_wanted
                                          or self.role() == "integrator"))
            cb.setEnabled(not reason)
            tip = reason or (
                "Give this agent its own git worktree and branch beside the "
                "repository, so agents cannot overwrite or reset each other's "
                "work. Each agent opened at once gets its own lane.")
            if not reason and self._nested_in:
                tip = (f"This folder is inside the repository at "
                       f"{self._nested_in}. A lane copies the whole "
                       f"repository.\n\n{tip}")
        cb.setToolTip(tip)
        cb.blockSignals(False)

    def _refresh_join(self, resume_id: str):
        """Enable Share lane where it can apply, and return the lane it
        picks, or None."""
        jc = self.join_combo
        if jc is None:
            return None
        if self._kind() not in LANE_KINDS:
            reason = LANE_KINDS_TEXT
        elif self._kind() == AgentKind.MUSE:
            reason = ("A Muse agent's lane rules are the AGENTS.md in its "
                      "lane, which another agent there would read as its "
                      "own, so a Muse agent works in a lane of its own.")
        elif resume_id:
            reason = ("A past conversation resumes where it started. Sharing "
                      "a lane starts a new conversation.")
        else:
            reason = ""
        jc.blockSignals(True)
        if reason:
            jc.setCurrentIndex(0)
        jc.setEnabled(not reason)
        jc.blockSignals(False)
        jc.setToolTip(reason or (
            "Put this agent in a lane another agent already works in: the "
            "same worktree and branch. They commit, review and flag \"Task "
            "done\" there exactly as in a lane of their own, so ask them to "
            "keep to their own files."))
        return self.join_lane()

    def _validate(self) -> None:
        ok = True
        if self._needs_program():
            ok = bool(self.program_edit.text().strip())
        elif self._kind() == AgentKind.TERMINAL_ADMIN:
            # with no way to elevate inside a console it would only open
            # sudo's error, or a terminal that is not admin
            ok = bool(terminals.admin_route()[1])
        elif self._is_ai() and not self.command_edit.isHidden():
            # undetected AI needs a runnable command; detected native (Claude) is fine
            prov = providers.get(AI_KINDS[self._kind()])
            if not providers.detected(prov.key):
                ok = bool(self.command_edit.text().strip())
        self._ok_btn.setEnabled(ok)

    def _browse(self) -> None:
        pattern = ("Python scripts (*.py);;All files (*)"
                   if self._kind() == AgentKind.PYTHON_SCRIPT else
                   "Programs (*.exe *.bat *.cmd);;All files (*)")
        path, _ = QFileDialog.getOpenFileName(self, "Choose program", "", pattern)
        if path:
            self.program_edit.setText(path)

    def result_spec(self, cwd: str, *, resolve=None):
        kind = self._kind()
        name = self.name_edit.text().strip() or "Agent"
        if self._is_ai():
            model = self.model_combo.currentData() or ""
            effort = (self.effort_combo.currentData() or ""
                      if not self.effort_combo.isHidden() else "")
            mode = (self.mode_combo.currentData() or ""
                    if not self.mode_combo.isHidden() else "")
            custom = (self.command_edit.text().strip()
                      if not self.command_edit.isHidden() else "")
            extra = QProcess.splitCommand(self.args_edit.text().strip()) \
                if not self.args_edit.isHidden() else []
            spec = build_spec(kind, name, cwd=cwd, model=model, effort=effort,
                              permission_mode=mode,
                              custom_command=custom, args=extra, resolve=resolve)
            if not self.account_combo.isHidden():
                spec.account = self.account_combo.currentData() or ""
            # resume a chosen past conversation: pin it and launch --resume <id>
            resume_id = (self.resume_combo.currentData()
                         if not self.resume_combo.isHidden() else "")
            if resume_id:
                spec.session_id = resume_id
                spec.resume = True
                # the closed card may have been the Planner or the
                # integrator, and this one starts as whatever it is now
                spec.fresh_prompt = resume_id
                conv = self._lane_convs.get(resume_id)
                if conv is not None:
                    # a lane conversation resumes in its lane, at the path it
                    # started in, never in the workspace folder
                    spec.lane = conv.lane_dict()
                    spec.cwd = conv.cwd
            return spec
        program = self.program_edit.text().strip()
        args = QProcess.splitCommand(self.args_edit.text().strip())
        pty = self.pty_check.isChecked() and HAS_CONPTY
        return build_spec(kind, name, cwd=cwd, program=program, args=args, pty=pty)

    def result_specs(self, cwd: str) -> list:
        """One fresh spec per agent the stepper asked for. The first keeps the
        typed name; the rest count on from it ("Agent 4" -> "Agent 5", 6...;
        "Reviewer" -> "Reviewer 2", 3...)."""
        if self._count == 1:
            return [self.result_spec(cwd=cwd)]
        resolve = functools.cache(providers.resolve_program)
        specs = [self.result_spec(cwd=cwd, resolve=resolve)
                 for _ in range(self._count)]
        m = re.fullmatch(r"(.*\S)\s+(\d+)", specs[0].name)
        base, first = (m.group(1), int(m.group(2))) if m else (specs[0].name, 1)
        for i, spec in enumerate(specs[1:], start=1):
            spec.name = f"{base} {first + i}"
        return specs


# what unblocks an agent whose dropped Enter left typed text in its box
# (TerminalAgent.typed_text_left): nudge refuses until a line is submitted
LEFT_TEXT_HELP = ("Press Enter in its card to send that text, or clear it "
                  "and press Enter.")


def _sent_now(agent, mid: str, ok: bool) -> None:
    """Send now's outcome. A module function, not a dialog method: the
    dialog may be closed before the Enter goes."""
    agent.set_scheduled_in_flight(mid, False)
    if ok:
        agent.mark_scheduled_sent(mid)
    elif agent.typed_text_left():
        agent.notice(f"[scheduled message NOT sent: its Enter could not go "
                     f"in, so its text is left in the input box. "
                     f"{LEFT_TEXT_HELP}]")


class ScheduleMessageDialog(QDialog):
    """Compose a message now, choose when it is typed in.

    Opened by Ctrl+Shift+Enter in an agent's terminal (prefilled with whatever
    was typed) or from the card's ⏱ tray button (empty). It doubles as the
    manage view: everything already queued for this agent is listed with a
    cancel button, and a MISSED entry can be sent immediately or dismissed.

    The prefill is INFERRED from the painted input box, which can come up short
    on a very long horizontally-scrolled line, so it is shown in an editable box
    rather than scheduled behind the user's back. That is the whole reason this
    is a dialog and not a silent hotkey.

    Three ways to say when, one at a time: In a delay, At a clock time, or
    When other agents' lanes are ready (`WhenPanel`, needs `events`, the
    window's EventWaits). It produces a (text, due_ts) pair or an EventWait,
    and the window does the scheduling, so headless tests never need it.
    """

    PRESETS = [("5m", 300), ("15m", 900), ("30m", 1800),
               ("1h", 3600), ("2h", 7200)]

    @perf_section("dialog")
    def __init__(self, agent, parent=None, prefill: str = "", events=None):
        super().__init__(parent)
        self.agent = agent
        self.events = events
        self._due_ts = None
        self._wait = None
        self.editing_id: str | None = None      # a timed message...
        self.editing_wait: str | None = None    # ...or one waiting for lanes
        self.setWindowTitle(f"Send later to {agent.spec.name}")
        self.setMinimumWidth(460)

        root = QVBoxLayout(self)
        root.addWidget(QLabel("Message", self))
        self.text_edit = QPlainTextEdit(prefill or "", self)
        self.text_edit.setPlaceholderText(
            "what to type into this agent when it is time")
        self.text_edit.setMinimumHeight(90)
        root.addWidget(self.text_edit)

        modes = QHBoxLayout()
        modes.addWidget(QLabel("Start", self))
        self.mode_in = QPushButton("In…", self)
        self.mode_at = QPushButton("At…", self)
        self.mode_when = QPushButton("When…", self)
        self._modes = QButtonGroup(self)
        for btn in (self.mode_in, self.mode_at, self.mode_when):
            btn.setObjectName("ScheduleMode")
            btn.setCheckable(True)
            self._modes.addButton(btn)
            modes.addWidget(btn, 1)
        self.mode_in.setToolTip("After a delay")
        self.mode_at.setToolTip("At a time of day")
        self.mode_when.setToolTip(
            "Once other agents' work is committed, done or merged"
            if events is not None else "Not available here")
        self.mode_when.setEnabled(events is not None)
        root.addLayout(modes)

        self.in_box = QWidget(self)
        in_lay = QVBoxLayout(self.in_box)
        in_lay.setContentsMargins(0, 0, 0, 0)
        root.addWidget(self.in_box)
        presets = QHBoxLayout()
        presets.addWidget(QLabel("Send in:", self))
        for label, seconds in self.PRESETS:
            btn = QPushButton(label, self)
            btn.setObjectName("SchedulePreset")
            btn.clicked.connect(
                lambda _checked=False, s=seconds: self._set_preset(s))
            presets.addWidget(btn)
        presets.addStretch(1)
        in_lay.addLayout(presets)

        custom = QHBoxLayout()
        in_lay.addLayout(custom)
        self.at_box = QWidget(self)
        at_lay = QHBoxLayout(self.at_box)
        at_lay.setContentsMargins(0, 0, 0, 0)
        root.addWidget(self.at_box)
        self.delay_edit = QLineEdit(self)
        self.delay_edit.setPlaceholderText("45m, 1h30, 2:15")
        self.delay_edit.setToolTip(
            "A delay from now. A bare number means minutes.")
        self.clock_edit = QLineEdit(self)
        self.clock_edit.setPlaceholderText("03:30")
        self.clock_edit.setToolTip(
            "A wall-clock time. A time already past today means tomorrow.")
        custom.addWidget(QLabel("or in", self))
        custom.addWidget(self.delay_edit, 1)
        at_lay.addWidget(QLabel("Send at", self))
        at_lay.addWidget(self.clock_edit, 1)

        self.when_panel = None
        if events is not None:
            self.when_panel = WhenPanel(events, agent, self)
            root.addWidget(self.when_panel)

        # says exactly when this will fire, so "at 3" is never ambiguous
        self.when_label = QLabel("", self)
        self.when_label.setObjectName("ScheduleWhen")
        self.when_label.setWordWrap(True)
        root.addWidget(self.when_label)

        self.pending_box = QVBoxLayout()
        root.addLayout(self.pending_box)

        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel, self)
        self.buttons.button(
            QDialogButtonBox.StandardButton.Ok).setText("Schedule")
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        root.addWidget(self.buttons)

        self.text_edit.textChanged.connect(self._revalidate)
        # the two time fields are alternatives: typing in one clears the other,
        # so there is never a hidden second answer deciding the fire time
        self.delay_edit.textEdited.connect(lambda *_: self._on_time_edited(True))
        self.clock_edit.textEdited.connect(lambda *_: self._on_time_edited(False))
        self._set_preset(self.PRESETS[0][1])
        self._modes.buttonClicked.connect(self._on_mode_clicked)
        if self.when_panel is not None:
            self.when_panel.changed.connect(self._revalidate)
            # the lanes move while the user writes
            self._lane_timer = QTimer(self)
            self._lane_timer.setInterval(1000)
            self._lane_timer.timeout.connect(self._refresh_lanes)
            self._lane_timer.start()
        self.refresh_pending()
        # the list follows the queue while open: a Send now is done only
        # when its Enter goes in, after the click (_sent_now)
        agent.scheduled_changed.connect(self.refresh_pending)
        agent.scheduled_flight_changed.connect(self.refresh_pending)
        agent.event_status_changed.connect(self.refresh_pending)

    def done(self, r: int) -> None:
        if self.when_panel is not None:
            self._lane_timer.stop()
        # the dialog outlives exec() (parented to the window), so a live
        # connection would rebuild a hidden list on every queue change
        for signal in (self.agent.scheduled_changed,
                       self.agent.scheduled_flight_changed,
                       self.agent.event_status_changed):
            try:
                signal.disconnect(self.refresh_pending)
            except (RuntimeError, TypeError):
                pass
        super().done(r)

    # ------------------------------------------------------------ helpers ---

    def _set_mode(self, btn) -> None:
        """Show one way to say when. The others keep what was typed, except
        that In and At clear each other as they always did."""
        btn.setChecked(True)
        self.in_box.setVisible(btn is self.mode_in)
        self.at_box.setVisible(btn is self.mode_at)
        self.when_label.setVisible(btn is not self.mode_when)
        if self.when_panel is not None:
            self.when_panel.setVisible(btn is self.mode_when)
        # the lane list and its preview sit side by side
        self.setMinimumWidth(700 if btn is self.mode_when else 460)

    def _on_mode_clicked(self, btn) -> None:
        self._set_mode(btn)
        if btn is self.mode_at:
            self.delay_edit.clear()
            self.clock_edit.setFocus()
        elif btn is self.mode_in and not self.delay_edit.text():
            self._set_preset(self.PRESETS[0][1])
        self._revalidate()
        self.adjustSize()

    def _in_when_mode(self) -> bool:
        return self.when_panel is not None and self.mode_when.isChecked()

    def _refresh_lanes(self) -> None:
        if self._in_when_mode():
            self.when_panel.refresh()

    def _set_preset(self, seconds: int) -> None:
        # Write the preset in the DELAY vocabulary ("5m", "1h"), never the
        # countdown one: `format_countdown(300)` is "5:00", and "H:MM" means
        # five HOURS to `parse_delay`. The two formats look alike and mean
        # different things, so a preset must never round-trip through the
        # display format.
        self.delay_edit.setText(f"{seconds // 3600}h" if seconds % 3600 == 0
                                else f"{seconds // 60}m")
        self.clock_edit.clear()
        self._set_mode(self.mode_in)
        self._revalidate()

    def _on_time_edited(self, from_delay: bool) -> None:
        self._set_mode(self.mode_in if from_delay else self.mode_at)
        if from_delay:
            self.clock_edit.clear()
        else:
            self.delay_edit.clear()
        self._revalidate()

    def _resolve_due(self) -> float | None:
        """The chosen fire time, or None when neither field parses. The clock
        wins only when the delay field is empty, which the mutual clearing
        above guarantees."""
        delay = scheduled_send.parse_delay(self.delay_edit.text())
        if delay is not None:
            return time.time() + delay
        return scheduled_send.parse_clock(self.clock_edit.text())

    def _revalidate(self) -> None:
        when = self._in_when_mode()
        self._due_ts = None if when else self._resolve_due()
        has_text = bool(self.text_edit.toPlainText().strip())
        ok = self.buttons.button(QDialogButtonBox.StandardButton.Ok)
        delay, clock = self.delay_edit.text(), self.clock_edit.text()
        self.mode_in.setText(f"In {delay}" if delay else "In…")
        self.mode_at.setText(f"At {clock}" if clock else "At…")
        if when:
            ok.setEnabled(has_text and not self.when_panel.problem())
            return
        ok.setEnabled(has_text and self._due_ts is not None)
        if self._due_ts is None:
            self.when_label.setText("Enter a delay (45m, 1h30, 2:15) or a "
                                    "time (03:30).")
            return
        left = scheduled_send.format_countdown(self._due_ts - time.time())
        self.when_label.setText(
            f"Sends {scheduled_send.format_clock(self._due_ts)}, in {left}.")

    def refresh_pending(self) -> None:
        """(Re)build the list of what this agent is already holding."""
        while self.pending_box.count():
            item = self.pending_box.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
            elif item.layout() is not None:
                self._clear_layout(item.layout())
        held = self.agent.scheduled_messages()
        waits = self.agent.event_waits()
        if not held and not waits:
            return
        self.pending_box.addWidget(
            QLabel(f"Already queued ({len(held) + len(waits)})", self))
        for msg in held:
            self.pending_box.addLayout(self._pending_row(msg))
        for wait in waits:
            self.pending_box.addLayout(self._wait_row(wait))

    def _clear_layout(self, layout) -> None:
        while layout.count():
            item = layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
            elif item.layout() is not None:
                self._clear_layout(item.layout())
        layout.deleteLater()

    def _pending_row(self, msg):
        row = QHBoxLayout()
        missed = msg.state == scheduled_send.MISSED and not msg.in_flight
        when = ("sending" if msg.in_flight else "missed" if missed
                else scheduled_send.format_countdown(msg.seconds_left()))
        label = QLabel(f"{when}  {_snippet(msg.text, 60)}", self)
        label.setToolTip(f"{scheduled_send.format_clock(msg.due_ts)}\n{msg.text}")
        row.addWidget(label, 1)
        if msg.in_flight:
            # typed already, its Enter on the way: nothing left to edit or
            # cancel (TerminalAgent.cancel_scheduled refuses it too)
            return row
        edit = QToolButton(self)
        edit.setText("✏")
        edit.setToolTip("Edit this message or its time")
        edit.clicked.connect(lambda _checked=False, m=msg: self._start_edit(m))
        row.addWidget(edit)
        if missed:
            send_now = QToolButton(self)
            send_now.setText("send now")
            send_now.setToolTip("Type this into the agent right away")
            send_now.clicked.connect(
                lambda _checked=False, m=msg: self._send_now(m))
            row.addWidget(send_now)
        drop = QToolButton(self)
        drop.setText("✕")
        drop.setToolTip("Cancel this message")
        drop.clicked.connect(lambda _checked=False, m=msg: self._cancel(m))
        row.addWidget(drop)
        return row

    def _wait_row(self, wait):
        """A message waiting for lanes: its state, then edit, send now and
        cancel, unless it is being typed in."""
        row = QHBoxLayout()
        label = QLabel(f"{wait.status or wait.waiting_line()}  "
                       f"{_snippet(wait.text, 60)}", self)
        label.setWordWrap(True)
        lines = [f"{s.name}: " + (f"{s.met[:7]}" if s.met
                                  else s.broken or s.note or "waiting")
                 for s in wait.sources]
        label.setToolTip("\n".join(
            [f"{event_wait.trigger_label(wait.trigger, 'its base branch')}, "
             f"{wait.mode} of:", *lines, "", wait.text]))
        row.addWidget(label, 1)
        if wait.state == event_wait.SENDING:
            return row
        for text, tip, act in (
                ("✏", "Edit this message or what it waits for",
                 self._start_edit_wait),
                ("send now", "Send it without waiting any longer",
                 self._send_wait_now),
                ("✕", "Cancel this message", self._cancel_wait)):
            if self.events is None and act != self._cancel_wait:
                continue
            btn = QToolButton(self)
            btn.setText(text)
            btn.setToolTip(tip)
            btn.clicked.connect(lambda _checked=False, a=act, w=wait: a(w))
            row.addWidget(btn)
        return row

    def _start_edit_wait(self, wait) -> None:
        self.editing_id, self.editing_wait = None, wait.id
        self.text_edit.setPlainText(wait.text)
        self.text_edit.setFocus()
        self.when_panel.load(wait)
        self._on_mode_clicked(self.mode_when)
        self._show_editing()

    def _cancel_wait(self, wait) -> None:
        self.agent.drop_event_wait(wait.id)
        if wait.id == self.editing_wait:
            self._cancel_edit()
        self.refresh_pending()

    def _send_wait_now(self, wait) -> None:
        """The user's own say-so, which skips the condition and nothing
        else: a draft, a question or a limit still holds it (EventWaits)."""
        warn = self.events.send_now_warning(self.agent, wait)
        if warn and QMessageBox.question(
                self, "Send now?", f"{warn}\n\nSend it anyway?"
                ) != QMessageBox.StandardButton.Yes:
            return
        why = self.events.send_now(self.agent, wait)
        if why:
            QMessageBox.information(self, "Not sent", why)
        elif wait.id == self.editing_wait:
            self._cancel_edit()
        self.refresh_pending()

    def _show_editing(self) -> None:
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Save")
        self.setWindowTitle(f"Edit message for {self.agent.spec.name}")

    def _start_edit(self, msg) -> None:
        """Load an already-queued message back into the compose form so its
        text and/or fire time can be changed in place, instead of
        cancel-and-recreate (which would silently lose its spot in the
        queue)."""
        self.editing_id, self.editing_wait = msg.id, None
        if self.when_panel is not None:
            self.when_panel.forget()
        self.text_edit.setPlainText(msg.text)
        self.text_edit.setFocus()
        self.text_edit.selectAll()
        remaining = msg.due_ts - time.time()
        if remaining > 0:
            self.delay_edit.setText(f"{max(1, round(remaining / 60))}m")
            self.clock_edit.clear()
            self._set_mode(self.mode_in)
            self._revalidate()
        else:
            self._set_preset(self.PRESETS[0][1])  # missed: the old time is gone
        self._show_editing()

    def _cancel_edit(self) -> None:
        self.editing_id = self.editing_wait = None
        if self.when_panel is not None:
            self.when_panel.forget()
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText(
            "Schedule")
        self.setWindowTitle(f"Send later to {self.agent.spec.name}")

    def _cancel(self, msg) -> None:
        self.agent.cancel_scheduled(msg.id)
        if msg.id == self.editing_id:
            self._cancel_edit()
        self.refresh_pending()

    def _send_now(self, msg) -> None:
        """Deliver a missed message immediately, on the user's say-so.

        Goes through `nudge` exactly as the timed path does, so this can never
        become an assignment. A refusal (the agent is stopped, or another
        message is still going in) leaves the entry alone so it is still
        there to try again. So does an Enter a restart dropped: the entry
        goes only once its Enter was written (`_sent_now`). A saved prompt
        is queued again instead: the draft or approval that held it may
        still be there, and only the tick checks for it."""
        agent, mid = self.agent, msg.id
        if msg.saved:
            agent.retry_scheduled(mid)
            self.refresh_pending()
            return
        if not msg.in_flight and agent.nudge(
                msg.text, lambda ok: _sent_now(agent, mid, ok)):
            agent.set_scheduled_in_flight(mid, True)
        elif agent.typed_text_left():
            QMessageBox.information(
                self, "Not sent",
                f"An earlier message's text is still in "
                f"{agent.spec.name}'s input box, and nothing more is typed "
                f"in after it. {LEFT_TEXT_HELP}")
        self.refresh_pending()

    # -------------------------------------------------------------- result ---

    def accept(self) -> None:
        if self._in_when_mode():
            self.when_panel.refresh()       # armed on what the lanes hold now
            wait = self.result_wait()
            if wait is None:
                self._revalidate()
                return
            if not self._settle_auto_ship(wait):
                return
            self._wait = wait
        super().accept()

    def _settle_auto_ship(self, wait) -> bool:
        """Auto-ship would wait for this agent while this message waits for
        Auto-ship: show it, and offer picked lanes instead. True to go on.
        The user confirms any change in Auto-ship's own dialog."""
        pending = self.when_panel.pending()
        loop = self.events.auto_ship_loop(self.agent, wait, pending)
        if not loop:
            return True
        box = QMessageBox(QMessageBox.Icon.Warning, "This may never be sent",
                          loop, parent=self)
        pick = box.addButton("Pick lanes for Auto-ship…",
                             QMessageBox.ButtonRole.ActionRole)
        anyway = box.addButton("Schedule anyway",
                               QMessageBox.ButtonRole.AcceptRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.exec()
        if box.clickedButton() is anyway:
            return True
        if box.clickedButton() is not pick:
            return False
        self.events.pick_auto_ship(self.agent, pending)
        return not self.events.auto_ship_loop(self.agent, wait, pending)

    def result_wait(self):
        """The EventWait the user set up, or None (another way was picked,
        or it is not complete)."""
        if not self._in_when_mode():
            return None
        text = self.text_edit.toPlainText().strip()
        return self._wait or (self.when_panel.build(text) if text else None)

    def result_message(self) -> tuple[str, float] | None:
        """(text, due_ts), or None when the dialog produced nothing usable."""
        text = self.text_edit.toPlainText().strip()
        if not text or self._due_ts is None:
            return None
        return text, self._due_ts


# how long an idle lane's auto-refresh, refused for local files, waits
# before it tries again with nothing else changed
AUTO_REFRESH_HOLD_S = 300.0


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


def _read_cut_offs(targets) -> list[tuple]:
    """`transcripts.agent_cut_off` for each (agent id, cwd, session id,
    provider; Claude when left out) in `targets`, returned as
    (agent id, cwd, session id, verdict). Runs on the
    startup or periodic scan's worker thread, so plain data in and out."""
    return [(agent_id, cwd, session_id,
             transcripts.agent_cut_off(provider[0] if provider else "claude",
                                       cwd, session_id))
            for agent_id, cwd, session_id, *provider in targets]


def _windows_folder_path(path: str) -> str:
    """`path` made absolute, with each folder name trimmed of the trailing
    dots and spaces Windows would drop when it makes that folder. A name
    that is nothing but dots stays as typed and fails in makedirs."""
    path = os.path.abspath(path)
    if os.name != "nt":
        return path
    drive, rest = os.path.splitdrive(path)
    return drive + os.sep.join(part.rstrip(" .") or part
                               for part in rest.split(os.sep))


def _remove_empty_folders(path: str, top: str) -> None:
    """Remove `path` and each folder above it up to and including `top`,
    while they are empty: the chain New Workspace made for a clone that
    then failed. A folder something else put a file in stays."""
    top = os.path.normcase(os.path.abspath(top))
    path = os.path.abspath(path)
    while True:
        try:
            os.rmdir(path)
        except OSError:
            return
        if os.path.normcase(path) == top or os.path.dirname(path) == path:
            return
        path = os.path.dirname(path)


class NewWorkspaceDialog(QDialog):
    """Choose an existing project folder or clone a GitHub repository's
    default branch (see `clone_default_branch`).

    The Lanes box starts the workspace with its ⎇ Lanes toggle on
    (`Workspace.lanes`), so the first Claude agent opens with Own lane
    ticked and its card offers Make integrator right away. The box needs a
    git repository: an existing folder outside one greys it out
    (`lanes.find_repo_root`, a folder walk, no git), a clone always is one.
    With the Options switch "Lanes in every workspace" on, the box shows
    ticked and locked and sets nothing, so turning that switch off later
    leaves the workspace as the user left it.

    While the box is ticked the team panel (app/widgets/lane_team_panel.py)
    sits under it: start with an integrator, how many implementers of each
    CLI on which model and effort, and who reviews them. The panel is made
    when first shown, so a workspace without lanes never asks the CLIs
    anything. Make this the default (`default`, lane_team.clean_team) saves
    the team, and every later New Workspace opens with Lanes ticked and
    that team. Saved with Lanes unticked it clears the default. A folder
    inside a larger repository starts unticked even then: its lanes would
    copy the whole repository, which the user should choose knowingly.

    A full path to a folder that does not exist yet, as the project folder
    or as the GitHub page's Clone into folder, turns the button into Create
    folder and workspace, and the main window makes the folder
    (`MainWindow._on_add_workspace_clicked`), so a new project needs no trip
    to Explorer first. The check rides the Lanes debounce: one `exists` per
    pause, since a network path can stall each one.
    """

    LANES_TEXT = "Lanes (each agent in its own git worktree)"
    CREATE_TEXT = "Create workspace"
    CREATE_FOLDER_TEXT = "Create folder and workspace"

    @perf_section("dialog")
    def __init__(self, start_dir: str, parent=None, lanes_forced: bool = False,
                 default=None, agent_default=None):
        super().__init__(parent)
        self.setWindowTitle("New Workspace")
        self.setMinimumWidth(480)
        self._lanes_forced = bool(lanes_forced)
        self._default = lane_team.clean_team(default)
        self._agent_default = clean_agent_default(agent_default)
        # the user's tick, kept while greyed out; it starts at the default's
        self._lanes_wanted = bool(self._default)
        self._lanes_touched = False     # ticked or unticked by hand
        self._repo_root = ""    # of the picked folder, "" for a clone
        self._nested_in = ""    # the larger repository the folder is in
        self._muse_checked = ("", False)    # (repo, tracks its AGENTS.md)
        self.team_panel = None  # made when Lanes is first ticked
        # the reviewer rows' models (MainWindow._reviewer_dialog_inputs)
        self._reviewer_inputs = getattr(parent, "_reviewer_dialog_inputs",
                                        None)

        root = QVBoxLayout(self)
        form = QFormLayout()
        self.source_combo = QComboBox(self)
        self.source_combo.addItems(["Existing folder", "GitHub repository"])
        form.addRow("Source", self.source_combo)
        root.addLayout(form)

        self.pages = QStackedWidget(self)
        folder_page = QWidget(self.pages)
        folder_form = QFormLayout(folder_page)
        folder_row = QHBoxLayout()
        self.folder_edit = QLineEdit(start_dir, folder_page)
        folder_browse = QPushButton("Browse…", folder_page)
        folder_browse.clicked.connect(self._browse_folder)
        folder_row.addWidget(self.folder_edit, 1)
        folder_row.addWidget(folder_browse)
        folder_form.addRow("Project folder", folder_row)
        self.pages.addWidget(folder_page)

        repo_page = QWidget(self.pages)
        repo_form = QFormLayout(repo_page)
        self.repo_edit = QLineEdit(repo_page)
        self.repo_edit.setPlaceholderText("https://github.com/owner/repository.git")
        repo_form.addRow("GitHub URL", self.repo_edit)
        self.repo_name_edit = QLineEdit(repo_page)
        self.repo_name_edit.setPlaceholderText("Repository name")
        self._suggested_name = ""
        repo_form.addRow("Workspace name", self.repo_name_edit)
        parent_row = QHBoxLayout()
        self.parent_edit = QLineEdit(start_dir, repo_page)
        parent_browse = QPushButton("Browse…", repo_page)
        parent_browse.clicked.connect(self._browse_parent)
        parent_row.addWidget(self.parent_edit, 1)
        parent_row.addWidget(parent_browse)
        repo_form.addRow("Clone into", parent_row)
        note = QLabel("AI Hive will clone the repository's default branch "
                      "(main, master or whatever it is called) into a new folder.",
                      repo_page)
        self.repo_note = note
        note.setWordWrap(True)
        repo_form.addRow("", note)
        self.pages.addWidget(repo_page)
        root.addWidget(self.pages)

        self.lanes_check = QCheckBox(self.LANES_TEXT, self)
        self.lanes_check.toggled.connect(self._on_lanes_toggled)
        lanes_row = QHBoxLayout()
        lanes_row.addWidget(self.lanes_check)
        lanes_row.addStretch(1)
        lanes_row.addWidget(lanes_help_link(self))
        root.addLayout(lanes_row)
        self._team_lay = QVBoxLayout()
        root.addLayout(self._team_lay, 1)
        self.default_check = QCheckBox(
            "Make this the default for new workspaces", self)
        self.default_check.setVisible(False)
        root.addWidget(self.default_check)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Cancel |
            QDialogButtonBox.StandardButton.Ok, parent=self)
        self.ok_button = buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.ok_button.setText(self.CREATE_TEXT)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

        self.source_combo.currentIndexChanged.connect(self._show_source)
        self.repo_edit.textChanged.connect(self._suggest_repo_name)
        # the repository check walks the folder's parents, and on a network
        # path each step can stall for seconds: once per pause, not per key
        self._lanes_timer = QTimer(self)
        self._lanes_timer.setSingleShot(True)
        self._lanes_timer.setInterval(250)
        self._lanes_timer.timeout.connect(self._refresh_folder_state)
        self.folder_edit.textChanged.connect(
            lambda _text: self._lanes_timer.start())
        self.parent_edit.textChanged.connect(
            lambda _text: self._lanes_timer.start())
        self._show_source(0)

    def _show_source(self, index: int) -> None:
        """Show one source's page, as tall as that page alone. A stacked
        widget takes its tallest page's height, so the one-row folder page
        left a gap the GitHub page's four rows fill, above the Lanes row."""
        for i in range(self.pages.count()):
            self.pages.widget(i).setSizePolicy(
                QSizePolicy.Policy.Preferred,
                QSizePolicy.Policy.Preferred if i == index
                else QSizePolicy.Policy.Ignored)
        self.pages.setCurrentIndex(index)
        self.pages.updateGeometry()
        self._refresh_folder_state()
        self._fit_height()

    def _on_lanes_toggled(self, on: bool) -> None:
        if self.lanes_check.isEnabled():
            self._lanes_wanted = bool(on)
            self._lanes_touched = True
        self._refresh_team()

    def _refresh_team(self) -> None:
        """Show the team panel while Lanes is ticked, and the default box
        while it has something to save or a default to clear."""
        on = self.lanes_check.isChecked()
        if on and self.team_panel is None:
            self.team_panel = LaneTeamPanel(
                self._default, self._agent_default, self._reviewer_inputs,
                MAX_AGENTS_PER_WORKSPACE, self)
            self.team_panel.resized.connect(self._fit_height)
            self._team_lay.addWidget(self.team_panel)
        if self.team_panel is not None:
            self.team_panel.setVisible(on)
            if on:
                self._tell_team_repo()
                self.team_panel.fit()
        self.default_check.setVisible(
            on or (bool(self._default) and self.lanes_check.isEnabled()))
        self.default_check.setToolTip(
            "New Workspace opens with Lanes ticked and this integrator, "
            "these agents and these reviewers from now on. Tick it again on "
            "another setup to change the default." if on else
            "New Workspace opens with Lanes unticked again from now on.")
        self._fit_height()

    def _tell_team_repo(self) -> None:
        """Tell the panel why Muse can't have a lane in this folder. The
        tracked AGENTS.md check is one git read, asked once per folder and
        only with Muse installed."""
        panel, why = self.team_panel, ""
        root = self._repo_root
        if "muse" in panel.providers and root:
            if self._nested_in:
                why = ("Muse reads its lane rules at its workspace's top "
                       "folder, so a Muse agent gets a lane only in a "
                       "workspace at the repository's top folder.")
            else:
                if self._muse_checked[0] != root:
                    self._muse_checked = (root, _muse_lane_blocked(root))
                if self._muse_checked[1]:
                    why = ("This repository tracks its own AGENTS.md, the "
                           "file Muse reads its rules from, so a Muse agent "
                           "can't be given its lane rules here.")
        panel.set_repo(self._nested_in, why)

    def _fit_height(self) -> None:
        """As tall as its content, and never narrower than it: a minimum
        width set by hand replaces the layout's own, which cut the team
        rows off at the right."""
        self.layout().activate()
        self.setMinimumWidth(max(480, self.layout().minimumSize().width()))
        if not self.isVisible():
            return
        self.resize(self.width(), self.sizeHint().height())
        # a dialog that grew stays on the screen, buttons included
        screen = self.screen()
        if screen is not None:
            avail = screen.availableGeometry()
            over = self.frameGeometry().bottom() - avail.bottom()
            if over > 0:
                self.move(self.x(), max(avail.top(), self.y() - over))

    def _settle_lanes(self) -> None:
        """Run the check the debounce still holds, so OK never reads a box
        that is behind the folder field."""
        if self._lanes_timer.isActive():
            self._lanes_timer.stop()
            self._refresh_folder_state()

    @perf_section("folder_state")
    def _refresh_folder_state(self) -> None:
        self._refresh_lanes_check()
        missing = self.folder_is_missing()
        self.ok_button.setText(
            self.CREATE_FOLDER_TEXT if missing else self.CREATE_TEXT)
        self.ok_button.setToolTip(
            "This folder does not exist yet. AI Hive will create it, with "
            "any missing folders above it." if missing else "")

    def folder_is_missing(self) -> bool:
        """Does the shown page's folder (the project folder, or the GitHub
        page's Clone into) name a full path with nothing there yet, on a
        drive or share that is there? A relative path would land in AI
        Hive's own working folder, a file in the way is no folder to make,
        and a missing drive can only fail, so all three stay plain
        errors."""
        edit = (self.folder_edit if self.source_combo.currentIndex() == 0
                else self.parent_edit)
        folder = edit.text().strip()
        if not (os.path.isabs(folder) and not os.path.exists(folder)):
            return False
        drive = os.path.splitdrive(folder)[0]
        return not drive or os.path.isdir(drive + os.sep)

    def accept(self) -> None:
        """Enter inside the debounce must not create a folder under a button
        that still says Create workspace: when settling changes what the
        button does, the dialog stays open showing the new label."""
        shown = self.ok_button.text()
        self._settle_lanes()
        if self.ok_button.text() != shown:
            return
        super().accept()

    def _refresh_lanes_check(self) -> None:
        cb = self.lanes_check
        folder = self.folder_edit.text().strip()
        cb.blockSignals(True)
        # a relative path, "" included, would resolve against AI Hive's own
        # working folder
        existing = self.source_combo.currentIndex() == 0
        self._repo_root = (lanes.find_repo_root(folder)
                           if existing and os.path.isabs(folder) else "")
        self._nested_in = (
            "" if not self._repo_root
            or lanes.same_path(self._repo_root, folder) else self._repo_root)
        if existing and not self._repo_root:
            cb.setText("Lanes (needs a git repository)")
            cb.setChecked(False)
            cb.setEnabled(False)
            cb.setToolTip(
                "This folder is not in a git repository. A lane is a git "
                "worktree, so lanes need one.")
        elif self._lanes_forced:
            cb.setText(self.LANES_TEXT)
            cb.setChecked(True)
            cb.setEnabled(False)
            cb.setToolTip(
                "Lanes are on for every workspace (the Options switch "
                "\"Lanes in every workspace\"). Turn that off to choose per "
                "workspace.")
        else:
            cb.setText(self.LANES_TEXT)
            cb.setChecked(self._lanes_wanted and (
                self._lanes_touched or not self._nested_in))
            cb.setEnabled(True)
            cb.setToolTip(
                "Turns on this workspace's Lanes toggle: the New Agent dialog "
                "ticks Own lane for each new Claude agent, so it works in its "
                "own git worktree and branch beside the repository and agents "
                "cannot overwrite each other's work. Pick one of them as the "
                "integrator to ship their finished work.\nThe toggle in the "
                "workspace header changes it later.")
        cb.blockSignals(False)
        self._refresh_team()

    def wants_lanes(self) -> bool:
        """Should the new workspace start with its Lanes toggle on?"""
        self._settle_lanes()
        return self.lanes_check.isEnabled() and self.lanes_check.isChecked()

    def _browse_folder(self):
        path = QFileDialog.getExistingDirectory(
            self, "Choose the project folder", self.folder_edit.text())
        if path:
            self.folder_edit.setText(path)

    def _browse_parent(self):
        path = QFileDialog.getExistingDirectory(
            self, "Choose where to clone the repository", self.parent_edit.text())
        if path:
            self.parent_edit.setText(path)

    def _suggest_repo_name(self, value: str):
        if (self.repo_name_edit.text().strip()
                and self.repo_name_edit.text() != self._suggested_name):
            return
        path = urlparse(value.strip()).path.rstrip("/")
        name = path.rsplit("/", 1)[-1]
        if name.endswith(".git"):
            name = name[:-4]
        if name:
            self._suggested_name = name
            self.repo_name_edit.setText(name)

    def result_data(self) -> dict:
        if self.source_combo.currentIndex() == 0:
            path = self.folder_edit.text().strip()
            return {"mode": "folder", "path": path,
                    "name": os.path.basename(os.path.normpath(path)) or "Workspace",
                    "lanes": self.wants_lanes(),
                    "create": self.folder_is_missing(),
                    "team": self.team()}
        return {"mode": "github", "url": self.repo_edit.text().strip(),
                "name": self.repo_name_edit.text().strip(),
                "parent": self.parent_edit.text().strip(),
                "lanes": self.wants_lanes(),
                "create": self.folder_is_missing(),
                "team": self.team()}

    def team(self) -> dict:
        """The team to start the workspace with (app/lane_team.py), {} for
        one without lanes. Under the Options switch the locked box counts:
        those agents get lanes too."""
        self._settle_lanes()
        return (self.team_panel.team() if self.lanes_check.isChecked()
                and self.team_panel is not None else {})

    def default_setup(self):
        """What OK makes the default for new workspaces: a team, {} for
        starting without lanes again, or None when the box is not ticked."""
        self._settle_lanes()
        if self.default_check.isHidden() or not self.default_check.isChecked():
            return None
        return (self.team_panel.setup() if self.lanes_check.isChecked()
                and self.team_panel is not None else {})


class ConnectRepoDialog(QDialog):
    """The workspace header's Connect to repo: a GitHub URL for a folder
    with no origin remote, laid out like New Workspace's GitHub page. The
    button stays off until the URL names an owner and a repository; the
    reach check and the git calls run after it closes
    (`repo_activity.connect_origin`)."""

    @perf_section("dialog")
    def __init__(self, folder: str, url: str = "", parent=None):
        super().__init__(parent)
        self.setWindowTitle("Connect to GitHub repository")
        self.setMinimumWidth(480)
        root = QVBoxLayout(self)
        form = QFormLayout()
        folder_label = QLabel(folder, self)
        folder_label.setWordWrap(True)
        form.addRow("Folder", folder_label)
        self.repo_edit = QLineEdit(url, self)
        self.repo_edit.setPlaceholderText(
            "https://github.com/owner/repository.git")
        form.addRow("GitHub URL", self.repo_edit)
        note = QLabel("AI Hive will add this repository as the folder's "
                      "origin remote, after checking that your git account "
                      "can reach it. A folder that is not a git repository "
                      "yet becomes one first. Nothing is pushed or pulled.",
                      self)
        note.setWordWrap(True)
        self.note = note
        form.addRow("", note)
        root.addLayout(form)
        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Cancel |
            QDialogButtonBox.StandardButton.Ok, parent=self)
        self.ok_button = self.buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.ok_button.setText("Connect")
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        root.addWidget(self.buttons)
        self.repo_edit.textChanged.connect(self._revalidate)
        self._revalidate()

    def _revalidate(self) -> None:
        self.ok_button.setEnabled(
            bool(repo_activity.github_repo_url(self.repo_edit.text())))

    def url(self) -> str:
        return self.repo_edit.text().strip()


class MainWindow(QMainWindow):
    # Plan-usage edges, for features that need to ACT on the account being cut
    # off rather than just display it (e.g. relaunching agents that died on a
    # limit, unattended, once it resets). Both are EDGE-triggered and
    # level-correct, like the chime: `planLimitReached` fires once on
    # headroom -> spent and carries the claude_usage.Limit (so `.resets_at`
    # says when it frees up); `planLimitCleared` fires once on the way back.
    # `plan_usage()` exposes the latest full reading for polling-style callers.
    planLimitReached = Signal(object)   # claude_usage.Limit
    planLimitCleared = Signal()
    repoActivityLoaded = Signal(str, str, object)  # ws_id, path, result
    repoStateLoaded = Signal(str, str, str)  # ws_id, path, repo_state
    repoConnectFinished = Signal(str, str, str, str)  # ws_id, path, url, error
    # name, path, repo url, git's error, the dialog's Lanes box
    workspaceCloneFinished = Signal(str, str, str, str, bool)
    # event, a workspace_sync.Result copy, launch sync? (worker -> GUI)
    workspaceSyncProgress = Signal(str, object, bool)
    _displayChanged = Signal(int)       # keep_awake.DisplayWatch's thread -> GUI

    def __init__(self, manager: WorkspaceManager, store: SessionStore,
                 session: dict | None = None):
        super().__init__()
        self.manager = manager
        self.store = store
        self.setWindowTitle("AI Hive")
        self.resize(1440, 900)

        self._pages: dict[str, WorkspacePage] = {}
        # the Open repo dropdown's GitHub activity (app/repo_activity.py):
        # ws_id -> {"path", "at" (monotonic), "result"}, plus the workspaces
        # with a fetch in flight. The fetcher is an attribute for tests.
        self._repo_activity: dict[str, dict] = {}
        self._repo_activity_busy: set[str] = set()
        self._repo_activity_fetch = repo_activity.fetch
        self.repoActivityLoaded.connect(self._on_repo_activity_loaded)
        # Open repo vs Connect to repo (repo_activity.repo_state), read on a
        # worker; the probe and the connect's git runner are attributes for
        # tests (the runner, None, is workspace_sync.sync_runner)
        self._repo_state_probe = repo_activity.repo_state
        self._repo_state_busy: set[str] = set()
        # asked again while busy: the answer in flight may predate the change
        self._repo_state_again: set[str] = set()
        self._repo_connect_runner = None
        self._connect_progress: QProgressDialog | None = None
        # Connects started from the Sync with GitHub window: ws id -> the
        # ids on that window's row, synced once the connect succeeds
        self._connect_then_sync: dict[str, list] = {}
        # those syncs, waiting while another sync runs
        self._ws_sync_pending: list[list] = []
        self._ws_sync_running_ids: list[list] = []
        self.repoStateLoaded.connect(self._on_repo_state_loaded)
        self.repoConnectFinished.connect(self._on_repo_connect_finished)
        self.workspaceCloneFinished.connect(self._on_workspace_clone_finished)
        self.workspaceSyncProgress.connect(self._on_workspace_sync_progress)
        self._clone_progress: QProgressDialog | None = None
        # New Workspace's team for a clone still running, by folder
        self._pending_team: dict = {}
        self._map_window: AgentFileMapWindow | None = None  # lazy, reused
        self._event_log_window: EventLogWindow | None = None  # lazy, reused
        self._diff_windows: dict = {}   # agent uid -> DiffWindow (View changes)
        self._diff_viewed: dict = {}    # agent uid -> its files ticked Viewed
        self._diff_split = False        # side by side (user pref, persisted)
        self._diff_reads = 0            # View changes read counter
        self._event_log_state: dict = {}  # its filters/size (persisted)
        # the conversation search, made on first use, then reused
        self._search_window: ConversationSearchWindow | None = None
        self.event_hub: EventHub | None = None
        self._focused_card: TerminalCard | None = None
        self._closing = False
        self._ready = False  # suppress save-storms during initial load
        self._last_saved_json = None  # what last reached disk (heartbeat guard)
        self._theme_id = ui_theme.ACTIVE_THEME.id  # active skin (persisted)
        self._sound_enabled = True  # question chime on "?" (persisted)
        self._reply_sound_enabled = False  # reply-finished chime (persisted)
        # agent id -> the timer holding its question chime (_on_agent_waiting)
        self._question_timers: dict[str, QTimer] = {}
        # chime kind -> the user's own sound file, copied into sounds_dir()
        # (persisted; a kind that is absent plays the built-in sound)
        self._custom_sounds: dict[str, str] = {}

        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(SAVE_DEBOUNCE_MS)
        self._save_timer.timeout.connect(self._save_session)

        # the launch restore's agents outside the active workspace, waiting
        # for it to come up (autostart_active_workspace), and the launched
        # agents whose boot the queue waits on: (agent, ws_id, started)
        self._launch_queue: list[tuple] = []
        self._launch_boots: list[tuple] = []
        # a workspace opened while a resize was still reaching the pages:
        # its queued agents start once the layout settles (_start_queued_in)
        self._launch_opened = ""
        self._launch_timer = QTimer(self)
        self._launch_timer.setInterval(LAUNCH_QUEUE_TICK_MS)
        self._launch_timer.timeout.connect(self._drain_launch_queue)

        # safety-net heartbeat: re-saves only when live state diverges from
        # disk, so a missed/suppressed signal can't silently strand work
        self._heartbeat_timer = QTimer(self)
        self._heartbeat_timer.setInterval(HEARTBEAT_SAVE_MS)
        self._heartbeat_timer.timeout.connect(self._heartbeat_save)

        # keep pinned session ids tracking the live conversations
        self._title_scan = None
        self._session_sync_timer = QTimer(self)
        self._session_sync_timer.setInterval(SESSION_SYNC_MS)
        self._session_sync_timer.timeout.connect(self._sync_live_sessions)

        # apply the Claude hooks' "needs the user" edges (the "?"/chime signal)
        self._prompt_sync_timer = QTimer(self)
        self._prompt_sync_timer.setInterval(PROMPT_SYNC_MS)
        self._prompt_sync_timer.timeout.connect(self.manager.sync_prompt_events)

        # keep the header's model/effort label on what the agent is really
        # running (transient: this never saves)
        self._model_sync_timer = QTimer(self)
        self._model_sync_timer.setInterval(MODEL_SYNC_MS)
        self._model_sync_timer.timeout.connect(self.manager.refresh_model_effort)

        # notice a background command still running after the agent itself
        # has gone quiet (transient: this never saves)
        self._bg_shell_timer = QTimer(self)
        self._bg_shell_timer.setInterval(BG_SHELL_POLL_MS)
        self._bg_shell_timer.timeout.connect(self.manager.poll_bg_shell_activity)
        # Options > Free up RAM: the look for agents idle long enough to
        # sleep. Runs only while "Sleep inactive agents" is on
        # (_sync_sleep_timer).
        self._sleep_timer = QTimer(self)
        self._sleep_timer.setInterval(SLEEP_TICK_MS)
        self._sleep_timer.timeout.connect(self._sleep_tick)

        # ---- Claude plan usage (top-bar readout + limit-reached edges) ----
        # PURELY TRANSIENT: a reading refreshes the badge and may emit the
        # plan-limit edges, but it must NEVER mark the session dirty — the same
        # rule as activity_changed/waiting_changed. This polls every 30 s to
        # 6 min forever; wiring it to a save would rewrite session.json each time.
        self._usage = None            # latest claude_usage.Usage
        # which usage readouts the user wants, per pill (persisted under
        # ui.usage_trackers). The default MUST be assigned here, above
        # _restore_ui_state, or the restored preference is clobbered back to on.
        self._usage_trackers = dict(DEFAULT_USAGE_TRACKERS)
        # did main.py opt this window into polling? Guards the runtime re-arm in
        # _on_usage_tracker_toggled: a tracker switched on inside the offscreen
        # suite must never start shelling out to the user's real agy CLI.
        self._polling = False
        # the PERF stall probe (app/perf_audit.py), armed by main.py only
        self._stall_probe = None
        # taskbar working-count overlay. The default MUST be set here, above
        # _restore_ui_state, or the restored preference is clobbered back to on.
        self._taskbar_badge = True    # user preference (persisted)
        self._taskbar_key = None      # last key actually pushed to the shell
        # "Show usage left". Default OFF, assigned above _restore_ui_state
        # for the same reason as the taskbar badge.
        self._usage_left = False      # user preference (persisted)
        self._usage_compact = False   # user preference (persisted)
        # "Reply times". Default ON, assigned above _restore_ui_state like the
        # other preferences or the restored value is clobbered.
        self._reply_stamps = True     # user preference (persisted)
        self._cache_marks = True      # user preference (persisted)
        self._tooltips = True         # user preference (persisted)
        self._bold_word_starts = False   # user preference (persisted)
        # Options > Contrast, a level per terminal font id (persisted); a
        # font with no entry uses DEFAULT_WORD_STRENGTH
        self._word_strengths: dict[str, int] = {}
        # the tooltip filter goes on at the first show (showEvent), not here
        # startup CLI auto-update. Default OFF (it changes installed software),
        # and like every other preference here the default MUST be assigned
        # above _restore_ui_state or the restored value is clobbered.
        self._auto_update = False     # user preference (persisted)
        # "Update AI Hive in the background". Default ON, assigned above
        # _restore_ui_state like the rest. The check behind it starts only
        # from main.py (start_app_update_checks), never in the suite.
        self._app_auto_update = True  # user preference (persisted)
        self._workspace_auto_sync = False  # user preference (persisted)
        # "Keep the PC awake". Default OFF, assigned here for the same reason.
        # _keep_awake_held is what this thread asked Windows for last
        # (_apply_keep_awake).
        self._keep_awake = False      # user preference (persisted)
        self._keep_awake_held = False
        self._display_watch = keep_awake.DisplayWatch(
            self._displayChanged.emit)
        self._displayChanged.connect(self._on_display_changed,
                                     Qt.ConnectionType.QueuedConnection)
        # "Lanes in every workspace". Default OFF, assigned here for the same
        # reason. Read it only through lane_default(ws).
        self._agent_lanes = False     # user preference (persisted)
        # Ship finished lanes asks first until the user ticks "Don't ask
        # again" in that dialog. Assigned here for the same reason.
        self._ship_skip_confirm = False   # user preference (persisted)
        # Close merged agents likewise, with its own switch and key.
        self._close_merged_skip_confirm = False   # user preference (persisted)
        # the New Agent dialog's choices for the last agent the user opened
        # (process_worker.setup_template), which Ctrl+Shift+T repeats. {}
        # until the first one. Persisted.
        self._last_agent_setup: dict = {}
        # what the New Agent dialog opens on, saved by its "Make this the
        # default" box (process_worker.clean_agent_default). {} = the
        # dialog's built-in start pick. Persisted.
        self._agent_default: dict = {}
        # the team New Workspace opens on, saved by its own "Make this the
        # default" box (lane_team.clean_team). {} = Lanes starts unticked.
        # Persisted.
        self._workspace_default: dict = {}
        # Options > Free up RAM (persisted user preferences)
        self._sleep_idle = False
        self._sleep_hours = SLEEP_HOURS_DEFAULT
        self._sleep_at_startup = True
        # uids whose lane Close merged agents is reading again right now
        self._close_merged_reading: set[str] = set()
        # integrator uid -> the ship request waiting for it to wake
        # (_wake_to_ship) or to finish a /clear (_wait_to_ship). Transient:
        # a close drops it unsent.
        self._ship_waking: dict[str, dict] = {}
        # uid -> the conversation _fresh_to_ship gave it (_just_freshened)
        self._fresh_ships: dict[str, str] = {}
        # auto-ship (app/auto_ship.py): ws_id -> the flags it is waiting out
        # (_check_auto_ship). Transient: a restart waits them out again.
        self._auto_ship_pending: dict[str, dict] = {}
        # ws_id -> how many times the user changed its auto-ship setting
        self._auto_ship_gen: dict[str, int] = {}
        self._auto_ship_timer = QTimer(self)
        self._auto_ship_timer.setInterval(auto_ship.TICK_MS)
        self._auto_ship_timer.timeout.connect(self._auto_ship_tick)
        # a due scheduled message wakes at most one sleeping agent per tick
        # (_deliver_scheduled), so a batch due together boots staggered
        self._schedule_woke = False
        # every mutating lane git operation runs here, one at a time per repo
        # (app/lane_ops.py). Created whatever the toggles say: repairing,
        # retiring and reviving an existing lane never ask them.
        self.lane_ops = LaneOps(self, audit=self._store_audit)
        # uids of agents with a lane create/repair in flight. A card closed
        # meanwhile is retired by that operation's callback, never by the
        # close itself (a failed create must not touch a folder it doesn't own)
        self._lane_pending: set[str] = set()
        # uids of agents Restart in own lane is stopping, before their lane
        # is planned: {uid: the status slot waiting for the worker to end}
        self._lane_adopting: dict = {}
        # uid -> (agent, status slot) while an account switch waits for the
        # agent to stop (_switch_agent_account)
        self._account_switching: dict = {}
        # agent uid -> when it last moved to another login: a cut-off its
        # conversation recorded before that was the old login's
        self._account_switched_at: dict = {}
        # Account fallback (app/account_fallback.py). uid -> the usage read
        # (a Job) or the open offer dialog, one per agent at a time
        self._account_offers: dict = {}
        # uid -> the cut-off (ledger key) last offered for, so a re-latch of
        # the same cut-off after Not now asks nothing again
        self._account_offer_seen: dict = {}
        # uid -> how many reads of the other logins came back unreadable
        self._account_offer_tries: dict = {}
        # uids whose account switch types the carry-on line once restarted
        self._account_continue: set = set()
        # switch back: uid -> earliest next look, and the reads in flight
        self._switch_back_next: dict = {}
        self._switch_back_jobs: dict = {}
        # uid -> (cut-off key, candidates, when read, last reason) of an
        # automatic move waiting for the agent to let it happen
        self._account_auto_wait: dict = {}
        # uid -> (cut-off key, reason) last said on the card and in the
        # audit: a wait outlives its entry when the readings are refreshed
        self._account_auto_said: dict = {}
        # Options in Accounts and Integrations, saved in the ui block.
        # _account_auto_move: a cut-off agent moves by itself. Off, the
        # offer dialog asks instead, unless _account_offer (the switch of
        # the time before automatic moves, no longer shown) is off too.
        self._account_auto_move = True
        self._account_offer = True
        self._account_switch_back = False
        self._review_account_fallback = True
        # read off the GUI thread; the smoke suite swaps in a stub
        self._read_account_usage = accounts.fetch_usage
        # uids of agents Restart in another agent's lane is moving: {uid:
        # the lane record they join}. Read by _continue_adopt.
        self._lane_joining: dict = {}
        # [(pid, monotonic time)] of agents that left a shared lane, by lane
        # root: its final retire waits for the recent ones too (_retire_lane)
        self._lane_left_pids: dict = {}
        # uids of agents the user made integrator before they had a lane:
        # Restart in own lane gives them one, and the role follows as soon
        # as the lane is recorded (_continue_adopt). Transient by design.
        self._integrator_after_adopt: set[str] = set()
        # ...of those, the ones that replace an integrator: uid -> its uid.
        # It keeps the role until the new one's lane exists
        self._integrator_replaces: dict[str, str] = {}
        # uid -> the summary the user approved for the new conversation
        self._integrator_handoff: dict[str, str] = {}
        # workspaces already told, this run, that two lanes want an
        # integrator (_hint_integrator). Transient by design.
        self._integrator_hinted: set[str] = set()
        # roots of closed agents' lanes whose retire is still being retried
        # (a program held the folder). Hidden from the picker meanwhile, so a
        # revive can't race the retry for the same lane.
        self._lane_retiring: set[str] = set()
        self._lane_boxes: list = []   # open "lane kept" notices
        # what every lane holds and where lanes overlap (app/lane_service.py):
        # card chips, Activity panel, roster columns, lanes.json for the
        # overlap hook, lane notices. Runs only while some agent has a lane
        # (_sync_lane_service starts and stops it).
        self.lane_service = LaneService(
            self.manager, self.lane_ops,
            skip=lambda uid: uid in self._lane_pending,
            audit=self._store_audit, parent=self)
        # messages waiting for other agents' lanes (app/event_wait.py)
        self.event_waits = EventWaits(self)
        # Auto-ship's third way: groups of lanes in an approved order
        self.staged_ships = StagedShips(self)
        self.saved_prompts = SavedPrompts(self)
        # Hive Plans: the header's Plans button and every run (plan_window.py)
        self.plans = Plans(self)
        # the Planner role, its drafts and who advises on them
        self.planning = Planning(self)
        # "Task done" lane commits already logged, as {(lane uid, sha)}.
        # Transient: after a restart an unmerged flag is logged once more.
        self._done_seen: set = set()
        # lanes being fast-forwarded on their own (_refresh_idle_lanes)
        self._auto_refreshing: set[str] = set()
        # lanes refresh_lane refused with "local", as {uid: ((head, base
        # commit), until)}: not tried again every poll until the lane or
        # base moves, or AUTO_REFRESH_HOLD_S passes (the user may have moved
        # the blocking file aside, which no poll sees)
        self._auto_refresh_held: dict = {}
        # providers whose CLI was STILL INSTALLING when the user skipped the
        # update splash. Their agents are held out of the autostart, because
        # launching one now could execute a half written binary. Transient by
        # construction: it describes this launch only.
        self._update_installing: tuple = ()
        # every outcome from this launch's gate, kept so the Updates panel can
        # show what happened after the splash has closed. Transient exactly
        # like `_update_installing`: it describes this launch only and is never
        # persisted (a stored version goes stale the moment anything installs).
        self._update_outcomes: tuple = ()
        self._plan_blocked = False    # edge state for planLimitReached/Cleared
        # agent ids with a resume SCHEDULED but not yet delivered. The attempt
        # counter only advances when the nudge actually goes out, up to
        # (stagger * index + esc) ms later, so without this a second trigger
        # arriving inside that window sees everyone downstream of the first
        # agent as un-attempted and schedules them all over again — observed
        # live on 2026-08-04, when the API's cleared edge and the minute
        # watchdog both fired at 05:30 and typed Continue twice into three of
        # four agents (burning half their retry budget and dropping a stray
        # message into freshly started work).
        self._resume_pending: set[str] = set()
        # agents whose nudge went in and is still to be judged by its verify
        self._limit_verifying: set[str] = set()
        # consecutive "TUI not ready" watchdog ticks per agent id, so a latched
        # agent that never gets a frame is eventually asked for one rather than
        # waited on forever (see LIMIT_REPAINT_AFTER_WAITS)
        self._limit_wait_ticks: dict[str, int] = {}
        # why the account check is holding a due agent, per agent id, so the
        # audit line and the poll kick happen once per hold, not every minute
        # (see `_account_verdict`)
        self._limit_hold: dict[str, str] = {}
        # the last thing Claude's own auto-continue said that was audited, per
        # agent id, so each DEFER / CLAUDE-STOPPED line is written once
        # (see `_leave_to_claude`)
        self._claude_auto_said: dict[str, tuple] = {}
        # per agent id, the review a reviewer's usage limit stopped that is
        # waiting to run again: {"at": its note's stamp, "tries", "last"}
        # (see `_check_review_limits`)
        self._review_retry: dict[str, dict] = {}
        # when AI Hive itself last sent an agent Esc (see APP_ESC_WINDOW_S)
        self._app_esc_at: dict[str, float] = {}
        # agent id -> (last_key_at of the Escapes that cleared a scheduled
        # text, that text): EventWaits._draft
        self._draft_cleared: dict[str, tuple] = {}
        # ledger keys already filed this run, so one cut-off is written once
        # however many times its latch is (re)raised
        self._ledger_seen: set[tuple] = set()
        # when this window came up: the line between the transcript sweep's
        # cut-offs and startup recovery's (see LIMIT_SWEEP_SLACK_S)
        self._launched_at = time.time()
        self._auto_continue = True    # user preference (persisted)
        self._startup_recovery = True  # user preference (persisted)
        # recover_blocked_at_startup's transcript reads in flight (a Job), and
        # how many agents its last scan armed
        self._startup_scan = None
        self._startup_armed = 0
        self._usage_tick_timer = QTimer(self)
        self._usage_tick_timer.setInterval(USAGE_TICK_MS)
        self._usage_tick_timer.timeout.connect(self._tick_usage)
        # One poller per usage source, all on the shared policy in
        # app.usage_poll. None of them fetches until `start_usage_polling`,
        # which main.py alone calls: the smoke suite builds many windows and
        # must never touch the network, the user's account or the agy CLI.
        self._gemini_usage = None     # last Gemini reading with a number in it
        self._codex_usage = None      # last GPT reading with a number in it
        self._grok_usage = None       # last Grok reading with a number in it
        self._muse_usage = None       # last Muse reading with a number in it
        self._usage_pollers: dict[str, usage_poll.UsagePoller] = {}
        # the pill menu's usage of each extra login (_open_pill_account_menu):
        # (provider, account id) -> (monotonic time, text), and the ones
        # being read now
        self._pill_usage: dict = {}
        self._pill_usage_reading: set = set()
        # the login each switchable provider's new agents start on, as last
        # applied to the pills and the reviewers (_follow_picked_logins)
        self._picked_logins = self._picked_login_ids()
        sources = usage_sources()
        covered = [k for src in sources for k in src.tracker_keys]
        if sorted(covered) != sorted(USAGE_TRACKER_KEYS):
            raise RuntimeError(
                "every usage pill needs exactly one entry in usage_sources(): "
                f"pills {sorted(USAGE_TRACKER_KEYS)}, sources {sorted(covered)}")
        for source in sources:
            poller = usage_poll.UsagePoller(
                source,
                pills=lambda keys=source.tracker_keys:
                    self.top_bar.usage_pills_for(keys),
                active=lambda provs=source.agent_providers:
                    usage_poll.provider_active(self.manager.all_agents(), provs),
                used=lambda provs=source.agent_providers:
                    usage_poll.provider_used(self.manager.all_agents(), provs,
                                             self.manager.review_providers()),
                wanted=lambda keys=source.tracker_keys:
                    any(self._usage_trackers.get(k)
                        and self._tracker_has_control(k) for k in keys),
                parent=self)
            # the poller feeds its own pills; the bar only re-decides which
            # of them have something to show
            poller.succeeded.connect(lambda _r: self.top_bar.sync_usage_pills())
            poller.failed.connect(lambda _r: self.top_bar.sync_usage_pills())
            self._usage_pollers[source.name] = poller
        self._usage_pollers["claude"].succeeded.connect(self._apply_usage)
        self._usage_pollers["claude"].absent.connect(self._on_claude_usage_absent)
        self._usage_pollers["gemini"].succeeded.connect(
            lambda r: setattr(self, "_gemini_usage", r))
        self._usage_pollers["codex"].succeeded.connect(
            lambda r: setattr(self, "_codex_usage", r))
        self._usage_pollers["grok"].succeeded.connect(
            lambda r: setattr(self, "_grok_usage", r))
        self._usage_pollers["muse"].succeeded.connect(
            lambda r: setattr(self, "_muse_usage", r))
        # the network-free auto-continue trigger: resume a cut-off agent once
        # the reset time ITS OWN banner stated has passed, whatever the API is
        # doing (or not doing)
        self._limit_scan = None
        self._limit_watch_timer = QTimer(self)
        self._limit_watch_timer.setInterval(LIMIT_WATCH_MS)
        self._limit_watch_timer.timeout.connect(self._check_limit_resets)
        # deferred-message countdown + delivery. Started and stopped by
        # _sync_schedule_timer so it only runs while something is queued.
        self._schedule_timer = QTimer(self)
        self._schedule_timer.setInterval(SCHEDULE_TICK_MS)
        self._schedule_timer.timeout.connect(self._tick_schedules)

        # shared-board control channel (named-pipe RPC → this GUI): relays each
        # agent's log_activity note onto its workspace board. Additive and
        # guarded: if it can't listen, the app runs exactly as before (agents
        # simply can't post board notes).
        # Its files go next to the session, never to a folder it looks up
        # itself (orchestrator_bridge's docstring says why).
        self.bridge = OrchestratorBridge(
            manager, str(self.store.path.parent),
            active_ws=lambda: self.manager.active_id, parent=self)
        self.bridge.start()
        # shared SessionStart-hook plumbing: ONE settings file (injected into
        # every Claude agent via --settings) + ONE mapping file the child hooks
        # append their live conversation id to, keyed by AIHIVE_AGENT_ID. This
        # is what lets an in-TUI /resume or /clear be captured authoritatively,
        # including in multi-agent folders. Written BEFORE any agent is armed or
        # started; reset each run because agent ids are minted fresh per run.
        session_dir = self.store.path.parent
        self._hook_settings_path = str(session_dir / "aihive_session_hook.json")
        # the same hooks plus the agent-lanes family (overlap warnings, lane
        # notices). A separate file, given only to laned Claude agents, so
        # nobody else pays for those hooks.
        self._lane_settings_path = str(session_dir / "aihive_lane_hook.json")
        self._session_map_path = str(session_dir / "live_sessions.jsonl")
        self._prompt_events_path = str(session_dir / "prompt_events.jsonl")
        # Seeded here rather than in _restore_ui_state because the settings
        # file is written NOW, before any agent is armed, and the renderer it
        # names is what those agents launch with.
        self._terminal_scrollback = bool(
            (session or {}).get("ui", {}).get("terminal_scrollback", True))
        self._install_review_command(session_dir / "bin")
        try:
            self._write_hook_settings()
            session_hook.reset_map(self._session_map_path)
            session_hook.reset_events(self._prompt_events_path)
        except OSError as e:
            self.store.audit(f"HOOK-SETUP-FAIL {type(e).__name__}: {e}")
            self._hook_settings_path = ""  # degrade: fall back to fs correlation
            self._lane_settings_path = ""
        self.manager.session_map_path = self._session_map_path
        # agents' reviewers files: AI Hive's folder, never the project's
        # (WorkspaceManager._apply_reviewers says why)
        self.manager.reviewers_dir = str(session_dir)
        self.manager.reapply_reviewers()    # agents the restore built
        self.manager.prompt_events_path = self._prompt_events_path
        manager.arm_agent = self._arm_agent_mcp  # arm new agents before they start
        manager.audit = self._store_audit   # so a degraded save leaves a trace
        manager.flush_audit()               # ...and the restore's holds too
        # doubled rows in a card's scrollback save their stream next to it
        manager.render_dump_dir = str(self.store.path.parent)
        self._rearm_agent_configs()  # restored claude agents re-acquire MCP tools

        self._build_ui()
        self._adopt_existing_model(
            (session or {}).get("ui", {}).get("file_trees_open", []))
        self._wire_model()
        self.lane_service.lanesChanged.connect(self._on_lanes_changed)
        self.lane_service.overlapFound.connect(self._on_lane_overlap)
        # restored laned agents whose folder is missing: repaired in place
        # before they may start (they are holding their start until then)
        self._start_lane_repairs()
        # the lane machinery follows the lanes: running if the session came
        # back with one, and not a single lane git process if it did not
        self._sync_lane_service()
        # after the model is wired: the agents restored with the session are
        # adopted silently, not logged as "added"
        self.event_hub = EventHub(self.manager,
                                  event_log.log_dir(str(session_dir)), self)
        self.event_hub.openChanged.connect(self.top_bar.set_log_attention)
        # the user's own fonts, before the saved pick is read. main() has
        # registered them already (setup_application); this covers a window
        # built without that, and a file registered twice is a no-op.
        custom_fonts.load_dir(self.fonts_dir())
        self.top_bar.fill_terminal_fonts()
        self._restore_ui_state(session or {})
        self._apply_page_border()   # frame matches the restored skin
        self._ready = True  # from here on, structural changes save immediately
        self._heartbeat_timer.start()
        self._session_sync_timer.start()
        self._prompt_sync_timer.start()
        self._model_sync_timer.start()
        self._bg_shell_timer.start()
        self._limit_watch_timer.start()
        # a restored session can bring back queued messages, so the tick may
        # need to be running before anything else happens
        self._sync_schedule_timer()
        self.plans.start()
        self.planning.start()

    def _arm_agent_mcp(self, ws, agent) -> None:
        """Arm a Claude agent's per-run launch config before it starts (and
        again on restore, via _rearm_agent_configs — none of this is persisted).

        Two things, both keyed off the agent being Claude:
          * the SessionStart hook that reports the agent's LIVE conversation id
            back to AI Hive (via --settings + a per-agent AIHIVE_AGENT_ID). This
            is INDEPENDENT of the board bridge — every Claude agent gets it, so
            conversation tracking works even with the bridge disabled.
          * the per-workspace MCP config giving the agent the board's
            log_activity tool (nothing more)."""
        if agent.spec.provider != "claude":
            return
        if self._hook_settings_path:
            agent.spec.settings_path = self._hook_settings_path
            # AIHIVE_AGENT_ID == TerminalAgent.id, the same key sync_live_sessions
            # matches on, so a hook line maps straight back to this agent.
            agent.spec.env["AIHIVE_AGENT_ID"] = agent.id
        self._arm_lane_hooks(ws, agent)
        if not self.bridge.enabled:
            return
        agent.spec.mcp_config_path = self.bridge.mcp_config_path_for(ws.id)

    def _arm_lane_hooks(self, ws, agent) -> None:
        """The agent-lanes hooks, per run: a laned Claude agent gets the lane
        settings file and the env vars that point its hooks at this
        workspace's lanes.json, its notices and its seen file (all absolute,
        all in the workspace's own .aihive), whatever the lanes toggles say.
        Anyone else has them removed, so an installed lane hook exits
        silently. Never persisted (spec.env and settings_path are per run)."""
        env = agent.spec.env
        for key in session_hook.LANE_ENV_KEYS:
            env.pop(key, None)
        lane = agent.spec.lane
        if (not lane or ws.board is None
                or not self._lane_settings_path or not self._hook_settings_path):
            return
        uid = agent.spec.uid
        agent.spec.settings_path = self._lane_settings_path
        env[session_hook.LANE_UID_ENV] = uid
        env[session_hook.LANE_ROOT_ENV] = lane["root"]
        env[session_hook.LANE_REPO_ENV] = lane["repo"]
        env[session_hook.LANES_INDEX_ENV] = lane_svc.index_path(ws)
        env[session_hook.LANE_NOTICES_ENV] = lane_svc.notices_path(ws, uid)
        env[session_hook.LANE_SEEN_ENV] = lane_svc.seen_path(ws, uid)

    def _install_review_command(self, bin_dir) -> None:
        """Put `aihive-review` (app/reviewers.py) on the PATH every agent
        inherits: the one review command lane prompts name, which runs the
        reviewers the user picked for that agent. Beside it `aihive-plan
        validate` (app/plan_check.py), which only reads, and the Planner's
        `aihive-plan new` and `aihive-consult` (app/consult_command.py). AI Hive's own PATH,
        so a child started by any path gets them, before any agent
        starts."""
        bin_dir = str(bin_dir)
        if not (reviewers.write_shims(bin_dir)
                and reviewers.write_shims(bin_dir,
                                          command=plan_check.COMMAND,
                                          script=plan_check.__file__)
                and reviewers.write_shims(bin_dir,
                                          command=consult.COMMAND,
                                          script=consult_command.__file__)):
            self.store.audit(f"REVIEW-SHIM-FAIL could not write {bin_dir}")
            return
        path = os.environ.get("PATH", "")
        first = path.split(os.pathsep, 1)[0]
        if os.path.normcase(first) != os.path.normcase(bin_dir):
            os.environ["PATH"] = bin_dir + os.pathsep + path

    def _write_hook_settings(self) -> None:
        """(Re)write the shared `--settings` file every Claude agent launches
        with. Carries the hooks, plus the renderer choice when AI Hive is
        owning the scrollback. Cheap, and re-run whenever the preference
        changes so the NEXT launch picks it up."""
        if not self._hook_settings_path:
            return
        session_hook.write_settings_file(
            self._hook_settings_path, self._session_map_path,
            self._prompt_events_path,
            tui="default" if self._terminal_scrollback else "")
        if self._lane_settings_path:
            session_hook.write_settings_file(
                self._lane_settings_path, self._session_map_path,
                self._prompt_events_path,
                tui="default" if self._terminal_scrollback else "",
                lanes=True)

    def _on_terminal_scrollback(self, on: bool) -> None:
        """Toggle: should Claude agents run the classic renderer so their
        conversation scrolls into AI Hive's own scrollbar?

        Only affects agents started from here on -- a running agent keeps the
        renderer it launched with, and restarting someone's working agent to
        change a display preference is exactly the kind of surprise the
        nudge rules exist to avoid. An ordinary UI preference:
        _schedule_save, never _touch."""
        on = bool(on)
        if on == self._terminal_scrollback:
            return
        self._terminal_scrollback = on
        self._write_hook_settings()
        self._schedule_save()

    def _rearm_agent_configs(self) -> None:
        # Re-arm EVERY restored Claude agent. Must NOT bail when the bridge is
        # disabled: the SessionStart hook (settings_path + AIHIVE_AGENT_ID) is
        # independent of the board bridge, and _arm_agent_mcp already
        # self-gates the MCP-config part on bridge.enabled. Bailing here would
        # leave restored agents with no live-conversation tracking exactly when
        # the bridge is unavailable — the case the hook most needs to cover.
        for ws in self.manager.workspaces:
            for agent in ws.agents:
                self._arm_agent_mcp(ws, agent)

    # ----------------------------------------------------------------- ui ---

    def _build_ui(self) -> None:
        central = QWidget(self)
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.top_bar = TopBar(central)

        # sidebar | center, split by a draggable handle (resizable + persisted)
        self.body_split = QSplitter(Qt.Orientation.Horizontal, central)
        self.body_split.setObjectName("BodySplit")
        self.body_split.setHandleWidth(4)
        self.body_split.setChildrenCollapsible(True)

        self.sidebar = Sidebar(self.body_split)
        # let the splitter own the width (override the sidebar's own cap)
        self.sidebar.setMinimumWidth(SIDEBAR_MIN)
        self.sidebar.setMaximumWidth(SIDEBAR_MAX)
        self._sidebar_saved_width = SIDEBAR_WIDTH
        center = QWidget(self.body_split)
        center.setObjectName("CentralBody")
        center_lay = QHBoxLayout(center)
        center_lay.setContentsMargins(0, 0, 0, 0)
        center_lay.setSpacing(0)
        self.stack = PageStack(center)
        self.stack.setObjectName("PageStack")
        self.activity_panel = ActivityPanel(center)
        self.activity_panel.hide()
        self.activity_panel.taskEdited.connect(self._on_task_edited)
        center_lay.addWidget(self.stack, 1)
        center_lay.addWidget(self.activity_panel)
        # Beside the terminals when they keep their minimum width, floating
        # over them otherwise (see _place_activity).
        self._center_body = center
        self._center_lay = center_lay
        self._activity_floating = False
        center.installEventFilter(self)
        self.activity_panel.widthAnimated.connect(self._place_activity)

        self.body_split.addWidget(self.sidebar)
        self.body_split.addWidget(center)
        self.body_split.setCollapsible(0, True)   # sidebar can drag closed
        self.body_split.setCollapsible(1, False)  # never collapse the terminals
        self.body_split.setStretchFactor(0, 0)
        self.body_split.setStretchFactor(1, 1)
        self.body_split.setSizes([SIDEBAR_WIDTH, 1000])
        self.body_split.splitterMoved.connect(self._on_sidebar_resized)

        # the collapsed sidebar leaves a rail of workspace strips behind,
        # left of the splitter so the splitter handle still drags it open.
        # A sub-layout, not a wrapper widget: one more widget between the
        # splitter and the window delays the window's growth to its minimum
        # width past settle_layout, and every pty child spawns too narrow.
        body_lay = QHBoxLayout()
        body_lay.setContentsMargins(0, 0, 0, 0)
        body_lay.setSpacing(0)
        self.ws_rail = WorkspaceRail(central)
        self.ws_rail.hide()
        self.sidebar.set_rail(self.ws_rail)
        body_lay.addWidget(self.ws_rail)
        body_lay.addWidget(self.body_split, 1)
        self._body_lay = body_lay

        root.addWidget(self.top_bar)
        root.addLayout(body_lay, 1)
        self.setCentralWidget(central)

        # illuminated-manuscript page border: a mouse-transparent overlay over
        # the whole central widget; it paints only when the active theme is
        # illuminated, and the root margins open up to seat content inside it
        self._central = central
        self._root_layout = root
        self._page_border = PageBorder(central)
        self._apply_page_border()   # geometry + margins + visibility for theme
        # F11: only the agent grid, chrome floating back in on edge hover
        self._fullscreen = FullscreenController(self)

        # refresh the activity panel's board log + git changes while visible
        self._activity_timer = QTimer(self)
        self._activity_timer.setInterval(3000)
        self._activity_timer.timeout.connect(self._refresh_activity)

        # taskbar working-count overlay: coalesce a burst of per-workspace stat
        # recomputes into one push (see TASKBAR_BADGE_MS)
        self._taskbar_timer = QTimer(self)
        self._taskbar_timer.setSingleShot(True)
        self._taskbar_timer.setInterval(TASKBAR_BADGE_MS)
        self._taskbar_timer.timeout.connect(self._push_taskbar_badge)

        self.top_bar.sidebarToggleClicked.connect(self._toggle_sidebar)
        self.top_bar.globalFontDelta.connect(self._change_global_font)
        self.top_bar.themeChanged.connect(self._change_theme)
        self.top_bar.terminalFontChanged.connect(self._change_terminal_font)
        self.top_bar.customFontRequested.connect(self._on_custom_font_requested)
        self.top_bar.letterSpacingDelta.connect(self._change_letter_spacing)
        self.top_bar.soundToggled.connect(self._on_sound_toggled)
        self.top_bar.replySoundToggled.connect(self._on_reply_sound_toggled)
        self.top_bar.chimeSoundChooseRequested.connect(
            self._on_chime_sound_choose)
        self.top_bar.chimeSoundResetRequested.connect(
            self._on_chime_sound_reset)
        self.top_bar.chimePreviewRequested.connect(self._play_chime)
        self.top_bar.usageTrackerToggled.connect(self._on_usage_tracker_toggled)
        self.top_bar.terminalScrollbackToggled.connect(
            self._on_terminal_scrollback)
        self.top_bar.taskbarBadgeToggled.connect(self._on_taskbar_badge_toggled)
        self.top_bar.usageLeftToggled.connect(self._on_usage_left_toggled)
        self.top_bar.usageCompactToggled.connect(
            self._on_usage_compact_toggled)
        self.top_bar.replyStampsToggled.connect(self._on_reply_stamps_toggled)
        self.top_bar.cacheMarksToggled.connect(self._on_cache_marks_toggled)
        self.top_bar.tooltipsToggled.connect(self._on_tooltips_toggled)
        self.top_bar.boldWordStartsToggled.connect(
            self._on_bold_word_starts_toggled)
        self.top_bar.wordStrengthDelta.connect(self._change_word_strength)
        self.top_bar.autoUpdateToggled.connect(self._on_auto_update_toggled)
        self.top_bar.workspaceAutoSyncToggled.connect(
            self._on_workspace_auto_sync_toggled)
        self.top_bar.appAutoUpdateToggled.connect(
            self._on_app_auto_update_toggled)
        self.top_bar.keepAwakeToggled.connect(self._on_keep_awake_toggled)
        self.top_bar.agentLanesToggled.connect(self._on_agent_lanes_toggled)
        self.top_bar.githubTestsToggled.connect(
            self._on_github_tests_everywhere)
        self.top_bar.shipConfirmToggled.connect(self._on_ship_confirm_toggled)
        self.top_bar.closeMergedConfirmToggled.connect(
            self._on_close_merged_confirm_toggled)
        self.top_bar.sleepIdleToggled.connect(self._on_sleep_idle_toggled)
        self.top_bar.sleepHoursChanged.connect(self._on_sleep_hours_changed)
        self.top_bar.sleepAtStartupToggled.connect(
            self._on_sleep_at_startup_toggled)
        self.top_bar.updatesPanelRequested.connect(self.open_updates_panel)
        self.top_bar.autoContinueToggled.connect(self._on_auto_continue)
        self.top_bar.startupRecoveryToggled.connect(self._on_startup_recovery)
        # resume whoever the limit cut off, the moment the window reopens
        self.planLimitCleared.connect(self._resume_blocked_agents)
        self.manager.agentLimitBlocked.connect(self._on_agent_limit_blocked)
        self.top_bar.usageRefreshRequested.connect(self._on_usage_refresh)
        self.top_bar.usageAccountMenuRequested.connect(
            self._open_pill_account_menu)
        self.sidebar.addRequested.connect(self._on_add_workspace_clicked)
        self.sidebar.syncRequested.connect(self.sync_all_workspaces)
        self.sidebar.workspaceSelected.connect(self._on_sidebar_workspace_selected)
        self.sidebar.renameRequested.connect(self.manager.rename_workspace)
        # inline agent list: the sidebar expands agents under a workspace and
        # reveals a clicked agent's card (no overlapping popup)
        self.sidebar.agents_provider = self._agents_for_ws
        self.sidebar.agentActivated.connect(self._reveal_agent)
        # the sidebar's own "⏱" clock opens the same view/edit/cancel popup
        # as the card's clock chip, always empty-prefill (manage, not compose)
        self.sidebar.agentScheduleRequested.connect(
            lambda ws_id, agent_id: self._on_schedule_message(agent_id))
        # inline file explorer: the sidebar resolves a ws to its root folder,
        # opens files with the OS default app, and its open/closed set persists
        self.sidebar.files_root_provider = self._project_path_for_ws
        self.sidebar.fileActivated.connect(self._on_sidebar_file_activated)
        self.sidebar.filesToggled.connect(self._schedule_save)
        # the sidebar owns the live layout; the manager persists whatever it
        # reports (order + categories) and re-sequences its workspace list
        self.sidebar.layoutChanged.connect(self.manager.apply_sidebar_layout)

        # Ctrl+Shift+* so plain Ctrl/Alt keys stay free for the focused
        # terminal (Claude Code, shells, readline all need them).
        # no auto-repeat: it opens an agent (and maybe a lane) per firing,
        # so a held key would open a burst of them up to the agent limit
        QShortcut(QKeySequence("Ctrl+Shift+T"), self,
                  self._repeat_last_agent).setAutoRepeat(False)
        QShortcut(QKeySequence("Ctrl+Shift+N"), self,
                  self._on_add_workspace_clicked)
        QShortcut(QKeySequence("Ctrl+Shift+B"), self, self._toggle_sidebar)
        # no auto-repeat: a held key would flap the window open and closed
        QShortcut(QKeySequence("Ctrl+Shift+L"), self,
                  self.toggle_event_log).setAutoRepeat(False)
        QShortcut(QKeySequence("Ctrl+Shift+F"), self,
                  self.toggle_conversation_search).setAutoRepeat(False)
        QShortcut(QKeySequence("Ctrl+Shift+J"), self,
                  self._jump_to_waiting_agent)
        QShortcut(QKeySequence("Ctrl+Shift+P"), self,
                  self.saved_prompts.open).setAutoRepeat(False)
        # The two exceptions to the Ctrl+Shift rule, at the user's request.
        # TerminalView leaves Ctrl+T unclaimed so this one wins over a
        # focused terminal; F11 carries no modifier, so no terminal claims it.
        QShortcut(QKeySequence("Ctrl+T"), self, self._on_add_terminal_clicked)
        QShortcut(QKeySequence("F11"), self, self._fullscreen.toggle)
        # Ctrl+Up / Ctrl+Down maximize and restore the selected agent. They
        # are exceptions too: TerminalView leaves them unclaimed, so a
        # focused terminal no longer receives Ctrl+Up / Ctrl+Down.
        QShortcut(QKeySequence("Ctrl+Up"), self, self._maximize_selected_card)
        QShortcut(QKeySequence("Ctrl+Down"), self, self._restore_card_tiling)
        # Ctrl+Tab steps through the active workspace's agents; Ctrl+Shift+Tab
        # cycles through workspaces top to bottom. TerminalView leaves both
        # unclaimed.
        QShortcut(QKeySequence("Ctrl+Tab"), self, lambda: self._cycle_card(1))
        QShortcut(QKeySequence("Ctrl+Shift+Tab"), self, self._cycle_workspace)
        # the Options switch: after the panel's click has finished, since
        # entering reparents the bar the click came from
        self.top_bar.fullscreenToggled.connect(
            lambda: QTimer.singleShot(0, self._fullscreen.toggle))
        self.top_bar.searchClicked.connect(self.toggle_conversation_search)
        self.top_bar.eventLogClicked.connect(self.toggle_event_log)
        self.top_bar.savedPromptsClicked.connect(self.saved_prompts.open)
        self.top_bar.appUpdateClicked.connect(self.check_for_app_update)
        self.top_bar.shortcutsHelpRequested.connect(
            self.toggle_shortcuts_help)
        self.top_bar.accountsRequested.connect(self.toggle_accounts)

    # ------------------------------------------------------------- sidebar ---

    def _toggle_sidebar(self) -> None:
        if self._fullscreen.active:
            # the sidebar lives in an overlay until F11 again
            self._fullscreen.toggle_left()
            return
        sizes = self.body_split.sizes()
        total = sizes[0] + sizes[1]
        if sizes[0] > 0:  # collapse, remembering the current width
            self._sidebar_saved_width = sizes[0]
            self.body_split.setSizes([0, total])
        else:  # restore
            w = self._sidebar_saved_width or SIDEBAR_WIDTH
            self.body_split.setSizes([w, total - w])
        self._sync_ws_rail()
        self._schedule_save()

    def _on_sidebar_resized(self, _pos: int, _index: int) -> None:
        w = self.body_split.sizes()[0]
        if w > 0:
            self._sidebar_saved_width = w
        self._sync_ws_rail()
        self._schedule_save()

    def _sync_ws_rail(self) -> None:
        """Show the workspace rail exactly while the sidebar is collapsed,
        whether the toggle, Ctrl+Shift+B, a drag or a restore closed it.
        Fullscreen owns the rail until it exits. The top bar's toggle icon
        follows the same width."""
        if self._fullscreen.active:
            return
        is_open = self.body_split.sizes()[0] > 0
        self.ws_rail.setVisible(not is_open)
        # a splitter drag lands here on every mouse move
        if self.top_bar.toggle_btn.sidebar_open() != is_open:
            self.top_bar.toggle_btn.set_sidebar_open(is_open)

    def _adopt_existing_model(self, open_trees=()) -> None:
        """Build pages/rows for workspaces created before this window existed
        (session restore happens before the window is constructed).

        The sidebar rebuilds once and the hidden pages get one layout pass,
        after every page has its cards and the rows have their order,
        categories, stats and open file trees. Workspace by workspace, each
        add rebuilt the sidebar and laid out every page before it: 0.5 to
        0.9 s for 15 workspaces, growing with the square of the count, plus
        the restyle of 135 dead rows (`Sidebar.rebuilds_batched`). The
        pass still comes before anything that reads a card's width: the font
        loop in `_restore_ui_state`, each card's REPLAY_SETTLE_MS backstop
        and `settle_layout`."""
        with self.sidebar.rebuilds_batched(), self.stack.layout_batched():
            for ws in self.manager.workspaces:
                self._on_workspace_added(ws)
                self._pages[ws.id].add_agents(ws.agents)
                for agent in ws.agents:
                    self._watch_agent_name(agent)
                self.sidebar.set_stats(ws.id,
                                       self.manager.workspace_stats(ws.id))
            # arrange rows into the restored order + categories (rows were
            # appended top-level as each workspace was added above)
            self.sidebar.apply_layout(self.manager.sidebar_layout())
            self.sidebar.set_open_file_trees(open_trees)
            # the pass skips the current page, so the active one goes current
            # first and the pass covers every page that stays hidden
            page = self._pages.get(self.manager.active_id)
            if page is not None:
                self.stack.setCurrentWidget(page)
        active = self.manager.active_id
        if active:
            self._on_active_changed(active)

    def _wire_model(self) -> None:
        mgr = self.manager
        mgr.workspaceAdded.connect(self._on_workspace_added)
        mgr.workspaceRemoved.connect(self._on_workspace_removed)
        mgr.workspaceRenamed.connect(self._on_workspace_renamed)
        mgr.activeChanged.connect(self._on_active_changed)
        mgr.terminalAdded.connect(self._on_terminal_added)
        mgr.terminalRemoved.connect(self._on_terminal_removed)
        mgr.workspaceStatsChanged.connect(self.sidebar.set_stats)
        mgr.workspaceStatsChanged.connect(self._on_stats_for_activity)
        # start/stop the countdown tick as messages are queued and drained.
        # Stats are recomputed on every `scheduled_changed`, so this is the
        # one edge that always covers it; _sync_schedule_timer is written to
        # be safe under this signal's high firing rate.
        # ...and the same edge drives the taskbar badge: busy and waiting both
        # recompute stats, which is exactly the pair the overlay encodes. It is
        # coalesced rather than pushed here, since this fires per workspace.
        # A bound method, not a lambda: the manager outlives a deleted window
        # (the smoke runner deletes each test's windows), and only a slot on
        # this object is disconnected when it goes.
        mgr.workspaceStatsChanged.connect(self._on_stats_for_timers)
        mgr.workspacePathChanged.connect(self._on_workspace_path_changed)
        mgr.workspaceLanesChanged.connect(
            lambda ws_id, _on: self._refresh_workspace_lane_toggles(ws_id))
        mgr.githubTestsChanged.connect(self._refresh_workspace_lane_toggles)
        mgr.reviewersChanged.connect(self._on_reviewers_changed)
        mgr.layoutChanged.connect(self._on_layout_changed)
        # an agent just settled on a question ("?" appeared) -> sound the chime
        mgr.agentWaiting.connect(self._on_agent_waiting)
        # ...and one finished a reply the user asked for -> the reply chime
        mgr.agentReplied.connect(self._on_agent_replied)
        mgr.dirty.connect(self._schedule_save)
        # structural changes (add/remove agent or workspace) save IMMEDIATELY,
        # not on the 800 ms debounce — so an abrupt process kill can never lose
        # an agent that the user created
        mgr.terminalAdded.connect(lambda *_: self._save_now())
        mgr.terminalRemoved.connect(lambda *_: self._save_now())
        mgr.workspaceAdded.connect(lambda *_: self._save_now())
        mgr.workspaceRemoved.connect(lambda *_: self._save_now())
        # reordering/categorizing is a structural layout change -> save now
        mgr.sidebarLayoutChanged.connect(lambda *_: self._save_now())

    def _on_agent_waiting(self, ws_id: str, agent_id: str) -> None:
        """An agent just raised its "?" (settled on a prompt/question). Ring the
        notification chime so the user notices even from another workspace —
        unless they've muted it. Non-blocking; a silent no-op if unavailable.

        It rings only for a question that is still there: the "?" has to stand
        for QUESTION_SETTLE_MS, the same wait the event log gives it, on an
        agent whose process is running (_ring_question). A "?" that a redraw
        lights and the next output clears used to ring with nothing left to
        answer. A "?" that comes back restarts the wait.

        One exception: an agent parked on the plan-limit banner raises "?" too
        (that banner comes with a numbered options menu, which is exactly what
        the scrape looks for), but it is not a question the user can answer —
        the only cure is time. Ringing for it would wake someone at 4am for
        nothing, and auto-continue is about to handle it unattended anyway, so
        the badge still lights but the bell stays quiet. Nor does an agent
        at work on a plan whose reply merely ended on a question ring: nobody
        is there to chat, and the Plans button shows that the run is held. Its
        menus and permission prompts ring like any other.
        """
        timer = self._question_timers.get(agent_id)
        if timer is None:
            timer = self._question_timers[agent_id] = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(
                lambda: self._ring_question(ws_id, agent_id))
        timer.start(QUESTION_SETTLE_MS)

    def _ring_question(self, ws_id: str, agent_id: str) -> None:
        """The wait of _on_agent_waiting is over: ring if the question still
        needs the user. Each ring leaves an audit line, so a chime nobody can
        place is traced to its agent, or to no agent of this window."""
        timer = self._question_timers.pop(agent_id, None)
        if timer is not None:
            timer.deleteLater()
        agent = self.manager.agent(ws_id, agent_id)
        if (not self._sound_enabled or agent is None
                or not agent.is_running() or not agent.is_waiting()
                or agent.is_limit_blocked()
                or (agent.only_asks_in_words()
                    and self.plans.at_work(agent))):
            return
        self._store_audit(f"CHIME question agent={agent.spec.name} ws={ws_id}")
        self._play_chime(chime.QUESTION)

    def _on_agent_replied(self, ws_id: str, agent_id: str) -> None:
        """An agent finished a reply the user asked for (the agent already
        filtered out questions, limit cut-offs and plain shells; see
        TerminalAgent._announce_reply). Ring the reply chime if it is on."""
        if self._reply_sound_enabled:
            self._play_chime(chime.REPLY)

    # ---------------------------------------------------- plan usage ------
    def plan_usage(self):
        """The latest plan-usage reading (`claude_usage.Usage`), or None before
        the first one lands. Public: this plus `planLimitReached` /
        `planLimitCleared` is the API other features hook into — `.blocked`
        says whether the account is cut off, `.resets_at` says until when."""
        return self._usage

    def start_usage_polling(self) -> None:
        """Begin polling every usage source a pill (or, for Claude, the
        plan-limit machinery) wants. OPT-IN, called by main.py only, exactly
        like `quit_on_close`, and for the same reason: the smoke suite
        constructs many windows per process and must never touch the network
        (or the user's real account). Tests feed synthetic readings through
        `_on_usage_ready` and friends instead.

        THERE IS NO CACHED SEED, on purpose. A stored reading goes stale
        exactly where it matters most: a 5-hour window is routinely spent and
        reopened between one launch and the next, so a restored figure is not
        merely old, it is wrong in the direction that misleads. Enabled pills
        start loading and show only numbers fetched this run. The second GPT
        pill becomes visible once the account reports that window.

        The Claude poller runs even with both Claude pills closed:
        planLimitReached, planLimitCleared and plan_usage() hang off its
        reading, and auto-continue depends on them. Closing a pill hides a
        readout; it does not switch a feature off. The other pollers run only
        while one of their pills is on, since nothing else reads them."""
        self._polling = True
        self.top_bar.mark_usage_loading()   # every enabled pill, from t=0
        self._usage_tick_timer.start()
        for poller in self._usage_pollers.values():
            poller.start()                  # a poller nothing wants stays off

    def arm_stall_probe(self) -> None:
        """Log event-loop stalls to session.log as `PERF stall` lines, and
        the GUI thread's stack in a block of seconds as a `PERF hang` line,
        from the sampler's snapshots in hang.log beside the session file
        (app/perf_audit.py). OPT-IN, called by main.py only, like
        `start_usage_polling`: the suite builds many windows per process and
        must never write these lines or run the timer unless a test arms it
        on purpose."""
        from ..perf_audit import StallProbe
        if self._stall_probe is None:
            self._stall_probe = StallProbe(
                self.store, self._agent_name_for_view, self,
                dump_path=str(self.store.path.with_name("hang.log")))
        self._stall_probe.start()

    def _agent_name_for_view(self, view) -> str:
        """The name of the agent whose card shows `view`, or "" for a view
        no card owns any more."""
        for page in self._pages.values():
            for card in page.cards:
                if card.terminal is view:
                    return card.agent.spec.name
        return ""

    def usage_poller(self, name: str) -> usage_poll.UsagePoller:
        """The poller behind one usage source ("claude", "gemini", "codex",
        "grok", "muse")."""
        return self._usage_pollers[name]

    def _tracker_has_control(self, key: str) -> bool:
        """Can the user see and switch this tracker off right now? A Gemini or
        Codex tracker whose window the account doesn't report has no menu entry
        and no X, so it must not keep the poller running on its own. Before
        the first reading every window is unknown, and a saved tracker that
        is on still counts, or nothing would ever poll to find its window."""
        if key not in DYNAMIC_TRACKER_KEYS:
            return True
        pill = self.top_bar.usage_pills_for((key,))[0]
        return not pill.has_reading() or pill.tracker_label() is not None

    def _poller_for(self, key: str) -> usage_poll.UsagePoller | None:
        return next((p for p in self._usage_pollers.values()
                     if key in p.source.tracker_keys), None)

    def _on_usage_refresh(self) -> None:
        """The user clicked a readout. Every poller clears its backoff and
        polls now: they are asking now, and leaving a timer parked sixteen
        minutes out behind a run of 429s would make a successful manual refresh
        look like it fixed nothing."""
        for poller in self._usage_pollers.values():
            poller.refresh()

    # the three entry points the smoke suite feeds synthetic readings through,
    # exactly as a finished fetch would arrive
    def _on_usage_ready(self, reading) -> None:
        self._usage_pollers["claude"].deliver(reading)

    def _on_gemini_usage_ready(self, reading) -> None:
        self._usage_pollers["gemini"].deliver(reading)

    def _on_codex_usage_ready(self, reading) -> None:
        self._usage_pollers["codex"].deliver(reading)

    def _on_grok_usage_ready(self, reading) -> None:
        self._usage_pollers["grok"].deliver(reading)

    def _on_muse_usage_ready(self, reading) -> None:
        self._usage_pollers["muse"].deliver(reading)

    def _on_claude_usage_absent(self) -> None:
        """No Claude login at all: the poller has cleared both pills and
        stopped. No Claude account also means no plan limit to recover from,
        so don't leave two switches on the bar that can never do anything."""
        self.top_bar.set_recovery_available(False)
        self.top_bar.sync_usage_pills()

    def _apply_usage(self, reading) -> None:
        """Adopt a Claude reading and fire the plan-limit edges. The poller
        has already put it into both Claude pills.

        NEVER marks the session dirty. See the transient-signal rule in
        CLAUDE.md: this runs every 90 seconds for the life of the process.
        """
        if self._closing:
            return      # a fetch that lands mid-shutdown must not fire edges
        self._usage = reading
        blocked = reading.blocked
        if blocked is not None and not self._plan_blocked:
            self._plan_blocked = True
            self.planLimitReached.emit(blocked)
        elif blocked is None and self._plan_blocked:
            self._plan_blocked = False
            self.planLimitCleared.emit()

    @perf_section("usage_tick")
    def _tick_usage(self) -> None:
        """Re-render the countdowns from the clock alone, no network. Also
        where each poller follows the work (whether agents are busy changes
        constantly, so a cheap 20 s sweep retunes rather than every
        activity_changed) and notices the machine waking from sleep."""
        self.top_bar.tick_usage()
        self._follow_picked_logins()
        for poller in self._usage_pollers.values():
            poller.tick()

    @staticmethod
    def _picked_login_ids() -> tuple:
        return tuple(accounts.active_account(p).id
                     for p in accounts.SWITCHABLE)

    def _follow_picked_logins(self, recheck: bool = False) -> None:
        """Move each pill and the reviewers to the login new agents start on
        (usage_poll WHICH LOGIN): on the pill menu's pick at once, and on
        the usage tick for a pick made in Accounts and Integrations. The
        old login's reading goes with it, so nothing acts on it as the
        new one's. `recheck` (Accounts and Integrations changed or closed,
        where the user signs in) also polls again a pill its login's
        missing sign-in stopped."""
        picked = self._picked_login_ids()
        if picked != self._picked_logins:
            self._picked_logins = picked
            self._apply_review_fallback()
        moved = False
        for name, poller in self._usage_pollers.items():
            if not (poller.follow_login()
                    or (recheck and poller.retry_absent())):
                continue
            moved = True
            if name == "claude":
                self._usage = None
                # the old login may have had none (_on_claude_usage_absent);
                # a new one without any says so again on its first poll
                self.top_bar.set_recovery_available(True)
            elif hasattr(self, f"_{name}_usage"):
                setattr(self, f"_{name}_usage", None)
        if moved:
            self.top_bar.sync_usage_pills()

    def _on_usage_tracker_toggled(self, key: str, on: bool) -> None:
        """The X on a pill, or an entry in the + menu. One handler for both, so
        the two controls of the same preference can never disagree."""
        if key not in USAGE_TRACKER_KEYS:
            return
        self._usage_trackers[key] = bool(on)
        for parent, child in USAGE_TRACKER_FOLLOWS:
            if (key == parent and not on
                    and not self.top_bar._usage_pills[child].has_reading()):
                # before the first reading the second tracker has no menu
                # entry and no X, and still counts for polling
                # (_tracker_has_control): switching the first off takes it
                # along, or it keeps polling and a pill appears later. After
                # a reading that rule ignores it, so its saved choice is left
                # alone. Only off is carried: switching back on must not undo
                # a saved "weekly off".
                self._usage_trackers[child] = False
        self.top_bar.set_usage_trackers(self._usage_trackers)
        # a UI PREFERENCE, like sound_enabled. The READING it governs stays
        # transient and still never reaches a save.
        self._schedule_save()
        poller = self._poller_for(key)
        if poller is None:
            return
        if not on:
            if not poller.wanted():
                poller.stop()                # nothing consumes it now
            return
        # Switched back on: load it NOW rather than leave a gap until the next
        # poll. The loading state goes up first, so the pill is on the bar
        # before a fetch that can take ~3s comes back.
        self.top_bar.mark_usage_loading(key)
        if not self._polling:
            return              # this window never opted in; never fetch
        if poller.is_running():
            poller.poll()
        else:
            poller.start()

    def _on_auto_continue(self, on: bool) -> None:
        """User toggled resume-on-limit-reset from the top bar."""
        self._auto_continue = bool(on)
        self._schedule_save()   # a UI preference, like sound_enabled

    def _on_startup_recovery(self, on: bool) -> None:
        """User toggled recover-at-startup from the top bar."""
        self._startup_recovery = bool(on)
        self._schedule_save()   # a UI preference, like sound_enabled

    def recover_blocked_at_startup(self) -> bool:
        """Find agents the plan limit stopped BEFORE this run, and arm them to
        be resumed. Returns whether a scan started.

        OPT-IN and called from main.py only, exactly like `start_usage_polling`
        and `quit_on_close`: the smoke suite shares `create_main_window` and
        must never type into a real agent or read the user's real transcripts.

        The live latch cannot see these — after a restart each agent's screen
        shows a REPLAYED conversation, which `_scrape_limit` deliberately
        ignores as history. The transcript is the durable record instead: it
        still ends exactly where the limit stopped it.

        The transcript reads (0.7 s over 14 transcripts, cold) run on a worker
        and hand plain tuples back. The GUI thread files and arms what they
        found when they land (`_arm_startup_cut_offs`), and
        `startup_scan_pending` says they haven't yet.

        This only ARMS them. Delivery stays with the one watchdog
        (`_check_limit_resets`), so there is a single resume path to get right
        — including waiting for a freshly launched TUI to become prompt-ready.
        """
        if self._startup_scan is not None:
            return False        # the reads in flight answer this one too
        self._startup_armed = 0
        if not self._startup_recovery:
            return False
        # 1. LOOK EVERYWHERE. Every agent in every workspace is examined,
        #    running or not, and every cut-off found is filed — the record is
        #    supposed to be complete even where the action is selective.
        #    Read here, on the GUI thread: the worker never touches an agent.
        targets = [(agent.id, agent.spec.cwd, agent.spec.session_id,
                    agent.spec.provider)
                   for agent in self.manager.all_agents()
                   if agent.spec.provider in ("claude", "openai")
                   and agent.is_pty
                   # already latched live; nothing to reconstruct
                   and not agent.is_limit_blocked()]
        from .self_update_dialog import Job
        self._startup_scan = Job(lambda: _read_cut_offs(targets), self,
                                 name="ai-hive-limit-scan", poll_ms=15)
        self._startup_scan.finished.connect(self._on_startup_scan)
        self._startup_scan.start()
        return True

    def startup_scan_pending(self) -> bool:
        return self._startup_scan is not None

    def _on_startup_scan(self, results) -> None:
        self._startup_scan = None
        # a window closing, or a toggle turned off while the reads ran,
        # drops them: arming would start agents nobody wants started now
        if self._closing or not self._startup_recovery:
            return
        if isinstance(results, Exception):   # Job's report of a crashed read
            self._limit_audit(f"STARTUP-SCAN failed: {results!r}")
            return
        self._startup_armed = self._arm_startup_cut_offs(results)

    def _arm_startup_cut_offs(self, results) -> int:
        """The GUI-thread half of `recover_blocked_at_startup`: `results` is
        what `_read_cut_offs` read. Returns how many agents it armed."""
        agents = {agent.id: agent for agent in self.manager.all_agents()}
        found: list[tuple] = []           # (agent, record, info)
        for agent_id, cwd, session_id, info in results:
            # The gate: no stoppage message, no action.
            if not info or not info["cut_off"] or not info["at"]:
                continue
            agent = agents.get(agent_id)
            if agent is None:
                continue        # closed while the reads ran
            spec = agent.spec
            # the reads ran off this thread, and the agent may have moved to
            # another conversation since. The cut-off belongs to the one read.
            if (spec.cwd, spec.session_id) != (cwd, session_id):
                self._limit_audit(f"STARTUP-SKIP agent={spec.name} (its "
                                  f"conversation changed during the scan)")
                continue
            if agent.is_limit_blocked():
                continue        # latched live meanwhile
            # autostart resumed this agent while the reads ran, and the user
            # may have typed into it: read the verdict again. A cache hit
            # unless the transcript changed since the worker read it.
            info = transcripts.agent_cut_off(spec.provider, cwd, session_id)
            if not info or not info["cut_off"] or not info["at"]:
                self._limit_audit(f"STARTUP-SKIP agent={spec.name} (its "
                                  f"conversation carried on during the scan)")
                continue
            record = self._ledger_cut_off(agent, info["at"],
                                          info["resets_at"], info["window"],
                                          info["banner"], source="transcript")
            found.append((agent, record, info))
        if not found:
            return 0

        # 2. ACT ON THE MOST RECENT WINDOW ONLY. Agents stopped by one window
        #    all state the same reset clock, so they group; anything from an
        #    earlier window is history that has already had its chance.
        #    Per login (app/accounts.py): each account has its own windows,
        #    so one login's newest cut-off never makes another's history.
        by_login: dict[tuple, list] = {}
        for agent, record, _info in found:
            login = (agent.spec.provider, agent.spec.account or "")
            by_login.setdefault(login, []).append(record)
        newest_keys = {tuple(r["key"]) for records in by_login.values()
                       for r in limit_ledger.latest_window(records)}
        closed = limit_ledger.closed_at(
            limit_ledger.read_all(self._ledger_dir()))

        armed = 0
        for agent, record, info in found:
            key = tuple(record["key"])
            name = agent.spec.name
            if key not in newest_keys:
                self._limit_audit(f"STARTUP-SKIP agent={name} (an earlier "
                                  f"window, cut off {record['at_local']})")
                continue
            # Already resolved in an earlier run — resumed, or given up on.
            # Without this the same abandoned conversation would be revived on
            # every launch for as long as its transcript ends on the banner.
            # A Codex one is judged by time too (`_sweep_codex_cut_offs`).
            if key in closed and not (agent.spec.provider == "openai"
                                      and record["at"] > closed[key]):
                self._limit_audit(f"STARTUP-SKIP agent={name} "
                                  f"(already resolved)")
                continue
            # One asleep since before this launch was not stopped by the
            # limit (a limit-blocked agent never sleeps): only the user
            # wakes it.
            if agent.restored_asleep and agent.sleep_kept():
                self._limit_audit(f"STARTUP-SKIP agent={name} (asleep)")
                continue
            # A card the user left stopped IS started here: it was stopped BY
            # THE LIMIT, not by the user, so leaving it alone would silently
            # drop exactly the work this feature exists to rescue. Only agents
            # with a corroborated cut-off get this — never a blanket autostart.
            if not agent.is_running():
                # It MUST come back as a resume. `start()` mints a fresh
                # session id for a non-resume launch, which would open an empty
                # conversation and abandon the very transcript that proved the
                # cut-off — and `spec.resume` has already been consumed if the
                # user stopped this card during an earlier run. We have just
                # read that transcript, so resuming it is known-good.
                agent.spec.resume = True
                self._limit_audit(f"STARTUP-START agent={name}")
                agent.start()
            agent.mark_limit_blocked(record["reset_at"] or None,
                                     from_startup=True,
                                     cut_off_at=record["at"],
                                     window=record["window"],
                                     banner=record["banner"],
                                     exact=info.get("exact", False))
            armed += 1
        self._limit_audit(f"STARTUP-SCAN found={len(found)} armed={armed}")
        return armed

    # ------------------------------------------------- the cut-off ledger ---
    def _ledger_dir(self) -> str:
        """Where `limit_events.jsonl` lives — beside session.json, so a cut-off
        record travels with the session it belongs to."""
        try:
            return str(self.store.path.parent)
        except Exception:
            return ""

    def _ledger_cut_off(self, agent, at: float, reset_at: float,
                        window: str, banner: str, source: str) -> dict:
        """File one cut-off in the durable ledger and return the record.

        Always returns a usable record even when the write fails, because the
        caller navigates by its `key`; a failed write is audited, never raised
        (the ledger observes the recovery, it must not be able to break it).
        """
        ws = self.manager.workspace_of(agent.id)
        spec = agent.spec
        record = limit_ledger.record_cut_off(
            self._ledger_dir(), cwd=spec.cwd, session_id=spec.session_id,
            at=at, reset_at=reset_at or 0.0,
            ws_id=(ws.id if ws else ""), ws_name=(ws.name if ws else ""),
            agent_name=spec.name, task=agent.current_task or "",
            window=window, banner=banner, source=source)
        if record is not None:
            self._ledger_seen.add(tuple(record["key"]))
        if record is None:
            self._limit_audit(f"LEDGER-FAIL agent={spec.name}")
            record = {"key": limit_ledger.key_of(spec.cwd, spec.session_id,
                                                 reset_at or 0.0, at),
                      "at": at, "at_local": limit_ledger.local_stamp(at),
                      "reset_at": reset_at or 0.0, "window": window,
                      "banner": banner}
        return record

    def _ledger_key(self, agent) -> list:
        """The ledger identity of the cut-off this agent is currently latched
        on — see `limit_ledger.key_of` for why it is not the agent's id."""
        return limit_ledger.key_of(agent.spec.cwd, agent.spec.session_id,
                                   agent.limit_resets_at() or 0.0,
                                   agent.limit_cut_off_at())

    def _ledger_outcome(self, agent, outcome: str, detail: str = "") -> None:
        limit_ledger.record_outcome(self._ledger_dir(), self._ledger_key(agent),
                                    outcome, tries=agent.limit_attempts(),
                                    detail=detail)
        self._log_limit_outcome(agent, outcome, agent.limit_attempts(), detail)

    def _log_limit_outcome(self, agent, outcome: str, tries: int = 0,
                           detail: str = "") -> None:
        """Mirror a ledger outcome into the event log, beside every
        `record_outcome` call, so the log's cut-off row closes the moment the
        ledger's record does."""
        if self.event_hub is not None:
            self.event_hub.limit_outcome(agent, outcome, tries, detail)

    def _snapshot_screens(self, agents=None) -> int:
        """Persist every pty agent's screen and drop the ones nothing claims.

        Never raises: this runs inside `closeEvent`, after the authoritative
        save, and a cosmetic feature must not be able to interfere with a
        clean shutdown."""
        from .. import screen_snapshot
        try:
            agents = list(self.manager.all_agents() if agents is None
                          else agents)
            root = str(self.store.path.parent)
            written = screen_snapshot.save_for_agents(agents, root)
            # keys go stale on their own: every /clear or fork mints a new
            # conversation, so without this the directory only ever grows
            screen_snapshot.prune(root, screen_snapshot.keys_for_agents(agents))
            return written
        except Exception:
            return 0

    def _store_audit(self, message: str) -> None:
        """Plain forensic line in session.log, for callers that have no store
        of their own (the manager's degraded-save path). Same never-raise rule
        as `_limit_audit`."""
        try:
            self.store.audit(message)
        except Exception:
            pass

    def _limit_audit(self, message: str) -> None:
        """Forensic line in session.log for the auto-continue path.

        Not decoration: this feature has now failed silently twice, and both
        times the cause had to be reconstructed hours later from transcript
        timestamps and inference. A latch that never fired and a latch that
        fired into a still-closed window look identical from outside; these
        lines tell them apart in seconds.
        """
        try:
            self.store.audit(f"LIMIT {message}")
        except Exception:
            pass    # forensics must never break the feature they observe

    def _on_agent_limit_blocked(self, ws_id: str, agent_id: str) -> None:
        agent = self.manager.agent(ws_id, agent_id)
        if agent is None:
            return
        # The menu carries no clock and the banner that does may have scrolled
        # out of the searched region, so a latch can arrive with no due time —
        # which strands the network-free watchdog and leaves only the flaky
        # usage API. The ACCOUNT reading knows when the window reopens even
        # when the screen doesn't, so borrow it. CLAUDE's account, and therefore
        # only for a Claude agent: filling a Gemini latch with the time the
        # Claude plan reopens would nudge it at an unrelated moment.
        # The reading is the pill's login's (usage_poll WHICH LOGIN): an
        # agent on another Claude account keeps to what its own screen said.
        if (agent.spec.provider == "claude"
                and (agent.spec.account or "") == self._usage_login("claude")
                and agent.limit_resets_at() is None):
            usage = self.plan_usage()
            if usage is not None:
                agent.set_limit_reset(usage.resets_at)
        at = agent.limit_resets_at()
        when = (time.strftime("%Y-%m-%d %H:%M", time.localtime(at)) if at
                else "unknown")
        exact = "" if agent.limit_reset_exact() else " (bare clock)"
        self._limit_audit(f"BLOCKED agent={agent.spec.name} resets={when}"
                          f"{exact if at else ''} "
                          f"window={agent.limit_window() or '-'}")
        # a fresh cut-off gets the full patience budget again, and a fresh
        # account check
        self._limit_wait_ticks.pop(agent_id, None)
        self._limit_hold.pop(agent_id, None)
        self._claude_auto_said.pop(agent_id, None)
        # File it durably. Skipped when this cut-off is already on record: the
        # startup scan files before it arms, and a failed verify re-latches the
        # same cut-off, so this signal fires more than once per episode.
        key = tuple(self._ledger_key(agent))
        if key not in self._ledger_seen:
            self._ledger_cut_off(agent, agent.limit_cut_off_at(), at or 0.0,
                                 agent.limit_window(),
                                 agent.limit_banner_text(), source="live")
        # The phantom check reads the interrupted turn out of the conversation
        # on disk; only Claude writes one, so a Gemini latch has nothing to
        # re-examine and simply stands.
        if agent.spec.provider == "claude":
            QTimer.singleShot(LIMIT_PHANTOM_CHECK_MS,
                              lambda: self._dismiss_if_phantom(ws_id, agent_id,
                                                               key))
        # another login of the provider may still have room
        self._offer_account_switch(ws_id, agent_id)

    def _dismiss_if_phantom(self, ws_id: str, agent_id: str, key: tuple) -> None:
        """Shortly after a live latch: was the interrupted turn something the
        user or AI Hive actually asked for, or Claude Code's own background-
        task-notification auto-continuing on its own? Both render the
        identical "Stop and wait for limit to reset" menu, so the screen
        genuinely cannot tell them apart — the transcript can, because it
        carries the raw record behind the banner (see
        `transcripts._is_synthetic_user_turn`).

        Gated on POSITIVE evidence (`info["synthetic"]`), NOT on the absence
        of a cut-off, and that difference is the whole safety of running this
        early. `_auto_continue_agent` may dismiss on a plain `not cut_off`
        because it runs at reset time, hours later, when the transcript is
        certainly written; three seconds after the banner was DRAWN it may
        not be, and a running agent's transcript always exists, so an
        unflushed banner reads as `cut_off False` rather than None (see
        `transcripts.limit_cut_off`). Dismissing on that would clear a
        genuine latch during the race — the exact inversion the tri-state
        exists to prevent, and unrecoverable unless the parked TUI happens to
        redraw and re-latch. So only a transcript that positively SHOWS the
        interrupted turn was Claude Code's own plumbing clears anything here;
        every other reading leaves the latch alone and the nudge-time check
        remains the backstop.
        """
        if self._closing:
            return
        agent = self.manager.agent(ws_id, agent_id)
        if agent is None or not agent.is_limit_blocked():
            return
        if tuple(self._ledger_key(agent)) != key:
            return   # a newer cut-off has since taken this one's place
        info = transcripts.limit_cut_off(agent.spec.cwd, agent.spec.session_id)
        if info is None or not info.get("synthetic"):
            return
        self._limit_audit(
            f"PHANTOM agent={agent.spec.name} (the interrupted turn was a "
            f"background/system notification, not real work)")
        self._ledger_outcome(agent, limit_ledger.DISMISSED,
                             detail="trivial background-task cut-off")
        agent.clear_limit_block()

    @perf_section("limit_watch")
    def _check_limit_resets(self) -> None:
        """Network-free trigger: resume any cut-off agent whose OWN banner said
        the limit would be back by now.

        This is the RELIABLE half, and it exists because the API half isn't:
        the usage endpoint 429s intermittently, and its "cleared" edge only
        fires if this same process also observed the blocked state first — so a
        restart, a bad poll, or a missed edge silently costs a whole night. The
        banner states its reset time in local clock time, latched when it was
        drawn, so this needs neither the network nor process continuity.

        It does not ignore the network when the network has an answer,
        though: a Claude agent whose clock has passed still waits while a
        reading taken after that reset shows its limit spent
        (`_account_verdict`). The wait for such a reading is bounded, so the
        clock still decides when the endpoint is down.
        """
        if self._closing or not self._ready:
            return
        # Warm the limit cache off-thread. The GUI rechecks current pins,
        # eligibility and file stamps when the reads land. Never queue scans
        # behind a slow disk or strand other providers if a scan gets stuck.
        targets = [(a.id, a.spec.cwd, a.spec.session_id)
                   for a in self.manager.all_agents()
                   if a.spec.provider == "claude" and a.spec.session_id
                   and (a.is_limit_blocked() or (
                       a.is_pty and a.is_running() and not a.is_busy()))]
        if targets and self._limit_scan is None:
            from .self_update_dialog import Job
            self._limit_scan = Job(lambda: _read_cut_offs(targets), self,
                                   name="ai-hive-limit-watch", poll_ms=15)
            self._limit_scan.finished.connect(self._on_limit_scan)
            self._limit_scan.start()
        else:
            self._finish_limit_check()

    def _on_limit_scan(self, results) -> None:
        self._limit_scan = None
        if not self._closing and self._ready:
            if isinstance(results, Exception):
                self._limit_audit(f"LIMIT-SCAN failed: {results!r}")
            self._finish_limit_check()

    @perf_section("limit_watch")
    def _finish_limit_check(self) -> None:
        # A newly adopted cut-off gets its due check in the same pass.
        self._sweep_transcript_cut_offs(transcripts.cached_limit_cut_off)
        self._clear_carried_on_latches(transcripts.cached_limit_cut_off)
        self._sweep_codex_cut_offs()
        now = time.time()
        # Late-fill a due time for anything still lacking one (the account
        # reading may only have arrived after the cut-off was latched).
        usage = self.plan_usage()
        read_on = self._usage_login("claude")
        if usage is not None and usage.resets_at:
            for a in self.manager.all_agents():
                # Claude's window, so only Claude's agents — see the
                # cross-provider rule in `_resume_blocked_agents`. A Gemini
                # latch always carries its own countdown anyway.
                if (a.spec.provider == "claude"
                        and (a.spec.account or "") == read_on
                        and a.is_limit_blocked()
                        and a.limit_resets_at() is None):
                    a.set_limit_reset(usage.resets_at)

        account_clear = usage is not None and usage.blocked is None

        def due(a):
            # The reading is the Claude pill's login's (usage_poll WHICH
            # LOGIN). An agent on another account goes by its own clock, and
            # with none, the longest a window can last.
            own = (a.spec.provider == "claude"
                   and (a.spec.account or "") != read_on)
            # A 7-DAY window (weekly, and the Opus/Sonnet/Fable ones) is not
            # readable off a BARE clock: "resets 8pm" can be days away, and
            # `parse_reset_clock` can only ever resolve that to the next 8pm.
            # Acting on it would nudge days early, every day. So unless the
            # reset is exact (a dated clock, which the CLI prints for anything
            # >24 h out, or the transcript's quotaLimits epoch), such a
            # cut-off waits for the account reading instead.
            # An agent on another account has no reading to wait for, and
            # its bare clock is less than 24 h out (the CLI dates anything
            # later), so it goes by that clock.
            if (a.limit_window() in SEVEN_DAY_WINDOWS
                    and not a.limit_reset_exact() and not own):
                return account_clear
            at = a.limit_resets_at()
            if at is not None:
                # ...and even a session clock gets slack: the banner names a
                # minute, not an instant, and a nudge into a window that is
                # still shut spends one of very few retries.
                if at + LIMIT_RESET_GRACE_S > now:
                    return False
                # The clock says the window reopened. Ask the account too.
                return own or self._account_verdict(a, at, usage, now)
            # Still no clock from anywhere — screen silent, API unreachable.
            # A latch must never become permanent for want of a timestamp
            # (observed live: `resets=unknown` at 05:10 sat untouched for five
            # hours), so fall back to the longest a window can possibly last.
            return (a.limit_latched_at()
                    and now - a.limit_latched_at() >= LIMIT_UNKNOWN_WAIT_S)

        self._resume_blocked_agents(due=due)
        self._check_review_limits(now)
        self._check_switch_backs(now)

    def _review_spent_until(self) -> dict:
        """{reviewer provider: reset epoch} for each provider whose usage
        reading says it is spent right now: the Claude reading behind the
        plan limit, and the Codex one while a GPT pill keeps it polling.
        `review_limits.due_at` lets it push a stated reset out, never in."""
        out = {}
        usage = self.plan_usage()
        if usage is not None and usage.ok and usage.blocked is not None \
                and usage.blocked.resets_at:
            out["claude"] = usage.blocked.resets_at
        codex = self._usage_pollers["codex"].reading()
        if codex is not None and getattr(codex, "ok", False):
            spent = [l.resets_at for l in codex.limits
                     if l.percent >= 100.0 and l.resets_at]
            if spent:
                out["openai"] = max(spent)
        return out

    def _review_spent_for(self, agent, spent: dict) -> dict:
        """`spent` without the readings that are not this agent's reviewers'
        own login's. With an extra login, a reviewer runs on the one its
        provider's pill reads (reviewers.clean_logins); with none, it
        inherits the agent's, so an agent on another account is not
        judged by the pill's reading."""
        picked = self.manager.review_logins
        out = {}
        for provider, at in spent.items():
            pill = self._usage_login(provider)
            if provider in picked:
                ran_on = picked[provider].get("id", "")
            elif agent.spec.provider == provider:
                ran_on = agent.spec.account or ""
            else:
                ran_on = ""
            if pill == ran_on:
                out[provider] = at
        return out

    def _usage_login(self, provider: str) -> str:
        """The login ("" = main) whose reading the pill of agent provider
        `provider` holds (usage_poll WHICH LOGIN)."""
        for poller in self._usage_pollers.values():
            if provider in poller.source.agent_providers:
                return poller.login()
        return ""

    def _check_review_limits(self, now: float) -> None:
        """Run a review again once the reviewer's usage limit has reset
        (app/review_limits.py). The runner left a note beside the agent's
        reviewers file; once every limited reviewer is back, the agent is
        idle and its input box is free (`_schedule_hold`, the gate a
        scheduled message passes), the review command is typed back in.

        Gated by Resume on limit reset, like the plan-limit auto-continue:
        it is the same promise, that a limit does not leave the work
        parked. An agent asleep to free memory is woken for it, one per
        tick, as a scheduled message wakes one. Tries are spaced RETRY_S
        apart and capped at MAX_TRIES per agent, across notes: a retry
        into a limit that is still spent leaves a fresh note that may read
        as due at once, and without the cap that would type the command
        every minute. The count starts over for a review the limit stopped
        first (the note's `chain` is 1; the runner counts one more for each
        run that meets the limit again while a note is there). A review
        the user reran by hand, or the retry itself, removes the note when
        it starts. A try counts once its Enter is in."""
        if not self._auto_continue:
            return
        spent = None
        woke = False
        live = set()
        for agent in self.manager.all_agents():
            if not agent.spec.lane or not agent.is_pty:
                continue
            path = review_limits.note_path(agent.spec.env)
            note = review_limits.read_note(path) if path else None
            if note is None:
                continue
            live.add(agent.id)
            rec = self._review_retry.get(agent.id)
            if rec is None:
                rec = {"at": 0.0, "tries": 0, "last": 0.0}
                self._review_retry[agent.id] = rec
            if rec["at"] != note.at:
                rec["at"] = note.at
                if note.chain == 1:
                    # a review the limit stopped first, not a retry that
                    # met it again: it gets its own tries
                    rec["tries"], rec["last"] = 0, 0.0
                if spent is None:
                    spent = self._review_spent_until()
                due, how = review_limits.due_at(
                    note, self._review_spent_for(agent, spent))
                self._limit_audit(
                    f"REVIEW-LIMIT agent={agent.spec.name} "
                    f"reviewers={note.labels()} "
                    f"resets={review_limits.when_text(due)} ({how})")
            if rec["tries"] >= review_limits.MAX_TRIES:
                continue
            if rec["last"] and now - rec["last"] < review_limits.RETRY_S:
                continue
            if spent is None:
                spent = self._review_spent_until()
            due, _how = review_limits.due_at(
                note, self._review_spent_for(agent, spent))
            if now < due + review_limits.GRACE_S:
                continue
            if agent.is_asleep():
                if not woke and self._wake_agent(agent):
                    woke = True
                    self._limit_audit(f"REVIEW-WAKE agent={agent.spec.name}")
                continue
            if agent.is_busy() or self._schedule_hold(agent):
                continue    # no try spent: the next tick looks again
            if agent.spec.provider != "claude" and agent.is_waiting():
                # an approval menu (Codex's "Action Required"): the Enter
                # would answer it. Claude's box check above already covers
                # its menus, and its free-text question is no menu
                continue
            # counted as it is typed, so no tick types it twice, and given
            # back if its Enter never went in
            rec["tries"] += 1
            rec["last"] = now
            if not agent.nudge(review_limits.nudge_text(note.base),
                               lambda ok, a=agent, r=rec, b=note.base:
                               self._review_nudge_done(a, r, b, ok)):
                rec["tries"] -= 1
                rec["last"] = 0.0
        # Forget an agent only once its note has been gone a while: the
        # retry's own run removes the note as it starts, and a limit still
        # spent writes a new one minutes later, which must not get a fresh
        # count (see the docstring).
        for gone in [k for k, r in self._review_retry.items()
                     if k not in live
                     and now - r["last"] > 2 * review_limits.RETRY_S]:
            del self._review_retry[gone]

    def _review_nudge_done(self, agent, rec: dict, base: str,
                           ok: bool) -> None:
        """The review command's Enter went in (`ok`) or was dropped."""
        if not ok:
            rec["tries"] = max(0, rec["tries"] - 1)
            rec["last"] = 0.0
            self._limit_audit(f"REVIEW-NUDGE-DROPPED agent={agent.spec.name}")
            return
        self._limit_audit(f"REVIEW-NUDGE agent={agent.spec.name} "
                          f"try={rec['tries']} base={base}")
        if rec["tries"] >= review_limits.MAX_TRIES:
            self._limit_audit(f"REVIEW-LAST-TRY agent={agent.spec.name} "
                              f"(no more after {rec['tries']} tries until "
                              f"a review gets past the limit)")
        agent.notice("[reviewer limit reset; asked to run the review again]")
        ws = self.manager.workspace_of(agent.id)
        if ws is not None and ws.board is not None:
            ws.board.append_activity(
                "AI Hive",
                f"asked {agent.spec.name} to run its review again after its "
                f"reviewer's usage limit reset")

    def _account_verdict(self, agent, at: float, usage, now: float) -> bool:
        """Whether a Claude agent whose own reset time `at` has passed may be
        nudged, judged by the account reading. A nudge into a window that is
        still shut spends a retry and types into an agent that cannot answer,
        so the clock alone is not trusted when the account can say more.

        Only a reading taken AFTER `at` counts: one from before the reset
        describes the window that cut the agent off. In it, only the limits
        that stop this agent matter (`ACCOUNT_WIDE_LIMITS`, plus the model's
        own week for an agent cut off on it). One of those still spent, with
        its reset ahead, holds the agent; the account's cleared edge or a
        later tick resumes it. None spent lets it go.

        With no such reading yet, the agent waits for one, and a poll is
        asked for once per hold. That wait ends `LIMIT_ACCOUNT_WAIT_S` past
        the due time, and so does the wait behind a spent limit whose own
        reset has since passed: the endpoint can be down for hours, and a
        latch must not outlive it. Without polling at all (no Claude login,
        or the smoke suite) the clock decides alone, as it always did.
        Holding never counts as an attempt."""
        if agent.spec.provider != "claude":
            return True     # the reading is Claude's; Gemini has its countdown
        stops = ACCOUNT_WIDE_LIMITS + tuple(
            k for k in (MODEL_LIMIT_OF_WINDOW.get(agent.limit_window()),) if k)
        ref = at
        # `ok`: a failed fetch is stamped fresh but carries no limits, which
        # would read as headroom. Only the poller's successes reach `_usage`
        # today, but this check must not lean on that.
        if usage is not None and usage.ok and usage.fetched_at >= at:
            spent = [l for l in usage.limits if l.key in stops
                     and l.percent >= claude_usage.EXHAUSTED_PCT]
            ahead = [l for l in spent
                     if l.resets_at is not None and l.resets_at > now]
            if ahead:
                out = ahead[0]
                when = time.strftime("%Y-%m-%d %H:%M",
                                     time.localtime(out.resets_at))
                self._hold_limit_resume(
                    agent, f"spent:{out.key}",
                    f"the account reading after the reset still has "
                    f"{out.label} spent, until {when}")
                return False
            if not spent:
                self._release_limit_hold(agent, clock_only=False)
                return True
            # spent, but its own reset has passed (or it named none): the
            # reading is history now, so wait for one taken after that
            ref = max([at] + [l.resets_at for l in spent
                              if l.resets_at is not None])
        if self._polling and now < ref + LIMIT_RESET_GRACE_S + LIMIT_ACCOUNT_WAIT_S:
            if self._hold_limit_resume(
                    agent, f"stale:{int(ref)}",
                    "waiting for a usage reading taken after the reset"):
                self._usage_pollers["claude"].poll()
            return False
        self._release_limit_hold(agent, clock_only=self._polling)
        return True

    def _hold_limit_resume(self, agent, reason: str, detail: str) -> bool:
        """Record that the account check is holding `agent`. True when this
        is a new hold (or a new reason), which is when it is audited."""
        if self._limit_hold.get(agent.id) == reason:
            return False
        self._limit_hold[agent.id] = reason
        self._limit_audit(f"HOLD agent={agent.spec.name} ({detail})")
        return True

    def _release_limit_hold(self, agent, clock_only: bool) -> None:
        """The account check let `agent` go. `clock_only` when polling is on
        but no reading after the reset ever came, which is audited once per
        cut-off (a WAIT or a retry spacing calls this again every tick); a
        hold the account itself cleared is audited as such."""
        held = self._limit_hold.get(agent.id)
        if clock_only:
            if held != "clock":
                self._limit_hold[agent.id] = "clock"
                self._limit_audit(f"CLOCK-ONLY agent={agent.spec.name} (no "
                                  f"usage reading after the reset, going on "
                                  f"the clock)")
            return
        self._limit_hold.pop(agent.id, None)
        if held and held != "clock":
            self._limit_audit(f"ACCOUNT-CLEAR agent={agent.spec.name}")

    def _leave_to_claude(self, agent, now: float) -> bool:
        """Whether this pass leaves a cut-off Claude agent to Claude Code's
        own auto-continue, judged by the notices Claude writes into the
        conversation (`limit_banner.auto_continue_state`).

        Armed: Claude sends its own hidden continuation 30 to 90 s after the
        reset. Typing before it counts as a manual submit, which cancels
        Claude's timer and puts a visible prompt where Claude's hidden one
        would have gone. Every nudge on record did that, because the
        account's cleared edge fires 8 s after the reset. So an armed agent
        is left alone until CLAUDE_OWN_CONTINUE_S past its reset. If Claude
        continued by then, `_clear_carried_on_latches` files it as
        SELF-RESUMED; if not, AI Hive steps in as before. Only a notice
        written since this claude process started counts: the timer lives
        in memory and dies with the process, and a hard kill writes nothing
        to say so.

        Cancelled by a person (Esc or Ctrl+C on the timer): the cut-off is
        dismissed and the agent left parked, unless the Esc was AI Hive's.
        Only a cancel from this claude process counts. One from an earlier
        process may have been AI Hive's own Ctrl+C on a stop, or an Esc it
        sent before a restart (`_app_esc_at` lives in memory), so AI Hive
        resumes that cut-off as it did before it read these notices.

        Given up, or waiting for Enter after a sleep: AI Hive resumes it on
        its usual schedule, and the log says why, once."""
        if agent.spec.provider != "claude":
            return False
        # The periodic worker normally just read this. For a changed file
        # or a separate account-clear trigger, check again before allowing
        # a nudge that could cancel Claude's own timer.
        spec = agent.spec
        info = transcripts.cached_limit_cut_off(spec.cwd, spec.session_id)
        if info is None:
            info = transcripts.limit_cut_off(spec.cwd, spec.session_id)
        if not info or not info["cut_off"] or not info.get("auto"):
            return False
        state, said_at = info["auto"], info["auto_at"]
        name, note = agent.spec.name, info.get("auto_note", "")[:100]
        current = said_at >= agent.session_started_at()

        def once(tag: str, message: str) -> None:
            if self._claude_auto_said.get(agent.id) != (tag, said_at):
                self._claude_auto_said[agent.id] = (tag, said_at)
                self._limit_audit(message)

        if state == "armed":
            if not current:
                return False    # that timer died with an earlier process
            # a re-arm ("... reached again · continuing automatically at
            # 9:50pm") names a later reset than the cut-off it follows
            at = max(info["resets_at"] or agent.limit_resets_at() or 0.0,
                     limit_banner.banner_reset_at(info.get("auto_note", ""),
                                                  said_at) or 0.0)
            if not at:
                return False
            until = at + CLAUDE_OWN_CONTINUE_S
            if now < until:
                once("defer", f"DEFER agent={name} (Claude Code continues it "
                              f"itself after the "
                              f"{time.strftime('%H:%M', time.localtime(at))} "
                              f"reset; AI Hive steps in at "
                              f"{time.strftime('%H:%M:%S', time.localtime(until))}"
                              f" if it has not)")
                return True
            once("late", f"CLAUDE-LATE agent={name} (Claude Code's own "
                         f"continue has not run, stepping in)")
            return False
        if state == "cancelled":
            esc_at = self._app_esc_at.get(agent.id, 0.0)
            if esc_at and esc_at - 1 <= said_at <= esc_at + APP_ESC_WINDOW_S:
                once("ours", f"CLAUDE-STOPPED agent={name} (AI Hive's own Esc "
                             f"cancelled Claude Code's continue)")
                return False
            if not current:
                once("earlier", f"CLAUDE-STOPPED agent={name} (cancelled in "
                                f"an earlier claude process, not known to be "
                                f"the user's)")
                return False
            self._limit_audit(f"USER-CANCELLED agent={name} (Esc on Claude "
                              f"Code's automatic continue, leaving it parked)")
            detail = "the user cancelled Claude Code's automatic continue"
            self._ledger_outcome(agent, limit_ledger.DISMISSED, detail=detail)
            # the transcript sweep looks the cut-off up by the conversation's
            # own reset, which can differ from the latch's (an exact epoch
            # against a clock parsed to the minute): close that key too, or
            # the sweep re-latches it and this dismisses it every minute
            seen = limit_ledger.key_of(agent.spec.cwd, agent.spec.session_id,
                                       info["resets_at"] or 0.0, info["at"])
            if seen != self._ledger_key(agent):
                limit_ledger.record_outcome(
                    self._ledger_dir(), seen, limit_ledger.DISMISSED,
                    tries=agent.limit_attempts(), detail=detail)
            agent.clear_limit_block()
            agent.notice("[automatic continue cancelled; AI Hive will not "
                         "resume this cut-off]")
            return True
        if state == "off":
            once("off", f"CLAUDE-STOPPED agent={name} note={note!r}")
        elif current:
            once("stale", f"CLAUDE-STALE agent={name} (Claude Code is waiting "
                          f"for Enter after the reset)")
        return False

    def _sweep_transcript_cut_offs(self, lookup=transcripts.limit_cut_off) -> int:
        """The SECOND detector: latch any idle Claude agent whose conversation
        on disk ends on a cut-off the live screen never latched. Returns how
        many it adopted.

        The screen scrape is fast but fragile. It has missed real cut-offs
        three separate ways (a banner painted under the tool-result gutter, a
        banner drawn with cursor jumps instead of spaces, and wordings the CLI
        added later), and each miss was silent: the agent simply sat on a
        spent limit. The transcript is written by the CLI itself in a stable
        JSON shape, so reading it once a minute turns the next such change
        into a late resume instead of a lost night. Cheap: `limit_cut_off` is
        cached by (mtime, size), so an unchanged conversation costs one stat.

        Scoped to cut-offs from THIS run (see LIMIT_SWEEP_SLACK_S), to idle
        agents (a busy one is plainly not parked), and to cut-offs the ledger
        has not already closed, so a conversation this app gave up on or
        dismissed is never re-armed.
        """
        if self._closing or not self._ready:
            return 0
        closed = None
        adopted = 0
        for agent in self.manager.all_agents():
            spec = agent.spec
            if (spec.provider != "claude" or not agent.is_pty
                    or not agent.is_running() or agent.is_busy()
                    or agent.is_limit_blocked() or not spec.session_id):
                continue
            info = lookup(spec.cwd, spec.session_id)
            if not info or not info["cut_off"] or not info["at"]:
                continue
            if info["at"] < self._launched_at - LIMIT_SWEEP_SLACK_S:
                continue        # startup recovery's call, already made
            if info["at"] <= self._account_switched_at.get(spec.uid, 0.0):
                continue        # the old login's, which a switch left
            key = tuple(limit_ledger.key_of(spec.cwd, spec.session_id,
                                            info["resets_at"] or 0.0,
                                            info["at"]))
            if closed is None:
                closed = limit_ledger.closed_keys(
                    limit_ledger.read_all(self._ledger_dir()))
            if key in closed:
                continue
            if key not in self._ledger_seen:
                self._ledger_cut_off(agent, info["at"], info["resets_at"],
                                     info["window"], info["banner"],
                                     source="sweep")
            self._limit_audit(
                f"LATE-LATCH agent={spec.name} (the screen never latched it; "
                f"found in the transcript) banner={info['banner'][:60]!r}")
            agent.mark_limit_blocked(info["resets_at"] or None,
                                     from_startup=False,
                                     cut_off_at=info["at"],
                                     window=info["window"],
                                     banner=info["banner"],
                                     exact=info.get("exact", False))
            adopted += 1
        return adopted

    def _clear_carried_on_latches(self, lookup=transcripts.limit_cut_off) -> int:
        """Drop any Claude latch the conversation on disk has already moved
        past. Returns how many it cleared.

        Before this, a stale latch was only noticed at its own reset time, by
        the pre-nudge transcript check. That is fine for a genuine cut-off and
        bad for a false one: an echo latch is dated a DAY out (its clock has
        just passed), so the hourglass sat on a working agent and muted its "?"
        chime for 24 h. It happened on 2026-08-04, 08-07 and 09-25, each time
        by a different route past the screen's echo guard.

        The evidence is strictly positive: a record that closed the cut-off
        (ordinary output, or the CLI's own reset notice) written AFTER the
        latch. "Not cut off" alone is not enough, because a banner Claude has
        drawn but not flushed yet reads that way too (see
        `transcripts.limit_cut_off`). An agent with a nudge in flight or
        already sent is left to its verify, which owns that outcome.

        The one exception is time. Claude writes a cut-off's record within a
        second or two of drawing its banner, so an idle agent whose latch is
        LIMIT_UNCORROBORATED_S old and whose conversation still does not end
        on a cut-off was latched on a repaint of history, and nothing after
        it will ever be written to prove that. This is what left Agent 15's
        hourglass up on 2026-10-11: resumed at 21:50, done at 21:50:22,
        re-latched at 22:02 by the "while you were away" recap's redraw, then
        silent. Without it the latch sat until its reset-time check, a day
        out, which reads the same transcript and dismisses it anyway.
        """
        cleared = 0
        now = time.time()
        for agent in self.manager.all_agents():
            spec = agent.spec
            if (spec.provider != "claude" or not agent.is_limit_blocked()
                    or agent.limit_attempts() or not spec.session_id
                    or agent.id in self._resume_pending):
                continue
            info = lookup(spec.cwd, spec.session_id)
            if not info or info["cut_off"]:
                continue
            # counted from the later of the latch and the agent's last work:
            # a wrap-up turn that ran past the window writes its cut-off only
            # once it ends. The old limit menu on screen is the agent parked
            # right now, whatever the conversation recorded.
            uncorroborated = (not agent.is_busy()
                              and now - max(agent.limit_latched_at(),
                                            agent.last_work_at())
                              >= LIMIT_UNCORROBORATED_S
                              and not agent.limit_menu_visible())
            if info.get("carried_on_at", 0.0) <= agent.limit_latched_at():
                if not uncorroborated:
                    continue
                self._limit_audit(f"UNCORROBORATED agent={spec.name} (idle, "
                                  f"and the conversation still does not "
                                  f"end on a cut-off)")
                self._ledger_outcome(
                    agent, limit_ledger.DISMISSED,
                    detail="the conversation never recorded this cut-off")
            elif info.get("self_resumed"):
                self._limit_audit(f"SELF-RESUMED agent={spec.name} (the CLI "
                                  f"continued on its own after the latch)")
                self._ledger_outcome(agent, limit_ledger.RESUMED,
                                     detail="the CLI continued on its own")
            else:
                self._limit_audit(f"CARRIED-ON agent={spec.name} (the "
                                  f"conversation has new work after the "
                                  f"latch)")
                self._ledger_outcome(
                    agent, limit_ledger.DISMISSED,
                    detail="the conversation carried on after the latch")
            agent.clear_limit_block()
            cleared += 1
        return cleared

    def _sweep_codex_cut_offs(self) -> int:
        """Both passes above for Codex: latch an idle agent whose
        conversation ends on a cut-off, and drop a latch once a turn began
        after it. Returns how many it latched.

        For Codex this is the main detector, not the backstop: the screen
        scrape cannot read Codex 0.180 (`transcripts.codex_limit_cut_off`).
        It keeps the limits of the Claude sweep: this run's cut-offs only,
        never one an account switch left behind.

        A cut-off the ledger closed is judged by time, not by its key alone.
        The key is the window's reset, and a user who types on before that
        reset clears the latch and can be stopped again in the same window."""
        if self._closing or not self._ready:
            return 0
        closed = None
        adopted = 0
        for agent in self.manager.all_agents():
            spec = agent.spec
            if (spec.provider != "openai" or not agent.is_pty
                    or not agent.is_running() or not spec.session_id
                    or agent.id in self._resume_pending):
                continue
            info = transcripts.codex_limit_cut_off(spec.session_id)
            if not info:
                continue
            if agent.is_limit_blocked():
                # A nudge is its verify's to judge, but only until that ran:
                # one the limit refused leaves the latch up for hours, and
                # the user can carry the agent on by hand meanwhile.
                if (not info["cut_off"]
                        and agent.id not in self._limit_verifying
                        and info["carried_on_at"] > agent.limit_cut_off_at()):
                    self._limit_audit(f"CARRIED-ON agent={spec.name} (a new "
                                      f"turn began after the cut-off)")
                    self._ledger_outcome(
                        agent, limit_ledger.DISMISSED,
                        detail="the conversation carried on after the latch")
                    agent.clear_limit_block()
                continue
            if (agent.is_busy() or not info["cut_off"] or not info["at"]
                    or info["at"] < self._launched_at - LIMIT_SWEEP_SLACK_S
                    or info["at"] <= self._account_switched_at.get(
                        spec.uid, 0.0)):
                continue
            if closed is None:
                closed = limit_ledger.closed_at(
                    limit_ledger.read_all(self._ledger_dir()))
            key = tuple(limit_ledger.key_of(spec.cwd, spec.session_id,
                                            info["resets_at"], info["at"]))
            if closed.get(key, 0.0) >= info["at"]:
                continue
            # (a key closed before this cut-off was filed for an earlier one)
            if key not in self._ledger_seen or key in closed:
                self._ledger_cut_off(agent, info["at"], info["resets_at"],
                                     info["window"], info["banner"],
                                     source="sweep")
            agent.mark_limit_blocked(info["resets_at"] or None,
                                     from_startup=False,
                                     cut_off_at=info["at"],
                                     window=info["window"],
                                     banner=info["banner"],
                                     exact=info["exact"])
            adopted += 1
        return adopted

    def _resume_blocked_agents(self, due=None) -> None:
        """The plan limit reset — put the agents it cut off back to work.

        Two triggers land here. `planLimitCleared` (no `due` filter) means the
        ACCOUNT is provably clear, so every latched agent goes; the usage
        poller's reset poll makes that land within seconds of the window
        reopening. `_check_limit_resets` passes a `due` predicate so only agents
        whose own stated reset has passed are touched. Promptness is the point
        either way: the first message after a window expires is what STARTS the
        next 5-hour window, so resuming at 4am also means the clock has rolled
        over by morning.

        Only agents LATCHED as cut off are touched (`is_limit_blocked`) — the
        account-wide reading cannot say who was mid-turn. An agent that is busy
        again, or was never cut off, is left alone. So is one whose own Claude
        Code will continue it, under both triggers (`_leave_to_claude`).

        Each latch is gated by the toggle that OWNS it: one recovered from disk
        at startup answers to `startup_recovery`, one seen live answers to
        `auto_continue`. That keeps the two switches genuinely independent —
        turning one off can never strand a latch the other created.

        CROSS-PROVIDER RULE: the account reading behind the no-`due` trigger is
        CLAUDE's, and it says nothing whatsoever about a Gemini quota. So the
        "the account is provably clear, resume everyone" shortcut is Claude-only
        by construction, and a Gemini latch resumes solely on the countdown its
        own message stated (the `due` path). Since agy prints a duration rather
        than a wall clock, that clock is never the ambiguous kind, so nothing is
        lost by leaving it as the only trigger.
        """
        if self._closing or not self._ready:
            return
        now = time.time()
        read_on = self._usage_login("claude")
        blocked = [a for a in self.manager.all_agents()
                   if a.spec.provider in LIMIT_PROVIDERS and a.is_pty
                   # the account-wide reading is the Claude pill's login's:
                   # an agent on another account resumes on its own clock
                   and (due is not None or (
                       a.spec.provider == "claude"
                       and (a.spec.account or "") == read_on))
                   and a.is_running() and not a.is_busy()
                   and a.is_limit_blocked()
                   and (self._startup_recovery if a.limit_from_startup()
                        else self._auto_continue)
                   and a.limit_retry_ready(LIMIT_RETRY_S, LIMIT_MAX_TRIES)
                   and a.id not in self._resume_pending
                   # an account move is restarting it, and types its own
                   # carry-on line
                   and a.spec.uid not in self._account_switching
                   and not self._leave_to_claude(a, now)
                   and (due is None or due(a))]
        for i, agent in enumerate(blocked):
            # claimed BEFORE the stagger, because the attempt itself is only
            # recorded when the nudge goes out — see `_resume_pending`
            self._resume_pending.add(agent.id)
            # Stagger, then Esc, then type. The Esc closes the limit's options
            # menu (upgrade / extra usage / cancel) that is sitting over the
            # prompt; `write` is right for it (it stamps _last_input_ts, so the
            # pty's echo of the keystroke doesn't fake a "working" pulse),
            # whereas the text itself goes through `nudge` -> _write_task_to_pty,
            # which deliberately does NOT stamp, so the resumed work DOES pulse.
            QTimer.singleShot(
                i * AUTO_CONTINUE_STAGGER_MS,
                lambda a=agent, t=time.time(): self._auto_continue_agent(a, t))

    def _auto_continue_agent(self, agent, claimed: float | None = None) -> None:
        """Dismiss the limit prompt, then submit the go-ahead a beat later.
        `claimed`: when the reset pass took the agent; a line the user sent
        since then carries it on by hand and this one is dropped."""
        if self._closing or not agent.is_running():
            self._resume_pending.discard(agent.id)
            return
        if (agent.spec.uid in self._account_switching
                or (claimed is not None and agent.launched_at() > claimed)):
            # restarted since the claim (an account move, say, which types
            # its own carry-on line): the cut-off it was claimed for is gone
            self._resume_pending.discard(agent.id)
            return
        # An agent recovered at startup may still be booting its TUI. Don't
        # poke a launching terminal with stray Esc keys every minute — just
        # wait. `nudge` would refuse anyway, and a refusal costs no attempt, so
        # the watchdog picks it up as soon as the prompt is live.
        if not agent.prompt_ready():
            self._resume_pending.discard(agent.id)
            waits = self._limit_wait_ticks.get(agent.id, 0) + 1
            self._limit_wait_ticks[agent.id] = waits
            self._limit_audit(f"WAIT agent={agent.spec.name} (TUI not ready)")
            # Waiting is right for a booting TUI; waiting FOREVER is how this
            # silently does nothing. A card in a workspace the user has not
            # opened never receives a resizeEvent, so its child is never asked
            # to redraw, so a prompt footer missed on the way past is never
            # seen again and this branch is taken every minute for as long as
            # the app runs (observed live 2026-08-07: nine ticks, ending only
            # when the user clicked that workspace). After a few minutes'
            # patience, ask for the frame instead of hoping for it. Once only,
            # and never during a normal launch — this path is reached only by
            # an agent already latched on a cut-off whose reset has passed.
            if waits == LIMIT_REPAINT_AFTER_WAITS and agent.request_repaint():
                self._limit_audit(f"REPAINT agent={agent.spec.name} "
                                  f"(asked the TUI to redraw after {waits} "
                                  f"quiet ticks)")
            return
        self._limit_wait_ticks.pop(agent.id, None)
        # TWO AGREEING SOURCES before anything is typed. The screen said this
        # agent was cut off; the conversation on disk has to still end there.
        # A banner stays in view (and is redrawn) long after the agent moved
        # on, so the screen alone can be describing history — and a stray
        # "Continue" into an agent that is working fine is both an
        # interruption and real quota spent. TRI-STATE on purpose: only a
        # transcript that demonstrably CARRIED ON, OR shows the interrupted
        # turn was Claude's own background-task-notification rather than real
        # work (see `transcripts._is_synthetic_user_turn` — normally caught
        # already, promptly, by `_dismiss_if_phantom`; this is the backstop
        # for a transcript that hadn't flushed yet at latch time), refutes the
        # latch; one that cannot be read (a drifted pin, a conversation Claude
        # hasn't flushed) is no evidence either way and must not strand a
        # genuine cut-off.
        #
        # CLAUDE ONLY, and unavoidably so: agy keeps no conversation on disk
        # (only its binary and an `argv.json`), so there is no second source to
        # agree with and the screen latch stands alone. Its identity guard is
        # doing more work here than Claude's as a result — which is why the
        # Gemini reading keys on a per-message Error ID rather than a clock.
        if agent.spec.provider == "claude":
            info = transcripts.limit_cut_off(agent.spec.cwd,
                                             agent.spec.session_id)
            if info is not None and not info["cut_off"]:
                if info.get("self_resumed"):
                    # Claude Code's own auto-continue got there first ("Usage
                    # limit reset \xb7 continuing automatically"), which is the
                    # outcome this feature wants, just not by our hand.
                    self._limit_audit(f"SELF-RESUMED agent={agent.spec.name} "
                                      f"(the CLI continued on its own)")
                    self._ledger_outcome(agent, limit_ledger.RESUMED,
                                         detail="the CLI continued on its own")
                else:
                    self._limit_audit(f"PHANTOM agent={agent.spec.name} (the "
                                      f"conversation carried on, or the "
                                      f"interrupted turn wasn't real work)")
                    self._ledger_outcome(
                        agent, limit_ledger.DISMISSED,
                        detail="transcript shows no real work lost")
                agent.clear_limit_block()
                self._resume_pending.discard(agent.id)
                return
            # The Esc closes the OLD limit options menu ("Stop and wait for
            # limit to reset") when one is actually sitting over the prompt,
            # and ONLY then. Current CLIs draw no menu, and there an Esc does
            # harm: "continuing automatically at ... \xb7 esc or type to
            # cancel" means it CANCELS Claude's own auto-continue, and on a
            # plain prompt it clears whatever the user had half-typed. agy
            # never has a menu. The beat before the text goes out is kept
            # regardless: it costs nothing and staggers the send.
            if agent.limit_menu_visible():
                self._app_esc_at[agent.id] = time.time()
                agent.write("\x1b")

        def entered(ok: bool) -> None:
            # its Enter failed on a live child: the text is left in the box
            # and nudge refuses until a line is submitted, so every retry
            # would skip in silence. Say so on the card.
            if not ok and agent.typed_text_left():
                self._limit_audit(f"NUDGE-LEFT agent={agent.spec.name} "
                                  f"(Enter not written, text left in box)")
                agent.notice(f"[auto-continue NOT submitted: its Enter could "
                             f"not go in, so its text is left in the input "
                             f"box. {LEFT_TEXT_HELP}]")

        queued = time.time() if claimed is None else claimed

        def send():
            if self._closing or not agent.is_running():
                self._resume_pending.discard(agent.id)
                return
            if agent.last_submit_at() > queued:
                # the user carried on by hand meanwhile
                self._resume_pending.discard(agent.id)
                return
            card = self._card_for_agent(agent.id)
            if card is not None and card.has_draft():
                # the user is typing in it: ours would join theirs and send
                # both. Not an attempt; the next tick looks again.
                self._resume_pending.discard(agent.id)
                self._limit_audit(f"NUDGE-SKIP agent={agent.spec.name} "
                                  f"(the user is typing)")
                return
            if not agent.nudge(AUTO_CONTINUE_TEXT, entered):
                # not an attempt: note_limit_attempt only counts a nudge
                # that went in
                self._resume_pending.discard(agent.id)
                why = ("another message still going in"
                       if agent.submit_in_flight()
                       else "earlier text left in the input box"
                       if agent.typed_text_left() else "prompt not ready")
                self._limit_audit(f"NUDGE-SKIP agent={agent.spec.name} "
                                  f"({why})")
                return
            agent.note_limit_attempt()
            self._limit_verifying.add(agent.id)
            # released only now: from here the attempt counter is what keeps a
            # second trigger away (`limit_retry_ready`), so the claim and the
            # count are never both absent
            self._resume_pending.discard(agent.id)
            self._limit_audit(f"NUDGE agent={agent.spec.name} "
                              f"try={agent.limit_attempts()}")
            # Verify rather than assume. A nudge can land while the window is
            # still shut (clock skew, or a reset not exactly on the stated
            # minute); clearing the latch here — as this first did — burned the
            # single attempt and left the agent parked for good. The banner is
            # gone once it is genuinely going again.
            def verify():
                self._limit_verifying.discard(agent.id)
                if self._closing:
                    return
                # capture the cut-off's identity before recheck_limit can clear
                # it — the ledger entry has to close the SAME record the cut-off
                # opened, whichever way this goes
                key = self._ledger_key(agent)
                cut_at, window = agent.limit_cut_off_at(), agent.limit_window()
                banner, resets = agent.limit_banner_text(), agent.limit_resets_at()
                from_startup = agent.limit_from_startup()
                tries = agent.limit_attempts()
                # Two independent proofs, because the menu alone is NOT one:
                # Esc removes it whether or not the agent went anywhere, so
                # "menu gone" once reported RESUMED for an agent that never
                # produced another line. The conversation on disk is the real
                # evidence — if it STILL ends on the banner, nothing happened.
                on_disk = None
                if agent.spec.provider == "openai":
                    on_disk = transcripts.codex_limit_cut_off(
                        agent.spec.session_id)
                menu_gone = not agent.recheck_limit(on_disk)
                # Same asymmetry as the pre-nudge check: there is no Gemini
                # conversation on disk to consult, so `recheck_limit` is the
                # only evidence there — and it is stronger there than here,
                # because agy answers a still-spent quota with a NEW message
                # rather than leaving the old menu standing.
                stuck = False
                if agent.spec.provider == "claude":
                    stuck, _, _ = transcripts.ended_on_limit(
                        agent.spec.cwd, agent.spec.session_id)
                if menu_gone and not stuck:
                    self._limit_audit(f"RESUMED agent={agent.spec.name}")
                    limit_ledger.record_outcome(
                        self._ledger_dir(), key, limit_ledger.RESUMED,
                        tries=tries)
                    self._log_limit_outcome(agent, limit_ledger.RESUMED,
                                            tries)
                    return
                # keep the latch so the watchdog tries again, carrying the
                # cut-off's identity so the retry stays the SAME episode
                agent.mark_limit_blocked(resets, from_startup=from_startup,
                                         cut_off_at=cut_at, window=window,
                                         banner=banner)
                self._limit_audit(
                    f"STILL-BLOCKED agent={agent.spec.name} "
                    f"try={tries} "
                    f"(menu_gone={menu_gone} transcript_stuck={stuck})")
                if tries >= LIMIT_MAX_TRIES:
                    # out of retries: close the record so a later run doesn't
                    # inherit a cut-off this one already gave up on
                    self._limit_audit(f"GAVE-UP agent={agent.spec.name} "
                                      f"after {tries} tries")
                    limit_ledger.record_outcome(
                        self._ledger_dir(), key, limit_ledger.FAILED,
                        tries=tries)
                    self._log_limit_outcome(agent, limit_ledger.FAILED, tries)
            QTimer.singleShot(AUTO_CONTINUE_VERIFY_MS, verify)
            # audit trail: on the card, and on the workspace board. The board
            # write goes through the same serialized append the log_activity
            # tool uses, so it can't interleave with an agent's own note.
            agent.notice("[plan limit reset; auto-continued]")
            ws = self.manager.workspace_of(agent.id)
            if ws is not None and ws.board is not None:
                ws.board.append_activity(
                    "AI Hive",
                    f"auto-continued {agent.spec.name} after the plan limit "
                    f"reset")

        QTimer.singleShot(AUTO_CONTINUE_ESC_MS, send)

    # ---------------------------------------------- deferred ("send later") ---

    def _schedule_audit(self, message: str) -> None:
        """Forensic line in session.log for the deferred-message path. Same
        reasoning as `_limit_audit`: this fires while nobody is watching, so a
        message that did not go out has to leave a trace saying why."""
        try:
            self.store.audit(f"SCHEDULE {message}")
        except Exception:
            pass    # forensics must never break the feature they observe

    def _card_for_agent(self, agent_id: str):
        for page in self._pages.values():
            card = page.card_for(agent_id)
            if card is not None:
                return card
        return None

    def _on_schedule_message(self, agent_id: str, prefill: str = "") -> None:
        """Open the countdown composer for an agent.

        `prefill` is what the terminal had typed when Ctrl+Shift+Enter was
        pressed. It is only INFERRED from the painted input box, so the dialog
        shows it for confirmation rather than scheduling it blind - and the
        child's input box is cleared only once something is actually queued, so
        a cancelled dialog leaves the user's typing exactly where it was.
        """
        agent = self.manager.resolve_agent(agent_id)
        if agent is None:
            return
        dialog = ScheduleMessageDialog(agent, parent=self, prefill=prefill,
                                       events=self.event_waits)
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        wait = dialog.result_wait() if accepted else None
        if wait is not None:
            self._hold_for_lanes(agent, dialog, wait, prefill)
            return
        result = dialog.result_message() if accepted else None
        if result is None:
            self._sync_schedule_timer()   # cancels made in the manage list
            return
        text, due_ts = result
        if dialog.editing_id:
            # the tick could have delivered or dropped it while the dialog was
            # open, so this can legitimately no-op rather than error
            if agent.reschedule(dialog.editing_id, text, due_ts):
                self._schedule_audit(
                    f"RESCHEDULED agent={agent.spec.name} "
                    f"at={scheduled_send.format_clock(due_ts)} "
                    f"in={scheduled_send.format_countdown(due_ts - time.time())}")
            self._sync_schedule_timer()
            return
        msg = agent.schedule_message(text, due_ts)
        if msg is None:
            QMessageBox.information(
                self, "Not scheduled",
                f"“{agent.spec.name}” is already holding the maximum number of "
                f"scheduled messages. Cancel one first.")
            return
        if dialog.editing_wait and not agent.drop_event_wait(
                dialog.editing_wait):
            # it went out while the dialog was open: not a second time
            agent.cancel_scheduled(msg.id)
            self._sync_schedule_timer()
            return
        if not dialog.editing_wait:
            self._clear_scheduled_draft(agent, prefill)
        self._schedule_audit(
            f"QUEUED agent={agent.spec.name} "
            f"at={scheduled_send.format_clock(due_ts)} "
            f"in={scheduled_send.format_countdown(due_ts - time.time())}")
        self._sync_schedule_timer()

    def _hold_for_lanes(self, agent, dialog, wait, prefill: str) -> None:
        """The dialog's When…: hold the message until its lanes are ready
        (EventWaits), or put the edited one in its old place."""
        if dialog.editing_wait:
            # as with a timed message, it may have gone out meanwhile
            held = agent.replace_event_wait(dialog.editing_wait, wait)
        else:
            held = agent.add_event_wait(wait)
            if not held:
                QMessageBox.information(
                    self, "Not scheduled",
                    f"“{agent.spec.name}” is already holding the maximum "
                    f"number of messages that wait for lanes. Cancel one "
                    f"first.")
            elif dialog.editing_id and not agent.cancel_scheduled(
                    dialog.editing_id):
                agent.drop_event_wait(wait.id)      # the timed one went out
                held = False
            elif not dialog.editing_id:
                self._clear_scheduled_draft(agent, prefill)
        if held:
            self._schedule_audit(
                f"EVENT ARMED agent={agent.spec.name} on={wait.trigger} "
                f"mode={wait.mode} update={int(wait.update)} sources="
                + ",".join(f"{s.branch}@{s.start[:7]}"
                           for s in wait.sources))
        self._sync_schedule_timer()

    def _clear_scheduled_draft(self, agent, prefill: str) -> None:
        if prefill.strip():
            # The text now lives in AI Hive, so leaving a copy in the child's
            # input box would submit it twice the moment the user hits Enter.
            # Double-Escape is Claude Code's clear-prompt gesture (TerminalView
            # falls back to it for a box it can't Backspace over), and
            # `write` is right for it: it stamps _last_input_ts, so the pty's
            # echo of the Escapes is not mistaken for the agent working.
            # Under Claude's own limit timer they also cancel it, which is a
            # side effect, not the user saying no (see `_leave_to_claude`).
            self._app_esc_at[agent.id] = time.time()
            agent.write("\x1b\x1b")
            self._draft_cleared[agent.id] = (agent.last_key_at(), prefill)

    def _schedule_pending(self) -> bool:
        return any(a.pending_scheduled() or a.event_waits()
                   for a in self.manager.all_agents())

    def _on_stats_for_timers(self, *_) -> None:
        self._sync_schedule_timer()
        self._schedule_taskbar_badge()
        # never over a held "Restarting..." or a newer update a background
        # check painted: the click must keep meaning what the button says
        if (getattr(self, "_app_restart_waiting", False)
                and self._app_restart_on_button()):
            self._show_app_restart_state()

    def _sync_schedule_timer(self) -> None:
        """Run the countdown tick only while something is actually queued.

        CRITICAL: only touch the timer when the desired state DIFFERS from the
        current one. `QTimer.start()` RESTARTS a running timer, and this is
        called from `workspaceStatsChanged`, which fires every couple of seconds
        per busy agent - so an unconditional start would reset the countdown
        forever and the tick would never fire at all. Exactly the trap
        `_retune_usage_poll` documents.
        """
        want = self._schedule_pending() and not self._closing
        if want and not self._schedule_timer.isActive():
            self._schedule_timer.start()
        elif not want and self._schedule_timer.isActive():
            self._schedule_timer.stop()

    @perf_section("schedules")
    def _tick_schedules(self) -> None:
        """Repaint every countdown, and deliver anything that has come due.

        The repaint half touches ONLY the card's label - no model state, no
        `dirty`. A per-second tick wired to the session file would rewrite it
        3600 times an hour, the same rule `activity_changed` and the plan-usage
        reading follow.
        """
        if self._closing or not self._ready:
            return
        now = time.time()
        self._schedule_woke = False
        for agent in self.manager.all_agents():
            if not agent.scheduled_messages():
                continue
            card = self._card_for_agent(agent.id)
            if card is not None:
                card.refresh_schedule()
            for msg in agent.due_scheduled(now):
                self._deliver_scheduled(agent, msg, now)
        # after the timed ones, which have a moment to keep
        self.event_waits.tick()
        self._sync_schedule_timer()

    def _deliver_scheduled(self, agent, msg, now: float) -> None:
        """Type one due message into its agent, or decide it can't be.

        Expiry comes FIRST. A message more than `SCHEDULE_GIVE_UP_S` past
        its time goes MISSED without waking or typing anything, even when
        the agent is ready: a laptop that slept from 02:55 to 09:00 must not
        fire the 03:00 message six hours late into a conversation that has
        moved on (the rule `TerminalAgent.restore_scheduled` applies on
        load). MISSED, not dropped: the user chose a moment and it did not
        happen, which they need to be able to see.

        Delivery is `nudge`: the user pressed a deferred Enter, they did not
        assign a task, so `current_task` must be left exactly as it is.
        `nudge` also does not stamp `_last_input_ts`, so the work it kicks
        off still pulses the sidebar rather than reading as the user's own
        typing. The message counts as sent only once its Enter is written
        (`_scheduled_done`); until then it is in flight and no tick types it
        again.

        A hold is not a failure (`_schedule_hold`). The usual reasons are
        temporary, so the message stays queued and is retried on the next
        tick until it expires.

        An agent asleep to free memory is woken for its message, one per
        tick, and the retries deliver it once its prompt is up. A sleep
        never stops an agent that holds a message (`sleep_due`), but a
        launch can keep one asleep and the sidebar's clock schedules onto a
        sleeping card.
        """
        late = now - msg.due_ts
        if late >= SCHEDULE_GIVE_UP_S:
            # tried and held every tick until now: the hold says why. Never
            # tried: the tick itself did not run (sleep, a stalled loop)
            why = ((self._message_hold(agent, msg)
                    or f"it could not go in within "
                       f"{SCHEDULE_GIVE_UP_S // 60} minutes of its time")
                   if msg.attempts
                   else f"it came due {int(late // 60)} minutes ago, while "
                        f"the computer was asleep or AI Hive was busy")
            self._miss_scheduled(agent, msg, why)
            return
        mid = msg.id
        hold = self._message_hold(agent, msg)
        if msg.saved and msg.held != hold:
            msg.held = hold             # the card says why it waits
            card = self._card_for_agent(agent.id)
            if card is not None:
                card.refresh_schedule()
        if not hold and agent.nudge(
                msg.text, lambda ok: self._scheduled_done(agent, mid, ok),
                deadline=msg.due_ts + SCHEDULE_GIVE_UP_S):
            agent.set_scheduled_in_flight(mid, True)
            return
        if (agent.is_asleep() and not self._schedule_woke
                and self._wake_agent(agent)):
            self._schedule_woke = True
            self._schedule_audit(f"WAKE agent={agent.spec.name} "
                                 f"late={int(late)}s")
        agent.note_scheduled_attempt(msg.id)

    def _message_hold(self, agent, msg) -> str:
        """`_schedule_hold`, and for a saved prompt its own stricter one."""
        return self._schedule_hold(agent) or (
            self.saved_prompts.hold(agent) if msg.saved else "")

    def _schedule_hold(self, agent) -> str:
        """Why a due message can't be typed into `agent` right now, or "".

        For Claude the input box must be on screen and empty. Typed into a
        user's half-written draft, the message would join it and submit
        both. A screen with no recognizable box is not "empty", it is
        unknown (TerminalCard.prompt_box_free). Every agent has a card,
        hidden workspaces included (each workspace's page is built at load
        and kept), so no card means something unusual: also wait."""
        if not agent.is_running():
            return "the agent is stopped"
        if agent.is_limit_blocked():
            return "the plan limit has it parked"
        if not agent.prompt_ready():
            return "its prompt never became ready"
        if agent.submit_in_flight():
            return "another message was still going in"
        if agent.typed_text_left():
            return "an earlier message's text is still in its input box"
        if agent.spec.provider == "claude":
            card = self._card_for_agent(agent.id)
            if card is None or not card.prompt_box_free():
                return ("a draft was left in its input box"
                        if card is not None and card.input_box_has_text()
                        else "its input box could not be read")
        return ""

    def _scheduled_done(self, agent, mid: str, ok: bool) -> None:
        """A scheduled message's Enter was written (`ok`) or dropped. Only a
        written Enter makes it sent. One a restart dropped is kept: PENDING
        again while inside the give-up window, MISSED after it. One dropped
        on the same child (its deadline passed, or the write failed) left
        its text in the box, so it goes MISSED at once: the user may send
        that text by hand, and a retry would send it twice."""
        msg = agent.find_scheduled(mid)
        if msg is None:
            return      # cancelled while it went in
        agent.set_scheduled_in_flight(mid, False)
        late = time.time() - msg.due_ts
        if ok:
            agent.mark_scheduled_sent(mid)
            agent.notice("[saved prompt sent]" if msg.saved
                         else "[scheduled message sent]")
            if self.event_hub is not None:
                self.event_hub.scheduled(agent, True, msg.text,
                                         saved=bool(msg.saved))
            self._schedule_audit(f"SENT agent={agent.spec.name} "
                                 f"late={int(late)}s")
            return
        agent.note_scheduled_attempt(mid)
        if agent.typed_text_left():
            self._miss_scheduled(
                agent, msg,
                f"its Enter could not go in (the computer slept, or the write "
                f"failed), so its text is left in the input box. "
                f"{LEFT_TEXT_HELP}")
            # kept on the list as MISSED (interrupted stays visible): if the
            # child goes before the user acts, that entry is the only copy
            return
        if late < SCHEDULE_GIVE_UP_S:
            self._schedule_audit(f"DROPPED agent={agent.spec.name} "
                                 f"(Enter not written, retrying)")
            return
        self._miss_scheduled(agent, msg,
                             "it was interrupted before it was submitted")

    def _miss_scheduled(self, agent, msg, why: str) -> None:
        if agent.mark_scheduled_missed(msg.id):
            what = "saved prompt" if msg.saved else "scheduled message"
            agent.notice(f"[{what} NOT sent: {why}]")
            if self.event_hub is not None:
                self.event_hub.scheduled(agent, False, msg.text, why,
                                         saved=bool(msg.saved))
            self._schedule_audit(f"MISSED agent={agent.spec.name} "
                                 f"tries={msg.attempts} ({why})")

    def _on_sound_toggled(self, enabled: bool) -> None:
        """User flipped the top-bar chime toggle. Persist the preference (via
        the debounced save) so it survives a restart."""
        self._sound_enabled = bool(enabled)
        self._schedule_save()

    # ------------------------------------------------ custom chime sounds ---
    # The user's own WAV/MP3 per chime. The picked file is COPIED into
    # sounds_dir() under a fresh name, so moving or deleting the original
    # breaks nothing, and a replacement never has to overwrite a file the MCI
    # player may still hold open. chime.play falls back to the built-in sound
    # whenever the copy is missing or unplayable.

    def sounds_dir(self) -> str:
        """Where custom chime files live: beside session.json."""
        return os.path.join(str(self.store.path.parent), "sounds")

    def _play_chime(self, kind: str) -> None:
        chime.play(kind, self._custom_sounds.get(kind))

    def _on_chime_sound_choose(self, kind: str) -> None:
        # deferred: the request arrives from inside the note button's
        # QMenu.exec, and a modal dialog nested in there fights the menu and
        # the Options popup for the mouse grab
        QTimer.singleShot(0, lambda: self._choose_chime_sound(kind))

    def _choose_chime_sound(self, kind: str) -> None:
        self.top_bar.options_panel.hide()
        path, _ = QFileDialog.getOpenFileName(
            self, "Choose a chime sound", "",
            "Sounds (*.wav *.mp3);;All files (*)")
        if path:
            self.set_custom_chime(kind, path)

    def set_custom_chime(self, kind: str, source: str) -> str | None:
        """Validate `source`, copy it in, make it this chime's sound and play
        it once. Returns None on success, else the reason (also shown to the
        user in a message box)."""
        reason = chime.validate(source)
        target = ""
        if reason is None:
            ext = os.path.splitext(source)[1].lower()
            # a name no file has yet: a replacement in the same millisecond
            # copied over the current copy, then _drop_custom_chime_file
            # deleted it, leaving the chime pointing at nothing
            stamp = int(time.time() * 1000)
            target = os.path.join(self.sounds_dir(), f"{kind}-{stamp}{ext}")
            while os.path.exists(target):
                stamp += 1
                target = os.path.join(self.sounds_dir(),
                                      f"{kind}-{stamp}{ext}")
            try:
                os.makedirs(self.sounds_dir(), exist_ok=True)
                shutil.copyfile(source, target)
            except OSError as e:
                reason = f"The file could not be copied: {e.strerror or e}"
        if reason is not None:
            QMessageBox.warning(self, "Chime sound not changed", reason)
            return reason
        self._drop_custom_chime_file(kind)
        self._custom_sounds[kind] = target
        self.top_bar.set_custom_sound(kind, os.path.basename(source))
        self._schedule_save()
        self._play_chime(kind)
        return None

    def _on_chime_sound_reset(self, kind: str) -> None:
        self._drop_custom_chime_file(kind)
        self._custom_sounds.pop(kind, None)
        self.top_bar.set_custom_sound(kind, "")
        self._schedule_save()

    def _drop_custom_chime_file(self, kind: str) -> None:
        """Delete this chime's current custom copy, if it has one. chime.stop
        first, because the MCI player keeps an MP3 open (locked) after it."""
        old = self._custom_sounds.get(kind)
        if not old:
            return
        chime.stop()
        try:
            os.remove(old)
        except OSError:
            pass   # already gone, or still locked: harmless leftover

    def _on_reply_sound_toggled(self, enabled: bool) -> None:
        """User flipped the reply-finished chime toggle. Persisted like the
        question chime's."""
        self._reply_sound_enabled = bool(enabled)
        self._schedule_save()

    # ------------------------------------------- taskbar working-count badge ---
    # The one signal AI Hive has that reaches the user in ANOTHER application.
    # Everything else that says "an agent is working" lives inside the window
    # (the sidebar's pulsing badge, the WorkspaceSpinner), which is no use at
    # all while the user is waiting in some other app for the hive to finish.
    #
    # Windows allows exactly ONE overlay icon and fixes it to the corner of the
    # taskbar button, so both facts have to share one ~16px square: the DIGIT is
    # how many agents are working, the COLOUR is whether any of them is stuck on
    # a question. An idle hive gets no overlay at all, which is what makes "is
    # anything still running?" answerable from across the room.

    def _taskbar_state(self) -> tuple[int, bool, int]:
        """(agents working, does any agent need the user, agents idle but
        waiting on a background shell to finish).

        Deliberately the SAME predicates the sidebar reads (`is_busy` /
        `is_waiting` / `is_bg_shell_busy`) rather than a parallel notion of
        activity, so the taskbar and the sidebar can never disagree about
        what the hive is doing.
        """
        agents = self.manager.all_agents()
        return (sum(1 for a in agents if a.is_busy()),
                any(a.is_waiting() for a in agents),
                sum(1 for a in agents if a.is_bg_shell_busy()))

    def _schedule_taskbar_badge(self) -> None:
        """Coalesce a burst of stat recomputes into one push.

        (An Explorer restart destroys the taskbar button and with it the
        overlay. No re-arm is wired for that on purpose: a working hive changes
        busy state within seconds, so the very next push repaints it, and an
        idle hive is meant to have no overlay anyway. The message hook that
        would cover the remaining case runs on EVERY window message, which is
        not a Python callback this app wants in its terminals' path.)
        """
        if self._closing:
            return
        self._taskbar_timer.start()   # single-shot: restarting is the debounce

    def _taskbar_badge_spec(self) -> tuple[str, str | None, str | None, str]:
        """What the overlay should be right now: `(key, text, fill, note)`.

        `text is None` means NO overlay - an idle hive shows a plain icon, and
        that absence is itself the readout ("nothing is running, go and look").
        The `key` is what the push is edge-guarded on, so it must collapse every
        state that renders identically: past 9 the disc only ever says "9+".

        Kept separate from the push so the whole state table is decidable
        without a shell, a window handle or a COM apartment.

        Priority when several states hold at once: asking wins outright (it
        needs the user NOW); a genuinely busy count is next; a background
        shell only surfaces when NEITHER of those is true -- it is exactly
        the case that used to leave the taskbar silent even though a
        background command was still running.
        """
        count, asking, bg = self._taskbar_state()
        if not self._taskbar_badge:
            count, asking, bg = 0, False, 0   # switched off reads as "nothing"
        key = f"{min(count, 10)}|{int(asking)}|{min(bg, 10)}"
        if count <= 0 and not asking and bg <= 0:
            return (key, None, None, "")
        # >9 stops being a number anyone reads at a glance, and stops fitting
        # the disc; with nothing working the glyph carries the meaning instead.
        if asking:
            text = "?" if count <= 0 else ("9+" if count > 9 else str(count))
            note = (f"{count} working, one is waiting for you" if count > 0
                     else "an agent is waiting for you")
            return (key, text, ornaments.TASKBAR_ASKING, note)
        if count > 0:
            text = "9+" if count > 9 else str(count)
            return (key, text, ornaments.TASKBAR_WORKING, f"{count} working")
        text = "9+" if bg > 9 else str(bg)
        note = f"{bg} agent(s) idle, waiting on a background command to finish"
        return (key, text, ornaments.TASKBAR_BG_SHELL, note)

    @perf_section("taskbar")
    def _push_taskbar_badge(self) -> None:
        """Render the overlay and hand it to the shell, if it actually changed.

        CRITICAL, the same rule as `activity_changed` and the plan-usage
        reading: this is TRANSIENT. It runs for the life of the process every
        time an agent's output starts or stops, so it must never touch `_touch`
        or `_schedule_save` - only the on/off preference saves. And the edge
        guard is not an optimisation: `workspaceStatsChanged` fires every couple
        of seconds per busy agent, and each push builds an HICON and crosses a
        COM boundary, so pushing unconditionally would have the shell repainting
        an identical badge forever.

        `_taskbar_key` advances only on a SUCCESSFUL push, so a shell that
        refused one attempt is retried on the next state change rather than
        being remembered as up to date.
        """
        if self._closing:
            return
        if QGuiApplication.platformName() != "windows":
            return   # offscreen (the smoke suite) has no taskbar to decorate
        from .. import taskbar_overlay
        if not taskbar_overlay.available():
            return   # the shell refused the interface; it will not start later
        key, text, fill, note = self._taskbar_badge_spec()
        if key == self._taskbar_key:
            return
        hwnd = int(self.winId())
        if text is None:
            ok = taskbar_overlay.clear(hwnd)
        else:
            ok = taskbar_overlay.set_overlay(
                hwnd,
                ornaments.taskbar_badge_bgra(
                    text, fill, taskbar_overlay.overlay_size()),
                note)
        if ok:
            self._taskbar_key = key

    def _on_taskbar_badge_toggled(self, enabled: bool) -> None:
        """User flipped the top-bar taskbar-count toggle. An ordinary UI
        preference, so it persists on the debounced save like `sound_enabled`;
        the COUNT it controls never does."""
        self._taskbar_badge = bool(enabled)
        self._schedule_save()
        self._push_taskbar_badge()   # apply now, don't wait for an agent event

    def _on_usage_left_toggled(self, enabled: bool) -> None:
        """User flipped "Show usage left". The top bar has already reworded
        its pills; this only persists the choice, as an additive optional
        key under "ui" like `taskbar_badge` (no SESSION_VERSION bump)."""
        self._usage_left = bool(enabled)
        self._schedule_save()
        dlg = getattr(self, "_accounts_dialog", None)
        if dlg is not None:
            try:
                dlg.show_usage_left(self._usage_left)
            except RuntimeError:        # closed: WA_DeleteOnClose freed it
                self._accounts_dialog = None

    def _on_usage_compact_toggled(self, enabled: bool) -> None:
        """User flipped "Compact usage pills". The top bar has already
        reshaped its pills; this only persists the choice, an additive
        optional key under "ui" like `usage_left` (no SESSION_VERSION bump)."""
        self._usage_compact = bool(enabled)
        self._schedule_save()

    def _on_reply_stamps_toggled(self, enabled: bool) -> None:
        """User flipped "Reply times". Every terminal repaints at once; the
        marks themselves are kept either way, so switching back on shows the
        full history again. An additive optional key under "ui" (no
        SESSION_VERSION bump), saved on the debounced timer."""
        self._reply_stamps = bool(enabled)
        TerminalView.set_reply_stamps_enabled(self._reply_stamps)
        self._schedule_save()

    def _on_cache_marks_toggled(self, enabled: bool) -> None:
        """User flipped "Cache status". Every card shows or hides its icon
        at once. An additive optional key under "ui" (no SESSION_VERSION
        bump), saved on the debounced timer."""
        self._cache_marks = bool(enabled)
        TerminalCard.set_cache_marks_enabled(self._cache_marks)
        self._schedule_save()

    def _on_tooltips_toggled(self, enabled: bool) -> None:
        """User flipped "Tooltips". `app.tooltips` holds the flag every
        tooltip checks. An additive optional key under "ui" (no
        SESSION_VERSION bump), saved on the debounced timer."""
        self._tooltips = bool(enabled)
        tooltips.set_enabled(self._tooltips)
        self._schedule_save()

    def _on_bold_word_starts_toggled(self, enabled: bool) -> None:
        """User flipped "Bionic reading". Every terminal repaints at once.
        Nothing reflows and no pty resizes: the bold faces advance one cell
        like the regular one, so only the visible rows are segmented again.
        An additive optional key under "ui" (no SESSION_VERSION bump),
        saved on the debounced timer."""
        self._bold_word_starts = bool(enabled)
        TerminalView.set_word_starts_enabled(self._bold_word_starts)
        self._schedule_save()

    def _word_strength(self) -> int:
        """The Contrast level of the active terminal font."""
        return self._word_strengths.get(ui_theme.TERMINAL_FONT,
                                        DEFAULT_WORD_STRENGTH)

    def _apply_word_strength(self) -> None:
        """Hand the active font's Contrast level to the bar and every
        terminal. Runs when the level or the terminal font changes."""
        level = self._word_strength()
        self.top_bar.set_word_strength(level)
        TerminalView.set_word_strength(level)

    def _change_word_strength(self, delta: int) -> None:
        """Options > Contrast - / +, for the active terminal font only. An
        additive optional key under "ui" (no SESSION_VERSION bump), saved
        on the debounced timer."""
        level = max(1, min(len(WORD_STRENGTHS),
                           self._word_strength() + delta))
        if level == self._word_strength():
            return
        self._word_strengths[ui_theme.TERMINAL_FONT] = level
        self._apply_word_strength()
        self._schedule_save()

    def _on_auto_update_toggled(self, enabled: bool) -> None:
        """User flipped the startup CLI auto-update switch. An ordinary UI
        preference: additive optional key under "ui", saved on the debounced
        timer, no SESSION_VERSION bump (identical to `taskbar_badge` and the
        two recovery toggles). It takes effect on the NEXT launch, since the
        gate runs before the window exists."""
        self._auto_update = bool(enabled)
        self._schedule_save()

    def _on_app_auto_update_toggled(self, enabled: bool) -> None:
        """User flipped "Update AI Hive in the background". An additive
        optional key under "ui" (no SESSION_VERSION bump). Unlike the CLI
        switch it takes effect now: switched on, it checks at once."""
        self._app_auto_update = bool(enabled)
        self._schedule_save()
        if self._app_auto_update:
            self._app_auto_update_tick()

    def _on_keep_awake_toggled(self, enabled: bool) -> None:
        """User flipped "Keep the PC awake". An additive optional key under
        "ui" (no SESSION_VERSION bump). It takes effect at once."""
        self._keep_awake = bool(enabled)
        self._schedule_save()
        self._apply_keep_awake()

    def _apply_keep_awake(self) -> None:
        """Ask Windows for what the switch says, calling it only when that
        changes. Closing the lid ends the hold behind our back, so while the
        switch is on every display-on asks again (_on_display_changed)."""
        on = self._keep_awake and not self._closing
        if on != self._keep_awake_held:
            ok = keep_awake.hold(on)
            self.store.audit(f"KEEP-AWAKE {'on' if on else 'off'}"
                             f"{'' if ok else ' FAILED'}")
            # a failed call changes nothing, so the last state that took is
            # still held: the next display-on or switch-off tries again
            if ok:
                self._keep_awake_held = on
        if not on:
            self._display_watch.stop()
        elif not self._display_watch.start():
            self.store.audit("KEEP-AWAKE display watch FAILED")

    def _on_display_changed(self, state: int) -> None:
        """The display came on, maybe out of a sleep the user started, which
        ended the hold (keep_awake docstring): ask Windows again. Never on
        display-off, which may be the user putting the PC to sleep."""
        if not self._keep_awake or self._closing:
            return              # a late notice, after the switch went off
        if state != keep_awake.DISPLAY_ON:
            return
        if self._keep_awake_held:
            ok = keep_awake.rearm()
            self.store.audit(f"KEEP-AWAKE rearm{'' if ok else ' FAILED'}")
            if not ok:
                self._keep_awake_held = False
        self._apply_keep_awake()

    # ------------------------------------------------------- agent lanes ---
    # Lane scopes. Two
    # toggles, the Options switch "Lanes in every workspace" and each
    # workspace's own, decide ONE thing: whether "Own lane" starts ticked
    # for a new agent (lane_default). A lane is created only by the user's
    # tick in the New Agent dialog or the card's Restart in own lane (Make
    # integrator on an agent without a lane goes through it). Either one
    # turns its workspace's toggle on (_lanes_now_on). The
    # lane machinery (poller, hooks, notices, Make integrator)
    # follows the lanes themselves, never the toggles: it runs for any lane
    # that exists, and with no lane anywhere no lane git process starts. An
    # agent that has a lane keeps it until its card closes: its conversation
    # is keyed by the lane folder, so moving it back would lose it.

    def _on_agent_lanes_toggled(self, enabled: bool) -> None:
        """User flipped "Lanes in every workspace". An ordinary UI
        preference (additive key under "ui", debounced save, no
        SESSION_VERSION bump, like `auto_update`). It starts no git and
        touches no agent: it changes the dialog's default tick, the
        workspace toggles' display and where Restart in own lane is offered."""
        self._agent_lanes = bool(enabled)
        self._schedule_save()
        self._refresh_workspace_lane_toggles()

    def _on_ship_confirm_toggled(self, enabled: bool) -> None:
        """User flipped "Confirm Ship finished lanes", the way back from the
        dialog's "Don't ask again". A UI preference like the one above."""
        self._ship_skip_confirm = not enabled
        self._schedule_save()

    def _on_close_merged_confirm_toggled(self, enabled: bool) -> None:
        """User flipped "Confirm Close merged agents", the way back from that
        dialog's "Don't ask again". A UI preference like the one above."""
        self._close_merged_skip_confirm = not enabled
        self._schedule_save()

    # ------------------------------------------------------- free up RAM ---
    # "Sleep inactive agents" stops an agent idle for `_sleep_hours`, and
    # "Sleep inactive at startup" keeps one that was idle that long at
    # close from resuming at launch. One already asleep stays asleep through
    # any number of launches, whatever the switches say by then
    # (_keeps_asleep_at_launch). The agent decides whether it may sleep
    # (TerminalAgent.sleep_due); these decide when. Both are UI preferences
    # under "ui", like the confirm switches above.

    def _on_sleep_idle_toggled(self, enabled: bool) -> None:
        """Turning it off leaves sleeping agents asleep: waking them all
        would spend the memory the user just chose to save."""
        self._sleep_idle = bool(enabled)
        self._schedule_save()
        self._sync_sleep_timer()
        if self._sleep_idle:
            self._sleep_tick()

    def _on_sleep_hours_changed(self, hours: int) -> None:
        self._sleep_hours = int(hours)
        self._schedule_save()

    def _on_sleep_at_startup_toggled(self, enabled: bool) -> None:
        self._sleep_at_startup = bool(enabled)
        self._schedule_save()

    def _sync_sleep_timer(self) -> None:
        if self._sleep_idle and not self._closing:
            self._sleep_timer.start()
        else:
            self._sleep_timer.stop()

    def _sleep_idle_s(self) -> float:
        return self._sleep_hours * 3600.0

    @perf_section("sleep_tick")
    def _sleep_tick(self) -> None:
        """Put every agent idle for the chosen hours to sleep, in every
        workspace."""
        if not self._sleep_idle or self._closing:
            return
        idle_s = self._sleep_idle_s()
        now = time.time()
        for ws in self.manager.workspaces:
            page = self._pages.get(ws.id)
            for agent in ws.agents:
                if agent.sleep_due(idle_s, now):
                    # the stop's Ctrl+C would clear a prompt typed but not
                    # sent, and Claude keeps no copy of it
                    card = page.card_for(agent.id) if page else None
                    if card is not None and card.has_draft():
                        agent.note_sleep_hold("unsent prompt")
                        continue
                    self._audit_install(
                        f"SLEEP agent={agent.spec.name!r} idle="
                        f"{int(now - agent.last_active_at())}s")
                    agent.put_to_sleep()

    def _wake_agent(self, agent) -> bool:
        """Resume a sleeping agent because AI Hive has to type into it: Ship
        finished lanes into the integrator (_wake_to_ship), a scheduled
        message that came due (_deliver_scheduled), or a review to run
        again after its reviewer's usage limit reset
        (_check_review_limits). Nothing else wakes an agent on its own. A lane agent whose work ships sleeps through it:
        the integrator merges commits, the lane fast-forwards without its
        child, and Close merged agents closes it asleep.

        It starts the agent the way a click on the sleep screen does, but
        leaves the keyboard focus where the user has it. The card's view
        hears its settled width first, as a launch-queued start does, and
        the start resumes the pinned conversation the sleep armed. False
        when nothing started: the child the sleep stopped is still exiting,
        or the start is held."""
        if not agent.is_asleep() or agent.is_running():
            return False
        card = self._card_for_agent(agent.id)
        if card is not None and card.is_pty and card.terminal is not None:
            card.terminal.flush_resize()
        agent.start()
        # a held start (a lane repair that failed, a folder still missing)
        # wakes the card so its banner says why, yet starts no child
        return not agent.is_asleep() and not agent.start_hold()

    def _keeps_asleep_at_launch(self, agent, now: float) -> bool:
        """Should the launch restore leave this saved-running agent asleep?
        One asleep at close always stays asleep: the user wakes it, never a
        switch turned off or hours raised since. One that was running starts
        asleep only with both switches on and a saved last activity that is
        old enough. A session written before this feature has neither, and
        those agents resume as they always did."""
        if not agent.can_sleep():
            return False
        if agent.restored_asleep:
            return True
        if not (self._sleep_idle and self._sleep_at_startup):
            return False
        last = agent.last_active_at()
        return last > 0 and now - last >= self._sleep_idle_s()

    def lane_default(self, ws) -> bool:
        """Should a new Claude agent in `ws` start with "Own lane" ticked?
        The Options switch forces it on everywhere; otherwise the
        workspace's own toggle decides. The ONLY question a toggle answers."""
        return bool(self._agent_lanes or (ws is not None and ws.lanes))

    def _lanes_now_on(self, ws_id: str) -> None:
        """An agent in `ws_id` just got a lane the user asked for (its
        worktree exists now: a failed create or revive leaves the toggle
        alone): the workspace's toggle turns on, so the header no longer reads "Lanes" off beside a
        laned card and the next New Agent starts ticked. Like any toggle
        change it starts no git and touches no agent."""
        self.manager.set_workspace_lanes(ws_id, True)

    def _any_lanes(self) -> bool:
        """Does any agent have a lane, or one being made? What the lane
        service's lifetime follows (_sync_lane_service)."""
        return bool(self._lane_pending) or any(
            a.spec.lane for a in self.manager.all_agents())

    def _sync_lane_service(self) -> None:
        """Run the lane service exactly while some lane exists. start() and
        stop() are idempotent; stop() writes "enabled": false into every
        lanes.json it wrote, which is right when the last lane goes."""
        if getattr(self, "_closing", False):
            return          # shutdown() owns the service now, writing nothing
        if self._any_lanes():
            if not self.lane_service.is_running():
                self.lane_service.start()
        elif self.lane_service.is_running():
            self.lane_service.stop()

    def _on_workspace_lanes_toggled(self, ws_id: str, on: bool) -> None:
        """A workspace header's ⎇ Lanes toggle. Persisted on the workspace.
        Starts no git and changes no existing agent."""
        if self._agent_lanes:
            # forced on: the toggle is disabled, so this only resyncs it
            self._refresh_workspace_lane_toggles()
            return
        self.manager.set_workspace_lanes(ws_id, on)

    # Test finished work on GitHub (app/github_tests.py): the same two
    # scopes as lanes. Only these clicks turn it on, each after a yes to
    # what it shows others.

    def _confirm_github_tests(self, where: str, flow: str) -> bool:
        """The user's yes to unfinished work on GitHub (tests replace it)."""
        return QMessageBox.question(
            self, "GitHub tests",
            f"Test finished work on GitHub in {where}?\n\nBefore an agent "
            f"flags its work as done, AI Hive pushes its lane's branch to "
            f"the project's GitHub repository, starts {flow} on it and "
            f"removes the branch again. Everything that workflow does when "
            f"started by hand runs, so make sure it only tests and doesn't "
            f"also publish or deploy.\n\nIf the repository is public, "
            f"anyone can see that work, and its commits can stay visible "
            f"after the branch is gone. On a private one the runs use your "
            f"GitHub Actions minutes.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes

    def _on_github_tests_everywhere(self, enabled: bool) -> None:
        """User flipped "GitHub tests in every workspace". A UI preference
        (additive key under "ui", no SESSION_VERSION bump)."""
        if enabled and not self._confirm_github_tests(
                "every workspace",
                "the project's tests.yml, test.yml or ci.yml workflow"):
            enabled = False
        self.top_bar.set_github_tests(enabled)
        self.manager.set_github_tests_everywhere(enabled)
        self._schedule_save()
        self._refresh_workspace_lane_toggles()

    def _on_workspace_github_tests(self, ws_id: str, on: bool) -> None:
        """A workspace header's GitHub tests switch."""
        ws = self.manager.workspace(ws_id)
        root = lanes.find_repo_root(ws.project_path) if ws else None
        if (ws is not None and not self.top_bar.github_tests_on()
                and (not on or self._confirm_github_tests(
                    ws.name, github_tests.workflow(str(root or ""))))):
            self.manager.set_workspace_github_tests(ws_id, on)
        self._refresh_workspace_lane_toggles(ws_id)

    def _refresh_workspace_lane_toggles(self, ws_id: str = "") -> None:
        for wid, page in self._pages.items():
            if ws_id and wid != ws_id:
                continue
            ws = self.manager.workspace(wid)
            if ws is None:
                continue
            # a folder walk for .git, not a git process (lanes.find_repo_root)
            root = lanes.find_repo_root(ws.project_path)
            page.set_lanes_state(self.lane_default(ws),
                                 forced=self._agent_lanes,
                                 available=bool(root))
            page.set_github_tests_state(
                self.manager.github_tests_on(ws),
                forced=self.top_bar.github_tests_on(),
                workflow=github_tests.workflow(str(root)) if root else "")
            page.set_reviewers_tip(self._reviewers_tip(ws))

    # Lane lifetime (spec "Lane lifetime"). LIVE from creation until the card
    # closes: the path never changes, a missing folder is repaired in place.
    # RETIRED on close: removed when it holds nothing, otherwise kept and the
    # user told so. REVIVED by resuming one of its conversations from the New
    # Agent dialog. No toggle is asked by any of them: repair, retire and
    # revive protect lanes that already exist.
    # Every git mutation goes through self.lane_ops, never inline.

    # a retire that found a program still running in the lane tries again
    LANE_RETIRE_TRIES = 3
    LANE_RETIRE_RETRY_MS = 30_000
    # how long a shared lane's final retire still waits for the processes
    # of an agent that left it earlier
    LANE_LEFT_PID_S = 120.0

    def _live_lane_roots(self) -> set:
        return ({a.spec.lane.get("root", "") for a in self.manager.all_agents()
                 if a.spec.lane} | self._lane_retiring)

    def _lane_in_use(self, lane: dict) -> list:
        """The agents still working in `lane` (any workspace)."""
        return [a for a in self.manager.all_agents()
                if lanes.same_lane(a.spec.lane, lane)]

    def _joinable_lanes(self, ws) -> list:
        """(label, lane record) for each lane of this workspace a new or
        laneless agent may share: one entry per lane, never the
        integrator's (it merges the other lanes into its own), never one
        being created, repaired or retired, and only a lane of this
        workspace's repository whose folder is there."""
        repo = lanes.find_repo_root(ws.project_path)
        if not repo:
            return []
        integrator = self.manager.integrator(ws.id)
        busy = self._lane_pending | set(self._lane_adopting)
        by_root: dict = {}
        for a in ws.agents:
            lane = a.spec.lane
            if not lane or not lanes.same_path(lane.get("repo", ""), repo):
                continue
            key = os.path.normcase(os.path.normpath(lane["root"]))
            by_root.setdefault(key, (lane, []))[1].append(a)
        out = []
        for lane, users in by_root.values():
            if (any(a is integrator or a.spec.uid in busy for a in users)
                    # its rules are the lane's AGENTS.md (LANE_KINDS)
                    or any(a.spec.provider == "muse" for a in users)
                    or lane["root"] in self._lane_retiring
                    or not os.path.isdir(lane["root"])):
                continue
            names = " + ".join(a.spec.name for a in users)
            out.append((f"{names} ({lane['branch']})", dict(lane)))
        return out

    def _create_lane(self, ws_id: str, agent, plan,
                     adopt: bool = False) -> None:
        """Create a new agent's lane, then start it. The agent was added
        unstarted with its lane already recorded (or, `adopt`, stopped and
        moved into it by Restart in own lane); it holds its start (a waking
        keystroke included) until the worktree exists."""
        agent.hold_start("[creating this agent's lane (git worktree)...]",
                         coming=True)
        agent.notice("[creating this agent's lane (git worktree)...]")
        self._lane_pending.add(agent.spec.uid)
        lane, cwd, t0 = plan.lane_dict(), plan.cwd, time.monotonic()
        self.lane_ops.submit(
            plan.repo, lanes.create_lane, lane, cwd, label="create",
            callback=lambda res, err, a=agent.id, u=agent.spec.uid,
            n=agent.spec.name: self._on_lane_created(
                ws_id, a, u, n, lane, cwd, t0, res, err, adopt=adopt))

    def _on_lane_created(self, ws_id, agent_id, uid, name, lane, cwd, t0,
                         result, error, adopt: bool = False) -> None:
        self._lane_pending.discard(uid)
        ms = int((time.monotonic() - t0) * 1000)
        agent = self.manager.agent(ws_id, agent_id)
        if error is not None:
            self._store_audit(
                f"LANE-FAIL {getattr(error, 'code', 'error')} "
                f"{'adopt' if adopt else 'create'} "
                f"agent={name!r} root={lane['root']} branch={lane['branch']}: "
                f"{error}")
            if agent is not None:
                # a lane problem never blocks the agent itself
                was_integrator = (self.manager.is_integrator(agent)
                                  or uid in self._integrator_replaces)
                self.manager.clear_agent_lane(ws_id, agent_id)
                if was_integrator:
                    # Make integrator gave the role before the worktree
                    # existed (_continue_adopt); clear_agent_lane took it
                    self._store_audit(f"INTEGRATOR ws={ws_id} none (was "
                                      f"{name!r}, its lane failed)")
                agent.notice(f"[no lane: {error}. This agent works in the "
                             f"workspace folder"
                             + (", and is not the integrator"
                                if was_integrator else "") + ".]")
                self._push_lane_view(ws_id, agent)
                if was_integrator:
                    self._refresh_lane_cards(ws_id)
                agent.release_start(run=True)
            self._drop_role_move(uid)
            self._sync_lane_service()
            return
        self._store_audit(
            f"LANE-CREATE agent={name!r} root={result['root']} "
            f"branch={result['branch']} base={result['base']} ms={ms}"
            + (" adopt=1" if adopt else ""))
        if agent is None:
            # closed while its lane was being made: the new lane holds nothing
            self._drop_role_move(uid)
            self._retire_lane(result, (), name)
            self._sync_lane_service()
            return
        self.manager.set_agent_lane(ws_id, agent_id, result, cwd)
        self._lanes_now_on(ws_id)
        replaces = self._integrator_replaces.pop(uid, "")
        if replaces:
            # before its first start, so that start has the right prompt
            self._finish_replace(ws_id, agent, replaces)
        summary = self._integrator_handoff.pop(uid, "")
        if summary and self.manager.is_integrator(agent):
            self.manager.set_role_note(ws_id, uid, summary, session="")
            self.planning.start()
        self._sync_lane_service()
        self._hint_integrator(ws_id, agent)
        if self.event_hub is not None:
            self.event_hub.lane_event(
                agent, f"{'restarted in' if adopt else 'got'} its own lane "
                       f"{result['branch']} (from "
                       f"{result['base'] or 'the base branch'})"
                       + (", in a new conversation" if adopt else ""),
                {"root": result["root"], "branch": result["branch"]})
        self._push_lane_view(ws_id, agent)
        if adopt:
            # Restart in own lane is a new conversation too: the lane's
            # first child starts on a blank screen, not over the main
            # folder's last frame
            agent.begin_fresh_screen()
        agent.release_start(run=True)

    TWO_LANES_HINT = ("[Two lanes in this workspace. Pick an integrator (the "
                      "flag in a laned Claude agent's tray). When you ask "
                      "it to, it ships the lanes whose agent committed "
                      "\"Task done\".]")

    def _hint_integrator(self, ws_id: str, agent) -> None:
        """The first time this run a workspace has two lanes and no
        integrator, say on the new lane's card what the integrator is for.
        Once per workspace per run: a hint, not a nag."""
        ws = self.manager.workspace(ws_id)
        if (ws is None or ws_id in self._integrator_hinted
                or self.manager.integrator(ws_id) is not None
                or len({os.path.normcase(os.path.normpath(a.spec.lane["root"]))
                        for a in ws.agents if a.spec.lane}) < 2):
            return
        self._integrator_hinted.add(ws_id)
        agent.notice(self.TWO_LANES_HINT)

    def _start_lane_repairs(self) -> None:
        """Repair, at the same path, every restored lane whose folder was
        missing (WorkspaceManager.load_session_dict queued them). Never moves
        the agent to the workspace folder."""
        for ws_id, agent_id in self.manager.take_lane_repairs():
            agent = self.manager.agent(ws_id, agent_id)
            if agent is not None:
                self._repair_lane(ws_id, agent, revive=False)

    def _revive_lane(self, ws_id: str, agent) -> None:
        """A past lane conversation picked in the New Agent dialog: bring its
        lane back at the identical path, then resume it there."""
        agent.hold_start("[restoring this conversation's lane...]",
                         coming=True)
        agent.notice("[restoring this conversation's lane...]")
        self._repair_lane(ws_id, agent, revive=True)

    def _repair_lane(self, ws_id: str, agent, revive: bool) -> None:
        lane = dict(agent.spec.lane)
        self._lane_pending.add(agent.spec.uid)
        self.lane_ops.submit(
            lane["repo"], lanes.repair_lane, lane,
            label="revive" if revive else "repair",
            callback=lambda res, err, a=agent.id, u=agent.spec.uid,
            n=agent.spec.name: self._on_lane_repaired(
                ws_id, a, u, n, lane, revive, res, err))

    def _on_lane_repaired(self, ws_id, agent_id, uid, name, lane, revive,
                          result, error) -> None:
        self._lane_pending.discard(uid)
        try:
            self._finish_lane_repair(ws_id, agent_id, uid, name, lane, revive,
                                     result, error)
        finally:
            # a failed revive drops the card; a closed one retires the lane
            self._sync_lane_service()

    def _finish_lane_repair(self, ws_id, agent_id, uid, name, lane, revive,
                            result, error) -> None:
        what = "revive" if revive else "repair"
        agent = self.manager.agent(ws_id, agent_id)
        if error is not None:
            self._store_audit(
                f"LANE-FAIL {getattr(error, 'code', 'error')} {what} "
                f"agent={name!r} root={lane['root']} branch={lane['branch']}: "
                f"{error}")
            if agent is None:
                return
            if revive:
                # never resumed in the workspace folder instead: the agent
                # would work in the main checkout while its conversation says
                # it is in its lane. The card goes, and the user is told why.
                agent.spec.lane = {}            # nothing of ours to retire
                self.manager.remove_terminal(ws_id, agent_id)
                self._lane_message(
                    "Conversation not resumed",
                    f"The lane this conversation started in could not be "
                    f"restored, so it was not resumed.\n\n{lane['root']}\n"
                    f"{error}")
                return
            reason = (f"[this agent's lane could not be restored: {error}. It "
                      f"stays stopped rather than work in another folder. "
                      f"Close the card to retire it.]")
            agent.notice(reason)
            agent.hold_start(reason)
            # the launch queue's start would only be refused, with the
            # reason a second time: the card shows the stopped banner now
            agent.end_start_queue()
            return
        new_lane, recreated = result
        self._store_audit(
            f"LANE-{'REVIVE' if revive else 'REPAIR'} agent={name!r} "
            f"root={new_lane['root']} branch={new_lane['branch']} "
            f"recreated_branch={recreated}")
        if agent is None:
            self._retire_lane(new_lane, (), name)
            return
        cwd = agent.spec.cwd if os.path.isdir(agent.spec.cwd) \
            else new_lane["root"]
        self.manager.set_agent_lane(ws_id, agent_id, new_lane, cwd)
        if revive:
            self._lanes_now_on(ws_id)
        self._push_lane_view(ws_id, agent)
        if recreated:
            agent.notice(f"[its branch {new_lane['branch']} was merged and "
                         f"deleted, so it was recreated from "
                         f"{new_lane['base']}: this lane starts fresh]")
            # the card log is for the user; the model still believes its old
            # commits are on its branch. A lane notice reaches it with its
            # next prompt (a laned agent's hooks are always armed).
            ws = self.manager.workspace(ws_id)
            if ws is not None and ws.board is not None:
                try:
                    session_hook.append_notice(
                        lane_svc.notices_path(ws, uid),
                        f"revive|{new_lane['branch']}|{time.time():.3f}",
                        f"Your lane's branch {new_lane['branch']} was merged "
                        f"into {new_lane['base'] or 'the base branch'} and "
                        f"deleted while you were away, so it was recreated "
                        f"from {new_lane['base'] or 'the base branch'}. Your "
                        f"earlier commits are not on it any more: they are "
                        f"in the base branch. Read files again before you "
                        f"edit them.")
                except OSError:
                    pass
        agent.release_start(run=revive)

    # Restart in own lane: an existing agent without
    # a lane starts a NEW conversation in a new worktree, keeping its name,
    # uid and card. The order is the point; each step closes a race:
    #   1. hold its start, so nothing (a keystroke, a scheduled send, the
    #      autostart) relaunches it in the main folder meanwhile;
    #   2. stop it, and go on only once the worker has ended (a stopped agent
    #      is out of session sync's reach);
    #   3. clear its session id BEFORE the lane is recorded, so a crash in
    #      between can't --resume the main-folder conversation inside the
    #      lane;
    #   4. record the lane (saves, re-applies the prompt, re-arms the hooks),
    #      then create it; its callback releases the hold.
    # The old conversation stays on disk under the main folder. No running
    # agent holds its id any more, so the New Agent picker lists it.
    # There is no way back: leaving a lane is closing the card.

    def _adopt_state(self, ws, agent, role: bool = False):
        """(enabled, tooltip) for Restart in own lane, or None when the card
        does not offer it: only an interactive Claude, Gemini or Grok agent
        (ADOPT_KINDS) with no lane, in a git workspace whose lane default is
        on or that already has a lane (a toggle switched off later never
        strands the integrator role). `role`: asked for Make integrator,
        which needs a lane whatever the default says."""
        if (agent.spec.kind not in ADOPT_KINDS or not agent.is_pty
                or agent.spec.lane
                or not (role or agent.spec.uid in self._integrator_after_adopt
                        or self.lane_default(ws)
                        or any(a.spec.lane for a in ws.agents))
                or not lanes.find_repo_root(ws.project_path)):
            return None
        uid = agent.spec.uid
        if uid in self._lane_pending or uid in self._lane_adopting:
            return False, "This agent is already moving into its own lane."
        if uid in self._account_switching:
            return False, "This agent is switching accounts."
        if agent.is_busy() or agent.is_waiting():
            return False, ("Wait until this agent has finished its turn and "
                           "answered you.")
        resume = (", and New Agent can resume it"
                  if agent.spec.provider == "claude" else "")
        return True, (
            "Stops this agent and starts a new conversation in its own git "
            "worktree and branch. Its current conversation stays in the "
            f"workspace folder{resume}.\n\nAgents left "
            "in the workspace folder are invisible to the lanes' overlap "
            "checks until their work is committed and pushed.")

    def _join_state(self, ws, agent):
        """(enabled, tooltip) for Restart in another agent's lane, or None
        when the card does not offer it: the agents Restart in own lane is
        for, in a workspace with a lane they may share (_joinable_lanes)."""
        if (agent.spec.kind not in ADOPT_KINDS or not agent.is_pty
                or agent.spec.lane or not self._joinable_lanes(ws)):
            return None
        uid = agent.spec.uid
        if uid in self._lane_pending or uid in self._lane_adopting:
            return False, "This agent is already moving into a lane."
        if uid in self._account_switching:
            return False, "This agent is switching accounts."
        if agent.is_busy() or agent.is_waiting():
            return False, ("Wait until this agent has finished its turn and "
                           "answered you.")
        resume = (", and New Agent can resume it"
                  if agent.spec.provider == "claude" else "")
        return True, (
            "Stops this agent and starts a new conversation in a lane "
            "another agent already works in: the same worktree and branch. "
            "Its current conversation stays in the workspace "
            f"folder{resume}.")

    def _pick_join_lane(self, ws, agent):
        """The lane the user picks for Restart in another agent's lane, or
        None (tests replace it)."""
        options = self._joinable_lanes(ws)
        if not options:
            return None
        menu = QMenu(self)
        for label, lane in options:
            menu.addAction(label).setData(lane["root"])
        picked = menu.exec(QCursor.pos())
        if picked is None:
            return None
        return next((lane for _label, lane in options
                     if lane["root"] == picked.data()), None)

    def _confirm_join(self, agent, lane: dict) -> bool:
        """The user's go-ahead for Restart in another agent's lane (tests
        replace it)."""
        resume = (", and New Agent can resume it"
                  if agent.spec.provider == "claude" else "")
        answer = QMessageBox.question(
            self, "Restart in another agent's lane",
            f"{agent.spec.name} starts a new conversation in the lane "
            f"{lane['branch']}, which it shares with the agents already "
            f"there. The current conversation stays in this workspace's "
            f"folder{resume}.",
            QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel)
        return answer == QMessageBox.StandardButton.Ok

    def _confirm_adopt(self, agent) -> bool:
        """The user's go-ahead for Restart in own lane (tests replace it)."""
        # New Agent's Conversation picker lists Claude conversations only
        resume = (", and New Agent can resume it"
                  if agent.spec.provider == "claude" else "")
        answer = QMessageBox.question(
            self, "Restart in own lane",
            f"{agent.spec.name} starts a new conversation in its own lane. "
            f"The current conversation stays in this workspace's "
            f"folder{resume}.",
            QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel)
        return answer == QMessageBox.StandardButton.Ok

    def _confirm_integrator_adopt(self, agent) -> bool:
        """The user's go-ahead for Make integrator on an agent without a lane
        (tests replace it): Restart in own lane, then the role. The summary
        the user approved for the new conversation is kept in
        _integrator_handoff."""
        name = agent.spec.name
        ws = self.manager.workspace_of(agent.id)
        current = self.manager.integrator(ws.id) if ws else None
        dlg = RoleDialog(
            "Make integrator" if current is None else "Replace integrator",
            f"The integrator works in its own lane. {name} moves from "
            f"{agent.spec.cwd} into a new folder and branch of its own, "
            f"starts a new conversation there and becomes this workspace's "
            f"integrator. The current conversation stays in this workspace's "
            f"folder, and New Agent can resume it."
            + ("" if current is None else "\n\n" + self._replaces_text(
                current) + f" It stays the integrator until {name}'s lane is "
                "there, and if that fails."),
            handoff_text(agent), self)
        try:
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return False
            summary = dlg.handoff()
        finally:
            dlg.deleteLater()
        if summary:
            self._integrator_handoff[agent.spec.uid] = summary
        return True

    @staticmethod
    def _replaces_text(current) -> str:
        return (f"{current.spec.name} is the integrator now. It becomes an "
                f"ordinary agent and keeps its lane and conversation. What "
                f"it was already asked to ship is still its to finish. "
                f"Auto-ship goes off: turn it on again for the new "
                f"integrator if you want it.")

    def _confirm_replace_integrator(self, agent, current) -> bool:
        """The user's go-ahead for a laned agent taking the role from
        `current` (tests replace it)."""
        return QMessageBox.question(
            self, "Replace integrator",
            f"{agent.spec.name} becomes this workspace's integrator, in the "
            f"lane it has.\n\n{self._replaces_text(current)}\n\nBoth get "
            f"their new instructions in the conversation they have. One that "
            f"is running restarts for that and reopens it.",
            QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel) == QMessageBox.StandardButton.Ok

    @staticmethod
    def _adopt_stopped(agent) -> bool:
        return (not agent.is_running()
                and agent.status not in (AgentStatus.STARTING,
                                         AgentStatus.RUNNING,
                                         AgentStatus.STOPPING))

    def _restart_in_lane(self, ws_id: str, agent, join=None) -> None:
        """Restart in own lane, or with `join` (a lane record) Restart in
        another agent's lane: the same stop, then the lane is recorded and
        the agent starts there without creating anything."""
        ws = self.manager.workspace(ws_id)
        state = None
        if ws is not None:
            state = (self._join_state(ws, agent) if join is not None
                     else self._adopt_state(ws, agent))
        if not state or not state[0]:
            if state:
                self._lane_message("Not moved", state[1])
            return
        uid, agent_id = agent.spec.uid, agent.id
        if join is not None:
            self._lane_joining[uid] = dict(join)
        where = ("another agent's lane" if join is not None
                 else "its own lane")
        # 1. nothing may relaunch it in the main folder from here on
        agent.hold_start(f"[moving this agent into {where}...]")
        agent.notice(f"[moving this agent into {where}...]")
        if self._adopt_stopped(agent):
            self._lane_adopting[uid] = None
            self._continue_adopt(ws_id, agent_id, uid)
            return

        # 2. stop (Ctrl+C, then the job object's hard kill), and go on only
        # from the status the worker's end produces, never from a timer
        def on_status(_status, a=agent):
            if self._adopt_stopped(a):
                self._continue_adopt(ws_id, agent_id, uid)
        self._lane_adopting[uid] = (agent, on_status)
        agent.status_changed.connect(on_status)
        agent.stop()

    def _continue_adopt(self, ws_id: str, agent_id: str, uid: str) -> None:
        wait = self._lane_adopting.pop(uid, None)
        if wait:
            try:
                wait[0].status_changed.disconnect(wait[1])
            except (RuntimeError, TypeError):
                pass
        integrate = uid in self._integrator_after_adopt
        self._integrator_after_adopt.discard(uid)
        join = self._lane_joining.pop(uid, None)
        ws = self.manager.workspace(ws_id)
        agent = self.manager.agent(ws_id, agent_id)
        if (ws is None or agent is None or agent.spec.lane
                or getattr(agent, "_disposing", False)):
            self._drop_role_move(uid)
            return              # its card closed while it stopped
        name = agent.spec.name
        if join is not None and not any(
                lanes.same_lane(lane, join)
                for _label, lane in self._joinable_lanes(ws)):
            # the lane's agents closed (or one became the integrator) while
            # this one stopped: it stays where it was, conversation and all
            agent.notice(f"[not moved: the lane {join['branch']} can't be "
                         f"shared any more]")
            # its own conversation goes on, never a fresh one in its place
            agent.spec.resume = bool(agent.spec.session_id)
            agent.release_start(run=True)
            return
        old_sid = agent.spec.session_id
        # 3. the main-folder conversation is let go of BEFORE the lane is
        # recorded: the lane's first start is a fresh one, never a --resume
        agent.spec.session_id = ""
        agent.spec.resume = False
        agent.note_conversation_replaced()
        if join is not None:
            # 4. the lane exists: record it and start there
            self.manager.set_agent_lane(ws_id, agent_id, join,
                                        lanes.lane_cwd(join, ws.project_path))
            self._store_audit(f"LANE-ADOPT agent={name!r} root={join['root']} "
                              f"branch={join['branch']} left={old_sid or '-'} "
                              f"shared=1")
            self._joined_lane(ws_id, agent, adopt=True)
            agent.begin_fresh_screen()
            agent.release_start(run=True)
            return
        repo = lanes.find_repo_root(ws.project_path)
        try:
            plan = lanes.plan_lane(repo, ws.project_path, name, uid)
        except lanes.LaneError as exc:
            self._store_audit(f"LANE-FAIL {exc.code} adopt agent={name!r}: "
                              f"{exc}")
            agent.notice(f"[no lane: {exc}. This agent starts a new "
                         f"conversation in the workspace folder"
                         + (", and is not the integrator" if integrate
                            else "") + ".]")
            self._drop_role_move(uid)
            agent.release_start(run=True)
            return
        # 4. record the lane, then make it
        self.manager.set_agent_lane(ws_id, agent_id, plan.lane_dict(),
                                    plan.cwd)
        self._store_audit(f"LANE-ADOPT agent={name!r} root={plan.root} "
                          f"branch={plan.branch} left={old_sid or '-'}")
        if integrate:
            # the role before the lane's first start, so that start carries
            # the integrator prompt. A failed create takes it away again
            # (WorkspaceManager.clear_agent_lane).
            if self.manager.integrator(ws_id) is None:
                self._make_integrator(ws_id, agent)
            elif uid not in self._integrator_replaces:
                agent.notice("[not made the integrator: this workspace got "
                             "another one meanwhile]")
        self._create_lane(ws_id, agent, plan, adopt=True)
        self._sync_lane_service()
        self._push_lane_view(ws_id, agent)

    def _drop_role_move(self, uid: str) -> None:
        self._integrator_replaces.pop(uid, None)
        self._integrator_handoff.pop(uid, None)

    def _finish_replace(self, ws_id: str, agent, old_uid: str) -> None:
        """`agent`'s lane exists: it takes the integrator role over from the
        agent the user confirmed, unless that moved on meanwhile."""
        ws = self.manager.workspace(ws_id)
        current = self.manager.integrator(ws_id)
        why = ""
        if current is not None:
            why = ("this workspace got another one meanwhile"
                   if current.spec.uid != old_uid
                   else self.planning.leaving_hold(ws, current))
        if why:
            agent.notice(f"[not made the integrator: {why}]")
            return
        self._make_integrator(ws_id, agent)

    def _lane_retire_args(self, agent) -> tuple:
        """(lane, pids, name) for retiring `agent`'s lane, read BEFORE the
        agent is disposed: the retire waits for those processes to exit."""
        pids = []
        try:
            worker = agent.worker
            pid = worker.pid() if hasattr(worker, "pid") else None
            pids = list(getattr(worker, "job_process_ids", lambda: [])())
            if pid and pid not in pids:
                pids.append(pid)
        except Exception:
            pass
        return dict(agent.spec.lane), pids, agent.spec.name

    def _close_agent(self, ws_id: str, agent_id: str) -> None:
        """A card's close button. A laned agent's lane is retired after the
        agent is gone, whatever the lanes toggles say. Closing the card is
        also the one way to quiet a lane's warnings."""
        agent = self.manager.agent(ws_id, agent_id)
        retire = None
        if (agent is not None and agent.spec.lane
                and agent.spec.uid not in self._lane_pending):
            retire = self._lane_retire_args(agent)
        self.manager.remove_terminal(ws_id, agent_id)
        if retire is not None:
            self._retire_lane(*retire)

    def _retire_lane(self, lane: dict, pids, name: str,
                     attempt: int = 1) -> None:
        users = self._lane_in_use(lane)
        key = os.path.normcase(os.path.normpath(lane["root"]))
        if users:
            # a shared lane: the last of its agents to go retires it, and
            # waits for the processes of those that went before
            now = time.monotonic()
            self._lane_left_pids.setdefault(key, []).extend(
                (p, now) for p in pids)
            self._store_audit(
                f"LANE-KEEP agent={name!r} root={lane['root']} "
                f"branch={lane['branch']} reason=shared with="
                f"{', '.join(a.spec.name for a in users)!r}")
            return
        # an old pid may be some other program's by now (Windows reuses
        # them), and a close's processes are gone within seconds anyway
        recent = time.monotonic() - self.LANE_LEFT_PID_S
        left = [p for p, t in self._lane_left_pids.pop(key, []) if t > recent]
        pids = list(pids) + [p for p in left if p not in pids]
        self.lane_ops.submit(
            lane["repo"], lanes.retire_lane, lane, tuple(pids), label="retire",
            callback=lambda res, err: self._on_lane_retired(
                lane, name, res, err, pids, attempt))

    def _on_lane_retired(self, lane, name, result, error, pids=(),
                         attempt: int = 1) -> None:
        where = f"agent={name!r} root={lane['root']} branch={lane['branch']}"
        if error is not None or result is None:
            self._store_audit(f"LANE-FAIL retire {where}: {error}")
            self._show_lane_kept(name, lane, None, str(error))
            return
        if result.removed:
            ignored = ""
            if result.ignored:
                more = len(result.ignored) - 20
                extra = f" +{more} more" if more > 0 else ""
                ignored = (f" ignored={len(result.ignored)} "
                           f"[{' '.join(result.ignored[:20])}{extra}]")
            self._store_audit(f"LANE-REMOVE {where}{ignored}")
            return
        st = result.status
        detail = (f" ahead={st.ahead} dirty={len(st.dirty)} "
                  f"local={len(st.local)} merged={st.merged}"
                  if st is not None else "")
        if result.code == "busy":
            self._store_audit(f"LANE-KEEP {where}{detail} reason=busy "
                              f"attempt={attempt}")
            if attempt < self.LANE_RETIRE_TRIES:
                self._lane_retiring.add(lane["root"])
                QTimer.singleShot(
                    self.LANE_RETIRE_RETRY_MS, self,
                    lambda: self._retry_retire(lane, pids, name, attempt + 1))
                return
        elif result.code in ("git", "moved", "partial"):
            # git itself refused, or stopped partway ("partial"): a process
            # outside the agent (Explorer, an editor, a terminal) holds the
            # folder. Never retried with --force.
            self._store_audit(f"LANE-FAIL retire {where}: {result.reason}")
        else:
            why = f" reason={result.reason!r}" if result.reason else ""
            self._store_audit(f"LANE-KEEP {where}{detail}{why}")
        self._show_lane_kept(name, lane, st, result.reason, result.code)

    def _retry_retire(self, lane, pids, name, attempt: int) -> None:
        self._lane_retiring.discard(lane["root"])
        # revived meanwhile: the lane is live again and not ours to retire
        if any(lanes.same_path(a.spec.lane.get("root", ""), lane["root"])
               for a in self.manager.all_agents() if a.spec.lane):
            return
        self._retire_lane(lane, pids, name, attempt)

    # Lane awareness (spec Phase 2). LaneService polls; these put what it saw
    # on the cards, the Activity panel, the roster and the event log, and run
    # the chip's actions. Transient, except auto-ship's `sent` record
    # (_check_auto_ship), which goes through set_auto_ship and saves.

    @perf_section("lane_views")
    def _on_lanes_changed(self, ws_id: str, views: dict) -> None:
        self.manager.set_lane_views(ws_id, views)
        page = self._pages.get(ws_id)
        if page is not None:
            for card in page.cards:
                card.set_lane_view(views.get(card.agent.spec.uid)
                                   if card.agent.spec.lane else None)
        if self.activity_panel.is_open() and ws_id == self.manager.active_id:
            self.activity_panel.set_lanes(views)
        self._refresh_idle_lanes(ws_id, views)
        self._log_done_lanes(ws_id, views)
        self._check_auto_ship(ws_id)

    def _push_lane_view(self, ws_id: str, agent) -> None:
        """One agent's lane record changed (created, failed, revived): repaint
        its chip now and poll soon, rather than wait for the next tick."""
        page = self._pages.get(ws_id)
        card = page.card_for(agent.id) if page is not None else None
        if card is not None:
            card.set_lane_view(self.lane_service.view(agent.spec.uid)
                               if agent.spec.lane else None)
        self.lane_service.poke()

    def _on_lane_overlap(self, ws_id: str, uid: str, info: dict) -> None:
        """First sighting of an overlap: one event-log row per pair."""
        ws = self.manager.workspace(ws_id)
        agent = next((a for a in (ws.agents if ws is not None else [])
                      if a.spec.uid == uid), None)
        if agent is None or self.event_hub is None:
            return
        paths = list(info.get("paths") or [])
        files = ", ".join(paths[:3])
        if len(paths) > 3:
            files += f" (+{len(paths) - 3} more)"
        peer = info.get("peer", "")
        if not info.get("peer_uid"):
            text = (f"{peer} changed files its lane also changed, in a way "
                    f"that conflicts: {files}"
                    if info.get("level") == lanes.CONFLICTS else
                    f"{peer} changed files its lane also changed: {files}")
        elif info.get("level") == lanes.CONFLICTS:
            text = f"would conflict with {peer} on {files}"
        else:
            text = f"changed the same files as {peer}: {files}"
        self.event_hub.lane_event(agent, text, dict(info))

    def _on_lane_action(self, ws_id: str, agent_id: str, action: str) -> None:
        """The card chip's menu. Opening is read-only; updating writes refs
        and goes through lane_ops like every other lane mutation."""
        agent = self.manager.agent(ws_id, agent_id)
        if action == "adopt":
            if agent is not None and self._confirm_adopt(agent):
                self._restart_in_lane(ws_id, agent)
            return
        if action == "join":
            ws = self.manager.workspace(ws_id)
            if agent is None or ws is None:
                return
            state = self._join_state(ws, agent)
            if not state or not state[0]:
                if state:
                    self._lane_message("Not moved", state[1])
                return
            lane = self._pick_join_lane(ws, agent)
            if lane is not None and self._confirm_join(agent, lane):
                self._restart_in_lane(ws_id, agent, join=lane)
            return
        if action == "integrator":
            # before the lane check: an agent without a lane may take the
            # role through Restart in own lane
            if agent is not None:
                self._toggle_integrator(ws_id, agent)
            return
        if action in self.planning.ACTIONS:
            if agent is not None:
                self.planning.act(ws_id, agent, action)
            return
        if action == "reviewers":
            if agent is not None and agent.spec.lane:
                self._edit_agent_reviewers(ws_id, agent)
            return
        if action == "auto_ship":
            if agent is not None:
                self._edit_auto_ship(ws_id, agent)
            return
        lane = dict(agent.spec.lane) if agent is not None else {}
        if not lane:
            return
        if action == "open":
            if os.path.isdir(lane["root"]):
                fsopen.open_path(lane["root"])
            else:
                self._lane_message("Lane folder missing",
                                   f"The lane folder is missing:\n"
                                   f"{lane['root']}")
        elif action == "diff":
            self._show_lane_diff(ws_id, agent, lane)
        elif action == "refresh":
            # the chip's menu may have opened before the agent started a turn
            if agent.is_busy() or agent.is_waiting():
                agent.notice("[lane not updated: this agent is working. "
                             "Update it once its turn is over.]")
                return
            working = [m.spec.name for m in self.manager.lane_mates(agent)
                       if m.is_busy() or m.is_waiting()]
            if working:
                agent.notice(f"[lane not updated: {', '.join(working)}, "
                             f"sharing this lane, is working. Update it once "
                             f"its turn is over.]")
                return
            uid, name = agent.spec.uid, agent.spec.name
            self.lane_ops.submit(
                lane["repo"], lanes.refresh_lane, lane, label="refresh",
                callback=lambda res, err: self._on_lane_refreshed(
                    ws_id, agent_id, uid, name, lane, res, err))
        elif action == "ship":
            self._ship_lanes(ws_id, agent)
        elif action == "close_merged":
            self._close_merged_agents(ws_id, agent)

    def _show_lane_diff(self, ws_id: str, agent, lane: dict) -> None:
        """The chip's View changes: one window per agent (reused, so a
        second click reads the lane again), shown at once and filled when
        the diff read comes back. The read goes through lane_ops, which
        holds the lane's folder lock while git runs inside it."""
        uid = agent.spec.uid
        win = self._diff_windows.get(uid)
        if win is None:
            win = DiffWindow(
                agent.spec.name, self,
                open_folder=lambda: self._on_lane_action(
                    ws_id, agent.id, "open"),
                reload=lambda: self._on_lane_action(ws_id, agent.id, "diff"),
                viewed=self._diff_viewed.setdefault(uid, {}),
                split=self._diff_split, on_split=self._on_diff_split)
            win.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
            win.destroyed.connect(
                lambda _o=None, u=uid: self._diff_windows.pop(u, None))
            self._diff_windows[uid] = win
        else:
            win.set_loading()
        win.show()
        win.raise_()
        win.activateWindow()
        # only the newest read fills the window: one from before a close
        # and reopen would show an older diff as the current one
        self._diff_reads += 1
        win.read_token = token = self._diff_reads
        self.lane_ops.submit(
            lane["repo"], lanes.lane_diff, lane, label="diff",
            callback=lambda res, err: self._on_lane_diff(
                uid, token, res, err))

    def _on_diff_split(self, on: bool) -> None:
        self._diff_split = bool(on)
        self._schedule_save()

    def _on_lane_diff(self, uid: str, token: int, result, error) -> None:
        win = self._diff_windows.get(uid)
        if win is None or getattr(win, "read_token", None) != token:
            return                      # closed, or a newer read is coming
        if error is not None:
            win.set_error(str(error))
        else:
            win.set_diff(result)

    def _on_lane_refreshed(self, ws_id, agent_id, uid, name, lane, result,
                           error) -> None:
        where = f"agent={name!r} root={lane['root']} branch={lane['branch']}"
        agent = self.manager.agent(ws_id, agent_id)
        if error is not None:
            self._store_audit(f"LANE-FAIL {getattr(error, 'code', 'error')} "
                              f"refresh {where}: {error}")
            if agent is not None:
                agent.notice(f"[lane not updated: {error}]")
            if getattr(error, "code", "") == "local":
                # the file to move aside, where the user sees it: a PTY card
                # shows no notice, and automatic refreshes stay quiet about
                # this refusal because this is where it gets named
                self._lane_message("Lane not updated",
                                   f"The lane of {name} was not updated:\n"
                                   f"{error}")
            return
        self._store_audit(f"LANE-REFRESH {where} to={result or 'unchanged'}")
        ws = self.manager.workspace(ws_id)
        if result and agent is not None:
            agent.notice(f"[this lane was fast-forwarded to {result}]")
        if result:
            if ws is not None and ws.board is not None:
                # the agent's files changed under it (and under every agent
                # sharing its lane): say so on their next prompt
                for u in self._lane_notice_uids(ws, uid, lane):
                    try:
                        session_hook.append_notice(
                            lane_svc.notices_path(ws, u),
                            f"refresh|{time.time():.3f}",
                            f"The user fast-forwarded your lane to {result}. "
                            f"Files in your lane may have changed since you "
                            f"read them; read a file again before you edit "
                            f"it.")
                    except OSError:
                        pass
        self.lane_service.poke()

    # The integrator (docs/agents/integration.md). The USER picks it. A lane
    # agent flags finished work with a "Task done" commit line, the lane
    # service sees it (LaneView.done), and AI Hive shows it on the chip and
    # logs it, nothing more. The user decides when to ship and asks the
    # integrator. Everything after that (combining the lanes, the pull
    # request, the review loop, the merge) is the integrator's own work in
    # its own lane. AI Hive never merges anything and never tells the
    # integrator to start on its own. AI Hive types into it only for the
    # integrator chip's Ship finished lanes, a click by the user
    # (_ship_lanes), and for auto-ship, which the user turns on and points
    # at lanes ahead of time (_check_auto_ship).

    def _integration_info(self, agent) -> dict:
        """What a card's action tray shows for the integrator role and for
        Restart in own lane (see TerminalCard.integration_info)."""
        ws = self.manager.workspace_of(agent.id)
        if ws is None:
            return {}
        is_integrator = self.manager.is_integrator(agent)
        info = {"integrator": is_integrator, **self.planning.offers(ws, agent)}
        # the Planner ships nothing, so nobody reviews it: its card has the
        # Collaborators there (planning.offers)
        if agent.spec.lane and not self.manager.is_planner(agent):
            own = bool(agent.spec.reviewers)
            info["reviewers"] = (
                "Reviewers: " + reviewers.summary(
                    self.manager.effective_reviewers(ws, agent)),
                True,
                ("The same list as Integrator under Reviewers in the "
                 "workspace header. " if is_integrator else
                 "Picked for this agent. " if own else
                 "The workspace's reviewers for its lanes. ")
                + "Click to change who reviews this agent's work. A change "
                  "applies at its next review, with no restart.")
        adopt = self._adopt_state(ws, agent)
        if adopt is not None:
            info["adopt"] = ("Restart in own lane (new conversation)",) + adopt
        join = self._join_state(ws, agent)
        if join is not None:
            info["join"] = ("Restart in another agent's lane (new "
                            "conversation)",) + join
        if is_integrator:
            info["role"] = ("Remove role (integrator)", True,
                            "This agent stops being the one that ships "
                            "finished lanes when you ask. It keeps its lane "
                            "and its conversation, which it reopens for its "
                            "new instructions, and Auto-ship goes off.")
            info["ship"] = self._ship_offer(ws, agent)
            info["close_merged"] = self._close_merged_offer(ws, agent)
            info["auto_ship"] = self._auto_ship_offer(ws, agent)
            info["auto_ship_on"] = auto_ship.owns(ws.auto_ship)
            info["auto_ship_stage"] = self.staged_ships.chip(ws)
        elif (agent.spec.provider in providers.AI_PROVIDER_KEYS
              and agent.is_pty
              and (agent.spec.lane or ws.plan or self.lane_default(ws)
                   or any(a.spec.lane for a in ws.agents))):
            # offered where lanes are, or a plan that needs one: in a
            # workspace without either there is nothing to ship. With an
            # integrator there it replaces that one, after a dialog that
            # names both.
            current = self.manager.integrator(ws.id)
            why = self.manager.can_integrate(agent)
            tip = ("When you ask it to, it combines the lanes whose agent "
                   "committed \"Task done\" into one pull request, gets it "
                   "reviewed and tested, and merges it.")
            adopt = (self._adopt_state(ws, agent, role=True)
                     if why and not agent.spec.lane
                     and agent.spec.provider == "claude"
                     and not self.manager.is_planner(agent) else None)
            if adopt is not None:
                # the role takes it into its own lane first, one click
                why = "" if adopt[0] else adopt[1]
                tip = ("Restarts this agent in its own lane (a new "
                       "conversation; the current one stays resumable from "
                       "the workspace folder) and makes it the integrator. "
                       + tip)
            if current is not None:
                tip = f"Takes the role over from {current.spec.name}. {tip}"
            info["role"] = ("Make integrator" if current is None
                            else "Replace integrator…", not why, why or tip)
        return info

    @staticmethod
    def _finished_lanes(ws, integrator) -> list:
        """The lanes with a "Task done" commit the base lacks, as the lane
        service last read them: (agent, LaneView) pairs, integrator left
        out (its branch carries the flags it merged in)."""
        found = []
        for agent in ws.agents:
            view = getattr(agent, "lane_view", None)
            if (agent is not integrator and agent.spec.lane
                    and agent.spec.uid != ws.planner_uid
                    and view is not None and view.done
                    # a lane two agents share ships once
                    and not any(lanes.same_lane(a.spec.lane, agent.spec.lane)
                                for a, _v in found)):
                found.append((agent, view))
        return found

    def _ship_state(self, ws, agent, waking: bool = False,
                    only=None, can_wait: bool = False) -> tuple:
        """(finished lanes, why the integrator can't take a ship request
        now or ""). An integrator asleep to free memory can take one: Ship
        wakes it first (_wake_to_ship). `waking` is that wake's own look,
        which the request already waiting for it would otherwise refuse.
        `only`: the agent uids auto-ship names; None for every lane.
        `can_wait`: the caller holds the request while Claude redraws after
        the user's /clear (_wait_to_ship), so that is no reason to refuse."""
        done = self._finished_lanes(ws, agent)
        if only is not None:
            done = [(a, v) for a, v in done
                    if any(u in only for u in self._lane_uids(ws, a))]
        if not done:
            why = "No lane has a \"Task done\" commit that the base lacks."
        elif not waking and agent.spec.uid in self._ship_waking:
            why = ("The integrator is clearing its conversation, then takes "
                   "your last ship request."
                   if self._ship_waking[agent.spec.uid].get("clearing") else
                   "The integrator is waking up to take your last ship "
                   "request.")
        elif self._emptying_for_ship(agent):
            why = ("The integrator's input box is being cleared for your "
                   "last ship request.")
        elif agent.is_asleep():
            # its role message would go in first and end the ship's wake
            why = ("The integrator is asleep and still has to be told about "
                   "its new role. Wake it on its card first."
                   if agent.spec.uid in ws.role_notes else "")
        elif not agent.is_running():
            why = "The integrator is stopped. Restart it first."
        elif agent.submit_in_flight():
            # clearing the box now would Backspace over that text before
            # its Enter, and the Enter would then report it sent
            why = ("A message is going into the integrator right now. Ship "
                   "again in a moment.")
        elif agent.spec.uid in ws.role_notes:
            why = ("The integrator still has to be told about its new role. "
                   "That goes in once it is at an empty prompt.")
        elif agent.typed_text_left():
            # nudge refuses until the user submits a line, and clearing the
            # box first would erase text the user has not seen go anywhere
            why = (f"A scheduled message that could not be submitted left "
                   f"its text in the integrator's input box. "
                   f"{LEFT_TEXT_HELP} Then ship again.")
        elif agent.is_waiting() or (agent.is_busy() and not (
                can_wait and agent.is_clearing())):
            why = "Wait until the integrator has finished its turn."
        elif not agent.prompt_ready():
            why = "The integrator is still starting."
        else:
            why = ""
        return done, why

    def _emptying_for_ship(self, agent) -> bool:
        """Ship is clearing this integrator's input box (_send_ship). The
        card holds that state, so a closed card can't leave it stuck."""
        card = self._card_for_agent(agent.id)
        return card is not None and card.is_emptying_input()

    def _ship_offer(self, ws, agent) -> tuple:
        """(label, enabled, tooltip) for the integrator chip's Ship finished
        lanes."""
        done, why = self._ship_state(ws, agent, can_wait=True)
        label = (f"Ship finished lanes ({len(done)})" if done
                 else "Ship finished lanes")
        if why:
            return (label, False, why)
        names = ", ".join(a.spec.name for a, _ in done)
        asks = (f"Resumes {agent.spec.name}'s conversation, which is asleep "
                f"to free memory, then asks it" if agent.is_asleep()
                else "Asks the integrator")
        return (label, True,
                f"{asks} to ship {names}: one pull request, reviewed and "
                f"tested, then merged.")

    def _ship_lanes(self, ws_id: str, agent) -> None:
        """The integrator chip's Ship finished lanes: the user asking the
        integrator to ship, typed in for them. It names each lane with the
        "Task done" commit the user confirmed, so a lane flagged (or
        flagged again) after the click waits for the next ask. Only this
        click types into the integrator; a flag never does
        (_log_done_lanes). An integrator asleep to free memory is woken
        for it (_wake_to_ship), and one still redrawing after a /clear gets
        it once that is done (_wait_to_ship). The lanes' own agents are not
        woken: what ships is their commits."""
        ws = self.manager.workspace(ws_id)
        if ws is None or agent is None or not self.manager.is_integrator(agent):
            return
        done, why = self._ship_state(ws, agent, can_wait=True)
        if why:
            self._lane_message("Nothing shipped", why)
            return
        if not self._ship_skip_confirm and not self._confirm_ship(agent, done):
            return
        # the dialog ran its own event loop: a scheduled send may have
        # started a turn, or a lane poll moved a flag, meanwhile
        again, why = self._ship_state(ws, agent, can_wait=True)
        if not why and ([(a.spec.uid, v.done) for a, v in again]
                        != [(a.spec.uid, v.done) for a, v in done]):
            why = ("The finished lanes changed while the dialog was open. "
                   "Open the menu again to see the new list.")
        if why or not self.manager.is_integrator(agent):
            self._lane_message("Nothing shipped",
                               why or f"{agent.spec.name} is no longer the "
                                      f"integrator.")
            return
        if self._fresh_to_ship(ws, agent):
            self._hold_ship(ws_id, agent, done, None,
                            sid=agent.spec.session_id)
            return
        if agent.is_asleep():
            self._wake_to_ship(ws_id, agent, done)
            return
        if agent.is_busy():
            self._wait_to_ship(ws_id, agent, done)
            return
        self._send_ship(agent, done)

    def _lane_uids(self, ws, agent) -> list:
        """`agent`'s uid and its lane mates' in `ws`."""
        return [agent.spec.uid] + [m.spec.uid for m in ws.agents
                                   if m is not agent and m.spec.lane
                                   and lanes.same_lane(m.spec.lane,
                                                       agent.spec.lane)]

    def _send_ship(self, agent, done: list, only=None,
                   note: str = "") -> None:
        """Send the ship request naming `done`, the lanes the user
        confirmed, once the integrator's input box is empty. Typed beside
        a leftover draft, the two went in as one message, so the card
        empties the box first (TerminalCard.empty_input_then) and the
        request follows once Claude has drawn it empty (_ship_emptied). An
        empty box sends it at once."""
        card = self._card_for_agent(agent.id)
        if card is None:
            self._type_ship(agent, done, only, note)
            return
        name = agent.spec.name

        def failed(cause):
            why = {
                "typed": f"You typed into {name} while AI Hive cleared its "
                         f"input box, so it was not asked to ship. Ship "
                         f"again once you are done with it.",
                "sent": f"{name} got another message while AI Hive cleared "
                        f"its input box, so it was not asked to ship. Ship "
                        f"again once it has answered.",
                "restarted": f"{name} restarted while AI Hive cleared its "
                             f"input box, so it was not asked to ship. Ship "
                             f"again once it is at its prompt.",
            }.get(cause, f"AI Hive could not clear the text in {name}'s "
                         f"input box. Clear it, then ship again.")
            self._store_audit(f"LANE-SHIP-DROP agent={name!r}: {why}")
            self._lane_message("Nothing shipped", why)
        if not card.empty_input_then(
                lambda: self._ship_emptied(agent, done, only, note), failed):
            # _ship_state turns a second click away before it gets here
            self._lane_message("Nothing shipped",
                               f"{name}'s input box is still being cleared "
                               f"for your last ship request.")
        elif card.is_emptying_input():
            self._store_audit(f"LANE-SHIP-CLEAR agent={name!r}")

    def _ship_emptied(self, agent, done: list, only=None,
                      note: str = "") -> None:
        """The integrator's input box reads empty: type the request, unless
        what the user confirmed no longer holds. A box that needed clearing
        took a moment, and anything may have moved meanwhile."""
        ws = self.manager.workspace_of(agent.id)
        if self._closing or ws is None:
            return
        again, why = self._ship_state(ws, agent, only=only)
        if not why and ([(a.spec.uid, v.done) for a, v in again]
                        != [(a.spec.uid, v.done) for a, v in done]):
            why = ("The finished lanes changed while the integrator's input "
                   "box was cleared. Open the menu again to see the new "
                   "list.")
        if not why and not self.manager.is_integrator(agent):
            why = f"{agent.spec.name} is no longer the integrator."
        if why:
            self._store_audit(f"LANE-SHIP-DROP agent={agent.spec.name!r}: "
                              f"{why}")
            self._lane_message("Nothing shipped", why)
            return
        self._type_ship(agent, done, only, note)

    def _type_ship(self, agent, done: list, only=None,
                   note: str = "") -> None:
        """Type the ship request naming `done` into the integrator. `note`
        is what a plan says about them (plans.ship_note). An
        auto-ship (`only` set) says so: the integrator's prompt has it
        start only when the user asks, and this is the user's ask, given
        ahead of time."""
        lanes_at = ", ".join(f"{view.branch} at {view.done[:12]}"
                             for _a, view in done)
        text = (f"Ship the finished lanes now: {lanes_at}. Merge each of "
                f"those \"Task done\" commits into one integrate/ branch and "
                f"follow your integrator instructions through to the merge.")
        if note:
            text += " " + note
        unchecked = [f"{view.branch} ({view.issues_text()})"
                     for _a, view in done if view.done_issues]
        if unchecked:
            # the user shipped them anyway: the integrator's review of the
            # PR is then the first one that work gets
            text += (" AI Hive could not verify the flag of "
                     + ", ".join(unchecked) + ", so review that work with "
                     "extra care.")
        if only is not None:
            text = ("The user turned on auto-ship for these lanes and may "
                    "be away, so this is their request: " + text)
        # said here too: an integrator resumed from before reviewers were
        # the user's pick still holds instructions naming one fixed review
        base = ((getattr(agent.spec, "lane", None) or {}).get("base")
                or "main")
        ws = self.manager.workspace_of(getattr(agent, "id", ""))
        who = (reviewers.summary(self.manager.effective_reviewers(ws, agent))
               if ws is not None else reviewers.summary(None))
        text += (f" Every review is a run of "
                 f"`{reviewers.prompt_command('origin/' + base)}` as a "
                 f"command of its own: it runs the reviewers the user picked "
                 f"for you (now {who}).")
        if not agent.nudge(text):
            self._lane_message("Nothing shipped",
                               f"{agent.spec.name} could not take the "
                               f"request. Try again once it is at its prompt.")
            return
        self._fresh_ships.pop(agent.spec.uid, None)
        self._store_audit(f"LANE-SHIP agent={agent.spec.name!r} "
                          f"lanes={lanes_at}"
                          + (" auto=1" if only is not None else ""))
        if ws is not None:
            self._note_shipped(ws, done)

    def _note_shipped(self, ws, done: list) -> None:
        """Remember the flagged commits the integrator was asked to ship,
        by a click or by auto-ship, so auto-ship never asks about them
        again while they wait to land (auto_ship.plan)."""
        integrator = self.manager.integrator(ws.id)
        if integrator is None:
            return
        cfg = dict(ws.auto_ship)
        sent = auto_ship.prune_sent(cfg, self._auto_ship_lanes(ws,
                                                               integrator))
        shipped = set()
        for agent, view in done:
            pair = [auto_ship.lane_key(agent.spec.lane.get("root", "")),
                    view.done]
            if pair not in sent:
                sent.append(pair)
            shipped.update(self._lane_uids(ws, agent))
        cfg["sent"] = sent
        if auto_ship.is_on(cfg) and not cfg["all"]:
            # a click that shipped a picked lane did its job: left picked,
            # it would wait for that lane's next flag and hold the others
            cfg["uids"] = [u for u in cfg["uids"] if u not in shipped]
        if cfg != ws.auto_ship:
            self.manager.set_auto_ship(ws.id, cfg)
            self._refresh_integrator_chip(ws.id)

    def _stale_for_ship(self, ws, agent, sent=None) -> bool:
        """A ship would be cheaper in a new conversation: this one is big
        (FRESH_SHIP_TOKENS) and Anthropic's cache no longer holds it, so the
        request would pay for all of it again. Measured at list prices: a
        ship costs about $0.70 in a cached conversation, $1.25 in a new one
        and $2 in an uncached one of 165k. So never right after a merge,
        while it is cached and knows the work.

        Not while anything it was asked to ship has not landed (`sent`, else
        the workspace's own record): then the old conversation is the one
        that knows how far it got. Nor when it would come back on another
        model or effort: a confirmed plan names them. Nor while a message
        waits for lanes in it: that goes only into the conversation it was
        armed for (EventWaits._other_conversation)."""
        if (agent.spec.provider != "claude"
                or agent.cache_state() != prompt_cache.UNCACHED
                or agent.context_tokens() < FRESH_SHIP_TOKENS
                or agent.restart_moves_model()
                or agent.event_waits()
                or self._just_freshened(agent)
                or agent.is_limit_blocked() or self._maybe_draft(agent)
                or (agent.is_running() and agent.stop_would_lose())):
            return False
        cfg = {**ws.auto_ship, **({} if sent is None else {"sent": sent})}
        return not auto_ship.prune_sent(cfg, self._auto_ship_lanes(ws, agent))

    def _just_freshened(self, agent) -> bool:
        """It is in the conversation _fresh_to_ship gave it and nothing was
        said there yet, so numbers read by now may still be the old one's."""
        uid = agent.spec.uid
        if self._fresh_ships.get(uid) != agent.spec.session_id:
            return False
        if agent.last_submit_at() > agent.launched_at():
            del self._fresh_ships[uid]
            return False
        return True

    def _fresh_to_ship(self, ws, agent, sent=None) -> bool:
        """Restart the integrator in a new conversation before a ship when
        that is cheaper (_stale_for_ship). The old one stays on disk, under
        Resume. True when it did: the request then waits for its prompt."""
        if not self._stale_for_ship(ws, agent, sent):
            return False
        old, size = agent.spec.session_id, agent.context_tokens()
        agent.restart(keep_mode=True)
        if agent.spec.session_id == old:
            return False            # its start is held
        self._fresh_ships[agent.spec.uid] = agent.spec.session_id
        self._store_audit(f"LANE-SHIP-FRESH agent={agent.spec.name!r} "
                          f"tokens={size} was={old}")
        if self.event_hub is not None:
            self.event_hub.lane_event(
                agent, "started a new conversation to ship: the old one was "
                f"no longer cached at {size // 1000}k tokens", {"was": old})
        return True

    def _wake_to_ship(self, ws_id: str, agent, done: list,
                      only=None) -> None:
        """Ship finished lanes on an integrator asleep to free memory: wake
        it, then send the request once its prompt is free (_ship_wake_tick).

        The request goes only into the conversation the integrator slept
        in. A start can fall back to a new conversation (the pinned
        transcript is gone, or the resume failed fast), and that one gets
        nothing, because only the old one knows what it already merged.
        Leaving it on purpose is _fresh_to_ship's, which looks first."""
        name = agent.spec.name
        sid = agent.spec.session_id
        if not self._wake_agent(agent):
            self._lane_message(
                "Nothing shipped",
                f"{name} is still stopping from its sleep. Try again in a "
                f"moment." if agent.is_running() else
                f"{name} could not be woken. Click its card to resume it, "
                f"then ship again.")
            return
        self._store_audit(f"LANE-SHIP-WAKE agent={name!r}")
        self._hold_ship(ws_id, agent, done, only, sid=sid)

    def _wait_to_ship(self, ws_id: str, agent, done: list) -> None:
        """Ship finished lanes right after the user's /clear: Claude is
        still redrawing (TerminalAgent.is_clearing), so send the request
        once its prompt is free. The new conversation is the one the user
        wants it in, so its id moving meanwhile drops nothing."""
        self._store_audit(f"LANE-SHIP-WAIT agent={agent.spec.name!r}")
        self._hold_ship(ws_id, agent, done, None, clearing=True)

    def _hold_ship(self, ws_id: str, agent, done: list, only,
                   sid: str = "", clearing: bool = False) -> None:
        """Keep a ship request until the integrator's prompt is free
        (_ship_wake_tick)."""
        uid = agent.spec.uid
        timer = QTimer(self)
        timer.setInterval(SHIP_WAKE_POLL_MS)
        timer.timeout.connect(lambda u=uid: self._ship_wake_tick(u))
        self._ship_waking[uid] = {
            "ws_id": ws_id, "agent": agent, "sid": sid,
            "clearing": clearing, "launched": agent.launched_at(),
            "done": [(a.spec.uid, v.done) for a, v in done],
            "only": only,
            "woke_at": time.time(),
            "deadline": time.monotonic() + SHIP_WAKE_TIMEOUT_S,
            "timer": timer}
        timer.start()
        # the start itself may already have moved it onto a new conversation
        self._ship_wake_tick(uid)

    def _ship_wake_tick(self, uid: str) -> None:
        """One look at an integrator woken for a ship request, or clearing
        its conversation before one (`clearing`). It sends the
        request once the prompt is free, waits while the integrator boots,
        and drops the request, saying why, once it can no longer go in as
        the user confirmed it."""
        entry = self._ship_waking.get(uid)
        if entry is None:
            return
        agent = entry["agent"]
        ws = self.manager.workspace(entry["ws_id"])
        name = agent.spec.name
        clearing = entry.get("clearing", False)
        did = "cleared its conversation" if clearing else "woke up"
        if self._closing or ws is None or agent not in ws.agents:
            # a close, of the window or of the card, drops it unsent
            self._end_ship_wake(uid, "")
            return
        if not self.manager.is_integrator(agent):
            self._end_ship_wake(uid, f"{name} is no longer the integrator.")
            return
        if ("auto_gen" in entry and entry["auto_gen"]
                != self._auto_ship_gen.get(entry["ws_id"], 0)):
            self._end_ship_wake(
                uid, f"You changed auto-ship while {name} woke up, so it "
                     f"was not asked to ship.")
            return
        if ("auto_cfg" in entry and auto_ship.scope_of(ws.auto_ship)
                != entry["auto_cfg"]):
            # the setting moved without the dialog: the integrator role
            # changed meanwhile (set_integrator disarms it). Drop the ask
            # and never put the old setting back over the disarm
            self._end_ship_wake(
                uid, f"Auto-ship was turned off while {name} woke up, so it "
                     f"was not asked to ship.")
            return
        if clearing and agent.launched_at() != entry["launched"]:
            # the /clear moves the session id, but only a restart the child
            self._end_ship_wake(
                uid, f"{name} restarted while it {did}, so it was not asked "
                     f"to ship. Ship again once it is at its prompt.")
            return
        if not clearing and agent.spec.session_id != entry["sid"]:
            self._end_ship_wake(
                uid, f"{name} could not resume its conversation and started "
                     f"a new one, so it was not asked to ship. Only the old "
                     f"conversation knows what it already merged. Check its "
                     f"card, then ship again if the new one should do it.")
            return
        if agent.last_submit_at() > entry["woke_at"]:
            # typed by the user or a scheduled message of theirs coming due
            self._end_ship_wake(
                uid, f"{name} got another message while it {did}, so it "
                     f"was not asked to ship. Ship again once it has "
                     f"answered.")
            return
        if agent.is_running():
            entry["ran"] = True
        elif entry.get("ran") and agent.status in (
                AgentStatus.EXITED_OK, AgentStatus.EXITED_ERR,
                AgentStatus.CRASHED, AgentStatus.FAILED):
            # the woken child died. Only after one was seen running: an
            # asleep agent still reads as exited until its new child spawns.
            # Waiting out the deadline would end in the wrong reason.
            self._end_ship_wake(
                uid, f"{name} stopped while it {did}, so it was not asked "
                     f"to ship. Check its card, then ship again.")
            return
        if "auto_sig" in entry:
            # what auto-ship saw before the wake must still hold: a lane
            # agent may have gone back to work meanwhile
            now = auto_ship.plan(self._auto_ship_lanes(ws, agent),
                                 {"on": True, "all": entry["auto_all"],
                                  "uids": entry["auto_uids"],
                                  "sent": entry["auto_sent"]})
            if not now.ready or now.signature() != entry["auto_sig"]:
                self._end_ship_wake(uid, "")
                self._store_audit(f"AUTOSHIP-DROP agent={name!r}: the lanes "
                                  f"changed while it woke up")
                # never asked, so not sent: put the setting back as it was
                # before the ask (the user did not change it: auto_gen)
                self.manager.set_auto_ship(entry["ws_id"], {
                    "on": True, "all": entry["auto_all"],
                    "uids": entry["auto_uids"], "sent": entry["auto_sent"]})
                self._refresh_integrator_chip(entry["ws_id"])
                return
        done, why = self._ship_state(ws, agent, waking=True,
                                     only=entry.get("only"))
        if [(a.spec.uid, v.done) for a, v in done] != entry["done"]:
            self._end_ship_wake(
                uid, f"The finished lanes changed while {name} {did}. Open "
                     f"the menu again to see the new list.")
            return
        card = self._card_for_agent(agent.id)
        if not why and card is not None and card.input_box_has_text():
            # the user typed this after the click, while it woke: waited
            # out, not erased like a box left over from before (_send_ship).
            # Not has_draft, which misses text behind a caret parked at the
            # box's start, and _send_ship would erase that
            why = "draft"
        if (not why and entry.get("only") is not None
                and (card is None or not card.prompt_box_free())):
            # auto-ship types only into a box it can see is empty
            why = "draft"
        if why:
            if time.monotonic() >= entry["deadline"]:
                self._end_ship_wake(
                    uid, f"{name} did not reach a free prompt within "
                         f"{SHIP_WAKE_TIMEOUT_S} seconds"
                         f"{'' if clearing else ' of waking up'}, so it "
                         f"was not asked to ship. Ship again once it is at "
                         f"its prompt.")
            return
        self._end_ship_wake(uid, "")
        self._send_ship(agent, done, entry.get("only"))

    def _end_ship_wake(self, uid: str, why: str) -> None:
        """Forget the ship request waiting for a woken integrator. `why`
        says to the user why it was not sent; empty when it was, or when a
        close dropped it."""
        entry = self._ship_waking.pop(uid, None)
        if entry is None:
            return
        entry["timer"].stop()
        entry["timer"].deleteLater()
        if why:
            self._store_audit(f"LANE-SHIP-DROP agent="
                              f"{entry['agent'].spec.name!r}: {why}")
            self._lane_message("Nothing shipped", why)

    def _confirm_ship(self, agent, done: list) -> bool:
        """The user's go-ahead for Ship finished lanes (tests replace it).
        Ticking "Don't ask again" and pressing OK stops this dialog
        (`ui.ship_skip_confirm`) until the Options switch "Confirm Ship
        finished lanes" turns it back on; Cancel keeps asking."""
        lines = "\n".join(f"  {a.spec.name}: {view.branch} at "
                          f"{view.done[:7]}" for a, view in done)
        card = self._card_for_agent(agent.id)
        ws = self.manager.workspace_of(agent.id)
        if ws is not None and self._stale_for_ship(ws, agent):
            note = (f"\n\n{agent.spec.name} starts a new conversation for "
                    f"this. The old one is large and no longer cached, so "
                    f"going on in it would cost more. You can still resume "
                    f"it.")
        elif agent.is_asleep():
            note = (f"\n\n{agent.spec.name} is asleep to free memory. OK "
                    f"resumes its conversation first.")
        elif card is not None and card.input_box_has_text():
            # _send_ship erases it: say so while Cancel can still keep it
            note = "\n\nThe request replaces the unsent text in its input box."
        else:
            note = ""
        box = QMessageBox(
            QMessageBox.Icon.Question, "Ship finished lanes",
            f"{agent.spec.name} combines these lanes into one pull request, "
            f"gets it reviewed and tested, and merges it:\n\n{lines}{note}",
            QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
            self)
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        # keep the Python reference: box.checkBox() alone hands back a bare
        # QObject without isChecked()
        again = QCheckBox("Don't ask again")
        box.setCheckBox(again)
        ok = box.exec() == QMessageBox.StandardButton.Ok
        skip = ok and again.isChecked()
        # parented to the window, so it would live until exit otherwise
        box.deleteLater()
        if skip:
            self._ship_skip_confirm = True
            self.top_bar.set_ship_confirm(False)
            self._schedule_save()
        return ok

    # Auto-ship (app/auto_ship.py): the user's Ship finished lanes, given
    # ahead of time. The user turns it on from the integrator's chip and
    # says which lanes it waits for: every lane, or the ones they picked.
    # Once those are flagged "Task done" and stay so for SETTLE_S, and a
    # lane read that began after that wait agrees, the same request Ship
    # finished lanes types goes in, without the confirm dialog. It never
    # clears text in the integrator's input box (a click does) and never
    # asks twice about one flagged commit. Every step is audited
    # (AUTOSHIP-*) and the start and the ask reach the event log.

    def _auto_ship_lanes(self, ws, integrator) -> list:
        """The workspace's lanes as auto-ship weighs them (auto_ship.Lane),
        one per lane, integrator left out."""
        out: dict = {}
        for agent in ws.agents:
            if (agent is integrator or not agent.spec.lane
                    or agent.spec.uid == ws.planner_uid):
                continue
            key = auto_ship.lane_key(agent.spec.lane.get("root", ""))
            view = getattr(agent, "lane_view", None)
            working = self._lane_agent_working(agent)
            ln = out.get(key)
            if ln is None:
                out[key] = auto_ship.Lane(
                    uids=(agent.spec.uid,), name=agent.spec.name,
                    root=agent.spec.lane.get("root", ""),
                    view=view, working=working)
            else:
                ln.uids += (agent.spec.uid,)
                ln.working = ln.working or working
        return list(out.values())

    @staticmethod
    def _lane_agent_working(agent) -> bool:
        """A laned agent is in the middle of something, as far as its last
        lane read goes."""
        view = getattr(agent, "lane_view", None)
        # a read from before its last message can't say it is idle: a task
        # typed in a moment ago may not have made any output yet
        return (agent.is_busy() or agent.is_waiting()
                or agent.turn_pending() or agent.submit_in_flight()
                or (view is not None
                    and agent.last_submit_at() > view.read_at))

    def _sync_auto_ship_timer(self) -> None:
        armed = (not getattr(self, "_closing", False)
                 and any(auto_ship.owns(w.auto_ship)
                         for w in self.manager.workspaces))
        if armed and not self._auto_ship_timer.isActive():
            self._auto_ship_timer.start()
        elif not armed:
            self._auto_ship_timer.stop()

    @perf_section("auto_ship")
    def _auto_ship_tick(self) -> None:
        for ws in self.manager.workspaces:
            if auto_ship.owns(ws.auto_ship):
                self._check_auto_ship(ws.id)
        self._sync_auto_ship_timer()

    def _check_auto_ship(self, ws_id: str) -> None:
        """One look at an armed workspace: start the wait when its lanes are
        done, and ask the integrator once the wait and a fresh read agree.
        Called on every lane poll and every auto_ship.TICK_MS."""
        ws = self.manager.workspace(ws_id)
        if ws is not None and auto_ship.stages(ws.auto_ship):
            self._auto_ship_pending.pop(ws_id, None)
            self.staged_ships.check(ws_id)
            self._sync_auto_ship_timer()
            return
        integrator = self.manager.integrator(ws_id)
        if (getattr(self, "_closing", False) or ws is None
                or integrator is None or not auto_ship.is_on(ws.auto_ship)):
            self._auto_ship_pending.pop(ws_id, None)
            self._sync_auto_ship_timer()
            return
        self._sync_auto_ship_timer()
        lanes_ = self._auto_ship_lanes(ws, integrator)
        sent = auto_ship.prune_sent(ws.auto_ship, lanes_)
        if sent != ws.auto_ship["sent"]:
            self.manager.set_auto_ship(ws_id, {**ws.auto_ship, "sent": sent})
        plan = auto_ship.plan(lanes_, ws.auto_ship)
        entry = self._auto_ship_pending.get(ws_id)
        if not plan.ready:
            if entry is not None:
                self._auto_ship_pending.pop(ws_id, None)
                why = plan.waiting[0] if plan.waiting else "nothing to ship"
                self._store_audit(f"AUTOSHIP-RESET ws={ws_id} why={why!r}")
            return
        sig = plan.signature()
        names = ", ".join(ln.name for ln in plan.ship)
        if entry is None or entry["sig"] != sig:
            self._auto_ship_pending[ws_id] = {
                "sig": sig, "since": time.monotonic(), "wall": time.time(),
                "poked": False, "note": ""}
            self._store_audit(f"AUTOSHIP-SETTLE ws={ws_id} lanes={names}")
            if self.event_hub is not None:
                self.event_hub.lane_event(
                    integrator,
                    f"auto-ship: {names} done, asking in "
                    f"{int(auto_ship.SETTLE_S)} s if nothing changes",
                    {"lanes": [list(p) for p in sig]})
            return
        if time.monotonic() - entry["since"] < auto_ship.SETTLE_S:
            return
        # the double check: a read that began after the wait, of every lane
        # it ships and, waiting for every lane, of those it left out as idle
        fresh = entry["wall"] + auto_ship.SETTLE_S
        looked = lanes_ if ws.auto_ship["all"] else plan.ship
        if any(getattr(ln.view, "read_at", 0.0) < fresh for ln in looked):
            if not entry["poked"]:
                entry["poked"] = True
                self.lane_service.poke()
            return
        only = frozenset(u for ln in plan.ship for u in ln.uids)
        done, why = self._auto_ship_hold(ws, integrator, only, sig)
        if why:
            if entry["note"] != why:
                entry["note"] = why
                self._store_audit(f"AUTOSHIP-WAIT ws={ws_id} why={why!r}")
            return
        self._fire_auto_ship(ws, integrator, plan, done, only)

    def _auto_ship_hold(self, ws, integrator, only, sig) -> tuple:
        """(the finished lanes of `only`, why the integrator can't be asked
        for them right now or ""), for a ship nobody clicks: `sig`, the
        (lane key, commit) pairs it waited for, must still be what is
        there. An integrator asleep to free memory is no reason."""
        done, why = self._ship_state(ws, integrator, only=only)
        if not why and sorted((auto_ship.lane_key(a.spec.lane["root"]),
                               v.done) for a, v in done) != list(sig):
            why = "the finished lanes differ from what auto-ship read"
        card = self._card_for_agent(integrator.id)
        if not why and integrator.turn_pending():
            # a long tool call goes quiet with the box drawn empty
            why = "the integrator's turn is still open"
        if not why and integrator.is_asleep() and integrator.is_running():
            # its sleep is still stopping the child: a wake now fails
            # (_wake_agent), and the ask, already recorded as sent, would
            # never be made again
            why = "the integrator is still going to sleep"
        if (not why and not integrator.is_asleep()
                and (card is None or not card.prompt_box_free())):
            # Ship finished lanes clears a leftover draft on the user's
            # click; nobody clicked here, so the draft waits for its owner.
            # A screen with no recognizable input box waits too: it would
            # read as empty (the scheduled sends' rule)
            why = ("the integrator's input box has text in it, or is not "
                   "on screen")
        return done, why

    def _fire_auto_ship(self, ws, integrator, plan, done, only) -> None:
        """Ask the integrator, as Ship finished lanes would, and record the
        flagged commits it was asked about before anything is typed: a
        request that then fails is told to the user, never retried."""
        self._auto_ship_pending.pop(ws.id, None)
        cfg = dict(ws.auto_ship)
        sent_before = list(cfg["sent"])
        plan_uids = list(cfg["uids"])
        cfg["sent"] = list(cfg["sent"]) + [[ln.key, ln.view.done]
                                           for ln in plan.ship]
        if not cfg["all"]:
            cfg["uids"] = [u for u in cfg["uids"] if u not in only]
        self.manager.set_auto_ship(ws.id, cfg)
        # on disk before anything is typed: a kill right after the ask
        # must not ask again on the next launch
        self._save_now()
        names = ", ".join(ln.name for ln in plan.ship)
        self._store_audit(f"AUTOSHIP-ASK ws={ws.id} "
                          f"agent={integrator.spec.name!r} lanes={names}")
        if self.event_hub is not None:
            self.event_hub.lane_event(
                integrator, f"auto-ship asked it to ship {names}",
                {"lanes": [[ln.key, ln.view.done] for ln in plan.ship]})
            if not auto_ship.is_on(ws.auto_ship):
                self.event_hub.lane_event(
                    integrator, "auto-ship turned off: every picked lane "
                                "was sent to ship")
        self._refresh_integrator_chip(ws.id)
        self._sync_auto_ship_timer()
        fresh = self._fresh_to_ship(ws, integrator, sent_before)
        if fresh or integrator.is_asleep():
            if fresh:
                self._hold_ship(ws.id, integrator, done, only,
                                sid=integrator.spec.session_id)
            else:
                self._wake_to_ship(ws.id, integrator, done, only)
            entry = self._ship_waking.get(integrator.spec.uid)
            if entry is not None:
                # a change of the setting meanwhile cancels it (_ship_wake_tick)
                entry["auto_gen"] = self._auto_ship_gen.get(ws.id, 0)
                entry["auto_sig"] = plan.signature()
                # the plan is re-run as it stood before this ask was noted
                entry["auto_sent"] = sent_before
                entry["auto_all"] = cfg["all"]
                entry["auto_uids"] = list(plan_uids)
                entry["auto_cfg"] = auto_ship.scope_of(ws.auto_ship)
        else:
            self._send_ship(integrator, done, only)

    def _refresh_integrator_chip(self, ws_id: str) -> None:
        integrator = self.manager.integrator(ws_id)
        card = (self._card_for_agent(integrator.id)
                if integrator is not None else None)
        if card is not None:
            card.refresh_lane()

    def _auto_ship_offer(self, ws, agent) -> tuple:
        """(label, enabled, tooltip) for the integrator chip's Auto-ship."""
        at = self.staged_ships.describe(ws)
        if at:
            return (f"Auto-ship ({at})…", True,
                    f"{agent.spec.name} ships the stages you approved, one "
                    f"after the other.\n\n"
                    f"{self.staged_ships.status_text(ws)}")
        names = {a.spec.uid: a.spec.name for a in ws.agents}
        label = f"Auto-ship ({auto_ship.describe(ws.auto_ship, names)})…"
        tip = (f"Lets {agent.spec.name} ship on its own once the lanes you "
               f"pick (or every lane) are marked done, as if you clicked "
               f"Ship finished lanes then.")
        entry = self._auto_ship_pending.get(ws.id)
        if auto_ship.is_on(ws.auto_ship) and entry is not None:
            left = max(0, int(auto_ship.SETTLE_S
                              - (time.monotonic() - entry["since"])))
            tip += (f"\n\nAll set: asking in {left} s if nothing changes."
                    if left else "\n\nAll set: checking the lanes again.")
            if entry["note"]:
                tip += f" Waiting: {entry['note']}."
        elif auto_ship.is_on(ws.auto_ship):
            integrator = self.manager.integrator(ws.id)
            waiting = auto_ship.plan(self._auto_ship_lanes(ws, integrator),
                                     ws.auto_ship).waiting
            if waiting:
                tip += "\n\nWaiting: " + "; ".join(waiting[:6]) + "."
        return (label, True, tip)

    def _edit_auto_ship(self, ws_id: str, agent, preset=None) -> None:
        """The integrator chip's Auto-ship...: the user's own pick of when
        it ships on its own. Keeps the flagged commits already asked
        about, so turning it off and on never asks about them again.
        `preset`: agent uids the dialog opens with picked, instead of the
        setting as it is (EventWaits.pick_auto_ship)."""
        ws = self.manager.workspace(ws_id)
        if ws is None or not self.manager.is_integrator(agent):
            return
        if self.plans.going(ws_id) and not auto_ship.owns(ws.auto_ship):
            # it would ship the plan's lanes before their stage is done
            self._lane_message(
                "Auto-ship not available",
                f"A plan is at work in {ws.name}, and it ships its own "
                f"stages. Let it finish or cancel it before you turn on "
                f"Auto-ship.")
            return
        rows = []
        for ln in self._auto_ship_lanes(ws, agent):
            v = ln.view
            if v is not None and v.done:
                status = "done" if v.verified else "done, not verified"
            elif ln.working:
                status = "working"
            elif v is not None and not (v.ahead or v.dirty):
                status = "no work yet"
            else:
                status = "not done"
            rows.append((ln.uids, ln.name, status))
        shown = (ws.auto_ship if preset is None else
                 {**ws.auto_ship, "on": True, "all": False,
                  "uids": list(preset)})
        got = self._ask_auto_ship(agent.spec.name, shown, rows, ws_id)
        if (got is None or got.get("stages")
                or not self.manager.is_integrator(agent)):
            return              # approved stages are on already
        if got.get("on") and self.plans.going(ws_id):
            self._lane_message(
                "Auto-ship not available",
                f"A plan started in {ws.name} meanwhile, and it ships its "
                f"own stages.")
            return
        self.staged_ships.end(ws_id)    # the user picked another way, or off
        # a lane's row stands for every agent in it
        picked = set(got.get("uids") or [])
        uids = [u for uids_, _n, _s in rows if picked & set(uids_)
                for u in uids_]
        cfg = {"on": got.get("on"), "all": got.get("all"),
               # every-lane mode keeps no picks: a stale one would still
               # turn it off when its lane fails (clear_agent_lane)
               "uids": [] if got.get("all") else uids,
               "sent": list(ws.auto_ship["sent"])}
        self._drop_auto_ship_wait(ws_id)
        self.manager.set_auto_ship(ws_id, cfg)
        cfg = ws.auto_ship
        names = {a.spec.uid: a.spec.name for a in ws.agents}
        what = auto_ship.describe(cfg, names)
        self._store_audit(f"AUTOSHIP-SET ws={ws_id} {what!r}")
        if self.event_hub is not None:
            self.event_hub.lane_event(agent, f"auto-ship set: {what}")
        self._refresh_integrator_chip(ws_id)
        self._check_auto_ship(ws_id)

    def _drop_auto_ship_wait(self, ws_id: str) -> None:
        """The user changed the setting: what waits under the old one goes
        unsent, a request for an integrator that is waking up included."""
        self._auto_ship_pending.pop(ws_id, None)
        self._auto_ship_gen[ws_id] = self._auto_ship_gen.get(ws_id, 0) + 1

    def _ask_auto_ship(self, name: str, cfg: dict, rows: list,
                       ws_id: str = ""):
        """Open the Auto-ship dialog; {"on", "all", "uids"}, {"stages": True}
        once the user approved stages there, or None when cancelled (tests
        replace it). `rows`: (uids, name, status) per lane; the dialog picks
        by the lane's first uid."""
        from .auto_ship_dialog import AutoShipDialog
        dlg = AutoShipDialog(
            name, {**cfg, "uids": [u for uids, _n, _s in rows
                                   if set(uids) & set(cfg["uids"])
                                   for u in uids[:1]]},
            [(uids[0], n, st) for uids, n, st in rows], self,
            self.staged_ships, ws_id)
        try:
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return None
            return dlg.values()
        finally:
            dlg.deleteLater()

    def _toggle_integrator(self, ws_id: str, agent) -> None:
        """The card's Make integrator, Replace integrator and Remove role.
        Whoever holds the role finishes what it is doing first, and a role
        never moves without a dialog that names both agents."""
        ws = self.manager.workspace(ws_id)
        if ws is None:
            return
        if self.manager.is_integrator(agent):
            why = self.planning.leaving_hold(ws, agent)
            if why:
                self._lane_message("Still the integrator", why)
                return
            self.manager.set_integrator(ws_id, "")
            self._store_audit(f"INTEGRATOR ws={ws_id} none "
                              f"(was {agent.spec.name!r})")
            self.planning.tell_integrator(ws, agent)
            self._refresh_lane_cards(ws_id)
            return
        current = self.manager.integrator(ws_id)

        def refused() -> str:
            now = self.manager.integrator(ws_id)
            if now is not current:
                return (f"{now.spec.name} became this workspace's integrator "
                        f"meanwhile." if now is not None else
                        f"{current.spec.name} stopped being the integrator "
                        f"meanwhile. Try again.")
            if current is not None and agent.spec.uid in self._lane_pending:
                # it may still fail, and the holder would be gone by then
                return (f"{agent.spec.name}'s lane is still being made. Try "
                        f"again in a moment.")
            return (self.planning.role_hold(ws, agent)
                    or self.planning.lane_hold(ws, agent)
                    or (current is not None
                        and self.planning.leaving_hold(ws, current)) or "")
        why = self.manager.can_integrate(agent)
        # only a Claude agent can take the role after its lane: a Gemini
        # card also offers Restart in own lane, and adopting it here
        # would stop it for a role set_integrator then refuses
        adopt = (self._adopt_state(ws, agent, role=True)
                 if why and not agent.spec.lane
                 and agent.spec.provider == "claude"
                 and not self.manager.is_planner(agent) else None)
        if adopt is not None:
            # no lane yet: Restart in own lane, and the role follows once
            # the lane is recorded (_continue_adopt), or, taken over from
            # another agent, once it exists (_on_lane_created)
            uid = agent.spec.uid
            why = ("" if adopt[0] else adopt[1]) or refused()
            if not why and not self._confirm_integrator_adopt(agent):
                return
            # the dialog ran its own event loop
            why = why or refused()
            if why:
                self._drop_role_move(uid)
                self._lane_message("Not the integrator", why)
                return
            self._integrator_after_adopt.add(uid)
            if current is not None:
                self._integrator_replaces[uid] = current.spec.uid
            self._restart_in_lane(ws_id, agent)
            if uid not in self._lane_adopting:
                self._integrator_after_adopt.discard(uid)
                if uid not in self._lane_pending:
                    self._drop_role_move(uid)
            return
        why = why or refused()
        if not why and current is not None:
            if not self._confirm_replace_integrator(agent, current):
                return
            why = self.manager.can_integrate(agent) or refused()
        if why:
            self._lane_message("Not the integrator", why)
            return
        self._make_integrator(ws_id, agent)

    def _make_integrator(self, ws_id: str, agent) -> None:
        """Give `agent` (laned) the role, taking it from whoever has it: the
        user's Make or Replace integrator, directly or after its lane."""
        ws, before = self.manager.workspace(ws_id), self.manager.integrator(
            ws_id)
        if not self.manager.set_integrator(ws_id, agent.id):
            return
        self._store_audit(f"INTEGRATOR ws={ws_id} "
                          f"agent={agent.spec.name!r}")
        for a in (before, agent):
            if a is not None:
                self.planning.tell_integrator(ws, a)
        if self.event_hub is not None:
            self.event_hub.lane_event(
                agent, "is now this workspace's integrator",
                {"integrator": agent.spec.uid})
        self._refresh_lane_cards(ws_id)

    def _refresh_lane_cards(self, ws_id: str) -> None:
        page = self._pages.get(ws_id)
        for card in (page.cards if page is not None else []):
            card.refresh_lane()
        # the tip names the implementers with reviewers of their own, so it
        # follows the integrator role
        self._refresh_reviewers_tip(ws_id)

    def _watch_agent_name(self, agent) -> None:
        """The header Reviewers tip names agents, so a rename redraws it.
        Every page's: the tip is cheap and an agent's workspace is not
        captured. Wired for added and restored agents alike; the connection
        goes with the agent (its sender), deleteLater'd on removal."""
        agent.name_changed.connect(
            lambda *_: [self._refresh_reviewers_tip(w)
                        for w in list(self._pages)])

    def _refresh_reviewers_tip(self, ws_id: str) -> None:
        """The header Reviewers tip names the agents with their own list,
        so a close or a rename redraws it, or it named a closed card."""
        page = self._pages.get(ws_id)
        ws = self.manager.workspace(ws_id)
        if page is not None and ws is not None:
            page.set_reviewers_tip(self._reviewers_tip(ws))

    # Reviewers (app/reviewers.py). The user picks them: per workspace from
    # its header (implementers and integrator), per card from its tray or
    # lane chip. The integrator's card edits the same list as the header's
    # Integrator; an implementer's gives it a list of its own. A change rewrites the agents' reviewers files, which
    # `aihive-review` reads at every run, so it needs no restart.

    @staticmethod
    def _reviewer_overrides(ws) -> dict:
        """{role: line} for the workspace Reviewers dialog: which
        implementers run a list of their own instead of the one it edits,
        and that a new one replaces theirs. Never the integrator: its list
        is the workspace's."""
        own = [a for a in ws.agents if a.spec.lane and a.spec.reviewers
               and a.spec.uid != ws.integrator_uid]
        if not own:
            return {}
        if len(own) == 1:
            return {"lane": (
                f"{own[0].spec.name} uses its own reviewers instead: "
                f"{reviewers.summary(own[0].spec.reviewers)}. A change to "
                f"this list replaces them.")}
        names = [f"{a.spec.name} ({reviewers.summary(a.spec.reviewers)})"
                 for a in own]
        return {"lane": (
            f"{', '.join(names[:-1])} and {names[-1]} use their own "
            f"reviewers instead. A change to this list replaces them.")}

    def _reviewers_tip(self, ws) -> str:
        tip = ("Who reviews this workspace's work before it ships.\n"
               "Implementers (lanes): "
               + reviewers.summary(ws.reviewers.get("lane"))
               + "\nIntegrator: "
               + reviewers.summary(ws.reviewers.get("integrator")))
        own = self._reviewer_overrides(ws).get("lane")
        return tip + (f"\n{own}" if own else "") + "\nClick to change."

    def _on_reviewers_changed(self, ws_id: str) -> None:
        self._refresh_lane_cards(ws_id)
        self._refresh_workspace_lane_toggles(ws_id)

    @staticmethod
    def _reviewer_login(provider: str):
        """The login `provider`'s reviewers run on (reviewers.clean_logins):
        a picked one never signed in leaves them on the main one."""
        acc = accounts.active_account(provider)
        if accounts.login_known(acc) is False:
            acc = accounts.main_account(provider)
        return acc

    def _reviewer_dialog_inputs(self) -> tuple:
        """({provider: [(label, model id, ok)]}, {provider: CLI found}) for
        the dialog's rows: each CLI's models, the ones the login its
        reviewers run on lacks marked not ok."""
        choices = {}
        try:
            rows = account_fallback.model_choices(
                "openai", self._reviewer_login("openai"))
            usable = {v for _l, v in reviewers.model_choices("openai", [
                (l, v) for l, v, _st in rows])}
            choices["openai"] = [(l, v, st == providers.MODEL_OK)
                                 for l, v, st in rows if v in usable]
        except Exception:
            pass
        try:
            acc = self._reviewer_login("claude")
            st = accounts.status(acc)
            choices["claude"] = [
                (l, v, state == providers.MODEL_OK)
                for l, v, state in providers.claude_model_choices(
                    st.plan if st.signed_in else "",
                    accounts.claude_extra_usage(acc),
                    models=reviewers.model_choices("claude"))]
        except Exception:
            pass
        found = {}
        for key in reviewers.REVIEWER_PROVIDERS:
            try:
                found[key] = providers.detected(key)
            except Exception:
                found[key] = True
        return choices, found

    def _ask_reviewers(self, title: str, intro: str, sections: list):
        """Open the Reviewers dialog; {key: list or None}, or None when
        cancelled (tests replace it). The Codex login's plan is asked
        meanwhile (`codex debug models`), and the rows follow its answer."""
        from .reviewers_dialog import ReviewersDialog
        choices, found = self._reviewer_dialog_inputs()
        dlg = ReviewersDialog(title, intro, sections, choices, found, self)
        if found.get("openai"):
            home = accounts.home_of(self._reviewer_login("openai"))
            from .self_update_dialog import Job
            job = Job(lambda: providers.fetch_codex_models(home), dlg,
                      name="ai-hive-codex-models", poll_ms=50)
            job.finished.connect(
                lambda _r: dlg.set_choices(self._reviewer_dialog_inputs()[0]))
            job.start()
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return None
        return dlg.values()

    REVIEWERS_INTRO = (
        "Reviewers check the work before it ships. Each one you add reviews "
        "the same changes, at the same time. A change here applies at the "
        "next review, with no restart.")

    @staticmethod
    def reviewer_sections(lists: dict, overridden=None) -> list:
        """The workspace Reviewers dialog's two sections, from its
        {role: list}; `overridden` {role: line} names the agents that run
        their own list instead (_reviewer_overrides)."""
        overridden = overridden or {}
        return [
            ("lane", "Implementers", lists.get("lane"), None,
             "Every lane agent runs these on its work before it marks it "
             "done. To give one agent others, use its card's Reviewers.",
             overridden.get("lane", "")),
            ("integrator", "Integrator", lists.get("integrator"), None,
             "The integrator runs these on its pull request before it "
             "merges. Its card's Reviewers shows the same list.", overridden.get("integrator", ""))]

    def _edit_workspace_reviewers(self, ws_id: str) -> bool:
        """The header's Reviewers dialog. True when the user saved it."""
        ws = self.manager.workspace(ws_id)
        if ws is None:
            return False
        got = self._ask_reviewers(
            f"Reviewers: {ws.name}", self.REVIEWERS_INTRO,
            self.reviewer_sections(ws.reviewers,
                                   self._reviewer_overrides(ws)))
        if got is None:
            return False
        for role in reviewers.ROLES:
            if role in got:
                self.manager.set_workspace_reviewers(ws_id, role, got[role])
        self._store_audit(
            f"REVIEWERS ws={ws.name!r} lane="
            f"{reviewers.summary(ws.reviewers.get('lane'))!r} integrator="
            f"{reviewers.summary(ws.reviewers.get('integrator'))!r}")
        return True

    def _edit_agent_reviewers(self, ws_id: str, agent) -> None:
        ws = self.manager.workspace(ws_id)
        if ws is None:
            return
        # the integrator's card edits the workspace's Integrator list, the
        # one the header's dialog edits; an implementer's card picks between
        # the workspace's and one of its own
        integrates = self.manager.is_integrator(agent)
        name = agent.spec.name
        if integrates:
            who = f"Who reviews {name}'s pull requests before it merges them."
            section = ("agent", "Integrator",
                       self.manager.workspace_reviewers(ws_id, "integrator"),
                       None, "The same list as Integrator under Reviewers in "
                             "the workspace header.")
        else:
            who = f"Who reviews {name}'s work before it marks it done."
            section = ("agent", name, list(agent.spec.reviewers),
                       self.manager.workspace_reviewers(ws_id, "lane"),
                       f"Only {name} uses them, until you change the "
                       "Implementers list in the workspace header.")
        got = self._ask_reviewers(
            f"Reviewers: {name}",
            who + " Several reviewers each review the same changes, at the "
            "same time. A change applies at its next review, with no "
            "restart.", [section])
        if got is None or self.manager.agent(ws_id, agent.id) is None:
            return
        if integrates:
            self.manager.set_workspace_reviewers(ws_id, "integrator",
                                                 got.get("agent"))
        else:
            self.manager.set_agent_reviewers(ws_id, agent.id,
                                             got.get("agent"))
        self._store_audit(
            f"REVIEWERS agent={agent.spec.name!r} "
            f"own={bool(agent.spec.reviewers)} "
            f"now={reviewers.summary(self.manager.effective_reviewers(ws, agent))!r}")

    def _merged_agents(self, ws, integrator) -> list:
        """The agents the integrator chip's Close merged agents closes, as
        the lane service last read them: (agent, LaneView) pairs. A laned
        agent other than the integrator whose lane made a commit the base
        now has (LaneView.landed), and holds nothing the base lacks: no
        commit ahead, no "Task done" waiting to ship, no uncommitted file.
        An agent in a turn is left open, it may be starting new work. So is
        one sent a line after its lane was read: the view can't show what
        that turn wrote or committed, and the next poll will."""
        found = []
        for agent in ws.agents:
            view = getattr(agent, "lane_view", None)
            if (agent is integrator or not agent.spec.lane or view is None
                    or not view.merged
                    or agent.spec.uid in self._lane_pending
                    or agent.is_busy() or agent.is_waiting()
                    or agent.last_submit_at() > view.read_at):
                continue
            found.append((agent, view))
        return found

    def _close_merged_offer(self, ws, agent) -> tuple:
        """(label, enabled, tooltip) for the integrator chip's Close merged
        agents."""
        merged = self._merged_agents(ws, agent)
        if not merged:
            return ("Close merged agents", False,
                    "No agent's committed work is in the base branch with "
                    "nothing left to ship.")
        names = ", ".join(a.spec.name for a, _ in merged)
        return (f"Close merged agents ({len(merged)})", True,
                f"Closes {names}. Everything they committed is in the base "
                f"branch. The integrator and the other agents stay open.")

    def _close_merged_agents(self, ws_id: str, agent) -> None:
        """The integrator chip's Close merged agents: closes, after the
        user confirms, each agent whose committed work the base branch has
        (_merged_agents), the same way its card's close button does, so
        each lane is retired too. Never the integrator, never another
        agent.

        The offer comes from the last poll, up to 15 s old, and the user
        may have edited or committed in a lane since. So each lane is read
        again on the lane queue after the OK, and only an agent that still
        qualifies on that read closes (_close_merged_checked). Every agent
        is judged once all the reads are back, before any of them closes:
        a close reflows the grid, the other cards' TUIs redraw at their new
        size, and that redraw reads as busy for a couple of seconds. Judged
        one by one, only the first agent of each batch ever closed."""
        ws = self.manager.workspace(ws_id)
        if ws is None or agent is None or not self.manager.is_integrator(agent):
            return
        merged = self._merged_agents(ws, agent)
        if not merged:
            self._lane_message("Nothing closed",
                               "No agent's committed work is in the base "
                               "branch with nothing left to ship.")
            return
        if (not self._close_merged_skip_confirm
                and not self._confirm_close_merged(merged)):
            return
        # the dialog ran its own event loop: an agent may have started a
        # turn, or a lane poll seen new work, meanwhile
        still = {a.spec.uid for a, _v in self._merged_agents(
            ws, self.manager.integrator(ws_id))}
        batch = {"left": 0, "reads": [],
                 "kept": [a.spec.name for a, _v in merged
                          if a.spec.uid not in still]}
        for other, _view in merged:
            uid = other.spec.uid
            if uid not in still or uid in self._close_merged_reading:
                continue
            self._close_merged_reading.add(uid)
            batch["left"] += 1
            entry = {"uid": uid, "agent": other.spec.name, "ws_id": ws_id,
                     "lane": dict(other.spec.lane)}
            self.lane_ops.submit(
                other.spec.lane["repo"], self._lane_snap_for_close, entry,
                label="close-merged",
                callback=lambda snap, err, u=uid: self._close_merged_checked(
                    ws_id, u, snap, err, batch))
        if not batch["left"]:
            self._report_close_merged_kept(batch)

    def _lane_snap_for_close(self, entry: dict):
        """Close merged agents' fresh read of one lane, on the lane queue
        (tests replace it)."""
        return lanes.lane_snap(entry)

    def _close_merged_checked(self, ws_id: str, uid: str, snap, error,
                              batch: dict) -> None:
        """A lane re-read for Close merged agents is back. Once the last
        one is, judge every agent of the batch, then close the ones that
        still qualify (see _close_merged_agents for why not sooner)."""
        batch["reads"].append((uid, snap, error))
        batch["left"] -= 1
        if batch["left"]:
            return
        ws = self.manager.workspace(ws_id)
        agents = {a.spec.uid: a for a in (ws.agents if ws is not None
                                          else [])}
        closing = []
        for uid, snap, error in batch["reads"]:
            other = agents.get(uid)
            # an agent the user closed meanwhile was retired by its own close
            if other is None:
                self._close_merged_reading.discard(uid)
                continue
            if self._close_merged_qualifies(ws_id, other, snap, error):
                # still guarded through the fade: a second click meanwhile
                # (no dialog with Don't ask again) must not fade it again
                closing.append((other, snap))
            else:
                self._close_merged_reading.discard(uid)
                self._store_audit(f"CLOSE-MERGED-KEEP "
                                  f"agent={other.spec.name!r}")
                batch["kept"].append(other.spec.name)
        page = self._pages.get(ws_id)
        if page is None or not closing:
            self._finish_close_merged(ws_id, closing, batch)
            return
        # the cards dissolve one after another first, so the user watches
        # what is closing, then they all go in one reflow
        page.fade_out_cards({a.id for a, _s in closing},
                            lambda: self._finish_close_merged(
                                ws_id, closing, batch))

    def _finish_close_merged(self, ws_id: str, closing: list,
                             batch: dict) -> None:
        """Close the judged agents together: one reflow for the whole batch,
        not one per agent (each reflow resizes every TUI left, ten of them
        in a row read as a flicker). The fade took a few hundred ms, so an
        agent that was closed, or got work, meanwhile stays. Everything is
        judged before the first close, for the reason in
        _close_merged_agents."""
        page = self._pages.get(ws_id)
        final = []
        for other, _snap in closing:
            self._close_merged_reading.discard(other.spec.uid)
        for other, snap in closing:
            if self.manager.agent(ws_id, other.id) is None:
                continue
            if self._close_merged_qualifies(ws_id, other, snap, None):
                final.append((other, snap))
            else:
                self._store_audit(f"CLOSE-MERGED-KEEP "
                                  f"agent={other.spec.name!r}")
                batch["kept"].append(other.spec.name)
        with (page.removals_batched() if page is not None
              else contextlib.nullcontext()):
            for other, snap in final:
                self._store_audit(f"CLOSE-MERGED agent={other.spec.name!r} "
                                  f"branch={snap.branch} "
                                  f"landed={snap.landed[:7]}")
                self._close_agent(ws_id, other.id)
        self._report_close_merged_kept(batch)

    def _close_merged_qualifies(self, ws_id: str, other, snap,
                                error) -> bool:
        """The fresh read still says merged with nothing left, and the
        agent is still idle and not the integrator."""
        return not (error is not None or snap is None or snap.error
                    or not snap.exists or snap.ahead or snap.dirty
                    or not snap.landed
                    or other is self.manager.integrator(ws_id)
                    or other.spec.uid in self._lane_pending
                    or other.is_busy() or other.is_waiting()
                    or other.last_submit_at() > snap.read_at)

    def _report_close_merged_kept(self, batch: dict) -> None:
        if batch["kept"]:
            self._lane_message(
                "Some agents kept",
                f"These agents changed since the lanes were read, so they "
                f"stay open: {', '.join(batch['kept'])}.")

    def _confirm_close_merged(self, merged: list) -> bool:
        """The user's go-ahead for Close merged agents (tests replace it).
        Ticking "Don't ask again" and pressing OK stops this dialog
        (`ui.close_merged_skip_confirm`) until the Options switch "Confirm
        Close merged agents" turns it back on; Cancel keeps asking."""
        lines = "\n".join(f"  {a.spec.name}: {view.branch}"
                          for a, view in merged)
        box = QMessageBox(
            QMessageBox.Icon.Question, "Close merged agents",
            f"Everything these agents committed is in the base branch. "
            f"Close them and remove their lanes?\n\n{lines}",
            QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
            self)
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        # keep the Python reference, as in _confirm_ship
        again = QCheckBox("Don't ask again")
        box.setCheckBox(again)
        ok = box.exec() == QMessageBox.StandardButton.Ok
        skip = ok and again.isChecked()
        box.deleteLater()
        if skip:
            self._close_merged_skip_confirm = True
            self.top_bar.set_close_merged_confirm(False)
            self._schedule_save()
        return ok

    def _log_done_lanes(self, ws_id: str, views: dict) -> None:
        """Log each lane commit that says "Task done", once per commit. Past
        the chip's check mark, that is all AI Hive does with the flag. The
        user decides when there is enough to ship and asks the integrator,
        in their own words or with the chip's Ship finished lanes. A flag
        never types into the integrator: told about every flag as it
        landed, the integrator shipped work before the user asked."""
        ws = self.manager.workspace(ws_id)
        integrator = self.manager.integrator(ws_id)
        for agent in (ws.agents if ws is not None else []):
            view = views.get(agent.spec.uid) if agent.spec.lane else None
            # the integrator's branch carries the flags it merged in
            if view is None or not view.done or agent is integrator:
                continue
            # per lane, not per agent: agents sharing one log its flag once
            key = (os.path.normcase(os.path.normpath(view.root)), view.done)
            if key in self._done_seen:
                continue
            self._done_seen.add(key)
            self._store_audit(f"LANE-DONE agent={agent.spec.name!r} "
                              f"branch={view.branch} sha={view.done[:7]}"
                              + (f" unverified={','.join(view.done_issues)}"
                                 if view.done_issues else ""))
            if self.event_hub is not None:
                what = f"marked its work done at {view.done[:7]}"
                if view.done_issues:
                    what += f", not verified: {view.issues_text()}"
                self.event_hub.lane_event(
                    agent, what, {"branch": view.branch, "sha": view.done,
                                  "unverified": list(view.done_issues)})

    def _refresh_idle_lanes(self, ws_id: str, views: dict) -> None:
        """Keep idle lanes fresh (spec Phase 3): a lane with nothing of its
        own (clean, no commits) whose agent is not working is fast-forwarded
        once its base moves. Only --ff-only, through lane_ops, so nothing can
        be lost; the agent hears about it on its next prompt. A lane with
        commits of its own is never touched, only told (Phase 2 notices).
        `views` come from the lane service, so they only ever hold lanes."""
        ws = self.manager.workspace(ws_id)
        for agent in (ws.agents if ws is not None else []):
            uid = agent.spec.uid
            view = views.get(uid) if agent.spec.lane else None
            mates = self.manager.lane_mates(agent)
            if (view is None or not view.can_refresh()
                    or uid in self._auto_refreshing
                    or self._refresh_held(uid, view)
                    or uid in self._lane_pending
                    or agent.is_busy() or agent.is_waiting()
                    # a shared lane moves only while all its agents rest,
                    # and once: its first agent here does it
                    or any(m.is_busy() or m.is_waiting()
                           or m.spec.uid in self._auto_refreshing
                           for m in mates)):
                continue
            self._auto_refreshing.add(uid)
            self._auto_refresh_held.pop(uid, None)
            lane = dict(agent.spec.lane)
            seen = (view.head, view.base_head)
            self.lane_ops.submit(
                lane["repo"], lanes.refresh_lane, lane, label="auto-refresh",
                callback=lambda res, err, u=uid, n=agent.spec.name, ln=lane,
                k=seen: self._on_lane_auto_refreshed(ws_id, u, n, ln, res,
                                                     err, k))

    def _refresh_held(self, uid: str, view) -> bool:
        """The idle lane's last auto-refresh was refused for local files,
        and neither the lane, its base nor the hold's time has moved."""
        held = self._auto_refresh_held.get(uid)
        return (held is not None and held[0] == (view.head, view.base_head)
                and time.monotonic() < held[1])

    def _on_lane_auto_refreshed(self, ws_id, uid, name, lane, result,
                                error, seen=None) -> None:
        self._auto_refreshing.discard(uid)
        where = f"agent={name!r} root={lane['root']} branch={lane['branch']}"
        if error is not None:
            if getattr(error, "code", "") == "local" and seen is not None:
                self._auto_refresh_held[uid] = (
                    seen, time.monotonic() + AUTO_REFRESH_HOLD_S)
            # it gained work of its own since the poll: then it stays put.
            # "local": its .worktreeinclude files changed, or the base would
            # replace an ignored file; the user's Update lane says which
            if getattr(error, "code", "") not in ("dirty", "unmerged",
                                                  "local"):
                self._store_audit(f"LANE-FAIL {getattr(error, 'code', 'error')}"
                                  f" auto-refresh {where}: {error}")
            return
        if not result:
            return
        self._store_audit(f"LANE-REFRESH auto {where} to={result}")
        ws = self.manager.workspace(ws_id)
        if ws is not None and ws.board is not None:
            for u in self._lane_notice_uids(ws, uid, lane):
                try:
                    session_hook.append_notice(
                        lane_svc.notices_path(ws, u),
                        f"refresh|{time.time():.3f}",
                        f"AI Hive fast-forwarded your lane to {result}, "
                        f"because it had no work of its own and {result} "
                        f"moved on. Files in your lane may have changed "
                        f"since you read them; read a file again before you "
                        f"edit it.")
                except OSError:
                    pass
        self.lane_service.poke()

    @staticmethod
    def _lane_notice_uids(ws, uid: str, lane: dict) -> list:
        """`uid` and every agent of `ws` working in `lane`: whose notices
        hear that the lane's files changed. From the lane record, so the
        others hear it even when `uid`'s card closed meanwhile."""
        return [uid] + [a.spec.uid for a in ws.agents
                        if a.spec.uid != uid
                        and lanes.same_lane(a.spec.lane, lane)]

    @staticmethod
    def _file_names(paths: list, shown: int = 3) -> str:
        """"a.py, b.py, c.py (+2 more)" for a notice. Control characters
        are dropped: a file name is not AI Hive's text."""
        names = [session_hook.printable(p) for p in paths]
        more = len(names) - shown
        return ", ".join(names[:shown]) + (f" (+{more} more)" if more > 0
                                            else "")

    def _show_lane_kept(self, name: str, lane: dict, status,
                        reason: str, code: str = "") -> None:
        """Non-blocking notice that a closed agent's lane was kept, because
        it holds work (or could not be checked). There is deliberately no
        delete button: unmerged work is only ever removed by the user.

        `code` "partial" is a removal that stopped halfway: the folder is no
        checkout any more, so the notice must not offer to go on there."""
        title = "Lane kept"
        held = status.describe() if status is not None else ""
        kept = ("The lane folder is kept." if os.path.isdir(lane["root"])
                else "Its branch is kept.")
        advice = ("To keep working on it with Claude, pick its conversation "
                  "under Conversation in the New Agent dialog. With Codex, "
                  "run codex resume in that folder. With Gemini, resume its "
                  "conversation with agy from that folder, and with Grok, "
                  "with grok --resume from that folder.")
        if code == "partial":
            # remove_lane starts only on a clean lane whose head and branch
            # are both in the base, so nothing here is unmerged
            title = "Lane partly removed"
            base = (lane.get("base") or getattr(status, "base_ref", "")
                    or "the base branch")
            text = (f"{name}'s lane was only partly removed ({reason}). Its "
                    f"commits are all on {base}.")
            advice = ("The folder is no longer a git checkout, so the agent "
                      "can't be resumed there. Once no program is using it, "
                      "you can delete the folder and the branch.")
        elif (status is not None and status.merged and status.dirty
                and not status.local):
            # kept only for uncommitted files: name them, so the user can
            # judge whether they matter now that the commits are in
            n = len(status.dirty)
            base = lane.get("base") or status.base_ref or "the base branch"
            text = (f"{name}'s lane has {n} uncommitted "
                    f"file{'' if n == 1 else 's'} "
                    f"({self._file_names(status.dirty_paths())}). Its "
                    f"commits are all on {base}. {kept}")
        elif held:
            text = f"{name}'s lane has {held}. {kept}"
        else:
            text = f"{name}'s lane could not be removed ({reason}). {kept}"
        box = QMessageBox(QMessageBox.Icon.Information, title, text,
                          parent=self)
        box.setTextFormat(Qt.TextFormat.PlainText)    # it holds file names
        box.setInformativeText(
            f"Folder: {lane['root']}\nBranch: {lane['branch']}\n\n{advice}")
        keep = box.addButton("Keep", QMessageBox.ButtonRole.AcceptRole)
        open_btn = box.addButton("Open folder",
                                 QMessageBox.ButtonRole.ActionRole)
        box.setDefaultButton(keep)
        box.setEscapeButton(keep)     # Qt finds none here, and Esc did nothing
        box.setModal(False)
        open_btn.clicked.connect(
            lambda _=False, p=lane["root"]: fsopen.open_path(p))
        self._track_lane_box(box)

    def _lane_message(self, title: str, text: str) -> None:
        box = QMessageBox(QMessageBox.Icon.Warning, title, text, parent=self)
        box.setModal(False)
        self._track_lane_box(box)

    def _track_lane_box(self, box) -> None:
        self._lane_boxes.append(box)
        box.finished.connect(
            lambda _r, b=box: self._lane_boxes.remove(b)
            if b in self._lane_boxes else None)
        box.show()

    # ------------------------------------------------ updating AI Hive ---
    # `app/self_update.py` decides and `self_update_dialog.py` shows. Nothing
    # here is persisted (the state is re-derived by every check). Only the
    # user's click on Restart to update closes the window, and first it names
    # every agent the restart would interrupt so the user can wait for them.

    APP_UPDATE_FLASH_MS = 6000     # how long "Check failed" stays
    APP_UPDATE_QUIET_MS = 4000     # how long the "Up to date" notice stays
    # the background check: first a minute after launch, once the restored
    # agents are up, then hourly
    APP_UPDATE_FIRST_MS = 60_000
    APP_UPDATE_EVERY_MS = 3_600_000

    def arm_self_update(self, runner=None, repo: str = "") -> None:
        """Let the version button reach GitHub. Called from `main.py` alone:
        the offscreen suite shares `create_main_window` and must never fetch
        or merge into the clone it runs from. `repo` is for tests."""
        from app import self_update
        self._self_update_runner = runner or self_update.subprocess_runner
        self._self_update_repo = repo or self_update.REPO_DIR

    def arm_app_restart(self, relauncher=None) -> None:
        """Let Restart to update start a new AI Hive. Called from `main.py`
        alone, like `arm_self_update`: the suite must never launch a second
        app. `relauncher` takes no arguments and returns "" once the new
        process has started, else why not."""
        from app import self_update
        self._app_relauncher = relauncher or self_update.relaunch

    def check_for_app_update(self) -> None:
        """The button beside the version: fetch main off the GUI thread, then
        show what was found. A click while the dialog is open raises it, and
        once an update is installed the click restarts AI Hive."""
        from app import self_update
        from .self_update_dialog import Job

        dialog = getattr(self, "_self_update_dialog", None)
        if dialog is not None:
            dialog.raise_()
            dialog.activateWindow()
            return
        if self._app_can_restart() and self._app_restart_on_button():
            self.request_app_restart()
            return
        runner = getattr(self, "_self_update_runner", None)
        if runner is None or getattr(self, "_app_update_job", None) is not None:
            return
        self._app_update_flash().stop()
        self.top_bar.set_app_update_state(
            "Checking...", "Asking GitHub for the latest AI Hive",
            interactive=False)
        if getattr(self, "_app_auto_job", None) is not None:
            # the background check is fetching or merging in this folder,
            # and a second git run would fight it for the lock: check once
            # it ends
            self._app_update_click_waiting = True
            return
        repo = self._self_update_repo
        job = Job(lambda: self_update.check(runner, repo, __version__), self)
        job.finished.connect(self._on_app_update_checked)
        self._app_update_job = job
        job.start()

    def _app_update_flash(self) -> QTimer:
        timer = getattr(self, "_app_update_flash_timer", None)
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(self.top_bar.set_app_update_state)
            self._app_update_flash_timer = timer
        return timer

    def _on_app_update_checked(self, check) -> None:
        from app import self_update
        from app.self_update import Status

        self._app_update_job = None
        if not isinstance(check, self_update.Check):
            check = self_update.Check(
                Status.ERROR, running=__version__,
                detail=f"The check stopped unexpectedly: {check}")
        self._audit_install(self_update.audit_line(check))
        bar = self.top_bar
        if check.status is Status.UPDATE_AVAILABLE:
            bar.set_app_update_state(
                f"⬆ v{check.remote}",
                f"AI Hive v{check.remote} is available. Click to see what "
                "changed and update.", attention=True)
        elif check.status is Status.RESTART_PENDING:
            self._note_app_restart_pending(check.installed)
        elif check.status is Status.UP_TO_DATE:
            # a notice, not a control: nothing to click or hover for 4s,
            # then the glyph comes back on its own
            bar.set_app_update_state("✓ Up to date", interactive=False)
            self._app_update_flash().start(self.APP_UPDATE_QUIET_MS)
            return
        else:
            bar.set_app_update_state("Check failed", check.detail)
            self._app_update_flash().start(self.APP_UPDATE_FLASH_MS)
        self._open_self_update_dialog(check)

    def start_app_update_checks(self) -> None:
        """Run the background update check a minute from now, then hourly.
        Called by main.py only, after the launch: the suite shares the
        factory and must never fetch or merge into the clone it runs from.
        Each tick reads the Options switch, so turning it off stops the
        checks without stopping the timer."""
        if getattr(self, "_app_update_timer", None) is not None:
            return
        timer = QTimer(self)
        timer.setInterval(self.APP_UPDATE_EVERY_MS)
        timer.timeout.connect(self._app_auto_update_tick)
        timer.start()
        self._app_update_timer = timer
        QTimer.singleShot(self.APP_UPDATE_FIRST_MS, self,
                          self._app_auto_update_tick)

    def _app_auto_update_tick(self) -> None:
        if (not self._app_auto_update or self._closing
                or getattr(self, "_app_update_timer", None) is None
                or getattr(self, "_self_update_runner", None) is None
                or getattr(self, "_app_auto_job", None) is not None
                or getattr(self, "_app_update_job", None) is not None
                or getattr(self, "_self_update_dialog", None) is not None
                # a workspace sync may be fetching and merging in this same
                # folder; the next hourly tick checks instead
                or getattr(self, "_workspace_sync_job", None) is not None):
            return
        from app import self_update
        from .self_update_dialog import Job

        runner, repo = self._self_update_runner, self._self_update_repo

        def wanted() -> bool:
            # read on the worker, after the fetch: a switch turned off or a
            # window closing during the check stops it before the merge
            return (self._app_auto_update and not self._closing
                    and not getattr(self, "_app_restart_queued", False))

        job = Job(lambda: self_update.background_update(runner, repo,
                                                        __version__, wanted),
                  self, name="ai-hive-self-update-bg")
        job.finished.connect(self._on_app_auto_update_done)
        self._app_auto_job = job
        job.start()

    def _on_app_auto_update_done(self, result) -> None:
        """Show what the background check did, quietly: no dialog, and
        nothing at all when AI Hive is up to date or GitHub is unreachable.
        The audit line has every outcome."""
        from app import self_update
        from app.self_update import Status

        self._app_auto_job = None
        # the audit comes first: whatever happens below, a merge that moved
        # this folder leaves its line
        if (isinstance(result, tuple) and len(result) == 2
                and isinstance(result[0], self_update.Check)):
            found, applied = result
            self._audit_install(self_update.audit_line(found, "background"))
            if applied is not None:
                self._audit_install(
                    self_update.audit_line(applied, "background"))
        else:
            found = applied = None
            self._audit_install(
                f"SELF-UPDATE background stopped unexpectedly: {result}")
        if self._closing:
            return
        if getattr(self, "_app_restart_queued", False):
            self._app_restart_queued = False
            if applied is not None:
                self._on_app_update_applied(applied)
            self._restart_app(getattr(self, "_app_restart_allowed",
                                      frozenset()))
            return
        if getattr(self, "_app_update_click_waiting", False):
            # the user clicked meanwhile: their check shows the full answer
            self._app_update_click_waiting = False
            self.check_for_app_update()
            return
        if found is None:
            return
        if applied is not None and applied.ok:
            self._app_update_flash().stop()
            self._on_app_update_applied(applied)
        elif found.status is Status.RESTART_PENDING:
            self._app_update_flash().stop()
            self._note_app_restart_pending(found.installed)
        elif found.status is Status.UPDATE_AVAILABLE:
            if applied is not None:
                why = f"Installing it failed: {applied.detail}"
            elif found.blocked:
                why = found.blocked
            elif found.needs_packages:
                why = "It needs new Python packages, so it waits for you."
            else:
                why = ""
            self._app_update_flash().stop()
            self.top_bar.set_app_update_state(
                f"⬆ v{found.remote}",
                f"AI Hive v{found.remote} is available. "
                + (why + " " if why else "")
                + "Click to see what changed and update.", attention=True)

    def _note_app_restart_pending(self, version: str) -> None:
        # latched: once the files on disk are newer, every later check says
        # restart too, until this process is gone
        self._app_restart_version = version or ""
        self._app_restart_shown = None      # something else may have painted
        self._show_app_restart_state()

    def _app_can_restart(self) -> bool:
        """The button restarts AI Hive: an update is installed and
        `_app_relaunch_ready`."""
        return (getattr(self, "_app_restart_version", None) is not None
                and self._app_relaunch_ready())

    def _app_relaunch_ready(self) -> bool:
        """main.py armed the relaunch and no package install failed (the new
        code would die on import, in a pythonw that shows no error). The
        update dialog asks this too, so it never offers a restart the
        button refuses."""
        return (getattr(self, "_app_relauncher", None) is not None
                and not getattr(self, "_app_restart_needs_pip", False))

    def _app_restart_on_button(self) -> bool:
        """The button shows the restart state, not a newer update a later
        background check found while this one waits for a restart."""
        shown = getattr(self, "_app_restart_shown", None)
        return (shown is not None
                and self.top_bar.app_update_btn.text() == shown[0])

    def _show_app_restart_state(self) -> None:
        """Paint the restart button. Once the user chose to wait, it counts
        the agents still in the way and lights up when there are none.
        Called on every stats change while waiting, so it repaints only
        when what it shows changed."""
        version = getattr(self, "_app_restart_version", None)
        if version is None:
            return
        head = f"AI Hive v{version} is installed. " if version else ""
        if not self._app_can_restart():
            state = ("Restart to update", head + "Close the window and open "
                     "AI Hive again to use it.", True)
        elif getattr(self, "_app_restart_waiting", False):
            busy = self._restart_interruptions()
            if busy:
                state = (f"Restart waits on {len(busy)}",
                         head + "The restart waits for:\n"
                         + self._restart_interruption_text(busy)
                         + "\n\nClick to restart now anyway.", False)
            else:
                state = ("Restart to update", head + "Nothing is working "
                         "now, so it is safe to restart. Click to restart "
                         "AI Hive.", True)
        else:
            state = ("Restart to update", head + "Click to restart AI Hive "
                     "and use it.", True)
        if state == getattr(self, "_app_restart_shown", None):
            return
        self._app_restart_shown = state
        text, tip, attention = state
        self.top_bar.set_app_update_state(text, tip, attention=attention)

    def _restart_interruptions(self) -> list:
        """`(workspace, agent, what it is doing, agent uid)` for every agent a
        restart would cut off, in sidebar order. The same predicates as the
        taskbar badge (`_taskbar_state`): working, waiting on the user, or
        running a background command. An agent idle at its prompt is left
        out: it reopens in its conversation and loses nothing."""
        from app import providers
        found = []
        for ws in self.manager.workspaces:
            for agent in ws.agents:
                ai = agent.spec.provider in providers.AI_PROVIDER_KEYS
                if agent.is_waiting():
                    what = "waiting for your answer" if ai else \
                        "waiting for input"
                elif agent.is_busy():
                    what = "working" if ai else "running a command"
                elif agent.is_bg_shell_busy():
                    what = ("running a background command" if ai
                            else "running a command")
                else:
                    continue
                found.append((ws.name, agent.spec.name, what, agent.spec.uid))
        return found

    @staticmethod
    def _restart_interruption_text(busy: list) -> str:
        lines, last_ws = [], None
        for ws_name, name, what, _uid in busy:
            if ws_name != last_ws:
                lines.append(ws_name)
                last_ws = ws_name
            lines.append(f"    {name}, {what}")
        return "\n".join(lines)

    def request_app_restart(self) -> None:
        """Restart to update was clicked. With nothing working, restart now.
        Otherwise name what a restart would interrupt, workspace by
        workspace, and let the user restart anyway or wait."""
        box = getattr(self, "_app_restart_box", None)
        if box is not None:
            box.raise_()
            box.activateWindow()
            return
        if self._closing or not self._app_can_restart():
            return
        busy = self._restart_interruptions()
        if not busy:
            self._restart_app()
            return
        box = QMessageBox(
            QMessageBox.Icon.Warning, "Restart AI Hive",
            "Restarting now would interrupt:\n\n"
            + self._restart_interruption_text(busy)
            + "\n\nRestart now stops what they are doing. Agents reopen in "
            "their conversations, and shells start fresh.\n\nWait keeps "
            "everything running. The Restart button counts what is left and "
            "lights up once it is safe to restart.", parent=self)
        box.setTextFormat(Qt.TextFormat.PlainText)    # it holds agent names
        restart = box.addButton("Restart now",
                                QMessageBox.ButtonRole.DestructiveRole)
        wait = box.addButton("Wait until they finish",
                             QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(wait)
        box.setEscapeButton(wait)

        def done(_result=0) -> None:
            self._app_restart_box = None
            box.deleteLater()
            if box.clickedButton() is restart:
                # the user agreed to these: one that started while the box
                # was up gets a question of its own
                self._restart_app(frozenset(b[3] for b in busy))
            else:
                self._audit_install(
                    f"SELF-UPDATE restart waits on {len(busy)} agent(s)")
                self._app_restart_waiting = True
                self._show_app_restart_state()

        box.finished.connect(done)
        self._app_restart_box = box
        box.open()

    def _restart_app(self, allowed: frozenset = frozenset()) -> None:
        """Start the new AI Hive, then close this window the ordinary way
        (`closeEvent` saves first, and main.py's quit_on_close ends the
        process, which frees the mutex the new one waits on). `allowed` is
        the uids of the busy agents the user agreed to interrupt. Any other
        agent working by now sends the user back to the question."""
        if self._closing or getattr(self, "_app_restarting", False):
            return
        if not self._app_can_restart():
            # a merge just now may have left packages uninstalled
            self._app_restart_shown = None
            self._show_app_restart_state()
            return
        relauncher = self._app_relauncher
        if getattr(self, "_app_auto_job", None) is not None:
            # the background update may be merging into this folder, and a
            # restart now could import half of the new files: restart once
            # it ends (_on_app_auto_update_done)
            self._app_restart_queued = True
            self._app_restart_allowed = allowed
            self.top_bar.set_app_update_state(
                "Restarting...", "Waiting for the background update to "
                "finish", interactive=False)
            return
        busy = self._restart_interruptions()
        if any(b[3] not in allowed for b in busy):
            self._app_restart_shown = None
            self._show_app_restart_state()
            self.request_app_restart()
            return
        try:
            why = relauncher()
        except Exception as e:  # noqa: BLE001 - reported, never fatal
            why = str(e) or type(e).__name__
        if why:
            self._audit_install(f"SELF-UPDATE restart failed: {why}")
            self._app_restart_shown = None
            self._show_app_restart_state()
            QMessageBox.warning(
                self, "AI Hive did not restart",
                f"AI Hive could not start again ({why}). Close the window "
                "and open AI Hive again to use the update.")
            return
        self._app_restarting = True
        self._audit_install(
            f"SELF-UPDATE restart interrupting={len(busy)}")
        self.close()

    def _open_self_update_dialog(self, check) -> None:
        from .self_update_dialog import SelfUpdateDialog

        dialog = SelfUpdateDialog(check, runner=self._self_update_runner,
                                  repo=self._self_update_repo, parent=self,
                                  can_restart=self._app_relaunch_ready)
        dialog.auditRequested.connect(self._audit_install)
        dialog.applied.connect(self._on_app_update_applied)
        dialog.restartRequested.connect(self._on_dialog_restart)
        dialog.finished.connect(self._on_self_update_dialog_closed)
        self._self_update_dialog = dialog
        dialog.open()

    def _on_self_update_dialog_closed(self, _code=0) -> None:
        dialog = getattr(self, "_self_update_dialog", None)
        self._self_update_dialog = None
        if dialog is not None:
            dialog.deleteLater()

    def _on_dialog_restart(self) -> None:
        dialog = getattr(self, "_self_update_dialog", None)
        if dialog is not None:
            dialog.accept()
        self.request_app_restart()

    def _on_app_update_applied(self, result) -> None:
        if result.ok:
            # pip ran on the whole requirements.txt: a success there puts
            # back whatever an earlier failure left out
            if result.deps_changed:
                self._app_restart_needs_pip = not result.deps_ok
            self._note_app_restart_pending(result.version)

    # ------------------------------------------------- the Updates panel ---
    # The install-method control (`app/cli_install.py`). Everything here is
    # DERIVED and TRANSIENT: nothing is added to `session.json`, no
    # SESSION_VERSION bump, and none of it may `_touch`/`_schedule_save`. The
    # only persisted key is still `ui.auto_update`, written by the checkbox
    # inside the panel through the unchanged `_on_auto_update_toggled`.

    def _cli_install_runner(self):
        """The runner the panel acts through, or None.

        OPT-IN exactly like `start_usage_polling()` and the startup gate: the
        real subprocess runner is armed only from `main.py`, because the
        offscreen suite shares `create_main_window` and must never install
        software or rewrite the user's `~/.claude/settings.json`."""
        return getattr(self, "_install_runner", None)

    def arm_cli_install(self, runner=None) -> None:
        """Let the Updates panel actually act. Called from `main.py` alone."""
        from app import cli_update
        self._install_runner = runner or cli_update.subprocess_runner

    def claude_install_situation(self):
        """Read the machine now. Never cached: a remembered install method is
        wrong the moment the user installs something by hand."""
        from app import cli_install, providers
        return cli_install.detect(providers.resolve_claude(),
                                  runner=self._cli_install_runner())

    def refresh_install_state(self) -> None:
        """Put the detected state on the down-arrow's tooltip, and audit it."""
        from app import cli_install
        try:
            situation = self.claude_install_situation()
        except Exception:  # noqa: BLE001 - a tooltip must never break a launch
            return
        self.top_bar.note_install_state(situation.detail)
        self._audit_install(cli_install.state_line(situation))

    def open_updates_panel(self) -> None:
        from app import cli_install, cli_update
        from .update_panel import UpdatePanel

        situation = self.claude_install_situation()
        self.top_bar.note_install_state(situation.detail)
        self._audit_install(cli_install.state_line(situation))
        panel = UpdatePanel(situation, auto_update=self._auto_update,
                            runner=self._cli_install_runner(),
                            winget_exe=cli_install.winget_exe_path(),
                            last_check=cli_update.last_check_summary(
                                self._update_outcomes, self._update_installing),
                            parent=self)
        panel.autoUpdateToggled.connect(self.top_bar.set_auto_update)
        panel.autoUpdateToggled.connect(self._on_auto_update_toggled)
        panel.auditRequested.connect(self._audit_install)
        panel.migrationApplied.connect(self.rebind_claude_specs)
        panel.exec()
        self.top_bar.note_install_state(panel.situation().detail)

    def _audit_install(self, line: str) -> None:
        store = getattr(self, "store", None)
        if store is None:
            return
        try:
            store.audit(line)
        except Exception:  # noqa: BLE001 - forensics, never fatal
            pass

    def rebind_claude_specs(self) -> int:
        """Repoint every LIVE Claude spec at whatever `resolve_claude()` now
        answers, and audit how many moved.

        `providers.resolve_claude()` learning to prefer the native launcher
        fixes what that function ANSWERS; it does not touch a `spec.program`
        already baked by `build_spec`. So without this pass, every card that
        existed before a migration would go on relaunching the WinGet binary
        for the rest of the process, and the migration would genuinely appear
        to have done nothing. `AgentSpec.set_permission_mode` is the precedent
        for the rebuild.

        Three rules. It must NOT restart, stop or otherwise disturb a RUNNING
        agent (the new path applies at that agent's next launch, which is what
        the migration being lock-free bought us). It must NOT emit `dirty`:
        `program`/`args` are derived and are not persisted at all (`to_dict`
        stores `user_program`). And it is idempotent, so a second migration
        attempt is harmless."""
        from app import providers

        moved, exe = 0, ""
        for agent in self.manager.all_agents():
            spec = getattr(agent, "spec", None)
            if spec is None or spec.provider != "claude":
                continue
            program, args = providers.build_invocation(
                spec.provider, model=spec.model, effort=spec.effort,
                custom_command=spec.custom_command,
                extra_args=list(spec.user_args),
                permission_mode=spec.permission_mode)
            if not program:
                continue
            if program == spec.program and list(args) == list(spec.args):
                continue
            spec.program, spec.args = program, list(args)
            exe, moved = program, moved + 1
        if moved:
            from app import cli_install
            self._audit_install(cli_install.audit_lines(
                cli_install.Result(True, "rebind", before=str(moved),
                                   after=exe))[0])
        return moved

    def note_update_outcomes(self, outcomes, installing=()) -> None:
        """Report what the startup update gate did (called from `main.py`,
        which is the only place that runs it).

        Purely transient, like the plan-usage reading and the taskbar count:
        this must never mark the session dirty. Only the four reporting
        statuses say anything at all, so a clean gate leaves the top bar
        exactly as it was."""
        from app import cli_update
        self._update_installing = tuple(installing or ())
        self._update_outcomes = tuple(outcomes or ())
        text = cli_update.pill_text(outcomes, self._update_installing)
        self.top_bar.note_update_pending(
            text, cli_update.pill_tooltip(outcomes, self._update_installing))

    def _restore_ui_state(self, session: dict) -> None:
        ui = session.get("ui", {})
        # restore the saved skin FIRST so the stylesheet below is built once
        # with the right palette (and the dropdown reflects it silently).
        # main() makes the saved skin and font active before the window is
        # built (setup_application), so on a real launch both branches below
        # find them active and skip the restyle and the per-card font loop.
        # Terminal font and Letter spacing go first, so the skin's restyle
        # below already carries the line-mode console's family.
        line_font = ui_theme.line_console_font()
        ui_theme.TERMINAL_FONT = ui_theme.saved_terminal_font(ui)
        ui_theme.TERMINAL_LETTER_PX = ui_theme.saved_letter_px(ui)
        self.top_bar.set_terminal_font(ui_theme.TERMINAL_FONT)
        self.top_bar.set_letter_spacing(ui_theme.TERMINAL_LETTER_PX)
        tid = ui_theme.saved_theme_id(ui)
        if tid and tid != ui_theme.ACTIVE_THEME.id:
            from PySide6.QtWidgets import QApplication
            ui_theme.apply_theme(tid)
            self._theme_id = tid
            app = QApplication.instance()
            if app is not None:
                app.setStyleSheet(ui_theme.build_qss(
                    app.property("chromeFamily") or "Segoe UI",
                    ui_theme.CONSOLE_FONT_PX))
        elif ui_theme.line_console_font() != line_font:
            self._restyle_line_consoles()
        self.top_bar.set_theme(self._theme_id)
        # after the skin, which "Theme font" follows
        self._sync_terminal_fonts()
        # notification chime preference (default ON if never saved)
        self._sound_enabled = bool(ui.get("sound_enabled", True))
        self.top_bar.set_sound_enabled(self._sound_enabled)
        # reply-finished chime preference (default OFF if never saved)
        self._reply_sound_enabled = bool(ui.get("reply_sound_enabled", False))
        saved_log = ui.get("event_log")
        self._event_log_state = saved_log if isinstance(saved_log, dict) else {}
        # an additive key under "ui", so no SESSION_VERSION bump
        self.saved_prompts.restore(ui.get("saved_prompts"))
        # custom chime sounds: keep only kinds we know whose copy still exists
        saved_sounds = ui.get("custom_sounds")
        self._custom_sounds = {
            k: v for k, v in (saved_sounds.items()
                              if isinstance(saved_sounds, dict) else ())
            if k in chime.KINDS and isinstance(v, str) and os.path.isfile(v)}
        names = ui.get("custom_sound_names")
        names = names if isinstance(names, dict) else {}
        for kind in chime.KINDS:
            path = self._custom_sounds.get(kind, "")
            self.top_bar.set_custom_sound(
                kind, (str(names.get(kind) or os.path.basename(path)))
                if path else "")
        self.top_bar.set_reply_sound_enabled(self._reply_sound_enabled)
        # Which usage readouts to show (default: all of them). A dict rather
        # than a list of enabled keys, so a missing entry defaults ON per key
        # and a fourth tracker added later needs no migration. A new key inside
        # "ui" read with a default is backward compatible, so this needs no
        # SESSION_VERSION bump — same as sound_enabled before it.
        saved_trackers = ui.get("usage_trackers")
        if isinstance(saved_trackers, dict):
            self._usage_trackers = {k: bool(saved_trackers.get(k, True))
                                    for k in USAGE_TRACKER_KEYS}
            # An older session could hide Codex (or, later, Grok) usage only
            # as a whole, under the first key. A missing second key follows it.
            for parent, child in USAGE_TRACKER_FOLLOWS:
                if child not in saved_trackers:
                    self._usage_trackers[child] = self._usage_trackers[parent]
        elif ui.get("usage_visible", True) is False:
            # MIGRATION off the older single boolean: this user hid the whole
            # readout, so honour that as "every tracker off". Reopening must
            # never put a bar back that they deliberately cleared.
            self._usage_trackers = {k: False for k in USAGE_TRACKER_KEYS}
        else:
            self._usage_trackers = dict(DEFAULT_USAGE_TRACKERS)
        self.top_bar.set_usage_trackers(self._usage_trackers)
        # taskbar working-count overlay (default ON: it is self-silencing, an
        # idle hive shows no badge at all, so it never nags)
        self._taskbar_badge = bool(ui.get("taskbar_badge", True))
        self.top_bar.set_taskbar_badge(self._taskbar_badge)
        # usage pills say "% left" instead of "% used" (default OFF)
        self._usage_left = bool(ui.get("usage_left", False))
        self.top_bar.set_usage_left(self._usage_left)
        # short usage pills, percent inside the ring (default OFF)
        self._usage_compact = bool(ui.get("usage_compact", False))
        self.top_bar.set_usage_compact(self._usage_compact)
        # date/time stamp under each finished reply (default ON)
        self._reply_stamps = bool(ui.get("reply_stamps", True))
        self.top_bar.set_reply_stamps(self._reply_stamps)
        TerminalView.set_reply_stamps_enabled(self._reply_stamps)
        # the prompt cache icon on Claude cards (default ON)
        self._cache_marks = bool(ui.get("cache_marks", True))
        self.top_bar.set_cache_marks(self._cache_marks)
        TerminalCard.set_cache_marks_enabled(self._cache_marks)
        # hover tooltips (default ON)
        self._tooltips = bool(ui.get("tooltips", True))
        self.top_bar.set_tooltips(self._tooltips)
        tooltips.set_enabled(self._tooltips)
        # first half of each prose word in bold (default OFF)
        self._bold_word_starts = bool(ui.get("bold_word_starts", False))
        self.top_bar.set_bold_word_starts(self._bold_word_starts)
        TerminalView.set_word_starts_enabled(self._bold_word_starts)
        # its Contrast per terminal font id; a bad entry is dropped, so
        # that font falls back to the default level
        saved = ui.get("bold_word_strength")
        self._word_strengths = {
            fid: level for fid, level in (
                saved.items() if isinstance(saved, dict) else ())
            if isinstance(fid, str) and type(level) is int
            and 1 <= level <= len(WORD_STRENGTHS)}
        self._apply_word_strength()
        # startup CLI auto-update (default OFF: it installs software, so it is
        # armed deliberately, once, exactly like the recovery switches were)
        self._auto_update = bool(ui.get("auto_update", False))
        self.top_bar.set_auto_update(self._auto_update)
        # AI Hive's own background update (default ON)
        self._app_auto_update = bool(ui.get("app_auto_update", True))
        self.top_bar.set_app_auto_update(self._app_auto_update)
        # sync workspaces with GitHub at launch (default OFF)
        self._workspace_auto_sync = bool(ui.get("workspace_auto_sync",
                                                False))
        self.top_bar.set_workspace_auto_sync(self._workspace_auto_sync)
        # Keep the PC awake (default OFF), held from the moment it loads
        self._keep_awake = bool(ui.get("keep_awake", False))
        self.top_bar.set_keep_awake(self._keep_awake)
        self._apply_keep_awake()
        # "Lanes in every workspace" (default OFF: it ticks Own lane for
        # every new agent, so it is armed deliberately). The key keeps its
        # old name, so a user who had the old Agent lanes switch on sees no
        # change in what new agents get.
        self._agent_lanes = bool(ui.get("agent_lanes", False))
        self.top_bar.set_agent_lanes(self._agent_lanes)
        # "GitHub tests in every workspace" (default OFF)
        everywhere = ui.get("github_tests") is True
        self.top_bar.set_github_tests(everywhere)
        self.manager.set_github_tests_everywhere(everywhere)
        self._refresh_workspace_lane_toggles()
        self._ship_skip_confirm = bool(ui.get("ship_skip_confirm", False))
        self._diff_split = bool(ui.get("diff_split", False))
        self.top_bar.set_ship_confirm(not self._ship_skip_confirm)
        self._close_merged_skip_confirm = bool(
            ui.get("close_merged_skip_confirm", False))
        self.top_bar.set_close_merged_confirm(
            not self._close_merged_skip_confirm)
        # one spec_from_template can't build is dropped: Ctrl+Shift+T then
        # opens the dialog, as before any agent was opened
        saved = ui.get("last_agent_setup")
        self._last_agent_setup = (
            dict(saved) if spec_from_template(saved, "Agent", "") is not None
            else {})
        self._agent_default = clean_agent_default(ui.get("agent_default"))
        self._workspace_default = lane_team.clean_team(
            ui.get("workspace_default"))
        # Free up RAM (default OFF: it stops processes the user started)
        self._sleep_idle = ui.get("sleep_idle") is True
        hours = ui.get("sleep_hours")
        self._sleep_hours = (hours if type(hours) is int
                             and 1 <= hours <= SLEEP_HOURS_MAX
                             else SLEEP_HOURS_DEFAULT)
        self._sleep_at_startup = ui.get("sleep_at_startup") is not False
        self.top_bar.set_sleep_idle(self._sleep_idle)
        self.top_bar.set_sleep_hours(self._sleep_hours)
        self.top_bar.set_sleep_at_startup(self._sleep_at_startup)
        self._sync_sleep_timer()
        self._auto_continue = bool(ui.get("auto_continue", True))
        self.top_bar.set_auto_continue(self._auto_continue)
        self._startup_recovery = bool(ui.get("startup_recovery", True))
        # account fallback (app/account_fallback.py): the automatic move
        # and reviewer retries on by default, moving back only when turned
        # on. A session from before the automatic move that turned the offer
        # off keeps both off: an explicit "no" never becomes a move.
        self._account_offer = ui.get("account_offer") is not False
        auto = ui.get("account_auto_move")
        self._account_auto_move = (auto if isinstance(auto, bool)
                                   else self._account_offer)
        self._account_switch_back = ui.get("account_switch_back") is True
        self._review_account_fallback = (
            ui.get("review_account_fallback") is not False)
        self._apply_review_fallback()
        self.top_bar.set_startup_recovery(self._startup_recovery)
        # AI Hive owns the terminal scrollback (Claude launches with the
        # classic renderer). Already seeded in __init__ -- the settings file is
        # written before any agent is armed -- so this only mirrors it to the
        # menu; re-reading keeps the two in step if a restore lands later.
        self._terminal_scrollback = bool(ui.get("terminal_scrollback", True))
        self.top_bar.set_terminal_scrollback(self._terminal_scrollback)
        win = ui.get("window", {})
        if win.get("w") and win.get("h"):
            self.resize(int(win["w"]), int(win["h"]))
        if win.get("maximized"):
            self.setWindowState(Qt.WindowState.WindowMaximized)
        # restore sidebar width / collapsed state onto the splitter
        w = int(ui.get("sidebar_width", 0) or 0)
        if SIDEBAR_MIN <= w <= SIDEBAR_MAX:
            self._sidebar_saved_width = w
        if ui.get("sidebar_collapsed"):
            self.body_split.setSizes([0, 1000])
        else:
            self.body_split.setSizes([self._sidebar_saved_width, 1000])
        self._sync_ws_rail()
        # restore the global console font (pages already built → refresh them)
        px = ui_theme.saved_console_px(ui)
        if px and px != ui_theme.CONSOLE_FONT_PX:
            from PySide6.QtWidgets import QApplication
            ui_theme.CONSOLE_FONT_PX = px
            app = QApplication.instance()
            if app is not None:
                app.setStyleSheet(ui_theme.build_qss(
                    app.property("chromeFamily") or "Segoe UI", px))
            for page in self._pages.values():
                for card in page.cards:
                    if card.is_pty and not card.agent.spec.font_px:
                        card.terminal.set_font_size(px)
                    elif not card.is_pty and card.agent.spec.font_px:
                        card.reapply_font()
        # the file trees open last session were re-opened inside
        # _adopt_existing_model, before its one sidebar rebuild

    # ------------------------------------------------------- model events ---

    def _on_workspace_added(self, ws: Workspace) -> None:
        if ws.id in self._pages:
            return
        page = WorkspacePage(ws)
        self._fullscreen.adopt_page(page)
        page.closeRequested.connect(
            lambda agent_id, ws_id=ws.id: self._close_agent(ws_id, agent_id))
        page.focusGained.connect(self._set_focused_card)
        page.addRequested.connect(self._on_add_terminal_clicked)  # empty slot
        page.layoutChosen.connect(self.manager.set_layout)        # persist
        page.deleteRequested.connect(self._confirm_delete_workspace)
        page.openFolderRequested.connect(self._open_workspace_folder)
        page.terminalRequested.connect(self._open_workspace_terminal)
        page.openRepoRequested.connect(self._open_workspace_repo)
        page.connectRepoRequested.connect(self._connect_workspace_repo)
        page.repoActivityRequested.connect(self._load_repo_activity)
        page.changePathRequested.connect(self._change_workspace_folder)
        page.activityToggled.connect(self._toggle_activity)
        page.mapRequested.connect(self._toggle_agent_map)
        page.scheduleRequested.connect(self._on_schedule_message)
        page.fileActivated.connect(self._reveal_file_in_tree)
        page.reorderCommitted.connect(self.manager.reorder_agents)
        page.laneActionRequested.connect(self._on_lane_action)
        page.lanesToggled.connect(self._on_workspace_lanes_toggled)
        page.githubTestsToggled.connect(self._on_workspace_github_tests)
        page.reviewersRequested.connect(self._edit_workspace_reviewers)
        page.plansRequested.connect(self.plans.toggle)
        page.set_plans_state("", PLANS_TIP)
        page.integration_info = self._integration_info
        self._pages[ws.id] = page
        self._refresh_workspace_lane_toggles(ws.id)
        self._read_repo_state(ws.id)
        self.stack.addWidget(page)
        # a page added while another one is current is added HIDDEN, and Qt
        # never lays a hidden page out — its cards would keep the terminal's
        # pre-layout default width (see PageStack)
        self.stack.layout_hidden_page(page)
        self.sidebar.add_row(ws.id, ws.name, os.path.basename(ws.project_path)
                             or ws.project_path)
        self.sidebar.set_stats(ws.id, self.manager.workspace_stats(ws.id))

    def _on_workspace_removed(self, ws_id: str) -> None:
        if (self._map_window is not None
                and getattr(self._map_window._workspace, "id", None) == ws_id):
            self._map_window.close()   # don't keep mapping a deleted workspace
        self._repo_activity.pop(ws_id, None)
        self.plans.drop(ws_id)
        self.planning.drop(ws_id)
        page = self._pages.pop(ws_id, None)
        if page is not None:
            self._fullscreen.release_page(page)
            for card in list(page.cards):
                if card is self._focused_card:
                    self._focused_card = None
                card.detach()
            self.stack.removeWidget(page)
            page.deleteLater()
        self.sidebar.remove_row(ws_id)
        # its agents went without terminalRemoved: it may have held the
        # last lane
        self._sync_lane_service()
        if not self.manager.workspaces and not self._closing:
            ws = self.manager.create_workspace("Workspace 1")
            self.manager.set_active(ws.id)

    def _on_workspace_renamed(self, ws_id: str, name: str) -> None:
        self.sidebar.set_row_name(ws_id, name)

    def _on_active_changed(self, ws_id: str) -> None:
        page = self._pages.get(ws_id)
        if page is not None:
            self.stack.setCurrentWidget(page)
        self.sidebar.set_active_row(ws_id)
        self._fullscreen.page_changed()
        ws = self.manager.workspace(ws_id)
        # keep the activity panel following the active workspace
        if self.activity_panel.is_open() and ws is not None:
            self.activity_panel.set_lanes(self.lane_service.views(ws.id))
            self.activity_panel.set_workspace(ws)
        # the agent/file map (if open) tracks the active workspace too
        if (self._map_window is not None and self._map_window.isVisible()
                and ws is not None):
            self._map_window.set_workspace(ws)
        self._sync_activity_buttons()
        # agents the launch has not reached yet: the user is looking now
        self._start_queued_in(ws_id)
        if ws is not None:
            self._retry_folder_holds(ws)
        # an agent may have added or removed its folder's origin meanwhile
        self._probe_repo_state([ws_id])

    # ------------------------------------------------------- activity panel ---

    def _sync_activity_buttons(self) -> None:
        # one shared panel, one button per page: only the active page's button
        # is lit, and only when the panel is actually open
        open_id = self.manager.active_id if self.activity_panel.is_open() else None
        for wid, page in self._pages.items():
            page.activity_btn.setChecked(wid == open_id)

    def eventFilter(self, obj, event):
        if (obj is getattr(self, "_center_body", None)
                and event.type() == QEvent.Type.Resize):
            self._place_activity()
        return super().eventFilter(obj, event)

    def _place_activity(self) -> None:
        """Put the Activity panel beside the terminals, or over them.

        Inside the layout the panel adds its width to the window's minimum
        width. On a scaled 1080p screen that minimum passes the screen, so Qt
        grew the window off-screen and kept it that size after the panel
        closed. When the terminals would drop below their own minimum, the
        panel leaves the layout and floats over the right edge instead, which
        costs the window nothing."""
        panel = self.activity_panel
        if not panel.isVisible():
            return
        center = self._center_body
        fits = (center.width() - ACTIVITY_PANEL_WIDTH
                >= self.stack.minimumSizeHint().width())
        if self._activity_floating and fits:
            self._activity_floating = False
            self._center_lay.addWidget(panel)
        elif not self._activity_floating and not fits:
            self._activity_floating = True
            self._center_lay.removeWidget(panel)
        if self._activity_floating:
            w = panel.maximumWidth()
            # below the workspace header, whose right end holds New Agent
            # and the Activity toggle that closes this panel again
            page = self.stack.currentWidget()
            header = getattr(page, "header", None)
            top = (header.height() if header is not None
                   and header.parent() is page and header.isVisible() else 0)
            panel.setGeometry(center.width() - w, top, w,
                              center.height() - top)
            panel.raise_()

    def _toggle_activity(self, ws_id: str) -> None:
        ws = self.manager.workspace(ws_id)
        if ws is None:
            return
        if self.activity_panel.is_open():
            self.activity_panel.conceal()
            self._activity_timer.stop()
        else:
            self.activity_panel.set_lanes(self.lane_service.views(ws.id))
            self.activity_panel.set_workspace(ws)
            self.activity_panel.reveal()
            self._place_activity()
            self._activity_timer.start()
        self._sync_activity_buttons()

    # --------------------------------------------------------- agent map ---

    def _toggle_agent_map(self, ws_id: str) -> None:
        """The header's Map button: open the map, or close it when it already
        shows this workspace. Another workspace's map switches to this one."""
        ws = self.manager.workspace(ws_id)
        if ws is None:
            return
        if (self._map_window is not None
                and self._map_window.workspace_id() == ws_id
                and close_if_open(self._map_window)):
            return
        if self._map_window is None:   # lazy, parented so theme switch repaints it
            self._map_window = AgentFileMapWindow(self)
            self._map_window.agentActivated.connect(self._focus_agent_from_map)
        self._map_window.set_workspace(ws)
        bring_up(self._map_window)

    def _focus_agent_from_map(self, ws_id: str, agent_id: str) -> None:
        self._reveal_agent(ws_id, agent_id)

    # ----------------------------------------------------------- event log ---

    # ------------------------------------------------- accounts dialog ---

    def toggle_accounts(self) -> None:
        """Options > Accounts and Integrations: a second click closes it."""
        if close_if_open(getattr(self, "_accounts_dialog", None)):
            self.top_bar.options_panel.hide()
            return
        self.open_accounts()

    def open_accounts(self) -> None:
        """Show Accounts and Integrations (app/widgets/accounts_dialog). One
        at a time: a usage pill's menu brings the open one forward."""
        from .accounts_dialog import AccountsDialog
        self.top_bar.options_panel.hide()
        dlg = getattr(self, "_accounts_dialog", None)
        if dlg is not None:
            try:
                if dlg.isVisible():
                    bring_up(dlg)
                    return
            except RuntimeError:        # closed: WA_DeleteOnClose freed it
                pass
        dlg = AccountsDialog(self._account_agents, self._switch_agent_account,
                             self._start_account_login, self,
                             on_login=self._audit_account_login,
                             options=self.account_options,
                             set_option=self.set_account_option,
                             on_change=self._on_accounts_changed,
                             usage_left=lambda: self._usage_left,
                             set_usage_left=self._set_usage_left_here,
                             known_reading=self._pill_reading_of)
        dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dlg.finished.connect(lambda _r: self._on_accounts_changed())
        self._accounts_dialog = dlg
        dlg.show()

    def _set_usage_left_here(self, on: bool) -> None:
        """Accounts and Integrations flipped "Show usage left": the same
        switch as Options, so the pills and the saved choice follow."""
        self.top_bar.set_usage_left(on)
        self.top_bar.usageLeftToggled.emit(bool(on))

    def _pill_reading_of(self, provider: str, account_id: str):
        """The top bar's latest reading of one login, or None when no pill
        reads that login (accounts_dialog USAGE READINGS)."""
        for source in usage_sources():
            if source.agent_providers[:1] != (provider,):
                continue
            poller = self._usage_pollers.get(source.name)
            if poller is not None and poller.login() == account_id:
                return poller.reading()
        return None

    def _on_accounts_changed(self) -> None:
        """Accounts and Integrations changed something, or closed. An
        account added or forgotten changes where a review can be retried;
        its "Use for new agents" moves the pills and the reviewers
        together, so no limit check pairs one login's reading with the
        other's review; and a login signed in there wakes a pill that had
        none to read."""
        self._apply_review_fallback()
        self._follow_picked_logins(recheck=True)

    # ------------------------------------------ usage pill account menu ---

    # how long the pill menu reuses an extra login's usage reading: the
    # usage endpoints rate-limit (accounts.USAGE_ERRORS "http 429")
    PILL_USAGE_TTL_S = 60

    @staticmethod
    def _pill_source(tracker_key: str):
        """The usage source a pill's tracker key belongs to, or None."""
        return next((s for s in usage_sources()
                     if tracker_key in s.tracker_keys), None)

    def _open_pill_account_menu(self, tracker_key: str, pos) -> None:
        """Right-click on a usage pill: the login new agents of its provider
        start on (widgets/pill_account_menu.py). The pill's login's usage is
        the pill's own reading; the others' are read off the GUI thread and
        reused for PILL_USAGE_TTL_S."""
        from .pill_account_menu import PillAccountMenu
        source = self._pill_source(tracker_key)
        if source is None:
            return
        key = source.agent_providers[0]
        registry = accounts.load()
        rows = registry.accounts(key)
        signed = {a.id: True if a.is_main else accounts.login_known(a)
                  for a in rows}
        poller = self._usage_pollers.get(source.name)
        reading = poller.reading() if poller is not None else None
        on_pill = poller.login() if poller is not None else ""
        usages = {on_pill: accounts.usage_text(reading)
                  if reading is not None else ""}
        now = time.monotonic()
        stale = []
        for acc in rows:
            if acc.id == on_pill:
                continue
            if signed[acc.id] is not True:
                usages[acc.id] = ""     # nothing to read: no login file
                continue
            hit = self._pill_usage.get((key, acc.id))
            if hit is not None:
                usages[acc.id] = hit[1]
            if ((hit is None or now - hit[0] > self.PILL_USAGE_TTL_S)
                    and (key, acc.id) not in self._pill_usage_reading):
                stale.append(acc)
        menu = PillAccountMenu(
            key, registry, usages, signed,
            pick=lambda acc_id, k=key: self._pick_pill_account(k, acc_id),
            manage=self.open_accounts, parent=self)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self._pill_menu = menu
        if stale:
            self._read_pill_usages(key, stale)
        menu.popup(pos)

    def _read_pill_usages(self, key: str, targets: list) -> None:
        from .self_update_dialog import Job
        self._pill_usage_reading.update((key, a.id) for a in targets)

        def work():
            return {a.id: accounts.usage_text(accounts.fetch_usage(a))
                    for a in targets}
        job = Job(work, self, name="ai-hive-pill-usage")
        job.finished.connect(
            lambda r, k=key, t=targets: self._on_pill_usages(k, t, r))
        job.start()

    def _on_pill_usages(self, key: str, targets: list, result) -> None:
        for a in targets:
            self._pill_usage_reading.discard((key, a.id))
        if not isinstance(result, dict):
            return                      # the read raised: nothing to show
        now = time.monotonic()
        menu = getattr(self, "_pill_menu", None)
        for acc_id, text in result.items():
            text = text or "usage unreadable"
            self._pill_usage[(key, acc_id)] = (now, text)
            if menu is not None and menu.key == key:
                try:
                    menu.set_usage(acc_id, text)
                except RuntimeError:    # closed: WA_DeleteOnClose freed it
                    menu = None

    def _pick_pill_account(self, key: str, account_id: str) -> None:
        """The pill menu's pick: where New Agent's Account picker starts.
        A fresh registry, never the cached one, and an open Accounts and
        Integrations re-reads it, or its next save would write its old
        default back."""
        registry = accounts.Registry.load()
        if registry.find(key, account_id) is None:
            # forgotten in Accounts and Integrations while the menu was open
            QMessageBox.warning(self, "Not changed",
                                "That login was removed from AI Hive.")
            return
        if not registry.set_active(key, account_id):
            QMessageBox.warning(self, "Not changed",
                                f"AI Hive could not write {registry.path}.")
            return
        dlg = getattr(self, "_accounts_dialog", None)
        if dlg is not None:
            try:
                dlg.reload_registry()
            except RuntimeError:        # closed: WA_DeleteOnClose freed it
                pass
        # the pill and the reviewers move with the pick, now
        self._follow_picked_logins()

    def _account_agents(self, provider: str) -> list:
        """(ws_id, agent, workspace name) for every agent of `provider`."""
        return [(ws.id, a, ws.name) for ws in self.manager.workspaces
                for a in ws.agents if a.spec.provider == provider]

    @staticmethod
    def _start_account_login(account) -> str:
        """The account's own CLI sign-in in a console window: "" or why not.
        Runs OFF the GUI thread (its login check asks the CLI), so it touches
        nothing of the window; `_audit_account_login` reports it after."""
        program = providers.resolve_program(account.provider)
        return accounts.start_login(account, program, agent_environment())

    def _audit_account_login(self, account, why: str) -> None:
        self._store_audit(f"ACCOUNT-LOGIN provider={account.provider} "
                          f"account={account.id or 'main'} "
                          f"{why or 'started'}")

    def _switch_agent_account(self, ws_id: str, agent, account_id: str) -> str:
        """Move `agent` onto another login of its provider. A stopped agent
        just records it for its next start. A running one is held, stopped
        (as Restart in own lane does: Ctrl+C, then the job's hard kill) and
        started again on the new login, resuming its own conversation, which
        the account folder shares (app/accounts.py). Returns "" or why not."""
        if agent.spec.account == account_id:
            return ""
        acc = accounts.find_account(agent.spec.provider, account_id)
        if acc is None:
            return "That account is no longer in Accounts and Integrations."
        # an agent parked on its plan limit's menu reads as waiting, and is
        # the one most worth moving off a spent login
        if agent.is_busy() or (agent.is_waiting()
                               and not agent.is_limit_blocked()):
            return ("Wait until this agent has finished its turn and "
                    "answered you.")
        uid = agent.spec.uid
        if (uid in self._lane_pending or uid in self._lane_adopting
                or uid in self._account_switching):
            return "This agent is already being moved."
        if agent.status in (AgentStatus.STARTING, AgentStatus.STOPPING):
            # a Restart under way starts its own child when the old one
            # ends: a switch waiting on the same exit would start a second
            return "Wait until this agent has started or stopped."
        if agent.is_running():
            # the stop would lose what lives only in the child: a command
            # it runs, a sub-agent, a typed but unsent prompt (the sleep
            # path's checks, a plan limit's menu aside)
            # has_draft, the sleep path's check: input_box_has_text reads
            # Codex's empty-box placeholder as text
            card = self._card_for_agent(agent.id)
            if card is not None and card.has_draft():
                return ("Send or clear what is typed in this agent's box "
                        "first.")
            hold = agent.stop_would_lose()
            if hold:
                return f"This agent still has work going ({hold})."
        self._account_switched_at[agent.spec.uid] = time.time()
        if not self.manager.set_agent_account(ws_id, agent.id, account_id):
            return "This agent is gone."
        # a move by hand ends any plan to move it back (an account fallback
        # records its own after this)
        self.manager.set_agent_switch_back(ws_id, agent.id, {})
        self._store_audit(f"ACCOUNT-SWITCH agent={agent.spec.name!r} "
                          f"provider={agent.spec.provider} "
                          f"account={account_id or 'main'}")
        if self._adopt_stopped(agent):
            # its next start, whoever asks for it, reopens its own
            # conversation on the new login rather than a fresh one
            agent.arm_resume()
            agent.notice(f"[account: {acc.label}, from its next start]")
            return ""
        self._restart_in_place(
            ws_id, agent, f"[switching to the account {acc.label}...]")
        return ""

    def _restart_in_place(self, ws_id: str, agent, why: str) -> None:
        """Stop a running agent and start it again in the same folder on its
        own conversation: for another login, or another role
        (planning.Planning). The caller made sure the stop loses nothing."""
        agent.hold_start(why, coming=True)
        agent.notice(why)
        agent_id, uid = agent.id, agent.spec.uid

        def on_status(_status, a=agent):
            if self._adopt_stopped(a):
                self._continue_account_switch(ws_id, agent_id, uid)
        self._account_switching[uid] = (agent, on_status)
        agent.status_changed.connect(on_status)
        agent.stop()

    def _continue_account_switch(self, ws_id: str, agent_id: str,
                                 uid: str) -> None:
        wait = self._account_switching.pop(uid, None)
        if wait:
            try:
                wait[0].status_changed.disconnect(wait[1])
            except (RuntimeError, TypeError):
                pass
        agent = self.manager.agent(ws_id, agent_id)
        if agent is None or getattr(agent, "_disposing", False):
            self._account_continue.discard(uid)
            return              # its card closed while it stopped
        agent.arm_resume()
        agent.release_start(run=True)
        if uid in self._account_continue:
            self._account_continue.discard(uid)
            since, launch = time.time(), agent.launched_at()
            QTimer.singleShot(
                ACCOUNT_CONTINUE_POLL_MS * 3,
                lambda a=agent, t=since, l=launch:
                self._carry_on_after_switch(a, t, ACCOUNT_CONTINUE_TRIES, l))

    # ------------------------------------------------- account fallback ---

    def _account_fallback_on(self) -> bool:
        """Whether a cut-off reads the other logins at all: to move the
        agent (the default) or to offer the move."""
        return self._account_auto_move or self._account_offer

    def _offer_account_switch(self, ws_id: str, agent_id: str) -> bool:
        """An agent was just cut off by its usage limit: read the usage of
        its provider's other logins off the GUI thread and, when one has
        room, move it there (`_auto_move`), or with the automatic move off,
        offer to (app/account_fallback.py). True when a read started. Once
        per cut-off: a move or a Not now is not repeated until a new one."""
        if not self._account_fallback_on() or self._closing:
            return False
        agent = self.manager.agent(ws_id, agent_id)
        if agent is None or not agent.is_limit_blocked():
            return False
        spec = agent.spec
        if spec.provider not in accounts.SWITCHABLE:
            return False
        uid = spec.uid
        if uid in self._account_offers or uid in self._account_switching:
            return False
        key = agent.limit_cut_off_at()
        if self._account_offer_seen.get(uid) == key:
            return False
        targets = account_fallback.others(spec.provider, spec.account)
        if not targets:
            return False
        self._account_offer_seen[uid] = key
        from .self_update_dialog import Job
        read = self._read_account_usage
        job = Job(lambda: {acc: read(acc) for acc in targets}, self,
                  name="ai-hive-account-offer", poll_ms=50)
        self._account_offers[uid] = job
        job.finished.connect(
            lambda res, w=ws_id, a=agent_id, u=uid, s=spec.account, k=key:
            self._on_offer_readings(w, a, u, res, s, k))
        job.start()
        return True

    def _on_offer_readings(self, ws_id: str, agent_id: str, uid: str,
                           readings, source: str = "",
                           key: float | None = None) -> None:
        self._account_offers.pop(uid, None)
        if self._closing or not self._account_fallback_on():
            return
        agent = self.manager.agent(ws_id, agent_id)
        if agent is None or not agent.is_limit_blocked():
            return
        if key is not None and (agent.spec.account != source
                                or agent.limit_cut_off_at() != key):
            # moved, or a newer cut-off whose own read this one was in the
            # way of: read again for the cut-off it is on now
            self._offer_account_switch(ws_id, agent_id)
            return
        if not isinstance(readings, dict):
            readings = {}
        cands = account_fallback.candidates(agent.spec.provider, readings)
        if not cands:
            unread = not readings or any(
                account_fallback.has_room(agent.spec.provider, u) is None
                for u in readings.values())
            was = self._account_offer_tries.get(uid)
            tries = (was[1] if was and was[0] == key else 0) + 1
            if unread and tries < ACCOUNT_OFFER_TRIES:
                # a login that could not be read may have room: ask again
                self._account_offer_tries[uid] = (key, tries)
                self._account_offer_seen.pop(uid, None)
                QTimer.singleShot(
                    ACCOUNT_OFFER_RETRY_MS,
                    lambda: self._offer_account_switch(ws_id, agent_id))
            why = ("a login could not be read" if unread
                   else "no other login has room")
            self._store_audit(f"ACCOUNT-OFFER-NONE agent={agent.spec.name!r} "
                              f"({why})")
            return
        self._account_offer_tries.pop(uid, None)
        if self._account_auto_move:
            self._auto_move(ws_id, agent, cands, key)
        else:
            self._show_account_offer(ws_id, agent, cands)

    def _auto_move(self, ws_id: str, agent, cands: list, key,
                   read_at: float | None = None) -> str:
        """Move a cut-off agent to the login with the most room, as Switch
        and continue would with the offer's own picks: the same model when
        that login lists it, else its strongest, the same effort, and the
        carry-on line once it is back up. Never mid-turn (a cut-off agent
        is not in one) and never over the user's draft: a refusal that may
        pass is tried again (`_retry_auto_move`). Returns "" or why not."""
        spec = agent.spec
        uid = spec.uid
        now = time.time()
        read_at = now if read_at is None else read_at
        self._account_auto_wait.pop(uid, None)
        said = self._account_auto_said.get(uid)
        cand = cands[0]
        young = (spec.provider == "claude" and now - agent.limit_latched_at()
                 < LIMIT_PHANTOM_CHECK_MS / 1000)
        skip = "" if young else self._auto_move_skip(agent)
        if skip:
            self._store_audit(f"ACCOUNT-AUTO-SKIP agent={spec.name!r} "
                              f"({skip})")
            return skip
        if young:
            # its transcript may not say yet whether the cut turn was real
            # work or Claude's own background notification, or which login
            # it was cut off on
            why = "checking that the cut-off stopped real work"
        elif self._cut_off_unconfirmed(agent):
            # an old banner drawn again reads like a fresh latch: wait for
            # the conversation to show this cut-off (or the latch to go)
            why = "waiting for the conversation to show the cut-off"
        elif agent.turn_pending() or agent.is_busy():
            # Claude's grace window lets the cut turn finish its step, and a
            # line sent since (the user's own, a /status) may not show as
            # busy yet: a restart now would stop either. A turn counts as
            # ended TURN_QUIET_S after its last output at the latest.
            why = "its turn has not ended yet"
        elif self._maybe_draft(agent):
            why = "Send or clear what is typed in this agent's box first."
            if said != (key, why):
                # Codex's empty box shows a hint AI Hive can't tell from
                # text, so only a line going in says the box is clear there
                how = ("sent or cleared" if spec.provider == "claude" else
                       "sent, or once you press Enter in an empty box")
                agent.notice(f"[out of usage: AI Hive moves this agent to "
                             f"the account {cand.account.label} once what "
                             f"is typed in its box is {how}]")
        elif self._key_unechoed(agent):
            why = "a key just typed may not be drawn in its box yet"
        else:
            catalog = account_fallback.model_catalog(spec.provider,
                                                     cand.account)
            unavailable = account_fallback.unavailable_models(spec.provider,
                                                              cand.usage)
            home = dict(spec.switch_back or {})
            effort, why_model = None, "the strongest it offers"
            if home.get("account") == cand.account.id:
                # back on the login it started on: with the model and
                # effort it had there, when that login can run it now
                model, same = account_fallback.fallback_model(
                    spec.provider, home.get("model", ""), catalog,
                    unavailable)
                if same:
                    effort = home.get("effort", "")
                    why_model = "the model it had there"
                same = model == spec.model
            else:
                model, same = account_fallback.fallback_model(
                    spec.provider, spec.model, catalog, unavailable)
            why = self._fallback_switch(
                ws_id, agent, cand.account.id, model,
                self._account_switch_back, auto=True, effort=effort,
                model_label=("" if same else
                             f"{account_fallback.model_label(catalog, model)}"
                             f", {why_model}"))
        if not why:
            return ""
        if agent.is_limit_blocked() and self.manager.agent(
                ws_id, agent.id) is not None:
            if said != (key, why):
                self._store_audit(f"ACCOUNT-AUTO-WAIT agent={spec.name!r} "
                                  f"to={cand.account.id or 'main'} ({why})")
                self._account_auto_said[uid] = (key, why)
            self._account_auto_wait[uid] = (ws_id, agent.id, key, cands,
                                            read_at, why)
            QTimer.singleShot(
                ACCOUNT_AUTO_RETRY_MS,
                lambda: self._retry_auto_move(ws_id, agent.id, uid, key))
        return why

    @staticmethod
    def _cut_off_unconfirmed(agent) -> bool:
        """A Claude agent whose conversation does not end on a cut-off.
        None (no transcript to read) is no evidence either way."""
        if agent.spec.provider != "claude":
            return False
        info = transcripts.limit_cut_off(agent.spec.cwd,
                                         agent.spec.session_id)
        return info is not None and not info.get("cut_off")

    def _maybe_draft(self, agent) -> bool:
        """The user may have typed text into this agent's box and not sent
        it. `has_draft` reads Claude's box from the caret and sees no box in
        Codex's, so keys typed since the last line went in count too: in
        Claude's while the box shows anything at all, in any other always
        (Codex's empty-box hint reads as text anyway, and a multi-line draft
        with the caret on a blank row reads as an empty box)."""
        card = self._card_for_agent(agent.id)
        if card is None:
            return False
        if card.has_draft():
            return True
        since = max(agent.last_submit_at(), agent.launched_at())
        return agent.last_key_at() > since and (
            agent.spec.provider != "claude" or card.input_box_has_text())

    @staticmethod
    def _key_unechoed(agent) -> bool:
        """A key typed since the last line went in, so recently that the box
        may not show it yet: `_maybe_draft` would read the box as empty and
        a restart would lose what was typed."""
        since = max(agent.last_submit_at(), agent.launched_at())
        key = agent.last_key_at()
        return key > since and time.time() - key < ACCOUNT_KEY_ECHO_S

    def _auto_move_skip(self, agent) -> str:
        """Why this cut-off is not one to move the agent for, or ""."""
        spec = agent.spec
        if not agent.is_running():
            # stopped by hand: a move would only take effect at its next
            # start, with no carry-on line, so it is the user's to make
            return "the agent is stopped"
        at = agent.limit_resets_at()
        if (at and time.time() >= at
                and (agent.limit_reset_exact()
                     or agent.limit_window() not in SEVEN_DAY_WINDOWS)):
            # the plan-limit auto-continue carries it on where it is,
            # without spending another login. A weekly window's bare clock
            # may be days out (_check_limit_resets), so it proves nothing.
            return "its own limit has reset"
        cut = max(agent.limit_cut_off_at(), agent.limit_latched_at())
        switched = self._account_switched_at.get(spec.uid, 0.0)
        if switched and (cut <= switched
                         or agent.last_submit_at() <= switched):
            # nothing has run on this login yet: the banner of the login it
            # was moved off, drawn again by the resumed conversation
            return "a cut-off from before its last move"
        if spec.provider == "claude":
            info = transcripts.limit_cut_off(spec.cwd, spec.session_id)
            if info and info.get("synthetic"):
                return "the cut turn was Claude's own background notification"
            if info and info.get("auto") == "cancelled":
                said = info.get("auto_at") or 0.0
                esc = self._app_esc_at.get(agent.id, 0.0)
                if (said >= agent.session_started_at() and not (
                        esc and esc - 1 <= said <= esc + APP_ESC_WINDOW_S)):
                    # the user's Esc on Claude's own continue: they want it
                    # parked (_leave_to_claude)
                    return "the user cancelled Claude's own continue"
            if info and ((info.get("carried_on_at") or 0)
                         > agent.limit_latched_at()):
                # work written after the latch: it carried on (Claude's own
                # auto-continue, say), and the latch only waits for
                # _clear_carried_on_latches. "not cut_off" alone proves
                # nothing: a banner not flushed yet reads the same.
                return "the conversation carried on"
            if info and info.get("at") and info["at"] <= switched:
                return "a cut-off from before its last move"
        return ""

    def _retry_auto_move(self, ws_id: str, agent_id: str, uid: str,
                         key) -> None:
        """An automatic move the agent refused a moment ago, while the same
        cut-off still stands: again on the same readings, or on fresh ones
        once those are old."""
        wait = self._account_auto_wait.get(uid)
        if wait is None or wait[2] != key:
            return
        agent = self.manager.agent(ws_id, agent_id)
        if (self._closing or not self._account_auto_move or agent is None
                or not agent.is_limit_blocked()
                or agent.limit_cut_off_at() != key):
            self._account_auto_wait.pop(uid, None)
            return
        if time.time() - wait[4] > ACCOUNT_AUTO_FRESH_S:
            self._account_auto_wait.pop(uid, None)
            self._account_offer_seen.pop(uid, None)
            self._offer_account_switch(ws_id, agent_id)
            return
        self._auto_move(ws_id, agent, wait[3], key, wait[4])

    @staticmethod
    def _reset_text(at: float | None) -> str:
        """"at 17:31" today, "on Dec 05 at 09:00" later, "" when unknown."""
        if not at:
            return ""
        same_day = (time.strftime("%Y-%m-%d", time.localtime(at))
                    == time.strftime("%Y-%m-%d"))
        return ("at " + time.strftime("%H:%M", time.localtime(at))
                if same_day else
                "on " + time.strftime("%b %d at %H:%M", time.localtime(at)))

    @staticmethod
    def _account_label(provider: str, account_id: str) -> str:
        acc = accounts.find_account(provider, account_id)
        return acc.label if acc is not None else (account_id or "Main")

    def _show_account_offer(self, ws_id: str, agent, cands: list):
        from .account_switch_dialog import AccountSwitchDialog
        spec = agent.spec
        prov = providers.get(spec.provider)
        reset = self._reset_text(agent.limit_resets_at())
        dlg = AccountSwitchDialog(
            spec.name, spec.provider,
            prov.display if prov is not None else spec.provider,
            self._account_label(spec.provider, spec.account), reset,
            spec.model, cands,
            lambda acc_id, model, back, a=agent:
            self._fallback_switch(ws_id, a, acc_id, model, back),
            switch_back_default=self._account_switch_back, parent=self)
        dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        uid = spec.uid
        self._account_offers[uid] = dlg
        def ended(blocked, d=dlg):
            # the cut-off is over (it carried on, or the limit reset): the
            # offer is stale, and moving a working agent would be wrong
            if not blocked:
                try:
                    d.reject()
                except RuntimeError:
                    pass
        agent.limit_blocked_changed.connect(ended)

        def closed(_r, u=uid, d=dlg, a=agent):
            try:
                a.limit_blocked_changed.disconnect(ended)
            except (RuntimeError, TypeError):
                pass
            if self._account_offers.get(u) is d:
                self._account_offers.pop(u, None)
        dlg.finished.connect(closed)
        self._store_audit(
            f"ACCOUNT-OFFER agent={spec.name!r} provider={spec.provider} "
            f"to={','.join(c.account.label for c in cands)}")
        dlg.show()
        return dlg

    def _fallback_switch(self, ws_id: str, agent, account_id: str,
                         model: str, back: bool, auto: bool = False,
                         model_label: str = "",
                         effort: str | None = None) -> str:
        """The offer's Switch and continue, and the automatic move
        (`auto`): run `model` on `account_id` from the restart the move
        does, remember where to move back to when asked, and type the
        carry-on line once it is back up. `model_label` names a model the
        move changed and why, for the card's notice; `effort` replaces the
        effort too. Returns "" or why not (shown
        in the offer)."""
        if self.manager.agent(ws_id, agent.id) is None:
            return "This agent is gone."
        spec = agent.spec
        if account_id == spec.account:
            return "The agent already runs on that account."
        if not agent.is_limit_blocked():
            return ("This agent is no longer stopped by its usage limit, so "
                    "it stays where it is.")
        if agent.id in self._resume_pending or agent.submit_in_flight():
            return ("AI Hive is continuing this agent right now. Try again "
                    "in a minute if it stops again.")
        if spec.provider in ("openai", "muse") and not spec.session_id:
            # the CLI picks the id and AI Hive pins it a few seconds after
            # the session is written; without it the restart is a new chat
            return ("AI Hive has not seen this conversation's id yet. Try "
                    "again in a few seconds.")
        old = (spec.account, spec.model, spec.effort)
        reset_at = agent.limit_resets_at()
        blocked = agent.is_limit_blocked()
        key = self._ledger_key(agent) if blocked else None
        tries = agent.limit_attempts()
        running = agent.is_running()
        # an automatic move off a login it was itself moved to keeps the
        # plan to go back to where it started (_switch_agent_account drops
        # it); a move the user confirms follows the offer's checkbox
        prior = dict(spec.switch_back or {}) if auto else {}
        self.manager.set_agent_model(ws_id, agent.id, model, effort)
        if running:
            # before the switch: a stop that ends at once continues inside it
            self._account_continue.add(spec.uid)
        why = self._switch_agent_account(ws_id, agent, account_id)
        if why:
            self._account_continue.discard(spec.uid)
            self.manager.set_agent_model(ws_id, agent.id, old[1], old[2])
            return why
        label = self._account_label(spec.provider, account_id)
        if auto:
            # never silent: where it went, and why
            when = self._reset_text(reset_at)
            note = (f"[moved to the account {label}: "
                    f"{self._account_label(spec.provider, old[0])} ran out "
                    f"of usage{', resets ' + when if when else ''}")
            if model_label:
                note += f". Now on {model_label}"
            agent.notice(note + "]")
        if prior:
            if prior.get("account") != account_id:
                self.manager.set_agent_switch_back(ws_id, agent.id, prior)
            # else it is back where it started: nothing left to go back to
        elif back:
            exact = (agent.limit_reset_exact()
                     or agent.limit_window() not in SEVEN_DAY_WINDOWS)
            self.manager.set_agent_switch_back(
                ws_id, agent.id, account_fallback.switch_back_record(
                    old[0], old[1], old[2], reset_at, exact=exact))
        if key is not None:
            detail = (f"moved to the account {label}"
                      f"{' automatically' if auto else ''}")
            limit_ledger.record_outcome(self._ledger_dir(), key,
                                        limit_ledger.RESUMED, tries=tries,
                                        detail=detail)
            self._log_limit_outcome(agent, limit_ledger.RESUMED, tries, detail)
        self._store_audit(
            f"ACCOUNT-FALLBACK agent={spec.name!r} provider={spec.provider} "
            f"from={old[0] or 'main'} to={account_id or 'main'} "
            f"model={old[1] or 'default'}->{model or 'default'} "
            f"back={'yes' if back else 'no'} auto={'yes' if auto else 'no'}")
        return ""

    def _carry_on_after_switch(self, agent, since: float = 0.0,
                               left: int = ACCOUNT_CONTINUE_TRIES,
                               launch: float | None = None) -> None:
        """Type the carry-on line into an agent an account switch restarted,
        once its prompt is live and quiet. Gives up (and says so on the
        card) if it never gets there."""
        if self._closing or getattr(agent, "_disposing", False):
            return
        if since and agent.last_submit_at() > since:
            return      # the user sent their own line: that carries it on
        if launch is None:
            launch = agent.launched_at()
        elif agent.launched_at() != launch:
            return      # restarted meanwhile: not the conversation it moved
        if self._maybe_draft(agent):
            # the user is typing: their prompt is theirs to send, and
            # appending ours would submit both as one
            self._store_audit(f"ACCOUNT-CONTINUE-SKIP agent="
                              f"{agent.spec.name!r} (the user is typing)")
            card = self._card_for_agent(agent.id)
            if card is None or not card.has_draft():
                # only keys typed into a box that shows something (Codex's
                # empty-box hint reads as text): a stray key must not leave
                # it idle on the new login without a word
                agent.notice("[moved to another account; type to carry on]")
            return
        if (agent.is_running() and agent.prompt_ready()
                and not agent.is_busy() and not self._key_unechoed(agent)):
            def entered(ok: bool, a=agent) -> None:
                self._store_audit(f"ACCOUNT-CONTINUE agent={a.spec.name!r} "
                                  f"{'sent' if ok else 'NOT submitted'}")
                if not ok and a.typed_text_left():
                    a.notice(f"[the carry-on line was typed but its Enter "
                             f"could not go in. {LEFT_TEXT_HELP}]")
            if agent.nudge(ACCOUNT_CONTINUE_TEXT, entered):
                return
        if left <= 1 or not (agent.is_running() or agent.status
                             is AgentStatus.STARTING):
            self._store_audit(f"ACCOUNT-CONTINUE-SKIP agent="
                              f"{agent.spec.name!r} (its prompt never came "
                              f"back)")
            agent.notice("[moved to another account; type to carry on]")
            return
        QTimer.singleShot(
            ACCOUNT_CONTINUE_POLL_MS,
            lambda: self._carry_on_after_switch(agent, since, left - 1,
                                                launch))

    def _check_switch_backs(self, now: float) -> None:
        """Once a minute: an agent an account fallback moved, whose own
        login's limit should have reset by now, goes back when that login's
        reading shows room and it is idle (opt-in, app/account_fallback.py)."""
        if not self._account_switch_back or self._closing:
            return
        from .self_update_dialog import Job
        for agent in self.manager.all_agents():
            rec = agent.spec.switch_back
            uid = agent.spec.uid
            if (not rec or not account_fallback.switch_back_due(rec, now)
                    or self._switch_back_next.get(uid, 0) > now
                    or uid in self._switch_back_jobs
                    or uid in self._account_switching or agent.is_busy()):
                continue
            ws = self.manager.workspace_of(agent.id)
            acc = accounts.find_account(agent.spec.provider, rec["account"])
            if ws is None:
                continue
            if acc is None:
                self._store_audit(f"SWITCH-BACK-DROP agent="
                                  f"{agent.spec.name!r} (the account is no "
                                  f"longer in Accounts and Integrations)")
                self.manager.set_agent_switch_back(ws.id, agent.id, {})
                continue
            self._switch_back_next[uid] = (
                now + account_fallback.SWITCH_BACK_RETRY_S)
            read = self._read_account_usage
            job = Job(lambda a=acc: read(a), self,
                      name="ai-hive-switch-back", poll_ms=50)
            self._switch_back_jobs[uid] = job
            job.finished.connect(
                lambda usage, w=ws.id, a=agent.id, u=uid, r=dict(rec):
                self._on_switch_back_usage(w, a, u, usage, r))
            job.start()

    def _on_switch_back_usage(self, ws_id: str, agent_id: str, uid: str,
                              usage, read: dict | None = None) -> None:
        self._switch_back_jobs.pop(uid, None)
        if self._closing or not self._account_switch_back:
            return
        agent = self.manager.agent(ws_id, agent_id)
        if agent is None or not agent.spec.switch_back:
            return
        if read is not None and agent.spec.switch_back != read:
            return      # it moved meanwhile: this reading is another plan's
        rec = agent.spec.switch_back
        provider = agent.spec.provider
        room = (None if isinstance(usage, Exception)
                else account_fallback.has_room(provider, usage))
        now = time.time()
        if room is False:
            until = account_fallback.spent_until(provider, usage) or 0.0
            self._switch_back_next[uid] = max(
                now + account_fallback.SWITCH_BACK_RETRY_S,
                until + account_fallback.SWITCH_BACK_GRACE_S)
            return
        # an idle login reads "expired" (Claude) or a 401 (Codex) until a
        # CLI uses it again
        idle = getattr(usage, "error", "") in ("expired", "http 401")
        if room is None and not (idle and rec.get("reset_at")
                                 and rec.get("exact", True)):
            return      # no reading: moving on a guess could land it on a
            #             login still spent. The next look decides.
        # An idle login reads "expired" until a CLI uses it again, which
        # only the move back does: past its stated reset, go by the clock.
        model = rec.get("model") or (providers.user_default_model()
                                     if provider == "claude" else "")
        if model and any(f in model.lower() for f in
                         account_fallback.unavailable_models(provider, usage)):
            return      # that login has room, but not for its old model
        why = self._switch_back(ws_id, agent, rec)
        if why:
            # busy or asking something: look again in a minute
            self._switch_back_next[uid] = now + 60
            self._store_audit(f"SWITCH-BACK-WAIT agent={agent.spec.name!r} "
                              f"({why})")

    def _switch_back(self, ws_id: str, agent, rec: dict) -> str:
        """Move `agent` back to the login in `rec` with the model and effort
        it ran there. "" or why not."""
        spec = agent.spec
        blocked, running = agent.is_limit_blocked(), agent.is_running()
        if (agent.submit_in_flight() or agent.id in self._resume_pending
                or time.time() - agent.last_submit_at() < SWITCH_BACK_QUIET_S
                or (agent.turn_pending()
                    and agent.last_submit_at() > agent.limit_cut_off_at())):
            # a line just went in (the reset pass's continue, say) and its
            # turn may not show as busy yet
            return "a message just went in"
        old = (spec.model, spec.effort)
        self.manager.set_agent_model(ws_id, agent.id, rec["model"],
                                     rec["effort"])
        if running and blocked:
            self._account_continue.add(spec.uid)
        why = self._switch_agent_account(ws_id, agent, rec["account"])
        if why:
            self._account_continue.discard(spec.uid)
            self.manager.set_agent_model(ws_id, agent.id, *old)
            return why
        self.manager.set_agent_switch_back(ws_id, agent.id, {})
        label = self._account_label(spec.provider, rec["account"])
        agent.notice(f"[moved back to the account {label}: its usage limit "
                     f"has reset]")
        self._store_audit(f"SWITCH-BACK agent={spec.name!r} "
                          f"provider={spec.provider} "
                          f"to={rec['account'] or 'main'}")
        return ""

    def account_options(self) -> dict:
        """The account fallback switches, for Accounts and Integrations."""
        return {"account_auto_move": self._account_auto_move,
                "account_switch_back": self._account_switch_back,
                "review_account_fallback": self._review_account_fallback}

    def set_account_option(self, key: str, on: bool) -> None:
        on = bool(on)
        if key == "account_auto_move":
            self._account_auto_move = on
            # the user chose between moving and asking: off asks again,
            # even where an older session had turned the offer off
            self._account_offer = True
            if not on:
                # a move waiting on the agent becomes the offer, so the
                # user still gets to choose for that cut-off
                waiting = list(self._account_auto_wait.items())
                self._account_auto_wait.clear()
                for u, w in waiting:
                    self._account_offer_seen.pop(u, None)
                    self._offer_account_switch(w[0], w[1])
        elif key == "account_switch_back":
            self._account_switch_back = on
        elif key == "review_account_fallback":
            self._review_account_fallback = on
            self._apply_review_fallback()
        else:
            return
        self._store_audit(f"ACCOUNT-OPTION {key}={'on' if on else 'off'}")
        self._schedule_save()

    def _apply_review_fallback(self) -> None:
        """Write the login each reviewer runs on (the pill's) and the logins
        a reviewer may be retried on into every laned agent's reviewers
        file, or take the retry ones out (app/reviewers.py)."""
        self.manager.review_logins = account_fallback.reviewer_logins()
        self.manager.review_accounts = (
            account_fallback.reviewer_accounts()
            if self._review_account_fallback else {})
        if self.manager.reviewers_dir:
            self.manager.reapply_reviewers()

    def toggle_shortcuts_help(self) -> None:
        self.top_bar.options_panel.hide()
        if not close_if_open(getattr(self, "_shortcuts_help", None)):
            self._shortcuts_help = show_shortcuts_help(self)

    def toggle_event_log(self) -> None:
        """The Log button and Ctrl+Shift+L: open the window or close it."""
        if not close_if_open(self._event_log_window):
            self.open_event_log()

    def open_event_log(self) -> None:
        """Show the event log window (created on first use, then reused).
        Its links go through `_reveal_agent`, like the map's and the
        sidebar's."""
        if self.event_hub is None:
            return
        if self._event_log_window is None:
            win = EventLogWindow(self.event_hub, self,
                                 state=self._event_log_state)
            win.agentActivated.connect(self._reveal_agent)
            win.workspaceActivated.connect(self._reveal_workspace)
            win.stateChanged.connect(self._schedule_save)
            self._event_log_window = win
        bring_up(self._event_log_window)

    def toggle_conversation_search(self) -> None:
        """The search button and Ctrl+Shift+F: search from the selected
        agent, or close the window when that is where it already started."""
        win, origin = self._search_window, self._search_snapshot()
        if (win is not None and win.origin is not None
                and (win.origin.ws_id, win.origin.agent_id)
                == (origin.ws_id, origin.agent_id) and close_if_open(win)):
            return
        if win is None:
            win = self._search_window = ConversationSearchWindow(
                self._search_snapshot, self._found_action, self)
            win.openRequested.connect(self._open_found)
        bring_up(win)
        win.start_from(origin)

    def _search_snapshot(self) -> Snapshot:
        """Where a conversation search starts, and every workspace with the
        conversations its agents hold, read here for its worker thread."""
        rows = []               # (workspace id, its sidebar group)
        for node in self.manager.sidebar_layout():
            if node["type"] == "workspace":
                rows.append((node["id"], ""))
            else:
                rows += [(c, node["id"]) for c in node["children"]]
        places = []
        for order, (ws_id, group) in enumerate(rows):
            ws = self.manager.workspace(ws_id)
            if ws is not None:
                places.append(conversation_search.Place(
                    ws.id, ws.name, ws.project_path, group, order,
                    tuple(conversation_search.OpenAgent(
                        a.id, a.spec.name, a.spec.provider, a.spec.cwd,
                        a.spec.session_id, dict(a.spec.lane))
                        for a in ws.agents)))
        ws = self.manager.workspace(self.manager.active_id)
        page = self._pages.get(self.manager.active_id)
        # the maximized card when there is one: the focus can still sit on a
        # card hidden behind it
        card = page.return_card() if page is not None else None
        agent = card.agent if card is not None else None
        return Snapshot(ws.id if ws else "", ws.name if ws else "",
                        agent.id if agent else "",
                        agent.spec.name if agent else "", tuple(places))

    def _found_holder(self, conv) -> tuple:
        """(the agent to go to for a found conversation, whether it holds
        it) as of now. An agent holds its conversation running or stopped,
        and another one resuming it would truncate the transcript. One that
        only works in the conversation's lane keeps that lane from being
        revived. (None, False): it is free to resume."""
        for a in self.manager.all_agents():
            if (a.spec.session_id == conv.session_id
                    and a.spec.provider == conv.provider):
                return a, True
        mates = self._lane_in_use(conv.lane.lane_dict()) if conv.lane else ()
        return (mates[0] if mates else None), False

    def _found_action(self, conv) -> Action:
        """What the conversation search offers for `conv`."""
        agent, holds = self._found_holder(conv)
        if agent is not None:
            if holds:
                return Action(f"Go to {agent.spec.name}")
            how = ("type /resume in its card" if conv.provider == "claude"
                   and agent.spec.provider == "claude"
                   else "close that agent first")
            return Action(f"Go to {agent.spec.name}",
                          f"{agent.spec.name} works in this conversation's "
                          f"lane now. To go back to it, {how}.")
        if self.manager.workspace(conv.ws_id) is None:
            return Action("", "Its workspace is no longer in AI Hive.")
        if conv.lane and any(lanes.same_path(conv.lane.root, r)
                             for r in self._lane_retiring):
            return Action("", "Its lane is being removed. Try again in a "
                              "moment.")
        return Action("Resume…", "It ran in a lane, which is brought back."
                      if conv.lane else "")

    def _open_found(self, conv, title: str, query: str) -> None:
        """The conversation search's button: go to the agent that holds
        `conv`, with Ctrl+F on the same words when its card still has them,
        or open New Agent on a closed one."""
        agent, holds = self._found_holder(conv)
        if agent is None:
            if self._found_action(conv).label:
                self._on_add_terminal_clicked(conv.ws_id, resume=conv,
                                              resume_title=title)
            return
        ws = self.manager.workspace_of(agent.id)
        self._reveal_agent(ws.id, agent.id)
        card = self._pages[ws.id].card_for(agent.id)
        bar = getattr(card, "find_bar", None)
        if holds and bar is not None:
            bar.open(query)
            if not card.terminal.find_matches():
                bar.close_find()    # cleared or compacted away since

    def _reveal_workspace(self, ws_id: str) -> None:
        if self.manager.workspace(ws_id) is None:
            return
        self._open_workspace(ws_id)
        self.raise_()
        self.activateWindow()

    def _on_sidebar_workspace_selected(self, ws_id: str) -> None:
        """A click on a workspace (row or collapsed rail) opens it ready to
        type in the agent the user was last on there. Qt gives click focus
        before the row sees the press, so nothing takes it back afterwards."""
        self._open_workspace(ws_id)

    def _open_workspace(self, ws_id: str) -> None:
        """Switch to a workspace and focus the agent the user was last on
        there (`WorkspacePage.return_card`)."""
        page = self._pages.get(ws_id)
        # read before the switch: the stack moves focus into the new page by
        # itself, and that can land on another card
        card = page.return_card() if page is not None else None
        self.manager.set_active(ws_id)
        if self.sidebar.is_renaming(ws_id):
            return    # a double-click opened the inline rename, keep it
        if card is not None:
            self._focus_card(page, card)

    def _focus_card(self, page: WorkspacePage, card: TerminalCard) -> None:
        page.scroll.ensureWidgetVisible(card)
        # an inactive window delivers no FocusIn to record it
        page.remember_card(card)
        target = card.terminal or card.input or card
        target.setFocus(Qt.FocusReason.OtherFocusReason)

    def _reveal_agent(self, ws_id: str, agent_id: str) -> None:
        """The single 'click an agent -> reveal its card' primitive (used by the
        Agent/File Map, the sidebar agent dropdown and a plan's Open
        terminal): switch to the agent's workspace, scroll its terminal card
        into view, and focus it. Behind a maximized card it takes that one's
        place, or the click would show nothing."""
        if not agent_id:
            return
        self.manager.set_active(ws_id)
        page = self._pages.get(ws_id)
        if page is None:
            return
        card = page.card_for(agent_id)
        if card is None:
            return
        if page._solo_card is not None:
            page.maximize_card(card)
        self._focus_card(page, card)
        self.raise_()
        self.activateWindow()

    def _agents_for_ws(self, ws_id: str) -> list:
        """Live agents for a workspace — the sidebar's provider for its inline
        agent expansion (clicking the count badge lists them under the row)."""
        ws = self.manager.workspace(ws_id)
        return list(ws.agents) if ws is not None else []

    def _project_path_for_ws(self, ws_id: str) -> str:
        """Root folder for a workspace — the sidebar file explorer's provider
        (it scandirs this to build the inline tree)."""
        ws = self.manager.workspace(ws_id)
        return ws.project_path if ws is not None else ""

    def _on_sidebar_file_activated(self, ws_id: str, path: str) -> None:
        """A file row was clicked in the sidebar tree: open it with the OS
        default program and highlight it in place."""
        fsopen.open_path(path)
        self.sidebar.reveal_file(ws_id, path)

    def _reveal_file_in_tree(self, ws_id: str, path: str) -> None:
        """A file path was Ctrl+clicked in a conversation (already opened by the
        terminal). If that workspace's file tree is open, scroll to + highlight
        the file — the file<->conversation bridge. No-ops when the tree is
        closed (reveal only when the explorer is showing)."""
        self.sidebar.reveal_file(ws_id, path)

    def _on_stats_for_activity(self, ws_id: str, _stats: dict) -> None:
        # cheap refresh only (roster + log); the blocking git scan stays on the
        # slow poll timer, never on this high-frequency status-change path
        if self.activity_panel.is_open() and ws_id == self.manager.active_id:
            ws = self.manager.workspace(ws_id)
            if ws is not None:
                self.activity_panel.refresh(ws, with_git=False)

    @perf_section("activity")
    def _refresh_activity(self) -> None:
        if not self.activity_panel.is_open():
            return
        ws = self.manager.workspace(self.manager.active_id)
        if ws is not None:
            self.activity_panel.refresh(ws, with_git=True)  # slow path

    def _on_layout_changed(self, ws_id: str, layout: str) -> None:
        # keep the page's grid in sync when set_layout is driven from the model
        # (the page's own GridButton already applied it; set_layout is a no-op
        # if unchanged, so this can't loop)
        page = self._pages.get(ws_id)
        if page is not None and page._layout != layout:
            page.set_layout(layout)

    def _on_task_edited(self, agent_id: str, task: str) -> None:
        ws = self.manager.workspace(self.manager.active_id)
        if ws is None:
            return
        agent = self.manager.agent(ws.id, agent_id)
        if agent is not None:
            agent.set_task(task)

    def _on_terminal_added(self, ws_id: str, agent) -> None:
        page = self._pages.get(ws_id)
        if page is not None and page.card_for(agent.id) is None:
            card = page.add_agent(agent)
            if agent.spec.lane:
                card.set_lane_view(self.lane_service.view(agent.spec.uid))
            if page.isVisible():
                # the retile only posted its layout request; run it now so
                # the new card has its cell before the flush below
                page.grid.activate()
            else:
                # the retile changed every card's width on a page Qt will not
                # lay out; without this the new card (and its siblings) keep a
                # width their children would then paint at (see PageStack)
                self.stack.layout_hidden_page(page)
            # add_terminal starts the agent the moment this returns, and the
            # child paints at the size it is spawned at (see settle_layout).
            # A window never shown has no size to give: the first-run agent
            # is added before show(), and settle_layout sizes it at launch.
            if (card.is_pty and card.terminal is not None
                    and self.stack.isVisible()
                    and not self.stack.contentsRect().isEmpty()):
                card.terminal.flush_resize()
        self._watch_agent_name(agent)
        if agent.spec.lane:
            # after the add returns: by then the dialog has marked a lane
            # being created as pending, so the first poll skips its folder
            QTimer.singleShot(0, self, self._sync_lane_service)

    def _on_terminal_removed(self, ws_id: str, agent_id: str) -> None:
        page = self._pages.get(ws_id)
        if page is not None:
            card = page.card_for(agent_id)
            if card is not None and card is self._focused_card:
                self._focused_card = None
            page.remove_agent(agent_id)
            if not page.isVisible():
                self.stack.layout_hidden_page(page)   # the retile widened the rest
            # a closed agent with reviewers of its own leaves the tip
            self._refresh_reviewers_tip(ws_id)
        # the last laned card closed: the service stops and says so
        self._sync_lane_service()

    def _on_workspace_path_changed(self, ws_id: str, path: str) -> None:
        page = self._pages.get(ws_id)
        if page is not None:
            page.set_path_text(path)
            # the old folder's GitHub activity is not this one's
            self._repo_activity.pop(ws_id, None)
            page.reset_repo_activity()
        # the new folder may or may not be in a git repository
        self._refresh_workspace_lane_toggles(ws_id)
        self._read_repo_state(ws_id)
        self.sidebar.set_row_folder(ws_id, os.path.basename(path) or path)
        # the file explorer re-roots at the new folder (drop stale sub-expansion)
        self.sidebar.reset_file_tree(ws_id)
        for card in (page.cards if page is not None else []):
            if card.is_pty:
                card.terminal.set_base_dir(getattr(card.agent.spec, "cwd", "")
                                           or path)
        # the board moved folders — repoint the panel if it's showing this ws
        if self.activity_panel.is_open() and ws_id == self.manager.active_id:
            ws = self.manager.workspace(ws_id)
            if ws is not None:
                self.activity_panel.set_workspace(ws)

    # --------------------------------------------------------- folder access ---

    def _open_workspace_folder(self, ws_id: str) -> None:
        ws = self.manager.workspace(ws_id)
        if ws and os.path.isdir(ws.project_path):
            fsopen.open_path(ws.project_path)
        elif ws:
            QMessageBox.warning(self, "AI Hive",
                                f"Folder not found:\n{ws.project_path}")

    def _open_workspace_terminal(self, ws_id: str) -> None:
        """The header's terminal button: a plain Windows Terminal in the
        workspace folder, for the user's own commands. It gets the agents'
        environment, so a claude started in it is not taken for a nested
        session, and the ignore-Ctrl+C flag is cleared first, or Ctrl+C
        would reach nothing running in it."""
        ws = self.manager.workspace(ws_id)
        if ws is None:
            return
        if not os.path.isdir(ws.project_path):
            QMessageBox.warning(self, "AI Hive",
                                f"Folder not found:\n{ws.project_path}")
            return
        enable_ctrl_c_for_children()
        why = fsopen.open_terminal(ws.project_path, env=agent_environment())
        if why:
            QMessageBox.warning(self, "AI Hive",
                                f"Could not open a terminal in:\n"
                                f"{ws.project_path}\n\n{why}")

    def _open_workspace_repo(self, ws_id: str) -> None:
        ws = self.manager.workspace(ws_id)
        if ws is None:
            return
        if not os.path.isdir(ws.project_path):
            QMessageBox.warning(self, "AI Hive",
                                f"Folder not found:\n{ws.project_path}")
            return
        url = repo_activity.origin_url(ws.project_path)
        if url:
            if not fsopen.open_url(url):
                QMessageBox.warning(self, "AI Hive",
                                    f"Could not open repository in a browser:\n{url}")
        else:
            QMessageBox.information(
                self, "AI Hive",
                f"No GitHub origin remote found for:\n{ws.project_path}")
            # the header was out of date: offer Connect if there is no origin
            self._probe_repo_state([ws_id])

    # Open repo vs Connect to repo. The probe runs git (when the folder is
    # in a repository at all), so it stays off the GUI thread, one worker
    # for any number of workspaces, like the activity fetch.

    def _read_repo_state(self, ws_id: str) -> None:
        """A new page or folder: the label from the git config file at once
        (repo_activity.config_has_origin), so the header has its final
        width before its first layout, then git's own answer behind it."""
        ws = self.manager.workspace(ws_id)
        page = self._pages.get(ws_id)
        if ws is None or page is None:
            return
        has_origin = repo_activity.config_has_origin(ws.project_path)
        if has_origin is not None:
            page.set_repo_connected(has_origin)
        self._probe_repo_state([ws_id])

    def _probe_repo_state(self, ws_ids) -> None:
        jobs = []
        for ws_id in ws_ids:
            ws = self.manager.workspace(ws_id)
            if ws is None or ws_id not in self._pages:
                continue
            if ws_id in self._repo_state_busy:
                self._repo_state_again.add(ws_id)
                continue
            self._repo_state_busy.add(ws_id)
            jobs.append((ws_id, ws.project_path))
        if not jobs:
            return
        probe = self._repo_state_probe

        def run() -> None:
            for ws_id, path in jobs:
                try:
                    state = probe(path)
                except Exception:   # never leave a workspace "busy"
                    state = repo_activity.STATE_UNKNOWN
                try:
                    self.repoStateLoaded.emit(ws_id, path, state)
                except RuntimeError:   # the window is gone
                    return

        threading.Thread(target=run, name="github-repo-state",
                         daemon=True).start()

    def _on_repo_state_loaded(self, ws_id: str, path: str, state: str) -> None:
        self._repo_state_busy.discard(ws_id)
        again = ws_id in self._repo_state_again
        self._repo_state_again.discard(ws_id)
        ws = self.manager.workspace(ws_id)
        page = self._pages.get(ws_id)
        if ws is None or page is None or self._closing:
            return
        if ws.project_path != path or again:
            # the folder changed, or something (a Connect) asked again
            # while this was in flight: this answer may be stale
            self._probe_repo_state([ws_id])
            return
        if state == repo_activity.STATE_UNKNOWN:
            return
        connected = state != repo_activity.STATE_NONE
        if connected and not page.repo_connected:
            # the cached "no origin" answer is not this repository's activity
            self._repo_activity.pop(ws_id, None)
            page.reset_repo_activity()
        page.set_repo_connected(connected)
        # a test workflow may have arrived since (a sync, a merge)
        self._refresh_workspace_lane_toggles(ws_id)

    def _connect_workspace_repo(self, ws_id: str, url: str = "") -> bool:
        """Connect to repo: ask for a GitHub URL, then check it and add it
        as origin on a worker (repo_activity.connect_origin). A failure
        says why and opens the dialog again with the same URL. True when
        the connect started (the user did not cancel)."""
        ws = self.manager.workspace(ws_id)
        if ws is None or self._connect_progress is not None:
            return False
        if not os.path.isdir(ws.project_path):
            QMessageBox.warning(self, "AI Hive",
                                f"Folder not found:\n{ws.project_path}")
            return False
        dialog = ConnectRepoDialog(ws.project_path, url, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return False
        url = dialog.url()
        path = ws.project_path
        runner = self._repo_connect_runner
        if runner is None:
            from app import workspace_sync
            runner = workspace_sync.sync_runner
        progress = QProgressDialog(
            f"Connecting to {repo_activity.github_repo_url(url) or url}\u2026",
            "", 0, 0, self)
        progress.setWindowTitle("Connecting to GitHub")
        progress.setCancelButton(None)
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(0)
        progress.show()
        self._connect_progress = progress

        def run() -> None:
            try:
                error = repo_activity.connect_origin(path, url, runner)
            except Exception as exc:
                error = f"Could not connect the repository: {exc}"
            try:
                self.repoConnectFinished.emit(ws_id, path, url, error)
            except RuntimeError:   # the window is gone
                pass

        threading.Thread(target=run, name="github-repo-connect",
                         daemon=True).start()
        return True

    def _on_repo_connect_finished(self, ws_id: str, path: str, url: str,
                                  error: str) -> None:
        if self._connect_progress is not None:
            self._connect_progress.close()
            self._connect_progress.deleteLater()
            self._connect_progress = None
        if self._closing:
            return
        # git init may have made the folder a repository (Lanes), and the
        # header reads the new origin either way
        self._refresh_workspace_lane_toggles(ws_id)
        self._probe_repo_state([ws_id])
        # a Connect from the Sync with GitHub window syncs the folder next
        then_sync = self._connect_then_sync.pop(ws_id, None)
        if not error:
            if then_sync:
                self._sync_connected_workspaces(then_sync)
            return
        QMessageBox.warning(self, "Could not connect the repository",
                            error)
        ws = self.manager.workspace(ws_id)
        if (ws is not None and ws.project_path == path
                and self._connect_workspace_repo(ws_id, url)):
            if then_sync:
                self._connect_then_sync[ws_id] = then_sync
        elif then_sync:
            self._sync_box_row_busy(then_sync, "")

    def _load_repo_activity(self, ws_id: str) -> None:
        """The dropdown opened. It already shows the cached list (or the
        loading line); fetch only when there is no good copy for this folder
        or it is older than repo_activity.STALE_AFTER_S. A fresh result
        rebuilds the menu in place, even while it is open."""
        ws = self.manager.workspace(ws_id)
        if ws is None:
            return
        entry = self._repo_activity.get(ws_id)
        if (entry is not None and entry["path"] == ws.project_path
                and not entry["result"]["error"]
                and time.monotonic() - entry["at"]
                < repo_activity.STALE_AFTER_S):
            return
        self._fetch_repo_activity([ws_id])

    def start_repo_activity_prefetch(self) -> None:
        """Fill every workspace's Open repo dropdown once, in the background,
        after the restored agents have had the machine for a few seconds.
        OPT-IN, called by main.py only, like start_usage_polling: the smoke
        suite must never touch the network."""
        QTimer.singleShot(repo_activity.PREFETCH_DELAY_MS, self,
                          self._prefetch_repo_activity)

    def _prefetch_repo_activity(self) -> None:
        if self._closing:
            return
        active = self.manager.active_id
        # the workspace on screen first: it's the dropdown most likely opened
        ids = sorted((w.id for w in self.manager.workspaces),
                     key=lambda ws_id: ws_id != active)
        self._fetch_repo_activity(
            [ws_id for ws_id in ids if ws_id not in self._repo_activity])

    def _fetch_repo_activity(self, ws_ids: list[str]) -> None:
        """Fetch each workspace's activity in turn on ONE worker thread, so a
        prefetch of many workspaces never opens many connections at once."""
        jobs = []
        for ws_id in ws_ids:
            ws = self.manager.workspace(ws_id)
            if ws is None or ws_id in self._repo_activity_busy:
                continue
            self._repo_activity_busy.add(ws_id)
            jobs.append((ws_id, ws.project_path))
        if not jobs:
            return
        fetch = self._repo_activity_fetch

        def run() -> None:
            for ws_id, path in jobs:
                try:
                    result = fetch(path)
                except Exception as exc:  # never leave a workspace "busy"
                    result = {"pull_requests": [], "commits": [],
                              "repo_url": "",
                              "error": f"Could not load GitHub activity: {exc}"}
                try:
                    self.repoActivityLoaded.emit(ws_id, path, result)
                except RuntimeError:   # the window is gone
                    return

        threading.Thread(target=run, name="github-repo-activity",
                         daemon=True).start()

    def _on_repo_activity_loaded(self, ws_id: str, path: str,
                                 result: dict) -> None:
        self._repo_activity_busy.discard(ws_id)
        ws = self.manager.workspace(ws_id)
        if ws is None:
            return
        if ws.project_path != path:
            # the folder changed while this was in flight: fetch the new one
            self._fetch_repo_activity([ws_id])
            return
        old = self._repo_activity.get(ws_id)
        if (result["error"] and old is not None and old["path"] == path
                and not old["result"]["error"]):
            # a failed refresh (offline, rate limited) keeps the last good
            # list, still stale, so the next click tries again
            return
        self._repo_activity[ws_id] = {"path": path, "at": time.monotonic(),
                                      "result": result}
        page = self._pages.get(ws_id)
        if page is not None:
            page.show_repo_activity(result["pull_requests"], result["commits"],
                                    result["error"], result["repo_url"])

    @staticmethod
    def _repo_remote_url(remote: str) -> str:
        """Convert a GitHub origin URL (HTTPS or SSH) to its browser URL."""
        return repo_activity.browser_url(remote)

    def _change_workspace_folder(self, ws_id: str) -> None:
        ws = self.manager.workspace(ws_id)
        if ws is None:
            return
        if self.plans.going(ws_id) and lanes.find_repo_root(ws.project_path):
            # its lanes and its merges belong to this folder's repository.
            # One that was moved or renamed can be pointed at again: until
            # then the header has no Plans button to cancel it with
            self._lane_message(
                "Folder not changed",
                f"A plan is at work in {ws.name}. Let it finish or cancel "
                f"it before you change the folder.")
            return
        start = ws.project_path if os.path.isdir(ws.project_path) \
            else os.path.expanduser("~")
        path = QFileDialog.getExistingDirectory(
            self, "Choose the workspace folder", start)
        if path:
            self.manager.set_workspace_path(ws_id, path)

    # --------------------------------------------------------- user flows ---

    def _make_folder(self, path: str) -> str | None:
        """Make `path` and any missing folders above it, for New Workspace.
        Returns the topmost folder it made ("" when `path` was there
        already), which a failed clone removes again, or None after warning
        that the folder could not be made."""
        made = path
        while (os.path.dirname(made) != made
               and not os.path.exists(os.path.dirname(made))):
            made = os.path.dirname(made)
        if os.path.exists(made):
            made = ""
        try:
            os.makedirs(path, exist_ok=True)
        except OSError as exc:
            QMessageBox.warning(
                self, "AI Hive",
                f"Could not create the folder:\n{path}\n\n"
                f"{exc.strerror or exc}")
            return None
        return made

    def _start_team(self, ws, team) -> None:
        """Open the team New Workspace picked (app/lane_team.py) in the new
        workspace: its reviewers first, then the integrator, then the
        implementers, each through the path New Agent's Own lane takes. The
        integrator gets its role before its worktree exists, like a Make
        integrator that waits for its lane, so its first launch already
        carries the role; a lane that then fails takes the role back
        (_on_lane_created)."""
        team = lane_team.clean_team(team)
        if not team:
            return
        for role, rs in lane_team.workspace_reviewers(team).items():
            self.manager.set_workspace_reviewers(ws.id, role, rs)
        if not lane_team.agent_count(team):
            return
        repo = lanes.find_repo_root(ws.project_path)
        if repo and not lanes.start_ref(repo, lanes.default_base(repo)):
            # `git init` or a clone of an empty repository. Every lane would
            # fail, and the whole team would start in one shared checkout
            self._lane_message(
                "Team not opened",
                "This repository has no commits yet, and a lane needs one to "
                "start from. Make the first commit, then open the agents "
                "with New Agent and tick Own lane.")
            return
        muse = any(r["provider"] == "muse" and r["count"]
                   for r in team["rows"])
        if muse and (not lanes.same_path(repo, ws.project_path)
                     or _muse_lane_blocked(repo)):
            # only a clone gets here (the dialog knows an existing folder).
            # In the workspace folder they would share one checkout, which
            # is not what was picked, so they are left out
            for row in team["rows"]:
                if row["provider"] == "muse":
                    row["count"] = 0
            self._lane_message(
                "Muse agents not opened",
                "This repository tracks its own AGENTS.md, the file Muse "
                "reads its rules from, so a Muse agent can't have a lane "
                "here. The rest of the team was opened. New Agent can still "
                "add a Muse agent without a lane.")
        resolve = functools.cache(providers.resolve_program)
        registry = accounts.load()

        def open_one(provider, model, effort, own=(), role=""):
            kind = next(k for k, key in AI_KINDS.items() if key == provider)
            default = self._agent_default
            mode = (default.get("permission_mode", "")
                    if default.get("kind") == kind.value else "")
            spec = build_spec(kind, self.manager.next_agent_name(ws.id),
                              cwd=ws.project_path, model=model, effort=effort,
                              permission_mode=mode, resolve=resolve)
            if (provider in accounts.SWITCHABLE
                    and len(registry.accounts(provider)) > 1):
                spec.account = registry.active(provider)
            # before the add, whose own save and prompt then carry them
            spec.reviewers = list(own)
            return self._add_new_agent(ws, spec, repo, role=role)

        if team["integrator"]:
            if open_one("claude", team["integrator_model"],
                        team["integrator_effort"],
                        role="integrator") is None:
                return
        shared = self.manager.workspace_reviewers(ws.id, "lane")
        for row in team["rows"]:
            own = row["reviewers"] if team["own_reviewers"] else []
            if own == shared:
                own = []        # the workspace's list says the same
            for _ in range(row["count"]):
                if open_one(row["provider"], row["model"], row["effort"],
                            own) is None:
                    return

    def _on_add_workspace_clicked(self) -> None:
        start_dir = os.path.expanduser("~")
        active = self.manager.workspace(self.manager.active_id)
        if active and os.path.isdir(active.project_path):
            start_dir = active.project_path
        dialog = NewWorkspaceDialog(start_dir, self,
                                    lanes_forced=self._agent_lanes,
                                    default=self._workspace_default,
                                    agent_default=self._agent_default)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        data = dialog.result_data()
        default = dialog.default_setup()
        if default is not None:
            # the user's tick: saved even if the workspace can't be made
            self._workspace_default = default
            self._schedule_save()
        if data["mode"] == "folder":
            path, name = data["path"], data["name"]
            if data.get("create"):
                # Windows drops trailing dots and spaces from each folder it
                # makes, and makedirs then fails below a trimmed parent
                # (leaving it behind): trim them all first, and save the
                # folder that exists, since agent cwds and Claude's
                # transcripts key on its path
                path = _windows_folder_path(path)
                name = os.path.basename(path) or "Workspace"
                if self._make_folder(path) is None:
                    return
            elif not os.path.isdir(path):
                QMessageBox.warning(
                    self, "AI Hive",
                    f"That path is a file, not a folder:\n{path}"
                    if os.path.exists(path) else
                    "Choose an existing project folder, or type the full "
                    "path of a new one on a drive that is there.")
                return
            ws = self.manager.create_workspace(name, path,
                                               lanes=data["lanes"])
            self.manager.set_active(ws.id)
            self._start_team(ws, data.get("team"))
            self.sidebar.begin_rename(ws.id)
            return

        remote = data["url"]
        repo_url = self._repo_remote_url(remote)
        parts = [part for part in urlparse(repo_url).path.split("/") if part]
        name = data["name"].strip()
        parent = data["parent"].strip()
        want_lanes = data["lanes"]
        if not repo_url or len(parts) != 2:
            QMessageBox.warning(self, "AI Hive",
                                "Enter a GitHub repository URL with an owner and repository name.")
            return
        create = bool(data.get("create"))
        if create:
            # trimmed as on the folder page, so the destination below is
            # the folder Windows really makes
            parent = _windows_folder_path(parent)
        if not name or not parent or not (create or os.path.isdir(parent)):
            QMessageBox.warning(
                self, "AI Hive",
                f"That path is a file, not a folder:\n{parent}"
                if name and parent and os.path.exists(parent) else
                "Enter a workspace name and choose a clone folder: an "
                "existing one, or the full path of a new one on a drive "
                "that is there.")
            return
        folder_name = re.sub(r'[<>:"/\\|?*]', "_", name).rstrip(" .")
        if not folder_name or folder_name in {".", ".."}:
            QMessageBox.warning(self, "AI Hive", "Enter a valid workspace name.")
            return
        destination = os.path.abspath(os.path.join(parent, folder_name))
        if os.path.exists(destination):
            QMessageBox.warning(
                self, "AI Hive",
                f"The clone destination already exists:\n{destination}")
            return
        made = ""   # the topmost folder made here, removed if the clone fails
        if create:
            made = self._make_folder(parent)
            if made is None:
                return

        # this attempt's team, set even when empty, so an abandoned
        # attempt's never reaches a retry
        self._pending_team[os.path.normcase(destination)] = \
            data.get("team") or {}
        progress = QProgressDialog(
            f"Cloning {repo_url}…", "", 0, 0, self)
        progress.setWindowTitle("Creating GitHub workspace")
        progress.setCancelButton(None)
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(0)
        progress.show()
        self._clone_progress = progress

        def clone() -> None:
            error = clone_default_branch(remote, destination)
            # a success with no folder adds no workspace either (see
            # _on_workspace_clone_finished), so it takes the folders back too
            if made and (error or not os.path.isdir(destination)):
                _remove_empty_folders(parent, made)
            self.workspaceCloneFinished.emit(name, destination, repo_url,
                                             error, want_lanes)

        threading.Thread(target=clone, name="github-workspace-clone",
                         daemon=True).start()

    def _on_workspace_clone_finished(self, name: str, path: str,
                                     repo_url: str, error: str,
                                     want_lanes: bool = False) -> None:
        if self._clone_progress is not None:
            self._clone_progress.close()
            self._clone_progress.deleteLater()
            self._clone_progress = None
        # this clone's team, whatever happens: a retry starts fresh
        team = self._pending_team.pop(os.path.normcase(path), None)
        if error:
            QMessageBox.warning(self, "GitHub clone failed", error)
            return
        if not os.path.isdir(path):
            QMessageBox.warning(self, "GitHub clone failed",
                                "Git reported success, but the cloned folder was not found.")
            return
        ws = self.manager.create_workspace(name, path, lanes=want_lanes)
        self.manager.set_active(ws.id)
        self._start_team(ws, team)

    # ------------------------------------------------- sync with GitHub ---
    # Fetch and fast-forward every workspace's folder from the branch it
    # tracks (app/workspace_sync.py has the rules). Two things start it: the
    # user's click on the sidebar's sync button, and, with Options > Sync
    # workspaces with GitHub at launch on, `start_workspace_sync_at_launch`
    # once the launch has settled. The git calls go through
    # `_workspace_sync_runner`, which only main.py arms
    # (`arm_workspace_sync`); tests arm their own.
    #
    # Each workspace gets a notice over its grid (WorkspacePage.SyncNotice):
    # gold while its code updates, then green with what it pulled. A sync
    # the user clicked shows it for every workspace, from "checking" on, and
    # opens a summary when a folder needs attention. The launch sync is
    # quiet: only a workspace it actually updates, or one GitHub is ahead of
    # that it could not update, gets a notice, and nothing pops up.

    # the launch sync: never sooner than this after main.py arms it (the
    # restored agents, the repo prefetch at 8 s and the usage poll go first)
    WS_SYNC_LAUNCH_MIN_MS = 15_000
    WS_SYNC_LAUNCH_POLL_MS = 1000
    # ...the launch must look settled this many polls in a row
    WS_SYNC_LAUNCH_QUIET_POLLS = 3
    # ...and an agent that never shows a prompt stops holding it back after
    # this long (a stuck CLI must not cancel the sync for the whole session)
    WS_SYNC_LAUNCH_MAX_WAIT_MS = 180_000
    WS_SYNC_BOOT_MAX_S = 90.0
    # how long each notice stays before it fades
    WS_SYNC_OK_MS = 5000
    WS_SYNC_CURRENT_MS = 3000
    WS_SYNC_WARN_MS = 10_000

    def start_workspace_sync_at_launch(self) -> None:
        """Arm the launch sync behind the Options switch. Called by main.py
        only, after the launch: the suite shares the factory and must never
        fetch. Polls `_launch_settled` and syncs once it holds; the switch
        is read when that moment comes, so turning it on meanwhile counts."""
        if getattr(self, "_ws_sync_launch_timer", None) is not None:
            return
        self._ws_sync_armed = True
        self._ws_sync_launch_from = time.monotonic()
        self._ws_sync_quiet = 0
        timer = QTimer(self)
        timer.setInterval(self.WS_SYNC_LAUNCH_POLL_MS)
        timer.timeout.connect(self._ws_sync_launch_tick)
        self._ws_sync_launch_timer = timer
        timer.start()

    def _ws_sync_launch_tick(self) -> None:
        timer = self._ws_sync_launch_timer
        if self._closing:
            timer.stop()
            return
        waited = (time.monotonic() - self._ws_sync_launch_from) * 1000
        if waited < self.WS_SYNC_LAUNCH_MIN_MS:
            return
        late = waited >= self.WS_SYNC_LAUNCH_MAX_WAIT_MS
        if not late and not self._launch_settled():
            self._ws_sync_quiet = 0
            return
        self._ws_sync_quiet += 1
        if not late and self._ws_sync_quiet < self.WS_SYNC_LAUNCH_QUIET_POLLS:
            return
        timer.stop()
        if self._workspace_auto_sync:
            self.sync_all_workspaces(auto=True)

    def _launch_settled(self) -> bool:
        """Nothing the launch started is still running: every queued agent
        has started, every AI agent shows its prompt, the startup limit scan
        is done, no layout is pending, and AI Hive's own update check is not
        busy in its folder."""
        if (self._launch_queue or self._startup_scan is not None
                or self.stack.layout_pending()
                or getattr(self, "_app_auto_job", None) is not None):
            return False
        now = time.time()
        for agent in self.manager.all_agents():
            if agent.status is AgentStatus.STARTING:
                return False
            if (agent.spec.kind in AI_KINDS and agent.is_running()
                    and not agent.prompt_ready()
                    and now - agent.session_started_at()
                    < self.WS_SYNC_BOOT_MAX_S):
                return False
        return True

    def _on_workspace_auto_sync_toggled(self, enabled: bool) -> None:
        """User flipped "Sync workspaces with GitHub at launch". An additive
        optional key under "ui" (no SESSION_VERSION bump). Switched on after
        the launch sync's moment has passed, it syncs once now, like the
        AI Hive update switch checks at once."""
        self._workspace_auto_sync = bool(enabled)
        self._schedule_save()
        timer = getattr(self, "_ws_sync_launch_timer", None)
        if (enabled and getattr(self, "_ws_sync_armed", False)
                and (timer is None or not timer.isActive())):
            self.sync_all_workspaces(auto=True)

    def arm_workspace_sync(self, runner=None) -> None:
        """Let the sync button and the launch sync reach GitHub. Called from
        main.py alone, like `arm_self_update`: the suite shares the factory
        and must never fetch or merge into a folder it did not make. Tests
        pass a runner of their own; unarmed, the button does nothing."""
        from app import workspace_sync
        self._workspace_sync_runner = runner or workspace_sync.sync_runner

    def _app_updating(self) -> bool:
        """AI Hive is fetching or merging in its own folder right now: the
        background update, the version button's check, or its dialog."""
        return any(getattr(self, name, None) is not None for name in (
            "_app_auto_job", "_app_update_job", "_self_update_dialog"))

    def sync_all_workspaces(self, auto: bool = False) -> bool:
        """Start a sync of every workspace. False when one is running, the
        sync is not armed, or there is nothing to sync. `auto` is the launch
        sync: quiet notices and no summary dialog.

        Two steps. A worker reads every folder (`workspace_sync.plan`), then
        each repository's checkouts sync on that repository's lane queue
        (`LaneOps.submit`, not exclusive), where the lane service's base
        fetch runs too, so the two never race for the repo's ref locks. The
        fast-forward holds the repository's lane lock. Only the folders
        connected to a repository are synced; the rest come back as
        NOT_CONNECTED, which the results window offers to connect."""
        folders = [(ws.id, ws.name, ws.project_path)
                   for ws in self.manager.workspaces]
        return self._start_workspace_sync(folders, auto)

    def _start_workspace_sync(self, folders, auto: bool = False,
                              connect: bool = False) -> bool:
        """`sync_all_workspaces` for the given [(ws id, name, folder)].
        `connect` is the sync of folders the user just connected from the
        results window: it ties each to its remote first
        (`workspace_sync.link_upstream`) and reports into that window."""
        from app import workspace_sync
        from .self_update_dialog import Job

        if (getattr(self, "_workspace_sync_job", None) is not None
                or self._closing):
            return False
        runner = getattr(self, "_workspace_sync_runner", None)
        if runner is None:
            return False
        if not folders:
            return False
        state = {"auto": auto, "runner": runner, "plan": None, "left": 0,
                 "pairs": [], "app_busy": self._app_updating(),
                 "connect": connect}
        job = Job(lambda: workspace_sync.plan(runner, folders), self,
                  name="ai-hive-workspace-sync")
        job.finished.connect(
            lambda p, s=state: self._on_workspace_sync_planned(s, p))
        state["job"] = job
        self._workspace_sync_job = state
        self.sidebar.set_sync_busy(True)
        job.start()
        return True

    def _workspace_sync_progress(self, auto: bool):
        """The progress callback the sync's worker threads call."""
        signal = self.workspaceSyncProgress

        def progress(event, res) -> None:
            # a worker thread: the signal queues it to the GUI thread, with
            # a copy, since the worker keeps filling the result in
            try:
                signal.emit(event, dataclasses.replace(
                    res, names=list(res.names), ids=list(res.ids)), auto)
            except RuntimeError:        # the window is gone
                pass
        return progress

    def _on_workspace_sync_planned(self, state: dict, plan) -> None:
        from app import self_update, workspace_sync

        if getattr(self, "_workspace_sync_job", None) is not state:
            return
        auto = state["auto"]
        if not isinstance(plan, workspace_sync.Plan):
            self._on_workspaces_synced(plan, auto, state["connect"])
            return
        state["plan"] = plan
        progress = self._workspace_sync_progress(auto)
        workspace_sync.tell_unsyncable(plan, progress)
        groups = list(plan.groups.values())
        if not groups or self._closing:
            self._on_workspaces_synced(plan.finish(), auto, state["connect"])
            return
        state["left"] = len(groups)
        for items in groups:
            repo = items[0][1]
            # the fetch runs beside the lane service's; the fast-forward
            # holds the lock every lane create and remove holds
            self.lane_ops.submit(
                repo, workspace_sync.run_group, state["runner"], plan,
                items, self_update.REPO_DIR, progress, state["app_busy"],
                self.lane_ops.lock_for(repo), state["connect"],
                label="ws-sync", exclusive=False,
                callback=lambda got, err, s=state, it=items:
                    self._on_workspace_sync_group(s, it, got, err))

    def _on_workspace_sync_group(self, state: dict, items, got, err) -> None:
        from app import workspace_sync
        from app.workspace_sync import Outcome, Result

        if err is not None or not isinstance(got, list):
            got = [(key, Result(top, Outcome.FAILED,
                                f"The sync stopped unexpectedly: {err}"))
                   for key, top in items]
        state["pairs"] += got
        state["left"] -= 1
        if (state["left"] <= 0
                and getattr(self, "_workspace_sync_job", None) is state):
            self._on_workspaces_synced(
                state["plan"].finish(state["pairs"]), state["auto"],
                state["connect"])

    def _on_workspace_sync_progress(self, event: str, res, auto: bool) -> None:
        """Turn one progress event into the notice over each workspace on
        that folder."""
        from app import workspace_sync
        from app.workspace_sync import Outcome

        if self._closing or res.outcome is Outcome.NOT_CONNECTED:
            # a folder with no repository was never synced: no notice
            return
        source = res.upstream or "GitHub"
        notice = None                   # (state, text, hide after ms)
        if event == "checking":
            if not auto:
                notice = ("busy", "Checking GitHub for newer code", 0)
        elif event == "updating":
            notice = ("busy", f"Updating code from {source}", 0)
        elif res.outcome is Outcome.UPDATED:
            notice = ("ok", f"✓ Code updated: pulled "
                            f"{workspace_sync.commits_text(res.pulled)} "
                            f"from {source}", self.WS_SYNC_OK_MS)
        elif workspace_sync.needs_attention(res):
            notice = ("warn", f"Not synced. {res.detail}",
                      self.WS_SYNC_WARN_MS)
        elif not auto and res.outcome is Outcome.UP_TO_DATE:
            notice = ("ok", f"✓ Up to date with {source}",
                      self.WS_SYNC_CURRENT_MS)
        elif not auto:
            notice = ("info", f"Not synced. {res.detail}",
                      self.WS_SYNC_OK_MS)
        if notice is None:
            return
        for ws_id in res.ids:
            page = self._pages.get(ws_id)
            if page is not None:
                page.show_sync_notice(*notice)

    def _on_workspaces_synced(self, results, auto: bool = False,
                              connect: bool = False) -> None:
        from app import self_update, workspace_sync
        from app.cli_update import needs_update
        from app.workspace_sync import Outcome

        self._workspace_sync_job = None
        self.sidebar.set_sync_busy(False)
        how = "connect" if connect else "launch" if auto else "click"
        if not isinstance(results, list):
            self._audit_install(f"WS-SYNC stopped unexpectedly: {results}")
            results = None
        else:
            for res in results:
                self._audit_install(workspace_sync.audit_line(res, how))
        box = getattr(self, "_workspace_sync_box", None)
        if connect:
            # the folders just connected: their rows in the results window
            # take the outcome; a closed window leaves the notices to say it
            if box is not None:
                if results is None:
                    for ids in self._ws_sync_running_ids:
                        box.set_row_busy(ids, "")
                else:
                    box.replace_results(results)
                self._last_workspace_sync = box.results()
            elif results is not None:
                self._last_workspace_sync = results
        else:
            self._last_workspace_sync = results
        self._ws_sync_running_ids = []
        if self._closing:
            return
        QTimer.singleShot(0, self, self._start_pending_connect_sync)
        if results and any(r.outcome is Outcome.UPDATED for r in results):
            # the base moved under the lanes: show it without waiting a poll
            self.lane_service.poke()
            installed = self_update.read_installed_version()
            if needs_update(__version__, installed):
                self._note_app_restart_pending(installed)
        if auto or connect:
            return
        if results is None or any(
                r.outcome in (Outcome.SKIPPED, Outcome.FAILED,
                              Outcome.NOT_CONNECTED)
                for r in results):
            self._show_workspace_sync_results(results)

    def _show_workspace_sync_results(self, results) -> None:
        """The summary a clicked sync opens when a folder needs attention:
        every workspace's outcome, sorted into sections worst first
        (`app/widgets/sync_results.py`)."""
        from app.widgets.sync_results import SyncResultsDialog

        old = getattr(self, "_workspace_sync_box", None)
        if old is not None:
            old.close()
        box = SyncResultsDialog(results, self)
        box.connectRequested.connect(self._connect_from_sync_results)
        box.destroyed.connect(lambda *_, b=box: self._forget_sync_box(b))
        self._workspace_sync_box = box
        box.show()

    # Connect from the results window: the workspace header's Connect to
    # repo (Agent lanes untouched: it only adds origin), then a sync of that
    # folder alone that ties its branch to the remote
    # (workspace_sync.link_upstream). The row says Connecting, then Syncing,
    # then the result replaces it.

    def _sync_box_row_busy(self, ids, text: str) -> None:
        box = getattr(self, "_workspace_sync_box", None)
        if box is not None:
            box.set_row_busy(ids, text)

    def _connect_from_sync_results(self, ids) -> None:
        ids = [i for i in ids if self.manager.workspace(i) is not None]
        if not ids or any(i in self._connect_then_sync for i in ids):
            return
        if self._connect_workspace_repo(ids[0]):
            self._connect_then_sync[ids[0]] = ids
            self._sync_box_row_busy(ids, "Connecting\u2026")

    def _sync_connected_workspaces(self, ids) -> None:
        """Sync the folder just connected now, or once the sync running
        meanwhile is done."""
        self._sync_box_row_busy(ids, "Syncing\u2026")
        self._ws_sync_pending.append(list(ids))
        self._start_pending_connect_sync()

    def _start_pending_connect_sync(self) -> None:
        if (not self._ws_sync_pending or self._closing
                or getattr(self, "_workspace_sync_job", None) is not None):
            return
        batch, self._ws_sync_pending = self._ws_sync_pending, []
        folders, seen = [], set()
        for ids in batch:
            for ws_id in ids:
                ws = self.manager.workspace(ws_id)
                if ws is not None and ws_id not in seen:
                    seen.add(ws_id)
                    folders.append((ws.id, ws.name, ws.project_path))
        if self._start_workspace_sync(folders, connect=True):
            self._ws_sync_running_ids = batch
        else:
            # not armed (the suite), or nothing left: give the rows back
            for ids in batch:
                self._sync_box_row_busy(ids, "")

    def _forget_sync_box(self, box) -> None:
        # the box a second sync replaced is destroyed after the new one is
        # stored: only forget the one that is current
        if getattr(self, "_workspace_sync_box", None) is box:
            self._workspace_sync_box = None

    def _on_add_terminal_clicked(self, ws_id: str = "", resume=None,
                                 resume_title: str = "") -> None:
        # resume: the closed conversation the search found, to open it on
        # ws_id lets an empty grid slot request an agent for its own workspace;
        # default is the active workspace.
        ws = self.manager.workspace(ws_id) if ws_id else \
            self.manager.workspace(self.manager.active_id)
        if ws is None:
            return
        # per-workspace numbering: each workspace counts Agent 1, 2, 3…
        # busy_ids: conversations a running agent already holds. Never offer
        # them for resume (two agents on one transcript race/truncate it).
        # Asked again when the resume list arrives, after the dialog shows.
        # It looks the workspace up by id: the dialog outlives this call and
        # must not keep a deleted workspace alive.
        ws_id = ws.id

        def busy_ids() -> set:
            now = self.manager.workspace(ws_id)
            return {a.spec.session_id for a in (now.agents if now else ())
                    if a.is_running() and a.spec.session_id}
        free = MAX_AGENTS_PER_WORKSPACE - len(ws.agents)
        # found by a folder walk, not git: with no lane anywhere this dialog
        # must start no git process at all. It is the one lane-related read
        # that runs without a lane, and it decides whether the box appears.
        repo = lanes.find_repo_root(ws.project_path)
        dialog = AddTerminalDialog(self.manager.next_agent_name(ws.id), self,
                                   cwd=ws.project_path, busy_ids=busy_ids,
                                   max_count=free,
                                   lane_default=self.lane_default(ws),
                                   repo_root=repo,
                                   live_lane_roots=self._live_lane_roots,
                                   audit=self._store_audit,
                                   join_lanes=self._joinable_lanes(ws),
                                   agent_default=self._agent_default,
                                   role_holders=self._role_holders(ws),
                                   resume=resume, resume_title=resume_title)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        default = dialog.default_setup()
        if default:
            # the user's tick: saved even if no agent could be added
            self._agent_default = default
            self._schedule_save()
        revive = dialog.revive_lane()
        join = dialog.join_lane()
        if join is not None and not any(
                lanes.same_lane(lane, join)
                for _label, lane in self._joinable_lanes(ws)):
            # its last agent closed (or became the integrator) while the
            # dialog was open
            self._lane_message(
                "Lane not shared",
                f"The lane {join['branch']} can't be shared any more, so no "
                f"agent was added.")
            return
        # the user's tick decides; the toggles only set where it started
        new_lanes = dialog.wants_lane() and bool(repo)
        first = None
        for spec in dialog.result_specs(cwd=ws.project_path):
            agent = self._add_new_agent(ws, spec, repo if new_lanes else "",
                                        revive, join=join,
                                        role=dialog.role())
            if agent is None:
                break
            if first is None:
                first = agent
                # what Ctrl+Shift+T repeats next, in whatever workspace
                # a shared lane repeats as a lane of its own, never as
                # no lane at all
                self._last_agent_setup = setup_template(
                    spec, lane=dialog.wants_lane() or revive is not None
                    or join is not None)
                # asked of the dialog, not spec.resume: starting the agent
                # already cleared that
                pick = dialog.repeat_pick()
                if pick:
                    (self._last_agent_setup["model"],
                     self._last_agent_setup["effort"]) = pick
                self._schedule_save()
        # opening a terminal is for typing into it right away
        if first is not None:
            self._reveal_agent(ws.id, first.id)

    @staticmethod
    def _role_holders(ws) -> dict:
        """{role: the name of the agent that has it} for `ws`."""
        names = {a.spec.uid: a.spec.name for a in ws.agents}
        return {role: names[uid] for role, uid in (
            ("integrator", ws.integrator_uid), ("planner", ws.planner_uid))
            if uid in names}

    def _give_first_role(self, ws, agent, role: str) -> None:
        """The role the user ticked for an agent that was just added and has
        not started, so its first launch carries it. The integrator's lane is
        recorded by now but may still fail, which takes the role back
        (_on_lane_created)."""
        if self._role_holders(ws).get(role):
            agent.notice(f"[not made the {role}: this workspace got another "
                         f"one meanwhile]")
        elif role == "planner":
            self.planning.seat(ws, agent)
        elif self.manager.can_integrate(agent):
            agent.notice("[not the integrator: that needs a lane of its "
                         "own]")
        else:
            self._make_integrator(ws.id, agent)

    def _add_new_agent(self, ws, spec, lane_repo: str = "", revive=None,
                       join=None, role: str = ""):
        """Add one agent the user just asked for and start it, in a new
        lane of `lane_repo` when one is given (a failed plan leaves it in
        the workspace folder, and says so), or in the existing lane `join`
        (New Agent's Share lane). `role`: "integrator" or "planner", given
        before its first launch. Returns the agent, or None at the
        workspace's agent limit."""
        if join is not None:
            return self._add_lane_mate(ws, spec, join, role)
        plan = None
        if lane_repo:
            try:
                plan = lanes.plan_lane(lane_repo, ws.project_path, spec.name,
                                       spec.uid)
            except lanes.LaneError as exc:
                self._store_audit(f"LANE-FAIL {exc.code} agent="
                                  f"{spec.name!r}: {exc}")
            if plan is not None:
                # set BEFORE the add, so the add's own save carries it
                spec.lane = plan.lane_dict()
                spec.cwd = plan.cwd
        agent = self.manager.add_terminal(ws.id, spec,
                                          autostart=not spec.lane
                                          and not role)
        if agent is None:
            QMessageBox.warning(self, "AI Hive",
                                "This workspace is at its agent limit.")
            return None
        if plan is not None:
            self._create_lane(ws.id, agent, plan)
        elif revive is not None and spec.lane:
            self._revive_lane(ws.id, agent)
        elif lane_repo:
            agent.notice("[no lane: this agent works in the workspace "
                         "folder]")
        if role:
            self._give_first_role(ws, agent, role)
            if not spec.lane:
                agent.start()
        return agent

    def _add_lane_mate(self, ws, spec, lane: dict, role: str = ""):
        """A new agent in an existing lane: recorded before the add, so the
        add's own save and its lane hooks carry it, then started at once
        (the worktree is already there)."""
        spec.lane = lanes.clean_lane(lane)
        spec.cwd = lanes.lane_cwd(spec.lane, ws.project_path)
        agent = self.manager.add_terminal(ws.id, spec, autostart=not role)
        if agent is None:
            QMessageBox.warning(self, "AI Hive",
                                "This workspace is at its agent limit.")
            return None
        if role:
            self._give_first_role(ws, agent, role)
            agent.start()
        self._joined_lane(ws.id, agent, adopt=False)
        return agent

    def _joined_lane(self, ws_id: str, agent, adopt: bool) -> None:
        """What follows an agent's arrival in a lane it shares."""
        lane = agent.spec.lane
        mates = self.manager.lane_mates(agent)
        names = ", ".join(a.spec.name for a in mates) or "no other agent"
        self._store_audit(f"LANE-JOIN agent={agent.spec.name!r} "
                          f"root={lane['root']} branch={lane['branch']} "
                          f"with={names!r}" + (" adopt=1" if adopt else ""))
        agent.notice(f"[shares the lane {lane['branch']} with {names}]")
        if self.event_hub is not None:
            self.event_hub.lane_event(
                agent, f"joined the lane {lane['branch']} (shared with "
                       f"{names})",
                {"root": lane["root"], "branch": lane["branch"]})
        self._lanes_now_on(ws_id)
        self._sync_lane_service()
        self._push_lane_view(ws_id, agent)

    def _repeat_last_agent(self, ws_id: str = "") -> None:
        """Ctrl+Shift+T: open one agent in the active workspace set up like
        the last one opened through the New Agent dialog, in any workspace,
        without the dialog. Name and conversation are new. Its lane tick
        carries over only into a workspace that is a git repository's top
        folder: a folder inside a larger repository would copy all of it,
        which the dialog lets the user choose knowingly. Before the first
        agent it opens the dialog."""
        ws = self.manager.workspace(ws_id or self.manager.active_id)
        if ws is None:
            return
        spec = spec_from_template(self._last_agent_setup,
                                  self.manager.next_agent_name(ws.id),
                                  ws.project_path)
        # an AI CLI that is no longer installed needs a command typed in,
        # which only the dialog asks for (its _validate)
        if spec is None or (spec.kind in AI_KINDS and not spec.custom_command
                            and not providers.detected(AI_KINDS[spec.kind])):
            self._on_add_terminal_clicked(ws.id)
            return
        repo = ""
        if self._last_agent_setup.get("lane"):
            # a folder walk, no git, exactly like the dialog's
            root = lanes.find_repo_root(ws.project_path)
            if (root and spec.kind in LANE_KINDS
                    and lanes.same_path(root, ws.project_path)):
                repo = root
        agent = self._add_new_agent(ws, spec, repo)
        if agent is None:
            return
        if self._last_agent_setup.get("lane") and not repo:
            agent.notice("[no lane: this agent works in the workspace "
                         "folder]")
        self._reveal_agent(ws.id, agent.id)

    def _confirm_delete_workspace(self, ws_id: str) -> None:
        """The header's Delete workspace. It always asks first, an empty
        workspace included: the button sits among everyday ones and there is
        no undo. Its checkbox takes the project folder along
        (app/folder_delete.py), and starts unticked every time."""
        ws = self.manager.workspace(ws_id)
        if ws is None:
            return
        count = len(ws.agents)
        running = sum(1 for a in ws.agents if a.is_running())
        if not count:
            agents = "It has no agents."
        else:
            agents = ("Its agent" if count == 1 else f"Its {count} agents")
            if running:
                agents += (" (running)" if count == 1
                           else f" ({running} running)")
            agents += " will be closed."
        if self.plans.going(ws_id):
            agents += " Its plan ends too. What is merged stays merged."
        folder = os.path.abspath(ws.project_path)
        there = os.path.isdir(folder)
        why = self._folder_delete_blocked(folder, ws_id) if there else ""
        if why:
            agents += f" The project folder stays on disk: {why}."
        elif there:
            agents += (f" The project folder stays on disk unless you tick "
                       f"the box below.\n\n{folder}")
            if any(a.spec.lane for a in ws.agents):
                agents += ("\n\nIf a lane holds unfinished work, the folder "
                           "is kept even with the box ticked.")
        box = QMessageBox(
            QMessageBox.Icon.Question, "Delete workspace",
            f"Delete the workspace “{ws.name}”?\n{agents}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            self)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        # keep the Python reference, as in _confirm_ship
        also = None
        if there and not why:
            also = QCheckBox("Also move this folder and everything in it to "
                             "the Recycle Bin")
            box.setCheckBox(also)
        yes = box.exec() == QMessageBox.StandardButton.Yes
        with_folder = yes and also is not None and also.isChecked()
        box.deleteLater()
        if not yes:
            return
        # read before the agents go: the folder waits for all of them
        all_pids = [p for a in ws.agents
                    for p in self._lane_retire_args(a)[1]]
        uids = {a.spec.uid for a in ws.agents}
        roots = {a.spec.lane["root"] for a in ws.agents if a.spec.lane}
        # the workspace's laned agents retire their lanes like a closed card
        retiring: dict = {}
        for a in ws.agents:
            if a.spec.lane and a.spec.uid not in self._lane_pending:
                lane, pids, name = self._lane_retire_args(a)
                key = os.path.normcase(os.path.normpath(lane["root"]))
                # agents sharing a lane: one retire, waiting for all of them
                if key in retiring:
                    retiring[key][1].extend(pids)
                else:
                    retiring[key] = (lane, pids, name)
        self.manager.remove_workspace(ws_id)
        for lane, pids, name in retiring.values():
            self._retire_lane(lane, pids, name)
        if with_folder:
            self._store_audit(f"FOLDER-DELETE asked ws={ws.name!r} "
                              f"folder={folder}")
            self._delete_project_folder(folder, all_pids, uids, roots)

    # the project folder of a deleted workspace: a try that failed (a program
    # still letting go of it, a lane still being retired) is made again
    FOLDER_DELETE_TRIES = 4
    FOLDER_DELETE_RETRY_MS = 2000

    def _folder_delete_blocked(self, folder: str, but: str = "") -> str:
        """folder_delete.why_not against every workspace except `but`."""
        used = [(w.name, [w.project_path]
                 + [p for a in w.agents
                    for p in (a.spec.cwd, a.spec.lane.get("repo", ""),
                              a.spec.lane.get("root", "")) if p])
                for w in self.manager.workspaces if w.id != but]
        own = [os.path.dirname(os.path.dirname(folder_delete.__file__)),
               str(self.store.path.parent), sys.prefix, os.getcwd()]
        return folder_delete.why_not(folder, used, own)

    def _delete_project_folder(self, folder: str, pids, uids: set,
                               roots: set, attempt: int = 1) -> None:
        """Queued behind the retires of the workspace's lanes, on the same
        repo's FIFO, so a lane that holds nothing is gone by then."""
        if self._closing:
            return
        if self._lane_pending & uids or self._lane_retiring & roots:
            # a lane still being made, or waiting for its next retire
            QTimer.singleShot(
                self.FOLDER_DELETE_RETRY_MS, self,
                lambda: self._delete_project_folder(folder, pids, uids, roots,
                                                    attempt))
            return
        why = self._folder_delete_blocked(folder)
        if why:                     # a workspace opened on it meanwhile
            self._folder_kept(folder, f"Now {why}.")
            return

        def done(result, error):
            code, kept = result or (folder_delete.IN_USE, [])
            if error is None and code == folder_delete.DONE:
                self._store_audit(f"FOLDER-DELETE done folder={folder}")
                return
            self._store_audit(f"FOLDER-DELETE refused folder={folder} "
                              f"code={code} attempt={attempt} "
                              f"error={error} kept={kept}")
            if attempt < self.FOLDER_DELETE_TRIES:
                QTimer.singleShot(
                    self.FOLDER_DELETE_RETRY_MS, self,
                    lambda: self._delete_project_folder(
                        folder, (), uids, roots, attempt + 1))
            elif code == folder_delete.LANES:
                self._folder_kept(
                    folder, "These lanes (git worktrees) of the project are "
                            "still there and may hold work:\n"
                            + "\n".join(kept))
            else:
                self._folder_kept(
                    folder, "Windows could not move it to the Recycle Bin. A "
                            "program may still be using it, or its drive has "
                            "no Recycle Bin.")
        self.lane_ops.submit(folder, folder_delete.delete_folder, folder,
                             tuple(pids), tuple(sorted(roots)),
                             label="delete folder",
                             callback=done)

    def _folder_kept(self, folder: str, why: str) -> None:
        self._store_audit(f"FOLDER-DELETE kept folder={folder}: {why!r}")
        self._lane_message("Project folder kept",
                           f"The workspace is deleted, but its project folder "
                           f"is still there:\n{folder}\n\n{why}")

    def _change_global_font(self, delta: int) -> None:
        from PySide6.QtWidgets import QApplication
        px = max(7, min(40, ui_theme.CONSOLE_FONT_PX + delta))
        if px == ui_theme.CONSOLE_FONT_PX:
            return
        ui_theme.CONSOLE_FONT_PX = px
        app = QApplication.instance()
        chrome = app.property("chromeFamily") or "Segoe UI"
        app.setStyleSheet(ui_theme.build_qss(chrome, px))  # affects chrome + line consoles
        for page in self._pages.values():
            for card in page.cards:
                override = card.agent.spec.font_px
                if card.is_pty:
                    if not override:  # follow the new global default
                        card.terminal.set_font_size(px)
                elif override:  # re-assert the per-agent line-mode override
                    card.reapply_font()
        self._schedule_save()

    def _change_terminal_font(self, font_id: str) -> None:
        """Options > Terminal font. Every pty card takes the family at its
        own pixel size, and the line-mode consoles follow through the
        stylesheet."""
        if (font_id not in ui_theme.terminal_fonts()
                or font_id == ui_theme.TERMINAL_FONT):
            return
        line_font = ui_theme.line_console_font()
        ui_theme.TERMINAL_FONT = font_id
        self.top_bar.set_terminal_font(font_id)
        if ui_theme.line_console_font() != line_font:
            self._restyle_line_consoles()
        self._sync_terminal_fonts(veil=True)
        self._apply_word_strength()
        self._schedule_save()

    def fonts_dir(self) -> str:
        """Where the user's own terminal fonts live: beside session.json."""
        return custom_fonts.fonts_dir(self.store.path.parent)

    def _on_custom_font_requested(self) -> None:
        # deferred, like _on_chime_sound_choose: the request arrives while
        # the dropdown's popup is closing, and a modal dialog opened in
        # there fights it and the Options popup for the mouse grab
        QTimer.singleShot(0, self._choose_custom_font)

    def _choose_custom_font(self) -> None:
        self.top_bar.options_panel.hide()
        path, _ = QFileDialog.getOpenFileName(
            self, "Load a terminal font", "",
            "Fonts (*.ttf *.otf *.ttc);;All files (*)")
        if path:
            self.load_custom_font(path)

    def load_custom_font(self, source: str) -> str | None:
        """Copy `source` in, offer it in the dropdown and make it the
        terminal font. Returns None on success, else the reason (also shown
        to the user in a message box)."""
        font_id, reason = custom_fonts.install(source, self.fonts_dir())
        if reason is not None:
            QMessageBox.warning(self, "Font not loaded", reason)
            return reason
        self.top_bar.fill_terminal_fonts()
        self._change_terminal_font(font_id)
        return None

    def _change_letter_spacing(self, delta: int) -> None:
        """Options > Letter spacing, for the pty cards only: a line-mode
        console is a QPlainTextEdit, and Qt stylesheets have no
        letter-spacing."""
        px = max(0, min(ui_theme.MAX_LETTER_PX,
                        ui_theme.TERMINAL_LETTER_PX + delta))
        if px == ui_theme.TERMINAL_LETTER_PX:
            return
        ui_theme.TERMINAL_LETTER_PX = px
        self.top_bar.set_letter_spacing(px)
        self._sync_terminal_fonts(veil=True)
        self._schedule_save()

    def _restyle_line_consoles(self) -> None:
        """Rebuild the app stylesheet, whose #Console/#CardInput carry the
        line-mode font, and put each line card's own font size back."""
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance()
        if app is None:
            return
        app.setStyleSheet(ui_theme.build_qss(
            app.property("chromeFamily") or "Segoe UI",
            ui_theme.CONSOLE_FONT_PX))
        for page in self._pages.values():
            for card in page.cards:
                if not card.is_pty and card.agent.spec.font_px:
                    card.reapply_font()

    def _sync_terminal_fonts(self, veil: bool = False) -> None:
        """Hand every pty card the active family and letter spacing. A view
        that already has them does nothing, and one that changes waits out
        its resize debounce, so a burst of clicks resizes each pty once.

        `veil` (a change the user made) covers each card on screen whose
        font changes with its loader until the child has redrawn
        (TerminalCard.begin_font_veil). Without it the user watched the old
        frame in the new font, then the regridded one, then the child's
        redraw. A card in a hidden workspace settles unseen."""
        families = ui_theme.terminal_font_families()
        letter_px = ui_theme.TERMINAL_LETTER_PX
        for page in self._pages.values():
            for card in page.cards:
                if card.is_pty and card.terminal is not None:
                    view = card.terminal
                    if veil and card.isVisibleTo(self) and (
                            view.font_families() != families
                            or view.letter_spacing() != letter_px):
                        card.begin_font_veil()
                    view.set_font_families(families)
                    view.set_letter_spacing(letter_px)

    @perf_section("theme")
    def _change_theme(self, theme_id: str) -> None:
        """Swap the active skin live: repaint chrome, terminals, and ornaments,
        then persist. Safe to call with the current id (no-op-ish)."""
        from PySide6.QtWidgets import QApplication
        ui_theme.apply_theme(theme_id)
        self._theme_id = theme_id
        self.top_bar.set_theme(theme_id)  # keep the dropdown in sync (no re-emit)
        app = QApplication.instance()
        chrome = app.property("chromeFamily") or "Segoe UI"
        app.setStyleSheet(ui_theme.build_qss(chrome, ui_theme.CONSOLE_FONT_PX))
        # QSS handles chrome; repolish forces re-eval of dynamic-property rules
        # ([state=…]/[active=…]) that a plain setStyleSheet doesn't rescan
        ui_theme.repolish(self)
        for w in self.findChildren(QWidget):
            ui_theme.repolish(w)
        # terminals paint themselves (pyte reads Palette/ANSI at paint time) —
        # nudge every view + ornament to redraw with the new palette
        for page in self._pages.values():
            for card in page.cards:
                if card.is_pty and card.terminal is not None:
                    card.terminal.update()
                card.update()
        # Terminal font "Theme font" follows the skin; any other pick
        # leaves every view as it is
        self._sync_terminal_fonts(veil=True)
        self._apply_page_border()   # show/hide the foliate frame for this skin
        self._schedule_save()

    def _apply_page_border(self) -> None:
        """Seat content inside the illuminated border (open root margins) and
        show the overlay — only for an illuminated theme; a no-op frame
        otherwise, so other skins fill the window edge-to-edge."""
        if not hasattr(self, "_page_border"):
            return
        lit = bool(getattr(ui_theme.ACTIVE_THEME, "ornament", ""))
        m = (PageBorder.INSET + PageBorder.THICK + 6) if lit else 0
        # The top bar sits flush under the top strip. With the 6px gap there
        # too, the gap read as part of the header and its contents sat 3px
        # below the middle of what looked like the header band.
        top = (PageBorder.INSET + PageBorder.THICK) if lit else 0
        self._root_layout.setContentsMargins(m, top, m, m)
        self._page_border.setGeometry(self._central.rect())
        self._page_border.setVisible(lit)
        self._page_border.raise_()
        self._page_border.update()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        # width cap + switch, app-wide. Installed after the build, and one
        # pass of the event loop after the show, so neither one's storm of
        # palette, font and style events goes through Python (tooltips.install)
        QTimer.singleShot(0, tooltips.install)
        QTimer.singleShot(0, esc_hold.install)

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        # back to the front: a remote added in a terminal meanwhile turns
        # Connect to repo into Open repo without a restart
        if (event.type() == QEvent.Type.ActivationChange
                and self.isActiveWindow() and hasattr(self, "manager")
                and not getattr(self, "_closing", True)):
            self._probe_repo_state([self.manager.active_id])
        # left fullscreen some other way than F11 (a Windows shortcut):
        # put the chrome back
        if (event.type() == QEvent.Type.WindowStateChange
                and hasattr(self, "_fullscreen") and self._fullscreen.active
                and not self.isFullScreen()):
            self._fullscreen.exit()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if hasattr(self, "_page_border") and self._page_border.isVisible():
            self._page_border.setGeometry(self._central.rect())

    def _maximize_selected_card(self) -> None:
        """Ctrl+Up: maximize the selected agent of the active workspace."""
        page = self._pages.get(self.manager.active_id)
        card = self._focused_card
        if page is not None and card is not None and card in page.cards:
            page.maximize_card(card)

    def _cycle_card(self, step: int) -> None:
        """Ctrl+Tab: focus the next agent of the active workspace. With no
        agent of it focused yet, the first press lands on the top-left one."""
        page = self._pages.get(self.manager.active_id)
        if page is None:
            return
        card = page.step_card(self._focused_card, step)
        if card is not None:
            self._focus_card(page, card)
            # offscreen or inactive, setFocus delivers no FocusIn
            self._set_focused_card(card)

    def _jump_to_waiting_agent(self) -> None:
        """Ctrl+Shift+J: focus the next agent that needs the user, in
        workspace order then card order, wrapping after the last one.
        Starts after the focused card, so repeated presses walk every
        waiting agent. With nobody waiting it does nothing."""
        ordered = [(ws.id, page, card)
                   for ws in self.manager.workspaces
                   for page in [self._pages.get(ws.id)] if page is not None
                   for card in page.cards]
        start = next((i for i, (_w, _p, card) in enumerate(ordered)
                      if card is self._focused_card), -1)
        for step in range(1, len(ordered) + 1):
            ws_id, page, card = ordered[(start + step) % len(ordered)]
            if not card.agent.is_waiting():
                continue
            self.manager.set_active(ws_id)
            if page._solo_card is not None and page._solo_card is not card:
                page.maximize_card(card)
            self._focus_card(page, card)
            # offscreen or inactive, setFocus delivers no FocusIn
            self._set_focused_card(card)
            return

    def _cycle_workspace(self) -> None:
        """Ctrl+Shift+Tab: switch to the next workspace from top to bottom,
        wrapping back to the top after the last."""
        workspaces = self.manager.workspaces
        if not workspaces:
            return
        ids = [w.id for w in workspaces]
        cur = self.manager.active_id
        nxt = ids[(ids.index(cur) + 1) % len(ids)] if cur in ids else ids[0]
        if nxt == cur:
            return
        self._open_workspace(nxt)

    def _restore_card_tiling(self) -> None:
        """Ctrl+Down: show every agent of the active workspace again."""
        page = self._pages.get(self.manager.active_id)
        if page is not None:
            page.restore_tiling()

    def _set_focused_card(self, card: TerminalCard) -> None:
        if card is self._focused_card:
            return
        if self._focused_card is not None:
            self._focused_card.set_focused(False)
        self._focused_card = card
        card.set_focused(True)

    def autostart_active_workspace(self) -> None:
        """Restore what was running: every agent that was RUNNING at save
        time — in EVERY workspace — starts (and resumes) automatically, so
        opening the app brings the whole hive back without manual steps.
        Agents that were stopped, and one-shot scripts, never re-execute as
        a side effect of launch. (Name kept for the smoke-test API.)

        The one exception is a provider whose CLI was still installing when the
        user skipped the update splash: its binary is being rewritten right
        now, so starting an agent could execute a half written file. Those wait
        for the user (the top-bar pill says so) rather than being started.
        And an agent Options > Free up RAM had put to sleep stays asleep,
        as does, with its startup switch on, one idle for the chosen hours
        before the close (`_keeps_asleep_at_launch`).

        The snapshots go BEFORE `settle_layout`. Its resize flush is what
        projects a restored screen at the settled width, a full replay
        through pyte per card (0.4 to 0.6 s for a large one), and for a card
        about to start that projection would only be wiped a moment later.

        First it joins the launch's transcript backup, which has been
        copying on a worker since the top of `create_main_window`. Each
        start below would wait for it anyway (`TerminalAgent.start`); the
        join here keeps the wait out of the middle of the starts.

        Only the ACTIVE workspace's agents start here. Every other one is
        queued (`TerminalAgent.queue_start`) and started by
        `_drain_launch_queue` once the visible agents have their prompt.
        Each boot is a CLI start plus a resumed conversation fed through pyte
        on the GUI thread, and one launch that started 14 of them together
        logged GUI stalls up to 1.2 s while the user watched the two in front
        of them load. Opening a workspace starts its queued agents at once
        (`_start_queued_in`)."""
        transcripts.wait_for_backup()
        active = self.manager.active_id
        starting, queued = [], []
        now = time.time()
        for ws in self.manager.workspaces:
            page = self._pages.get(ws.id)
            for agent in ws.agents:
                if agent.autostart_on_restore and not agent.is_running():
                    if self._keeps_asleep_at_launch(agent, now):
                        # an agent held for its missing folder shows why on
                        # its stopped banner, never under a sleep screen. It
                        # gets no start either: that looks for the folder
                        # again, and one back by then would wake it
                        if agent.folder_missing():
                            continue
                        # Options > Free up RAM: asleep at close, or idle
                        # long enough. Its card keeps last session's screen
                        # under the sleep screen, and a click resumes it.
                        # One held for a lane repair keeps its sleep too:
                        # the repair's release then has no start to run.
                        agent.mark_asleep()
                        self._audit_install(
                            f"SLEEP-AT-LAUNCH agent={agent.spec.name!r} "
                            f"idle={int(now - agent.last_active_at())}s")
                        continue
                    if agent.spec.provider in self._update_installing:
                        agent.notice("[not started: a CLI update is still "
                                     "installing]")
                        continue
                    # this start is the LAUNCH restore, so the card's snapshot
                    # of last night's screen goes: the child paints its own
                    # within seconds, and a snapshot wrapped for the width that
                    # card had yesterday can never be reflowed to today's
                    card = page.card_for(agent.id) if page is not None else None
                    # ...but a held one (its folder missing) starts no child
                    # to paint over it: it keeps its screen like any stopped
                    # card, and a later start is a wake
                    if card is not None and not agent.start_hold():
                        card.drop_restored_screen()
                    if ws.id == active:
                        starting.append((ws, agent))
                    else:
                        agent.queue_start()
                        queued.append((ws, agent))
        self.settle_layout()
        # settle_layout pumps the event loop, and a queued close in there can
        # remove an agent or its workspace. Removal disposes the agent, and
        # start() would still spawn a child nothing owns.
        for ws, agent in starting:
            if agent in ws.agents and not agent.is_running():
                agent.start()
                self._note_launch_boot(ws, agent)
        known = {id(agent) for _ws, agent in self._launch_queue}
        self._launch_queue += [(ws, agent) for ws, agent in queued
                               if id(agent) not in known]
        if self._launch_queue:
            self._launch_timer.start()
        # a close or a click in settle_layout's pumps can open another
        # workspace before its agents were in the queue to start
        self._start_queued_in(self.manager.active_id)

    def _note_launch_boot(self, ws: Workspace, agent) -> None:
        """Count a launch start the queue waits on while it boots. A plain
        shell prints a prompt and little else, so only provider CLIs count."""
        if agent.is_pty and agent.spec.provider and agent.is_running():
            self._launch_boots.append((agent, ws.id, time.monotonic()))

    @perf_section("launch")
    def _drain_launch_queue(self) -> None:
        """One look at the launch queue. It starts the next queued agent
        unless an agent of the active workspace is still booting, or
        LAUNCH_BOOT_LIMIT others are. A wake, a workspace switch or the
        limit recovery may have started a queued agent meanwhile, and a close
        may have removed one: either way it leaves the queue. One started
        meanwhile is booting all the same, so the queue counts it."""
        if self._closing:
            self._launch_timer.stop()
            return
        waiting = []
        for ws, agent in self._launch_queue:
            if agent not in ws.agents:
                continue
            if agent.start_queued():
                waiting.append((ws, agent))
            else:
                self._note_launch_boot(ws, agent)
        self._launch_queue = waiting
        now = time.monotonic()
        self._launch_boots = [
            (agent, ws_id, started)
            for agent, ws_id, started in self._launch_boots
            # a closed agent still reads as running while its child dies
            if not getattr(agent, "_disposing", False)
            and agent.is_running() and not agent.prompt_ready()
            and now - started < LAUNCH_BOOT_MAX_S]
        if not self._launch_queue:
            self._launch_timer.stop()
            self._launch_boots = []
            self._launch_opened = ""
            return
        active = self.manager.active_id
        if self._launch_opened and not self.stack.layout_pending():
            opened, self._launch_opened = self._launch_opened, ""
            if opened == active:        # the user is still looking at it
                self._start_queued_in(opened)
                return
        if (any(ws_id == active for _a, ws_id, _s in self._launch_boots)
                or len(self._launch_boots) >= LAUNCH_BOOT_LIMIT
                # a window resize is still reaching the hidden pages, and a
                # child spawned now would paint at the width they are losing
                or self.stack.layout_pending()):
            return
        ws, agent = self._launch_queue.pop(0)
        self._start_launch_queued(ws, agent)

    def _retry_folder_holds(self, ws: Workspace) -> None:
        """Opening a workspace tries again the agents the launch meant to
        start but held for a missing folder: a drive reconnected since then
        starts them now. One the user left stopped stays stopped, one that
        was asleep at close waits for the user's key, and each
        agent's recheck interval keeps quick switching from looking at a
        dead share again and again. One whose CLI is still installing waits,
        as at launch (`autostart_active_workspace`): a half-written
        executable must not be started.

        A folder found still missing in this pass is not looked at again for
        the other agents in it: `isdir` on an offline share can block the GUI
        thread for seconds, once per look."""
        still_missing: set[str] = set()
        for agent in list(ws.agents):
            if (agent.folder_missing() and agent.restore_held()
                    and agent.autostart_on_restore
                    and not agent.is_running()
                    and not agent.restored_asleep):
                if agent.spec.provider in self._update_installing:
                    agent.notice("[not started: a CLI update is still "
                                 "installing]")
                    continue
                folder = os.path.normcase(os.path.normpath(
                    agent.spec.cwd or "."))
                if folder in still_missing:
                    continue
                card = self._card_for_agent(agent.id)
                if (card is not None and card.is_pty
                        and card.terminal is not None):
                    card.terminal.flush_resize()
                agent.start()
                if agent.folder_missing():
                    still_missing.add(folder)

    def _start_queued_in(self, ws_id: str) -> None:
        """The user opened a workspace whose launch restore is still queued:
        its agents start now, and the rest of the queue waits on them.

        Not while a window resize is still reaching the pages. The page just
        opened keeps its old size until then, and a child spawned at it
        would wrap its resumed conversation for a width the card is losing.
        The first queue tick after the layout settles starts them, ahead of
        the boot limits."""
        mine = [(ws, agent) for ws, agent in self._launch_queue
                if ws.id == ws_id]
        if not mine:
            return
        if self.stack.layout_pending():
            self._launch_opened = ws_id
            self._launch_timer.start()
            return
        for entry in mine:
            # one at a time, so a start that raises leaves the rest queued
            self._launch_queue.remove(entry)
            ws, agent = entry
            if agent not in ws.agents:
                continue
            if agent.start_queued():
                self._start_launch_queued(ws, agent)
            else:
                # a keystroke or the limit recovery started it meanwhile
                self._note_launch_boot(ws, agent)

    def _start_launch_queued(self, ws: Workspace, agent) -> None:
        """Start one agent the launch queued, at its card's settled width."""
        page = self._pages.get(ws.id)
        card = page.card_for(agent.id) if page is not None else None
        try:
            # the card's view debounces its resize, and the child must hear
            # the real width before it paints anything (see settle_layout)
            if card is not None and card.is_pty and card.terminal is not None:
                card.terminal.flush_resize()
            if not agent.is_running():
                agent.start()
        finally:
            # a held start leaves no child: the hold owns the card from
            # here. A start that raises left none either, and the card
            # must not keep its loader for good.
            agent.end_start_queue()
        self._note_launch_boot(ws, agent)

    def settle_layout(self) -> None:
        """Give every card its FINAL width before any pty child is spawned.

        A terminal's width is not a cosmetic detail that can be corrected
        later: the child WRAPS ITS OWN TEXT to whatever the pseudo-console
        reports, and a `--resume` launch dumps the entire past conversation the
        moment it boots. Lines broken for the wrong width stay broken for it
        forever — pyte cannot re-flow them, and neither can
        `TerminalCard._reproject_on_size`, which only re-projects the raw
        stream the child already hard-wrapped. That is the half-width
        scrollback bug: scroll up in a restored conversation and the text uses
        a fraction of the card, while everything below it is full width.

        Three things conspire to make launch the worst moment for it, and this
        closes all three:

        1. `main()` calls `autostart_active_workspace()` the instant `show()`
           returns, and a window restoring MAXIMIZED still reports its
           restore-down geometry there (measured: 1249x662 after `show()`,
           1536x793 one `processEvents` later). Pumping the queue first is what
           makes the width honest.
        2. `TerminalView` debounces its resize by 120ms, so even a correctly
           sized card has not told its pty anything yet — `flush_resize`
           applies it now.
        3. A workspace the user has not opened is never laid out at all
           (`PageStack.layout_hidden_pages`), and the autostart brings back
           EVERY workspace's agents, not just the visible one's.
        4. A window whose minimum width is wider than its screen (a narrow or
           heavily scaled display: the workspace header alone needs about
           720px) is maximized to the screen first and only grows to its
           minimum on a LATER layout pass, which the single pump above does
           not reach. Measured on an 800px screen: every card spawned at 40
           columns and was widened to 46 a moment later. So the hidden pages
           are laid out and the window pumped until its size stops changing.

        Each card's settle backstop is held until after the flush
        (`TerminalCard.hold_settle_backstop`), so a restored screen is
        projected once, at the settled width.

        Cheap and idempotent: `_apply_resize` returns early when nothing
        changed, so calling this again costs a queue pump."""
        from PySide6.QtCore import QEventLoop
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance()
        held = [card for page in self._pages.values() for card in page.cards
                if card.hold_settle_backstop()]
        if app is not None:
            # let the window reach its real (possibly maximized) geometry, and
            # the visible page tile into it
            app.processEvents(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
        # Hidden pages first, then the layout pass that may grow the window to
        # its minimum (point 4), and again if it did: a never-laid-out page
        # reports a much wider minimum than its real one, so the window only
        # learns its true minimum from the pages' first layout. Bounded: a
        # pass either changes the window's size or ends the loop.
        for _ in range(5):
            before = self.size()
            self.stack.layout_hidden_pages()
            if app is None:
                break
            QApplication.sendPostedEvents(None, QEvent.Type.LayoutRequest)
            app.processEvents(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
            if self.size() == before:
                break
        cards = [card for page in self._pages.values() for card in page.cards]
        for card in cards:
            if card.is_pty and card.terminal is not None:
                card.terminal.flush_resize()
        # cards still on a page only: one closed during the pumps is gone
        for card in cards:
            if card in held:
                card.release_settle_backstop()

    # -------------------------------------------------------- persistence ---

    def _schedule_save(self) -> None:
        if not self._closing:
            self._save_timer.start()

    def _save_now(self) -> bool:
        """Immediate (non-debounced) save for structural changes, so a kill
        can't lose a just-created agent/workspace. True when it is on
        disk."""
        if self._closing:
            # closeEvent already wrote the authoritative snapshot; teardown
            # mutations must not overwrite it. But NEVER do this silently: a
            # window stuck in _closing (a failed-quit zombie) would otherwise
            # accept new work forever while logging nothing — the exact
            # invisible-loss incident this whole subsystem exists to prevent.
            self.store.audit("SAVE-SKIP closing")
            return False
        if not self._ready:
            # mid-load; the post-load state is saved once _ready flips
            return False
        return self._save_session()

    @perf_section("save_payload")
    def _session_payload(self) -> dict:
        data = self.manager.to_session_dict()
        if self._fullscreen.active:
            # save the window as it was before F11; the splitter has no
            # sidebar in it while the sidebar sits in its overlay
            collapsed, maximized = self._fullscreen.saved_ui()
        else:
            collapsed = self.body_split.sizes()[0] == 0
            maximized = self.isMaximized()
        if self.isMaximized() or self.isFullScreen():
            # remember the restore-down size, not the screen-sized geometry
            g = self.normalGeometry()
            w, h = g.width(), g.height()
        else:
            w, h = self.width(), self.height()
        data["ui"] = {
            "sidebar_collapsed": collapsed,
            "sidebar_width": self._sidebar_saved_width,
            "console_font_px": ui_theme.CONSOLE_FONT_PX,
            # Options > Terminal font (an id, so "theme" keeps following
            # the skin) and Letter spacing. Read with defaults, so no
            # SESSION_VERSION bump, like reply_stamps.
            "terminal_font": ui_theme.TERMINAL_FONT,
            "terminal_letter_px": ui_theme.TERMINAL_LETTER_PX,
            "theme": self._theme_id,
            "sound_enabled": self._sound_enabled,
            "reply_sound_enabled": self._reply_sound_enabled,
            "custom_sounds": dict(self._custom_sounds),
            # the ORIGINAL file names, for the tooltips (the copies are named
            # by kind and time)
            "custom_sound_names": {
                k: self.top_bar.custom_sound_name(k)
                for k in self._custom_sounds},
            "saved_prompts": self.saved_prompts.to_list(),
            "usage_trackers": dict(self._usage_trackers),
            "event_log": (self._event_log_window.state()
                          if self._event_log_window is not None
                          else dict(self._event_log_state)),
            # Legacy mirror, DERIVED, kept for one release so a downgrade to a
            # build that only understands this key does not resurrect three
            # pills the user closed. Restore prefers usage_trackers, so the two
            # can never fight on the way back in.
            "usage_visible": any(self._usage_trackers.values()),
            "taskbar_badge": self._taskbar_badge,
            "usage_left": self._usage_left,
            "usage_compact": self._usage_compact,
            "reply_stamps": self._reply_stamps,
            "cache_marks": self._cache_marks,
            "tooltips": self._tooltips,
            "bold_word_starts": self._bold_word_starts,
            "bold_word_strength": dict(self._word_strengths),
            "auto_update": self._auto_update,
            "app_auto_update": self._app_auto_update,
            "workspace_auto_sync": self._workspace_auto_sync,
            "keep_awake": self._keep_awake,
            "agent_lanes": self._agent_lanes,
            "github_tests": self.top_bar.github_tests_on(),
            "ship_skip_confirm": self._ship_skip_confirm,
            "diff_split": self._diff_split,
            "close_merged_skip_confirm": self._close_merged_skip_confirm,
            # what Ctrl+Shift+T repeats. Read with a check, so no
            # SESSION_VERSION bump.
            "last_agent_setup": dict(self._last_agent_setup),
            # the New Agent dialog's default. Read with a check too.
            "agent_default": dict(self._agent_default),
            # ...and New Workspace's
            "workspace_default": lane_team.clean_team(
                self._workspace_default),
            "sleep_idle": self._sleep_idle,
            "sleep_hours": self._sleep_hours,
            "sleep_at_startup": self._sleep_at_startup,
            "auto_continue": self._auto_continue,
            "startup_recovery": self._startup_recovery,
            "account_offer": self._account_offer,
            "account_auto_move": self._account_auto_move,
            "account_switch_back": self._account_switch_back,
            "review_account_fallback": self._review_account_fallback,
            "terminal_scrollback": self._terminal_scrollback,
            "window": {"w": w, "h": h, "maximized": maximized},
            # which workspaces have their inline file tree open (per-folder
            # expansion + highlight are transient, not persisted)
            "file_trees_open": self.sidebar.open_file_trees(),
        }
        return data

    @perf_section("save")
    def _save_session(self) -> bool:
        # Build the payload inside the try: to_session_dict / geometry reads
        # run BEFORE store.save(), so an exception here would bypass save()'s
        # own SAVE-FAIL logging and vanish without a trace.
        try:
            payload = self._session_payload()
        except Exception as e:  # noqa: BLE001 - a lost save must never be silent
            self.store.audit(f"SAVE-FAIL payload {type(e).__name__}: {e}")
            return False
        if self.store.save(payload):
            # remember what actually reached disk so the heartbeat can skip
            # redundant writes and only re-save genuine divergence
            import json
            self._last_saved_json = json.dumps(payload, sort_keys=True)
            return True
        return False

    @perf_section("heartbeat")
    def _heartbeat_save(self) -> None:
        """Safety-net autosave: persistence is otherwise edge-triggered on
        signals + graceful close, so a single missed/suppressed save (or a
        future refactor that drops a `dirty` emit) would silently diverge from
        disk until close — and a hard kill would lose it. This bounds
        worst-case loss to one interval by re-saving whenever the live state
        no longer matches what last reached disk."""
        if self._closing or not self._ready:
            return
        try:
            payload = self._session_payload()
            import json
            current = json.dumps(payload, sort_keys=True)
        except Exception as e:  # noqa: BLE001
            self.store.audit(f"SAVE-FAIL payload {type(e).__name__}: {e}")
            return
        if current != getattr(self, "_last_saved_json", None):
            if self.store.save(payload):
                self._last_saved_json = current

    @perf_section("session_sync")
    def _sync_live_sessions(self) -> None:
        """Reconcile pinned session ids with the transcripts agents are really
        writing, then persist any change (debounced). This is what makes the
        RIGHT conversation come back on reopen even after the user switched
        conversations inside a terminal."""
        if self._closing or not self._ready:
            return
        # a pin change emits `dirty`, which schedules the (debounced) save;
        # when nothing drifted this is a cheap no-op that never touches disk
        for agent_id, old, new in self.manager.sync_live_sessions():
            self.store.audit(f"SESSION-SYNC agent={agent_id} {old} -> {new}")
        # same tick: refresh each agent's summary from Claude's live AI title
        # (transient; drives the card header + sidebar agent list, never saves)
        if self._title_scan is not None:
            return
        read = self.manager.ai_title_reader()
        if read:
            from .self_update_dialog import Job
            self._title_scan = Job(read, self, name="ai-hive-titles")
            self._title_scan.finished.connect(self._on_title_scan)
            self._title_scan.start()

    def _on_title_scan(self, results) -> None:
        self._title_scan = None
        if self._closing or not self._ready:
            return
        if isinstance(results, Exception):
            self.store.audit(f"TITLE-SCAN failed: {results!r}")
            return
        self.manager.refresh_ai_titles(results)

    # -------------------------------------------------------------- close ---

    def closeEvent(self, event) -> None:
        self._closing = True
        # teardown blocks the GUI thread on purpose; that is not a stall
        if self._stall_probe is not None:
            self._stall_probe.stop()
        # every agent is about to be stopped, and none of that is news
        if self.event_hub is not None:
            self.event_hub.shutdown()
        self.lane_service.shutdown()
        # take the badge off the button before the window goes: a stale "3
        # working" left on a taskbar icon during the seconds Windows keeps the
        # button alive says the opposite of the truth
        try:
            from .. import taskbar_overlay
            taskbar_overlay.shutdown(int(self.winId()))
        except Exception:
            pass
        self._taskbar_timer.stop()
        self._auto_ship_timer.stop()
        self.plans.shutdown()
        self.planning.shutdown()
        self._save_timer.stop()
        self._heartbeat_timer.stop()
        self._session_sync_timer.stop()
        self._prompt_sync_timer.stop()
        self._model_sync_timer.stop()
        self._bg_shell_timer.stop()
        self._sleep_timer.stop()
        self._limit_watch_timer.stop()
        # let the PC idle again (_closing is set, so this releases). Exit
        # would release it too, but teardown below can take seconds.
        self._apply_keep_awake()
        # queued agents stay queued, so the final save records them running
        self._launch_timer.stop()
        self._usage_tick_timer.stop()
        for poller in self._usage_pollers.values():
            poller.stop()
        # capture any last-moment conversation switch BEFORE the final save, so
        # reopen resumes what was actually on screen — not a stale pin. Agents
        # are still alive here (processes are killed further down), so their
        # transcripts on disk are current.
        for agent_id, old, new in self.manager.sync_live_sessions():
            self.store.audit(f"SESSION-SYNC agent={agent_id} {old} -> {new}")
        # same reason, for the OTHER thing a user changes inside the terminal:
        # a Shift+Tab in the last second before closing must reopen in that mode
        self.manager.refresh_model_effort()
        self._save_session()  # persist FIRST: teardown can never lose state
        from .. import transcripts
        agents = self.manager.all_agents()
        # snapshot the day's conversations. A launch backup still copying is
        # waited for in there, after the save above, never ahead of it.
        transcripts.backup_for_agents(
            agents, str(self.store.path.parent / "transcripts"))
        # ...and the SCREENS, so a card left stopped reopens showing its
        # conversation rather than a black rectangle. Must run while the
        # agents are still alive (dispose() below drops their pty buffers),
        # and after sync_live_sessions above so a last-moment conversation
        # switch is keyed on the pin that will actually be restored.
        self._snapshot_screens(agents)
        self.bridge.stop()    # stop the RPC server + remove the endpoint file
        for page in self._pages.values():
            for card in list(page.cards):
                card.detach()
        for agent in self.manager.all_agents():
            agent.dispose()  # Job Object tree kill: instant, no blocking waits
        event.accept()
        if getattr(self, "quit_on_close", False):
            # a closed AI Hive must NEVER linger as a zombie process: a
            # survivor keeps the single-instance mutex AND, with _closing
            # latched, can never save again — anything the user does in a
            # half-dead window silently never reaches disk (this happened:
            # an instance logged nothing for over an hour of real use).
            # Set only by main.py; the offscreen test suite opens and closes
            # many windows in one process and must not have its app quit.
            from PySide6.QtWidgets import QApplication
            QTimer.singleShot(0, QApplication.instance().quit)
