"""Plan limits: seeing a cut-off (Claude and Gemini) on screen and on disk,
the ledger, reset clocks, auto-continue, startup recovery, and the review
that restarts after a reviewer's limit."""

import json
import os
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .harness import SCRATCH_CWD, check, pump, run_stubbed_review, skip

# Claude's cut-off as the screen shows it. Successive 5-hour windows never
# end at the same wall time, which is what makes the banner line the identity
# of one cut-off: NEXT_BANNER is the next window's.
BANNER = ("You've hit your session limit \xb7 resets 4:40am "
          "(Europe/Bucharest)\n")
NEXT_BANNER = ("You've hit your session limit \xb7 resets 9:40am "
               "(Europe/Bucharest)\n")
# The old options menu a cut-off agent is parked on. Unlike the banner
# (scrollback the rolling tail evicts) it stays up while the agent is stuck.
MENU = ("What do you want to do?\n"
        "> 1. Stop and wait for limit to reset\n"
        "  2. Upgrade your plan\n"
        "Enter to confirm \xb7 Esc to cancel\n")
PARKED = BANNER + MENU
# claude.exe 2.1.235+ draws no menu and continues by itself at the clock
# (read off a real transcript's system/informational record).
NEW_BANNER = ("Usage limit reached \xb7 continuing automatically at "
              "10:10pm \xb7 esc or type to cancel\n")
# The same cut-off wordings as the hardening checks print them.
SESSION_BANNER = ("You've hit your session limit \xb7 resets 6:40pm "
                  "(Europe/Bucharest)")
AUTO_BANNER = ("Usage limit reached \xb7 continuing automatically at 10:10pm "
               "\xb7 esc or type to cancel")
# Covers the Esc->type beat (shrunk to 100 ms by _resume_window) plus the
# delayed submit CR (350 ms, never shrunk), with margin.
SETTLE_MS = 900


def _as_cli_wrote(rec):
    """`rec`, with the fields claude.exe ALWAYS puts on a 429 cut-off record
    when it is an assistant record whose text is a limit banner: `error:
    "rate_limit"`, `isApiErrorMessage: true`, model `<synthetic>` (read off
    every real one on this machine). The transcript reader now requires them,
    because a banner WITHOUT them is an agent writing those words in its own
    reply, so a fixture that leaves them off describes prose, not a cut-off."""
    from app import limit_banner as _lb
    if rec.get("type") != "assistant" or "error" in rec:
        return rec
    content = (rec.get("message") or {}).get("content")
    text = (content if isinstance(content, str) else " ".join(
        b.get("text", "") for b in (content or []) if isinstance(b, dict)))
    if not _lb.banner_line(text):
        return rec
    rec = dict(rec, error="rate_limit", isApiErrorMessage=True)
    rec["message"] = dict(rec.get("message") or {}, model="<synthetic>")
    return rec


def _recover(win, timeout_s=10.0):
    """win.recover_blocked_at_startup(), then pump until its transcript
    reads have landed on the GUI thread. Returns how many agents it armed,
    or None when the reads never came back."""
    import time as _time
    from PySide6.QtWidgets import QApplication
    win.recover_blocked_at_startup()
    deadline = _time.monotonic() + timeout_s
    while win.startup_scan_pending():
        if _time.monotonic() > deadline:
            return None
        QApplication.processEvents()
        _time.sleep(0.005)
    return win._startup_armed

def _iso(at):
    import time as _time
    return _time.strftime("%Y-%m-%dT%H:%M:%S.000Z", _time.gmtime(at))


def _write_records(cwd, sid, records, as_cli=True):
    """A Claude transcript for `cwd`/`sid`, one record per line. `as_cli`
    adds the fields claude.exe puts on a cut-off record (_as_cli_wrote)."""
    import json as _json
    from app import transcripts
    path = transcripts.transcript_path(cwd, sid)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(_json.dumps(_as_cli_wrote(rec) if as_cli else rec)
                     + "\n")
    return path


def _user(text, at, **extra):
    return dict({"type": "user", "timestamp": _iso(at),
                 "message": {"role": "user", "content": text}}, **extra)


def _reply(text, at):
    return {"type": "assistant", "timestamp": _iso(at),
            "message": {"content": [{"type": "text", "text": text}]}}


def _system(text, at, sub="informational"):
    return {"type": "system", "subtype": sub, "content": text,
            "timestamp": _iso(at)}


def _real_429(text, at, reset, kind="five_hour"):
    """A cut-off exactly as claude.exe writes it (fields read off a real
    transcript from 2026-08-31)."""
    return {"type": "assistant", "timestamp": _iso(at),
            "error": "rate_limit", "isApiErrorMessage": True,
            "apiErrorStatus": 429,
            "quotaLimits": {"status": "rejected", "resetsAt": int(reset),
                            "rateLimitType": kind},
            "message": {"model": "<synthetic>",
                        "content": [{"type": "text", "text": text}]}}


def _jumps(text, col=3):
    """`text` the way Claude's classic renderer paints it: every word put in
    place by a `CSI n G` column jump, and no literal space anywhere."""
    out = []
    for word in text.split(" "):
        out.append(f"\x1b[{col}G{word}")
        col += len(word) + 1
    return "".join(out)


def _hm(epoch):
    """The Europe/Bucharest wall clock of `epoch`, the zone SESSION_BANNER
    names, so the checks hold on a machine in any zone."""
    import datetime as _dt
    from zoneinfo import ZoneInfo
    if not epoch:
        return None
    d = _dt.datetime.fromtimestamp(epoch, ZoneInfo("Europe/Bucharest"))
    return (d.hour, d.minute)


def _stub_agents(writes):
    """A factory of agents whose worker is a running stub that records each
    write in `writes` (by worker), with the prompt ready."""
    def mk(name="Coder", provider="claude", pty=True):
        from app.process_worker import AgentKind, build_spec
        from app.terminal_agent import TerminalAgent
        spec = build_spec(AgentKind.CLAUDE if provider == "claude"
                          else AgentKind.CMD, name, cwd=SCRATCH_CWD, pty=pty)
        a = TerminalAgent(spec)
        a.worker = type("W", (), {
            "is_running": lambda s: True,
            "write": lambda s, d: (writes.setdefault(id(s), []).append(d),
                                   True)[1],
            "start": lambda s: None, "dispose": lambda s: None})()
        a._prompt_ready = True
        return a
    return mk


def _running_agents(ws, cwd, sent):
    """A factory of RUNNING Claude agents in workspace `ws`, pinned to
    session `sid`, whose stub worker records each write in `sent[name]`."""
    def agent_for(name, sid):
        from app.process_worker import AgentKind, build_spec
        from app.terminal_agent import AgentStatus, TerminalAgent
        spec = build_spec(AgentKind.CLAUDE, name, cwd=cwd, pty=True)
        spec.session_id = sid
        a = TerminalAgent(spec)
        buf = sent.setdefault(name, [])
        a.worker = type("W", (), {
            "is_running": lambda s: True,
            "write": lambda s, d: buf.append(d) or True,
            "job_process_ids": lambda s: [],
            "start": lambda s: None, "dispose": lambda s: None})()
        a._prompt_ready = True
        a.status = AgentStatus.RUNNING
        ws.agents.append(a)
        return a
    return agent_for


def _settle(agent, screen):
    """Feed a settled screen through the real idle-timer path."""
    agent._screen_tail = screen
    agent._on_idle_timeout()


def _pump_until(pred, ceiling_ms):
    """Pump until pred() holds, for at most ceiling_ms."""
    import time as _time
    deadline = _time.monotonic() + ceiling_ms / 1000
    while not pred() and _time.monotonic() < deadline:
        pump(10)
    return pred()


def _drain(win, ceiling_ms=SETTLE_MS):
    """Wait out the resume pass a trigger just started. The pass claims each
    agent in `_resume_pending` before its stagger, and every way out of
    `_auto_continue_agent` (typed, dropped, refuted) releases the claim, so
    an empty set is the end of the pass. The Esc beat after it is insurance:
    a write some future path makes without a claim still lands inside it."""
    from app.widgets import main_window as mw
    _pump_until(lambda: win._limit_scan is None and not win._resume_pending,
                ceiling_ms)
    pump(mw.AUTO_CONTINUE_ESC_MS + 50)


@contextmanager
def _resume_window(prefix):
    """A main window on a temp session with the resume pass's delays shrunk
    (2 s stagger, 3 s phantom check, 400 ms Esc beat), which the tests pump
    past. The ORDER of events is what they check, and that survives any
    scale; the CR's 350 ms beat stays real. Yields (window, its workspace,
    the temp folder, which is also the ledger's)."""
    from PySide6.QtWidgets import QApplication
    from app.session_store import SessionStore
    from app.widgets import main_window as mw
    from main import create_main_window
    QApplication.instance() or QApplication([])
    saved = (mw.AUTO_CONTINUE_STAGGER_MS, mw.LIMIT_PHANTOM_CHECK_MS,
             mw.AUTO_CONTINUE_ESC_MS)
    mw.AUTO_CONTINUE_STAGGER_MS = 200
    mw.LIMIT_PHANTOM_CHECK_MS = 150
    mw.AUTO_CONTINUE_ESC_MS = 100
    tmp = Path(tempfile.mkdtemp(prefix=prefix))
    win = None
    try:
        win = create_main_window(SessionStore(path=tmp / "s.json"))
        win.show(); pump(50)
        yield win, win.manager.workspaces[0], tmp
    finally:
        if win is not None:
            win.close()
        (mw.AUTO_CONTINUE_STAGGER_MS, mw.LIMIT_PHANTOM_CHECK_MS,
         mw.AUTO_CONTINUE_ESC_MS) = saved


def test_limit_blocked_workspace_stats():
    """workspace_stats()'s limit_blocked count -- and the workspaceStatsChanged
    signal it rides on -- must update LIVE on both edges (an agent gets cut off
    AND an agent resumes), not just the rising one: the sidebar's hourglass
    badge is signal-driven, not polled, exactly like the "?" badge. Separately,
    agentLimitBlocked (which feeds the cut-off ledger/audit trail) stays
    rising-edge-only -- it records the cut-off itself, not its resolution."""
    from PySide6.QtWidgets import QApplication
    from app.workspace_manager import WorkspaceManager
    from app.process_worker import AgentKind, build_spec

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-limitstats-"))
    mgr = WorkspaceManager()
    ws = mgr.create_workspace("LimitStats", str(tmp))
    agent = mgr.add_terminal(ws.id, build_spec(AgentKind.CLAUDE, "Stuck",
                                               cwd=str(tmp)), autostart=False)
    check("limit stats: nobody blocked yet",
          mgr.workspace_stats(ws.id)["limit_blocked"] == 0)

    stats_events = []
    blocked_events = []
    mgr.workspaceStatsChanged.connect(
        lambda wid, s: stats_events.append(dict(s)) if wid == ws.id else None)
    mgr.agentLimitBlocked.connect(lambda wid, aid: blocked_events.append((wid, aid)))

    agent.mark_limit_blocked(None, from_startup=False)
    check("limit stats: count is 1 once an agent is latched",
          mgr.workspace_stats(ws.id)["limit_blocked"] == 1)
    check("limit stats: workspaceStatsChanged fired live with the new count",
          stats_events and stats_events[-1]["limit_blocked"] == 1, stats_events)
    check("limit stats: agentLimitBlocked announced the rising edge",
          blocked_events == [(ws.id, agent.id)], blocked_events)

    agent.clear_limit_block()
    check("limit stats: count drops back to 0 the instant the agent resumes",
          mgr.workspace_stats(ws.id)["limit_blocked"] == 0)
    check("limit stats: workspaceStatsChanged fired again on the falling "
          "edge too (the sidebar badge must not be stuck on)",
          stats_events[-1]["limit_blocked"] == 0, stats_events)
    check("limit stats: agentLimitBlocked does NOT fire on the falling edge "
          "(it feeds the cut-off ledger, not the resolution)",
          blocked_events == [(ws.id, agent.id)], blocked_events)


def test_limit_blocked_live_ui():
    """The card header's hourglass and the sidebar agent row's hourglass show
    while an agent is stopped by the usage limit and clear as soon as it
    resumes: the card on limit_blocked_changed, the row on its next poll.
    The card's used to stay up because clearing never emitted the falling
    edge."""
    from PySide6.QtWidgets import QApplication
    from app.terminal_agent import TerminalAgent
    from app.process_worker import AgentKind, build_spec
    from app.widgets.terminal_card import TerminalCard
    from app.widgets.sidebar import AgentRow

    QApplication.instance() or QApplication([])

    a = TerminalAgent(build_spec(AgentKind.CLAUDE, "Stuck", cwd=SCRATCH_CWD))
    card = TerminalCard(a)
    card.resize(900, 300); card.show(); pump(60)
    check("limit UI: hourglass hidden before any cut-off",
          not card.limit_mark.isVisible())

    a.mark_limit_blocked(None, from_startup=False)
    pump(30)
    check("limit UI: card hourglass shows once the agent latches blocked",
          card.limit_mark.isVisible())

    row = AgentRow("w1", a)
    check("limit UI: a freshly built sidebar agent row also shows it",
          not row.limit_mark.isHidden())

    a.clear_limit_block()
    pump(30)
    check("limit UI: card hourglass disappears live on resume",
          not card.limit_mark.isVisible())
    row.refresh(a)
    check("limit UI: sidebar agent row also clears on its next poll",
          row.limit_mark.isHidden())

    card.detach(); card.close()
    row.deleteLater()
    a.deleteLater()


def test_limit_ledger():
    """The durable record of cut-offs: who was stopped, when, and how it ended.

    Everything else about a cut-off is transient by design, so this file is the
    only thing that can answer "what happened last night" after a restart — and
    it is what decides, on the next launch, whether a cut-off still needs
    acting on."""
    import time as _time
    from app import limit_ledger as L

    tmp = str(Path(tempfile.mkdtemp(prefix="ai-hive-ledger-")))
    now = _time.time()

    check("ledger: an absent file reads as no records, never raises",
          L.read_all(tmp) == [] and L.open_cut_offs(tmp) == [])

    rec = L.record_cut_off(tmp, cwd="C:/proj", session_id="sid-a", at=now,
                           reset_at=now + 3600, ws_id="w1", ws_name="Hive",
                           agent_name="Agent 5", task="fix the parser",
                           window="session", banner="You've hit...",
                           source="live")
    stored = L.read_all(tmp)[0]
    check("ledger: a cut-off round-trips with workspace, agent, task and window",
          stored["ws_name"] == "Hive" and stored["agent_name"] == "Agent 5"
          and stored["task"] == "fix the parser"
          and stored["window"] == "session")
    check("ledger: it carries a readable LOCAL date and time, not just an epoch",
          stored["at_local"][:2] == "20" and ":" in stored["at_local"]
          and stored["reset_local"])

    # THE identity problem: TerminalAgent.id is a fresh uuid on every load, so
    # a cut-off has to be named by things that survive the restart this file
    # exists for -- the folder, the pinned conversation, and which window
    # stopped it.
    same = L.key_of("C:/proj", "sid-a", now + 3600, now + 5)
    check("ledger: the key is stable across runs (agent ids are not)",
          same == rec["key"])
    later = L.key_of("C:/proj", "sid-a", now + 3600 + 5 * 3600, now + 5 * 3600)
    check("ledger: a LATER cut-off of the same conversation is a new record",
          later != rec["key"])
    clockless = L.key_of("C:/proj", "sid-a", 0.0, now)
    check("ledger: a banner with no clock still yields a usable key",
          clockless[2] and clockless != rec["key"])

    check("ledger: a fresh cut-off is open", len(L.open_cut_offs(tmp)) == 1)
    L.record_cut_off(tmp, cwd="C:/proj", session_id="sid-a", at=now + 3,
                     reset_at=now + 3600, source="transcript")
    check("ledger: the same cut-off filed twice (seen live, then read off "
          "disk) is ONE open record", len(L.open_cut_offs(tmp)) == 1)
    L.record_outcome(tmp, rec["key"], L.RESUMED, tries=1)
    check("ledger: an outcome closes it for good",
          L.open_cut_offs(tmp) == []
          and tuple(rec["key"]) in L.closed_keys(L.read_all(tmp)))

    # written at the moment the app may be killed, so a half-line is expected
    with open(L.path_for(tmp), "a", encoding="utf-8") as fh:
        fh.write('{"event":"cut_off","at":  \n')
    check("ledger: a torn last line is skipped, not fatal",
          len(L.read_all(tmp)) == 3)

    # --- grouping: which cut-offs belong to the MOST RECENT window ----------
    def cut(at, reset):
        return {"event": L.CUT_OFF, "at": at, "reset_at": reset}

    old, new1, new2 = cut(now - 6 * 3600, now - 3600), \
        cut(now - 600, now + 1800), cut(now - 900, now + 1800 + 20)
    group = L.latest_window([old, new1, new2])
    check("ledger: agents stopped by one window group by their shared reset",
          group == [new1, new2] or group == [new2, new1])
    check("ledger: an earlier window is not in the group", old not in group)
    check("ledger: no cut-offs means no group", L.latest_window([]) == [])
    # a clockless cut-off can still be the newest one, so the anchor is WHEN it
    # happened -- never the reset it failed to state
    bare_new, bare_old = cut(now, 0.0), cut(now - 20 * 3600, 0.0)
    check("ledger: clockless cut-offs group by how far apart they were",
          L.latest_window([bare_old, bare_new]) == [bare_new])


def test_limit_latch_from_screen():
    """A Claude agent is latched as cut off by the limit when its screen
    shows the exhausted banner (either wording) or the menu it parks on,
    and by nothing else: warnings, Fast mode, prose quoting the banner, a
    replay before the prompt is ready and a non-Claude agent stay clear.
    The latch keeps its reset clock, survives the banner scrolling out of
    the rolling tail (that once cost a night's work), and announces both
    edges."""
    from PySide6.QtWidgets import QApplication

    QApplication.instance() or QApplication([])
    writes: dict = {}
    mk = _stub_agents(writes)
    settle = _settle
    import time as _time
    now = _time.time()
    a = mk()
    settle(a, "")
    check("limit-latch: a clean screen is not limit-blocked",
          not a.is_limit_blocked())
    settle(a, "Approaching session limit \xb7 resets 4:40am\n")
    check("limit-latch: an 'Approaching' warning is NOT a cut-off",
          not a.is_limit_blocked())
    settle(a, "You've used 62% of your session limit \xb7 resets 4:40am\n")
    check("limit-latch: a 'You've used N%' warning is NOT a cut-off",
          not a.is_limit_blocked())
    settle(a, BANNER)
    check("limit-latch: the exhausted banner IS a cut-off",
          a.is_limit_blocked())
    check("limit-latch: the banner's own reset time is latched with it",
          a.limit_resets_at() is not None)

    # claude.exe 2.1.235+ replaced the "You've hit your session limit" banner
    # with "Usage limit reached (c) continuing automatically at ..." and no
    # longer shows the interactive menu by default -- read off a real
    # transcript's injected system/informational record, not guessed (see
    # limit_banner's module docstring). A latch has to survive on the banner
    # ALONE here, with no menu at all, which is exactly the case that was
    # silently falling through before this wording was recognised.
    NEW_BANNER = ("Usage limit reached \xb7 continuing automatically at "
                  "10:10pm \xb7 esc or type to cancel\n")
    new_wording = mk("NewWording")
    settle(new_wording, NEW_BANNER)
    check("limit-latch: the current 'Usage limit reached' wording IS a "
          "cut-off, with no menu on screen at all",
          new_wording.is_limit_blocked())
    check("limit-latch: its own 'continuing automatically at ...' clock is "
          "latched with it",
          new_wording.limit_resets_at() is not None)
    # the Fast-mode / spend-limit family use similar words but are a DIFFERENT
    # feature (a per-request throttle, not the account-wide cut-off) and must
    # not falsely arm a resume for something that never stopped the agent.
    fast_mode = mk("FastMode")
    settle(fast_mode, "Fast mode disabled \xb7 usage credit limit reached\n")
    check("limit-latch: 'usage credit limit reached' (Fast mode, a "
          "different feature) is NOT the account-wide cut-off",
          not fast_mode.is_limit_blocked())

    # the menu alone is enough — it is what survives on screen when the banner
    # above it has scrolled out of the rolling tail
    menu_only = mk("MenuOnly")
    settle(menu_only, MENU)
    check("limit-latch: the parked-on menu alone IS a cut-off",
          menu_only.is_limit_blocked())

    # An agent WRITING ABOUT the limit is not stopped by it. Observed live: an
    # agent working on this feature quoted the banner in its own output and was
    # armed for a resume it never needed. A real banner is a short line of its
    # own; prose that mentions it is not.
    talker = mk("Talker")
    settle(talker,
           "The sign an agent shows looks like this: " + BANNER.strip()
           + " -- and that phrase is what we match against the screen "
             "buffer to work out that it stopped.\n")
    check("limit-latch: an agent QUOTING the banner in prose is not a "
          "cut-off", not talker.is_limit_blocked())

    # a cut-off with no clock anywhere must still be resumable -- `unknown`
    # once stranded an agent for five hours
    noclock = mk("NoClock")
    settle(noclock, MENU)                       # the menu carries no time
    check("limit-latch: a menu-only cut-off has no reset time of its own",
          noclock.limit_resets_at() is None)
    noclock.set_limit_reset(now + 1800)         # ...supplied by the account
    check("limit-latch: a reset time can be supplied from the account "
          "reading", noclock.limit_resets_at() == now + 1800)
    noclock.set_limit_reset(now + 9999)
    check("limit-latch: a known reset time is never overwritten",
          noclock.limit_resets_at() == now + 1800)

    # THE REGRESSION that cost a night's work: the banner is latched when it is
    # DRAWN, because _screen_tail is a rolling buffer — by reset time the agent
    # has idled for hours and its own redraws have evicted the banner. A
    # re-scrape at that point sees only the bottom of a frame and resumes
    # nobody.
    settle(a, "\xe2\x94\x82 > \xe2\x94\x82\n  ? for shortcuts\n")
    check("limit-latch: the latch SURVIVES the banner scrolling out of the "
          "rolling screen tail", a.is_limit_blocked())
    # the card header's hourglass and the sidebar's blocked-count badge are
    # both signal-driven, not polled -- clearing the latch must emit the
    # FALLING edge or the marker sits there forever after a real resume
    edge_events = []
    a.limit_blocked_changed.connect(edge_events.append)
    a.clear_limit_block()
    check("limit-latch: clearing the latch forgets the reset time too",
          not a.is_limit_blocked() and a.limit_resets_at() is None)
    check("limit-latch: clearing the latch emits limit_blocked_changed(False)",
          edge_events == [False], edge_events)
    edge_events.clear()
    a.clear_limit_block()   # start()/restart() call this unconditionally
    check("limit-latch: clearing an already-clear latch stays silent "
          "(never blocked -> nothing changed)", edge_events == [], edge_events)

    # a --resume replay redraws the OLD conversation, banner and all; that is
    # history, not a live cut-off, and latching it would schedule a phantom
    # Continue. The input-box footer ends the replay, so pre-prompt output is
    # excluded.
    replay = mk()
    replay._prompt_ready = False
    replay._on_pty_output("pty", BANNER)
    check("limit-latch: a banner replayed before the prompt is ready is "
          "history, not a cut-off", not replay.is_limit_blocked())
    replay._prompt_ready = True
    replay._on_pty_output("pty", BANNER)
    check("limit-latch: the same banner once live DOES latch",
          replay.is_limit_blocked())

    # the latch must not wait for the idle-timer settle: the banner arrives
    # right after the user hits Enter, which is exactly when _mark_busy treats
    # output as keystroke echo and never arms that timer (a live miss)
    burst = mk()
    burst.write("hi")                 # stamps _last_input_ts -> echo window
    burst._on_pty_output("pty", BANNER)
    check("limit-latch: latched straight off the output burst, with no "
          "idle-timer settle", burst.is_limit_blocked())

    curly = mk()
    settle(curly, "You’ve hit your weekly limit \xb7 resets 3am\n")
    check("limit-latch: curly apostrophe + weekly window also detected",
          curly.is_limit_blocked())
    non_claude = mk(name="Shell", provider="cmd", pty=True)
    settle(non_claude, BANNER)
    check("limit-latch: a non-Claude agent is never limit-blocked",
          not non_claude.is_limit_blocked())

    # the banner is not bottom-anchored: its options menu, the input box and
    # the footer all render below it, so the scrape window must be wider than
    # the selection-menu scrape's 18 lines
    deep = mk("Deep")
    settle(deep, BANNER + "\n".join(
        ["  1. Upgrade", "  2. Team plan", "  3. Extra usage", "  4. Cancel"]
        + [f"filler {i}" for i in range(14)]
        + ["│ > │", "  ? for shortcuts"]))
    check("limit-latch: the banner is found above a full frame of menu/input",
          deep.is_limit_blocked())


