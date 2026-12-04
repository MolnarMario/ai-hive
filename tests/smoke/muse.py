"""Muse Code (Meta) agents: the provider, launch flags, session pinning,
the card header and the usage pill. Fixtures follow what muse 1.4.25
writes; nothing here starts a real muse."""

import json
import os
import tempfile
import time
import uuid
from pathlib import Path

from .harness import SCRATCH_CWD, check


def _muse_id(when: float) -> str:
    """A UUIDv7 the way muse mints session ids: 48 bits of ms first."""
    ms = int(when * 1000)
    tail = uuid.uuid4().hex
    raw = f"{ms:012x}7{tail[:3]}8{tail[4:19]}"
    return (f"{raw[:8]}-{raw[8:12]}-{raw[12:16]}-{raw[16:20]}-{raw[20:32]}")


def _muse_session(sid: str, cwd: str, prompt: str = "",
                  model: str = "") -> Path:
    """A session folder under the sandbox's ~/.local/share/muse, in the
    local-date folder of the id's time, with the rows AI Hive reads: the
    metadata row naming the workspace (\\\\?\\-prefixed, as a TUI start
    writes it), a run start with its prompt, and the model in use."""
    from app import transcripts
    made = transcripts.muse_id_time(sid)
    day = time.strftime("%Y/%m/%d", time.localtime(made)).split("/")
    folder = Path(transcripts.muse_data_root(), "sessions", *day, sid)
    folder.mkdir(parents=True, exist_ok=True)
    rows = [
        {"retained_frame": "session_permission_transaction", "children": []},
        {"sequence": 3, "payload_type": "runtime.session.metadata",
         "payload": {"kind": "metadata", "record": {
             "workspace_root": "\\\\?\\" + cwd, "provider_id": "meta"}}},
    ]
    if model:
        rows.append({"sequence": 13, "payload_type": "run.model.configured",
                     "payload": {"kind": "run_model", "record": {
                         "provider_id": "meta", "model_id": model}}})
    if prompt:
        rows.append({"sequence": 16, "payload_type": "runtime.session",
                     "payload": {"kind": "run", "run_id": "r1", "event": {
                         "kind": "started", "prompt": prompt}}})
    with open(folder / "session.jsonl", "w", encoding="utf-8",
              newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, separators=(",", ":")) + "\n")
    return folder


def _forget_muse_caches():
    from app import transcripts
    transcripts._MUSE_PATHS.clear()
    transcripts._MUSE_MISSES.clear()
    transcripts._MUSE_HEADS.clear()
    transcripts._MUSE_TAILS.clear()
    transcripts._MUSE_OWNERS.clear()
    transcripts._MUSE_UNHELD.clear()
    transcripts._muse_probe_spent[:] = [0.0, 0.0]


def _recording(agent, seen: dict, notices: list):
    """Stub `agent`'s worker: a start records the argv and the program it
    would launch and looks STARTING. Nothing is spawned."""
    from app.process_worker import WorkerState

    def start():
        seen[agent.spec.name] = agent.spec.effective_args()
        seen[agent.spec.name + ":program"] = agent.spec.program
        agent.worker._set_state(WorkerState.STARTING)
    agent.worker.start = start
    real_notice = agent.notice

    def notice(text):
        notices.append((agent.spec.name, text))
        real_notice(text)
    agent.notice = notice


