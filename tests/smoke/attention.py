"""Telling the user an agent needs them: waiting and busy state, prompt
hook events, chimes, the taskbar badge and the event log."""

import os
import shutil
import tempfile
from pathlib import Path

from . import harness
from .harness import SCRATCH_CWD, check, pump


def test_agent_waiting():
    """A Claude agent waits for the user from three sources. The screen
    scrape flags a settled permission prompt or option menu (not idle at the
    prompt, not a plain numbered list, not under bypassPermissions). The
    hook's tool prompt (AskUserQuestion, ExitPlanMode) stays flagged through
    its own output, and its free-text turn question clears on fresh output.
    The sources OR together, and exit clears all of them. A numbered list in
    the agent's own prose once rang the chime on ordinary output."""
    from PySide6.QtWidgets import QApplication
    from app.terminal_agent import TerminalAgent, AgentStatus
    from app.process_worker import AgentKind, build_spec

    QApplication.instance() or QApplication([])
    a = TerminalAgent(build_spec(AgentKind.CLAUDE, "Ask", cwd=SCRATCH_CWD))
    a.status = AgentStatus.RUNNING
    events = []
    a.waiting_changed.connect(events.append)

    prompt = ("\x1b[1mDo you want to make this edit to app.py?\x1b[0m\r\n"
              " \x1b[2m1.\x1b[0m Yes\r\n"
              " 2. Yes, and don't ask again this session\r\n"
              " 3. No, and tell Claude what to do differently\r\n"
              "\x1b[7m> 1. Yes\x1b[0m\r\n? for shortcuts")
    a._on_pty_output("pty", prompt)
    check("waiting: not flagged while output is still fresh (busy)",
          not a.is_waiting())
    a._on_idle_timeout()                 # simulate the 2 s settle
    check("waiting: settled permission prompt -> waiting + signal",
          a.is_waiting() and events and events[-1] is True,
          (a.is_waiting(), events))

    a._on_pty_output("pty", "Bash(ls) running...\r\n")   # movement resumes
    check("waiting: fresh output clears the waiting state", not a.is_waiting())

    a._screen_tail = "esc to interrupt\n? for shortcuts"  # idle at prompt
    a._on_idle_timeout()
    check("waiting: idle-at-prompt (no question) is NOT waiting",
          not a.is_waiting())

    a._screen_tail = ("which approach?\r\n 1. rewrite it\r\n 2. patch it\r\n"
                      " 3. leave as-is\r\n> 1. rewrite it")
    a._on_idle_timeout()
    check("waiting: an option menu (2+ numbered options) flags waiting",
          a.is_waiting())

    # the agent's own prose: a numbered list and a question, no caret
    a._on_pty_output("pty", "working...\r\n")   # clear, then settle on prose
    a._screen_tail = ("Do you want the summary? here's what I did:\r\n"
                      " 1. committed the change\r\n 2. pushed to main\r\n"
                      " 3. merged and closed the PRs\r\nall done.")
    a._on_idle_timeout()
    check("waiting: a plain numbered list (no selection caret) is NOT waiting",
          not a.is_waiting())

    a._set_status(AgentStatus.EXITED_OK)
    check("waiting: exit clears the waiting state", not a.is_waiting())

    b = TerminalAgent(build_spec(AgentKind.CLAUDE, "Bypass", cwd=SCRATCH_CWD))
    b.spec.permission_mode = "bypassPermissions"
    b.status = AgentStatus.RUNNING
    b._screen_tail = "Do you want to proceed?\r\n 1. Yes\r\n 2. No"
    b._on_idle_timeout()
    check("waiting: bypassPermissions suppresses the prompt '?'",
          not b.is_waiting())

    # the hook sources
    h = TerminalAgent(build_spec(AgentKind.CLAUDE, "Hook", cwd=SCRATCH_CWD))
    h.status = AgentStatus.RUNNING
    events = []
    h.waiting_changed.connect(events.append)
    h.set_tool_waiting(True)
    check("waiting hook: a tool prompt flags waiting + emits True",
          h.is_waiting() and events and events[-1] is True)
    h._on_pty_output("pty", "rendering the question box...\r\n")
    check("waiting hook: a tool prompt survives its own output",
          h.is_waiting())
    h.set_tool_waiting(False)
    check("waiting hook: PostToolUse clear drops waiting", not h.is_waiting())

    # Regression: clicking away from a card put out a menu's "?" for good.
    # Claude answers a focus-out with bytes that draw nothing, and output in
    # the echo window arms no settle that would find the menu again.
    f = TerminalAgent(build_spec(AgentKind.CLAUDE, "Focus", cwd=SCRATCH_CWD))
    f.status = AgentStatus.RUNNING
    f._on_pty_output("pty", "Proceed?\r\n\u276f 1. Yes\r\n  2. No\r\n")
    f._on_idle_timeout()
    f.write("\x1b[O")
    f._on_pty_output("pty", "\x1b(B\x0f\x1b[?2004h")
    check("waiting: a focus change keeps a menu's '?'", f.is_waiting())
    f.write("\x1b[O")
    f._on_pty_output("pty", "Running it\r\n")
    check("waiting: a reply right after a focus change still clears it",
          not f.is_waiting())
    f._on_pty_output("pty", "Proceed?\r\n\u276f 1. Yes\r\n  2. No\r\n")
    f._on_idle_timeout()
    f.write("\r")
    f._on_pty_output("pty", "Running it\r\n")
    check("waiting: a key the user sends still clears it",
          not f.is_waiting())

    h.set_turn_waiting(True)
    check("waiting hook: a free-text turn question flags waiting",
          h.is_waiting())
    # the chime waits for the "?" to stand, so this used to silence it for
    # a user who switched windows just after the question appeared
    h.write("\x1b[O")
    h._on_pty_output("pty", "\x1b(B\x0f\x1b[?2004h")
    check("waiting hook: a focus change keeps a free-text turn question",
          h.is_waiting())
    h._on_pty_output("pty", "sure, doing it now...\r\n")
    check("waiting hook: fresh output clears a turn question",
          not h.is_waiting())

    h.set_tool_waiting(True)
    h._screen_tail = "which?\r\n 1. a\r\n 2. b\r\n> 1. a"
    h._on_idle_timeout()
    h.set_tool_waiting(False)
    check("waiting hook: clearing the tool source leaves scrape-waiting intact",
          h.is_waiting())
    h.set_tool_waiting(True)
    h._set_status(AgentStatus.EXITED_OK)
    check("waiting hook: exit resets every waiting source", not h.is_waiting())


# Chunks as codex-cli 0.162.0 wrote them around a command approval, captured
# from a real pty. Codex draws with absolute cursor moves and no newlines, and
# names the open prompt only in its window title.
_CODEX_WORKING = "\x1b]0;⠸ Create hello2.txt file | codexcwd\x07"
_CODEX_ASKING = ("\x1b]0;[ ! ] Action Required | Create hello2.txt file"
                 " | codexcwd\x07")
_CODEX_MENU = (
    "\x1b[?2026h\x1b[?25l\x1b[27;3H\x1b[1m\x1b[39;49mWould you like to run"
    " the following command?\x1b[29;3H\x1b[22mEnvironment:\x1b[29;16H\x1b[1m"
    "local\x1b[36;1H\x1b[7m\x1b[1m› 1. Yes, proceed (y)\x1b[37;1H\x1b[27m"
    "\x1b[22m \x1b[37;3H2. Yes, and don't ask again\x1b[38;3H3.\x1b[38;6HNo,"
    "\x1b[38;10Hand\x1b[38;14Htell\x1b[38;19HCodex\x1b[38;25Hwhat\x1b[38;30Hto"
    "\x1b[38;33Hdo\x1b[38;36Hdifferently\x1b[40;3H\x1b[2mPress \x1b[22m\x1b[1m"
    "enter\x1b[22m\x1b[2m\x1b[2m to confirm or \x1b[22m\x1b[1mesc\x1b[22m"
    "\x1b[2m\x1b[2m to cancel\x1b[39m\x1b[49m\x1b[0m\x1b[?2026l")
_CODEX_BLINK = ("\x1b]0;[ . ] Action Required | Create hello2.txt file"
                " | codexcwd\x07")
_CODEX_RESUMED = "\x1b]0;⠴ Create hello2.txt file | codexcwd\x07"
_CODEX_REDRAW = ("\x1b[?2026h\x1b[20;1H\x1b[38;5;2;49m✔ \x1b[39;49mYou "
                 "\x1b[1mapproved\x1b[22m codex to run\x1b[34;3H\x1b[2mWorking"
                 "\x1b[?2026l")


def test_codex_title_waiting():
    """A Codex approval raises the "?". Codex marks it in its terminal title
    ("[ ! ] Action Required", blinking to "[ . ]" once a second), not in a
    screen the scrape can read. Regression: the blink is output every second,
    so it held the working pulse lit and the settle never came, and the
    scrape returned False for every provider but Claude anyway."""
    from PySide6.QtWidgets import QApplication
    from app.terminal_agent import TerminalAgent, AgentStatus
    from app.process_worker import AgentKind, build_spec

    QApplication.instance() or QApplication([])
    a = TerminalAgent(build_spec(AgentKind.OPENAI, "Codex", cwd=SCRATCH_CWD))
    a.status = AgentStatus.RUNNING
    events = []
    a.waiting_changed.connect(events.append)

    a._on_pty_output("pty", _CODEX_WORKING)
    check("codex waiting: a working title is not waiting", not a.is_waiting())
    a._on_pty_output("pty", "\x1b]0;⠸ Action Required | proj\x07")
    check("codex waiting: the words in a thread name are not the marker",
          not a.is_waiting())
    a._on_pty_output("pty", _CODEX_ASKING)
    check("codex waiting: 'Action Required' title -> waiting + signal",
          a.is_waiting() and events == [True], events)
    a._on_pty_output("pty", _CODEX_MENU)
    check("codex waiting: the menu drawing under it keeps it waiting",
          a.is_waiting() and a.is_busy())
    a._idle_timer.stop()                 # the 2 s settle after the menu
    a._on_idle_timeout()
    check("codex waiting: survives the settle", a.is_waiting()
          and not a.is_busy())

    a._on_pty_output("pty", _CODEX_BLINK)
    check("codex waiting: the title blink is not work",
          a.is_waiting() and not a.is_busy()
          and not a._idle_timer.isActive())
    a._on_pty_output("pty", "\x1b[?2026h\x1b[39m\x1b[49m\x1b[0m\x1b[?2026l")
    check("codex waiting: an empty frame while asking is not work either",
          not a.is_busy() and not a._idle_timer.isActive())

    a._on_pty_output("pty", _CODEX_RESUMED)
    a._on_pty_output("pty", _CODEX_REDRAW)
    check("codex waiting: answering clears it and work resumes",
          not a.is_waiting() and events == [True, False] and a.is_busy(),
          (events, a.is_busy()))

    a._on_pty_output("pty", _CODEX_ASKING)
    a._set_status(AgentStatus.EXITED_OK)
    check("codex waiting: exit clears it", not a.is_waiting())

    # a read can cut the title escape in two
    c = TerminalAgent(build_spec(AgentKind.OPENAI, "Split", cwd=SCRATCH_CWD))
    c.status = AgentStatus.RUNNING
    c._on_pty_output("pty", _CODEX_ASKING[:25])
    check("codex waiting: half a title decides nothing", not c.is_waiting())
    c._on_pty_output("pty", _CODEX_ASKING[25:])
    check("codex waiting: a title split across reads still counts",
          c.is_waiting())

    # the half of a split blink that arrives second is not visible text
    e = TerminalAgent(build_spec(AgentKind.OPENAI, "Tail", cwd=SCRATCH_CWD))
    e.status = AgentStatus.RUNNING
    e._on_pty_output("pty", _CODEX_ASKING)
    e._idle_timer.stop()
    e._on_idle_timeout()
    e._on_pty_output("pty", _CODEX_BLINK[:20])
    e._on_pty_output("pty", _CODEX_BLINK[20:])
    check("codex waiting: a blink split across reads is not work",
          e.is_waiting() and not e.is_busy()
          and "Required" not in e._screen_tail, e._screen_tail[-80:])
    e._on_pty_output("pty", _CODEX_BLINK.replace("\x07", "\x1b\\"))
    check("codex waiting: a blink ended by ST instead of BEL is not work",
          e.is_waiting() and not e.is_busy())
    e._on_pty_output("pty", "x\x1b")
    e._on_pty_output("pty", _CODEX_RESUMED[1:])
    check("codex waiting: a title cut right after its ESC still clears it",
          not e.is_waiting())

    # an open approval is not the end of the turn
    f = TerminalAgent(build_spec(AgentKind.OPENAI, "Turn", cwd=SCRATCH_CWD))
    f.status = AgentStatus.RUNNING
    replies = []
    f.reply_finished.connect(lambda: replies.append(1))
    f._note_submit()
    f._on_pty_output("pty", _CODEX_ASKING + _CODEX_MENU)
    f._idle_timer.stop()
    f._on_idle_timeout()
    f._on_reply_quiet()
    check("codex waiting: the quiet under an open approval keeps the turn "
          "open", f.turn_pending() and replies == [], replies)
    f._on_pty_output("pty", _CODEX_RESUMED + _CODEX_REDRAW)
    f._idle_timer.stop()
    f._on_idle_timeout()
    f._on_reply_quiet()
    check("codex waiting: ...and once answered, the quiet ends it",
          not f.turn_pending(), f.turn_pending())

    # the marker is Codex's: other providers set their own titles
    d = TerminalAgent(build_spec(AgentKind.CLAUDE, "Claude", cwd=SCRATCH_CWD))
    d.status = AgentStatus.RUNNING
    d._on_pty_output("pty", _CODEX_ASKING)
    check("codex waiting: a Claude agent ignores the title", not d.is_waiting())