def test_limit_no_latch_is_audited():
    """A banner the scrape passes over leaves one NO-LATCH line saying why
    (a replay before the prompt, an echo of a latch already made), once per
    reason, and ordinary output or a real latch leaves none. An agent was
    once found parked on a spent limit with no trace of why the scrape had
    skipped it."""
    from PySide6.QtWidgets import QApplication

    QApplication.instance() or QApplication([])
    writes: dict = {}
    mk = _stub_agents(writes)
    settle = _settle
    # --- WHY a banner did not latch has to be on the record -----------------
    # Everything after a latch is audited; the decision NOT to latch was not,
    # and that is the one that strands work. An agent was found parked on a
    # spent limit with no trace anywhere of why the scrape had passed over it,
    # and the cause could only be narrowed by elimination. These lines close
    # that gap -- while staying bounded, since _scrape_limit runs on EVERY
    # output burst.
    skips: list = []
    quiet = mk("Quiet")
    quiet.audit = skips.append
    quiet._prompt_ready = False
    settle(quiet, BANNER)          # a banner during a resume replay
    check("no-latch: a banner ignored as replay says so in the log",
          any("NO-LATCH" in m and "Quiet" in m and "prompt not ready" in m
              for m in skips), skips)
    check("no-latch: ...and it did not latch", not quiet.is_limit_blocked())
    before = len(skips)
    for _ in range(20):            # the same frame repainted many times over
        settle(quiet, BANNER)
    check("no-latch: an unchanged rejection is recorded ONCE, not per burst",
          len(skips) == before, skips[before:])

    # the echo guard is the other silent path: a banner still on screen after
    # a resume, with the menu torn down
    echo = mk("Echo")
    echo.audit = skips.append
    settle(echo, BANNER)                       # first sighting latches
    echo.clear_limit_block()                   # ...resumed off it
    n = len(skips)
    settle(echo, BANNER)                       # same line, no menu -> echo
    check("no-latch: a suppressed banner echo names the reason",
          any("NO-LATCH" in m and "Echo" in m and "already produced a latch"
              in m for m in skips[n:]), skips[n:])
    check("no-latch: ...and the echo still does not re-latch",
          not echo.is_limit_blocked())

    # and it must stay silent when there is nothing to say
    mute: list = []
    ordinary = mk("Ordinary")
    ordinary.audit = mute.append
    settle(ordinary, "building the index...\ndone in 4.1s\n")
    latched = mk("Latched")
    latched.audit = mute.append
    settle(latched, BANNER)
    check("no-latch: ordinary output and a successful latch log nothing",
          mute == [] and latched.is_limit_blocked(), mute)


def test_limit_banner_echo_does_not_relatch():
    """The banner stays on screen after a resume and is redrawn with every
    frame, so the same line without its menu must not latch the agent
    again; the next window's banner, the same line with the menu under it,
    or anything after a (re)start does. A re-latch once muted an agent's
    chime and later typed a stray Continue into it."""
    from PySide6.QtWidgets import QApplication

    QApplication.instance() or QApplication([])
    writes: dict = {}
    mk = _stub_agents(writes)
    settle = _settle
    # --- the banner still on screen must not re-latch a RESUMED agent -------
    # Observed live on 2026-08-04: an agent was re-BLOCKED 13 s after RESUMED,
    # and another five hours after its resume, both with a reset time exactly
    # 24 h ahead -- the signature of parse_reset_clock re-reading a banner whose
    # clock had already passed. The banner is ordinary output that stays in view
    # (and is redrawn with every frame), so clearing the latch let the next
    # burst latch the very same line again. That muted the agent's "?" chime and
    # later typed a stray Continue into an agent that was working fine.
    relatch = mk("Relatch")
    settle(relatch, PARKED)
    check("limit-echo: the parked agent latches in the first place",
          relatch.is_limit_blocked())
    relatch._screen_tail = BANNER + "\nWorking on it...\n  ? for shortcuts\n"
    check("limit-echo: menu gone -> the resume is verified",
          relatch.recheck_limit() is False)
    relatch._on_pty_output("pty", BANNER + "still working\n")
    check("limit-echo: the SAME banner lingering after a resume does NOT "
          "re-latch the agent", not relatch.is_limit_blocked())
    relatch._on_pty_output("pty", NEXT_BANNER)
    check("limit-echo: the NEXT window's banner (a different clock) does "
          "latch", relatch.is_limit_blocked())

    # the guard is the missing MENU, not the text alone: a genuine cut-off
    # renders its menu directly below the banner, so an identical line WITH the
    # menu is a real new cut-off (the same wall clock can come round again on a
    # weekly window) and must still latch.
    same = mk("SameClock")
    settle(same, PARKED)
    same.clear_limit_block()
    same._on_pty_output("pty", PARKED)
    check("limit-echo: an identical banner accompanied by the parked-on "
          "menu IS a new cut-off", same.is_limit_blocked())
    # ...and a restart starts the screen over, so nothing is an echo any more
    restarted = mk("Restarted")
    settle(restarted, BANNER)
    restarted.clear_limit_block()
    restarted._forget_limit_echo()       # what start()/restart() do
    restarted._on_pty_output("pty", BANNER)
    check("limit-echo: a (re)start forgets the echo guard",
          restarted.is_limit_blocked())


def test_prompt_ready_detection():
    """An agent's prompt counts as ready on any of Claude's rotating footer
    hints, never on the trust dialog, and a footer missed inside its own
    burst is found once the screen settles. A restored agent keyed on one
    hint stayed "not ready" for good, and the watchdog never nudged it."""
    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import AgentStatus, TerminalAgent
    from PySide6.QtWidgets import QApplication

    QApplication.instance() or QApplication([])
    writes: dict = {}
    mk = _stub_agents(writes)
    def plain(name="Coder"):
        a = TerminalAgent(build_spec(AgentKind.CLAUDE, name, cwd=SCRATCH_CWD))
        a._prompt_ready = True
        return a

    for hint in ("? for shortcuts",
                 "auto mode on(shift+tab to cycle) \xb7 ctrl+t to show tasks "
                 "\xb7 ← for agents"):
        r = mk("Ready")
        r._prompt_ready = False
        r._on_pty_output("pty", "\x1b[?2004h" + hint + "\n")
        check(f"prompt-ready: footer hint {hint.split(chr(183))[0][:24]!r} "
              f"marks the prompt ready", r.prompt_ready())
    notready = mk("NotReady")
    notready._prompt_ready = False
    notready._on_pty_output("pty", "Do you trust the files in this folder?\n")
    check("prompt-ready: the trust dialog is NOT mistaken for a live prompt",
          not notready.prompt_ready())

    # --- 3. readiness is re-checked once the screen settles -----------------
    # _on_pty_output decides readiness against a 600-char tail, once per burst.
    # A footer followed by more than that in the same burst is never seen, and
    # a child that then falls quiet is never looked at again.
    d = plain()
    d._prompt_ready = False
    d.status = AgentStatus.RUNNING
    d._on_pty_output("pty", "welcome\n  ? for shortcuts\n"
                     + ("x" * 400 + "\n") * 3)
    check("prompt-ready: a footer buried in its own burst is missed per-burst",
          not d.prompt_ready())
    d._on_idle_timeout()
    check("prompt-ready: ...and recovered when the screen settles",
          d.prompt_ready())

    e = plain()
    e._prompt_ready = False
    e.status = AgentStatus.RUNNING
    e._on_pty_output("pty", "booting" + "y" * 2000)
    e._on_idle_timeout()
    check("prompt-ready: a settle with no footer at all stays not-ready",
          not e.prompt_ready())


def test_nudge_keeps_persisted_metadata():
    """nudge() types its text only into a prompt-ready agent and leaves the
    task, assignment, role and the user-input clock alone, so resumed work
    still pulses the sidebar."""
    from PySide6.QtWidgets import QApplication

    QApplication.instance() or QApplication([])
    writes: dict = {}
    mk = _stub_agents(writes)
    n = mk()
    n.set_task("write the parser")
    before = (n.current_task, n.assignment, n.spec.role)
    check("nudge: nudge() delivers when the prompt is ready",
          n.nudge("Continue") is True)
    check("nudge: nudge() leaves task/assignment/role untouched",
          (n.current_task, n.assignment, n.spec.role) == before)
    check("nudge: nudge() typed the text",
          "Continue" in "".join(writes.get(id(n.worker), [])))
    check("nudge: nudge() does not stamp the user-input clock "
          "(resumed work still pulses the sidebar)",
          n._last_input_ts == 0.0)
    n._prompt_ready = False
    check("nudge: nudge() refuses when the TUI isn't prompt-ready",
          n.nudge("Continue") is False)


def test_limit_summary_on_card():
    """A cut-off agent's card describes the cut-off, the pending resume and
    the tries so far, and says nothing once the latch clears."""
    from PySide6.QtWidgets import QApplication

    QApplication.instance() or QApplication([])
    writes: dict = {}
    mk = _stub_agents(writes)
    settle = _settle
    marked = mk("Marked")
    settle(marked, BANNER)
    check("limit-summary: an interrupted agent describes its cut-off",
          "usage limit" in marked.limit_summary()
          and "resets" in marked.limit_summary())
    check("limit-summary: ...and says a resume is pending",
          "waiting to auto-continue" in marked.limit_summary())
    marked.note_limit_attempt()
    check("limit-summary: ...then how many resumes have been tried",
          "tried 1x" in marked.limit_summary())
    marked.clear_limit_block()
    check("limit-summary: an agent that is not cut off describes nothing",
          marked.limit_summary() == "")


def test_auto_continue_resume_pass():
    """When the plan limit resets, the agents it cut off go back to work by
    themselves: Esc only when the old menu is up (an Esc under "continuing
    automatically" cancels Claude's own timer), then "Continue" and its
    Enter. Anything not latched, or busy again, is left alone, the toggle
    gates it, the latch stays until a recheck shows the menu gone, and two
    racing triggers nudge each agent once (both once typed Continue twice
    into three agents)."""
    import time as _time

    now = _time.time()
    writes: dict = {}
    mk = _stub_agents(writes)
    settle = _settle
    sent = lambda ag: "".join(writes.get(id(ag.worker), []))
    from app import claude_usage as cu
    AUTO_CONTINUE_SETTLE_MS = SETTLE_MS
    with _resume_window("ai-hive-autocont-") as (win, ws, _tmp):
        drain = lambda ceiling_ms=SETTLE_MS: _drain(win, ceiling_ms)
        cut_off, busy, fine = mk("CutOff"), mk("Busy"), mk("Fine")
        no_menu, self_cont = mk("NoMenu"), mk("SelfContinue")
        settle(cut_off, PARKED)
        settle(busy, BANNER)
        busy._busy = True                    # already moving again
        settle(fine, "all done\n")           # was never cut off
        settle(no_menu, BANNER)
        settle(self_cont, NEW_BANNER)
        # its Continue goes in, its Enter write fails on the live child
        enter_fails = mk("EnterFails")
        enter_fails.worker.write = (
            lambda d, w=enter_fails.worker: (
                writes.setdefault(id(w), []).append(d), d != "\r")[1])
        settle(enter_fails, NEW_BANNER)
        ws.agents.extend([cut_off, busy, fine, no_menu, self_cont, enter_fails])

        from app.widgets.main_window import AUTO_CONTINUE_STAGGER_MS as _STAGGER
        win._resume_blocked_agents()
        drain(AUTO_CONTINUE_SETTLE_MS + 3 * _STAGGER)
        sent = lambda ag: "".join(writes.get(id(ag.worker), []))
        check("auto-continue: the cut-off agent parked on the old menu got Esc "
              "then Continue",
              sent(cut_off).startswith("\x1b") and "Continue" in sent(cut_off))
        # Current CLIs draw no menu, and there an Esc does harm: under "continuing
        # automatically at ... \xb7 esc or type to cancel" it CANCELS Claude's own
        # auto-continue, and on a plain prompt it wipes half-typed input.
        check("auto-continue: with no menu on screen, no Esc is sent, only the "
              "Continue", "\x1b" not in sent(no_menu)
              and "Continue" in sent(no_menu), repr(sent(no_menu)[:40]))
        check("auto-continue: an Esc never cancels Claude's own 'continuing "
              "automatically' timer", "\x1b" not in sent(self_cont),
              repr(sent(self_cont)[:40]))
        check("auto-continue: an agent that is busy again is left alone",
              sent(busy) == "")
        check("auto-continue: an agent that was never cut off is left alone",
              sent(fine) == "")
        check("auto-continue: the card carries an audit notice",
              any("auto-continued" in t for _s, t in cut_off.log))
        # Claude draws each Continue, so its Enter goes: until then a submit is
        # in flight and the next nudge would be refused (TerminalAgent.nudge)
        from app.terminal_agent import TASK_SUBMIT_MS as _FLOOR
        from app.widgets.main_window import AUTO_CONTINUE_TEXT
        for ag in (cut_off, no_menu, self_cont):
            ag._on_pty_output("pty", AUTO_CONTINUE_TEXT)
        pump(_FLOOR + 100)
        check("auto-continue: each Continue got its Enter",
              not any(ag.submit_in_flight()
                      for ag in (cut_off, no_menu, self_cont)))
        enter_fails._on_pty_output("pty", AUTO_CONTINUE_TEXT)
        pump(_FLOOR + 100)
        check("auto-continue: a Continue whose Enter failed says its text is "
              "left in the box, and how to unblock it",
              enter_fails.typed_text_left()
              and any("auto-continue NOT submitted" in t
                      and "Press Enter in its card" in t
                      for _s, t in enter_fails.log),
              [t for _s, t in enter_fails.log])
        ws.agents.remove(enter_fails)

        # the toggle actually gates it. A fresh cut-off, which nothing but the
        # toggle holds back: cut_off was nudged above, so its retry wait alone
        # kept it quiet here, and this check passed with the gate removed.
        writes.clear()
        gated = mk("Gated")
        settle(gated, BANNER)
        ws.agents.append(gated)
        win._on_auto_continue(False)
        win._resume_blocked_agents()
        drain()
        check("auto-continue: nothing is typed while the toggle is off",
              sent(cut_off) == "" and sent(gated) == ""
              and gated.is_limit_blocked(), repr(sent(gated)[:40]))
        ws.agents.remove(gated)
        # the real trigger is the plan-limit falling edge, not a timer
        writes.clear()
        win._on_auto_continue(True)
        cut_off.clear_limit_block()    # a FRESH cut-off in the next window
        settle(cut_off, NEXT_BANNER)   # ...which states the next window's clock
        win._plan_blocked = True
        win._on_usage_ready(cu.Usage(
            limits=(cu.Limit(key="five_hour", label=cu._LABELS["five_hour"],
                             short=cu._SHORT["five_hour"], percent=12.0,
                             resets_at=now + 4700),),
            fetched_at=now, plan="pro"))
        drain()
        check("auto-continue: the planLimitCleared edge resumes cut-off agents",
              "Continue" in sent(cut_off))
        # The latch is NOT dropped on the nudge itself: a resume can land while the
        # window is still shut, and clearing here burned the only attempt and left
        # the agent parked for good. It clears on VERIFICATION instead.
        check("auto-continue: the latch survives the nudge, pending verification",
              cut_off.is_limit_blocked())
        check("auto-continue: a nudged agent is not re-nudged a minute later",
              not cut_off.limit_retry_ready(300, 4))
        cut_off._screen_tail = PARKED           # menu still up: it didn't take
        check("auto-continue: still parked on the menu -> stays latched for a retry",
              cut_off.recheck_limit() is True)
        # The banner LINGERS in the tail after a successful resume, so verification
        # must key on the menu alone — using the banner would report a false
        # "still blocked" forever and burn every retry.
        cut_off._screen_tail = BANNER + "\nWorking on it...\n  ? for shortcuts\n"
        check("auto-continue: menu gone -> resumed, even with the banner still in "
              "the scrollback",
              cut_off.recheck_limit() is False and not cut_off.is_limit_blocked())
        check("auto-continue: attempts reset with the latch",
              cut_off.limit_attempts() == 0)

        # --- the two triggers must not double-nudge -----------------------------
        # The attempt counter only advances when the nudge actually goes out, up to
        # a full stagger later, so a second trigger inside that window re-scheduled
        # everyone downstream of the first agent: on 2026-08-04 the API's cleared
        # edge and the minute watchdog both fired at 05:30 and typed Continue TWICE
        # into three of four agents.
        from app.widgets.main_window import AUTO_CONTINUE_STAGGER_MS
        writes.clear()
        dup = mk("Dup")
        settle(dup, BANNER)
        ws.agents.append(dup)
        win._on_auto_continue(True)
        win._resume_blocked_agents()          # the planLimitCleared edge...
        win._resume_blocked_agents()          # ...racing the minute watchdog
        # long enough that a duplicate would land even a full stagger behind
        pump(AUTO_CONTINUE_SETTLE_MS + AUTO_CONTINUE_STAGGER_MS)
        check("auto-continue: two overlapping triggers nudge each agent ONCE",
              sent(dup).count("Continue") == 1 and dup.limit_attempts() == 1)
        check("auto-continue: the claim is released once the nudge has gone out",
              dup.id not in win._resume_pending)


def test_limit_watchdog_due_times():
    """The minute watchdog resumes a cut-off agent on its own reset clock,
    with no usage reading at all: the API's cleared edge 429s and can be
    missed, which once cost a whole night. It waits out a grace after the
    clock, lets an account reading taken after the reset hold it, never
    acts on a weekly window's bare clock (it can be days out) but does on
    an exact one, and never treats a missing clock as due now nor waits on
    one forever."""
    import time as _time

    now = _time.time()
    writes: dict = {}
    mk = _stub_agents(writes)
    settle = _settle
    sent = lambda ag: "".join(writes.get(id(ag.worker), []))
    from app import claude_usage as cu
    from app.widgets.main_window import AUTO_CONTINUE_TEXT
    with _resume_window("ai-hive-watchdog-") as (win, ws, tmp):
        drain = lambda ceiling_ms=SETTLE_MS: _drain(win, ceiling_ms)
        headroom = cu.Usage(
            limits=(cu.Limit(key="five_hour", label=cu._LABELS["five_hour"],
                             short=cu._SHORT["five_hour"], percent=12.0,
                             resets_at=now + 4700),),
            fetched_at=now, plan="pro")
        win._usage = None              # the clock alone, no reading at all
        writes.clear()
        late = mk("Late")
        settle(late, BANNER)
        ws.agents.append(late)
        late._limit_resets_at = now + 3600          # not due yet
        win._check_limit_resets()
        drain()
        check("limit-watchdog: an agent whose reset is still in the future waits",
              sent(late) == "" and late.is_limit_blocked())
        # a reset read OFF THE SCREEN gets slack before it is acted on: the banner
        # names a minute, not an instant, and a nudge into a window that is still
        # shut spends one of very few retries
        from app.widgets.main_window import LIMIT_RESET_GRACE_S
        late._limit_resets_at = now - 30             # just past, inside the grace
        win._check_limit_resets()
        drain()
        check("limit-watchdog: a reset that has only just passed waits out the grace",
              sent(late) == "" and late.is_limit_blocked())
        late._limit_resets_at = now - LIMIT_RESET_GRACE_S - 60   # grace elapsed
        win._check_limit_resets()
        drain()
        check("limit-watchdog: the watchdog resumes it with NO usage reading at all",
              AUTO_CONTINUE_TEXT in sent(late))

        win._usage = headroom          # a reading taken at `now`, headroom
        # ...but when the account has a say, it has the last word: a reading taken
        # after the reset that still shows the session spent holds the agent, and
        # the hold spends none of its retries
        writes.clear()
        acct = mk("AccountHeld")
        settle(acct, BANNER)
        ws.agents.append(acct)
        acct._limit_resets_at = now - LIMIT_RESET_GRACE_S - 60
        saved_usage, win._usage = win._usage, cu.Usage(
            limits=(cu.Limit(key="five_hour", label=cu._LABELS["five_hour"],
                             short=cu._SHORT["five_hour"], percent=100.0,
                             resets_at=now + 3600),),
            fetched_at=now, plan="pro")
        win._check_limit_resets()
        drain()
        check("limit-watchdog: a due agent is held while the account reading "
              "after its reset is still spent",
              sent(acct) == "" and acct.is_limit_blocked()
              and acct.limit_attempts() == 0)
        win._usage = saved_usage                     # taken at `now`, headroom
        win._check_limit_resets()
        drain()
        check("limit-watchdog: ...and resumed once the account has headroom",
              AUTO_CONTINUE_TEXT in sent(acct))

        # a WEEKLY window is not readable off the screen: its banner prints a bare
        # wall clock for a reset that can be days out, so acting on that clock
        # would nudge days early. It waits for the account reading instead.
        writes.clear()
        weekly = mk("Weekly")
        settle(weekly, "You've hit your weekly limit \xb7 resets 4:40am\n")
        ws.agents.append(weekly)
        check("limit-watchdog: the weekly window is identified from its banner",
              weekly.limit_window() == "weekly")
        weekly._limit_resets_at = now - 2 * LIMIT_RESET_GRACE_S   # clock says go
        saved_usage, win._usage = win._usage, None                # ...API silent
        win._check_limit_resets()
        drain()
        check("limit-watchdog: a weekly cut-off is NOT resumed on its bare clock",
              sent(weekly) == "" and weekly.is_limit_blocked())
        win._usage = cu.Usage(                                   # account is clear
            limits=(cu.Limit(key="seven_day", label=cu._LABELS["seven_day"],
                             short=cu._SHORT["seven_day"], percent=8.0,
                             resets_at=now + 90000),),
            fetched_at=now, plan="max")
        win._check_limit_resets()
        drain()
        check("limit-watchdog: ...but IS once the account reading says it cleared",
              AUTO_CONTINUE_TEXT in sent(weekly))
        win._usage = saved_usage

        # a banner with no parseable time has no due date -- it must NOT count as
        # "due now", which would fire a pointless Continue into a still-blocked
        # agent and then drop the latch, missing the real reset
        writes.clear()
        timeless = mk("Timeless")
        settle(timeless, "You've hit your session limit\n")
        ws.agents.append(timeless)
        check("limit-watchdog: a banner with no time still latches the cut-off",
              timeless.is_limit_blocked() and timeless.limit_resets_at() is None)
        win._check_limit_resets()
        drain()
        check("limit-watchdog: an unknown reset time is NOT treated as due now",
              sent(timeless) == "" and timeless.is_limit_blocked())

        # ...but it must not wait FOREVER either. With no clock from the screen and
        # none from the API, fall back to the longest a window can last, so a latch
        # can never become permanent for want of a timestamp.
        from app.widgets.main_window import LIMIT_UNKNOWN_WAIT_S
        timeless._limit_at = now - LIMIT_UNKNOWN_WAIT_S - 60
        timeless._limit_resets_at = None             # nothing supplied a clock
        saved_usage, win._usage = win._usage, None   # not even the account
        win._check_limit_resets()
        win._usage = saved_usage
        drain()
        check("limit-watchdog: a clockless cut-off is resumed once no window could "
              "still be open", "Continue" in sent(timeless))
        # an EXACT 7-day reset (a dated clock, or the transcript's epoch) is
        # due on that clock, with no account reading
        win._usage = None
        cwd = str(tmp)
        hsent: dict = {}

        agent_for = _running_agents(ws, cwd, hsent)

        typed = lambda name: "".join(hsent.get(name, []))
        bare = agent_for("WeeklyBare", "sid-none-1")
        bare.mark_limit_blocked(now - 3600, from_startup=False, window="weekly",
                                banner="You've hit your weekly limit \xb7 resets "
                                       "8pm", exact=False)
        dated = agent_for("WeeklyDated", "sid-none-2")
        dated.mark_limit_blocked(now - 3600, from_startup=False, window="weekly",
                                 banner="You've hit your weekly limit \xb7 "
                                        "resets Sep 30, 9am", exact=True)
        win._check_limit_resets()
        drain()
        check("limit-watchdog: a weekly cut-off on a BARE clock is not nudged "
              "on that clock", typed("WeeklyBare") == "")
        check("limit-watchdog: a weekly cut-off with an EXACT reset is nudged "
              "once it passes", "Continue" in typed("WeeklyDated"))
        check("limit-watchdog: ...and gets no Esc, since no menu is up",
              "\x1b" not in typed("WeeklyDated"))