def test_muse_provider_and_launch_flags():
    """Muse is an AI agent kind of its own: the New Agent dialog lists it,
    it launches the muse-bin-<version>.exe its launcher would run (never
    muse.cmd, whose cmd.exe would take Ctrl+C), and its model and effort
    become --model and --reasoning-effort. A token muse doesn't take never
    reaches it. It may get a lane of its own (its rules are an AGENTS.md
    in the lane, tests/smoke/lanes.py), but no Restart in own lane."""
    from app import providers
    from app.process_worker import AI_KINDS, PTY_ONLY_KINDS, AgentKind, build_spec
    from app.widgets import main_window as mw

    check("muse: an AI kind that always runs in a pseudo-console",
          AI_KINDS.get(AgentKind.MUSE) == "muse"
          and AgentKind.MUSE in PTY_ONLY_KINDS)
    listed = [kind for _g, entries in mw.KIND_GROUPS for _l, kind in entries]
    check("muse: the New Agent dialog offers it",
          AgentKind.MUSE in listed)
    check("muse: a lane from New Agent, but no Restart in own lane",
          AgentKind.MUSE in mw.LANE_KINDS
          and AgentKind.MUSE not in mw.ADOPT_KINDS)

    with tempfile.TemporaryDirectory(prefix="ai-hive-muse-") as tmp:
        exe = Path(tmp, "muse-bin-1.4.25-R9361.1.exe")
        exe.write_bytes(b"")
        Path(tmp, ".muse-version").write_text("1.4.25-R9361.1\n",
                                              encoding="utf-8")
        check("muse: the launcher's .muse-version names the binary",
              providers.muse_binary(tmp) == str(exe),
              providers.muse_binary(tmp))
        Path(tmp, ".muse-version").write_text("..\\evil\n", encoding="utf-8")
        check("muse: a version that isn't one names nothing",
              providers.muse_binary(tmp) == "")
        Path(tmp, ".muse-version").write_text("1.4.26-R1\n",
                                              encoding="utf-8")
        check("muse: a version whose binary is missing names nothing",
              providers.muse_binary(tmp) == "")

    spec = build_spec(AgentKind.MUSE, "M", cwd=SCRATCH_CWD,
                      model="muse-spark-1.3", effort="low")
    check("muse: model and effort become muse flags",
          spec.args == ["--model", "muse-spark-1.3",
                        "--reasoning-effort", "low"], spec.args)
    spec = build_spec(AgentKind.MUSE, "M", cwd=SCRATCH_CWD, effort="turbo")
    check("muse: an effort muse doesn't take is dropped", spec.args == [],
          spec.args)
    check("muse: the dialog's effort list is muse's own tokens",
          providers.get("muse").efforts[1:]
          == ("none", "minimal", "low", "medium", "high", "xhigh", "max",
              "ultra"))
    spec.session_id = "01a239ba-72e1-7bd3-940c-6963ca325271"
    check("muse: an unarmed start never resumes", "resume"
          not in spec.effective_args())
    spec.resume = True
    check("muse: a resume reopens the pinned session",
          spec.effective_args()[-2:] == ["resume", spec.session_id])
    spec.session_id = ""
    check("muse: a resume with no pin starts fresh, never `resume --last`",
          spec.effective_args() == [])


def test_muse_cards_are_pinned():
    """Muse mints its own session id, so a card finds its session the way a
    Codex card does: the session muse created in the card's folder closest
    to the launch, never a folder-mate's. The pin is saved, a restore
    reopens it with `muse resume <id>`, a pin muse never wrote starts
    fresh, and Restart is a new conversation. The header follows the
    session's model and its first prompt."""
    from PySide6.QtWidgets import QApplication
    from app import transcripts
    from app.process_worker import AgentKind, WorkerState, build_spec
    from app.workspace_manager import WorkspaceManager

    QApplication.instance() or QApplication([])
    _forget_muse_caches()
    # a folder of its own: muse sessions another test wrote in the shared
    # scratch folder, seconds ago, would be candidates too
    cwd = tempfile.mkdtemp(prefix="muse-pins-", dir=SCRATCH_CWD)
    mgr = WorkspaceManager()
    ws = mgr.create_workspace("Muse pins", cwd)
    seen, notices = {}, []
    a = mgr.add_terminal(ws.id, build_spec(AgentKind.MUSE, "M1",
                                           cwd=cwd, pty=True),
                         autostart=False)
    _recording(a, seen, notices)
    a.start()
    check("muse-pin: a fresh start has no pin until muse writes one",
          a.spec.session_id == "" and "resume" not in seen["M1"], seen["M1"])
    check("muse-pin: ...and never launches the .cmd launcher",
          not seen["M1:program"].lower().endswith((".cmd", ".bat")),
          seen["M1:program"])
    a.worker._set_state(WorkerState.RUNNING)

    other = _muse_id(a._session_started + 1)
    _muse_session(other, os.path.join(cwd, "elsewhere"),
                  prompt="not mine")
    mine = _muse_id(a._session_started + 0.5)
    _muse_session(mine, cwd, prompt="Fix the login form",
                  model="muse-spark-1.3")
    dirty = []
    mgr.dirty.connect(lambda: dirty.append(1))
    mgr.refresh_model_effort()
    check("muse-pin: the poll pins the session muse opened in this folder",
          a.spec.session_id == mine and dirty, (a.spec.session_id, mine))
    check("muse-pin: the header shows the session's model",
          a.live_model()[0] == "Muse Spark 1.3", a.live_model())
    check("muse-pin: ...and its first prompt as the title",
          a.ai_title() == "Fix the login form", a.ai_title())
    check("muse-pin: a pinned card may sleep", a.can_sleep())

    # a folder-mate started at the same moment never takes M1's session
    b = mgr.add_terminal(ws.id, build_spec(AgentKind.MUSE, "M2",
                                           cwd=cwd, pty=True),
                         autostart=False)
    _recording(b, seen, notices)
    b.start()
    b._session_started = a._session_started
    b.worker._set_state(WorkerState.RUNNING)
    mgr.refresh_model_effort()
    check("muse-pin: a folder-mate never takes another card's session",
          b.spec.session_id == "", b.spec.session_id)
    theirs = _muse_id(a._session_started + 2)
    _muse_session(theirs, cwd, prompt="Second")
    mgr.refresh_model_effort()
    check("muse-pin: ...and gets its own once muse writes it",
          b.spec.session_id == theirs and a.spec.session_id == mine,
          (b.spec.session_id, a.spec.session_id))

    # the same folder spelled in another case, in another workspace: Muse
    # treats it as one folder, so M1's pin is out for that card too
    ws2 = mgr.create_workspace("Muse upper", cwd.upper())
    c = mgr.add_terminal(ws2.id, build_spec(AgentKind.MUSE, "M3",
                                            cwd=cwd.upper(), pty=True),
                         autostart=False)
    _recording(c, seen, notices)
    c.start()
    c._session_started = a._session_started
    c.worker._set_state(WorkerState.RUNNING)
    mgr.refresh_model_effort()
    check("muse-pin: a card in the same folder spelled differently never "
          "takes another card's session",
          c.spec.session_id not in (mine, theirs), c.spec.session_id)
    c.worker._set_state(WorkerState.DEAD)

    # a pin whose file is briefly unreadable is kept, never swapped for an
    # unclaimed session of the folder
    spare = _muse_id(a._session_started + 3)
    _muse_session(spare, cwd, prompt="Spare")
    a.spec.session_id = _muse_id(a._session_started + 0.1)    # no file
    held = a.spec.session_id
    mgr.refresh_model_effort()
    check("muse-pin: a pin with no readable session keeps its pin",
          a.spec.session_id == held, a.spec.session_id)
    a.spec.session_id = mine

    saved = a.spec.to_dict()
    check("muse-pin: the pin is saved with the card",
          saved.get("session_id") == mine and saved.get("kind") == "muse")

    # restore: muse resume <id>
    a.worker._set_state(WorkerState.DEAD)
    a.spec.resume, a._verify_resume_target = True, True
    seen.clear()
    a.start()
    check("muse-pin: a restore reopens its own session",
          seen["M1"][-2:] == ["resume", mine] and a.spec.session_id == mine,
          seen["M1"])

    # a pin muse never wrote starts fresh, and says so
    a.worker._set_state(WorkerState.DEAD)
    ghost = _muse_id(time.time() - 86400 * 3)
    a.spec.session_id = ghost
    a.spec.resume, a._verify_resume_target = True, True
    seen.clear()
    a.start()
    check("muse-pin: a pin with no saved session starts fresh",
          "resume" not in seen["M1"] and a.spec.session_id == "", seen["M1"])
    check("muse-pin: ...and says so on its card",
          any(n == "M1" and "no saved conversation" in t
              for n, t in notices), notices)

    # Restart is a new conversation: no pin, no resume
    a.spec.session_id = mine
    restarted = []
    a.worker.restart = lambda: restarted.append(a.spec.effective_args())
    a.restart()
    check("muse-pin: Restart starts a new session",
          restarted and "resume" not in restarted[0]
          and a.spec.session_id == "", restarted)
    _forget_muse_caches()


