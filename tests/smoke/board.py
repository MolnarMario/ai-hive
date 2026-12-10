"""The shared coordination board: activity-log rotation into the archive and
the roster's task column."""

import os
import re
import shutil
import tempfile
from pathlib import Path

from .harness import SCRATCH_CWD, check


def _project(folder) -> str:
    """A project folder for a board: WorkspaceBoard.ensure() never creates
    the project folder itself, only `.aihive` inside it."""
    os.makedirs(folder, exist_ok=True)
    return str(folder)


def _entries(path) -> list[str]:
    """The top-level log entries in a board or archive file, decoded strictly
    so a file that isn't valid UTF-8 fails the test."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    return [ln for ln in text.splitlines() if ln.startswith("- ")]


def _line_count(*paths) -> int:
    n = 0
    for p in paths:
        if os.path.isfile(p):
            n += len(Path(p).read_text(encoding="utf-8").splitlines())
    return n


def _message(entry: str) -> str:
    # "- [Agent 2] 2026-10-02 20:30 note 003" -> "note 003"
    return re.sub(r"^- \[[^\]]*\] \S+ \S+ ", "", entry)


def test_board_rotation():
    """board.md keeps the newest LOG_KEEP activity entries and moves older
    ones to board-archive.md. The archive is append-only and written first,
    so across the two files every entry exists exactly once and in order: a
    rotation never loses one or duplicates one, even when a write fails."""
    from PySide6.QtWidgets import QApplication
    from app import coordination as co
    from app.orchestrator_bridge import OrchestratorBridge
    from app.workspace_manager import WorkspaceManager

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-board-"))
    keep = co.LOG_KEEP

    def note(i):
        return f"note {i:03d}"

    # --- fills up, then rotates one entry per append ---
    board = co.WorkspaceBoard(_project(tmp / "ws"))
    board.append_activity("A1", "mojibake \udc81 survives the archive")
    for i in range(1, keep):
        board.append_activity("A1", note(i))
    check("board-rotate: no archive while the log fits in LOG_KEEP",
          not os.path.exists(board.archive_path)
          and len(_entries(board.path)) == keep)
    board.update_roster([{"name": "A1", "role": "", "provider": "claude",
                          "model": "", "status": "idle", "task": "keep me"}])
    board.append_activity("A1", note(keep))
    on_board, archived = _entries(board.path), _entries(board.archive_path)
    check("board-rotate: the board keeps the newest LOG_KEEP entries",
          len(on_board) == keep and _message(on_board[0]) == note(1)
          and _message(on_board[-1]) == note(keep),
          (len(on_board), on_board[:1], on_board[-1:]))
    check("board-rotate: the oldest entry moves to the archive",
          len(archived) == 1 and "mojibake" in archived[0], archived)
    body = Path(board.path).read_text(encoding="utf-8")
    check("board-rotate: the roster survives a rotation",
          "keep me" in body and body.count(co.ROSTER_BEGIN) == 1)
    check("board-rotate: the board points at the archive",
          body.count(co.ARCHIVE_NOTE) == 1)
    check("board-rotate: the archive starts with its header",
          Path(board.archive_path).read_text(encoding="utf-8")
          .startswith(co.ARCHIVE_HEADER))

    # --- many more appends: append-only, nothing lost, nothing doubled ---
    total = keep * 3 + 7
    prefix_kept, plus_one = True, True
    for i in range(keep + 1, total):
        before = Path(board.archive_path).read_bytes()
        lines = _line_count(board.path, board.archive_path)
        board.append_activity("A1", note(i))
        prefix_kept &= Path(board.archive_path).read_bytes().startswith(before)
        plus_one &= (_line_count(board.path, board.archive_path) == lines + 1)
    check("board-rotate: the archive is append-only", prefix_kept)
    check("board-rotate: each append adds exactly one line across both files",
          plus_one)
    every = [_message(e) for e in
             _entries(board.archive_path) + _entries(board.path)]
    check("board-rotate: every entry is in exactly one file, in order",
          every[1:] == [note(i) for i in range(1, total)]
          and "mojibake" in every[0], (len(every), every[:3], every[-3:]))
    body = Path(board.path).read_text(encoding="utf-8")
    check("board-rotate: the board stays at LOG_KEEP entries",
          len(_entries(board.path)) == keep)
    check("board-rotate: the archive note is added once, not per rotation",
          body.count(co.ARCHIVE_NOTE) == 1
          and Path(board.archive_path).read_text(encoding="utf-8")
          .count(co.ARCHIVE_HEADER) == 1)
    check("board-rotate: read_log_tail still returns the newest entries",
          [_message(e) for e in board.read_log_tail(2)]
          == [note(total - 2), note(total - 1)], board.read_log_tail(2))

    # --- a board from before rotation: cut down on its next append ---
    legacy = co.WorkspaceBoard(_project(tmp / "legacy"))
    os.makedirs(legacy.dir)
    old = (["- [Agent 2] 2026-07-06 11:42 old 000",
            "  written by hand, continued on a second line",
            "  - and a nested bullet"]
           + [f"- [Agent 2] 2026-07-06 11:43 old {i:03d}"
              for i in range(1, 261)])
    preamble = "## Activity log\n\n_Agents append their activity below._\n"
    original = ("# AI Hive: workspace coordination board\n\n"
                f"{co.ROSTER_BEGIN}\n{co.ROSTER_END}\n\n"
                + preamble + "\n".join(old) + "\n")
    Path(legacy.path).write_text(original, encoding="utf-8")
    lines = _line_count(legacy.path)
    legacy.append_activity("A1", "first note after the upgrade")
    on_board = _entries(legacy.path)
    archive_text = Path(legacy.archive_path).read_text(encoding="utf-8")
    body = Path(legacy.path).read_text(encoding="utf-8")
    check("board-rotate: a legacy board is cut to LOG_KEEP on its next append",
          len(on_board) == keep
          and _message(on_board[-1]) == "first note after the upgrade"
          and _message(on_board[0]) == f"old {261 - keep + 1:03d}",
          (len(on_board), on_board[:1]))
    check("board-rotate: a multi-line entry moves whole",
          "\n".join(old[:4]) in archive_text
          and "written by hand" not in body and "nested bullet" not in body)
    check("board-rotate: the legacy preamble stays and gains the archive note",
          preamble + co.ARCHIVE_NOTE + "\n- " in body, body[:400])
    header_lines = len(co.ARCHIVE_HEADER.splitlines())
    check("board-rotate: the first rotation's note says to read the archive "
          "only if needed", "only if you need history" in body, body[:400])
    check("board-rotate: legacy line count is conserved",
          _line_count(legacy.path, legacy.archive_path)
          == lines + 1 + 1 + header_lines,   # the entry, the note, the header
          (_line_count(legacy.path, legacy.archive_path), lines))

    scaffolded = co.WorkspaceBoard(_project(tmp / "scaffold"))
    scaffolded.ensure()
    check("board-rotate: a new board says to read the archive only if needed",
          "only if you need history"
          in Path(scaffolded.path).read_text(encoding="utf-8"))

    # --- an archive that can't be written skips the rotation, not the note ---
    blocked = co.WorkspaceBoard(_project(tmp / "blocked"))
    for i in range(keep):
        blocked.append_activity("A1", note(i))
    os.makedirs(blocked.archive_path)   # a folder where the file should go
    ok = blocked.append_activity("A1", "still logged")
    on_board = _entries(blocked.path)
    check("board-rotate: an unwritable archive keeps every entry on the board",
          ok and len(on_board) == keep + 1
          and _message(on_board[-1]) == "still logged", (ok, len(on_board)))

    # --- a board write that fails after the archive append rolls it back ---
    rb = co.WorkspaceBoard(_project(tmp / "rollback"))
    for i in range(keep):
        rb.append_activity("A1", note(i))
    board_bytes = Path(rb.path).read_bytes()
    rb._write = lambda text: False      # board.md locked by another process
    ok = rb.append_activity("A1", "board was locked")
    check("board-rotate: a failed board write reports failure", ok is False)
    check("board-rotate: a failed first rotation leaves no archive entries",
          _entries(rb.archive_path) == []
          and Path(rb.path).read_bytes() == board_bytes)
    del rb._write
    rb.append_activity("A1", note(keep))
    archive_bytes = Path(rb.archive_path).read_bytes()
    board_bytes = Path(rb.path).read_bytes()
    check("board-rotate: the archive header survives a rolled-back first try",
          Path(rb.archive_path).read_text(encoding="utf-8")
          .startswith(co.ARCHIVE_HEADER)
          and [_message(e) for e in _entries(rb.archive_path)] == [note(0)])
    rb._write = lambda text: False
    rb.append_activity("A1", "board was locked again")
    check("board-rotate: a failed board write truncates the archive back",
          Path(rb.archive_path).read_bytes() == archive_bytes
          and Path(rb.path).read_bytes() == board_bytes)
    del rb._write

    # --- the log_activity tool rotates through the same serialized append ---
    mgr = WorkspaceManager()
    ws = mgr.create_workspace("Rotate", project_path=_project(tmp / "bridge"))
    bridge = OrchestratorBridge(mgr, str(tmp / "appdata"),
                                active_ws=lambda: ws.id)
    for i in range(keep + 2):
        bridge._dispatch("log_activity", {"agent": "B1", "message": note(i)},
                         ws=ws.id)
    check("board-rotate: log_activity rotates the board",
          len(_entries(ws.board.path)) == keep
          and [_message(e) for e in _entries(ws.board.archive_path)]
          == [note(0), note(1)])
    check("board-rotate: the archive lives next to board.md",
          os.path.dirname(ws.board.archive_path) == ws.board.dir)
    mgr.remove_workspace(ws.id)

    shutil.rmtree(tmp, ignore_errors=True)


def test_board_pipe_rejects_bad_frames():
    """The board pipe runs on the GUI thread, so a line over
    _MAX_REQUEST_BYTES is dropped unread (never handed to json.loads) and
    its connection aborted, the same as an oversized fragment. Valid JSON in
    the wrong shape (not an object, a non-string op or ws, non-object args)
    gets a `bad_args` reply instead of an exception in the slot. A normal
    log_activity still lands on its own workspace's board."""
    import json
    from PySide6.QtWidgets import QApplication
    from app import orchestrator_bridge as ob
    from app.workspace_manager import WorkspaceManager

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-pipe-"))

    class _Bytes:
        def __init__(self, data):
            self._data = data

        def data(self):
            return self._data

    class FakeSock:
        def __init__(self):
            self.inbox = b""
            self.sent = b""
            self.aborted = False

        def readAll(self):
            data, self.inbox = self.inbox, b""
            return _Bytes(data)

        def write(self, data):
            self.sent += data

        def flush(self):
            pass

        def abort(self):
            self.aborted = True

        def replies(self):
            return [json.loads(ln) for ln in self.sent.splitlines() if ln]

    mgr = WorkspaceManager()
    ws_a = mgr.create_workspace("PipeA", project_path=_project(tmp / "a"))
    ws_b = mgr.create_workspace("PipeB", project_path=_project(tmp / "b"))
    bridge = ob.OrchestratorBridge(mgr, str(tmp / "appdata"),
                                   active_ws=lambda: ws_a.id)

    def feed(raw: bytes) -> FakeSock:
        sock = FakeSock()
        bridge._buffers[sock] = bytearray()
        sock.inbox = raw
        bridge._on_ready(sock)
        return sock

    decoded = []
    real_loads = ob.json.loads

    def counting_loads(s, *a, **kw):
        decoded.append(len(s))
        return real_loads(s, *a, **kw)

    ob.json.loads = counting_loads
    try:
        big = (b'{"id": 1, "op": "log_activity", "args": {"message": "'
               + b"x" * (ob._MAX_REQUEST_BYTES + 10) + b'"}}\n'
               + b'{"id": 2, "op": "nope"}\n')
        sock = feed(big)
        check("board pipe: an oversized complete line is never decoded",
              decoded == [], decoded)
        check("board pipe: ...its connection is aborted and forgotten, "
              "with no reply and nothing after it handled",
              sock.aborted and sock not in bridge._buffers
              and sock.sent == b"", (sock.aborted, sock.sent[:80]))

        sock = feed(b"x" * (ob._MAX_REQUEST_BYTES + 10))
        check("board pipe: an oversized fragment is still dropped unread",
              sock.aborted and decoded == [], decoded)
    finally:
        ob.json.loads = real_loads

    for raw, what in ((b'[]', "a JSON array"), (b'"x"', "a JSON string"),
                      (b'1', "a JSON number"),
                      (b'{"id": 7, "op": "log_activity", "args": "hi"}',
                       "string args"),
                      (b'{"id": 8, "op": "log_activity", "args": []}',
                       "array args"),
                      (b'{"id": 9, "op": 3}', "a non-string op"),
                      (b'{"id": 10, "op": "log_activity", "ws": ["a"], '
                       b'"args": {"message": "m"}}', "a non-string ws"),
                      (b'{"id": 11, "op": "log_activity", '
                       b'"args": {"message": 5}}', "a non-string message"),
                      (b'{"id": 12, "op": "log_activity", "ws": null, '
                       b'"args": {"message": "m"}}',
                       "a null ws (never the active board)"),
                      (b'{"id": 13, "op": "log_activity", "args": null}',
                       "null args"),
                      (b'{"id": 14, "op": "log_activity", '
                       b'"args": {"agent": false, "message": "m"}}',
                       "a false agent name (never the default name)"),
                      (b'{"id": 15, "op": "log_activity", '
                       b'"args": {"name": 0, "message": "m"}}',
                       "a zero legacy name")):
        sock = feed(raw + b"\n")
        rs = sock.replies()
        check(f"board pipe: {what} gets a bad_args reply",
              len(rs) == 1 and rs[0].get("ok") is False
              and rs[0]["error"]["code"] == "bad_args"
              and not sock.aborted, rs)
    check("board pipe: a reply keeps the request id when there is one",
          feed(b'{"id": 7, "op": "log_activity", "args": "hi"}\n')
          .replies()[0].get("id") == 7)
    check("board pipe: nothing malformed reached a board",
          not any("m" == _message(e) for e in _entries(ws_a.board.path)))

    sock = feed(json.dumps({"id": 3, "op": "log_activity", "ws": ws_b.id,
                            "args": {"agent": "P1", "message": "to b"}})
                .encode() + b"\n"
                + json.dumps({"id": 4, "op": "log_activity",
                              "args": {"agent": "P1", "message": "to a"}})
                .encode() + b"\n")
    rs = sock.replies()
    check("board pipe: well-formed log_activity calls are answered ok",
          [(r["id"], r["ok"]) for r in rs] == [(3, True), (4, True)], rs)
    check("board pipe: a note lands on its bound workspace's board",
          [_message(e) for e in _entries(ws_b.board.path)] == ["to b"],
          _entries(ws_b.board.path))
    check("board pipe: a legacy note (no ws) lands on the active board",
          [_message(e) for e in _entries(ws_a.board.path)] == ["to a"],
          _entries(ws_a.board.path))

    mgr.remove_workspace(ws_a.id)
    mgr.remove_workspace(ws_b.id)
    shutil.rmtree(tmp, ignore_errors=True)