def test_notification_chime():
    """The notification chime: the synthesiser writes a valid WAV, and the
    manager announces the RISING edge of an agent's waiting state via
    agentWaiting (so the UI can ring) without ever marking the session dirty.
    Playback itself is a non-blocking, degrade-to-silent no-op — not exercised
    here so the headless suite stays quiet."""
    import wave as _wave
    from PySide6.QtWidgets import QApplication
    from app import chime
    from app.terminal_agent import AgentStatus
    from app.workspace_manager import WorkspaceManager
    from app.process_worker import AgentKind, build_spec

    QApplication.instance() or QApplication([])

    # --- synthesiser: a real, playable 16-bit mono WAV lands in temp ---
    path = chime._ensure_chime()
    check("chime: WAV synthesised to a temp file", path and os.path.exists(path))
    with _wave.open(path, "rb") as w:
        params_ok = (w.getnchannels() == 1 and w.getsampwidth() == 2
                     and w.getframerate() == chime._SAMPLE_RATE
                     and w.getnframes() > 0)
    check("chime: WAV is 16-bit mono at the expected rate with frames",
          params_ok)

    # --- manager announces the waiting rising edge, transient (no dirty) ---
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-chime-"))
    mgr = WorkspaceManager()
    ws = mgr.create_workspace("Chime", str(tmp))
    agent = mgr.add_terminal(ws.id, build_spec(AgentKind.CLAUDE, "Ask",
                                               cwd=str(tmp)), autostart=False)
    agent.status = AgentStatus.RUNNING
    rings = []
    dirtied = []
    mgr.agentWaiting.connect(lambda wid, aid: rings.append((wid, aid)))
    mgr.dirty.connect(lambda: dirtied.append(True))

    agent._screen_tail = ("which approach?\r\n 1. rewrite it\r\n 2. patch it\r\n"
                          " 3. leave as-is\r\n> 1. rewrite it")
    agent._on_idle_timeout()   # settle -> waiting rising edge
    check("chime: agentWaiting emitted with (ws_id, agent_id) on rising edge",
          rings == [(ws.id, agent.id)], rings)
    check("chime: waiting rising edge never marks the session dirty",
          not dirtied, dirtied)

    # fresh output clears waiting; re-settling on the SAME prompt fires again
    agent._on_pty_output("pty", "Bash(ls) running...\r\n")
    check("chime: fresh output clears waiting", not agent.is_waiting())
    agent._on_idle_timeout()
    check("chime: re-entering waiting rings again (edge, not level)",
          len(rings) == 2, rings)


def test_suite_is_muted():
    """No test reaches the speakers: the harness takes every sound the app
    plays. A lane's test run once rang the user's real question chime."""
    from app import chime

    if not chime.available():
        harness.skip("mute: no sound on this platform", "no winsound")
        return
    before = len(harness.MUTED_SOUNDS)
    chime.play(chime.QUESTION)
    chime.play(chime.REPLY)
    chime.winsound.MessageBeep(chime.winsound.MB_ICONASTERISK)
    rc, _reply = chime._mci("play aihive_no_such_alias from 0")
    muted = harness.MUTED_SOUNDS[before:]
    check("mute: both chimes, the fallback beep and an MP3 stay in the harness",
          muted == [chime._chime_path(chime.QUESTION),
                    chime._chime_path(chime.REPLY), "beep",
                    "play aihive_no_such_alias from 0"] and rc == 0, muted)


def test_question_chime_needs_a_real_question():
    """The question chime rings once for a question that is still open on a
    running agent, and stays silent for a "?" that clears by itself, a
    stopped or closed agent, and a muted switch."""
    from PySide6.QtWidgets import QApplication
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from app.widgets import main_window as mw
    from main import create_main_window

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-real-question-"))
    real_settle, mw.QUESTION_SETTLE_MS = mw.QUESTION_SETTLE_MS, 60
    try:
        win = create_main_window(SessionStore(path=tmp / "session.json"))
        win._save_timer.stop()
        rung, audit = [], []
        win._play_chime = rung.append
        win._store_audit = audit.append
        ws = win.manager.create_workspace("Chime", str(tmp))

        def add(name):
            agent = win.manager.add_terminal(
                ws.id, build_spec(AgentKind.CLAUDE, name, cwd=str(tmp)),
                autostart=False)
            agent.worker.is_running = lambda: True
            return agent

        def rings():
            """What rang once every held chime has had its time."""
            pump(200)
            out = list(rung)
            rung.clear()
            return out

        a = add("Asker")
        a.set_turn_waiting(True)
        check("real question: nothing rings before it has settled", not rung)
        check("real question: an open question rings once",
              rings() == ["question"])
        check("real question: ...and the log names the agent",
              [m for m in audit if m.startswith("CHIME question")]
              == [f"CHIME question agent=Asker ws={ws.id}"], audit)
        check("real question: ...and never again while it stays open",
              rings() == [])
        a.set_turn_waiting(False)

        a.set_turn_waiting(True)
        a.set_turn_waiting(False)
        check("real question: a mark that clears by itself is silent",
              rings() == [])
        a.set_turn_waiting(True)
        a.set_turn_waiting(False)
        a.set_turn_waiting(True)
        check("real question: a mark that comes back rings once",
              rings() == ["question"])
        a.set_turn_waiting(False)

        a.worker.is_running = lambda: False
        a.set_turn_waiting(True)
        check("real question: an agent that is not running is silent",
              rings() == [])
        a.set_turn_waiting(False)
        a.worker.is_running = lambda: True

        win._sound_enabled = False
        a.set_turn_waiting(True)
        check("real question: the switch still mutes it", rings() == [])
        win._sound_enabled = True

        gone = add("Closed")
        gone.set_turn_waiting(True)
        gone.worker.is_running = lambda: False
        win.manager.remove_terminal(ws.id, gone.id)
        check("real question: an agent closed meanwhile is silent",
              rings() == [] and not win._question_timers,
              win._question_timers)
        a.worker.is_running = lambda: False
        win.close()
        pump(20)
    finally:
        mw.QUESTION_SETTLE_MS = real_settle
        shutil.rmtree(tmp, ignore_errors=True)


def test_chime_toggles():
    """The two chime switches in Options: the question chime starts on, the
    reply chime off. A click flips the switch and its bell icon and emits
    soundToggled / replySoundToggled; the restore setters update both
    without emitting, so restoring a session never re-saves it."""
    from PySide6.QtWidgets import QApplication
    from app.widgets import options_panel as op
    from app.widgets.main_window import TopBar

    QApplication.instance() or QApplication([])
    bar = TopBar()
    check("chime toggle: defaults to ON (bell icon)",
          bar.sound_btn.isChecked()
          and bar.sound_label.icon() == op.ICON_BELL, bar.sound_label.icon())
    emitted = []
    bar.soundToggled.connect(emitted.append)
    bar.sound_btn.click()
    check("chime toggle: click mutes + emits False + shows the muted bell",
          emitted == [False] and not bar.sound_btn.isChecked()
          and bar.sound_label.icon() == op.ICON_BELL_OFF, emitted)
    bar.sound_btn.click()
    check("chime toggle: click again re-enables + emits True",
          emitted == [False, True] and bar.sound_btn.isChecked()
          and bar.sound_label.icon() == op.ICON_BELL, emitted)
    bar.set_sound_enabled(False)
    check("chime toggle: set_sound_enabled updates the switch, no emit",
          emitted == [False, True] and not bar.sound_btn.isChecked()
          and bar.sound_label.icon() == op.ICON_BELL_OFF)

    check("reply chime toggle: defaults to OFF (muted bell)",
          not bar.reply_sound_btn.isChecked()
          and bar.reply_sound_label.icon() == op.ICON_BELL_OFF,
          bar.reply_sound_label.icon())
    replied = []
    bar.replySoundToggled.connect(replied.append)
    bar.reply_sound_btn.click()
    check("reply chime toggle: click arms it + emits True, question one "
          "untouched", replied == [True] and bar.reply_sound_btn.isChecked()
          and emitted == [False, True], (replied, emitted))
    bar.set_reply_sound_enabled(False)
    check("reply chime toggle: set_reply_sound_enabled updates, no emit",
          replied == [True] and not bar.reply_sound_btn.isChecked())
    bar.deleteLater()