def test_muse_file_holders_reads_real_handles():
    """file_holders asks the Windows Restart Manager who has a file open:
    this process while it holds the file, nobody once it lets go, and
    "can't tell" for a file that is not there."""
    import sys
    from app import file_holders

    if sys.platform != "win32":
        check("muse-holders: off Windows nothing can be told",
              not file_holders.available())
        return
    folder = tempfile.mkdtemp(prefix="muse-holders-", dir=SCRATCH_CWD)
    path = os.path.join(folder, ".session.lock")
    check("muse-holders: the Restart Manager is there on Windows",
          file_holders.available())
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("1")
        fh.flush()
        held = file_holders.holder_pids(path)
        check("muse-holders: an open file names this process",
              held is not None and os.getpid() in held, held)
    check("muse-holders: a closed file names nobody",
          file_holders.holder_pids(path) == set(),
          file_holders.holder_pids(path))
    check("muse-holders: a missing file can't be told",
          file_holders.holder_pids(path + ".gone") is None)


def test_muse_folder_mates_never_swap_sessions():
    """Two Muse cards started a moment apart in one folder: the faster
    muse creates its session first, so the card launched first used to
    take the other's session (closest to its launch) and each reopened
    the other's chat after a restart. A card now takes the session its
    own processes hold open (.session.lock), whatever the timing, before
    muse has even written the folder, and never one another process
    holds (a muse run outside AI Hive). With no session held by it, it
    waits _MUSE_OWNER_GRACE_S before it falls back to folder and time."""
    from PySide6.QtWidgets import QApplication
    from app import file_holders, transcripts
    from app.process_worker import AgentKind, WorkerState, build_spec
    from app.workspace_manager import WorkspaceManager

    QApplication.instance() or QApplication([])
    _forget_muse_caches()
    cwd = tempfile.mkdtemp(prefix="muse-swap-", dir=SCRATCH_CWD)
    mgr = WorkspaceManager()
    ws = mgr.create_workspace("Muse swap", cwd)
    seen, notices = {}, []
    cards = []
    for name, pid in (("S1", 4101), ("S2", 4202)):
        card = mgr.add_terminal(ws.id, build_spec(AgentKind.MUSE, name,
                                                  cwd=cwd, pty=True),
                                autostart=False)
        _recording(card, seen, notices)
        card.start()
        card.worker._set_state(WorkerState.RUNNING)
        card.worker.job_process_ids = (lambda p=pid: [p, p + 1])
        cards.append(card)
    a, b = cards
    t0 = time.time()
    a._session_started, b._session_started = t0, t0 + 0.05

    holders = {}
    real, real_available = file_holders.holder_pids, file_holders.available
    file_holders.available = lambda: True
    file_holders.holder_pids = lambda path: (
        (set(holders[path]) if holders[path] is not None else None)
        if path in holders else
        (set() if os.path.exists(path) else None))
    try:
        def held_by(sid, folder, pid):
            lock = os.path.join(str(folder), ".session.lock")
            Path(lock).write_text("", encoding="utf-8")
            holders[lock] = {pid}

        # S2's muse was faster: its session is the older one, and nearer
        # S1's launch than S1's own
        sid_b = _muse_id(t0 + 0.2)
        held_by(sid_b, _muse_session(sid_b, cwd, prompt="B task"), 4203)
        outsider = _muse_id(t0 + 0.1)
        held_by(outsider, _muse_session(outsider, cwd, prompt="Mine"), 999)
        mgr.refresh_model_effort()
        check("muse-swap: the first card never takes the faster "
              "folder-mate's session",
              a.spec.session_id == "", a.spec.session_id)
        check("muse-swap: the faster card takes its own",
              b.spec.session_id == sid_b, (b.spec.session_id, sid_b))

        # S1's session, folder made, metadata not written yet
        sid_a = _muse_id(t0 + 1.0)
        folder_a = Path(transcripts.muse_data_root(), "sessions",
                        *time.strftime("%Y/%m/%d", time.localtime(
                            transcripts.muse_id_time(sid_a))).split("/"),
                        sid_a)
        folder_a.mkdir(parents=True)
        held_by(sid_a, folder_a, 4101)
        mgr.refresh_model_effort()
        check("muse-swap: a card takes the session its process holds, "
              "before muse names the folder",
              a.spec.session_id == sid_a and b.spec.session_id == sid_b,
              (a.spec.session_id, b.spec.session_id))
        check("muse-swap: a muse outside AI Hive is never adopted",
              outsider not in (a.spec.session_id, b.spec.session_id))
        mgr.refresh_model_effort()      # the pin, read before its log
        Path(folder_a, "session.jsonl").write_text(
            json.dumps({"sequence": 3, "payload_type":
                        "runtime.session.metadata", "payload": {
                            "kind": "metadata", "record": {
                                "workspace_root": cwd}}}) + "\n",
            encoding="utf-8")
        check("muse-swap: the log muse writes after the pin is found at once",
              transcripts.muse_session_path(sid_a)
              == str(Path(folder_a, "session.jsonl")))

        # a card whose processes hold no session waits, then falls back
        c = mgr.add_terminal(ws.id, build_spec(AgentKind.MUSE, "S3",
                                               cwd=cwd, pty=True),
                             autostart=False)
        _recording(c, seen, notices)
        c.start()
        c.worker._set_state(WorkerState.RUNNING)
        c.worker.job_process_ids = lambda: [4301]
        c._session_started = time.time() - 2
        unheld = _muse_id(c._session_started + 1)
        _muse_session(unheld, cwd, prompt="No lock")
        moved = _muse_id(c._session_started + 0.7)
        moved_folder = _muse_session(moved, cwd, prompt="Owner moved")
        held_by(moved, moved_folder, 4301)
        transcripts._muse_lock_holders(str(moved_folder), moved)
        holders[os.path.join(str(moved_folder), ".session.lock")] = {777}
        mgr.refresh_model_effort()
        check("muse-swap: a remembered owner is asked again before a pin",
              c.spec.session_id != moved, c.spec.session_id)
        check("muse-swap: a session no process holds waits out the grace",
              c.spec.session_id == "", c.spec.session_id)
        c._session_started -= transcripts._MUSE_OWNER_GRACE_S
        unread = _muse_id(c._session_started + 0.5)
        unread_lock = os.path.join(
            str(_muse_session(unread, cwd, prompt="Unreadable lock")),
            ".session.lock")
        Path(unread_lock).write_text("", encoding="utf-8")
        holders[unread_lock] = None
        unheld_late = _muse_id(c._session_started + 1)
        _muse_session(unheld_late, cwd, prompt="No lock, later")
        mgr.refresh_model_effort()
        check("muse-swap: a lock that can't be read holds back any guess",
              c.spec.session_id == "", c.spec.session_id)
        old_start = c._session_started
        c._session_started = time.time() - transcripts._MUSE_UNSURE_MAX_S
        got, _path = transcripts.latest_muse_session(
            cwd, c._session_started, set(), {4301})
        check("muse-swap: ...but not past _MUSE_UNSURE_MAX_S, when a "
              "failing Restart Manager must not cost the pin",
              bool(got), got)
        c._session_started = old_start
        holders[unread_lock] = {888}            # read now: a folder-mate's
        transcripts._MUSE_UNHELD.pop(unread, None)
        mgr.refresh_model_effort()
        check("muse-swap: ...then folder and launch time pick, never a "
              "session another process holds",
              c.spec.session_id == unheld_late, c.spec.session_id)

        # a slow muse whose lock was seen free just before the grace ran
        # out: past it, that answer is asked again before any guess
        cwd2 = tempfile.mkdtemp(prefix="muse-slow-", dir=SCRATCH_CWD)
        d = mgr.add_terminal(ws.id, build_spec(AgentKind.MUSE, "S4",
                                               cwd=cwd2, pty=True),
                             autostart=False)
        _recording(d, seen, notices)
        d.start()
        d.worker._set_state(WorkerState.RUNNING)
        d.worker.job_process_ids = lambda: [4401]
        d._session_started = time.time() - 1
        slow = _muse_id(d._session_started + 0.4)
        slow_lock = os.path.join(
            str(_muse_session(slow, cwd2, prompt="Slow")), ".session.lock")
        Path(slow_lock).write_text("", encoding="utf-8")
        holders[slow_lock] = set()
        free = _muse_id(d._session_started + 0.2)
        _muse_session(free, cwd2, prompt="Closed, no lock")
        mgr.refresh_model_effort()
        holders[slow_lock] = {4401}
        # the grace ran out a second ago, after that "free" answer
        d._session_started -= transcripts._MUSE_OWNER_GRACE_S
        seen_at, answer = transcripts._MUSE_UNHELD[slow]
        transcripts._MUSE_UNHELD[slow] = (seen_at - 2, answer)
        mgr.refresh_model_effort()
        check("muse-swap: past the grace a lock seen free is asked again, "
              "so the card's own beats a guess",
              d.spec.session_id == slow, (d.spec.session_id, slow, free))

        # probes past the per-second budget wait for a later tick
        _forget_muse_caches()
        transcripts._muse_probe_spent[:] = [
            time.monotonic(), transcripts._MUSE_PROBE_BUDGET_S]
        lock = os.path.join(str(Path(slow_lock).parent), ".session.lock")
        check("muse-swap: a probe over the budget is put off",
              transcripts._muse_lock_holders(
                  str(Path(slow_lock).parent), slow)
              is transcripts._MUSE_DEFERRED)
        check("muse-swap: ...and a put-off probe never lets a card guess, "
              "however long it has waited",
              transcripts.latest_muse_session(
                  cwd2, d._session_started - 60, set(), {4402}) == ("", ""))
        transcripts._muse_probe_spent[0] -= transcripts._MUSE_PROBE_WINDOW_S
        check("muse-swap: ...and runs in the next window",
              transcripts._muse_lock_holders(
                  str(Path(lock).parent), slow) == {4401})

        # a lone card whose only lock never reads still pins past the cap
        cwd3 = tempfile.mkdtemp(prefix="muse-lone-", dir=SCRATCH_CWD)
        lone_start = time.time() - transcripts._MUSE_UNSURE_MAX_S - 1
        lone = _muse_id(lone_start + 0.5)
        lone_lock = os.path.join(
            str(_muse_session(lone, cwd3, prompt="Lone")), ".session.lock")
        Path(lone_lock).write_text("", encoding="utf-8")
        holders[lone_lock] = None
        check("muse-swap: a lone session whose lock never reads is matched "
              "by folder and time past the cap",
              transcripts.latest_muse_session(
                  cwd3, lone_start, set(), {4501})[0] == lone)
        for card in (a, b, c, d):
            card.worker._set_state(WorkerState.DEAD)
    finally:
        file_holders.holder_pids = real
        file_holders.available = real_available
        _forget_muse_caches()