def test_board_roster_task():
    """The roster's task column shows what the card header shows: the live AI
    title, else the assigned task (it read "-" for almost every agent). A
    title change rewrites the roster without marking the session dirty,
    since the title is transient. A multi-line task stays on its table row.
    A recompute that changes nothing does not rewrite board.md."""
    from PySide6.QtWidgets import QApplication
    from app.process_worker import AgentKind, build_spec
    from app.workspace_manager import WorkspaceManager

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-roster-"))
    mgr = WorkspaceManager()
    ws = mgr.create_workspace("Roster", project_path=str(tmp))
    a = mgr.add_terminal(ws.id, build_spec(AgentKind.CLAUDE, "Agent 1",
                                           cwd=SCRATCH_CWD), autostart=False)

    def task_cell():
        text = Path(ws.board.path).read_text(encoding="utf-8")
        row = next((ln for ln in text.splitlines()
                    if ln.startswith("| Agent 1 |")), "")
        return row.rstrip(" |").rsplit("|", 1)[-1].strip()

    check("roster: no task and no title renders as -", task_cell() == "-",
          task_cell())
    a.set_task("Fix the parser")
    check("roster: with no AI title, the assigned task shows",
          a.roster_row()["task"] == "Fix the parser"
          and task_cell() == "Fix the parser", task_cell())
    dirty = []
    mgr.dirty.connect(lambda: dirty.append(1))
    a.set_ai_title("Recolor the badge")
    check("roster: the live AI title wins over an assigned task, like the card",
          a.roster_row()["task"] == "Recolor the badge" == a.summary())
    check("roster: a title change rewrites the board roster",
          task_cell() == "Recolor the badge", task_cell())
    check("roster: a title change never marks the session dirty", not dirty)
    a.set_task("")
    check("roster: clearing the task keeps the AI title",
          task_cell() == "Recolor the badge", task_cell())
    a.set_ai_title("")
    check("roster: no title and no task renders as - again",
          task_cell() == "-", task_cell())
    a.set_task("step one\nstep two | three")
    check("roster: a multi-line task stays on one table row",
          task_cell() == "step one step two / three", task_cell())

    # every status and title tick recomputes the roster; only a change writes
    writes = []
    real_write = ws.board._write
    ws.board._write = lambda text: writes.append(1) or real_write(text)
    mgr._recompute(ws.id)
    check("roster: a recompute that changes no row does not rewrite the board",
          writes == [], len(writes))
    a.set_ai_title("Tidy the parser")
    check("roster: a row change rewrites the board once",
          len(writes) == 1 and task_cell() == "Tidy the parser",
          (len(writes), task_cell()))
    del ws.board._write

    for agent in mgr.all_agents():
        agent.dispose()
    mgr.remove_workspace(ws.id)
    shutil.rmtree(tmp, ignore_errors=True)