def test_limit_transcript_veto():
    """Nothing is typed into an agent whose conversation on disk refutes the
    screen's latch: one that carried on, or whose cut-off turn was Claude's
    own background-task notification, is dropped and filed DISMISSED (early,
    by the phantom check), and one the CLI continued itself is filed
    RESUMED. A transcript that cannot be read, or has not written the banner
    yet, vetoes nothing. A stray Continue interrupts working agents and
    spends real quota."""
    import time as _time

    now = _time.time()
    writes: dict = {}
    mk = _stub_agents(writes)
    settle = _settle
    sent = lambda ag: "".join(writes.get(id(ag.worker), []))
    from app import limit_ledger
    from app.widgets.main_window import AUTO_CONTINUE_TEXT
    pump_until = _pump_until
    with _resume_window("ai-hive-veto-") as (win, ws, tmp):
        drain = lambda ceiling_ms=SETTLE_MS: _drain(win, ceiling_ms)
        import json as _json
        from app import transcripts as _tr

        def write_convo(cwd_, sid, records):
            """A real Claude transcript for `cwd_`/`sid` (records = [(text, at)])."""
            path = _tr.transcript_path(cwd_, sid)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                for text, at in records:
                    fh.write(_json.dumps(_as_cli_wrote({
                        "type": "assistant",
                        "timestamp": _time.strftime("%Y-%m-%dT%H:%M:%S.000Z",
                                                    _time.gmtime(at)),
                        "message": {"content": [{"type": "text",
                                                 "text": text}]}})) + "\n")

        writes.clear()
        ph_cwd = str(tmp / "phantom")
        phantom = mk("Phantom")
        phantom.spec.cwd, phantom.spec.session_id = ph_cwd, "sid-moved-on"
        write_convo(ph_cwd, "sid-moved-on",
                    [(BANNER.strip(), now - 7200), ("carried on", now - 3600)])
        settle(phantom, BANNER)
        ws.agents.append(phantom)
        win._resume_blocked_agents()
        drain()
        check("limit-veto: a latch the transcript refutes is dropped, never "
              "nudged", sent(phantom) == "" and not phantom.is_limit_blocked())
        check("limit-veto: the dismissal is recorded as an outcome",
              any(r.get("event") == limit_ledger.DISMISSED
                  for r in limit_ledger.read_all(str(tmp))))

        # ...but a transcript that cannot be READ is no evidence either way. A
        # drifted pin, or a conversation Claude has not flushed, must never strand
        # a genuinely parked agent.
        writes.clear()
        unknown = mk("Unknown")
        unknown.spec.cwd, unknown.spec.session_id = ph_cwd, "sid-no-such-file"
        settle(unknown, BANNER)
        ws.agents.append(unknown)
        win._resume_blocked_agents()
        drain()
        check("limit-veto: an unreadable transcript does not veto the latch",
              AUTO_CONTINUE_TEXT in sent(unknown))

        # --- a trivial background-task cut-off is dismissed EARLY, before the ---
        # --- watchdog ever gets a chance to nudge it -----------------------------
        # The screen renders the identical "Stop and wait for limit to reset"
        # menu whether the interrupted turn was real work or Claude Code's own
        # background-command-completion notification auto-continuing on its own
        # -- so the live latch (correctly) cannot tell them apart, and the
        # hourglass shows either way. `_dismiss_if_phantom` re-checks the
        # transcript a few seconds after the latch and clears it once the
        # evidence says nothing of the agent's actual work was lost, instead of
        # waiting for reset time to find out via a wasted nudge.
        from app.widgets.main_window import LIMIT_PHANTOM_CHECK_MS

        def write_raw(cwd_, sid, records):
            path = _tr.transcript_path(cwd_, sid)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                for rec in records:
                    fh.write(_json.dumps(_as_cli_wrote(rec)) + "\n")

        def ts(at):
            return _time.strftime("%Y-%m-%dT%H:%M:%S.000Z", _time.gmtime(at))

        writes.clear()
        bg_cwd = str(tmp / "bgnotify")
        bg = mk("BgNotify")
        bg.spec.cwd, bg.spec.session_id = bg_cwd, "sid-bg-notify"
        write_raw(bg_cwd, "sid-bg-notify", [
            {"type": "assistant", "timestamp": ts(now - 3600),
             "message": {"content": [{"type": "text", "text": "Done, merged."}]}},
            {"type": "user", "timestamp": ts(now - 30),
             "message": {"content": "<task-notification>\n<task-id>t1</task-id>\n"
                                    "<status>completed</status>\n"
                                    "</task-notification>"}},
            {"type": "assistant", "timestamp": ts(now - 30),
             "message": {"content": [{"type": "text", "text": BANNER.strip()}]}},
        ])
        settle(bg, BANNER)
        ws.agents.append(bg)
        check("limit-veto: a trivial background-task cut-off still latches "
              "live (the screen alone can't tell it apart from a real one)",
              bg.is_limit_blocked())
        win._on_agent_limit_blocked(ws.id, bg.id)
        pump_until(lambda: not bg.is_limit_blocked(), LIMIT_PHANTOM_CHECK_MS + 500)
        check("limit-veto: ...but the early phantom check clears it once the "
              "transcript shows the interrupted turn wasn't real work",
              not bg.is_limit_blocked())
        check("limit-veto: it is never nudged", sent(bg) == "")
        check("limit-veto: the early dismissal is recorded as an outcome too",
              any(r.get("event") == limit_ledger.DISMISSED
                  and "background-task" in r.get("detail", "")
                  for r in limit_ledger.read_all(str(tmp))))

        # ...and a GENUINE cut-off latched the same way must survive that same
        # early check untouched.
        writes.clear()
        real_cwd = str(tmp / "realask")
        real_ask = mk("RealAsk")
        real_ask.spec.cwd, real_ask.spec.session_id = real_cwd, "sid-real-ask"
        write_raw(real_cwd, "sid-real-ask", [
            {"type": "assistant", "timestamp": ts(now - 3600),
             "message": {"content": [{"type": "text", "text": "Done, merged."}]}},
            {"type": "user", "timestamp": ts(now - 30),
             "message": {"content": "can you add Chess960 castling support?"}},
            {"type": "assistant", "timestamp": ts(now - 30),
             "message": {"content": [{"type": "text", "text": BANNER.strip()}]}},
        ])
        settle(real_ask, BANNER)
        ws.agents.append(real_ask)
        win._on_agent_limit_blocked(ws.id, real_ask.id)
        pump(LIMIT_PHANTOM_CHECK_MS + 500)
        check("limit-veto: a genuine cut-off survives the early phantom check",
              real_ask.is_limit_blocked())

        # THE RACE the early check has to lose safely: it runs seconds after the
        # banner was DRAWN, and Claude may not have written that record yet. A
        # running agent's transcript always exists, so an unflushed banner does
        # NOT read as "no transcript" -- it reads as a conversation that carried
        # on. Dismissing on that would clear a genuine latch outright (nothing
        # re-latches a silently parked agent), so the early check gates on
        # positive `synthetic` evidence instead.
        writes.clear()
        slow_cwd = str(tmp / "unflushed")
        slow = mk("Unflushed")
        slow.spec.cwd, slow.spec.session_id = slow_cwd, "sid-unflushed"
        write_raw(slow_cwd, "sid-unflushed", [
            {"type": "user", "timestamp": ts(now - 60),
             "message": {"content": "please refactor the parser"}},
            {"type": "assistant", "timestamp": ts(now - 50),
             "message": {"content": [{"type": "text", "text": "Working on it."}]}},
        ])
        settle(slow, BANNER)
        ws.agents.append(slow)
        win._on_agent_limit_blocked(ws.id, slow.id)
        pump(LIMIT_PHANTOM_CHECK_MS + 500)
        check("limit-veto: a latch whose banner has not been written to the "
              "transcript yet is NOT dismissed early", slow.is_limit_blocked())
        # the CLI's own continue, already on disk when the pass runs
        cwd = str(tmp)
        hsent: dict = {}

        agent_for = _running_agents(ws, cwd, hsent)

        typed = lambda name: "".join(hsent.get(name, []))
        write = lambda sid, recs: _write_records(cwd, sid, recs, as_cli=False)
        system, AUTO = _system, AUTO_BANNER
        ask = _user("build the parser", now - 605)
        write("sid-self", [ask, system(AUTO, now - 7200),
                           system("Usage limit reset \xb7 continuing "
                                  "automatically", now - 60)])
        selfr = agent_for("SelfResumed", "sid-self")
        selfr.mark_limit_blocked(now - 120, from_startup=False, banner=AUTO,
                                 exact=True)
        win._resume_blocked_agents()
        drain()
        check("limit-veto: an agent the CLI already continued is not "
              "nudged again", typed("SelfResumed") == ""
              and not selfr.is_limit_blocked())
        check("limit-veto: ...and the ledger records it RESUMED by the CLI",
              any(r.get("event") == limit_ledger.RESUMED
                  and "on its own" in r.get("detail", "")
                  for r in limit_ledger.read_all(str(tmp))))


def test_auto_continue_waits_for_claude_own_timer():
    """An agent under Claude Code's own "continuing automatically" timer is
    not typed into when the account clears: Claude counts that as a manual
    submit and drops its own continuation (three agents lost theirs that
    way). Once Claude continues, the latch is filed as its own resume; if
    it does not in time, AI Hive resumes the agent."""
    import time as _time

    now = _time.time()
    writes: dict = {}
    mk = _stub_agents(writes)
    settle = _settle
    sent = lambda ag: "".join(writes.get(id(ag.worker), []))
    import json as _json
    from app import limit_ledger
    from app import transcripts as _tr
    from app.widgets.main_window import AUTO_CONTINUE_TEXT
    ts = _iso

    def write_raw(cwd_, sid, records):
        _write_records(cwd_, sid, records)

    with _resume_window("ai-hive-own-timer-") as (win, ws, tmp):
        drain = lambda ceiling_ms=SETTLE_MS: _drain(win, ceiling_ms)
        from app.widgets.main_window import CLAUDE_OWN_CONTINUE_S

        def armed_notice(reset, at):
            clock = _time.strftime("%I:%M%p", _time.localtime(reset))
            return {"type": "system", "subtype": "informational", "level": "notice",
                    "timestamp": ts(at),
                    "content": f"Usage limit reached \xb7 continuing automatically "
                               f"at {clock.lstrip('0').lower()} \xb7 esc to cancel"}

        def own_agent(name, reset):
            cwd_ = str(tmp / name.lower())
            ag = mk(name)
            ag.spec.cwd, ag.spec.session_id = cwd_, "sid-" + name.lower()
            ag._session_started = now - 7200
            write_raw(cwd_, ag.spec.session_id, [
                {"type": "user", "timestamp": ts(now - 3600),
                 "message": {"content": "port the parser to rust"}},
                armed_notice(reset, now - 3500)])
            settle(ag, BANNER)
            ws.agents.append(ag)
            return ag

        writes.clear()
        own = own_agent("OwnResume", now - 30)
        win._resume_blocked_agents()           # the account's cleared edge
        drain()
        check("own-continue: an agent whose own Claude Code is armed is not typed "
              "into when the account clears", sent(own) == ""
              and own.is_limit_blocked() and own.limit_attempts() == 0)
        with open(_tr.transcript_path(own.spec.cwd, own.spec.session_id), "a",
                  encoding="utf-8") as fh:
            fh.write(_json.dumps(_as_cli_wrote({
                "type": "system", "subtype": "informational", "level": "notice",
                "timestamp": ts(_time.time() + 5),
                "content": "Usage limit reset \xb7 continuing automatically"}))
                + "\n")
        win._check_limit_resets()
        drain()
        check("own-continue: ...and once Claude continued it, the latch is filed "
              "as its own resume", not own.is_limit_blocked() and sent(own) == ""
              and any(r.get("event") == limit_ledger.RESUMED
                      and "on its own" in r.get("detail", "")
                      for r in limit_ledger.read_all(str(tmp))))

        writes.clear()
        late_own = own_agent("OwnLate", now - CLAUDE_OWN_CONTINUE_S - 120)
        win._resume_blocked_agents()
        drain()
        check("own-continue: an armed agent Claude did not continue in time is "
              "resumed by AI Hive", AUTO_CONTINUE_TEXT in sent(late_own))


def test_limit_blocked_agent_does_not_chime():
    """The limit banner never rings the chime: nothing a sleeping user can
    answer. An ordinary prompt still does."""
    from app.event_hub import QUESTION_SETTLE_MS
    from app.session_store import SessionStore
    from main import create_main_window
    from PySide6.QtWidgets import QApplication

    QApplication.instance() or QApplication([])
    writes: dict = {}
    mk = _stub_agents(writes)
    settle = _settle
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-limit-chime-"))
    rung = {"n": 0}
    import app.chime as _chime
    real_play, _chime.play = _chime.play, lambda *_a: rung.__setitem__("n", rung["n"] + 1)
    try:
        win3 = create_main_window(SessionStore(path=tmp / "chime.json"))
        win3.show(); pump(50)
        w3 = win3.manager.workspaces[0]
        quiet, loud = mk("Quiet"), mk("Loud")
        settle(quiet, BANNER)
        settle(loud, "1. Yes\n❯ 2. No\n")
        w3.agents.extend([quiet, loud])
        win3._on_agent_waiting(w3.id, quiet.id)
        pump(QUESTION_SETTLE_MS + 200)
        check("limit-chime: a limit-blocked agent does not ring the chime",
              rung["n"] == 0)
        win3._on_agent_waiting(w3.id, loud.id)
        pump(QUESTION_SETTLE_MS + 200)
        check("limit-chime: an ordinary prompt still rings the chime",
              rung["n"] == 1)
        win3.close()
    finally:
        _chime.play = real_play


def test_limit_toggles_persist():
    """Resume on limit reset and Resume at startup are two preferences:
    saved under ui.auto_continue and ui.startup_recovery, restored on
    reopen independently of each other, and both ON when never saved."""
    from PySide6.QtWidgets import QApplication
    from app.session_store import SessionStore
    from main import create_main_window

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-limit-toggles-"))
    store = SessionStore(path=tmp / "s.json")
    for auto, startup in ((False, True), (True, False)):
        win = create_main_window(store)
        win.show(); pump(50)
        win._on_auto_continue(auto)
        win._on_startup_recovery(startup)
        ui = win._session_payload()["ui"]
        check(f"limit-toggles: auto={auto} startup={startup} is saved under "
              f"ui.auto_continue and ui.startup_recovery",
              ui["auto_continue"] is auto
              and ui["startup_recovery"] is startup, ui)
        win.close()
        win2 = create_main_window(store)
        win2.show(); pump(50)
        check(f"limit-toggles: auto={auto} startup={startup} is restored on "
              f"reopen", win2.top_bar.auto_continue() is auto
              and win2.top_bar.startup_recovery() is startup)
        win2.close()
    fresh = create_main_window(SessionStore(path=tmp / "fresh.json"))
    check("limit-toggles: both are ON when never saved",
          fresh.top_bar.auto_continue()
          and fresh.top_bar.startup_recovery())
    fresh.close()


def test_gemini_limit_detection():
    """A Gemini agent cut off by its quota is seen, shown and resumed too.

    The whole recovery path was gated on `provider == "claude"`, so an agy agent
    that ran out of quota sat there silently: no hourglass, no ledger entry, no
    auto-continue. Detecting it is not a matter of one more pattern -- agy's
    cut-off is a different SHAPE, and each difference is checked here:

      * no interactive menu, so the identity guard carries the whole weight;
      * a RELATIVE countdown ("Resets in 1h40m21s") rather than a wall clock;
      * the message WRAPS, so its identity is not on the matched line;
      * no conversation on disk, so there is no second source to agree with.
    """
    import time as _time
    from PySide6.QtWidgets import QApplication
    from app import limit_banner as lb
    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import TerminalAgent
    from app.widgets.main_window import AUTO_CONTINUE_TEXT

    app = QApplication.instance() or QApplication([])
    now = _time.time()

    # exactly as agy renders it, wrapped across three rows, warning glyph and
    # all. The Error ID's trailing counter differs per message.
    def quota(countdown="1h40m21s", tag="266"):
        return ("⚠Individual quota reached. Please upgrade your "
                "subscription to increase your\n"
                f"limits. Resets in {countdown}.\n"
                f"Error ID: 6a22d054-3666-4717-b0ac-7b359153c647-{tag}\n")

    FOOTER = "\n> \n? for shortcuts                    Gemini 3.6 Flash \xb7 high\n"

    # --- the patterns, in isolation -----------------------------------------
    line = lb.gemini_banner_line(quota())
    check("gemini-limit: the wrapped message is read as one banner",
          line.startswith("Individual quota reached") and "1h40m21s" in line
          and line.endswith("-266"), line)
    check("gemini-limit: the LAST message wins (a retry describes the state "
          "now)", "-273" in lb.gemini_banner_line(quota() + quota("1h39m56s",
                                                                  "273")))
    check("gemini-limit: two cut-offs are told apart by their own text",
          lb.gemini_banner_line(quota()) != lb.gemini_banner_line(
              quota("1h39m56s", "273")))
    check("gemini-limit: an agent DISCUSSING a quota is not cut off by one",
          lb.gemini_banner_line("note that the quota reached its cap "
                                "yesterday, resets in 3h") == "")
    check("gemini-limit: Claude's banner is not read as a Gemini one, or the "
          "reverse",
          lb.gemini_banner_line("You've hit your session limit - resets 3am")
          == "" and lb.banner_line(quota()) == "")
    check("gemini-limit: the relative countdown resolves against NOW",
          lb.gemini_reset_at(quota(), 1000.0) == 1000.0 + 3600 + 40 * 60 + 21)
    for text, secs in (("resets in 45m", 2700), ("Resets in 30s", 30),
                       ("resets in 2h", 7200)):
        check(f"gemini-limit: {text!r} -> {secs}s",
              lb.gemini_reset_at(text, 0.0) == secs)
    check("gemini-limit: a message with no countdown yields no reset time",
          lb.gemini_reset_at("Individual quota reached.") is None)
    # the printed text is frozen; only the moment it is READ can date it, which
    # is why the epoch is resolved once at latch time and then kept
    check("gemini-limit: the same text read later resolves later (read once)",
          lb.gemini_reset_at(quota(), 2000.0)
          - lb.gemini_reset_at(quota(), 1000.0) == 1000.0)

    # --- the live latch ------------------------------------------------------
    writes: dict = {}

    def mk(name="Gem", kind=AgentKind.GEMINI):
        spec = build_spec(kind, name, cwd=SCRATCH_CWD, pty=True)
        a = TerminalAgent(spec)
        a.worker = type("W", (), {
            "is_running": lambda s: True,
            "write": lambda s, d: (writes.setdefault(id(s), []).append(d), True)[1],
            "start": lambda s: None, "dispose": lambda s: None})()
        a._prompt_ready = True
        return a

    sent = lambda ag: "".join(writes.get(id(ag.worker), []))

    g = mk()
    g._on_pty_output("pty", "running the suite...\n" + FOOTER)
    check("gemini-limit: ordinary output is not a cut-off",
          not g.is_limit_blocked())
    g._on_pty_output("pty", quota() + FOOTER)
    check("gemini-limit: the quota message IS a cut-off", g.is_limit_blocked())
    check("gemini-limit: its countdown is latched as a real reset time",
          g.limit_resets_at() is not None
          and 6000 < g.limit_resets_at() - _time.time() < 6100)
    # "quota" and not "weekly": agy states a DURATION, which is equally correct
    # for a window days out, so it never has the bare-wall-clock ambiguity that
    # makes a Claude weekly banner unusable
    check("gemini-limit: the window is ordinary and due on its own clock",
          g.limit_window() == "quota")

    # No menu exists, so the message alone must not re-latch an agent that has
    # already been resumed off it -- the guard Claude gets from the torn-down
    # menu, Gemini gets entirely from the message's identity.
    g.clear_limit_block()
    g._on_pty_output("pty", quota() + "\ncarrying on\n" + FOOTER)
    check("gemini-limit: the same message lingering after a resume does NOT "
          "re-latch", not g.is_limit_blocked())
    g._on_pty_output("pty", quota("58m12s", "301") + FOOTER)
    check("gemini-limit: a genuinely NEW refusal (its own Error ID) does latch",
          g.is_limit_blocked())

    notready = mk("NotReady")
    notready._prompt_ready = False
    notready._on_pty_output("pty", quota())
    check("gemini-limit: a message drawn before the prompt is ready is history",
          not notready.is_limit_blocked())

    # --- recovery after a restart, off the REPLAY ---------------------------
    # This IS Gemini's startup recovery: the live latch is never persisted and
    # there is no conversation on disk, but `agy --continue` redraws the
    # conversation it ended on, so the message is right there. Verified live
    # (2026-08-09, Agent 10): it latched 5 s after launch off the replay.
    #
    # THE COUNTDOWN IN IT IS STALE, and that is the defect this pins down. The
    # text says "1h39m56s" forever, so resolving it against the clock at launch
    # dated the reset 1h49m too late -- a quota that came back at 19:05 would
    # not have been touched until 21:54. It is discarded and the agent probed
    # at once; a quota that is still spent says so with an exact countdown.
    replay = mk("Replay")
    replay._session_started = _time.time()          # ...just launched
    replay._on_pty_output("pty", quota() + FOOTER)
    check("gemini-limit: a cut-off replayed at launch is recovered",
          replay.is_limit_blocked())
    check("gemini-limit: ...probed NOW, not on the replay's frozen countdown",
          replay.limit_resets_at() is not None
          and abs(replay.limit_resets_at() - _time.time()) < 5)
    check("gemini-limit: ...and it answers to the startup-recovery toggle",
          replay.limit_from_startup() is True)

    # a message with real work after it belongs to a cut-off the conversation
    # already recovered from -- continuing that would interrupt finished work
    carried = mk("CarriedOn")
    carried._session_started = _time.time()
    carried._on_pty_output("pty", quota()
                           + "".join(f"  Edit(file_{i}.py)\n" for i in range(14))
                           + "All 1324 tests passed cleanly!\n" + FOOTER)
    check("gemini-limit: a replayed message with work after it is NOT a "
          "live cut-off", not carried.is_limit_blocked())
    # ...and that judgement has to OUTLAST the launch window: the message sits
    # in the rolling tail long after, so without arming the echo guard the next
    # repaint would read it as live and latch its stale countdown
    carried._session_started = _time.time() - 3600
    carried._on_pty_output("pty", "  ? for shortcuts\n")
    check("gemini-limit: ...and a later repaint does not latch it either",
          not carried.is_limit_blocked())

    # once the launch window has passed, the printed countdown is current again
    live = mk("Live")
    live._session_started = _time.time() - 3600      # long since settled
    live._on_pty_output("pty", quota() + FOOTER)
    check("gemini-limit: a refusal outside the launch window keeps its own "
          "countdown", live.is_limit_blocked()
          and live.limit_resets_at() - _time.time() > 3000)
    check("gemini-limit: ...and is owned by the live auto-continue toggle",
          live.limit_from_startup() is False)

    # a provider with no patterns of its own is untouched by either CLI's
    shell = mk("Shell", kind=AgentKind.CMD)
    shell._on_pty_output("pty", quota() + FOOTER)
    check("gemini-limit: a plain shell agent is never limit-blocked",
          not shell.is_limit_blocked())

    # --- verification: agy answers a still-spent quota with a NEW message ----
    v = mk("Verify")
    v._on_pty_output("pty", quota() + FOOTER)
    first_reset = v.limit_resets_at()
    v._screen_tail = quota() + "\nContinue\n" + quota("59m1s", "500") + FOOTER
    check("gemini-limit: a fresh refusal after the nudge means STILL blocked",
          v.recheck_limit() is True and v.is_limit_blocked())
    check("gemini-limit: ...and the retry waits out the NEW countdown, not the "
          "spent one", v.limit_resets_at() != first_reset
          and v.limit_resets_at() - _time.time() > 3000)
    # ...and now nothing newer appears: the messages are still in the
    # scrollback (they never go away, there being no menu to tear down), but the
    # newest is the one already accounted for, so the agent is going again
    v._screen_tail = (quota() + "\nContinue\n" + quota("59m1s", "500")
                      + "\nworking on it...\n" + FOOTER)
    check("gemini-limit: the message merely lingering means it RESUMED",
          v.recheck_limit() is False and not v.is_limit_blocked())

    # --- the wiring ----------------------------------------------------------
    with _resume_window("ai-hive-gemlimit-") as (win, ws, _tmp):
        gem = mk("GemCut")
        gem._on_pty_output("pty", quota() + FOOTER)
        ws.agents.append(gem)
        check("gemini-limit: the workspace's blocked count sees it (hourglass)",
              win.manager.workspace_stats(ws.id)["limit_blocked"] == 1)

        # The account reading behind the no-`due` trigger is CLAUDE's plan, which
        # says nothing at all about a Gemini quota -- so that shortcut must not
        # reach a Gemini agent.
        win._resume_blocked_agents()
        _drain(win)
        check("gemini-limit: the Claude account's cleared edge does NOT resume a "
              "Gemini agent", sent(gem) == "" and gem.is_limit_blocked())

        # its own countdown does, through the network-free watchdog
        gem._limit_resets_at = now + 3600
        win._check_limit_resets()
        _drain(win)
        check("gemini-limit: an agent whose countdown has not run out waits",
              sent(gem) == "")
        gem._limit_resets_at = now - 600
        # ...and with NO usage reading of any kind in the app. The Gemini pill and
        # this path share nothing: the resume is driven entirely by the countdown
        # the agent's own message stated, so a usage readout that is missing, stale
        # or wrong can never be the reason a Continue fails to go out.
        check("gemini-limit: the resume path holds no usage reading at all",
              win.plan_usage() is None)
        win._check_limit_resets()
        _drain(win)
        check("gemini-limit: the watchdog resumes it once the countdown has passed",
              AUTO_CONTINUE_TEXT in sent(gem))
        # Esc closes CLAUDE's options menu. agy has none, and an Esc there would
        # clear whatever the user had half-typed instead.
        check("gemini-limit: no stray Esc is sent (there is no menu to dismiss)",
              "\x1b" not in sent(gem))