def test_muse_session_reader_edges():
    """The reader takes what muse writes and nothing else: an id that is
    not a UUIDv7 has no time, a \\\\?\\ workspace root matches the plain
    folder, a session created well before the launch is never adopted, and
    a stopped card's title still comes from its session."""
    from app import transcripts

    _forget_muse_caches()
    cwd = tempfile.mkdtemp(prefix="muse-read-", dir=SCRATCH_CWD)
    check("muse-read: a UUIDv7 carries its creation time",
          abs(transcripts.muse_id_time(_muse_id(1796264850.145))
              - 1796264850.145) < 0.002)
    check("muse-read: anything else has none",
          transcripts.muse_id_time("deadbeef-0000-4000-8000-000000000000")
          == 0.0 and transcripts.muse_id_time("") == 0.0)
    check("muse-read: model ids read as names",
          transcripts.muse_model_display("muse-wonder-1.0")
          == "Muse Wonder 1.0"
          and transcripts.muse_model_display("other-model") == "other-model")
    now = time.time()
    old = _muse_id(now - 600)
    _muse_session(old, cwd, prompt="Old one")
    check("muse-read: a session from before the launch is never adopted",
          transcripts.latest_muse_session(cwd, now, set())
          == ("", ""))
    recent = _muse_id(now - 5)
    _muse_session(recent, cwd, prompt="Left by a Restart")
    check("muse-read: ...not even one from seconds before (a quick Restart)",
          transcripts.latest_muse_session(cwd, now, set()) == ("", ""))
    just = _muse_id(now - 0.3)
    _muse_session(just, cwd, prompt="Under a second old")
    check("muse-read: ...nor one from under a second before",
          transcripts.latest_muse_session(cwd, now, set()) == ("", ""))
    late = _muse_id(now - 30)
    check("muse-read: a session not on disk yet is a miss",
          transcripts.latest_muse_title(late) == "")
    _muse_session(late, cwd, prompt="Written after the miss")
    check("muse-read: the resume check never answers from that miss",
          transcripts.muse_session_exists(late))
    check("muse-read: a stopped card's title comes from its session",
          transcripts.latest_muse_title(old) == "Old one")
    check("muse-read: a launch time of zero adopts nothing",
          transcripts.latest_muse_session(cwd, 0.0) == ("", ""))
    _forget_muse_caches()