def test_activity_panel_task_matches_board():
    """The Activity panel's task box shows the board's task: Claude's
    conversation title, read-only. It showed only the typed task, which
    nothing but the removed Assign button filled, so every box sat empty
    while the board listed each agent's task. An agent with no title still
    takes a typed task, and losing focus on a title never stores the title
    as a typed task."""
    from PySide6.QtWidgets import QApplication
    from app.process_worker import AgentKind, build_spec
    from app.widgets.activity_panel import ActivityPanel
    from app.workspace_manager import WorkspaceManager

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-panel-task-"))
    mgr = WorkspaceManager()
    ws = mgr.create_workspace("Panel", project_path=str(tmp))
    a = mgr.add_terminal(ws.id, build_spec(AgentKind.CLAUDE, "Agent 1",
                                           cwd=SCRATCH_CWD), autostart=False)
    panel = ActivityPanel()
    edits = []
    panel.taskEdited.connect(lambda aid, text: edits.append((aid, text)))
    panel.set_workspace(ws)
    box = panel._items[a.id].task_edit

    check("panel task: no title and no task leaves the box empty, editable",
          box.text() == "" and not box.isReadOnly(), box.text())
    a.set_ai_title("Recolor the badge")
    panel.refresh(ws)
    check("panel task: the conversation title shows, as on the board",
          box.text() == "Recolor the badge" == a.roster_row()["task"],
          box.text())
    check("panel task: a title is read-only", box.isReadOnly())
    box.editingFinished.emit()
    check("panel task: leaving a title box stores no typed task",
          edits == [] and a.current_task == "", (edits, a.current_task))

    a.set_ai_title("")
    panel.refresh(ws)
    check("panel task: with the title gone the box takes typing again",
          not box.isReadOnly() and box.text() == "", box.text())
    box.setText("Fix the parser")
    box.editingFinished.emit()
    check("panel task: a typed task reaches the panel's signal",
          edits == [(a.id, "Fix the parser")], edits)

    # a title arriving while the user types must not wipe or lock their text
    box.hasFocus = lambda: True
    box.setText("half typed")
    a.set_ai_title("A late title")
    panel.refresh(ws)
    check("panel task: a title arriving mid-typing keeps the user's text",
          box.text() == "half typed" and not box.isReadOnly(), box.text())
    box.hasFocus = lambda: False
    panel.refresh(ws)
    check("panel task: ...and shows once the user leaves the box",
          box.text() == "A late title" and box.isReadOnly(), box.text())

    panel.deleteLater()
    for agent in mgr.all_agents():
        agent.dispose()
    mgr.remove_workspace(ws.id)
    shutil.rmtree(tmp, ignore_errors=True)