def test_custom_chime_sounds():
    """A user's own WAV/MP3 per chime: chime.validate gates the file, play()
    hands a custom file to the right player and falls back to the built-in
    sound when it is missing or will not play, and MainWindow copies the file
    into app data and round-trips it through the session.

    No real audio: winsound and MCI are swapped for recorders, so the suite
    stays silent and this runs the same off Windows."""
    import types
    import wave as _wave
    from PySide6.QtWidgets import QApplication, QMessageBox
    from app import chime
    from app.session_store import SessionStore
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-customchime-"))

    def write_wav(name, seconds):
        path = tmp / name
        with _wave.open(str(path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(8000)
            w.writeframes(b"\0\0" * int(8000 * seconds))
        return str(path)

    short = write_wav("ding.wav", 0.5)
    long_ = write_wav("long.wav", 6.0)
    fake_wav = tmp / "notes.wav"
    fake_wav.write_text("not a riff header at all", encoding="utf-8")
    ogg = tmp / "ding.ogg"
    ogg.write_bytes(b"OggS" + b"\0" * 100)
    huge = tmp / "huge.wav"
    huge.write_bytes(b"\0" * (3 * 1024 * 1024))

    # --- validate ---------------------------------------------------------
    check("custom chime: a 0.5 s PCM WAV is accepted",
          chime.validate(short) is None, chime.validate(short))
    check("custom chime: a 6 s WAV is rejected as too long",
          "at most" in (chime.validate(long_) or ""), chime.validate(long_))
    check("custom chime: a text file named .wav is rejected",
          chime.validate(str(fake_wav)) is not None)
    check("custom chime: an .ogg is rejected by extension",
          "WAV and MP3" in (chime.validate(str(ogg)) or ""))
    check("custom chime: a 3 MB file is rejected by size",
          "MB" in (chime.validate(str(huge)) or ""),
          chime.validate(str(huge)))
    check("custom chime: a missing file is rejected",
          chime.validate(str(tmp / "gone.wav")) is not None)

    # --- play: recorders instead of real audio ----------------------------
    played, mci_cmds = [], []
    fake_ws = types.SimpleNamespace(
        SND_FILENAME=1, SND_ASYNC=2, SND_NODEFAULT=4, MB_ICONASTERISK=0,
        PlaySound=lambda p, flags: played.append(p),
        MessageBeep=lambda *_a: played.append("beep"))
    mci_ok = [True]

    def fake_mci(cmd):
        mci_cmds.append(cmd)
        return (0 if mci_ok[0] else 263), ""

    real_ws, real_mci = chime.winsound, chime._mci
    chime.winsound, chime._mci = fake_ws, fake_mci
    chime._mci_open_path = None
    try:
        builtin_q = chime._ensure_chime(chime.QUESTION)
        chime.play(chime.QUESTION, short)
        check("custom chime: a custom WAV goes to PlaySound as-is",
              played == [short], played)
        played.clear()
        chime.play(chime.QUESTION, str(tmp / "gone.wav"))
        check("custom chime: a missing custom file falls back to built-in",
              played == [builtin_q], played)

        mp3 = tmp / "ding.mp3"
        mp3.write_bytes(b"ID3" + b"\0" * 100)
        played.clear()
        chime.play(chime.REPLY, str(mp3))
        chime._flush()
        check("custom chime: an MP3 opens and plays on the MCI device",
              any(c.startswith("open ") and str(mp3) in c for c in mci_cmds)
              and any(c.startswith("play ") for c in mci_cmds)
              and played == [None], (mci_cmds, played))
        mci_cmds.clear()
        chime.play(chime.REPLY, str(mp3))
        chime._flush()
        check("custom chime: a repeat MP3 replays without reopening",
              not any(c.startswith("open ") for c in mci_cmds), mci_cmds)

        chime.stop()
        mci_ok[0] = False
        played.clear()
        chime.play(chime.REPLY, str(mp3))
        chime._flush()
        check("custom chime: an MP3 MCI cannot open falls back to built-in",
              played[-1:] == [chime._ensure_chime(chime.REPLY)], played)
        mci_ok[0] = True

        # --- MainWindow: copy, persist, restore, reset -------------------
        store = SessionStore(path=tmp / "session.json")
        win = create_main_window(store)
        warned = []
        real_warning = QMessageBox.warning
        QMessageBox.warning = staticmethod(
            lambda *a, **k: warned.append(a[2] if len(a) > 2 else ""))
        try:
            check("custom chime: an invalid pick is refused with a message",
                  win.set_custom_chime(chime.QUESTION, long_) is not None
                  and warned and chime.QUESTION not in win._custom_sounds,
                  warned)
        finally:
            QMessageBox.warning = real_warning
        played.clear()
        check("custom chime: a valid pick is accepted",
              win.set_custom_chime(chime.QUESTION, short) is None)
        copied = win._custom_sounds.get(chime.QUESTION, "")
        check("custom chime: the file is COPIED into the sounds dir",
              copied and os.path.isfile(copied)
              and os.path.dirname(copied) == win.sounds_dir()
              and copied != short, copied)
        check("custom chime: accepting it plays a preview of the copy",
              played == [copied], played)
        check("custom chime: the Options tooltip names the original file",
              "ding.wav" in win.top_bar.chime_sound_btns[
                  chime.QUESTION].toolTip()
              and "ding.wav" in win.top_bar.sound_btn.toolTip())
        os.remove(short)
        played.clear()
        win._play_chime(chime.QUESTION)
        check("custom chime: deleting the ORIGINAL changes nothing",
              played == [copied], played)

        # replacing drops the old copy
        again_src = write_wav("dong.wav", 0.3)
        win.set_custom_chime(chime.QUESTION, again_src)
        second = win._custom_sounds[chime.QUESTION]
        check("custom chime: a replacement deletes the old copy",
              second != copied and not os.path.exists(copied)
              and os.path.isfile(second), (copied, second))

        # a replacement in the same millisecond once copied over the
        # current copy and then deleted it
        import app.widgets.main_window as mw
        real_time = mw.time
        frozen = real_time.time()
        mw.time = types.SimpleNamespace(time=lambda: frozen)
        try:
            first_src = write_wav("tick.wav", 0.3)
            win.set_custom_chime(chime.QUESTION, first_src)
            first_ms = win._custom_sounds[chime.QUESTION]
            second_src = write_wav("dong.wav", 0.3)
            win.set_custom_chime(chime.QUESTION, second_src)
            second = win._custom_sounds[chime.QUESTION]
        finally:
            mw.time = real_time
        check("custom chime: a replacement in the same millisecond keeps "
              "the new copy", second != first_ms
              and not os.path.exists(first_ms) and os.path.isfile(second),
              (first_ms, second))

        win._save_session()
        win._save_timer.stop()
        win.close()
        app.processEvents()
        win2 = create_main_window(SessionStore(path=tmp / "session.json"))
        check("custom chime: the custom sound survives a reopen",
              win2._custom_sounds.get(chime.QUESTION) == second
              and win2.top_bar.custom_sound_name(chime.QUESTION)
              == "dong.wav", win2._custom_sounds)
        check("custom chime: the other chime stays built-in",
              chime.REPLY not in win2._custom_sounds
              and not win2.top_bar.custom_sound_name(chime.REPLY))

        # the menu: reset is only offered when there is something to reset
        menu = win2.top_bar.build_chime_sound_menu(chime.REPLY)
        acts = {a.text(): a for a in menu.actions()}
        check("custom chime: built-in chime's menu greys out the reset",
              not acts["Use built-in sound"].isEnabled())
        asked = []
        win2.top_bar.chimeSoundChooseRequested.disconnect()
        win2.top_bar.chimeSoundChooseRequested.connect(asked.append)
        acts["Choose sound file..."].trigger()
        check("custom chime: Choose emits the chime's kind",
              asked == [chime.REPLY], asked)
        menu = win2.top_bar.build_chime_sound_menu(chime.QUESTION)
        acts = {a.text(): a for a in menu.actions()}
        acts["Use built-in sound"].trigger()
        check("custom chime: Use built-in sound drops the file and the entry",
              chime.QUESTION not in win2._custom_sounds
              and not os.path.exists(second)
              and not win2.top_bar.custom_sound_name(chime.QUESTION))

        # a session pointing at a vanished copy restores as built-in
        win2._custom_sounds[chime.REPLY] = str(tmp / "sounds" / "nope.wav")
        win2._save_session()
        win2._save_timer.stop()
        win2.close()
        app.processEvents()
        win3 = create_main_window(SessionStore(path=tmp / "session.json"))
        check("custom chime: a missing copy restores as the built-in sound",
              chime.REPLY not in win3._custom_sounds, win3._custom_sounds)
        win3._save_timer.stop()
        win3.close()
        app.processEvents()
    finally:
        chime._flush()
        chime.winsound, chime._mci = real_ws, real_mci
        chime._mci_open_path = None


def test_reply_chime():
    """The reply-finished chime's cue (TerminalAgent.reply_finished ->
    WorkspaceManager.agentReplied). Claude's comes from the Stop hook's
    turn_clear edge; the hookless providers wait REPLY_QUIET_MS past a settle.
    Either way: only for a turn somebody submitted, once per turn, never when
    the agent is asking something back, never for a plain shell."""
    import wave as _wave
    from PySide6.QtWidgets import QApplication
    from app import chime
    from app import session_hook as sh
    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import AgentStatus
    from app.workspace_manager import WorkspaceManager

    QApplication.instance() or QApplication([])

    # --- both sounds synthesise, and they are different sounds ---
    q, r = chime._ensure_chime(chime.QUESTION), chime._ensure_chime(chime.REPLY)
    check("reply chime: question + reply WAVs are separate files",
          q and r and q != r and os.path.exists(q) and os.path.exists(r),
          (q, r))
    with _wave.open(r, "rb") as w:
        check("reply chime: reply WAV is 16-bit mono with frames",
              w.getnchannels() == 1 and w.getsampwidth() == 2
              and w.getnframes() > 0)

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-reply-"))
    events = str(tmp / "events.jsonl")
    sh.reset_events(events)
    mgr = WorkspaceManager()
    mgr.prompt_events_path = events
    ws = mgr.create_workspace("Reply", str(tmp))
    replies = []
    mgr.agentReplied.connect(lambda wid, aid: replies.append(aid))

    # --- Claude: the Stop hook's turn_clear is the edge ---
    cl = mgr.add_terminal(ws.id, build_spec(AgentKind.CLAUDE, "Cl",
                                            cwd=str(tmp)), autostart=False)
    cl.status = AgentStatus.RUNNING

    def emit(agent, kind):
        os.environ[sh.AGENT_ID_ENV] = agent.id
        try:
            sh._append_event(events, kind)
        finally:
            os.environ.pop(sh.AGENT_ID_ENV, None)

    emit(cl, sh.EV_TURN_CLEAR)
    mgr.sync_prompt_events()
    check("reply chime: a Stop with no submitted turn (a --resume) is silent",
          replies == [], replies)
    cl._note_submit()
    cl._busy = True     # the hook lands inside the 2 s idle window
    emit(cl, sh.EV_TURN_CLEAR)
    mgr.sync_prompt_events()
    check("reply chime: Claude Stop (turn_clear) after a submit rings, even "
          "while still inside the busy window", replies == [cl.id], replies)
    emit(cl, sh.EV_TURN_CLEAR)
    mgr.sync_prompt_events()
    check("reply chime: once per turn", replies == [cl.id], replies)
    cl._busy = False
    cl._note_submit()
    cl._on_idle_timeout()
    check("reply chime: Claude never arms the quiet timer (the hook is exact)",
          not cl._reply_timer.isActive())
    cl._tool_waiting = True
    cl._emit_waiting()
    cl.note_turn_ended()
    check("reply chime: silent while the agent is asking the user something",
          replies == [cl.id], replies)
    cl._tool_waiting = False
    cl._emit_waiting()

    # --- hookless provider: settle arms the quiet timer, output cancels it ---
    gm = mgr.add_terminal(ws.id, build_spec(AgentKind.GEMINI, "Gm",
                                            cwd=str(tmp)), autostart=False)
    gm.status = AgentStatus.RUNNING
    gm._on_idle_timeout()
    check("reply chime: Gemini settle with no submitted turn arms nothing",
          not gm._reply_timer.isActive())
    gm._note_submit()
    gm._last_input_ts = 0.0
    gm._mark_busy()
    gm._on_idle_timeout()
    check("reply chime: Gemini settle inside a turn arms the quiet timer",
          gm._reply_timer.isActive())
    gm._mark_busy()     # a tool ran long, then more output
    check("reply chime: fresh output cancels the pending chime (mid-reply)",
          not gm._reply_timer.isActive())
    gm._on_idle_timeout()
    gm._bg_shell = True
    gm._on_reply_quiet()
    check("reply chime: silent while a background command still runs",
          gm.id not in replies, replies)
    gm._bg_shell = False
    gm._on_reply_quiet()
    check("reply chime: quiet timer expiry rings for Gemini",
          replies.count(gm.id) == 1, replies)
    gm._idle_timer.stop()
    gm._reply_timer.stop()

    # --- a plain shell never announces a reply ---
    sh_agent = mgr.add_terminal(ws.id, build_spec(AgentKind.POWERSHELL, "Sh",
                                                  cwd=str(tmp)),
                                autostart=False)
    sh_agent.status = AgentStatus.RUNNING
    sh_agent._note_submit()
    sh_agent._on_reply_quiet()
    check("reply chime: a plain shell never rings", sh_agent.id not in replies,
          replies)
    for a in (cl, gm, sh_agent):
        a._idle_timer.stop()
        a._reply_timer.stop()


def test_taskbar_badge():
    """The taskbar overlay is the only "agents are working" signal the user
    sees from another application. Windows allows one overlay icon, so the
    count and the "someone is asking" flag share one disc: the digit is the
    count, the fill is the state. Asking outranks working, working outranks
    an idle agent with a background command, and an idle hive shows no
    overlay. The count never marks the session dirty (it changes with every
    burst of output), the push is edge-guarded on a rendered key, and the
    on/off preference saves and survives a reopen. The default was once
    assigned after the restore and switched the badge back on at every
    launch."""
    from PySide6.QtWidgets import QApplication
    from app.session_store import SessionStore
    from app.process_worker import AgentKind, build_spec
    from app.widgets import ornaments
    from app.widgets.main_window import TopBar
    from app import taskbar_overlay
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)

    # --- the painter: real pixels, whatever the shell asks for -------------
    size = taskbar_overlay.overlay_size()
    check("taskbar: overlay_size is a sane icon size",
          8 <= size <= 256, size)
    w, h, raw = ornaments.taskbar_badge_bgra("3", ornaments.TASKBAR_WORKING, 16)
    check("taskbar: badge is a 16x16 BGRA buffer of the right length",
          (w, h) == (16, 16) and len(raw) == 16 * 16 * 4, (w, h, len(raw)))
    # a disc, not a square: the corners stay transparent so it reads as a badge
    # on whatever colour the user's taskbar happens to be
    corner = raw[0:4]
    centre = raw[((8 * 16) + 8) * 4:((8 * 16) + 8) * 4 + 4]
    check("taskbar: the badge is a disc (corner transparent, centre opaque)",
          corner[3] < 40 and centre[3] > 200, (corner[3], centre[3]))
    amber = ornaments.taskbar_badge_bgra("3", ornaments.TASKBAR_WORKING, 16)[2]
    blue = ornaments.taskbar_badge_bgra("3", ornaments.TASKBAR_ASKING, 16)[2]
    check("taskbar: the working and asking fills are visibly different",
          amber != blue)
    check("taskbar: a two-character count still renders",
          len(ornaments.taskbar_badge_bgra(
              "9+", ornaments.TASKBAR_WORKING, 16)[2]) == 16 * 16 * 4)

    # --- the state table --------------------------------------------------
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-taskbar-"))
    store = SessionStore(path=tmp / "session.json")
    win = create_main_window(store)
    win.show()
    app.processEvents()
    mgr = win.manager
    ws = mgr.create_workspace("Taskbar", str(tmp))
    agents = [mgr.add_terminal(ws.id,
                               build_spec(AgentKind.CLAUDE, f"A{i}",
                                          cwd=str(tmp)), autostart=False)
              for i in range(3)]

    def spec():
        return win._taskbar_badge_spec()

    key, text, fill, note = spec()
    check("taskbar: an idle hive gets NO overlay at all",
          text is None and key == "0|0|0", (key, text))

    agents[0]._busy = True        # what _mark_busy sets on an output burst
    key, text, fill, note = spec()
    check("taskbar: one agent working shows an amber 1",
          (key, text, fill) == ("1|0|0", "1", ornaments.TASKBAR_WORKING),
          (key, text, fill))
    check("taskbar: the description names the count", "1" in note, note)

    agents[1]._busy = True
    agents[2]._busy = True
    check("taskbar: the count is every working agent across ALL workspaces",
          spec()[1] == "3", spec())

    # the "?" rides the SAME square as a colour swap, since there is no second
    # overlay slot to put it in
    agents[2]._waiting = True
    key, text, fill, note = spec()
    check("taskbar: an agent with a question turns the disc blue, count intact",
          (key, text, fill) == ("3|1|0", "3", ornaments.TASKBAR_ASKING),
          (key, text, fill))
    check("taskbar: the description says someone is waiting",
          "waiting" in note, note)

    for a in agents:
        a._busy = False
    key, text, fill, note = spec()
    check("taskbar: nothing working but a question pending shows a blue '?'",
          (key, text, fill) == ("0|1|0", "?", ornaments.TASKBAR_ASKING),
          (key, text, fill))

    agents[2]._waiting = False
    check("taskbar: everything quiet again clears the overlay",
          spec()[1] is None, spec())

    # an idle agent with a background command: the third state
    agents[0]._bg_shell = True
    key, text, fill, note = spec()
    check("taskbar bg: one agent idle on a background command shows a "
          "violet 1", (text, fill) == ("1", ornaments.TASKBAR_BG_SHELL),
          (text, fill))
    check("taskbar bg: the description names it",
          "background command" in note, note)
    agents[1]._bg_shell = True
    check("taskbar bg: the count is every bg-shell agent",
          spec()[1] == "2", spec())
    agents[1]._busy = True
    check("taskbar bg: a busy agent wins over bg-shell (amber, busy count)",
          spec()[1:3] == ("1", ornaments.TASKBAR_WORKING), spec())
    agents[1]._busy = False
    agents[1]._waiting = True
    check("taskbar bg: asking wins over bg-shell too",
          spec()[2] == ornaments.TASKBAR_ASKING, spec())
    agents[1]._waiting = False
    first = spec()[0]
    check("taskbar bg: an unchanged bg-shell state renders an unchanged key",
          spec()[0] == first, (first, spec()[0]))
    agents[0]._bg_shell = agents[1]._bg_shell = False
    check("taskbar bg: clearing every flag clears the overlay",
          spec()[1] is None, spec())

    # --- the edge guard: identical states collapse to ONE key -------------
    for a in agents:
        a._busy = True
    first = spec()[0]
    check("taskbar: an unchanged state renders an unchanged key",
          spec()[0] == first, (first, spec()[0]))
    many = [mgr.add_terminal(ws.id, build_spec(AgentKind.CLAUDE, f"B{i}",
                                               cwd=str(tmp)), autostart=False)
            for i in range(9)]
    for a in many:
        a._busy = True
    key, text, _f, _n = spec()
    check("taskbar: past 9 the disc says 9+ (a bigger number is unreadable "
          "at this size) and every such state collapses to one key",
          (key, text) == ("10|0|0", "9+"), (key, text))

    # --- transient: the count must NEVER reach the session ----------------
    win._save_timer.stop()
    win._taskbar_key = None
    win._push_taskbar_badge()
    check("taskbar: pushing the badge never marks the session dirty",
          not win._save_timer.isActive())
    check("taskbar: the push is a no-op off a real taskbar (offscreen suite)",
          win._taskbar_key is None, win._taskbar_key)

    # --- the toggle: a preference, so it DOES save, and it round-trips -----
    bar = TopBar()
    check("taskbar toggle: defaults to ON", bar.taskbar_btn.isChecked())
    emitted = []
    bar.taskbarBadgeToggled.connect(emitted.append)
    bar.taskbar_btn.click()
    check("taskbar toggle: a click turns it off and emits False",
          emitted == [False] and not bar.taskbar_btn.isChecked(), emitted)
    bar.set_taskbar_badge(True)   # restore path: reflect without re-emitting
    check("taskbar toggle: set_taskbar_badge does not re-emit",
          bar.taskbar_btn.isChecked() and emitted == [False])
    bar.deleteLater()

    win._save_timer.stop()
    win._on_taskbar_badge_toggled(False)
    check("taskbar: flipping the PREFERENCE does mark the session dirty",
          win._save_timer.isActive())
    check("taskbar: switched off, a fully working hive still shows nothing",
          spec()[1] is None, spec())
    payload = win._session_payload()
    check("taskbar: the preference is persisted under ui",
          payload["ui"]["taskbar_badge"] is False, payload["ui"])
    win._restore_ui_state({"ui": {"taskbar_badge": True}})
    check("taskbar: the preference is restored onto the window and the button",
          win._taskbar_badge and win.top_bar.taskbar_btn.isChecked())
    win._restore_ui_state({"ui": {}})
    check("taskbar: a session that predates the feature defaults it ON",
          win._taskbar_badge)

    # a real close and reopen: the only way to catch a default assigned
    # after _restore_ui_state has run
    win._taskbar_badge = False
    win.top_bar.set_taskbar_badge(False)
    win._save_session()
    win.close()
    app.processEvents()
    again = create_main_window(SessionStore(path=tmp / "session.json"))
    check("taskbar: OFF survives a close and reopen",
          not again._taskbar_badge
          and not again.top_bar.taskbar_btn.isChecked(),
          again._taskbar_badge)
    check("taskbar: reopening starts with no badge pushed yet",
          again._taskbar_key is None, again._taskbar_key)
    again._save_timer.stop()
    again.close()
    app.processEvents()


def test_hook_prompt_events():
    """The Claude-hook script is the AUTHORITATIVE 'needs the user' signal for
    the prompts the screen scrape cannot see. Verify: the shared settings file
    carries PreToolUse/PostToolUse/Stop hooks with the right matchers; the
    dispatch turns each event into the right edge record (AskUserQuestion/
    ExitPlanMode -> tool set/clear; Stop -> tool clear + turn set/clear on the
    'ends with ?' test; a non-waiting tool is ignored); and the incremental
    reader consumes only complete lines and advances its offset."""
    import json as _json
    from app import session_hook as sh

    tmpd = Path(tempfile.mkdtemp(prefix="ai-hive-hook-"))
    settings = str(tmpd / "settings.json")
    mapping = str(tmpd / "map.jsonl")
    events = str(tmpd / "events.jsonl")

    # --- settings file: the new hooks are present + correctly scoped ---
    sh.write_settings_file(settings, mapping, events, python_exe="py")
    with open(settings, encoding="utf-8") as fh:
        hooks = _json.load(fh)["hooks"]
    check("hook: PreToolUse matches AskUserQuestion|ExitPlanMode",
          hooks["PreToolUse"][0]["matcher"] == "AskUserQuestion|ExitPlanMode")
    check("hook: PostToolUse matches the same waiting tools",
          hooks["PostToolUse"][0]["matcher"] == "AskUserQuestion|ExitPlanMode")
    check("hook: Stop hook present (turn-end / free-text question)",
          "Stop" in hooks and hooks["Stop"][0]["hooks"])
    check("hook: the command carries BOTH the map and events paths",
          events in hooks["PreToolUse"][0]["hooks"][0]["command"])
    # SessionStart is unchanged and still excludes `startup` (launch-timing)
    check("hook: SessionStart still matches only resume|clear|compact",
          hooks["SessionStart"][0]["matcher"] == "resume|clear|compact")
    # omitting events_path degrades to SessionStart-only (back-compat)
    sh.write_settings_file(settings, mapping, python_exe="py")
    with open(settings, encoding="utf-8") as fh:
        only = _json.load(fh)["hooks"]
    check("hook: no events path -> SessionStart-only (no prompt hooks)",
          set(only) == {"SessionStart"})

    # --- dispatch: one payload -> the right edge record(s) ---
    os.environ[sh.AGENT_ID_ENV] = "agent-xyz"
    try:
        def dispatch(payload):
            sh._dispatch(mapping, events, payload)

        sh.reset_events(events)
        dispatch({"hook_event_name": "PreToolUse", "tool_name": "AskUserQuestion"})
        dispatch({"hook_event_name": "PreToolUse", "tool_name": "Bash"})  # ignored
        dispatch({"hook_event_name": "PostToolUse", "tool_name": "AskUserQuestion"})
        dispatch({"hook_event_name": "PreToolUse", "tool_name": "ExitPlanMode"})
        dispatch({"hook_event_name": "Stop",
                  "last_assistant_message": "Which of these do you prefer?"})
        dispatch({"hook_event_name": "Stop",
                  "last_assistant_message": "All done and pushed."})

        recs, off = sh.read_prompt_events(events, 0)
        kinds = [r["kind"] for r in recs]
        check("hook: AskUserQuestion PreToolUse -> tool_set (Bash ignored)",
              kinds[0] == sh.EV_TOOL_SET and sh.EV_TOOL_SET not in kinds[1:2],
              kinds)
        check("hook: every record is attributed to the env agent id",
              all(r["agent_id"] == "agent-xyz" for r in recs))
        check("hook: PostToolUse -> tool_clear",
              sh.EV_TOOL_CLEAR in kinds)
        check("hook: ExitPlanMode PreToolUse -> tool_set",
              kinds.count(sh.EV_TOOL_SET) == 2)
        # Stop on a question: tool_clear THEN turn_set; on a statement: turn_clear
        check("hook: Stop ending in '?' -> tool_clear + turn_set",
              sh.EV_TURN_SET in kinds
              and kinds.index(sh.EV_TOOL_CLEAR) < kinds.index(sh.EV_TURN_SET))
        check("hook: Stop ending in a statement -> turn_clear (not set)",
              sh.EV_TURN_CLEAR in kinds)

        # --- incremental read: offset advances, no line re-delivered ---
        from unittest.mock import patch
        with patch("builtins.open", wraps=open) as opened:
            recs2, off2 = sh.read_prompt_events(events, off)
        check("hook: an idle poll never reopens the events file",
              not opened.called)
        check("hook: reading again from the offset yields nothing new",
              recs2 == [] and off2 == off, (recs2, off2, off))
        # a half-written trailing line is NOT consumed until it completes
        with open(events, "a", encoding="utf-8") as fh:
            fh.write('{"agent_id":"agent-xyz","kind":"tool_set"')  # no newline
        recs3, off3 = sh.read_prompt_events(events, off)
        check("hook: a partial trailing line is held back until newline arrives",
              recs3 == [] and off3 == off)
        with open(events, "a", encoding="utf-8") as fh:
            fh.write(',"ts":1}\n')  # complete it
        recs4, off4 = sh.read_prompt_events(events, off)
        check("hook: the completed line is delivered exactly once",
              len(recs4) == 1 and recs4[0]["kind"] == sh.EV_TOOL_SET
              and off4 > off)
    finally:
        os.environ.pop(sh.AGENT_ID_ENV, None)

    # _ends_with_question tolerates trailing wrapping punctuation
    check("hook: question detector strips trailing quotes/parens",
          sh._ends_with_question('Do you want that?"')
          and sh._ends_with_question("Shall I proceed?)")
          and not sh._ends_with_question("Done.")
          and not sh._ends_with_question("I asked: why? Then I fixed it."))


def test_manager_prompt_events_sync():
    """End-to-end: the manager reads the hook events file incrementally and
    drives each agent's waiting state, ringing the chime on the rising edge.
    This is the regression for the reported miss: an AskUserQuestion prompt
    (which renders no numbered menu) now lights the '?' and rings. A stale
    turn-question edge is ignored while the agent is already producing output."""
    from PySide6.QtWidgets import QApplication
    from app import session_hook as sh
    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import AgentStatus
    from app.workspace_manager import WorkspaceManager

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-psync-"))
    events = str(tmp / "events.jsonl")
    sh.reset_events(events)
    mgr = WorkspaceManager()
    mgr.prompt_events_path = events
    ws = mgr.create_workspace("Sync", str(tmp))
    agent = mgr.add_terminal(ws.id, build_spec(AgentKind.CLAUDE, "Ask",
                                               cwd=str(tmp)), autostart=False)
    agent.status = AgentStatus.RUNNING
    rings = []
    dirtied = []
    mgr.agentWaiting.connect(lambda wid, aid: rings.append((wid, aid)))
    mgr.dirty.connect(lambda: dirtied.append(True))

    def emit(kind):
        os.environ[sh.AGENT_ID_ENV] = agent.id
        try:
            sh._append_event(events, kind)
        finally:
            os.environ.pop(sh.AGENT_ID_ENV, None)

    # AskUserQuestion opens -> tool_set line -> agent waits + chime rings
    emit(sh.EV_TOOL_SET)
    mgr.sync_prompt_events()
    check("psync: AskUserQuestion (tool_set) lights '?' + rings the chime",
          agent.is_waiting() and rings == [(ws.id, agent.id)], (rings,))
    check("psync: the hook waiting edge never marks the session dirty",
          not dirtied, dirtied)

    # the tool's own render must NOT drop it (sticky), then PostToolUse clears
    agent._on_pty_output("pty", "question box...\r\n")
    check("psync: tool prompt survives its own output through the manager",
          agent.is_waiting())
    emit(sh.EV_TOOL_CLEAR)
    mgr.sync_prompt_events()
    check("psync: PostToolUse (tool_clear) drops waiting", not agent.is_waiting())

    # a turn_set that arrives while the agent is BUSY is stale -> ignored
    agent._busy = True
    emit(sh.EV_TURN_SET)
    mgr.sync_prompt_events()
    check("psync: a turn question is ignored while the agent is busy (stale)",
          not agent.is_waiting())
    # once quiet, a fresh turn question is honored
    agent._busy = False
    emit(sh.EV_TURN_SET)
    mgr.sync_prompt_events()
    check("psync: a turn question while idle flags waiting + rings again",
          agent.is_waiting() and len(rings) == 2, (rings,))

    # nothing new on the next poll (edges applied exactly once)
    before = len(rings)
    mgr.sync_prompt_events()
    check("psync: re-polling with no new lines is a no-op",
          agent.is_waiting() and len(rings) == before)


def test_tool_prompt_needs_transcript_call():
    """Regression: Claude fired a PreToolUse hook for AskUserQuestion 3 s
    after an integrator's turn ended, with no such call in its transcript and
    no PostToolUse after it. The sticky tool flag kept the workspace '?' lit
    on an agent that had asked nothing. A tool_set carrying a tool id now
    lights the '?' only once that call is in the transcript."""
    import json as _json
    from PySide6.QtWidgets import QApplication
    from app import session_hook as sh
    from app import transcripts
    from app import workspace_manager as wm
    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import AgentStatus

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-phantom-"))
    events = str(tmp / "events.jsonl")
    transcript = tmp / "t.jsonl"
    transcript.write_text("", encoding="utf-8")
    sh.reset_events(events)
    mgr = wm.WorkspaceManager()
    mgr.prompt_events_path = events
    audit = []
    mgr.audit = audit.append
    ws = mgr.create_workspace("Phantom", str(tmp))
    agent = mgr.add_terminal(ws.id, build_spec(AgentKind.CLAUDE, "Ask",
                                               cwd=str(tmp)), autostart=False)
    agent.status = AgentStatus.RUNNING
    rings = []
    mgr.agentWaiting.connect(lambda wid, aid: rings.append(aid))

    def hook(payload):
        os.environ[sh.AGENT_ID_ENV] = agent.id
        try:
            sh._dispatch("", events, payload)
        finally:
            os.environ.pop(sh.AGENT_ID_ENV, None)

    def pre_tool(tool_id):
        hook({"hook_event_name": "PreToolUse",
              "tool_name": "AskUserQuestion", "tool_use_id": tool_id,
              "transcript_path": str(transcript)})

    def write_call(tool_id):
        rec = {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": tool_id, "name": "AskUserQuestion"}]}}
        with open(transcript, "a", encoding="utf-8") as fh:
            fh.write(_json.dumps(rec, separators=(",", ":")) + "\n")

    hook({"hook_event_name": "Stop", "last_assistant_message": "Run it."})
    pre_tool("toolu_phantom")
    recs, _off = sh.read_prompt_events(events, 0)
    check("phantom: the hook records the tool id and transcript",
          recs[-1].get("tool_use_id") == "toolu_phantom"
          and recs[-1].get("transcript_path") == str(transcript), recs[-1])
    mgr.sync_prompt_events()
    check("phantom: a hook with no call in the transcript lights no '?'",
          not agent.is_waiting() and not rings, rings)
    # a hook record naming the id under another key is not the call
    with open(transcript, "a", encoding="utf-8") as fh:
        fh.write('{"type":"progress","toolUseID":"toolu_phantom"}\n')
    check("phantom: only the call block's own id counts",
          transcripts.has_tool_use(str(transcript), "toolu_phantom") is False)
    real_confirm = wm.TOOL_CONFIRM_S
    wm.TOOL_CONFIRM_S = 0.0
    try:
        pre_tool("toolu_phantom2")
        mgr.sync_prompt_events()
    finally:
        wm.TOOL_CONFIRM_S = real_confirm
    pending = [t.tool_id for t in mgr._unconfirmed_tools.get(agent.id, [])]
    # the first phantom, still inside its own window, stays pending
    check("phantom: an unconfirmed prompt is dropped and audited",
          pending == ["toolu_phantom"] and not agent.is_waiting()
          and any("PROMPT-SKIP" in line and "toolu_phantom2" in line
                  for line in audit), audit)

    # a real call: the hook arrives before its transcript line, then confirms
    mgr._unconfirmed_tools.clear()
    pre_tool("toolu_real")
    mgr.sync_prompt_events()
    check("phantom: a real prompt waits for its transcript line",
          not agent.is_waiting())
    write_call("toolu_real")
    mgr.sync_prompt_events()
    check("phantom: the call in the transcript lights '?' and rings",
          agent.is_waiting() and rings == [agent.id], rings)
    hook({"hook_event_name": "PostToolUse", "tool_name": "AskUserQuestion"})
    mgr.sync_prompt_events()
    check("phantom: PostToolUse still clears a confirmed prompt",
          not agent.is_waiting())

    # records past the search window appended after the call (one real
    # record measured 1.19 MB) must not push the call out of range
    write_call("toolu_big")
    pre_tool("toolu_big")
    with open(transcript, "a", encoding="utf-8") as fh:
        fh.write('{"type":"api-request","pad":"'
                 + "x" * (transcripts._TOOL_USE_TAIL_BYTES + 1024) + '"}\n')
    mgr.sync_prompt_events()
    check("phantom: a call followed by a huge record still confirms",
          agent.is_waiting())
    hook({"hook_event_name": "PostToolUse", "tool_name": "AskUserQuestion"})
    mgr.sync_prompt_events()

    # answered before the poll confirmed it: the clear cancels it
    pre_tool("toolu_quick")
    hook({"hook_event_name": "PostToolUse", "tool_name": "AskUserQuestion"})
    write_call("toolu_quick")
    mgr.sync_prompt_events()
    check("phantom: a prompt closed before confirming never lights",
          not agent.is_waiting() and not mgr._unconfirmed_tools)

    # an unreadable transcript fails open: a missed question costs more
    hook({"hook_event_name": "PreToolUse", "tool_name": "AskUserQuestion",
          "tool_use_id": "toolu_x",
          "transcript_path": str(tmp / "missing.jsonl")})
    mgr.sync_prompt_events()
    check("phantom: an unreadable transcript still lights '?'",
          agent.is_waiting())
    hook({"hook_event_name": "PostToolUse", "tool_name": "AskUserQuestion"})
    mgr.sync_prompt_events()

    # (a sub-agent's call: test_subagent_tool_prompt_needs_its_transcript)

    # Regression: Claude 2.1.358 left a question open for minutes without
    # writing its call to the transcript, and the prompt was dropped. The
    # menu on the screen confirms it, in every permission mode.
    menu = ("  Ask  App colors  Dark ink   Submit\r\n\r\n"
            "  Are the colors final?\r\n"
            "  \u276f 1. Yes, they're final\r\n       Keep them.\r\n"
            "    2. Build first\r\n       Decide later.\r\n"
            "    3. Type something else\r\n\r\n"
            "  enter to select \u00b7 esc to cancel")
    for mode in ("auto", "bypassPermissions"):
        agent.spec.permission_mode = mode
        agent._screen_tail = "Nothing asked yet.\r\n"
        pre_tool("toolu_stalled")
        mgr.sync_prompt_events()
        dark = not agent.is_waiting()
        # an answered menu with a short reply under it proves nothing
        agent._on_pty_output("pty", menu + "\r\n\u25cf Done.\r\n")
        mgr.sync_prompt_events()
        check(f"phantom: an answered menu does not confirm a call ({mode})",
              not agent.is_waiting())
        agent._on_pty_output("pty", menu + "\x1b(B\x0f\x1b[?2004h")
        mgr.sync_prompt_events()
        check(f"phantom: a menu on screen confirms a stalled call ({mode})",
              dark and agent.is_waiting() and not mgr._unconfirmed_tools)
        agent._on_pty_output("pty", "\x1b[2Kredraw\r\n" * 20)
        check(f"phantom: that prompt outlasts later output ({mode})",
              agent.is_waiting())
        hook({"hook_event_name": "PostToolUse",
              "tool_name": "AskUserQuestion"})
        mgr.sync_prompt_events()
    agent.spec.permission_mode = "auto"
    # which menus count: a question's however tall and a plan's, but no other
    # numbered dialog that can be cancelled with esc
    tall = ("  Which one?\r\n  \u276f 1. First\r\n"
            + "       wrapped\r\n" * 6
            + "".join(f"    {n}. Option\r\n" + "       wrapped\r\n" * 6
                      for n in (2, 3, 4))
            + "\r\n  \u2191/\u2193 to navigate \u00b7 enter to select "
              "\u00b7 esc to cancel")
    plan = (" Would you like to proceed?\r\n\r\n"
            " \u276f 1. Yes, and use auto mode\r\n"
            "   2. Yes, manually approve edits\r\n"
            "   3. Tell Claude what to change\r\n"
            "shift+tab to approve with this feedback\r\n\r\n"
            " ctrl+g to edit in Notepad \u00b7 ~\\.claude\\plans\\do-no-"
            "research-write-soft-turtle-of-7eed5f73.md \u00b7 esc to cancel")
    limit = ("What do you want to do?\r\n"
             "> 1. Stop and wait for limit to reset\r\n"
             "  2. Upgrade your plan\r\n"
             "Enter to confirm \u00b7 Esc to cancel\r\n")
    for name, screen, want in (("a tall question", tall, True),
                               ("a plan", plan, True),
                               ("the plan-limit menu", limit, False)):
        agent._screen_tail = screen
        check(f"phantom: {name} {'confirms' if want else 'does not confirm'}"
              " a call", agent.tool_menu_open() is want)
    agent._screen_tail = ""

    # a phantom on top of a real prompt that hasn't confirmed yet: the real
    # one must still light when its line lands
    pre_tool("toolu_real2")
    pre_tool("toolu_phantom3")
    mgr.sync_prompt_events()
    write_call("toolu_real2")
    mgr.sync_prompt_events()
    check("phantom: a later phantom can't push out a pending real prompt",
          agent.is_waiting())
    hook({"hook_event_name": "PostToolUse", "tool_name": "AskUserQuestion"})
    mgr.sync_prompt_events()
    check("phantom: PostToolUse clears every pending prompt",
          not agent.is_waiting() and not mgr._unconfirmed_tools)

    # a restart between the hook and its transcript line: the prompt
    # belongs to the old process and must not light the new one's '?'
    pre_tool("toolu_old")
    mgr.sync_prompt_events()
    agent._reset_waiting()          # what start/restart/exit do
    write_call("toolu_old")
    mgr.sync_prompt_events()
    check("phantom: a restart drops a prompt still waiting to confirm",
          not agent.is_waiting() and not mgr._unconfirmed_tools)

    # later polls read only what was appended since the last one
    found, resume = transcripts.scan_tool_use(str(transcript), "toolu_late")
    size = transcript.stat().st_size
    check("phantom: a scan resumes near the end of what it read",
          found is False and size - 64 < resume <= size, (resume, size))
    write_call("toolu_late")
    found2, _ = transcripts.scan_tool_use(str(transcript), "toolu_late",
                                          start=resume)
    check("phantom: a resumed scan finds a call appended since",
          found2 is True)
    # a poll that lands mid-write sees half the call; the next one must
    # still find it, so resume keeps an overlap of the needle's length
    with open(transcript, "ab") as fh:
        fh.write(b'{"type":"assistant","message":{"content":[{"type":'
                 b'"tool_use","id":"toolu_spl')
    half, resume = transcripts.scan_tool_use(str(transcript), "toolu_split",
                                             start=resume)
    with open(transcript, "ab") as fh:
        fh.write(b'it","name":"AskUserQuestion"}]}}\n')
    whole, _ = transcripts.scan_tool_use(str(transcript), "toolu_split",
                                         start=resume)
    check("phantom: a call cut in half by a poll is found on the next",
          half is False and whole is True, (half, whole))
    shutil.rmtree(tmp, ignore_errors=True)   # the 4 MiB+ padding


def test_subagent_tool_prompt_needs_its_transcript():
    """Regression: 3 s after an integrator's turn ended, Claude 2.1.317 fired
    a PreToolUse hook for AskUserQuestion marked with a sub-agent's id. The
    "?" lit at once and stayed lit on an agent that had asked nothing. The
    caller was Claude's prompt suggestion fork, which denies every tool and
    writes no transcript. A sub-agent's call now lights the "?" only once it
    is in the sub-agent's own transcript, which a real sub-agent writes."""
    import json as _json
    from PySide6.QtWidgets import QApplication
    from app import session_hook as sh
    from app import transcripts
    from app import workspace_manager as wm
    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import AgentStatus

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-subask-"))
    try:
        events = str(tmp / "events.jsonl")
        transcript = tmp / "conv.jsonl"
        transcript.write_text("", encoding="utf-8")
        subs = tmp / "conv" / "subagents"
        sh.reset_events(events)
        mgr = wm.WorkspaceManager()
        mgr.prompt_events_path = events
        audit = []
        mgr.audit = audit.append
        ws = mgr.create_workspace("SubAsk", str(tmp))
        agent = mgr.add_terminal(ws.id, build_spec(
            AgentKind.CLAUDE, "Ask", cwd=str(tmp)), autostart=False)
        agent.status = AgentStatus.RUNNING
        rings = []
        mgr.agentWaiting.connect(lambda wid, aid: rings.append(aid))

        def hook(payload):
            os.environ[sh.AGENT_ID_ENV] = agent.id
            try:
                sh._dispatch("", events, payload)
            finally:
                os.environ.pop(sh.AGENT_ID_ENV, None)

        def pre_tool(tool_id, sub):
            hook({"hook_event_name": "PreToolUse",
                  "tool_name": "AskUserQuestion", "tool_use_id": tool_id,
                  "agent_id": sub, "transcript_path": str(transcript)})

        def write_call(path, tool_id):
            path.parent.mkdir(parents=True, exist_ok=True)
            rec = {"type": "assistant", "isSidechain": True, "message": {
                "content": [{"type": "tool_use", "id": tool_id,
                             "name": "AskUserQuestion"}]}}
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(_json.dumps(rec, separators=(",", ":")) + "\n")

        def clear():
            hook({"hook_event_name": "PostToolUse",
                  "tool_name": "AskUserQuestion"})
            mgr.sync_prompt_events()

        # the reported shape: a Stop, then a fork's call with no transcript
        hook({"hook_event_name": "Stop",
              "last_assistant_message": "Nothing was left unfixed."})
        pre_tool("toolu_fork", "a5ee0c3b9d")
        recs, _off = sh.read_prompt_events(events, 0)
        check("subask: the hook records the call and the sub-agent id",
              recs[-1].get("tool_use_id") == "toolu_fork"
              and recs[-1].get(sh.EV_SUB_AGENT) == "a5ee0c3b9d"
              and recs[-1].get("agent_id") == agent.id
              and "transcript_size" not in recs[-1], recs[-1])
        mgr.sync_prompt_events()
        check("subask: a fork's call with no transcript lights no '?'",
              not agent.is_waiting() and not rings, rings)
        real_confirm = wm.TOOL_CONFIRM_S
        wm.TOOL_CONFIRM_S = 0.0
        try:
            mgr._unconfirmed_tools.clear()
            pre_tool("toolu_fork2", "a5ee0c3b9d")
            mgr.sync_prompt_events()
        finally:
            wm.TOOL_CONFIRM_S = real_confirm
        check("subask: the fork's call is dropped and audited",
              not agent.is_waiting() and not mgr._unconfirmed_tools
              and any("PROMPT-SKIP" in line and "toolu_fork2" in line
                      and "a5ee0c3b9d" in line for line in audit), audit)

        # the call in the PARENT transcript is not the sub-agent's
        write_call(transcript, "toolu_parent")
        pre_tool("toolu_parent", "b1")
        mgr.sync_prompt_events()
        check("subask: only the sub-agent's own transcript counts",
              not agent.is_waiting())
        mgr._unconfirmed_tools.clear()

        # a real sub-agent: its hook can run before its line is written
        pre_tool("toolu_sub", "c2")
        mgr.sync_prompt_events()
        check("subask: a real sub-agent's call waits for its transcript",
              not agent.is_waiting())
        write_call(subs / "agent-c2.jsonl", "toolu_sub")
        mgr.sync_prompt_events()
        check("subask: the call in the sub-agent's transcript lights '?'",
              agent.is_waiting() and rings == [agent.id], rings)
        clear()
        check("subask: PostToolUse clears it", not agent.is_waiting())

        # Claude puts some sub-agents in a folder below subagents/
        write_call(subs / "workflows" / "w1" / "agent-d3.jsonl", "toolu_deep")
        check("subask: a nested sub-agent transcript is found",
              transcripts.subagent_transcript(str(transcript), "d3")
              == str(subs / "workflows" / "w1" / "agent-d3.jsonl"))
        pre_tool("toolu_deep", "d3")
        mgr.sync_prompt_events()
        check("subask: a nested sub-agent's call lights '?'",
              agent.is_waiting())
        clear()

        # an id that can't name a file records no ids and lights at once,
        # as every sub-agent call did before
        pre_tool("toolu_odd", "..\\x")
        recs, _off = sh.read_prompt_events(events, 0)
        mgr.sync_prompt_events()
        check("subask: an id unfit for a file name lights '?' at once",
              "tool_use_id" not in recs[-1] and sh.EV_SUB_AGENT not in recs[-1]
              and agent.is_waiting(), recs[-1])
        clear()
        check("subask: _plain_id takes Claude's ids and nothing else",
              sh._plain_id("a4caf7168b861a4cb") and sh._plain_id("w_1-x")
              and not sh._plain_id("") and not sh._plain_id("a/b")
              and not sh._plain_id("..") and not sh._plain_id("é")
              and not sh._plain_id(7))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_resize_redraw_not_busy():
    """Opening or closing the sidebar resizes every card, and the full-screen
    TUI redraws its frame in answer. That redraw is not work: it must not light
    the working pulse on an idle agent (it turned every idle workspace amber).
    Real output after the window, and a pulse already running, still count."""
    from PySide6.QtWidgets import QApplication
    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import AgentStatus, RESIZE_REDRAW_S, TerminalAgent

    QApplication.instance() or QApplication([])
    from app.process_worker import WorkerState

    class _Child:               # a running child that takes every size
        def setwinsize(self, rows, cols):
            pass

    a = TerminalAgent(build_spec(AgentKind.CLAUDE, "Redraw", cwd=SCRATCH_CWD))
    a.status = AgentStatus.RUNNING
    a.worker._proc = _Child()
    a.worker.state = WorkerState.RUNNING
    acts = []
    a.activity_changed.connect(acts.append)

    rows, cols = a.worker.rows, a.worker.cols
    a.resize(rows, cols)    # same size: the child draws nothing
    a._on_pty_output("pty", "Thinking... running the task\r\n")
    check("redraw: a same-size resize does not suppress real output",
          a.is_busy() and acts == [True], acts)
    a._on_idle_timeout()
    acts.clear()

    a.resize(rows, cols + 20)    # the sidebar closed: the card got wider
    a._on_pty_output("pty", "\x1b[2J\x1b[Hframe redrawn\r\n")
    check("redraw: the redraw after a real resize does NOT flag busy",
          not a.is_busy() and acts == [], acts)

    a._last_resize_ts -= RESIZE_REDRAW_S + 0.1
    a._on_pty_output("pty", "Thinking... running the task\r\n")
    check("redraw: output after the window flags busy as usual",
          a.is_busy() and acts == [True], acts)

    a.resize(rows, cols)
    a._on_pty_output("pty", "more output\r\n")
    check("redraw: a resize leaves a running pulse alone",
          a.is_busy() and acts == [True], acts)
    a._on_idle_timeout()
    acts.clear()

    # the redraw keeps a waiting agent waiting and still arms the settle
    # scrape, the one that re-reads menus, limits and readiness
    a.set_turn_waiting(True)
    a.resize(rows, cols + 20)
    a._on_pty_output("pty", "\x1b[2J\x1b[Hframe redrawn\r\n")
    check("redraw: a question the agent asked stays pending",
          a.is_waiting() and not a.is_busy(), (a.is_waiting(), a.is_busy()))
    check("redraw: ...and the settle scrape is still armed",
          a._idle_timer.isActive())
    a._idle_timer.stop()

    # a short reply to a submitted line, landing inside the window, is work
    a._note_submit()
    a.resize(rows, cols)
    a._on_pty_output("pty", "Done.\r\n")
    check("redraw: output while a submit awaits its reply flags busy",
          a.is_busy() and acts == [True], acts)
    a._on_idle_timeout()

    # a turn that goes quiet mid-reply (a long tool) is still open, and its
    # next output after a resize is work too
    acts.clear()
    a.resize(rows, cols + 20)
    a._on_pty_output("pty", "tool finished, continuing\r\n")
    check("redraw: a turn resuming after a settle still flags busy",
          a.is_busy() and acts == [True], acts)
    a._on_idle_timeout()
    a.note_reply_stopped(0.0)
    check("redraw: the Stop hook ends the turn's hold on the check",
          not a._awaiting_reply)

    # a child that is not running draws nothing, so nothing is suppressed
    a.worker.state = WorkerState.STARTING
    stamp = a._last_resize_ts
    a.resize(rows, cols + 20)
    check("redraw: a resize no running child took stamps nothing",
          a._last_resize_ts == stamp)

    # a line no child received awaits no reply, so it must not latch
    a.write("hello\r")
    check("redraw: a submit that failed to write awaits no reply",
          not a._awaiting_reply)

    # a submit whose only output was its echo never settles, and must not
    # keep the redraw check off for good
    from app.terminal_agent import TURN_QUIET_S
    a.worker.state = WorkerState.RUNNING
    a._note_submit()
    a._last_submit_ts -= TURN_QUIET_S + 0.1
    a._last_work_ts = a._last_submit_ts
    acts.clear()
    a.resize(rows, cols)
    a._on_pty_output("pty", "\x1b[2J\x1b[Hframe redrawn\r\n")
    check("redraw: an old unsettled submit no longer counts the redraw",
          not a.is_busy() and acts == [], acts)
    a._idle_timer.stop()
    a.worker._proc = None
    a.dispose()


def test_agent_busy_activity():
    """is_busy() tracks output activity, not a live process: an agent idle at
    its prompt is running but not busy, output marks it busy, a quiet spell
    or exit drops it. The pty's echo of the user's own keystrokes is not
    work: typing at an idle prompt animated the row as if the agent were
    thinking, and a running agent once pulsed green forever."""
    from PySide6.QtWidgets import QApplication
    from app.terminal_agent import TerminalAgent, AgentStatus
    from app.process_worker import AgentKind, build_spec

    QApplication.instance() or QApplication([])
    a = TerminalAgent(build_spec(AgentKind.CLAUDE, "Busy", cwd=SCRATCH_CWD))
    a.status = AgentStatus.RUNNING  # pretend the process is up (no real child)
    acts = []
    a.activity_changed.connect(acts.append)
    check("busy: running but no output yet -> standby", not a.is_busy())
    a._on_pty_output("", "generating tokens...")
    check("busy: streaming output -> busy + emits", a.is_busy()
          and acts == [True], acts)
    a._on_idle_timeout()  # the quiet window elapsing
    check("busy: output goes quiet -> back to standby", not a.is_busy())
    a._on_pty_output("", "more output")
    check("busy: output resumes -> busy again", a.is_busy())
    a._set_status(AgentStatus.EXITED_OK)
    check("busy: process exit clears busy immediately", not a.is_busy())
    a.dispose()

    e = TerminalAgent(build_spec(AgentKind.CLAUDE, "Echo", cwd=SCRATCH_CWD))
    e.status = AgentStatus.RUNNING
    acts = []
    e.activity_changed.connect(acts.append)
    e.write("i")                   # the unstarted worker no-ops the write
    e._on_pty_output("pty", "i")   # the pty echoing the typed char back
    check("busy echo: typing at the prompt does NOT flag the agent busy",
          not e.is_busy() and acts == [], acts)
    e._last_input_ts = 0.0         # the user hasn't typed in a long while
    e._on_pty_output("pty", "Thinking... running the task\r\n")
    check("busy echo: real agent output flags busy + emits",
          e.is_busy() and acts == [True], acts)
    e.write("x")
    e._on_pty_output("pty", "x")
    check("busy echo: an echo burst leaves an existing pulse untouched",
          e.is_busy() and acts == [True], acts)
    e._on_idle_timeout()
    check("busy echo: the pulse drops when output settles", not e.is_busy())
    e.dispose()


def test_event_log_storage():
    """The event log's storage (app/event_log.py): records point back at
    agents through a stable AgentSpec.uid, land one line per record in a
    file per day, read back oldest first past a torn line, and prune by
    age."""
    import time as _time
    from app import event_log as el
    from app.process_worker import AgentKind, AgentSpec, build_spec

    # --- a stable agent identity ---
    a = build_spec(AgentKind.CLAUDE, "Agent 1")
    b = build_spec(AgentKind.CLAUDE, "Agent 1")
    check("event log: every new spec gets its own uid",
          a.uid and b.uid and a.uid != b.uid)
    check("event log: the uid survives to_dict/from_dict",
          AgentSpec.from_dict(a.to_dict()).uid == a.uid)
    legacy = a.to_dict()
    legacy.pop("uid")
    check("event log: a pre-uid session record still gets one",
          len(AgentSpec.from_dict(legacy).uid) == 32)

    # --- storage ---
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-eventlog-"))
    d = str(tmp / "event_log")
    now = _time.time()
    check("event log: an absent directory reads as nothing, never raises",
          el.read_since(d, 0) == [])
    old = el.make_record(el.REPLY, agent_name="A", at=now - 2 * 86400)
    new = el.make_record(el.PROMPT, agent_name="A", text="hi", at=now)
    check("event log: append writes one line to the day's file",
          el.append(d, old) and el.append(d, new)
          and len(os.listdir(d)) == 2)
    with open(os.path.join(d, el._day_name(now)), "a", encoding="utf-8") as f:
        f.write('{"torn": \n')
    got = el.read_since(d, now - 3 * 86400)
    check("event log: records read back oldest first across day files, a "
          "torn line skipped", [r["id"] for r in got] == [old["id"], new["id"]],
          got)
    check("event log: read_since drops what is older than asked",
          [r["id"] for r in el.read_since(d, now - 3600)] == [new["id"]])
    for days in (29, 31):
        el.append(d, el.make_record(el.REPLY, at=now - days * 86400))
    gone = el.prune(d, keep_days=30, now=now)
    kept = {n[:-6] for n in os.listdir(d)}
    check("event log: prune deletes the 31-day-old file and keeps the "
          "29-day-old one",
          gone == 1 and _time.strftime("%Y-%m-%d", _time.localtime(
              now - 29 * 86400)) in kept, (gone, kept))
    check("event log: durations read like a person wrote them",
          [el.format_duration(s) for s in (45, 252, 4320, 183600)]
          == ["45s", "4m 12s", "1h 12m", "2d 3h"])
    check("event log: a board line parses into agent, stamp and message",
          el.parse_board_line("- [Agent 5] 2026-09-25 01:46 did a thing")
          == ("Agent 5", "2026-09-25 01:46", "did a thing"))


def test_event_log_hub():
    """The event log's collector (app/event_hub.py) and window
    (app/widgets/event_log_window.py): one timeline of every agent in every
    workspace. Prompts, replies, questions and their answers, cut-offs and
    resumes, crashes and board lines are recorded as they happen, survive a
    restart with their closers, and the window filters them and links back
    to the live agent."""
    import json as _json
    import time as _time
    from PySide6.QtCore import QRect
    from PySide6.QtWidgets import QApplication
    from app import event_log as el
    from app.event_hub import EventHub
    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import AgentStatus
    from app.widgets.event_log_window import EventLogWindow, LogFilter
    from app.workspace_manager import WorkspaceManager

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-eventhub-"))

    # --- the collector ---
    wsdir = tmp / "proj"
    wsdir.mkdir()
    mgr = WorkspaceManager()
    ws = mgr.create_workspace("Hive", str(wsdir))
    old_agent = mgr.add_terminal(ws.id, build_spec(
        AgentKind.CLAUDE, "Agent 1", cwd=str(wsdir)), autostart=False)
    logdir = str(tmp / "hub_log")
    hub = EventHub(mgr, logdir)
    check("event log: agents that already existed are adopted silently",
          hub.records == [], hub.records)
    ag = mgr.add_terminal(ws.id, build_spec(
        AgentKind.CLAUDE, "Agent 2", cwd=str(wsdir)), autostart=False)
    check("event log: a new agent is a lifecycle 'added' row",
          hub.records[-1]["kind"] == el.LIFECYCLE
          and hub.records[-1]["text"] == "added"
          and hub.records[-1]["agent_uid"] == ag.spec.uid)

    ag.note_prompt_submitted("fix the parser\nand the tests")
    rec = hub.records[-1]
    check("event log: the user's own Enter is a prompt row with its text",
          rec["kind"] == el.PROMPT and rec["text"].startswith("fix the parser")
          and rec["ws_name"] == "Hive" and rec["agent_name"] == "Agent 2")
    ag.reply_finished.emit()
    rec = hub.records[-1]
    check("event log: a finished reply says how long it took",
          rec["kind"] == el.REPLY and "took" in rec["data"]
          and el.describe(rec).startswith("finished (took "), rec)
    check("event log: a task row from an older log still reads as its text",
          "write the docs" in el.describe({"kind": el.TASK,
                                           "text": "write the docs"}),
          el.describe({"kind": el.TASK, "text": "write the docs"}))

    ag.status = AgentStatus.RUNNING
    ag._tool_waiting = True
    ag._emit_waiting()
    check("event log: a question waits to settle before it is recorded",
          hub.records[-1]["kind"] != el.QUESTION)
    hub.flush_pending()
    q = hub.records[-1]
    check("event log: a settled question is recorded and counted",
          q["kind"] == el.QUESTION and hub.open_questions() == 1)
    check("event log: an open question reads 'waiting'",
          el.status(q, hub.closer_of(q), _time.time(),
                    hub.session_start).startswith("waiting "))
    ag._tool_waiting = False
    ag._emit_waiting()
    closer = hub.closer_of(q)
    check("event log: answering closes the question row in place",
          closer is not None and closer["kind"] == el.ANSWERED
          and closer["ref"] == q["id"] and hub.open_questions() == 0
          and el.status(q, closer, _time.time(), hub.session_start)
          .startswith("answered after "))

    # the plan-limit menu raises "?" too; it is not a question
    ag._tool_waiting = True
    ag._emit_waiting()
    hub.flush_pending()
    menu_q = hub.records[-1]
    ag._limit_blocked = True
    ag._limit_resets_at = _time.time() + 3600
    ag.limit_blocked_changed.emit(True)
    hub.flush_pending()
    lim = hub.records[-1]
    check("event log: a cut-off is a limit row carrying its reset time",
          lim["kind"] == el.LIMIT
          and abs(lim["data"]["reset_at"] - ag._limit_resets_at) < 1
          and el.status(lim, None, _time.time(), hub.session_start)
          .startswith("in "), lim)
    check("event log: the limit menu's '?' is closed as not-a-question",
          hub.closer_of(menu_q) is not None
          and hub.closer_of(menu_q)["data"].get("limit_menu")
          and hub.open_questions() == 0)
    n = len(hub.records)
    ag.limit_blocked_changed.emit(True)   # a failed verify re-latches
    hub.flush_pending()
    check("event log: re-latching the same cut-off adds no second row",
          len(hub.records) == n)
    ag._tool_waiting = False
    ag._emit_waiting()
    ag._limit_blocked = False
    hub.limit_outcome(ag, "resumed", tries=1)
    res = hub.records[-1]
    check("event log: a resume is its own row AND closes the cut-off",
          res["kind"] == el.LIMIT_RESUMED and res["ref"] == lim["id"]
          and hub.closer_of(lim) is res
          and el.status(lim, res, _time.time(), hub.session_start)
          .startswith("resumed "))

    ag.status = AgentStatus.RUNNING
    ag._set_status(AgentStatus.CRASHED)
    check("event log: a crash is a problem row",
          hub.records[-1]["kind"] == el.CRASHED
          and hub.records[-1]["text"] == "crashed")
    ag.status = AgentStatus.STOPPING
    hub._prev_status[ag.id] = AgentStatus.STOPPING
    ag._set_status(AgentStatus.EXITED_ERR)
    check("event log: an error exit after the user's own stop is just "
          "'stopped'", hub.records[-1]["kind"] == el.LIFECYCLE
          and hub.records[-1]["text"] == "stopped")
    hub.scheduled(ag, False, "run the suite", "the agent is stopped")
    check("event log: a missed scheduled send says why",
          hub.records[-1]["kind"] == el.SCHED_MISSED
          and "the agent is stopped" in el.describe(hub.records[-1]))

    ws.board.append_activity("Agent 1", "refactoring the tiler")
    hub.poll_boards()
    rec = hub.records[-1]
    check("event log: a new board line becomes a board row for its agent",
          rec["kind"] == el.BOARD and rec["text"] == "refactoring the tiler"
          and rec["agent_uid"] == old_agent.spec.uid, rec)

    on_disk = el.read_since(logdir, 0)
    check("event log: every record is on disk as it happens",
          [r["id"] for r in on_disk] == [r["id"] for r in hub.records])
    hub2 = EventHub(mgr, logdir)
    check("event log: a restart reads the history and its closers back",
          len(hub2.records) == len(hub.records)
          and hub2.closer_of(lim)["id"] == res["id"])
    check("event log: a question left open by an earlier run is not "
          "'waiting' forever",
          el.status(dict(q, at=hub2.session_start - 60), None, _time.time(),
                    hub2.session_start) == "no answer recorded")
    hub2.shutdown()

    # --- the window ---
    win = EventLogWindow(hub)
    win.show()
    pump(30)
    kinds = [p["kind"] for k, p in win.model.rows if k == "event"]
    newest = next(r for r in reversed(hub.records)
                  if win.flt.passes(r, hub.closer_of(r), hub.session_start))
    check("event log window: newest first under one 'Today' header",
          win.model.rows[0][0] == "header"
          and win.model.data(win.model.index(0)) == "Today"
          and win.model.rows[1][1]["id"] == newest["id"])
    check("event log window: lifecycle and board rows are off by default, "
          "answers are merged into their question",
          el.LIFECYCLE not in kinds and el.BOARD not in kinds
          and el.ANSWERED not in kinds and el.QUESTION in kinds
          and el.LIMIT_RESUMED in kinds, kinds)
    win.chips["board"].setChecked(True)
    kinds = [p["kind"] for k, p in win.model.rows if k == "event"]
    check("event log window: switching a group on shows its history",
          el.BOARD in kinds)
    win.needs_btn.setChecked(True)
    kinds = {p["kind"] for k, p in win.model.rows if k == "event"}
    check("event log window: 'Needs you' keeps only problems and open "
          "questions", kinds <= {el.CRASHED, el.SCHED_MISSED, el.LIMIT_FAILED,
                                 el.QUESTION} and el.CRASHED in kinds, kinds)
    win.clear_filters()
    check("event log window: Clear filters restores the defaults",
          win.flt.groups == set(el.DEFAULT_GROUPS) and not win.flt.needs_you
          and not win.clear_btn.isVisibleTo(win))
    win._only_agent(ws.id, old_agent.spec.uid)
    uids = {p.get("agent_uid") for k, p in win.model.rows if k == "event"}
    check("event log window: 'Show only this agent' narrows to it",
          uids == {old_agent.spec.uid} or not uids, uids)
    win.clear_filters()

    before = sum(1 for k, _p in win.model.rows if k == "event")
    ag.note_prompt_submitted("one more thing")
    check("event log window: a new record appears live at the top",
          sum(1 for k, _p in win.model.rows if k == "event") == before + 1
          and win.model.rows[1][1]["text"] == "one more thing")

    jumped = []
    win.agentActivated.connect(lambda w, aid: jumped.append((w, aid)))
    prompt_rec = win.model.rows[1][1]
    win._on_link("agent", prompt_rec)
    check("event log window: an agent link resolves the uid to the LIVE "
          "agent id", jumped == [(ws.id, ag.id)], jumped)
    fm = win.view.fontMetrics()
    rect = QRect(0, 0, 900, 24)
    lay = win.delegate._layout(rect, prompt_rec, fm)
    check("event log window: the painted agent name is a hit target",
          win.delegate.hit(rect, prompt_rec, lay["agent"].center(), fm)
          == "agent"
          and win.delegate.hit(rect, prompt_rec, lay["ws"].center(), fm)
          == "ws")
    mgr.remove_terminal(ws.id, ag.id)
    pump(10)
    check("event log window: a removed agent's name is no longer a link",
          hub.resolve(ws.id, prompt_rec["agent_uid"]) is None
          and win.delegate.hit(rect, prompt_rec, lay["agent"].center(), fm)
          is None)
    state = win.state()
    flt = LogFilter()
    flt.load(_json.loads(_json.dumps(state["filter"])))
    check("event log window: filters survive a JSON round trip",
          flt.to_dict() == win.flt.to_dict())
    win.close()
    hub.shutdown()
    n = len(hub.records)
    old_agent.note_prompt_submitted("after shutdown")
    check("event log: nothing is recorded once the app is closing",
          len(hub.records) == n)


def test_event_log_main_window():
    """MainWindow owns an event hub writing beside session.json, its Log
    button counts unanswered questions and opens the window, and the
    window's filters are saved with the session."""
    from PySide6.QtWidgets import QApplication
    from app.session_store import SessionStore
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-eventlog-mw-"))
    store = SessionStore(path=tmp / "mw" / "session.json")
    mw = create_main_window(store)
    mw.show()
    pump(100)
    check("event log: MainWindow owns a hub writing beside session.json",
          mw.event_hub is not None and mw.event_hub.directory
          == str(tmp / "mw" / "event_log"))
    plain = mw.top_bar.log_btn.text()
    mw.top_bar.set_log_attention(2)
    check("event log: the Log button counts unanswered questions",
          "2" in mw.top_bar.log_btn.text() and "2" not in plain
          and mw.top_bar.log_btn.property("attention") is True,
          (plain, mw.top_bar.log_btn.text()))
    mw.top_bar.set_log_attention(0)
    mw.open_event_log()
    pump(30)
    check("event log: Ctrl+Shift+L / the button opens the window",
          mw._event_log_window is not None
          and mw._event_log_window.isVisible())
    mw._event_log_window.chips["lifecycle"].setChecked(True)
    ui = mw._session_payload()["ui"]
    check("event log: the window's filters are saved with the session",
          "lifecycle" in ui["event_log"]["filter"]["groups"])
    mw._event_log_window.close()
    mw.close()


def test_chime_sound_menu_second_click_closes():
    """A second click on a chime row's note button closes its menu. The
    popup closes as for any outside press, and Qt then replayed that press
    to the button, whose click opened the menu again (the bug
    `ornaments.close_on_anchor_press` fixes for the other dropdowns). The
    menu runs a real exec(); a timer inside its loop does the checking and
    then closes it."""
    from PySide6.QtCore import QEvent, QPointF, Qt, QTimer
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtWidgets import QApplication
    from app import chime
    from app.widgets.main_window import TopBar

    QApplication.instance() or QApplication([])
    bar = TopBar()
    btn = bar.chime_sound_btns[chime.QUESTION]
    # the button lives in the Options panel; the filter only counts a
    # press on an anchor that is on screen
    btn.window().show(); QApplication.processEvents()
    seen = {}

    def inside_exec():
        menu = QApplication.activePopupWidget()
        seen["menu"] = menu is not None
        if menu is None:
            return
        g = btn.mapToGlobal(btn.rect().center())
        QApplication.sendEvent(menu, QMouseEvent(
            QEvent.Type.MouseButtonPress, QPointF(menu.mapFromGlobal(g)),
            QPointF(g), Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier))
        seen["no_replay"] = menu.testAttribute(
            Qt.WidgetAttribute.WA_NoMouseReplay)
        menu.close()

    check("chime menu: test button is on screen", btn.isVisible())
    QTimer.singleShot(150, inside_exec)
    btn.click()                   # returns once inside_exec closed the menu
    check("chime menu: the note button opens a menu", seen.get("menu"), seen)
    check("chime menu: a press on its button is not replayed to reopen it",
          seen.get("no_replay"), seen)
    btn.window().hide()
    bar.deleteLater()


def test_reveal_agent_behind_a_maximized_card():
    """A click on an agent (sidebar, map, a plan's Open terminal) shows its
    card also while another one is maximized."""
    from PySide6.QtWidgets import QApplication
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-reveal-solo-"))
    win = create_main_window(SessionStore(path=tmp / "session.json"))
    win.show()
    pump(100)
    ws = win.manager.workspaces[0]
    a, b = (win.manager.add_terminal(
        ws.id, build_spec(AgentKind.CMD, name, cwd=SCRATCH_CWD),
        autostart=False) for name in ("A", "B"))
    pump(50)
    page = win._pages[ws.id]
    card_a, card_b = page.card_for(a.id), page.card_for(b.id)
    win._reveal_agent(ws.id, b.id)
    pump(10)
    check("reveal: with nothing maximized every card stays",
          page._solo_card is None and card_a.isVisible()
          and card_b.isVisible())
    page.maximize_card(card_a)
    pump(10)
    check("reveal: a maximized card hides the others",
          card_a.isVisible() and not card_b.isVisible())
    win._reveal_agent(ws.id, b.id)
    pump(10)
    check("reveal: the agent asked for takes the maximized card's place",
          page._solo_card is card_b and card_b.isVisible()
          and not card_a.isVisible())
    win._reveal_agent(ws.id, b.id)
    pump(10)
    check("reveal: asking again leaves it maximized",
          page._solo_card is card_b and card_b.isVisible())
    win.close()
    pump(10)


def test_jump_to_waiting_agent():
    """Ctrl+Shift+J focuses the next waiting agent across workspaces,
    then the one after, wrapping to the first. Nobody waiting: no move."""
    from PySide6.QtGui import QShortcut
    from PySide6.QtWidgets import QApplication
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-jump-waiting-"))
    win = create_main_window(SessionStore(path=tmp / "session.json"))
    win.show()
    pump(100)
    mgr = win.manager
    ws1 = mgr.workspaces[0]
    ws2 = mgr.create_workspace("Second", SCRATCH_CWD)
    mgr.add_terminal(ws1.id, build_spec(AgentKind.CMD, "A1",
                                        cwd=SCRATCH_CWD),
                     autostart=False)
    a2 = mgr.add_terminal(ws1.id, build_spec(AgentKind.CMD, "A2",
                                             cwd=SCRATCH_CWD),
                          autostart=False)
    b1 = mgr.add_terminal(ws2.id, build_spec(AgentKind.CMD, "B1",
                                             cwd=SCRATCH_CWD),
                          autostart=False)
    pump(50)
    card_a2 = win._pages[ws1.id].card_for(a2.id)
    card_b1 = win._pages[ws2.id].card_for(b1.id)
    keys = {s.key().toString(): s for s in win.findChildren(QShortcut)}
    check("jump to waiting: Ctrl+Shift+J is a window shortcut",
          "Ctrl+Shift+J" in keys, sorted(keys))

    mgr.set_active(ws1.id)
    win._focused_card = None
    keys["Ctrl+Shift+J"].activated.emit()
    pump(10)
    check("jump to waiting: nobody waiting leaves focus and workspace alone",
          win._focused_card is None and mgr.active_id == ws1.id,
          (win._focused_card, mgr.active_id))

    a2._waiting = True
    b1._waiting = True
    keys["Ctrl+Shift+J"].activated.emit()
    pump(10)
    check("jump to waiting: first press lands on the waiting agent here",
          win._focused_card is card_a2 and mgr.active_id == ws1.id,
          (win._focused_card, mgr.active_id))
    keys["Ctrl+Shift+J"].activated.emit()
    pump(10)
    check("jump to waiting: next press crosses to the other workspace",
          win._focused_card is card_b1 and mgr.active_id == ws2.id,
          (win._focused_card, mgr.active_id))
    keys["Ctrl+Shift+J"].activated.emit()
    pump(10)
    check("jump to waiting: next press wraps back to the first one",
          win._focused_card is card_a2 and mgr.active_id == ws1.id,
          (win._focused_card, mgr.active_id))

    a2._waiting = False
    keys["Ctrl+Shift+J"].activated.emit()
    pump(10)
    check("jump to waiting: the only waiting agent keeps the focus",
          win._focused_card is card_b1 and mgr.active_id == ws2.id,
          (win._focused_card, mgr.active_id))
    win.close()
    pump(10)