def test_muse_usage_pill():
    """Muse's pill reads `muse usage --json`: the rolling window and the
    weekly one, with their resets. An allowance muse doesn't send is no
    number at all, and no login means no pill, without running muse."""
    from PySide6.QtWidgets import QApplication
    from app import muse_usage as mu
    from app.session_store import SessionStore
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    now = time.time()
    payload = {"schemaVersion": 1, "allowance": {
        "tier": "Muse Code Everyday Usage",
        "window": {"usedPercent": 8, "resetsAtMs": int((now + 3900) * 1000)},
        "weekly": {"usedPercent": 2,
                   "resetsAtMs": int((now + 3 * 86400 + 900) * 1000)},
        "asOfMs": int(now * 1000), "source": "mint"},
        "reason": None, "hint": None}
    usage = mu.parse_usage(payload, now)
    check("muse usage: both windows are read",
          usage.ok and usage.limit.percent == 8.0
          and usage.secondary_limit.percent == 2.0
          and usage.plan == "Muse Code Everyday Usage", usage)
    check("muse usage: the rolling window reads with its reset",
          mu.format_limit(usage.limit, now).startswith(
              "Muse 8% used, resets in 1h"),
          mu.format_limit(usage.limit, now))
    check("muse usage: the weekly one says so",
          mu.format_limit(usage.secondary_limit, now).startswith(
              "7d Muse 2% used, resets in 3d"))
    empty = mu.parse_usage({"schemaVersion": 1, "allowance": None,
                            "reason": "server_sent_no_usage"}, now)
    check("muse usage: nothing used yet in a new window reads as 0%, "
          "not a failed read",
          empty.ok and empty.limit.percent == 0.0
          and empty.limit.resets_at is None
          and empty.secondary_limit is None, empty)
    other = mu.parse_usage({"schemaVersion": 1, "allowance": None,
                            "reason": "not_entitled"}, now)
    check("muse usage: any other missing allowance is no number, with "
          "muse's reason",
          not other.limits and other.error == "not_entitled")
    check("muse usage: a junk payload is no number",
          not mu.parse_usage([], now).limits
          and not mu.parse_usage({"allowance": {"window": {
              "usedPercent": "8"}}}, now).limits)

    ran = []
    real_run = mu._run_usage
    mu._run_usage = lambda *a, **k: ran.append(a) or ""
    try:
        check("muse usage: the sandbox has no Muse login",
              not os.path.isfile(mu.auth_path()), mu.auth_path())
        check("muse usage: no login reads as no-auth without running muse",
              mu.fetch().error == "no-auth" and not ran)
        from app import providers
        login = Path(tempfile.mkdtemp(prefix="muse-auth-"), "auth.json")
        login.write_text("{}", encoding="utf-8")
        launcher = Path(login.parent, "muse.cmd")
        launcher.write_text("@echo off", encoding="utf-8")
        real_resolve = providers.resolve_muse
        os.environ["MUSE_AUTH_PATH"] = str(login)
        providers.resolve_muse = lambda: str(launcher)
        try:
            check("muse usage: a poll never runs the muse.cmd launcher",
                  mu.fetch().error == "no-auth" and not ran)
        finally:
            providers.resolve_muse = real_resolve
            os.environ.pop("MUSE_AUTH_PATH", None)
    finally:
        mu._run_usage = real_run

    with tempfile.TemporaryDirectory(prefix="ai-hive-muse-usage-") as tmp:
        win = create_main_window(SessionStore(path=Path(tmp) / "s.json"))
        try:
            win.resize(2400, 900)
            win.show()
            bar = win.top_bar
            first, second = bar.muse_badge, bar.muse_secondary_badge
            win._on_muse_usage_ready(usage)
            check("muse usage: the rolling window shows on the bar",
                  first.isVisible() and first._text.startswith("Muse 8% used")
                  and "Muse (Muse Code Everyday Usage)" in first.toolTip(),
                  first._text)
            names = [a.text() for a in bar.build_tracker_menu().actions()
                     if a.text().startswith("Muse ")]
            check("muse usage: both windows can be picked in the menu",
                  names == ["Muse usage", "Muse weekly usage"], names)
            win._on_muse_usage_ready(mu.MuseUsage(error="unreadable"))
            check("muse usage: a failed poll keeps the number shown",
                  first.isVisible() and first._text.startswith("Muse 8%"))
        finally:
            win.close()
            app.processEvents()