def test_board_survives_hand_edits():
    """An agent that edits board.md by hand can remove the roster markers or
    the log heading. The next roster update or append must keep every line
    it finds. Both used to rebuild the scaffold and drop the whole log."""
    from app import coordination as co

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-boardedit-"))
    title = "# AI Hive: workspace coordination board"
    rows = [{"name": "A1", "role": "", "provider": "claude", "model": "",
             "status": "idle", "task": "roster is back"}]

    # --- roster markers removed, five entries in the log ---
    board = co.WorkspaceBoard(_project(tmp / "nomarkers"))
    os.makedirs(board.dir)
    entries = [f"- [Agent 2] 2026-10-01 10:0{i} kept entry {i}"
               for i in range(5)]
    Path(board.path).write_text(
        f"{title}\n\n## Agents\n\nan agent's own note\n\n## Activity log\n\n"
        + "\n".join(entries) + "\n", encoding="utf-8")
    board.update_roster(rows)
    body = Path(board.path).read_text(encoding="utf-8")
    check("board-edit: a roster update keeps every entry when the markers "
          "are gone", all(e in body for e in entries)
          and "an agent's own note" in body, body)
    check("board-edit: ...and puts the roster back once, under the title",
          body.startswith(title + "\n\n" + co.ROSTER_BEGIN)
          and body.count(co.ROSTER_BEGIN) == 1
          and body.count(co.ROSTER_END) == 1 and "roster is back" in body,
          body[:300])
    board.append_activity("A1", "after the repair")
    check("board-edit: the repaired board still takes appends",
          _entries(board.path)[:5] == entries
          and _message(_entries(board.path)[-1]) == "after the repair")

    # --- a lone marker left behind does not pair with the new roster ---
    lone = co.WorkspaceBoard(_project(tmp / "lone"))
    os.makedirs(lone.dir)
    Path(lone.path).write_text(
        f"{title}\n\n## Activity log\n\n{entries[0]}\n{co.ROSTER_END}\n"
        f"{entries[1]}\n", encoding="utf-8")
    lone.update_roster(rows)
    lone.update_roster(rows)
    body = Path(lone.path).read_text(encoding="utf-8")
    check("board-edit: a lone marker is replaced, not paired",
          body.count(co.ROSTER_BEGIN) == 1 and body.count(co.ROSTER_END) == 1
          and entries[0] in body and entries[1] in body
          and body.index(co.ROSTER_END) < body.index(co.LOG_HEADER), body)

    # --- the log heading removed: a fresh one goes at the end ---
    nohead = co.WorkspaceBoard(_project(tmp / "noheading"))
    os.makedirs(nohead.dir)
    original = (f"{title}\n\n{co.ROSTER_BEGIN}\n## Agents\n{co.ROSTER_END}\n\n"
                "notes an agent wrote by hand\n"
                "- [Agent 3] 2026-10-01 09:00 an entry under no heading\n")
    Path(nohead.path).write_text(original, encoding="utf-8")
    nohead.append_activity("A1", "after the heading was lost")
    body = Path(nohead.path).read_text(encoding="utf-8")
    check("board-edit: an append keeps a board that lost its log heading",
          body.startswith(original), body)
    tail = body[len(original):]
    check("board-edit: ...and adds a fresh heading, then the entry",
          tail.startswith("\n" + co.LOG_HEADER + "\n- [A1] ")
          and tail.rstrip("\n").endswith("after the heading was lost"), tail)

    shutil.rmtree(tmp, ignore_errors=True)