def test_transcript_limit_reader():
    """The conversation on disk says whether an agent is still cut off. It
    ends on a cut-off the user's (or a task's) work ran into, in either
    wording, with the reset anchored to when the banner was written or the
    epoch the record states. Real work after it ends it; plumbing (a
    background task's own turn, a recap, a disconnect notice) neither
    starts a real one nor ends one, and is flagged `synthetic` only on
    positive evidence. Startup recovery and the resume pass both read this."""
    import time as _time
    from app import limit_banner, transcripts

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-limit-reader-"))

    iso, assistant = _iso, _reply

    def write_transcript(cwd, sid, records):
        _write_records(cwd, sid, records)

    now = _time.time()
    cwd = str(tmp)
    # no "(Area/City)": the anchor below is built in LOCAL time, and a named
    # zone would read "3am" in that zone instead (test_reset_clock_zones)
    BANNER = "You've hit your session limit \xb7 resets 3am"

    # --- reading the durable record -----------------------------------------
    # The MOST RECENT 02:42 local: the wall time matters (it is what makes
    # "resets 3am" land 18 minutes later, the anchoring this test is about) but
    # the DATE must not. Pinned to a fixed calendar day this test passed for a
    # while and then began failing on its own, once that day fell outside
    # STARTUP_RECOVERY_MAX_AGE_S and recovery correctly skipped it as stale.
    _lt = _time.localtime(now)
    cut_at = _time.mktime((_lt.tm_year, _lt.tm_mon, _lt.tm_mday,
                           2, 42, 0, 0, 0, -1))
    if cut_at > now:
        cut_at -= 86400
    write_transcript(cwd, "sid-cut", [assistant("working", cut_at - 600),
                                      assistant(BANNER, cut_at)])
    hit, when, resets = transcripts.ended_on_limit(cwd, "sid-cut")
    check("limit-transcript: a transcript ending on the banner is a cut-off",
          hit and abs(when - cut_at) < 2)
    lt = _time.localtime(resets)
    check("limit-transcript: the reset is anchored to WHEN THE BANNER WAS "
          "WRITTEN, not to now (02:42 + 'resets 3am' -> 03:00 THAT day)",
          (lt.tm_hour, lt.tm_min) == (3, 0) and 0 < resets - cut_at < 3600)

    # the same banner resolved against a later clock lands a full day out --
    # the bug this anchoring exists to prevent
    naive = limit_banner.parse_reset_clock(BANNER, cut_at + 6 * 3600)
    check("limit-transcript: un-anchored parsing would stall a day",
          naive - resets > 80000)

    write_transcript(cwd, "sid-went-on", [assistant(BANNER, cut_at),
                                          assistant("carrying on", cut_at + 60)])
    hit2, _, _ = transcripts.ended_on_limit(cwd, "sid-went-on")
    check("limit-transcript: a banner followed by real output is history, "
          "not a cut-off", not hit2)
    check("limit-transcript: no transcript at all is not a cut-off",
          transcripts.ended_on_limit(cwd, "sid-missing")[0] is False)

    # claude.exe 2.1.235+ injects the cut-off notice as a standalone
    # system/informational record rather than an assistant turn -- read off a
    # real transcript, not guessed (see limit_banner's module docstring). A
    # transcript-based recovery pass that only ever looked at assistant
    # records would silently pass over every one of these.
    def system_msg(content, at, subtype="informational"):
        return {"type": "system", "subtype": subtype, "isSidechain": False,
                "content": content, "timestamp": iso(at)}

    NEW_BANNER = ("Usage limit reached \xb7 continuing automatically at "
                  "10:10pm \xb7 esc or type to cancel")
    write_transcript(cwd, "sid-cut-system", [
        assistant("working", cut_at - 600),
        system_msg(NEW_BANNER, cut_at),
        # a same-record-shape sibling with no plain-string content (the real
        # turn_duration record right after it in a live transcript) must not
        # crash the read or be mistaken for a banner
        {"type": "system", "subtype": "turn_duration", "isSidechain": False,
         "durationMs": 971179, "timestamp": iso(cut_at + 1)}])
    hit_sys, when_sys, resets_sys = transcripts.ended_on_limit(
        cwd, "sid-cut-system")
    check("limit-transcript: the CURRENT 'Usage limit reached' wording, "
          "injected as a system/informational record, is recognised as a "
          "cut-off", hit_sys and abs(when_sys - cut_at) < 2)
    check("limit-transcript: its own 'continuing automatically at ...' clock "
          "is resolved, not left unknown", resets_sys > 0)

    # the CLI's own auto-continue logs "Usage limit reset (c) continuing
    # automatically" once the window reopens (verified live) -- that is
    # equally real output and must clear the cut-off exactly like an
    # assistant reply carrying on would.
    write_transcript(cwd, "sid-cli-self-resumed", [
        system_msg(NEW_BANNER, cut_at),
        system_msg("Usage limit reset \xb7 continuing automatically",
                   cut_at + 9000)])
    hit_resumed, _, _ = transcripts.ended_on_limit(cwd, "sid-cli-self-resumed")
    check("limit-transcript: the CLI's own 'Usage limit reset' notice reads "
          "as history, not a cut-off (it already resumed on its own)",
          not hit_resumed)

    # A cut-off is only real when the turn it stopped was something the user
    # (or a delivered task) actually asked for. Claude Code can turn a
    # background command's own completion into a brand-new turn with NO input
    # from anyone -- if the account is exhausted right then, that turn hits
    # the identical banner a real interruption would, but nothing of the
    # agent's actual work was lost. Observed live: an agent long done with its
    # assigned task got auto-nudged over a stray background Playwright lookup
    # finishing hours later.
    def user_msg(content, at):
        return {"type": "user", "timestamp": iso(at),
                "message": {"content": content}}

    write_transcript(cwd, "sid-bg-notify", [
        assistant("Done, merged and clean.", cut_at - 3600),
        user_msg("<task-notification>\n<task-id>abc</task-id>\n"
                 "<status>completed</status>\n</task-notification>", cut_at),
        assistant(BANNER, cut_at)])
    hit3, _, _ = transcripts.ended_on_limit(cwd, "sid-bg-notify")
    check("limit-transcript: a banner behind a <task-notification> (no real "
          "input from the user or AI Hive) is not a cut-off worth resuming",
          not hit3)

    write_transcript(cwd, "sid-real-ask", [
        assistant("Done, merged and clean.", cut_at - 3600),
        user_msg("can you also add Chess960 castling support?", cut_at),
        assistant(BANNER, cut_at)])
    hit4, _, _ = transcripts.ended_on_limit(cwd, "sid-real-ask")
    check("limit-transcript: a banner behind a REAL user prompt is still a "
          "genuine cut-off", hit4)

    write_transcript(cwd, "sid-tool-result", [
        assistant("Done, merged and clean.", cut_at - 3600),
        {"type": "user", "timestamp": iso(cut_at),
         "message": {"content": [{"type": "tool_result",
                                  "content": [{"type": "text",
                                               "text": "exit 0"}]}]}},
        assistant(BANNER, cut_at)])
    hit5, _, _ = transcripts.ended_on_limit(cwd, "sid-tool-result")
    check("limit-transcript: a banner behind an ordinary tool-result reply "
          "(mid-turn, not synthetic) is still a genuine cut-off", hit5)

    # A slash command READS like plumbing -- a bare `<command-name>` string,
    # same shape as a <task-notification> -- but the user typed it, so the
    # work behind it is theirs and a cut-off there is as real as any other.
    # Keying "synthetic" off the leading "<" alone swept these in and would
    # have silently dropped the cut-off (real transcripts do carry a
    # `<command-name>` record followed straight by the assistant turn).
    write_transcript(cwd, "sid-slash-cmd", [
        assistant("Done, merged and clean.", cut_at - 3600),
        user_msg("<command-name>/security-review</command-name>\n"
                 "<command-message>security-review</command-message>", cut_at),
        assistant(BANNER, cut_at)])
    hit6, _, _ = transcripts.ended_on_limit(cwd, "sid-slash-cmd")
    check("limit-transcript: a banner behind a USER-typed slash command is a "
          "genuine cut-off, not plumbing", hit6)

    # `synthetic` is positive evidence and must never stand in for "no banner
    # found": an early caller gates on it precisely because a banner Claude
    # has drawn but not yet WRITTEN reads as cut_off False on an existing
    # transcript, which is not evidence of anything.
    write_transcript(cwd, "sid-unflushed", [
        user_msg("please refactor the parser", cut_at - 60),
        assistant("Working on it now.", cut_at - 50)])
    unflushed = transcripts.limit_cut_off(cwd, "sid-unflushed")
    check("limit-transcript: an unwritten banner is NOT flagged synthetic "
          "(absence of evidence is not evidence)",
          unflushed is not None and not unflushed["cut_off"]
          and not unflushed["synthetic"], unflushed)
    check("limit-transcript: a real plumbing cut-off IS flagged synthetic",
          transcripts.limit_cut_off(cwd, "sid-bg-notify")["synthetic"])
    check("limit-transcript: a genuine cut-off is not flagged synthetic",
          not transcripts.limit_cut_off(cwd, "sid-real-ask")["synthetic"])
    # --- what claude.exe writes for a 429, and what comes after it ----------
    SESSION, AUTO = SESSION_BANNER, AUTO_BANNER
    user, reply, system, real_429 = _user, _reply, _system, _real_429

    def write(sid, records):
        _write_records(cwd, sid, records, as_cli=False)

    at = now - 600
    ask = user("build the parser", at - 5)
    opus = real_429("You've hit your Opus limit \xb7 resets 8pm", at,
                    now + 3 * 86400, "seven_day_opus")
    write("sid-quota", [ask, opus])
    info = transcripts.limit_cut_off(cwd, "sid-quota")
    check("limit-transcript: a real 429 record's quotaLimits epoch wins over "
          "the bare printed clock", info["cut_off"]
          and info["resets_at"] == int(now + 3 * 86400) and info["exact"]
          and info["window"] == "opus", info)
    for name, rec in [
            ("an away_summary recap",
             system("Was building the parser; the limit stopped it.",
                    at + 1800, "away_summary")),
            ("'Remote Control disconnected'",
             system("Remote Control disconnected — /login", at + 3600)),
            ("a local slash command's output",
             system("<local-command-stdout></local-command-stdout>",
                    at + 60, "local_command"))]:
        sid = "sid-after-" + str(abs(hash(name)))
        write(sid, [ask, opus, rec])
        check(f"limit-transcript: a cut-off followed by {name} is STILL a "
              f"cut-off", transcripts.limit_cut_off(cwd, sid)["cut_off"])
    write("sid-prose", [ask, reply(SESSION, at)])
    check("limit-transcript: an ordinary reply that merely starts with the "
          "banner's words is not a cut-off on disk",
          not transcripts.limit_cut_off(cwd, "sid-prose")["cut_off"])
    write("sid-self", [ask, system(AUTO, at),
                       system("Usage limit reset \xb7 continuing "
                              "automatically", at + 3600)])
    selfinfo = transcripts.limit_cut_off(cwd, "sid-self")
    check("limit-transcript: the CLI continuing by itself reads as over, and "
          "says so", not selfinfo["cut_off"] and selfinfo["self_resumed"])
    wrap = user("[Usage limit reached — grace window active. Wrap up.]",
                at, isMeta=True, usageLimitNote="wrap_up")
    write("sid-grace", [ask, wrap, reply("Checkpoint: parser half done.",
                                         at + 30)])
    check("limit-transcript: a grace-window wrap-up is a cut-off, and its own "
          "wrap-up reply does not end it",
          transcripts.limit_cut_off(cwd, "sid-grace")["cut_off"])
    write("sid-grace-on", [ask, wrap, reply("Checkpoint.", at + 30),
                           user("go on", at + 7200), reply("On it.",
                                                           at + 7210)])
    check("limit-transcript: ...until a new prompt gets a real reply",
          not transcripts.limit_cut_off(cwd, "sid-grace-on")["cut_off"])


def test_startup_recovery_arms_cut_offs():
    """Agents the limit stopped BEFORE the app opened are found from their
    transcripts and armed: the live latch can't see them, since a replayed
    screen is history. Only a transcript ending on the cut-off counts, only
    the newest window per login is acted on (all are filed in the ledger),
    a cut-off closed in an earlier run is never revived, a card the limit
    left stopped is started as a resume, and such a latch answers only to
    its own toggle."""
    import time as _time
    from PySide6.QtWidgets import QApplication
    from app import limit_ledger
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from app.terminal_agent import TerminalAgent
    from main import create_main_window

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-startup-rec-"))
    assistant = _reply

    def write_transcript(cwd, sid, records):
        _write_records(cwd, sid, records)

    from app import limit_banner

    def limit_banner_key(cwd_, sid, at):
        """The ledger identity of a cut-off written at `at` -- keyed on the
        window's RESET, the one number the live screen and the transcript both
        resolve identically."""
        reset = limit_banner.banner_reset_at(BANNER, at) or 0.0
        return limit_ledger.key_of(cwd_, sid, reset, at)

    now = _time.time()
    cwd = str(tmp)
    # no "(Area/City)": the anchor below is built in LOCAL time, and a named
    # zone would read "3am" in that zone instead (test_reset_clock_zones)
    BANNER = "You've hit your session limit \xb7 resets 3am"

    _lt = _time.localtime(now)
    cut_at = _time.mktime((_lt.tm_year, _lt.tm_mon, _lt.tm_mday,
                           2, 42, 0, 0, 0, -1))
    if cut_at > now:
        cut_at -= 86400
    write_transcript(cwd, "sid-cut", [assistant("working", cut_at - 600),
                                      assistant(BANNER, cut_at)])
    write_transcript(cwd, "sid-went-on", [assistant(BANNER, cut_at),
                                          assistant("carrying on", cut_at + 60)])

    store = SessionStore(path=tmp / "s.json")
    win = create_main_window(store)
    win.show(); pump(50)
    ws = win.manager.workspaces[0]

    def agent_for(name, sid):
        spec = build_spec(AgentKind.CLAUDE, name, cwd=cwd, pty=True)
        spec.session_id = sid
        a = TerminalAgent(spec)
        a.worker = type("W", (), {"is_running": lambda s: True,
                                  "write": lambda s, d: True,
                                  "start": lambda s: None,
                                  "dispose": lambda s: None})()
        a._prompt_ready = True
        ws.agents.append(a)
        return a

    cut = agent_for("Cut", "sid-cut")
    went_on = agent_for("WentOn", "sid-went-on")
    check("startup-recovery: armed exactly the cut-off agent",
          _recover(win) == 1)
    check("startup-recovery: the cut-off agent is latched, with its reset time",
          cut.is_limit_blocked() and cut.limit_resets_at() is not None)
    check("startup-recovery: the latch is marked as coming from startup",
          cut.limit_from_startup() is True)
    check("startup-recovery: an agent without the stoppage message is untouched",
          not went_on.is_limit_blocked())

    # A card left stopped is STARTED here, unlike an ordinary restore: it was
    # the limit that stopped this agent, not the user, so leaving it alone
    # would drop exactly the work this feature exists to rescue. It must come
    # back as a RESUME -- a fresh start would mint a new session id and abandon
    # the transcript that proved the cut-off.
    stopped = agent_for("Stopped", "sid-cut")
    started = []
    stopped.worker = type("W", (), {"is_running": lambda s: False,
                                    "write": lambda s, d: True,
                                    "start": lambda s: started.append(1),
                                    "dispose": lambda s: None})()
    _recover(win)
    check("startup-recovery: an agent the LIMIT stopped is started, not left "
          "stopped", stopped.is_limit_blocked() and started == [1])
    check("startup-recovery: it is started as a resume, keeping its pinned "
          "conversation", stopped.spec.session_id == "sid-cut")

    # --- only the most recent window is acted on ----------------------------
    # This replaced a fixed age bound, which asked the wrong question (how OLD
    # is this) instead of the one that decides (was it the LAST thing that
    # happened) -- and had begun silently skipping real cut-offs once its
    # 36-hour window elapsed. Agents stopped by one window all state the same
    # reset clock, so they group; an earlier window is recorded, not revived.
    older_at, newer_at = now - 30 * 3600, now - 2 * 3600
    write_transcript(cwd, "sid-win-old", [assistant(BANNER, older_at)])
    write_transcript(cwd, "sid-win-new", [assistant(BANNER, newer_at)])
    # an agent on another Claude login (app/accounts.py) was cut off by that
    # login's own window, older than the main login's newest: still its newest
    write_transcript(cwd, "sid-win-acct", [assistant(BANNER, older_at - 3600)])
    w_old = agent_for("WinOld", "sid-win-old")
    w_new = agent_for("WinNew", "sid-win-new")
    w_acct = agent_for("WinAcct", "sid-win-acct")
    w_acct.spec.account = "extra-login"
    _recover(win)
    check("startup-recovery: the most recent window is armed",
          w_new.is_limit_blocked())
    check("startup-recovery: an earlier window is left alone",
          not w_old.is_limit_blocked())
    check("startup-recovery: another login's newest window is armed too, "
          "though the main login's is newer",
          w_acct.is_limit_blocked())

    # ...but it IS recorded: the ledger is complete even where the action is
    # selective, because the record is what the next feature reads
    entries = limit_ledger.read_all(str(tmp))
    filed = {r.get("session_id") for r in entries
             if r.get("event") == limit_ledger.CUT_OFF}
    check("startup-recovery: every cut-off found is filed in the ledger, "
          "including the ones not acted on",
          {"sid-cut", "sid-win-old", "sid-win-new"} <= filed)
    newest = next(r for r in entries if r.get("session_id") == "sid-win-new")
    check("startup-recovery: the record names workspace, agent and local time",
          newest["ws_name"] and newest["agent_name"] == "WinNew"
          and newest["at_local"][:4].isdigit()
          and abs(newest["at"] - newer_at) < 2)

    # a cut-off already resolved in an EARLIER run is never revived: without
    # this an abandoned conversation whose transcript still ends on the banner
    # would be resumed afresh on every launch
    limit_ledger.record_outcome(
        str(tmp), limit_banner_key(cwd, "sid-win-new", newer_at),
        limit_ledger.RESUMED, tries=1)
    again = agent_for("Again", "sid-win-new")
    _recover(win)
    check("startup-recovery: a cut-off already resolved is not revived",
          not again.is_limit_blocked())

    # The `is_pty` gate above is unreachable for a claude agent, and that is
    # load-bearing rather than incidental: CLAUDE is in PTY_ONLY_KINDS, so
    # `build_spec` forces pty=True -- including inside `AgentSpec.from_dict`,
    # which is what makes a session record that has LOST its pty field (see
    # the degraded-save fallback in test_render_perm_mode_bridge) still restore as a real
    # terminal instead of a line-mode card that this feature would skip.
    from app.process_worker import AgentSpec as _Spec
    check("startup-recovery: a claude agent is pty even when asked not to be",
          build_spec(AgentKind.CLAUDE, "X", cwd=cwd, pty=False).pty is True)
    check("startup-recovery: ...and a record with no pty field restores as one",
          _Spec.from_dict({"kind": "claude", "name": "X", "cwd": cwd,
                           "provider": "claude", "session_id": "s"}).pty is True)

    # --- the toggle owns its own latches ------------------------------------
    win._startup_recovery = False
    fresh = agent_for("Fresh", "sid-cut")
    check("startup-recovery: scanning is skipped entirely while the toggle is "
          "off", _recover(win) == 0
          and not fresh.is_limit_blocked())

    # a startup latch must NOT be resumed by the OTHER toggle
    writes = []
    cut.worker = type("W", (), {
        "is_running": lambda s: True,
        "write": lambda s, d: (writes.append(d), True)[1],
        "start": lambda s: None, "dispose": lambda s: None})()
    cut._limit_resets_at = now - 3600  # its reset is well past the grace
    win._auto_continue = True          # the other switch is on...
    win._check_limit_resets()          # ...and must not act on a startup latch
    pump(1200)
    check("startup-recovery: resume-on-reset does NOT resume a startup latch",
          writes == [])
    win._startup_recovery = True
    win._check_limit_resets()
    pump(1200)
    check("startup-recovery: its own toggle DOES resume it",
          any("Continue" in d for d in writes))
    win.close()


def test_startup_recovery_waits_for_cli_check():
    """The window opens while the CLIs are checked for updates, so the
    recovery scan can finish before a cut-off agent was able to start. A
    start clears the limit latch, so an agent armed before its start would
    never carry on: it is armed once its CLI's check is over."""
    import time as _time
    from PySide6.QtWidgets import QApplication
    from app.process_worker import AgentKind, WorkerState, build_spec
    from app.session_store import SessionStore
    from main import create_main_window
    from .updates import _Gate, _gate_targets

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-startup-wait-"))
    win = create_main_window(SessionStore(path=tmp / "s.json"))
    win._save_timer.stop()
    ws = win.manager.workspaces[0]
    at = _time.time() - 3600
    _write_records(str(tmp), "sid-cut", [
        _reply("You've hit your session limit \xb7 resets 3am", at)])
    spec = build_spec(AgentKind.CLAUDE, "Cut", cwd=str(tmp), pty=True)
    spec.session_id = "sid-cut"
    agent = win.manager.add_terminal(ws.id, spec, autostart=False)
    agent.spec.resume = True
    starts = []
    agent.worker.start = lambda: (
        starts.append(agent.spec.session_id),
        agent.worker._set_state(WorkerState.STARTING))
    agent.worker.is_running = lambda: bool(starts)
    gate = _Gate(_gate_targets()[:1])
    try:
        win.arm_cli_updates(gate.updates)
        agent.start()
        win.recover_blocked_at_startup()
        deadline = _time.monotonic() + 10
        while win.startup_scan_pending() and _time.monotonic() < deadline:
            pump(10)
        check("startup-recovery: an agent waiting for its CLI's check is "
              "not armed before it starts",
              starts == [] and not agent.is_limit_blocked()
              and not win.startup_scan_pending())
        gate.ends("claude")
        check("startup-recovery: ...and is armed once it started, on its own "
              "conversation", starts == ["sid-cut"]
              and agent.is_limit_blocked() and win._startup_armed == 1,
              (starts, agent.is_limit_blocked(), win._startup_armed))
    finally:
        gate.over()
        win.close()
        QApplication.processEvents()
        shutil.rmtree(tmp, ignore_errors=True)


def test_startup_recovery_scan_races():
    """The startup transcript reads run off the GUI thread, and an agent
    that changed meanwhile is not armed: one whose pin moved to another
    conversation (a /resume, a Restart, a lane), or whose conversation
    carried on before the verdict landed. Each skip is audited, and the
    dropped cut-off is filed under neither conversation."""
    import time as _time
    from PySide6.QtWidgets import QApplication
    from app import limit_ledger
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from app.terminal_agent import TerminalAgent
    from main import create_main_window

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-startup-rec-"))
    assistant = _reply

    def write_transcript(cwd, sid, records):
        _write_records(cwd, sid, records)

    from app import transcripts

    now = _time.time()
    cwd = str(tmp)
    # no "(Area/City)": the anchor below is built in LOCAL time, and a named
    # zone would read "3am" in that zone instead (test_reset_clock_zones)
    BANNER = "You've hit your session limit \xb7 resets 3am"

    store = SessionStore(path=tmp / "s.json")
    win = create_main_window(store)
    win.show(); pump(50)
    ws = win.manager.workspaces[0]

    def agent_for(name, sid):
        spec = build_spec(AgentKind.CLAUDE, name, cwd=cwd, pty=True)
        spec.session_id = sid
        a = TerminalAgent(spec)
        a.worker = type("W", (), {"is_running": lambda s: True,
                                  "write": lambda s, d: True,
                                  "start": lambda s: None,
                                  "dispose": lambda s: None})()
        a._prompt_ready = True
        ws.agents.append(a)
        return a

    # --- a pin that moves while the reads run -------------------------------
    # The transcript reads run on a worker. An agent that moved to another
    # conversation meanwhile (a /resume, a Restart, a lane) must not be armed
    # with the cut-off of the one it left; an agent that stayed is armed.
    import threading as _threading
    moved_at = now - 3600
    write_transcript(cwd, "sid-moved", [assistant(BANNER, moved_at)])
    write_transcript(cwd, "sid-stayed", [assistant(BANNER, moved_at)])
    moved = agent_for("Moved", "sid-moved")
    stayed = agent_for("Stayed", "sid-stayed")
    inside, gate = _threading.Event(), _threading.Event()
    real_cut_off = transcripts.limit_cut_off

    def held_cut_off(cwd_, sid):
        inside.set()
        gate.wait(30)   # bounded: a broken scan fails, never hangs
        return real_cut_off(cwd_, sid)

    transcripts.limit_cut_off = held_cut_off
    try:
        started = win.recover_blocked_at_startup()
        reading = inside.wait(30)
        moved.spec.session_id = "sid-elsewhere"
        gate.set()
        deadline = _time.monotonic() + 10
        while win.startup_scan_pending() and _time.monotonic() < deadline:
            pump(10)
    finally:
        gate.set()
        transcripts.limit_cut_off = real_cut_off
    check("startup-recovery: the reads run off the GUI thread",
          started and reading and not win.startup_scan_pending())
    check("startup-recovery: a result for an agent whose pin changed during "
          "the scan is dropped",
          not moved.is_limit_blocked() and win._startup_armed == 1)
    check("startup-recovery: ...while an agent that kept its pin is armed",
          stayed.is_limit_blocked())
    filed = {r.get("session_id") for r in limit_ledger.read_all(str(tmp))}
    check("startup-recovery: ...and the dropped cut-off is not filed under "
          "either conversation",
          "sid-moved" not in filed and "sid-elsewhere" not in filed
          and "sid-stayed" in filed)
    log = store.path.with_suffix(".log").read_text(encoding="utf-8")
    check("startup-recovery: ...and the skip is audited",
          "STARTUP-SKIP agent=Moved (its conversation changed" in log)

    # --- a conversation that carries on while the reads run -----------------
    # Autostart resumed the agent and the user typed into it before the
    # worker's verdict landed. The arming reads the transcript again.
    write_transcript(cwd, "sid-carried", [assistant(BANNER, moved_at)])
    carried = agent_for("Carried", "sid-carried")
    read_once, release = _threading.Event(), _threading.Event()

    def read_then_hold(cwd_, sid):
        verdict = real_cut_off(cwd_, sid)
        if sid == "sid-carried":
            read_once.set()
            release.wait(30)   # bounded: a broken scan fails, never hangs
        return verdict

    transcripts.limit_cut_off = read_then_hold
    try:
        win.recover_blocked_at_startup()
        stale_read = read_once.wait(30)
        write_transcript(cwd, "sid-carried",
                         [assistant(BANNER, moved_at),
                          assistant("back at it", moved_at + 60)])
        release.set()
        deadline = _time.monotonic() + 10
        while win.startup_scan_pending() and _time.monotonic() < deadline:
            pump(10)
    finally:
        release.set()
        transcripts.limit_cut_off = real_cut_off
    log = store.path.with_suffix(".log").read_text(encoding="utf-8")
    check("startup-recovery: a conversation that carried on during the scan "
          "is not armed",
          stale_read and not win.startup_scan_pending()
          and not carried.is_limit_blocked()
          and "STARTUP-SKIP agent=Carried (its conversation carried on" in log)

    # --- an agent asleep since before this launch --------------------------
    # Free up RAM stopped it, not the limit: only the user wakes it. One this
    # launch put to sleep may have been cut off at close, so it is rescued.
    starts = []
    for name in ("Slept", "Napped", "Held"):
        sid = f"sid-{name.lower()}"
        write_transcript(cwd, sid, [assistant(BANNER, moved_at)])
        a = agent_for(name, sid)
        a.worker.is_running = lambda: False
        a.worker.start = lambda n=name: starts.append(n)
        a.restored_asleep = name != "Napped"
        if name == "Held":      # its folder was missing, and is back by now
            a.hold_for_missing_folder()
            a._folder_checked = ("", 0.0)
        else:
            a.mark_asleep()
    win.recover_blocked_at_startup()
    deadline = _time.monotonic() + 10
    while win.startup_scan_pending() and _time.monotonic() < deadline:
        pump(10)
    check("startup-recovery: an agent asleep since the last close is not "
          "woken, one this launch put to sleep is", starts == ["Napped"],
          starts)
    win.close()