def test_muse_quiet_window_keeps_weekly():
    """Regression: once the short window rolled over, muse sent
    server_sent_no_usage and the pill showed "Muse 0% used" with the weekly
    number gone, though the week was not at 0%. The last full reading's
    weekly window now carries over until its reset, marked with when it was
    read, per login, and the next full reading replaces it."""
    from PySide6.QtWidgets import QApplication
    from app import muse_usage as mu
    from app import providers
    from app.widgets.muse_usage_badge import MuseUsageBadge

    QApplication.instance() or QApplication([])
    now = time.time()
    home = tempfile.mkdtemp(prefix="muse-quiet-")
    other = tempfile.mkdtemp(prefix="muse-quiet-other-")

    def full(weekly_pct, at):
        return mu.parse_usage({"schemaVersion": 1, "allowance": {
            "tier": "Muse Code Everyday Usage",
            "window": {"usedPercent": 40,
                       "resetsAtMs": int((at + 3600) * 1000)},
            "weekly": {"usedPercent": weekly_pct,
                       "resetsAtMs": int((now + 2 * 86400) * 1000)}}}, at)

    quiet_payload = {"schemaVersion": 1, "allowance": None,
                     "reason": "server_sent_no_usage", "hint": "..."}
    check("muse-quiet: the cache lives in AI Hive's own folder, not Muse's",
          "AIHive" in mu.cache_path() and "muse" != os.path.basename(
              os.path.dirname(mu.cache_path())), mu.cache_path())
    seen = mu.with_memory(full(23, now - 3 * 3600), home)
    check("muse-quiet: a full reading passes through unchanged",
          seen.secondary_limit.percent == 23.0
          and seen.secondary_limit.as_of is None and not seen.quiet)
    check("muse-quiet: and is remembered on disk",
          os.path.isfile(mu.cache_path()))
    quiet = mu.with_memory(mu.parse_usage(quiet_payload, now), home)
    check("muse-quiet: a quiet reply keeps the short window at 0%",
          quiet.ok and quiet.quiet and quiet.limit.percent == 0.0
          and quiet.limit.resets_at is None, quiet)
    weekly = quiet.secondary_limit
    check("muse-quiet: and gets the remembered weekly window back, with "
          "its reset and when it was read",
          weekly is not None and weekly.percent == 23.0
          and weekly.kind == "weekly"
          and abs(weekly.resets_at - (now + 2 * 86400)) < 1
          and abs(weekly.as_of - (now - 3 * 3600)) < 1
          and quiet.plan == "Muse Code Everyday Usage", quiet)
    check("muse-quiet: another login never borrows it",
          mu.with_memory(mu.parse_usage(quiet_payload, now),
                         other).secondary_limit is None)
    later = mu.with_memory(mu.parse_usage(quiet_payload, now + 3 * 86400),
                           home)
    check("muse-quiet: past the weekly reset there is no weekly number, "
          "not an old one",
          later.secondary_limit is None and later.limit.percent == 0.0)
    mu.with_memory(full(31, now - 60), home)
    check("muse-quiet: a newer full reading (use anywhere) replaces it",
          mu.with_memory(mu.parse_usage(quiet_payload, now),
                         home).secondary_limit.percent == 31.0)
    mu.with_memory(full(12, now - 7200), home)
    check("muse-quiet: an older reading landing late never replaces a "
          "newer one",
          mu.with_memory(mu.parse_usage(quiet_payload, now),
                         home).secondary_limit.percent == 31.0)
    from app import accounts
    check("muse-quiet: the Accounts dialog marks the carried number",
          accounts.usage_text(mu.with_memory(
              mu.parse_usage(quiet_payload, now), home))
          .endswith("7d 31% last known"))
    os.environ["MUSE_AUTH_PATH"] = str(Path(other, "elsewhere.json"))
    try:
        check("muse-quiet: MUSE_AUTH_PATH, which muse-bin ignores, does "
              "not move the cache key",
              mu.with_memory(mu.parse_usage(quiet_payload, now),
                             home).secondary_limit.percent == 31.0)
    finally:
        os.environ.pop("MUSE_AUTH_PATH", None)
    # a week that ended a minute ago, and a quiet poll that began before
    edge = tempfile.mkdtemp(prefix="muse-quiet-edge-")
    mu.with_memory(mu.parse_usage({"schemaVersion": 1, "allowance": {
        "weekly": {"usedPercent": 70,
                   "resetsAtMs": int((now - 60) * 1000)}}}, now - 86400),
        edge)
    stale = mu.with_memory(mu.parse_usage(quiet_payload, now - 120), edge)
    check("muse-quiet: the weekly reset is judged when the poll ends, not "
          "when it began",
          stale.secondary_limit is None, stale)
    no_reset = mu.parse_usage({"schemaVersion": 1, "allowance": {
        "window": {"usedPercent": 50},
        "weekly": {"usedPercent": 80}}}, now - 30)
    mu.with_memory(no_reset, home)
    check("muse-quiet: a newer weekly number with no reset clears the "
          "older one instead of letting it come back",
          mu.with_memory(mu.parse_usage(quiet_payload, now + 1),
                         home).secondary_limit is None)
    mu.with_memory(full(12, now - 7200), home)
    check("muse-quiet: ...and an older reading landing after that clear "
          "can't bring a number back",
          mu.with_memory(mu.parse_usage(quiet_payload, now + 1),
                         home).secondary_limit is None)
    huge = tempfile.mkdtemp(prefix="muse-quiet-huge-")
    with open(mu.cache_path(), encoding="utf-8") as fh:
        cache = json.load(fh)
    cache[mu._cache_key(huge)] = {"percent": 5, "resets_at": 1e308,
                                  "at": now - 60, "plan": ""}
    with open(mu.cache_path(), "w", encoding="utf-8") as fh:
        json.dump(cache, fh)
    check("muse-quiet: a cached reset no clock can show is a miss",
          mu.with_memory(mu.parse_usage(quiet_payload, now),
                         huge).secondary_limit is None)
    mu.with_memory(full(31, now - 10), home)
    errored = mu.with_memory(mu.MuseUsage(fetched_at=now, error="unreadable"),
                             home)
    check("muse-quiet: a failed read gets no weekly number",
          not errored.limits and errored.error == "unreadable")

    # the real fetch path: a quiet `muse usage --json` through fetch()
    login = Path(home, "muse", "auth.json")
    login.parent.mkdir(parents=True, exist_ok=True)
    login.write_text("{}", encoding="utf-8")
    exe = Path(home, "muse-bin-1.4.25-R1.exe")
    exe.write_bytes(b"")
    real_run, real_resolve = mu._run_usage, providers.resolve_muse
    mu._run_usage = lambda *a, **k: json.dumps(quiet_payload)
    providers.resolve_muse = lambda: str(exe)
    try:
        got = mu.fetch(config_home=home)
        check("muse-quiet: fetch() carries the weekly window over",
              got.secondary_limit is not None
              and got.secondary_limit.percent == 31.0, got)
    finally:
        mu._run_usage, providers.resolve_muse = real_run, real_resolve

    first, second = MuseUsageBadge(), MuseUsageBadge(secondary=True)
    for badge in (first, second):
        badge.set_usage(quiet)
    check("muse-quiet: the weekly pill shows the remembered number",
          second.has_content() and second._text.startswith("7d Muse 23%"),
          second._text)
    check("muse-quiet: its tooltip says when that number was read",
          "Read at " in second.toolTip()
          and "first prompt in a new window" in second.toolTip(),
          second.toolTip())
    check("muse-quiet: the short window's tooltip says nothing is used yet",
          "Nothing used in this window yet" in first.toolTip(),
          first.toolTip())

    with open(mu.cache_path(), "w", encoding="utf-8") as fh:
        fh.write("{not json")
    junk = mu.with_memory(mu.parse_usage(quiet_payload, now), home)
    check("muse-quiet: a damaged cache is no weekly number, not a crash",
          junk.ok and junk.secondary_limit is None)
    mu.with_memory(full(5, now), home)
    check("muse-quiet: the next full reading rewrites a damaged cache",
          mu.with_memory(mu.parse_usage(quiet_payload, now),
                         home).secondary_limit.percent == 5.0)
    for badge in (first, second):
        badge.deleteLater()



def test_muse_program_path_with_spaces():
    """A default Muse card has no flags, so its argv is the program alone.
    winpty splits a bare string at spaces, so a program path in a profile
    folder with a space in its name must reach it as a list."""
    from app import pty_worker

    folder = Path(tempfile.mkdtemp(prefix="muse spaced ", dir=SCRATCH_CWD))
    exe = folder / "muse-bin-1.4.25-R1.exe"
    exe.write_bytes(b"")
    check("muse: a lone program path reaches winpty whole",
          pty_worker.spawn_command([str(exe)]) == [str(exe)])
    check("muse: a program with flags is a list as before",
          pty_worker.spawn_command([str(exe), "--model", "m"])
          == [str(exe), "--model", "m"])
    check("muse: a lone command line that is no file stays a string",
          pty_worker.spawn_command(["cmd /c echo"]) == "cmd /c echo")