def test_board_never_creates_the_project_folder():
    """ensure() on a missing project folder returns False and creates
    nothing: a makedirs there brought a renamed or unmounted folder back as
    an empty one, and agents started in it. A present folder gets only its
    `.aihive`, and the lane index and notices never create the folder
    either."""
    from app import coordination as co
    from app import session_hook

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-board-missing-"))
    gone = tmp / "renamed-away"
    board = co.WorkspaceBoard(str(gone))
    check("board-missing: ensure() on a missing project folder is False",
          board.ensure() is False)
    check("board-missing: ...and creates nothing", not gone.exists())
    check("board-missing: the roster write fails rather than recreate it",
          board.update_roster([]) is False and not gone.exists())
    check("board-missing: so does an activity line",
          not board.append_activity("A1", "hello") and not gone.exists())
    for what, write in (
            ("lanes index", lambda: session_hook.write_lanes_index(
                os.path.join(board.dir, "lanes.json"), {"enabled": True})),
            ("lane notice", lambda: session_hook.append_notice(
                os.path.join(board.dir, "notices", "u.jsonl"), "k", "t"))):
        try:
            write()
            raised = False
        except OSError:
            raised = True
        check(f"board-missing: a {what} write raises OSError and creates "
              f"nothing", raised and not gone.exists())
    gone.mkdir()
    Path(board.dir).write_text("not a folder")
    check("board-missing: a file where .aihive goes fails ensure()",
          board.ensure() is False)
    os.remove(board.dir)
    check("board-missing: once the folder is back ensure() makes .aihive",
          board.ensure() and os.path.isfile(board.path))
    session_hook.append_notice(os.path.join(board.dir, "notices", "u.jsonl"),
                               "k", "t")
    check("board-missing: ...and a notice gets its folder inside it",
          os.path.isfile(os.path.join(board.dir, "notices", "u.jsonl")))
    # a project folder that denies creating entries: mkdir raises
    # PermissionError there even when .aihive already exists
    real_mkdir = co.os.mkdir

    def denied(*_a, **_k):
        raise PermissionError(13, "Access is denied")
    co.os.mkdir = denied
    try:
        reused = board.ensure()
    finally:
        co.os.mkdir = real_mkdir
    check("board-missing: an existing .aihive is reused where the project "
          "folder denies creating entries", reused is True)
    shutil.rmtree(tmp, ignore_errors=True)