def test_limit_latch_padded_and_guttered_screens():
    """The screen latch finds a banner however Claude's frame surrounds it:
    above dozens of blank padding rows (the scrape counts content, not
    lines), or painted as a tool-result row behind the U+23BF gutter and a
    no-break space (an agent sat spent for 36 minutes with no trace). A
    latch recovered at startup arms the echo guard too. recheck_limit keeps
    its raw-line window, or a torn-down menu would never read as resumed."""
    import time as _time
    from PySide6.QtWidgets import QApplication
    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import TerminalAgent

    QApplication.instance() or QApplication([])

    BANNER = ("You've hit your session limit \xb7 resets 9:30pm "
              "(Europe/Bucharest)")
    # a LATER window's cut-off: successive 5-hour windows never end at the same
    # wall time, which is what makes the banner line a cut-off's identity
    NEXT = ("You've hit your session limit \xb7 resets 2:30am "
            "(Europe/Bucharest)")
    MENU = ("What do you want to do?\n"
            "> 1. Stop and wait for limit to reset\n"
            "  2. Upgrade your plan\n")
    # Claude's TUI pads its frame with blank rows, so the banner ends up far
    # above the bottom in LINES while being close to it in CONTENT. Measured on
    # real screen snapshots: a raw [-40:] slice spanned 432 chars / 5 non-blank
    # lines. This is the frame that lost a genuine cut-off.
    PADDED = BANNER + "\n" + "\n" * 60 + "> try \"fix the tests\"\n  ? for shortcuts\n"

    def mk(name="Coder"):
        a = TerminalAgent(build_spec(AgentKind.CLAUDE, name, cwd=SCRATCH_CWD))
        a._prompt_ready = True
        return a

    # --- 1. the scrape window counts CONTENT, not padding -------------------
    a = mk()
    a._screen_tail = PADDED
    a._scrape_limit()
    check("limit-scrape: a banner above the TUI's blank padding still latches",
          a.is_limit_blocked())
    check("limit-scrape: ...and it carries the reset clock the banner stated",
          a.limit_resets_at() is not None)

    # the two callers that deliberately keep RAW-line windows must not have
    # been widened along with it: recheck_limit reaching further back would
    # find a torn-down menu forever and never report a resume
    b = mk()
    b.mark_limit_blocked(_time.time() + 60, from_startup=False, banner=BANNER)
    b._screen_tail = MENU + "\n" * 60 + "  ? for shortcuts\n"
    check("limit-scrape: recheck_limit still uses raw lines (a menu pushed "
          "past 40 raw lines reads as resumed)",
          b.recheck_limit() is False)

    # --- 2. a disk-recovered latch arms the banner-echo guard ---------------
    # The live re-latch this prevents was observed one SECOND after a verified
    # resume, and dated its phantom cut-off a full day out.
    c = mk()
    c.mark_limit_blocked(1786127400.0, from_startup=True,
                         cut_off_at=1786127061.0, window="session",
                         banner=BANNER)
    c.clear_limit_block()          # what a successful resume does
    c._screen_tail = PADDED        # the same banner, still on screen
    c._scrape_limit()
    check("limit-echo: a startup-armed latch is not re-raised by its own "
          "banner after the resume",
          not c.is_limit_blocked())
    c._screen_tail = NEXT + "\n" + "\n" * 60 + "  ? for shortcuts\n"
    c._scrape_limit()
    check("limit-echo: ...but a genuinely NEW cut-off still latches",
          c.is_limit_blocked())

    # --- 5. the banner under Claude's own tool-result gutter ----------------
    # A 429 that lands while a tool is still running is painted as a TOOL-RESULT
    # ROW, not as a bare line: "\u23bf" in front of it, and a NO-BREAK space
    # between the two. _GUTTER had neither, so banner_line's .match anchored on
    # the glyph and returned "", which hid the cut-off from the live scrape AND
    # from _note_limit_skip, which calls the same function, so not even a
    # NO-LATCH line was written. Observed live 2026-08-31: an agent sat spent
    # for 36 minutes with no trace of it anywhere. This fixture has to keep the
    # gutter glyphs, or it tests a screen the TUI never draws.
    GUTTERED = (
        "\u25cf Bash(cd \"C:/Users/molna/...\" && cat > /tmp/slim.mjs)\n"
        "  \u23bf\xa0raw 37175 b64 14448 chunks@1400 11\n"
        "  \u23bf\xa0Allowed by auto mode classifier\n"
        "  \u23bf\xa0" + BANNER + "\n"
        "    /upgrade or /usage-credits to finish what you're working on.\n"
        + "\n" * 60 + "> try \"fix the tests\"\n  ? for shortcuts\n")

    g = mk()
    g._screen_tail = GUTTERED
    g._scrape_limit()
    check("limit-gutter: a banner painted as a tool-result row (U+23BF plus a "
          "no-break space) still latches", g.is_limit_blocked())
    check("limit-gutter: ...and still carries the reset clock the banner "
          "stated", g.limit_resets_at() is not None)

    from app import limit_banner as _lb
    check("limit-gutter: the assistant bullet (U+25CF) is stripped too",
          _lb.banner_line("\u25cf " + BANNER) == BANNER)
    check("limit-gutter: a leading no-break space doesn't strand the glyph "
          "behind it", _lb.banner_line("\xa0\u23bf\xa0" + BANNER) == BANNER)
    # the start-of-line anchor is still the discriminator: widening _GUTTER
    # must not let an agent's own sentence about the limit read as a cut-off
    check("limit-gutter: prose that merely mentions the banner still doesn't "
          "match",
          _lb.banner_line("\u25cf I think you've hit your session limit here")
          == "")


def test_request_repaint_takes_a_row_back():
    """request_repaint takes a ROW away and gives it back, never a column,
    then marks the settled redraw with REPAINT_DONE. One asked while another
    is in flight is queued and runs once; a size the view set meanwhile, a
    stop or a reflow inside the window cancels the marker and keeps the
    child at the right size (CLAUDE.md: one column narrower leaves a copy
    of the top row in the scrollback).

    The row stays away until Claude redraws without it, and the marker waits
    for the redraw after it came back. Claude 2.1.353 to 2.1.358 redraw only
    once the size has stood still for about 520 ms: a row given back after a
    fixed 120 ms was no change at all, so /usage closed and the input box
    stayed stranded."""
    from PySide6.QtWidgets import QApplication
    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import (REPAINT_DONE, REPAINT_HOLD_MAX_MS,
                                    REPAINT_MAX_MS, REPAINT_QUIET_MS,
                                    REPAINT_RESTORE_MS, TerminalAgent)

    QApplication.instance() or QApplication([])

    def mk(name="Coder"):
        a = TerminalAgent(build_spec(AgentKind.CLAUDE, name, cwd=SCRATCH_CWD))
        a._prompt_ready = True
        return a

    f = mk()
    check("repaint: refused when the child isn't running", not f.request_repaint())
    resizes: list = []
    f.worker.rows, f.worker.cols = 30, 100
    f.worker.is_running = lambda: True

    def took(r, c, w=f.worker):
        resizes.append((r, c))
        w.rows, w.cols = r, c
        return True
    f.worker.resize = took

    def drawn():
        f._on_pty_output("pty", "\x1b[?25l\x1b[Hredrawn\x1b[?25h")
    check("repaint: nothing in flight before a request",
          not f.repaint_in_flight())
    check("repaint: accepted for a live pty agent", f.request_repaint())
    # a row, never a column: one column narrower re-wraps Claude's rows and
    # its redraw pushes copies into the scrollback (request_repaint)
    check("repaint: takes a row first", resizes == [(29, 100)], resizes)
    # a spinner redrawn in place is not the redraw, nor is a half-read home
    f._on_pty_output("pty", "\x1b[2A\rspinner\x1b[2B")
    f._on_pty_output("pty", "\x1b[?25l\x1b[")
    pump(REPAINT_RESTORE_MS + 550)
    check("repaint: the row stays away until the child redraws without it",
          resizes == [(29, 100)] and f.repaint_in_flight(), resizes)
    f._on_pty_output("pty", "Hredrawn\x1b[?25h")    # the rest of that home
    pump(REPAINT_RESTORE_MS + 120)
    check("repaint: and comes back once it has, a home cut in two included",
          resizes == [(29, 100), (30, 100)], resizes)
    f._on_pty_output("pty", "\x1b[2A\rspinner\x1b[2B")
    pump(REPAINT_QUIET_MS + 150)
    check("repaint: no marker before the second redraw, however quiet",
          REPAINT_DONE not in f.pty_replay() and f.repaint_in_flight())
    drawn()
    pump(REPAINT_QUIET_MS + 150)
    check("repaint: ...and then nothing is in flight",
          not f.repaint_in_flight())
    check("repaint: once it settles, REPAINT_DONE follows the redraw",
          f.pty_replay().endswith("redrawn\x1b[?25h" + REPAINT_DONE),
          f.pty_replay()[-60:])
    # The view asks once per stranded box (_check_input_gap), so a request
    # refused while another was in flight was never retried and the box
    # stayed stranded. It is queued instead, and runs once that redraw is in.
    check("repaint: ...and the next one is allowed", f.request_repaint())
    n = len(resizes)
    check("repaint: one asked while another is in flight is queued",
          f.request_repaint() and len(resizes) == n, resizes[-3:])
    drawn()
    pump(REPAINT_RESTORE_MS + 60)
    f._end_repaint()                   # the quiet timer, without the wait
    check("repaint: the queued one starts once the first redraw is in",
          f.pty_replay().count(REPAINT_DONE) == 2
          and resizes[n:] == [(30, 100), (29, 100)], resizes[n - 1:])
    # a child that never homes the cursor: the caps, without the wait
    check("repaint: a child that never redraws still gets its row back",
          f._repaint_restore.isActive()
          and f._repaint_restore.interval() == REPAINT_HOLD_MAX_MS)
    f._repaint_restore.stop()
    f._restore_after_repaint()
    check("repaint: ...and its marker",
          f._repaint_cap.isActive() and not f._repaint_quiet.isActive()
          and f._repaint_cap.interval() == REPAINT_MAX_MS)
    f._end_repaint()
    check("repaint: ...and runs once, not again",
          f.pty_replay().count(REPAINT_DONE) == 3
          and resizes[n:] == [(30, 100), (29, 100), (30, 100)]
          and not f._repaint_again, resizes[n - 1:])
    check("repaint: (fixture) a fourth starts", f.request_repaint())
    f.resize(30, 100)                  # the view sized the child meanwhile
    drawn()
    pump(REPAINT_RESTORE_MS + REPAINT_QUIET_MS + 150)
    check("repaint: a size the view gave meanwhile stands, with no marker",
          resizes[-1] == (30, 100)
          and f.pty_replay().count(REPAINT_DONE) == 3, resizes)
    # a view that shrank by exactly the row taken leaves the child at the
    # size request_repaint gave it, so the worker's size alone can't tell
    check("repaint: (fixture) another starts", f.request_repaint())
    f.resize(29, 100)
    drawn()
    pump(REPAINT_RESTORE_MS + REPAINT_QUIET_MS + 150)
    check("repaint: a view one row shorter meanwhile keeps the child there",
          resizes[-1] == (29, 100) and f.worker.rows == 29
          and f.pty_replay().count(REPAINT_DONE) == 3, resizes[-3:])
    f.resize(30, 100)
    # a stop, an exit or a Restart inside the window (_cancel_reflow) still
    # gives the row back: the next child spawns at the worker's size
    check("repaint: (fixture) one starts before a stop",
          f.request_repaint() and f.worker.rows == 29)
    f._cancel_reflow()
    check("repaint: a stop inside the window gives the row back",
          f.worker.rows == 30 and resizes[-1] == (30, 100), resizes[-3:])
    pump(REPAINT_RESTORE_MS + REPAINT_QUIET_MS + 150)
    check("repaint: ...once, with no marker",
          resizes[-1] == (30, 100) and resizes[-2] == (29, 100)
          and f.pty_replay().count(REPAINT_DONE) == 3, resizes[-3:])
    # a long conversation's redraw comes in several reads, each with its own
    # home: given back 50 ms after the first one, the row returned mid-redraw
    # and the leftovers passed for the redraw after it
    check("repaint: (fixture) one starts before a long redraw",
          f.request_repaint())
    restarts: list = []
    start = f._repaint_restore.start
    f._repaint_restore.start = lambda ms: (restarts.append(ms), start(ms))
    drawn()
    f._on_pty_output("pty", "more of the same frame")
    drawn()
    check("repaint: every read of the redraw restarts the wait for its end",
          restarts == [REPAINT_RESTORE_MS] * 3 and f.worker.rows == 29,
          restarts)
    f._repaint_hold_until = 0.0
    drawn()
    check("repaint: ...but never past the hold's cap", restarts[-1] == 0,
          restarts)
    del f._repaint_restore.start
    f._cancel_reflow()
    # a submit or a typed task inside the hold gets the row back first
    for what, send in (("submit", f._note_submit),
                       ("typed task", lambda: f._write_task_to_pty("go on"))):
        check(f"repaint: (fixture) one starts before a {what}",
              f.request_repaint() and f.worker.rows == 29)
        wrote_at: list = []
        f.worker.write = lambda _t: (wrote_at.append(f.worker.rows), True)[1]
        send()
        check(f"repaint: a {what} gives the row back at once, marker pending",
              f.worker.rows == 30 and f._repaint_settling
              and not f._repaint_restore.isActive()
              and set(wrote_at) <= {30}, (resizes[-3:], wrote_at))
        f._cancel_reflow()
    f._drop_pending_submits()
    f._awaiting_reply = f._turn_open = False
    # a reflow that starts meanwhile owns the child's size and replaces the
    # scrollback the marker would have tidied
    f._reflow_timer.stop()
    f._reflow_due = False
    check("repaint: (fixture) the next one starts", f.request_repaint())
    f._begin_reflow()
    check("repaint: (fixture) the reflow took it over",
          not f.repaint_in_flight() and not f._repaint_restore.isActive())
    pump(REPAINT_RESTORE_MS + REPAINT_QUIET_MS + 150)
    check("repaint: a reflow that starts meanwhile cancels it, no marker",
          f._reflow_step == "tall" and resizes[-1][0] > 30
          and f.pty_replay().count(REPAINT_DONE) == 3, resizes[-3:])
    f._cancel_reflow()


def test_limit_wait_asks_for_a_repaint():
    """A cut-off agent whose TUI never shows its prompt (a card in a
    workspace nobody opened gets no resize, so no redraw) is asked to
    redraw once, after a few quiet watchdog ticks, and a refused resume
    costs no attempt. Before, it waited every minute until the user clicked
    that workspace."""
    import time as _time
    from PySide6.QtWidgets import QApplication
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from app.widgets.main_window import LIMIT_REPAINT_AFTER_WAITS
    from main import create_main_window

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-limit-wait-"))
    BANNER = ("You've hit your session limit \xb7 resets 9:30pm "
              "(Europe/Bucharest)")

    store = SessionStore(path=tmp / "session.json")
    win = create_main_window(store)
    ws = win.manager.create_workspace("W", str(tmp))
    # autostart=False: the default launches a real claude before the stubs
    # below are in place
    agent = win.manager.add_terminal(ws.id, build_spec(AgentKind.CLAUDE, "A",
                                                       cwd=str(tmp)),
                                     autostart=False)
    agent._prompt_ready = False    # a card the user has never opened
    asked: list = []
    logged: list = []
    win._limit_audit = logged.append
    agent.request_repaint = lambda: (asked.append(1), True)[1]
    agent.worker.is_running = lambda: True
    agent.mark_limit_blocked(_time.time() - 60, from_startup=True,
                             banner=BANNER)
    for _ in range(LIMIT_REPAINT_AFTER_WAITS - 1):
        win._auto_continue_agent(agent)
    check("limit-wait: a booting TUI is left alone at first", not asked)
    win._auto_continue_agent(agent)
    check("limit-wait: after a few quiet ticks the TUI is asked to redraw",
          len(asked) == 1)
    win._auto_continue_agent(agent)
    check("limit-wait: and it is asked exactly once, not every tick",
          len(asked) == 1)
    check("limit-wait: the same wait is logged once a minute, not every tick",
          sum(line.startswith("WAIT ") for line in logged) == 1, logged)
    check("limit-wait: a refused resume still consumes no attempt",
          agent.limit_attempts() == 0)
    agent._prompt_ready = True
    win._auto_continue_agent(agent)
    check("limit-wait: the counter resets once the prompt is live",
          win._limit_wait_ticks.get(agent.id) is None)
    win.close()


def test_limit_waits_stay_safe():
    """The waits around a limit reset are short, but each keeps the margin it
    is there for."""
    from app import review_limits
    from app.widgets import main_window as mw
    check("limit-waits: a clock printed to the minute is never acted on early",
          mw.LIMIT_RESET_GRACE_S > 60 and review_limits.GRACE_S > 60)
    check("limit-waits: Claude's own continue, due by 150 s, goes first",
          mw.CLAUDE_OWN_CONTINUE_S > 150 + mw.LIMIT_WATCH_MS / 1000)
    check("limit-waits: a quiet TUI still gets three minutes before a redraw",
          mw.LIMIT_REPAINT_AFTER_WAITS * mw.LIMIT_WATCH_MS == 180_000)


def test_reset_clock_zones():
    """A banner's clock is read in the zone it names, and "tomorrow" keeps the
    wall time on the night the clocks change.

    claude.exe prints "resets 3am (Europe/Bucharest)" in ITS zone, which only
    matches Python's local zone when nothing sets an IANA `TZ` (Node honours
    one, the Windows C runtime does not). And the old rollover added 86400 s,
    which lands an hour off on a 23- or 25-hour night. Every check here pins
    its zone explicitly, so it holds on a machine in any zone.
    """
    import datetime as _dt
    import time as _time
    from zoneinfo import ZoneInfo
    from app import limit_banner as lb
    from app import scheduled_send as ss

    tokyo, buc = ZoneInfo("Asia/Tokyo"), ZoneInfo("Europe/Bucharest")

    def wall(epoch, tz):
        d = _dt.datetime.fromtimestamp(epoch, tz)
        return (d.month, d.day, d.hour, d.minute)

    # --- the named zone wins over the local one -----------------------------
    now = _dt.datetime(2026, 9, 24, 22, 0, tzinfo=tokyo).timestamp()
    at = lb.parse_reset_clock("You've hit your session limit \xb7 resets 3am "
                              "(Asia/Tokyo)", now)
    check("reset-zone: a bare clock is read in the zone the banner names",
          at is not None and wall(at, tokyo) == (9, 25, 3, 0)
          and 0 < at - now <= 5 * 3600, at and wall(at, tokyo))
    at2 = lb.parse_reset_clock("You'vehityoursessionlimit\xb7resets3am"
                               "(Asia/Tokyo)", now)
    check("reset-zone: ...also when the renderer dropped the spaces",
          at2 == at)
    wrapped = lb.banner_clock_text(
        "You've hit your session limit \xb7 resets 3am\n(Asia/Tokyo)\n")
    check("reset-zone: a zone wrapped onto the next row is still read",
          lb.parse_reset_clock(wrapped, now) == at, wrapped)
    dated = lb.parse_reset_clock("You've hit your weekly limit \xb7 resets "
                                 "Sep 30, 9am (Asia/Tokyo)", now)
    check("reset-zone: a dated clock is read in the named zone too",
          dated is not None and wall(dated, tokyo) == (9, 30, 9, 0))
    local = lb.parse_reset_clock("resets 3am", now)
    check("reset-zone: an unknown zone falls back to the local one",
          lb.parse_reset_clock("resets 3am (Mars/Olympus_Mons)", now) == local
          and lb.parse_reset_clock("resets 3am (esc to cancel)", now) == local)

    # --- DST: tomorrow is the same WALL time, not now + 24 h ----------------
    # Bucharest leaves summer time at 04:00 on 2026-10-25, so that day is 25 h.
    eve = _dt.datetime(2026, 10, 24, 23, 0, tzinfo=buc).timestamp()
    fall = lb.parse_reset_clock("resets 10pm (Europe/Bucharest)", eve)
    check("reset-zone: a rollover across the autumn change keeps 10pm",
          fall is not None and wall(fall, buc) == (10, 25, 22, 0),
          fall and wall(fall, buc))
    # ...and enters it at 03:00 on 2026-03-29, a 23 h day
    spring_eve = _dt.datetime(2026, 3, 28, 23, 0, tzinfo=buc).timestamp()
    spring = lb.parse_reset_clock("resets 9pm (Europe/Bucharest)", spring_eve)
    check("reset-zone: a rollover across the spring change keeps 9pm",
          spring is not None and wall(spring, buc) == (3, 29, 21, 0),
          spring and wall(spring, buc))

    # the local zone's own change, when it has one this year: the same rule
    # through the local path (no zone printed) and the scheduler's clock field
    t = _time.mktime((2026, 1, 1, 12, 0, 0, 0, 0, -1))
    change = None
    for _ in range(366):
        if _time.localtime(t).tm_isdst != _time.localtime(t + 86400).tm_isdst:
            change = t
            break
        t += 86400
    if change is None:
        skip('reset-zone', 'local zone has no DST change, nothing to roll over')
    else:
        lt = _time.localtime(change)
        eve_local = _time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday,
                                  23, 0, 0, 0, 0, -1))
        for name, got in (
                ("limit banner", lb.parse_reset_clock("resets 10pm", eve_local)),
                ("scheduled send", ss.parse_clock("22:00", eve_local))):
            got_lt = _time.localtime(got)
            check(f"reset-zone: {name} rollover across the LOCAL clock change "
                  "keeps the wall time",
                  (got_lt.tm_hour, got_lt.tm_min) == (22, 0)
                  and 0 < got - eve_local < 26 * 3600,
                  (got_lt.tm_hour, got_lt.tm_min))
    # the banner's clock is the NEXT occurrence of that wall time
    from app.terminal_agent import parse_reset_clock
    base = _time.mktime((2026, 8, 2, 23, 50, 0, 0, 0, -1))   # 23:50 local
    at = parse_reset_clock("\xb7 resets 4:40am", base)
    lt = _time.localtime(at)
    check("reset-zone: a small-hours reset read late at night rolls over "
          "to tomorrow",
          (lt.tm_hour, lt.tm_min) == (4, 40) and at > base
          and at - base < 6 * 3600)
    noon = _time.mktime((2026, 8, 2, 12, 0, 0, 0, 0, -1))
    lt2 = _time.localtime(parse_reset_clock("resets 8:30pm", noon))
    check("reset-zone: pm is read as afternoon, same day",
          (lt2.tm_hour, lt2.tm_min) == (20, 30))
    lt3 = _time.localtime(parse_reset_clock("resets 12:15am", noon))
    check("reset-zone: 12:15am is after midnight, not noon",
          (lt3.tm_hour, lt3.tm_min) == (0, 15))
    check("reset-zone: a banner with no time yields no reset",
          parse_reset_clock("You've hit your session limit") is None)


def test_limit_banner_wordings():
    """Every cut-off wording claude.exe prints is a banner, with its window
    and its clock, also when painted with cursor jumps instead of spaces;
    warnings, prose and the CLI's own reset notice are not. The clock comes
    from the banner, never from another "resets" on screen, and "press
    enter to continue" is due now."""
    import time as _time
    from app import limit_banner as lb
    from app.terminal_agent import _CSI_RE

    jumps, hm = _jumps, _hm
    SESSION, AUTO = SESSION_BANNER, AUTO_BANNER

    # --- 1. a banner painted with cursor jumps ------------------------------
    painted = _CSI_RE.sub("", jumps(SESSION))
    check("limit-banner: a jump-painted banner has no spaces left once "
          "escapes are stripped",
          " " not in painted, painted)
    check("limit-banner: ...and is recognised anyway",
          lb.banner_line(painted) != "")
    check("limit-banner: ...with its window",
          lb.banner_window(painted) == "session")
    check("limit-banner: ...and its clock",
          hm(lb.parse_reset_clock(lb.banner_clock_text(painted))) == (18, 40))
    check("limit-banner: the spaced and the jump-painted rendering are the "
          "SAME cut-off", lb.same_banner(painted, SESSION))
    check("limit-banner: ...while two windows' banners are not",
          not lb.same_banner(SESSION, SESSION.replace("6:40pm", "11:40pm")))
    check("limit-banner: a wrapped first row that already has the clock "
          "matches the transcript's whole line",
          lb.same_banner("You've hit your session limit \xb7 resets 6:40pm",
                         SESSION))
    check("limit-banner: ...but one cut before the clock does not",
          not lb.same_banner("You've hit your session limit \xb7", SESSION))
    check("limit-banner: the auto-continue line survives jump-painting",
          lb.banner_line(_CSI_RE.sub("", jumps(AUTO))) != "")

    # --- 2. every cut-off wording in claude.exe 2.1.281 ---------------------
    for line, window in [
            ("You've hit your limit \xb7 resets 3am \xb7 progress saved",
             "usage"),
            ("You've hit your Fable limit \xb7 resets Sep 30, 9am "
             "(Europe/Bucharest)", "fable"),
            ("You've hit your Opus limit \xb7 resets Oct 1, 2:15pm", "opus"),
            ("You've hit your usage credit limit", "credit"),
            ("You've hit your monthly spend limit.", "usage"),
            ("You're out of usage credits \xb7 resets 3am", "credit"),
            (AUTO, ""),
            ("Usage limit reached \xb7 wrapping up", ""),
            ("Usage limit reached", ""),
            ("Your usage limit has reset \xb7 press enter to continue", "")]:
        check(f"limit-banner: recognised {line[:44]!r}",
              lb.banner_line("  ⎿\xa0" + line) != ""
              and lb.banner_window(line) == window, lb.banner_window(line))
    for line in ['Usage limit reached" cut-off',
                 "Usage limit reached. I'll pause here.",
                 "You've hit your limit on retries, so I stopped",
                 "You've hit your fast limit \xb7 using the standard model",
                 "Approaching session limit \xb7 resets 3am",
                 "You've used 90% of your weekly limit \xb7 resets Sep 30, 9am",
                 "● I think you've hit your session limit here",
                 "Usage limit reset \xb7 continuing automatically"]:
        check(f"limit-banner: NOT a cut-off {line[:44]!r}",
              lb.banner_line(line) == "")
    check("limit-banner: the CLI's own reset notice is recognised as the "
          "END of a cut-off, spaced or not",
          lb.is_reset_notice("Usage limit reset \xb7 continuing automatically")
          and lb.is_reset_notice("Usagelimitreset\xb7continuingautomatically"))

    yr = _time.localtime(lb.parse_reset_clock(
        "You've hit your weekly limit \xb7 resets Jan 2, 2031, 3:15pm"))
    check("limit-banner: a dated clock with a year resolves exactly",
          (yr.tm_year, yr.tm_mon, yr.tm_mday, yr.tm_hour, yr.tm_min)
          == (2031, 1, 2, 15, 15))
    check("limit-banner: a dated clock is exact, a bare one is not",
          lb.reset_is_dated("You've hit your Fable limit \xb7 resets Sep 30, "
                            "9am") and not lb.reset_is_dated(SESSION))
    check("limit-banner: 'press enter to continue' and 'continuing "
          "shortly' are due now",
          lb.banner_due_now("Your usage limit has reset \xb7 press enter to "
                            "continue")
          and lb.banner_due_now("Usage limit reached \xb7 continuing shortly "
                                "\xb7 esc to cancel")
          and not lb.banner_due_now(AUTO))
    region = ("the cache resets 11pm nightly, so rerun after\n"
              "You've hit your session limit\n  ? for shortcuts\n")
    check("limit-banner: the clock comes from the banner, never from "
          "another 'resets' elsewhere on screen",
          lb.parse_reset_clock(lb.banner_clock_text(region)) is None)
    check("limit-banner: a banner wrapped before its clock still yields "
          "the clock from the next row",
          hm(lb.parse_reset_clock(lb.banner_clock_text(
              "You've hit your session limit \xb7 resets\n"
              "6:40pm (Europe/Bucharest)"))) == (18, 40))


def test_limit_latch_on_the_pty():
    """The live latch, end to end through the pty: a jump-painted banner
    latches with its clock and is the same cut-off as its spaced repaint;
    prose that starts with the words does not latch; a latch never borrows
    another line's clock; a weekly bare clock is not exact while a dated
    one is; "press enter to continue" latches as due now."""
    import time as _time
    from PySide6.QtWidgets import QApplication
    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import AgentStatus, TerminalAgent

    QApplication.instance() or QApplication([])
    cwd = str(Path(tempfile.mkdtemp(prefix="ai-hive-limit-pty-")))
    jumps, hm = _jumps, _hm
    SESSION = SESSION_BANNER

    def mk(name):
        a = TerminalAgent(build_spec(AgentKind.CLAUDE, name, cwd=cwd))
        a._prompt_ready = True
        a.status = AgentStatus.RUNNING
        return a

    live = mk("Live")
    live._on_pty_output("pty", "\r\n  ⎿" + jumps(SESSION, 5) + "\r\n")
    check("limit-latch: a jump-painted banner arriving on the pty "
          "latches", live.is_limit_blocked())
    check("limit-latch: ...with the clock it stated",
          hm(live.limit_resets_at()) == (18, 40))
    live.clear_limit_block()             # what a verified resume does
    live._screen_tail = SESSION + "\n  ? for shortcuts\n"   # repainted spaced
    live._scrape_limit()
    check("limit-latch: the same banner repainted WITH spaces is not a "
          "new cut-off (no re-latch after a resume)",
          not live.is_limit_blocked())

    prose = mk("Prose")
    prose._screen_tail = 'Usage limit reached" cut-off\nmore prose\n'
    prose._scrape_limit()
    check("limit-latch: an agent quoting 'Usage limit reached' is not "
          "latched",
          not prose.is_limit_blocked())

    unrelated = mk("Unrelated")
    unrelated._screen_tail = ("the token resets Sep 4, 3:59am\n"
                              "You've hit your session limit\n")
    unrelated._scrape_limit()
    check("limit-latch: a latch never borrows another line's clock",
          unrelated.is_limit_blocked()
          and unrelated.limit_resets_at() is None)

    weekly = mk("WeeklyBare")
    weekly._screen_tail = "You've hit your weekly limit \xb7 resets 8pm\n"
    weekly._scrape_limit()
    check("limit-latch: a weekly banner with a bare clock is NOT exact",
          weekly.is_limit_blocked() and weekly.limit_window() == "weekly"
          and not weekly.limit_reset_exact())
    fable = mk("FableDated")
    fable._screen_tail = ("You've hit your Fable limit \xb7 resets Sep 30, "
                          "9am\n")
    fable._scrape_limit()
    check("limit-latch: a dated 7-day banner IS exact",
          fable.limit_window() == "fable" and fable.limit_reset_exact())
    stale = mk("Stale")
    stale._screen_tail = ("Your usage limit has reset \xb7 press enter to "
                          "continue\n")
    stale._scrape_limit()
    check("limit-latch: 'press enter to continue' latches as due now",
          stale.is_limit_blocked()
          and (stale.limit_resets_at() or 1e18) <= _time.time() + 1)


def test_transcript_incremental_reads():
    """An append must match a cold read across split UTF-8, grace turns
    and compaction boundaries. No historical records should be parsed."""
    import json
    from unittest.mock import patch
    from app import transcripts as tx

    def read(path):
        return (tx._read_latest_ai_title(str(path)),
                tx._read_latest_token_usage(str(path)),
                tx._read_limit_cut_off(str(path)),
                tx._read_latest_cache_reading(str(path)))

    def row(record):
        return json.dumps(record, ensure_ascii=False).encode() + b"\n"

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "live"
        title = {"type": "ai-title", "aiTitle": "First"}
        usage = {"type": "assistant", "message": {"usage": {"input_tokens": 70}}}
        cached = _reply("cached", 105)
        cached["message"].update(id="turn", model="claude-opus-5-6", usage={
            "input_tokens": 100, "cache_creation_input_tokens": 900,
            "cache_creation": {"ephemeral_1h_input_tokens": 900}})
        path.write_bytes(row(title) + row(usage) * 100)
        read(path)
        split = row(dict(title, aiTitle="caf\u00e9"))
        chunks = [
            row(_user("wrap up", 100, usageLimitNote="wrap_up", isMeta=True)),
            row(_reply("checkpoint", 101)),
            row({"type": "system", "subtype": "compact_boundary"}),
            row(_user("summary text", 102, isCompactSummary=True))[:-1],
            b"\n" + split[:-4],
            split[-4:],
            row(_user("continue", 103)) + row(_reply("done", 104)),
            # the prompt cache reading resumes from the same checkpoint
            row(cached),
            row(_user("<local-command-stdout>Set model to `Sonnet 5.6`"
                      "</local-command-stdout>", 106)),
            row({"type": "system", "subtype": "compact_boundary"}),
        ]
        for n, data in enumerate(chunks):
            with path.open("ab") as fh:
                fh.write(data)
            with patch.object(json, "loads", wraps=json.loads) as parse:
                got = read(path)
            # Use a fresh path for each reference scan.
            reference = Path(tmp) / f"reference-{n}"
            reference.write_bytes(path.read_bytes())
            check(f"incremental: append {n} matches a full scan without "
                  "reparsing history", got == read(reference)
                  and parse.call_count <= 5, (got, parse.call_count))
        check("incremental: the cache reading carries the turn, the pick and "
              "the compaction across appends",
              got[3] and (got[3].at, got[3].ttl, got[3].pick, got[3].pick_at,
                          got[3].compacted)
              == (105.0, 3600, "Sonnet 5.6", 106.0, True), got[3])
        path.write_bytes(row(dict(title, aiTitle="New")) + b"\n" * 20000)
        check("incremental: a longer rewrite drops the old reading",
              read(path)[:2] == ("New", (0, 0)))
        path.write_bytes(row(usage))
        check("incremental: truncation resets all reader state",
              read(path)[:2] == ("", (70, 200000)))


def test_title_poll_survives_a_bad_transcript():
    """One conversation that can't be read costs its own card the update,
    never the others, and is logged once. A null token count is no error."""
    from unittest.mock import patch
    from app import transcripts

    with _resume_window("ai-hive-badtitle-") as (win, ws, tmp):
        cwd = str(tmp)
        make = _running_agents(ws, cwd, {})
        bad, good = make("Bad", "bad"), make("Good", "good")
        for sid in ("bad", "good"):
            _write_records(cwd, sid, [
                {"type": "ai-title", "aiTitle": sid},
                {"type": "assistant", "message": {"usage": {
                    "input_tokens": 70000, "output_tokens": None,
                    "cache_creation_input_tokens": None,
                    "cache_read_input_tokens": None}}}])
        audit = []
        real = transcripts.latest_token_usage

        def usage(folder, sid):
            if sid == "bad":
                raise TypeError("broken")
            return real(folder, sid)

        with patch.object(win.manager, "audit", audit.append), \
                patch.object(transcripts, "latest_token_usage", usage):
            win.manager.refresh_ai_titles()
            win.manager.refresh_ai_titles()
        check("title poll: a bad transcript doesn't stop the other cards, and "
              "a null token count reads as 0",
              good.summary() == "good" and good.token_badge() == "35% of 200K",
              (good.summary(), good.token_badge()))
        check("title poll: ...and is logged once",
              [m for m in audit if m.startswith("TITLE-READ-FAIL")]
              == ["TITLE-READ-FAIL agent='Bad': TypeError('broken')"], audit)
        win.manager.refresh_ai_titles()
        check("title poll: ...and the card updates once it reads again",
              bad.summary() == "bad" and bool(bad.token_badge()))


def test_periodic_transcript_workers():
    """Hold both polls away from Qt, repin a card and let another
    conversation carry on before applying their results."""
    import threading
    import time
    from unittest.mock import patch
    from app import transcripts

    with _resume_window("ai-hive-periodic-") as (win, ws, tmp):
        cwd = str(tmp)
        make = _running_agents(ws, cwd, {})
        moved = make("Moving", "moving")
        live = make("Live", "live")
        parked = make("Parked", "parked")
        now = time.time()
        rows = [{"type": "ai-title", "aiTitle": "Original"},
                {"type": "assistant", "message": {"usage": {"input_tokens": 70000}}},
                _real_429(SESSION_BANNER, now - 5, now + 3600)]
        for agent in (moved, live, parked):
            _write_records(cwd, agent.spec.session_id, rows)
        gui = threading.get_ident()
        owners = []
        gate = threading.Event()
        reading, scanned = threading.Event(), threading.Event()

        def held(fn, ready):
            def call(folder, sid):
                owners.append(threading.get_ident())
                result = fn(folder, sid)
                if sid == "live":
                    ready.set()
                    if threading.get_ident() != gui:
                        gate.wait(10)
                return result
            return call

        with patch.object(win.manager, "sync_live_sessions", return_value=[]), \
                patch.object(transcripts, "latest_ai_title",
                             held(transcripts.latest_ai_title, reading)), \
                patch.object(transcripts, "limit_cut_off",
                             held(transcripts.limit_cut_off, scanned)):
            try:
                win._sync_live_sessions()
                win._check_limit_resets()
                check("periodic: title and limit scans can both run while "
                      "the GUI is busy", reading.wait(5) and scanned.wait(5))
                moved.spec.session_id = "different"
                _write_records(cwd, "live", rows + [_reply("continued", now)])
            finally:
                gate.set()
            check("periodic: both jobs return to Qt",
                  _pump_until(lambda: win._limit_scan is win._title_scan is None,
                              5000))
        check("periodic: polls never read transcripts on the GUI thread",
              owners and gui not in owners, owners)
        check("periodic: repinning discards stale title, usage and limit",
              not moved.summary() and not moved.token_badge()
              and not moved.is_limit_blocked())
        check("periodic: a later reply invalidates a worker's cut-off",
              not live.is_limit_blocked())
        check("periodic: unchanged pins get the title and usage and a "
              "current cut-off is adopted", parked.summary() == "Original"
              and parked.token_badge() and parked.is_limit_blocked())


def test_transcript_sweep_adopts_missed_cut_off():
    """The window's transcript sweep latches a cut-off the screen missed,
    as a live one with its exact reset, filed in the ledger as found by the
    sweep. It never takes one from before this run (startup recovery's),
    never a busy agent, and never one the ledger already closed."""
    import time as _time
    from PySide6.QtWidgets import QApplication
    from app import limit_ledger
    from app.session_store import SessionStore
    from main import create_main_window

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-limit-sweep-"))
    cwd = str(tmp)
    now = _time.time()
    SESSION = SESSION_BANNER
    real_429 = _real_429
    ask = _user("build the parser", now - 605)

    def write(sid, records):
        _write_records(cwd, sid, records, as_cli=False)

    store = SessionStore(path=tmp / "s.json")
    win = create_main_window(store)
    win.show(); pump(50)
    ws = win.manager.workspaces[0]
    sent: dict = {}

    agent_for = _running_agents(ws, cwd, sent)

    write("sid-missed", [ask, real_429(SESSION, now - 5, now - 300)])
    missed = agent_for("Missed", "sid-missed")
    write("sid-before", [ask, real_429(SESSION, win._launched_at - 7200,
                                       now - 3600)])
    before = agent_for("Before", "sid-before")
    busy_sid = "sid-busy"
    write(busy_sid, [ask, real_429(SESSION, now - 5, now - 300)])
    busy = agent_for("Busy", busy_sid)
    busy._busy = True
    check("limit-sweep: the transcript sweep adopts exactly the missed "
          "cut-off", win._sweep_transcript_cut_offs() == 1)
    check("limit-sweep: ...latched as a LIVE cut-off with its exact "
          "reset", missed.is_limit_blocked()
          and not missed.limit_from_startup() and missed.limit_reset_exact()
          and missed.limit_resets_at() == int(now - 300))
    check("limit-sweep: ...never one from before this run (startup "
          "recovery's call)", not before.is_limit_blocked())
    check("limit-sweep: ...never a busy agent", not busy.is_limit_blocked())
    check("limit-sweep: ...and files it in the ledger as found by the "
          "sweep", any(r.get("source") == "sweep" and
                       r.get("session_id") == "sid-missed"
                       for r in limit_ledger.read_all(str(tmp))))
    key = win._ledger_key(missed)
    missed.clear_limit_block()
    limit_ledger.record_outcome(str(tmp), key, limit_ledger.FAILED, tries=4)
    check("limit-sweep: a cut-off the ledger already closed is never "
          "re-armed by the sweep",
          win._sweep_transcript_cut_offs() == 0
          and not missed.is_limit_blocked())

    win._closing = True
    win.close()
    pump(50)


def _codex_clock(at):
    import time as _time
    return _time.strftime("%I:%M %p", _time.localtime(at)).lstrip("0")


def _codex_rec(kind, at, **payload):
    """One turn record as Codex 0.180 writes it to a rollout."""
    from datetime import datetime, timezone
    stamp = datetime.fromtimestamp(at, timezone.utc).isoformat()
    return {"timestamp": stamp.replace("+00:00", "Z"), "type": "event_msg",
            "payload": {"type": kind, "turn_id": "t", **payload}}


def _codex_cut(at, message):
    return _codex_rec("task_complete", at, started_at=int(at) - 60,
                      completed_at=int(at), last_agent_message=None,
                      error={"message": message,
                             "codex_error_info": "usage_limit_exceeded"})


def _codex_limit_text(clock):
    return ("You\u2019ve hit your usage limit. Upgrade to Pro "
            "(https://chatgpt.com/explore/pro), visit https://chatgpt.com/"
            f"settings/usage to purchase more credits or try again at "
            f"{clock}.")


class _CodexHome:
    """CODEX_HOME pointed at `root`, with a writer for its rollouts."""

    def __init__(self, root):
        self.root = Path(root)
        self.writes = 0

    def __enter__(self):
        from app import transcripts
        self.old = os.environ.get("CODEX_HOME")
        os.environ["CODEX_HOME"] = str(self.root)
        transcripts._CODEX_PATHS.clear()
        transcripts._CODEX_MISSES.clear()
        return self

    def __exit__(self, *exc):
        if self.old is None:
            os.environ.pop("CODEX_HOME", None)
        else:
            os.environ["CODEX_HOME"] = self.old

    def write(self, sid, records, tail=""):
        day = self.root / "sessions" / "2026" / "12" / "27"
        day.mkdir(parents=True, exist_ok=True)
        path = day / f"rollout-2026-12-27T00-59-14-{sid}.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in records) + tail,
                        encoding="utf-8")
        # a rewrite can have the old size, and on a fast PC the old time too:
        # the reader's cache would keep the old answer. Codex only appends.
        self.writes += 1
        st = path.stat()
        os.utime(path, (st.st_atime, st.st_mtime + self.writes))


def test_codex_cut_off_read_from_rollout():
    """A Codex conversation says itself whether it ended on its usage limit
    (transcripts.codex_limit_cut_off)."""
    import time as _time
    from app import transcripts
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-codex-cut-"))
    read = transcripts.codex_limit_cut_off
    # noon, so the clock three hours on is still that day's
    lt = _time.localtime()
    at = _time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 12, 0, 5, 0, 0, -1))
    reset = at - 5 + 3 * 3600
    cut = _codex_cut(at, _codex_limit_text(_codex_clock(reset)))
    big = {"timestamp": "", "type": "event_msg",
           "payload": {"type": "item_completed", "out": "x" * 200_000}}
    with _CodexHome(tmp) as home:
        home.write("s-cut", [_codex_rec("task_started", at - 60), cut])
        got = read("s-cut")
        check("codex-cut: a turn its limit stopped is a cut-off, with its "
              "time, reset and words", got and got["cut_off"]
              and got["at"] == at and got["resets_at"] == reset
              and got["exact"] and got["window"] == "usage"
              and got["banner"].startswith("You\u2019ve hit your usage"), got)
        home.write("s-late", [cut, big, big])
        check("codex-cut: ...also behind long records written after it",
              (read("s-late") or {}).get("cut_off") is True)
        home.write("s-on", [cut, _codex_rec("task_started", at + 90)])
        got = read("s-on")
        check("codex-cut: a turn begun since then carried it on",
              got and not got["cut_off"] and got["carried_on_at"] == at + 90,
              got)
        home.write("s-done", [cut, _codex_rec(
            "task_complete", at + 500, started_at=int(at) + 90,
            last_agent_message="done")])
        got = read("s-done")
        check("codex-cut: ...dated by when that turn began, once it ended",
              got and not got["cut_off"]
              and got["carried_on_at"] == int(at) + 90, got)
        home.write("s-other", [_codex_rec(
            "task_complete", at, error={"message": "no such model",
                                        "codex_error_info":
                                        "model_not_found"})])
        check("codex-cut: another error is not a cut-off",
              (read("s-other") or {}).get("cut_off") is False)
        quote = {"timestamp": cut["timestamp"], "type": "response_item",
                 "payload": {"type": "message", "text": json.dumps(cut),
                             "task_complete": cut["payload"]}}
        home.write("s-quote", [_codex_rec("task_started", at), quote],
                   tail='{"type":"event_msg","payload":{"type":"task_complete"')
        check("codex-cut: a quoted or half-written record decides nothing",
              (read("s-quote") or {}).get("cut_off") is False)
        check("codex-cut: no conversation on disk is no verdict",
              read("s-none") is None and read("") is None)