def test_log_activity_is_scoped_to_the_workspace():
    """log_activity, the only agent-to-GUI operation, lands on the caller's
    own workspace board and never another's; the removed orchestration ops
    are unknown; an activity line never disturbs the roster; and each
    workspace's mcp config binds AIHIVE_WS. Lone surrogates (JSON from an
    MCP call can carry them) are stripped from a task, and the roster write
    stays strict UTF-8: one such task crashed the app at startup."""
    import json
    from PySide6.QtWidgets import QApplication

    from app import coordination
    from app.orchestrator_bridge import OrchestratorBridge, _RpcError
    from app.process_worker import AgentKind, build_spec
    from app.workspace_manager import WorkspaceManager

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-board-scope-"))
    (tmp / "a").mkdir()
    (tmp / "d").mkdir()       # the board never creates the folder
    mgr = WorkspaceManager()
    ws_a = mgr.create_workspace("ScopeA", project_path=str(tmp / "a"))
    ws_d = mgr.create_workspace("ScopeD", project_path=str(tmp / "d"))
    bridge = OrchestratorBridge(mgr, str(tmp), active_ws=lambda: ws_a.id)
    logged = bridge._dispatch(
        "log_activity", {"agent": "Docs Writer", "message": "wrote the docs"},
        ws=ws_a.id)
    check("board: log_activity binds to the caller's workspace",
          logged.get("logged") is True
          and logged.get("workspace_id") == ws_a.id, logged)
    check("board: log_activity entry lands on the board",
          any("wrote the docs" in t for t in ws_a.board.read_log_tail()))
    bridge._dispatch("log_activity", {"agent": "X", "message": "note for D"},
                     ws=ws_d.id)
    check("board: a note lands only on its own workspace board",
          not any("note for D" in t for t in ws_a.board.read_log_tail())
          and any("note for D" in t for t in ws_d.board.read_log_tail()))
    try:
        bridge._dispatch("spawn_agent", {"task": "x"}, ws=ws_a.id)
        unknown_ok = False
    except _RpcError as e:
        unknown_ok = e.code == "bad_args"
    check("board: removed orchestration ops are unknown", unknown_ok)

    ws_a.board.update_roster([{"name": "A1", "role": "", "provider":
                               "claude", "model": "", "status": "idle",
                               "task": "keep me"}])
    ws_a.board.append_activity("A1", "another line")
    body = Path(ws_a.board.path).read_text(encoding="utf-8")
    check("board: roster survives an activity append",
          "keep me" in body and body.count("AIHIVE:ROSTER:BEGIN") == 1
          and "another line" in body)

    bridge.pipe_name = "test-pipe"
    cfg = json.loads(Path(bridge.mcp_config_path_for(ws_a.id)).read_text(
        encoding="utf-8"))
    env = cfg["mcpServers"]["aihive"]["env"]
    check("board: mcp config binds AIHIVE_WS to the workspace",
          env.get("AIHIVE_WS") == ws_a.id
          and env.get("AIHIVE_PIPE") == "test-pipe", env)

    bad = "reconcile the docs \udc81 with reality"
    a1 = mgr.add_terminal(ws_a.id, build_spec(AgentKind.CMD, "Agent 1",
                                              cwd=str(tmp)), autostart=False)
    a1.set_task(bad)
    check("mojibake: set_task strips lone surrogates",
          "\udc81" not in a1.current_task
          and a1.current_task.startswith("reconcile"), ascii(a1.current_task))
    board = coordination.WorkspaceBoard(str(tmp / "d"))
    ok = board.update_roster([{"name": "X", "role": "", "provider": "claude",
                               "model": "", "status": "idle", "task": bad}])
    body = Path(board.path).read_text(encoding="utf-8")   # strict decode
    check("mojibake: the roster write survives surrogates, strict UTF-8",
          ok and "| X |" in body)
    for a in mgr.all_agents():
        a.dispose()
    shutil.rmtree(tmp, ignore_errors=True)