def test_codex_cut_off_latched_from_disk():
    """Codex 0.180 draws its limit message with cursor jumps the screen
    scrape cannot read, so the watch latches it off the conversation file,
    continues the agent after the reset, and judges the result there too."""
    import time as _time
    from PySide6.QtWidgets import QApplication
    from app import limit_ledger, transcripts
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from app.terminal_agent import AgentStatus, TerminalAgent
    from app.widgets import main_window as mw
    from main import create_main_window

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-codex-latch-"))
    cwd = str(tmp)
    now = _time.time()
    # dated, so the test does not depend on the time of day it runs at
    def text(at):
        return _codex_limit_text(_time.strftime("%b %dth, %Y ",
                                                _time.localtime(at))
                                 + _codex_clock(at))
    ahead = int(now // 60 * 60) + 7200
    past = int(now // 60 * 60) - 600

    # what codex 0.180.0 drew for a real usage_limit_reached (90 columns)
    drawn = ("\x1b]7501;state=error:app=codex\x1b\\\x1b[?2026h\x1b[?25l"
             "\x1b[9;87H\x1b[0m\x1b[K\x1b[61;2H\x1b[0m\x1b[K\x1b[9;1H"
             "\x1b[38;5;1;49m\u25a0 You\u2019ve hit your usage limit. Upgrade "
             "to Pro (https://chatgpt.com/explore/pro), visit\x1b[10;1H"
             "https://chatgpt.com/settings/usage to purchase more credits or "
             "try again at 4:41 AM.\x1b[61;1H\x1b[39;49m \x1b[63;1H\x1b[1m"
             "\u203a\x1b[22m \x1b[2mAsk Codex to do anything\x1b[0m"
             "\x1b[63;3H\x1b[?25h\x1b[?2026l")

    win = create_main_window(SessionStore(path=tmp / "s.json"))
    win.show(); pump(50)
    ws = win.manager.workspaces[0]
    sent: dict = {}

    def agent_for(name, sid):
        spec = build_spec(AgentKind.OPENAI, name, cwd=cwd, pty=True)
        spec.session_id = sid
        a = TerminalAgent(spec)
        buf = sent.setdefault(name, [])
        a.worker = type("W", (), {
            "is_running": lambda s: True,
            "write": lambda s, d: buf.append(d) or True,
            "job_process_ids": lambda s: [],
            "start": lambda s: None, "dispose": lambda s: None})()
        a._prompt_ready = True
        a._session_started = now - 60
        a.status = AgentStatus.RUNNING
        ws.agents.append(a)
        return a

    with _CodexHome(tmp / "codex") as home:
        home.write("c-cut", [_codex_cut(now, text(ahead))])
        cut = agent_for("Cut", "c-cut")
        cut._last_submit_ts = now - 30
        cut._on_pty_output("pty", "\x1b[8;1H\x1b[2m  Worked for 3m" + drawn)
        cut._on_idle_timeout()
        home.write("c-busy", [_codex_cut(now, text(ahead))])
        busy = agent_for("Busy", "c-busy")
        busy._busy = True
        home.write("c-old", [_codex_cut(win._launched_at - 7200,
                                        text(ahead))])
        old = agent_for("Old", "c-old")
        read, real = [], transcripts.codex_limit_cut_off
        transcripts.codex_limit_cut_off = (
            lambda sid: (read.append(sid), real(sid))[1])
        try:
            win._check_limit_resets()
        finally:
            transcripts.codex_limit_cut_off = real
        check("codex-latch: a working agent's conversation is not read on "
              "the watch tick", "c-cut" in read and "c-busy" not in read,
              read)
        check("codex-latch: the watch latches a cut-off Codex 0.180 drew, "
              "with its reset", cut.is_limit_blocked()
              and cut.limit_resets_at() == ahead and cut.limit_reset_exact()
              and not cut.limit_from_startup(), cut.limit_resets_at())
        check("codex-latch: ...never a busy agent, nor one from before this "
              "run", not busy.is_limit_blocked()
              and not old.is_limit_blocked())
        check("codex-latch: ...files it, and types nothing before the reset",
              any(r.get("session_id") == "c-cut" and r["event"] == "cut_off"
                  for r in limit_ledger.read_all(str(tmp)))
              and not sent["Cut"], sent["Cut"])

        # the user types on before the reset, and is stopped again
        home.write("c-cut", [_codex_cut(now, text(ahead)),
                             _codex_rec("task_started", now + 1)])
        win._check_limit_resets()
        check("codex-latch: a turn begun after the cut-off drops the latch",
              not cut.is_limit_blocked())
        home.write("c-cut", [_codex_cut(now, text(ahead))])
        win._check_limit_resets()
        check("codex-latch: a cut-off already closed is not latched again",
              not cut.is_limit_blocked())
        home.write("c-cut", [_codex_cut(_time.time() + 5, text(ahead))])
        win._check_limit_resets()
        filed = [r for r in limit_ledger.read_all(str(tmp))
                 if r.get("session_id") == "c-cut"]
        check("codex-latch: a later one in the same window is, and is filed",
              cut.is_limit_blocked() and len(filed) == 2, len(filed))
        cut.clear_limit_block()     # as a restart of AI Hive leaves it
        _recover(win)
        check("codex-latch: ...and startup recovery arms it, though the "
              "window's first one was closed", cut.is_limit_blocked()
              and cut.limit_from_startup())
        old.clear_limit_block()

        # the reset has passed: continued, then judged by the conversation
        home.write("c-due", [_codex_cut(now, text(past))])
        due = agent_for("Due", "c-due")
        keep = mw.AUTO_CONTINUE_VERIFY_MS
        mw.AUTO_CONTINUE_VERIFY_MS = 200
        try:
            win._check_limit_resets()
            _pump_until(lambda: due.limit_attempts() == 1, 8000)
            typed = "".join(sent["Due"])
            home.write("c-due", [_codex_cut(now, text(past)),
                                 _codex_rec("task_started", now + 30)])
            _pump_until(lambda: not due.is_limit_blocked(), 8000)
        finally:
            mw.AUTO_CONTINUE_VERIFY_MS = keep
        check("codex-latch: past the reset the agent is told to continue",
              mw.AUTO_CONTINUE_TEXT in typed, typed)
        check("codex-latch: ...and counts as resumed once a turn begins",
              not due.is_limit_blocked()
              and any(r["event"] == limit_ledger.RESUMED
                      for r in limit_ledger.read_all(str(tmp))))

        still = agent_for("Still", "c-still")
        still.mark_limit_blocked(past, from_startup=False, cut_off_at=now)
        still.note_limit_attempt()
        home.write("c-still", [_codex_cut(now + 40, text(ahead))])
        check("codex-latch: a continue the limit refused stays blocked, "
              "until the reset it names now",
              still.recheck_limit(
                  transcripts.codex_limit_cut_off("c-still")) is True
              and still.is_limit_blocked() and still.limit_attempts() == 1
              and still.limit_resets_at() == ahead)
        # the user carries it on by hand before that reset
        home.write("c-still", [_codex_cut(now + 40, text(ahead)),
                               _codex_rec("task_started", now + 50)])
        win._limit_verifying.add(still.id)
        win._check_limit_resets()
        held = still.is_limit_blocked()
        win._limit_verifying.discard(still.id)
        win._check_limit_resets()
        check("codex-latch: ...and a turn begun by hand after that drops the "
              "latch, once the continue was judged",
              held and not still.is_limit_blocked()
              and not win._limit_verifying)

        # an AI Hive restart: found on disk and armed, as Claude's are
        check("codex-latch: a cut-off from before the launch is armed by "
              "startup recovery", _recover(win) >= 1
              and old.is_limit_blocked() and old.limit_from_startup()
              and old.limit_resets_at() == ahead)

    win._closing = True
    win.close()
    pump(50)


def test_limit_echo_after_self_continue():
    """A cut-off is identified by its reset clock as well as its words, so the
    conversation's "You've hit your session limit \xb7 resets 5:50am" left in
    view after Claude continues does not re-latch an agent that latched on
    the "continuing automatically at 5:50am" status row; a later clock, the
    same clock a day later or a (re)start does. On disk, work or the CLI's
    reset notice after a cut-off dates when it carried on, a background task
    re-hitting the spent limit does not replace the real cut-off, and the
    watchdog clears a latch the conversation has moved past. Two agents
    once kept their hourglass after Claude continued them on its own.
    """
    import time as _time
    from types import SimpleNamespace
    from PySide6.QtWidgets import QApplication
    from app import limit_banner as lb
    from app import limit_ledger, transcripts
    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import AgentStatus, TerminalAgent
    from app.widgets.main_window import MainWindow

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-limit-echo-"))
    cwd = str(tmp)
    now = int(_time.time())

    def clock(at):
        return _time.strftime("%I:%M%p", _time.localtime(at)).lstrip("0").lower()

    def hit(at):
        return f"You've hit your session limit \xb7 resets {clock(at)}"

    def status(at):
        return (f"Usage limit reached \xb7 continuing automatically at "
                f"{clock(at)} \xb7 esc to cancel")

    def mk(name):
        a = TerminalAgent(build_spec(AgentKind.CLAUDE, name, cwd=cwd))
        a._prompt_ready = True
        a.status = AgentStatus.RUNNING
        a.spec.session_id = "sid-" + name.lower()
        return a

    def show(agent, text):
        agent._screen_tail = text + "\n  ? for shortcuts\n"
        agent._scrape_limit()

    reset = now + 60
    PARKED = hit(reset) + "\n" + status(reset)
    WORKING = hit(reset) + "\nMoved the date row into the Today tab."

    # --- the clock identity -------------------------------------------------
    check("limit-echo: the status row and the conversation's line name the "
          "same clock", lb.banner_clock_key(hit(reset))
          == lb.banner_clock_key(status(reset)) != "")
    check("limit-echo: ...which same_banner alone cannot see",
          not lb.same_banner(hit(reset), status(reset)))
    check("limit-echo: '5am' and '5:00am' are one clock",
          lb.banner_clock_key("resets 5am") == lb.banner_clock_key(
              "resets 5:00am") == "5:00am")
    check("limit-echo: a jump-painted row keys like a spaced one",
          lb.banner_clock_key("You'vehityoursessionlimit\xb7resets5:50am")
          == lb.banner_clock_key("You've hit your session limit \xb7 "
                                 "resets 5:50am"))
    check("limit-echo: a dated clock keeps its date",
          lb.banner_clock_key("resets Sep 30, 9am") == "sep30,9:00am")
    check("limit-echo: a clockless banner has no key",
          lb.banner_clock_key("You've hit your session limit") == "")

    # --- the live screen ----------------------------------------------------
    a = mk("Echo")
    show(a, PARKED)
    check("limit-echo: the parked agent latches on the status row",
          a.is_limit_blocked() and lb.banner_key(
              a.limit_banner_text()).startswith("usagelimitreached"),
          a.limit_banner_text())
    a.clear_limit_block()                  # the PHANTOM dismissal at 5:50
    show(a, WORKING)                       # the CLI continued, row gone
    check("limit-echo: the conversation's own line, left as the last banner "
          "after the CLI continues, does NOT re-latch", not a.is_limit_blocked())
    show(a, hit(now + 3 * 3600))
    check("limit-echo: a banner with a different clock still latches",
          a.is_limit_blocked())

    b = mk("NextDay")
    show(b, PARKED)
    b.clear_limit_block()
    b._limit_last_reset -= 20 * 3600       # that reset was 20 h ago
    show(b, WORKING)
    check("limit-echo: the same clock a day later is a genuine new cut-off",
          b.is_limit_blocked())

    r = mk("Restart")
    show(r, PARKED)
    r.clear_limit_block()
    r._forget_limit_echo()                 # what start()/restart() do
    show(r, WORKING)
    check("limit-echo: a (re)start forgets the clock too", r.is_limit_blocked())

    d = mk("Disk")
    d.mark_limit_blocked(float(reset), banner=hit(reset) + " (Europe/Bucharest)")
    d.clear_limit_block()
    show(d, status(reset))
    check("limit-echo: a latch recovered from disk arms the clock guard too",
          not d.is_limit_blocked())

    # --- the conversation on disk -------------------------------------------
    iso, user, reply = _iso, _user, _reply

    def write(sid, records):
        _write_records(cwd, sid, records)

    def notice(at):
        return {"type": "system", "subtype": "informational", "timestamp":
                iso(at), "content": "Usage limit reset \xb7 continuing "
                                    "automatically"}

    ask, cut = user("fix the date row", now - 300), reply(hit(reset), now - 290)
    write("sid-tx-on", [ask, cut, notice(now + 50), reply("Moved it.", now + 70)])
    info = transcripts.limit_cut_off(cwd, "sid-tx-on")
    check("limit-echo: work after a cut-off dates when it carried on",
          not info["cut_off"] and info["carried_on_at"] == now + 70, info)
    write("sid-tx-stuck", [ask, cut])
    check("limit-echo: a conversation still on its cut-off never carried on",
          transcripts.limit_cut_off(cwd, "sid-tx-stuck")["carried_on_at"]
          == 0.0)
    write("sid-tx-self", [ask, cut, notice(now + 50)])
    info = transcripts.limit_cut_off(cwd, "sid-tx-self")
    check("limit-echo: the CLI's reset notice counts as carrying on",
          info["self_resumed"] and info["carried_on_at"] == now + 50, info)

    # --- a background task hitting the same spent limit later ---------------
    # The same morning: the real cut-off at 03:16 stopped work, a background
    # command's notification hit the limit again at 05:16, and the reader
    # let that plumbing turn replace the real cut-off. AI Hive then dismissed
    # all three agents as PHANTOM and would never have resumed them.
    def notif(at):
        return user("<task-notification> <task-id>b1</task-id> "
                    "</task-notification>", at)

    def quota(at, reset):
        return dict(reply(hit(reset), at), quotaLimits={
            "status": "rejected", "resetsAt": int(reset),
            "rateLimitType": "five_hour"})

    write("sid-tx-bg", [ask, cut, notif(now - 100), reply(hit(reset), now - 99)])
    info = transcripts.limit_cut_off(cwd, "sid-tx-bg")
    check("limit-echo: a background task hitting the limit again does not "
          "cancel the real cut-off before it", info["cut_off"]
          and not info["synthetic"] and info["at"] == now - 290, info)
    write("sid-tx-bg-later", [ask, quota(now - 290, now + 60), notif(now - 100),
                              quota(now - 99, now + 7200)])
    info = transcripts.limit_cut_off(cwd, "sid-tx-bg-later")
    check("limit-echo: ...and takes the later reset the refusal stated",
          info["cut_off"] and info["resets_at"] == now + 7200
          and info["at"] == now - 290, info)
    write("sid-tx-bg-only", [ask, reply("Done.", now - 290), notif(now - 100),
                             reply(hit(reset), now - 99)])
    info = transcripts.limit_cut_off(cwd, "sid-tx-bg-only")
    check("limit-echo: with nothing open, a background task's cut-off is "
          "still synthetic", not info["cut_off"] and info["synthetic"], info)
    write("sid-tx-bg-work", [ask, cut, reply("Picked it back up.", now - 200),
                             notif(now - 100), reply(hit(reset), now - 99)])
    info = transcripts.limit_cut_off(cwd, "sid-tx-bg-work")
    check("limit-echo: real work between the two means the first cut-off "
          "was over", not info["cut_off"] and info["synthetic"], info)

    # --- the minute watchdog clears a latch the conversation moved past -----
    agents, audits, outcomes = [], [], []
    stub = SimpleNamespace(
        manager=SimpleNamespace(all_agents=lambda: agents),
        _resume_pending=set(), _limit_audit=audits.append,
        _ledger_outcome=lambda ag, o, detail="":
            outcomes.append((ag.spec.name, o)))

    def latched(name, records):
        ag = mk(name)
        write(ag.spec.session_id, records)
        show(ag, PARKED)
        agents.append(ag)
        return ag

    on = latched("On", [ask, cut, reply("Moved it.", now + 60)])
    selfr = latched("Self", [ask, cut, notice(now + 60)])
    unflushed = latched("Unflushed", [ask, reply("working", now - 100)])
    stuck = latched("Stuck", [ask, cut])
    nudged = latched("Nudged", [ask, cut, reply("Moved it.", now + 60)])
    nudged.note_limit_attempt()
    pending = latched("Pending", [ask, cut, reply("Moved it.", now + 60)])
    stub._resume_pending.add(pending.id)
    cleared = MainWindow._clear_carried_on_latches(stub)
    check("limit-echo: a latch with work written after it is cleared",
          not on.is_limit_blocked()
          and ("On", limit_ledger.DISMISSED) in outcomes, outcomes)
    check("limit-echo: ...and one the CLI resumed itself is filed as resumed",
          not selfr.is_limit_blocked()
          and ("Self", limit_ledger.RESUMED) in outcomes, outcomes)
    check("limit-echo: work from BEFORE the latch (banner not flushed yet) "
          "keeps it", unflushed.is_limit_blocked())
    check("limit-echo: a conversation still ending on the cut-off keeps it",
          stuck.is_limit_blocked())
    check("limit-echo: a nudge already sent is left to its verify",
          nudged.is_limit_blocked() and pending.is_limit_blocked())
    check("limit-echo: exactly those two, each with an audit line",
          cleared == 2 and len(audits) == 2
          and any("CARRIED-ON" in x for x in audits), audits)
    shutil.rmtree(tmp, ignore_errors=True)


def test_limit_echo_after_torn_banner():
    """A latch on a torn banner with no readable clock takes the reset it was
    resumed from as its identity, so a later redraw of the "continuing
    automatically" row naming that reset does not re-latch. The watchdog
    drops an idle latch the conversation never recorded once it is old
    enough, never while it is fresh, busy, recently working, ending on a
    cut-off or under the limit menu. An agent once re-latched on a recap's
    redraw twelve minutes after a successful resume, with nothing on disk
    to clear it.
    """
    import time as _time
    from types import SimpleNamespace
    from PySide6.QtWidgets import QApplication
    from app import limit_ledger
    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import AgentStatus, TerminalAgent
    from app.widgets.main_window import LIMIT_UNCORROBORATED_S, MainWindow

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-limit-torn-"))
    cwd = str(tmp)
    now = int(_time.time())
    reset = now - now % 60 - 12 * 60        # a whole minute, 12+ min ago

    def clock(at):
        return _time.strftime("%I:%M%p", _time.localtime(at)).lstrip("0").lower()

    TORN = (f"Usagelimit reached \xb7 wrapping up \xb7 limit reses "
            f"{clock(reset)}\xb7clau.d/wrap-up \xb7 /upgrade to keep using "
            f"Claude Code")
    STATUS = (f"Usage limit reached \xb7 continuing automatically at "
              f"{clock(reset)} \xb7 esc to cancel")

    def mk(name):
        a = TerminalAgent(build_spec(AgentKind.CLAUDE, name, cwd=cwd))
        a._prompt_ready = True
        a.status = AgentStatus.RUNNING
        a.spec.session_id = "sid-" + name.lower()
        return a

    def show(agent, text):
        agent._screen_tail = text + "\n  ? for shortcuts\n"
        agent._scrape_limit()

    # --- the screen: the redraw after the resume must not re-latch ----------
    a = mk("Torn")
    show(a, TORN)
    check("limit-torn: the torn banner latches with no clock of its own",
          a.is_limit_blocked() and a.limit_resets_at() is None)
    a.set_limit_reset(reset - 0.4)          # the account reading, 21:49:59.6
    a.clear_limit_block()                   # RESUMED at 21:50
    show(a, STATUS)
    check("limit-torn: the redrawn 'continuing automatically' row naming "
          "the reset it was resumed from does NOT re-latch",
          not a.is_limit_blocked(), a.limit_banner_text())
    show(a, f"You've hit your session limit \xb7 resets {clock(now + 3 * 3600)}")
    check("limit-torn: a banner with a later clock still latches",
          a.is_limit_blocked())

    b = mk("TornNextDay")
    show(b, TORN)
    b.set_limit_reset(reset - 0.4)
    b.clear_limit_block()
    b._limit_last_reset -= 20 * 3600        # that reset was 20 h ago
    show(b, STATUS)
    check("limit-torn: the same clock a day later is a genuine new cut-off",
          b.is_limit_blocked())

    # --- the watchdog: a latch the conversation never recorded --------------
    iso, user, reply = _iso, _user, _reply

    def write(sid, records):
        _write_records(cwd, sid, records)

    hit = f"You've hit your session limit \xb7 resets {clock(reset)}"
    done = [user("hide the checkbox", reset - 3000),
            reply(hit, reset - 2900),
            user("The usage limit has reset. Continue.", reset + 11),
            reply("The checkbox is hidden now.", reset + 22),
            {"type": "system", "subtype": "away_summary",
             "timestamp": iso(reset + 740), "content": "Recap"}]
    agents, audits, outcomes = [], [], []
    stub = SimpleNamespace(
        manager=SimpleNamespace(all_agents=lambda: agents),
        _resume_pending=set(), _limit_audit=audits.append,
        _ledger_outcome=lambda ag, o, detail="":
            outcomes.append((ag.spec.name, o)))

    def latched(name, records, age):
        ag = mk(name)
        write(ag.spec.session_id, records)
        ag.mark_limit_blocked(reset + 86400.0, from_startup=False,
                              banner=STATUS)
        ag._limit_at = now - age
        agents.append(ag)
        return ag

    old = latched("Old", done, LIMIT_UNCORROBORATED_S + 60)
    fresh = latched("Fresh", done, 30)
    busy = latched("Busy", done, LIMIT_UNCORROBORATED_S + 60)
    busy._busy = True
    stuck = latched("Stuck", done[:2], LIMIT_UNCORROBORATED_S + 60)
    # a wrap-up turn that ran past the window has not written its cut-off
    # yet, and the old limit menu on screen is a parked agent
    late = latched("WorkedLate", done, LIMIT_UNCORROBORATED_S + 60)
    late._last_work_ts = now - 30
    menu = latched("Menu", done, LIMIT_UNCORROBORATED_S + 60)
    menu._screen_tail = ("  1. Stop and wait for limit to reset\n"
                         "  2. Upgrade your plan\n")
    cleared = MainWindow._clear_carried_on_latches(stub)
    check("limit-torn: an idle latch the conversation never recorded is "
          "dropped once it is old enough",
          not old.is_limit_blocked()
          and ("Old", limit_ledger.DISMISSED) in outcomes, outcomes)
    check("limit-torn: ...not while it is fresh (the record may not be "
          "written yet)", fresh.is_limit_blocked())
    check("limit-torn: ...not while the agent is busy",
          busy.is_limit_blocked())
    check("limit-torn: ...and never when the conversation does end on a "
          "cut-off", stuck.is_limit_blocked())
    check("limit-torn: ...not until the window has passed since its last "
          "work", late.is_limit_blocked())
    check("limit-torn: ...and never while the limit menu is on screen",
          menu.is_limit_blocked())
    check("limit-torn: exactly one, with its audit line",
          cleared == 1 and any("UNCORROBORATED" in x for x in audits), audits)
    shutil.rmtree(tmp, ignore_errors=True)


def test_limit_menu_quoted_in_prose():
    """The limit menu only counts as its own numbered option row, in every
    rendering Claude draws, so prose or a source listing quoting "Stop and
    wait for limit to reset" neither latches an agent nor keeps a standing
    latch from the sweep. The integrator once latched on its own summary
    that quoted the menu, and the sweep then kept the latch."""
    import time as _time
    from types import SimpleNamespace
    from PySide6.QtWidgets import QApplication
    from app import limit_banner
    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import AgentStatus, TerminalAgent
    from app.widgets.main_window import LIMIT_UNCORROBORATED_S, MainWindow

    QApplication.instance() or QApplication([])
    PROSE = ("- It never clears a latch while the old \"Stop and wait for "
             "limit to reset\" menu is on screen.\n")
    SOURCE = ('263:            "> 1. Stop and wait for limit to reset\n"\n')
    MENUS = ("> 1. Stop and wait for limit to reset\n",
             "  1. Stop and wait for limit to reset\n",
             "\u276f 1.Stopandwaitforlimittoreset\n",
             "\u2502 \u276f 1. Stop and wait for limit to reset \u2502\n",
             "❱ 1. Stop and wait for limit to reset\n",
             # a row repainted by a cursor move, glued to the row before it
             # once the escapes were stripped
             "Waiting❯ 1. Stop and wait for limit to reset\n")

    def mk(name):
        a = TerminalAgent(build_spec(AgentKind.CLAUDE, name,
                                     cwd=SCRATCH_CWD))
        a._prompt_ready = True
        a.status = AgentStatus.RUNNING
        return a

    for text, what in ((PROSE, "prose quoting the menu"),
                       (SOURCE, "a source listing of a menu fixture")):
        a = mk("Prose")
        a._screen_tail = "I shipped it.\n" + text + "\n  ? for shortcuts\n"
        a._scrape_limit()
        check(f"limit-menu: {what} does not latch", not a.is_limit_blocked())
        check("limit-menu: ...and does not read as the menu on screen",
              not a.limit_menu_visible())
        a.dispose()
    check("limit-menu: every real rendering still reads as the menu",
          all(limit_banner.LIMIT_MENU_RE.search(m) for m in MENUS),
          [m for m in MENUS if not limit_banner.LIMIT_MENU_RE.search(m)])
    real = mk("Parked")
    real._screen_tail = "What do you want to do?\n" + MENUS[0] + \
        "  2. Upgrade your plan\n"
    real._scrape_limit()
    check("limit-menu: the real menu still latches", real.is_limit_blocked())
    real.dispose()

    # a latch already standing on such a screen: the 10-minute sweep must not
    # take the quoted words for a menu that keeps it
    stuck = mk("Quoted")
    stuck.spec.session_id = "sid-limit-menu-quoted"
    from app import transcripts
    path = transcripts.transcript_path(SCRATCH_CWD, stuck.spec.session_id)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    import json as _json
    with open(path, "w", encoding="utf-8") as fh:
        at = _time.strftime("%Y-%m-%dT%H:%M:%S.000Z",
                            _time.gmtime(_time.time() - 3600))
        for rec in ({"type": "user", "timestamp": at,
                     "message": {"role": "user", "content": "ship it"}},
                    {"type": "assistant", "timestamp": at,
                     "message": {"content": [{"type": "text",
                                              "text": "Shipped."}]}}):
            fh.write(_json.dumps(_as_cli_wrote(rec)) + "\n")
    stuck.mark_limit_blocked(_time.time() + 4 * 86400, from_startup=False,
                             banner="")
    stuck._limit_at = _time.time() - LIMIT_UNCORROBORATED_S - 60
    stuck._screen_tail = PROSE
    audits = []
    stub = SimpleNamespace(
        manager=SimpleNamespace(all_agents=lambda: [stuck]),
        _resume_pending=set(), _limit_audit=audits.append,
        _ledger_outcome=lambda ag, o, detail="": None)
    MainWindow._clear_carried_on_latches(stub)
    check("limit-menu: the sweep clears a latch whose screen only quotes "
          "the menu", not stuck.is_limit_blocked(), audits)
    stuck.dispose()
    os.remove(path)


def test_account_check_before_resume():
    """Once a Claude agent's own reset time has passed, the account reading
    gets the last word before "Continue" is typed. Before this the clock alone
    decided, so a window that was still shut cost a retry and a message the
    agent could not answer. The check must not strand anyone either: no
    reading after the reset means a bounded wait, then the clock again."""
    import time as _time
    from types import SimpleNamespace
    from app import claude_usage as cu
    from app.widgets.main_window import (LIMIT_ACCOUNT_WAIT_S,
                                         LIMIT_RESET_GRACE_S, MainWindow)

    now = _time.time()
    at = now - LIMIT_RESET_GRACE_S - 30          # the clock says due
    audits, polls = [], []
    stub = SimpleNamespace(_polling=True, _limit_hold={},
                           _limit_audit=audits.append,
                           _usage_pollers={"claude": SimpleNamespace(
                               poll=lambda: polls.append(1))})
    stub._hold_limit_resume = (
        lambda *a: MainWindow._hold_limit_resume(stub, *a))
    stub._release_limit_hold = (
        lambda *a, **k: MainWindow._release_limit_hold(stub, *a, **k))

    def agent(name, window="session", provider="claude"):
        return SimpleNamespace(id=name, limit_window=lambda: window,
                               spec=SimpleNamespace(name=name,
                                                    provider=provider))

    def reading(fetched, **pct_reset):
        return cu.Usage(limits=tuple(
            cu.Limit(key=k, label=cu._LABELS[k], short=cu._SHORT[k],
                     percent=p, resets_at=r)
            for k, (p, r) in pct_reset.items()), fetched_at=fetched)

    def verdict(ag, usage, when=now, reset=at):
        return MainWindow._account_verdict(stub, ag, reset, usage, when)

    spent = reading(now, five_hour=(100.0, now + 3600))
    held = agent("Held")
    check("account-check: a reading after the reset with the session still "
          "spent holds the agent", verdict(held, spent) is False)
    verdict(held, spent)
    check("account-check: ...and audits that hold once, not every tick",
          sum("HOLD agent=Held" in x for x in audits) == 1, audits)
    clear = reading(now, five_hour=(3.0, now + 18000))
    check("account-check: a reading after the reset with headroom lets it go",
          verdict(held, clear) is True
          and any("ACCOUNT-CLEAR agent=Held" in x for x in audits), audits)

    opus_out = reading(now, five_hour=(3.0, now + 18000),
                       seven_day_opus=(100.0, now + 86400))
    check("account-check: a spent Opus week does not hold an agent cut off "
          "on its session", verdict(agent("Sess"), opus_out) is True)
    check("account-check: ...but does hold one cut off on the Opus week",
          verdict(agent("Opus", window="opus"), opus_out) is False)
    check("account-check: the account-wide week holds everyone",
          verdict(agent("Week"), reading(
              now, seven_day=(100.0, now + 86400))) is False)

    early = reading(at - 600, five_hour=(100.0, at))
    waiting = agent("Waiting")
    first = verdict(waiting, early)
    verdict(waiting, early)
    check("account-check: a reading from before the reset is no answer, so "
          "the agent waits for a fresh one",
          first is False and len(polls) == 1, polls)
    late = at + LIMIT_RESET_GRACE_S + LIMIT_ACCOUNT_WAIT_S + 1
    go = verdict(waiting, early, when=late)
    verdict(waiting, early, when=late)
    check("account-check: past the bounded wait the clock decides again, "
          "audited once", go is True
          and sum("CLOCK-ONLY agent=Waiting" in x for x in audits) == 1,
          audits)
    check("account-check: a spent limit whose own reset has passed is "
          "history, not a hold", verdict(agent("Passed"), reading(
              now, five_hour=(100.0, now - 60))) is False
          and any("HOLD agent=Passed (waiting" in x for x in audits), audits)

    failed = cu.Usage(fetched_at=now, error="http 429")
    check("account-check: a failed fetch after the reset is no answer, not "
          "headroom", verdict(agent("Failed"), failed) is False
          and any("HOLD agent=Failed (waiting" in x for x in audits), audits)

    stub._polling = False
    n = len(audits)
    check("account-check: without polling, no reading means the clock alone, "
          "silently", verdict(agent("NoPoll"), None) is True
          and len(audits) == n, audits[n:])
    check("account-check: a Gemini agent is never held on Claude's account",
          verdict(agent("Gem", provider="gemini"), spent) is True)


def test_claude_own_auto_continue_first():
    """Claude Code (2.1.296) continues a cut-off agent by itself 30 to 90 s
    after the reset and writes notices about it into the conversation. AI
    Hive used to type "Continue" 8 s after the reset, which Claude counts as a
    manual submit, so its own continuation never ran. Now AI Hive reads those
    notices: it waits while Claude's timer is armed, leaves alone a cut-off a
    person cancelled with Esc, and steps in when Claude gives up."""
    import time as _time
    from types import SimpleNamespace
    from PySide6.QtWidgets import QApplication
    from app import limit_banner as lb
    from app import limit_ledger, transcripts
    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import AgentStatus, TerminalAgent
    from app.widgets.main_window import (APP_ESC_WINDOW_S,
                                         CLAUDE_OWN_CONTINUE_S, MainWindow)

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-own-continue-"))
    cwd = str(tmp)
    now = int(_time.time())

    ARMED = ("Usage limit reached \xb7 continuing automatically at 9:50pm "
             "\xb7 esc to cancel")
    AGAIN = ("Usage limit reached again \xb7 continuing automatically at "
             "9:50pm \xb7 esc to cancel")
    WAITING = "Continuing automatically at 9:50pm \xb7 esc to cancel"
    CANCEL = "Automatic continue cancelled \xb7 /rate-limit-options to re-arm"
    EXITED = ("Automatic continue cancelled \xb7 Claude Code exited during the "
              "wait, so the task will not resume on its own when the usage "
              "limit resets (send a prompt after the reset to continue)")
    CAPPED = ("Automatic continue stopped after repeated usage-limit hits \xb7 "
              "this task will not resume on its own (/rate-limit-options to "
              "try again)")
    DROPPED = ("Automatic continue did not run \xb7 the continuation was "
               "blocked before it reached the model, so this task did not "
               "resume on its own \xb7 send a prompt to continue")
    OFF = ("Automatic continue was turned off \xb7 this task will not resume "
           "on its own")
    STALE = "Usage limit has reset \xb7 press enter to continue"

    # --- the notices --------------------------------------------------------
    st = lb.auto_continue_state
    check("own-continue: Claude's armed notice, its re-arm and its countdown "
          "all read as armed", st(ARMED) == st(AGAIN) == st(WAITING) == "armed")
    check("own-continue: ...painted without spaces too",
          st(ARMED.replace(" ", "")) == "armed")
    check("own-continue: the 'shortly' and 'when it resets' wordings are "
          "armed too", all(st(x) == "armed" for x in (
              "Usage limit reached \xb7 continuing shortly \xb7 esc to cancel",
              "Continuing shortly \xb7 esc to cancel",
              "Usage limit reached \xb7 continuing when it resets",
              "Continuing automatically when it resets \xb7 esc to cancel")))
    check("own-continue: Claude's early fire is no timer state",
          st("Usage limit available again \xb7 continuing now") == "")
    check("own-continue: Esc's cancel notice is a person saying no",
          st(CANCEL) == "cancelled")
    check("own-continue: every way Claude gives up reads as off",
          st(EXITED) == st(CAPPED) == st(DROPPED) == st(OFF) == "off",
          [st(x) for x in (EXITED, CAPPED, DROPPED, OFF)])
    check("own-continue: the wait-for-Enter notice reads as stale",
          st(STALE) == "stale")
    reset_line = "Usage limit reset \xb7 continuing automatically"
    check("own-continue: the reset notice is not a timer state, it ends the "
          "cut-off", st(reset_line) == "" and lb.is_reset_notice(reset_line))
    check("own-continue: so is the early fire after an API check",
          lb.is_reset_notice("Usage limit available again \xb7 continuing now"))
    check("own-continue: prose about the feature is nothing",
          st("I think the automatic continue cancelled my run") == ""
          and st("") == "")

    # --- the conversation on disk -------------------------------------------
    iso, user, reply = _iso, _user, _reply

    def write(sid, records):
        _write_records(cwd, sid, records)

    def system(text, at):
        return {"type": "system", "subtype": "informational",
                "level": "notice", "timestamp": iso(at), "content": text}

    def quota(at, reset):
        return dict(reply("You've hit your session limit \xb7 resets 9:50pm",
                          at), quotaLimits={"status": "rejected",
                                            "resetsAt": int(reset),
                                            "rateLimitType": "five_hour"})

    ask = user("port the parser", now - 4000)
    write("sid-armed", [ask, system(ARMED, now - 3900)])
    info = transcripts.limit_cut_off(cwd, "sid-armed")
    check("own-continue: the armed notice alone opens a cut-off Claude will "
          "continue", info["cut_off"] and info["auto"] == "armed"
          and info["auto_at"] == now - 3900, info)
    write("sid-again", [ask, quota(now - 3900, now + 600),
                        system(AGAIN, now - 3899)])
    info = transcripts.limit_cut_off(cwd, "sid-again")
    check("own-continue: a re-arm marks the open cut-off and keeps its exact "
          "reset", info["cut_off"] and info["auto"] == "armed"
          and info["resets_at"] == now + 600 and info["at"] == now - 3900, info)
    write("sid-cancel", [ask, system(ARMED, now - 3900),
                         system(CANCEL, now - 3000)])
    info = transcripts.limit_cut_off(cwd, "sid-cancel")
    check("own-continue: a cancel after the arm is the last word",
          info["cut_off"] and info["auto"] == "cancelled", info)
    write("sid-exit", [ask, system(ARMED, now - 3900),
                       system(EXITED, now - 3000)])
    info = transcripts.limit_cut_off(cwd, "sid-exit")
    check("own-continue: Claude exiting during the wait leaves the cut-off "
          "open and AI Hive's", info["cut_off"] and info["auto"] == "off"
          and "exited" in info["auto_note"], info)
    write("sid-fresh", [ask, system(ARMED, now - 3900),
                        system(CANCEL, now - 3000), quota(now - 100, now + 600)])
    info = transcripts.limit_cut_off(cwd, "sid-fresh")
    check("own-continue: a new cut-off starts with no timer state",
          info["cut_off"] and info["auto"] == "", info)
    write("sid-closed", [ask, reply("Done.", now - 3900),
                         system(CANCEL, now - 3000)])
    info = transcripts.limit_cut_off(cwd, "sid-closed")
    check("own-continue: a notice with no cut-off open is nothing",
          not info["cut_off"] and info["auto"] == "", info)

    # --- the verdict --------------------------------------------------------
    audits, outcomes = [], []
    stub = SimpleNamespace(_claude_auto_said={}, _app_esc_at={},
                           _limit_audit=audits.append,
                           _ledger_outcome=lambda ag, o, detail="":
                               outcomes.append((ag.spec.name, o)),
                           _ledger_dir=lambda: str(tmp))
    stub._ledger_key = lambda ag: MainWindow._ledger_key(stub, ag)
    made = []

    def agent(name, records, started=now - 7200, kind=AgentKind.CLAUDE):
        a = TerminalAgent(build_spec(kind, name, cwd=cwd))
        a.status = AgentStatus.RUNNING
        a.spec.session_id = "sid-v-" + name.lower()
        a._session_started = started
        write(a.spec.session_id, records)
        a.mark_limit_blocked(None, banner="Usage limit reached")
        made.append(a)
        return a

    def leave(a, when=now):
        return MainWindow._leave_to_claude(stub, a, when)

    reset = transcripts.limit_cut_off(cwd, "sid-armed")["resets_at"]
    armed = [ask, system(ARMED, now - 3900)]
    waits = agent("Waits", armed)
    first = leave(waits, reset - 600)
    leave(waits, reset - 540)
    check("own-continue: an armed agent is left to Claude before its reset",
          first is True and leave(waits, reset + 60) is True)
    check("own-continue: ...audited once", sum(
        "DEFER agent=Waits" in x for x in audits) == 1, audits)
    check("own-continue: ...until Claude's window has passed",
          leave(waits, reset + CLAUDE_OWN_CONTINUE_S + 1) is False
          and any("CLAUDE-LATE agent=Waits" in x for x in audits), audits)
    check("own-continue: a timer armed by an earlier claude process died with "
          "it", leave(agent("Restarted", armed, started=now - 60),
                      reset - 600) is False)

    person = agent("Person", [ask, system(ARMED, now - 3900),
                              system(CANCEL, now - 3000)])
    check("own-continue: a person's Esc dismisses the cut-off",
          leave(person) is True and not person.is_limit_blocked()
          and ("Person", limit_ledger.DISMISSED) in outcomes
          and any("USER-CANCELLED agent=Person" in x for x in audits),
          (outcomes, audits))
    ours = agent("Ours", [ask, system(ARMED, now - 3900),
                          system(CANCEL, now - 3000)])
    stub._app_esc_at[ours.id] = now - 3000 - APP_ESC_WINDOW_S + 2
    check("own-continue: a cancel AI Hive's own Esc caused is not the user's",
          leave(ours) is False and ours.is_limit_blocked()
          and ("Ours", limit_ledger.DISMISSED) not in outcomes)
    seen = transcripts.limit_cut_off(cwd, person.spec.session_id)
    check("own-continue: a person's cancel also closes the key the transcript "
          "sweep looks up, so it is not re-latched every minute",
          tuple(limit_ledger.key_of(cwd, person.spec.session_id,
                                    seen["resets_at"], seen["at"]))
          in limit_ledger.closed_keys(
              limit_ledger.read_all(str(tmp))))
    earlier = agent("Earlier", [ask, system(ARMED, now - 3900),
                                system(CANCEL, now - 3000)],
                    started=now - 60)
    check("own-continue: a cancel from an earlier claude process (a stop's "
          "Ctrl+C, an Esc before a restart) is not taken as the user's",
          leave(earlier) is False and earlier.is_limit_blocked()
          and ("Earlier", limit_ledger.DISMISSED) not in outcomes
          and any("CLAUDE-STOPPED agent=Earlier" in x for x in audits),
          (outcomes, audits))
    rearmed = agent("Rearmed", [ask, quota(now - 3900, reset - 3600),
                                system(AGAIN, now - 3899)])
    check("own-continue: a re-arm's later clock moves Claude's turn with it",
          leave(rearmed, reset - 3600 + CLAUDE_OWN_CONTINUE_S + 1) is True
          and leave(rearmed, reset + CLAUDE_OWN_CONTINUE_S + 1) is False)

    gaveup = agent("GaveUp", [ask, system(ARMED, now - 3900),
                              system(CAPPED, now - 3000)])
    leave(gaveup)
    check("own-continue: when Claude gives up, AI Hive resumes it and says why "
          "once", leave(gaveup) is False and sum(
              "CLAUDE-STOPPED agent=GaveUp" in x and "repeated" in x
              for x in audits) == 1, audits)
    stale = agent("Stale", [ask, system(ARMED, now - 3900),
                            system(STALE, now - 60)], started=now - 600)
    check("own-continue: Claude waiting for Enter is AI Hive's to resume",
          leave(stale) is False
          and any("CLAUDE-STALE agent=Stale" in x for x in audits), audits)
    n = len(audits)
    plain = agent("Plain", [ask, quota(now - 3900, now + 600)])
    check("own-continue: a cut-off Claude said nothing about is AI Hive's, "
          "silently", leave(plain) is False and len(audits) == n)
    gem = agent("Gem", armed, kind=AgentKind.GEMINI)
    check("own-continue: a Gemini agent is never left to Claude",
          leave(gem) is False)
    for a in made:
        a.dispose()
    shutil.rmtree(tmp, ignore_errors=True)


def test_review_limit_note_from_the_runner():
    """`aihive-review` leaves a note when a usage limit is all that stopped
    the review, removes any earlier note as it starts, and leaves none for
    a failure waiting would not fix (app/reviewers.py, the usage-limit
    note). The reviewers themselves are stubbed: the suite starts no CLI."""
    import json as _json
    from app import reviewers

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-review-limit-"))
    path = str(tmp / "reviewers" / "u1.json")
    note = reviewers.limit_state_path(path)
    both = [{"provider": "openai", "model": "gpt-6.2-sol", "effort": "high"},
            {"provider": "claude", "model": "claude-opus-5-5",
             "effort": "high"}]
    reviewers.write_file(path, both)
    outputs = {}

    def fake_run(r, base, program, out, procs):
        out["code"], out["text"] = outputs[r["provider"]]

    codex_limit = (1, "ERROR: You've hit your usage limit. Upgrade to Pro "
                      "or try again at 3:42 PM.")
    claude_limit = (1, "You've hit your session limit \xb7 resets 5pm "
                       "(Europe/Budapest)")
    try:
        outputs.update(openai=codex_limit, claude=(0, "NO FINDINGS"))
        code = run_stubbed_review(path, fake_run)
        data = _json.loads(Path(note).read_text(encoding="utf-8"))
        check("review limit: a reviewer out of usage leaves a note with the "
              "base and only the limited reviewer",
              code == 1 and data["base"] == "origin/main"
              and [r["provider"] for r in data["reviewers"]] == ["openai"]
              and "try again at 3:42 PM" in data["reviewers"][0]["text"],
              data)
        outputs.update(openai=(0, "NO FINDINGS"), claude=(0, "NO FINDINGS"))
        check("review limit: a clean run removes the note",
              run_stubbed_review(path, fake_run) == 0
              and not os.path.exists(note))
        outputs.update(openai=codex_limit, claude=(1, "Not logged in"))
        check("review limit: no note when another reviewer failed for a "
              "reason waiting won't fix",
              run_stubbed_review(path, fake_run) == 1
              and not os.path.exists(note))
        outputs.update(openai=(1, "+    check(\"You've hit your usage "
                                  "limit\")\n crash"),
                       claude=claude_limit)
        check("review limit: limit words quoted from the diff are not a "
              "limit", run_stubbed_review(path, fake_run) == 1
              and not os.path.exists(note))
        outputs.update(openai=codex_limit, claude=claude_limit)
        run_stubbed_review(path, fake_run)
        data = _json.loads(Path(note).read_text(encoding="utf-8"))
        check("review limit: both reviewers limited -> both in the note, "
              "with when they started", len(data["reviewers"]) == 2
              and data["started"] <= data["at"] and data["chain"] == 1, data)
        run_stubbed_review(path, fake_run)
        data = _json.loads(Path(note).read_text(encoding="utf-8"))
        check("review limit: a run that meets the limit again while a note "
              "is there continues its chain", data["chain"] == 2, data)
        check("review limit: a diff context line is not an error line",
              not reviewers.hit_limit(" Usage limit reached · wrapping up"))
        outputs.update(openai=(1, "crash"), claude=(0, "NO FINDINGS"))
        run_stubbed_review(path, fake_run)
        check("review limit: a run that is not a limit clears an older note",
              not os.path.exists(note))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    from app import review_limits as _rl
    mixed = ("+    \"Try again at 3:42 PM.\"\n"
             "ERROR: You’ve hit your usage limit. Try again later.\n")
    check("review limit: a clock in the printed diff is not kept as the "
          "reset", "3:42" not in reviewers.limit_excerpt(mixed)
          and _rl.codex_reset_at(reviewers.limit_excerpt(mixed), 1.7e9)
          is None)
    check("review limit: the detector does not take a plain failure for a "
          "limit", not reviewers.hit_limit("Error: not logged in")
          and reviewers.hit_limit("Claude AI usage limit reached|1764800000")
          and reviewers.hit_limit("You’re out of usage credits"))


def test_review_limit_reset_times():
    """When each reviewer says its limit lifts (app/review_limits.py)."""
    import datetime
    import time as _time
    from app import review_limits as rl

    at = _time.mktime((2026, 12, 3, 14, 0, 0, 0, 0, -1))

    def hm(epoch):
        return epoch and datetime.datetime.fromtimestamp(epoch).strftime(
            "%m-%d %H:%M")

    check("review limit: Codex 'try again at' a bare clock is that day",
          hm(rl.codex_reset_at("You've hit your usage limit. Try again at "
                               "3:42 PM.", at)) == "12-03 15:42")
    check("review limit: a review that ran past the clock does not roll it "
          "to tomorrow", hm(rl.codex_reset_at("Try again at 1:05 PM.",
                                              at - 3600, at)) == "12-03 13:05")
    night = _time.mktime((2026, 12, 3, 1, 0, 0, 0, 0, -1))
    check("review limit: a bare clock late the same day stays that day",
          hm(rl.codex_reset_at("Try again at 11:30 PM.", night))
          == "12-03 23:30")
    real = ("ERROR: You’ve hit your usage limit. Upgrade to Pro "
            "(https://chatgpt.com/explore/pro), visit https://chatgpt.com/"
            "settings/usage to purchase more credits or try again at "
            "5:47 AM.")      # codex 0.172.0, read off a real review
    from app import reviewers as _rv
    check("review limit: the real Codex message is a limit, read as the "
          "next 5:47 AM", _rv.hit_limit(real)
          and hm(rl.codex_reset_at(real, at)) == "12-04 05:47"
          and hm(rl.codex_reset_at(real, at - 9 * 3600)) == "12-03 05:47")
    check("review limit: Codex dated clock",
          hm(rl.codex_reset_at("Try again at Dec 5th, 2026 3:42 PM.", at))
          == "12-05 15:42")
    check("review limit: Codex duration",
          rl.codex_reset_at("try again in 2 days 3 hours 5 minutes.", at)
          == at + 2 * 86400 + 3 * 3600 + 300)
    check("review limit: Codex 'later' has no time",
          rl.codex_reset_at("Try again later.", at) is None)
    check("review limit: Claude epoch form",
          rl.claude_reset_at("Claude AI usage limit reached|1764800000", at)
          == 1764800000.0)
    check("review limit: Claude banner clock that passed during the review "
          "stays today",
          hm(rl.claude_reset_at("You've hit your session limit \xb7 resets "
                                "1pm", at - 3600)) == "12-03 13:00")
    note = rl.Note(base="origin/main", at=at, limited=(
        {"provider": "openai", "label": "Codex", "text": "Try again later."},))
    check("review limit: no stated time and no reading waits UNKNOWN_WAIT_S",
          rl.due_at(note) == (at + rl.UNKNOWN_WAIT_S, "unknown"))
    check("review limit: a spent reading sets the time when none is stated",
          rl.due_at(note, {"openai": at + 600}) == (at + 600, "reading"))
    two = rl.Note(base="origin/main", at=at, limited=(
        {"provider": "openai", "label": "Codex",
         "text": "try again in 10 minutes"},
        {"provider": "claude", "label": "Claude",
         "text": "Claude AI usage limit reached|%d" % int(at + 3600)}))
    check("review limit: the review waits for the LAST reviewer back",
          rl.due_at(two)[0] == at + 3600)
    check("review limit: a reading can push a stated time out, never in",
          rl.due_at(two, {"claude": at + 60})[0] == at + 3600
          and rl.due_at(two, {"openai": at + 7200})[0] == at + 7200)
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-review-note-"))
    bad = tmp / "x.limit.json"
    bad.write_text('{"base": "origin/main; rm -rf", "at": 5, "reviewers": '
                   '[{"provider": "openai", "text": ""}]}', encoding="utf-8")
    check("review limit: a note whose base is not a plain ref is ignored",
          rl.read_note(str(bad)) is None)
    for junk in ('{"base": "origin/main", "at": %d, "reviewers": 12}' % at,
                 '{"base": "origin/main", "at": 1e300, "reviewers": '
                 '[{"provider": "openai", "text": ""}]}'):
        bad.write_text(junk, encoding="utf-8")
        check("review limit: a malformed note is ignored, not raised",
              rl.read_note(str(bad)) is None, junk)
    shutil.rmtree(tmp, ignore_errors=True)


def test_review_restarts_after_reviewer_limit_resets():
    """The window's minute tick types the review command back into the
    agent whose review a reviewer's usage limit stopped, once the limit is
    back, with Resume on limit reset on, and only into an idle agent
    (MainWindow._check_review_limits)."""
    import json as _json
    import time as _time
    from PySide6.QtWidgets import QApplication
    from app import claude_usage as cu
    from app import review_limits as rl
    from app import reviewers, terminal_agent
    from unittest.mock import patch
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from app.terminal_agent import TerminalAgent
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-review-restart-"))
    store = SessionStore(path=tmp / "session.json")
    win = create_main_window(store)
    win._save_timer.stop()
    ws = win.manager.create_workspace("Review", SCRATCH_CWD)
    writes = []

    spec = build_spec(AgentKind.CMD, "Lane R", cwd=SCRATCH_CWD, pty=True)
    spec.lane = {"root": SCRATCH_CWD, "branch": "hive/x", "base": "main"}
    rpath = str(tmp / "reviewers" / "lr.json")
    spec.env[reviewers.REVIEWERS_ENV] = rpath
    a = TerminalAgent(spec)
    a.worker = type("W", (), {
        "is_running": lambda s: True,
        "write": lambda s, d: (writes.append(d), True)[1],
        "start": lambda s: None, "dispose": lambda s: None})()
    a._prompt_ready = True
    ws.agents.append(a)
    note_file = Path(reviewers.limit_state_path(rpath))
    note_file.parent.mkdir(parents=True, exist_ok=True)
    now = _time.time()

    def note(at, text, provider="openai", chain=1):
        note_file.write_text(_json.dumps({
            "version": 1, "base": "origin/main", "at": at, "chain": chain,
            "reviewers": [{"provider": provider, "model": "m",
                           "effort": "high", "label": "R",
                           "text": text}]}), encoding="utf-8")

    def typed():
        return "".join(writes)

    def tick(at):
        # This test advances the retry clock by minutes at a time. Queue
        # the stub CMD agent's Enter on the next event loop turn and wait
        # only for a submit that actually started. test_task_submit_waits_for_echo
        # covers the real delay.
        with patch.object(terminal_agent, "TASK_SUBMIT_MS", 0):
            win._check_review_limits(at)
        if not _pump_until(lambda: not a.submit_in_flight(), 900):
            raise AssertionError("review retry still waiting for Enter")

    want = "aihive-review --base origin/main"
    saved_usage = win._usage
    try:
        note(now - 600, "Try again in 5 minutes.")
        win._on_auto_continue(False)
        tick(now)
        check("review restart: nothing typed while Resume on limit reset is "
              "off", typed() == "")
        win._on_auto_continue(True)
        note(now - 60, "Try again in 30 minutes.")
        tick(now)
        check("review restart: a limit that has not reset yet waits",
              typed() == "")
        note(now - 600, "Try again in 5 minutes.")
        a._busy = True
        tick(now)
        check("review restart: a busy agent is not typed into",
              typed() == "")
        a._busy = False
        a._waiting = True
        tick(now)
        check("review restart: a non-Claude agent on an approval menu is not "
              "typed into (the Enter would answer it)", typed() == "")
        a._waiting = False
        win._usage = cu.Usage(limits=(cu.Limit(
            key="five_hour", label=cu._LABELS["five_hour"],
            short=cu._SHORT["five_hour"], percent=100.0,
            resets_at=now + 3600),), fetched_at=now, plan="pro")
        note(now - 7200, "You've hit your session limit", provider="claude")
        tick(now)
        check("review restart: a Claude reviewer whose account reading is "
              "still spent waits", typed() == "")
        win._usage = saved_usage
        note(now - 600, "Try again in 5 minutes.")
        tick(now)
        check("review restart: the review command is typed once the limit "
              "is back", want in typed() and "usage limit has reset"
              in typed() and writes[-1:] == ["\r"], typed())
        writes.clear()
        tick(now + 60)
        check("review restart: not typed again a minute later",
              typed() == "")
        for i in range(1, rl.MAX_TRIES + 2):
            tick(now + i * (rl.RETRY_S + 1))
        check("review restart: a note the agent never clears gets at most "
              "MAX_TRIES nudges",
              typed().count(want) == writes.count("\r") == rl.MAX_TRIES - 1,
              typed())
        writes.clear()
        last = now + rl.MAX_TRIES * (rl.RETRY_S + 1)
        note(now, "Try again in 5 minutes.", chain=2)   # the retry hit it again
        tick(last + rl.RETRY_S + 1)
        check("review restart: a retry that meets the limit again does not "
              "start a fresh count", typed() == "")
        note_file.unlink()
        tick(last + 3 * rl.RETRY_S)
        note(last + 3 * rl.RETRY_S, "Try again in 5 minutes.")
        tick(last + 3 * rl.RETRY_S + 700)
        check("review restart: once a note has been gone a while, a new "
              "stop gets its tries again", want in typed())
        for i in range(2, rl.MAX_TRIES + 1):
            tick(last + 3 * rl.RETRY_S + 700 + i * (rl.RETRY_S + 1))
        writes.clear()
        fresh = last + 3 * rl.RETRY_S + 700 + (rl.MAX_TRIES + 1) * (
            rl.RETRY_S + 1)
        note(fresh - 600, "Try again in 5 minutes.")   # a fresh review, chain 1
        tick(fresh)
        check("review restart: a fresh review stopped soon after the last "
              "try still gets its own tries", want in typed())
        note_file.unlink()
        tick(fresh + 3 * rl.RETRY_S)
        check("review restart: a removed note forgets the agent",
              a.id not in win._review_retry)
    finally:
        win._usage = saved_usage
        ws.agents.remove(a)
        a.dispose()
        win.close()
        app.processEvents()
        shutil.rmtree(tmp, ignore_errors=True)