def test_bridge_files_follow_the_store():
    """The board bridge keeps orchestrator.json and the agents' mcp configs
    next to the session file. It used to find its folder through
    QStandardPaths, which on Windows ignores the suite's sandbox APPDATA, so
    every test window purged the RUNNING app's mcp folder and each live agent
    failed its next /clear with "MCP config file not found"."""
    from PySide6.QtCore import QEventLoop, QStandardPaths, QTimer
    from PySide6.QtWidgets import QApplication
    from app.session_store import SessionStore
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)

    def pump(ms):
        loop = QEventLoop(); QTimer.singleShot(ms, loop.quit); loop.exec()

    def under(path, root):
        path = os.path.normcase(os.path.abspath(path))
        root = os.path.normcase(os.path.abspath(root))
        return path == root or path.startswith(root + os.sep)

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-bridge-dir-"))
    store_dir = tmp / "store"
    stale = store_dir / "mcp" / "aihive-0123456789ab.json"
    stale.parent.mkdir(parents=True)
    stale.write_text("{}", encoding="utf-8")
    try:
        win = create_main_window(SessionStore(path=store_dir / "s.json"))
        bridge = win.bridge
        check("bridge-dir: the bridge is listening", bridge.enabled)
        check("bridge-dir: the endpoint file sits next to the session",
              Path(bridge.endpoint_path) == store_dir / "orchestrator.json"
              and Path(bridge.endpoint_path).is_file(), bridge.endpoint_path)
        check("bridge-dir: start() purges stale configs from the store's "
              "own mcp folder", not stale.exists())
        cfg = bridge.mcp_config_path_for("0123456789abcdef")
        check("bridge-dir: an agent's mcp config lands in the store's folder",
              Path(cfg) == store_dir / "mcp" / "aihive-0123456789ab.json"
              and Path(cfg).is_file(), cfg)
        # Qt's own answer here is the user's REAL AppData folder, whatever
        # the sandbox did to APPDATA. The bridge must stay out of it.
        qt_appdata = QStandardPaths.writableLocation(
            QStandardPaths.StandardLocation.AppDataLocation)
        check("bridge-dir: nothing of the bridge's is in Qt's AppData folder",
              not any(under(p, qt_appdata)
                      for p in (bridge.endpoint_path, bridge._mcp_dir, cfg)),
              qt_appdata)
        win.close(); pump(30)
        check("bridge-dir: closing removes the endpoint from the store folder",
              not (store_dir / "orchestrator.json").exists())
        win.deleteLater(); pump(30)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_board_pipe_round_trip():
    """log_activity from the MCP server reaches the board over the real
    named pipe."""
    import threading
    import time

    from PySide6.QtCore import QEventLoop, QTimer
    from PySide6.QtWidgets import QApplication

    from app.orchestrator_bridge import HAS_QTNETWORK, OrchestratorBridge
    from app.workspace_manager import WorkspaceManager

    QApplication.instance() or QApplication([])
    if not HAS_QTNETWORK:
        return
    from app import mcp_server
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-pipe-trip-"))
    mgr = WorkspaceManager()
    ws = mgr.create_workspace("W", str(tmp))
    bridge = OrchestratorBridge(mgr, str(tmp / "bridge"),
                                active_ws=lambda: ws.id)
    check("bridge: named pipe listening", bridge.start())
    os.environ["AIHIVE_PIPE"] = bridge.pipe_name
    os.environ["AIHIVE_WS"] = ws.id
    res = {}
    ev = threading.Event()

    def rpc():
        try:
            res["log"] = mcp_server._rpc(
                "log_activity", {"agent": "Echo", "message": "wired the parser"})
        except Exception as e:
            res["err"] = repr(e)
        finally:
            ev.set()

    try:
        threading.Thread(target=rpc, daemon=True).start()
        deadline = time.monotonic() + 15
        while not ev.is_set() and time.monotonic() < deadline:
            loop = QEventLoop()
            QTimer.singleShot(50, loop.quit)
            loop.exec()
        check("bridge: MCP client + pipe RPC round-trip",
              "err" not in res and res.get("log", {}).get("logged") is True,
              res.get("err"))
        check("bridge: log_activity note lands on the board",
              "wired the parser" in "\n".join(ws.board.read_log_tail()))
    finally:
        bridge.stop()
        os.environ.pop("AIHIVE_WS", None)
        os.environ.pop("AIHIVE_PIPE", None)
        shutil.rmtree(tmp, ignore_errors=True)
