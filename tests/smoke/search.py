"""The conversation search (app/conversation_search.py and its window)."""

import json
import os
import shutil
import tempfile
import time
import uuid
from pathlib import Path

from .harness import check, pump
from .lanes import _make_repo


def _lines(path: Path, records, age: float = 0.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, separators=(",", ":")) + "\n"
                            for r in records), encoding="utf-8")
    if age:
        then = time.time() - age
        os.utime(path, (then, then))
    return path


def _said(role: str, text, **extra) -> dict:
    return {"type": role, "timestamp": "2026-12-30T10:00:00Z", **extra,
            "message": {"role": role, "content": text}}


def _claude(cwd, *records, sid: str = "", age: float = 0.0) -> str:
    """A Claude conversation that started in `cwd`; its id."""
    from app import transcripts
    sid = sid or str(uuid.uuid4())
    records = [dict(r) for r in records]
    records[0]["cwd"] = str(cwd)
    _lines(Path(transcripts.transcript_path(str(cwd), sid)), records, age)
    return sid


def _text(text: str) -> list:
    return [{"type": "text", "text": text}]


def _run(cs, query, scope, ws_id, agent_id, places):
    events = []
    cs.search(cs.pattern(query), scope, ws_id, agent_id, places,
              events.append)
    return ([e[1] for e in events if e[0] == "found"], events)


def test_conversation_search_scopes_and_order():
    """The three scopes, and closest first: the agent, its lane, its
    workspace's open agents, its closed ones, then the other workspaces by
    project, sidebar group and distance, however recent they are."""
    from app import conversation_search as cs
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-search-"))
    repo = _make_repo(tmp)
    lane_a = tmp / "proj.lanes" / "agent-1-aaaaaa"
    lane_b = tmp / "proj.lanes" / "agent-2-bbbbbb"
    far, grouped, near = tmp / "far", tmp / "grouped", tmp / "near"
    for d in (far, grouped, near):
        d.mkdir()
    word = "zebrafish"

    def conv(cwd, age=0.0):
        return _claude(cwd, _said("user", f"find the {word} here"), age=age)
    mine, sib = conv(lane_a, 5000), conv(repo, 4000)
    cleared, closed_lane = conv(lane_a, 9000), conv(lane_b, 3000)
    closed = conv(repo, 2000)
    f_closed, g_closed = conv(far), conv(grouped, 100)
    n_open, outside = conv(near, 8000), conv(tmp)
    me = cs.OpenAgent("a1", "Agent 1", "claude", str(lane_a), mine,
                      {"root": str(lane_a)})
    mate = cs.OpenAgent("a2", "Agent 2", "claude", str(repo), sib)
    other = cs.OpenAgent("b1", "Agent 1", "claude", str(near), n_open)
    places = (cs.Place("far", "Far", str(far), "", 0),
              cs.Place("home", "Home", str(repo), "g", 3, (me, mate)),
              cs.Place("near", "Near", str(near), "", 4, (other,)),
              cs.Place("grouped", "Grouped", str(grouped), "g", 9))

    def ids(scope, agent="a1"):
        found, _ = _run(cs, word, scope, "home", agent, places)
        return [f.conversation.session_id for f in found]
    check("search: by default only the selected agent's conversation",
          ids(cs.AGENT) == [mine], ids(cs.AGENT))
    want = [mine, cleared, sib, closed, closed_lane]
    check("search: the workspace, closest first: the agent, its lane, open "
          "agents, closed ones newest first",
          ids(cs.WORKSPACE) == want, (ids(cs.WORKSPACE), want))
    want += [g_closed, n_open, f_closed]
    check("search: then the same sidebar group, then the other workspaces "
          "by distance, the newest one last when it is farthest",
          ids(cs.APP) == want, (ids(cs.APP), want))
    check("search: a folder no workspace has is never listed",
          outside not in ids(cs.APP))
    check("search: with no agent selected the agent scope finds nothing",
          ids(cs.AGENT, "") == [] and ids(cs.WORKSPACE, "")[0] == sib)
    rows = {c.session_id: c for c in cs.conversations(
        cs.APP, "home", "a1", places)}
    lane = rows[closed_lane].lane
    check("search: a closed lane conversation knows the lane to revive",
          lane is not None and Path(lane.root) == lane_b
          and Path(lane.cwd) == lane_b and Path(lane.repo) == repo
          and lane.branch == "hive/agent-2-bbbbbb", lane)
    check("search: open ones name their agent, closed ones none",
          rows[sib].agent_name == "Agent 2" and not rows[closed].is_open
          and rows[closed].ws_name == "Home")
    two = (places[1], cs.Place("twin", "Twin", str(repo), "", 20, (
        cs.OpenAgent("t1", "T", "claude", str(repo), closed),)))
    found, _ = _run(cs, word, cs.WORKSPACE, "home", "a1", two)
    check("search: one an agent of another workspace holds is not closed",
          closed not in [f.conversation.session_id for f in found])
    shutil.rmtree(tmp, ignore_errors=True)


def test_conversation_search_reads_every_cli():
    """What counts as said for each CLI, and what is left out: tool output,
    the CLIs' own plumbing and headless Codex runs (every review is one)."""
    from app import conversation_search as cs
    from app import session_sync, transcripts
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-search-cli-"))
    cwd = str(tmp)
    place = (cs.Place("w", "W", cwd),)
    junk = "quokka in the plumbing"
    _claude(cwd,
            _said("user", "where does the quokka\n  live?"),
            _said("assistant", _text("The quokka lives on an island.")),
            _said("user", [{"type": "tool_result", "content": junk}]),
            _said("assistant", [{"type": "thinking", "thinking": junk}]),
            _said("assistant", _text(junk), isSidechain=True),
            _said("user", _text(junk), isMeta=True),
            _said("user", junk, isCompactSummary=True),
            _said("user", f"<local-command-stdout>{junk}"),
            _said("user", "<command-name>/loop</command-name>\n"
                          "<command-args>feed the quokka</command-args>"),
            {"type": "ai-title", "aiTitle": "Quokka habitat"})

    def codex(source, *texts):
        sid = str(uuid.uuid4())
        rows = [{"type": "session_meta", "payload": {
            "id": sid, "cwd": cwd, "source": source}}]
        rows += [{"type": "response_item", "timestamp": "2026-12-30T10:00:00Z",
                  "payload": {"type": "message", "role": role, "content": [
                      {"type": kind, "text": t}]}} for role, kind, t in texts]
        _lines(Path(transcripts.codex_home()) / "sessions" / "2026" / "12"
               / "30" / f"rollout-2026-12-30T10-00-00-{sid}.jsonl", rows)
        return sid
    cx = codex("cli", ("user", "input_text", f"<environment_context>{junk}"),
               ("developer", "input_text", junk),
               ("user", "input_text", "draw a quokka"),
               ("assistant", "output_text", "One quokka drawn."))
    review = codex("exec", ("user", "input_text", "review the quokka"))
    guard = codex({"subagent": "review"}, ("user", "input_text", "quokka"))

    gem = str(uuid.uuid4())
    home = Path(session_sync.gemini_dir())
    meta = home / "cache" / "conversation_metadata.json"
    _lines(meta, [{"conversations": {gem: {"summary": {
        "WorkspaceURIs": [Path(cwd).as_uri()], "Title": "Gem"}}}}])
    _lines(Path(cs._gemini_log(gem)), [
        {"type": "USER_INPUT", "created_at": "2026-12-30T10:00:00Z",
         "content": "<USER_REQUEST>\nquokka please\n</USER_REQUEST>"},
        {"type": "GENERIC", "content": junk},
        {"type": "PLANNER_RESPONSE", "content": "A quokka for you."}])

    grok = str(uuid.uuid4())
    folder = Path(transcripts.grok_home()) / "sessions" / "x" / grok
    _lines(folder / "summary.json", [{"info": {"id": grok, "cwd": cwd},
                                      "session_summary": "Grok talk"}])

    def chunk(kind, text):
        return {"timestamp": 1796462615, "params": {"update": {
            "sessionUpdate": kind, "content": {"type": "text",
                                               "text": text}}}}
    _lines(folder / "updates.jsonl", [
        chunk("user_message_chunk", "a quokka?"),
        chunk("agent_thought_chunk", junk),
        chunk("agent_message_chunk", "Yes, a quo"),
        chunk("agent_message_chunk", "kka.")])

    muse = "01a24584-06b0-76e0-af21-ba81e18198d3"

    def run(**event):
        return {"recorded_at": 1796462611002979,
                "payload": {"kind": "run", "event": event}}
    _lines(Path(transcripts.muse_data_root()) / "sessions" / "2026" / "12"
           / "05" / muse / "session.jsonl", [
        {"payload": {"record": {"workspace_root": "\\\\?\\" + cwd}}},
        run(kind="started", prompt="muse on a quokka"),
        run(kind="reasoning_committed", text=junk),
        run(kind="assistant_message_committed", text="Quokka mused.")])

    found, events = _run(cs, "quokka", cs.WORKSPACE, "w", "", place)
    by = {f.conversation.provider: f for f in found}
    got = {p: [m.text for m in f.messages] for p, f in by.items()}
    check("search: all five CLIs are searched", set(got) == set(cs.PROVIDERS),
          got)
    check("search: Claude: what was typed and answered, commands included",
          got.get("claude") == ["where does the quokka\n  live?",
                                "The quokka lives on an island.",
                                "/loop feed the quokka"], got.get("claude"))
    check("search: Codex: no context block, no developer text",
          got.get("openai") == ["draw a quokka", "One quokka drawn."],
          got.get("openai"))
    listed = {c.session_id for c in cs.conversations(cs.WORKSPACE, "w", "",
                                                     place)}
    check("search: headless Codex runs are no conversations",
          cx in listed and not {review, guard} & listed)
    check("search: Gemini: the request without its tags, no tool output",
          got.get("gemini") == ["quokka please", "A quokka for you."],
          got.get("gemini"))
    check("search: Grok: a message sent in chunks is one message",
          got.get("grok") == ["a quokka?", "Yes, a quokka."],
          got.get("grok"))
    check("search: Muse: prompts and answers",
          got.get("muse") == ["muse on a quokka", "Quokka mused."],
          got.get("muse"))
    check("search: each conversation has a title",
          [by[p].title for p in cs.PROVIDERS if p in by]
          == ["Quokka habitat", "draw a quokka", "Gem", "Grok talk",
              "muse on a quokka"], [f.title for f in found])
    check("search: matches are newest first",
          [h.index for h in by["claude"].hits] == [2, 1, 0])
    check("search: it ends by saying how many it read",
          events[-1] == ("done", 5, 0), events[-1])

    found, _ = _run(cs, "QUOKKA live?", cs.WORKSPACE, "w", "", place)
    check("search: any case, and a phrase matches across a line break",
          len(found) == 1 and len(found[0].hits) == 1
          and found[0].hits[0].match == "quokka live?",
          [f.hits for f in found])
    check("search: one letter is no search",
          cs.pattern(" a ") is None and cs.pattern("ab") is not None)

    # a conversation that grew is found by what was added
    path = Path(by["claude"].conversation.path)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(_said("user", "now the numbat"),
                            separators=(",", ":")) + "\n")
    found, _ = _run(cs, "numbat", cs.WORKSPACE, "w", "", place)
    check("search: text added since the last search is found",
          len(found) == 1 and len(found[0].messages) == 4)
    meta.unlink()
    shutil.rmtree(tmp, ignore_errors=True)


def _settled(win, timeout_s=15.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while win.searching():
        if time.monotonic() > deadline:
            return False
        pump(10)
    return True


def test_conversation_search_window():
    """Ctrl+Shift+F: both boxes start off, a result shows where it is, an
    open one goes to its card, and a closed one opens New Agent on exactly
    that conversation, in its lane when it had one."""
    from PySide6.QtWidgets import QApplication, QDialog
    from app import lanes
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from app.widgets import main_window as mwin
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-search-win-"))
    repo, other = _make_repo(tmp), tmp / "other"
    other.mkdir()
    lane = tmp / "proj.lanes" / "agent-7-cccccc"
    word = "axolotl"
    many = [_said("user", f"{word} number {n}") for n in range(8)]
    held, second = _claude(repo, *many), _claude(
        repo, _said("user", f"second {word}"))
    closed = _claude(repo, _said("user", f"closed {word}"), age=50)
    laned = _claude(lane, _said("user", f"laned {word}"), age=90)
    away = _claude(other, _said("user", f"far {word}"))
    win = create_main_window(SessionStore(path=tmp / "s" / "session.json"))
    real = mwin.AddTerminalDialog
    try:
        win.show()
        ws = win.manager.create_workspace("Home", str(repo))
        win.manager.create_workspace("Other", str(other))
        win.manager.set_active(ws.id)

        def add(name, sid):
            spec = build_spec(AgentKind.CLAUDE, name, cwd=str(repo))
            spec.session_id = sid
            return win.manager.add_terminal(ws.id, spec, autostart=False)
        a1, a2 = add("Agent 1", held), add("Agent 2", second)
        pump(50)
        win._reveal_agent(ws.id, a1.id)
        # one name for both once gave the sidebar's magnifier this button's
        # frame and padding
        check("search window: its button shares no style with the sidebar's",
              win.top_bar.search_btn.objectName()
              != win.sidebar.search_btn.objectName())
        win.top_bar.search_btn.click()
        s = win._search_window
        check("search window: the button opens it with both boxes off",
              s.isVisible() and not s.workspace_check.isChecked()
              and not s.app_check.isChecked() and s.origin.agent_id == a1.id)

        def shown():
            return [s.tree.topLevelItem(i).data(0, mwin_found)
                    .conversation.session_id
                    for i in range(s.tree.topLevelItemCount())]
        from app.widgets.conversation_search_window import (
            FoundRole as mwin_found, where)
        s.edit.setText(word)
        check("search window: typing searches by itself",
              _settled(s) and shown() == [held], shown())
        top = s.tree.topLevelItem(0)
        check("search window: five matches, then Show all",
              top.childCount() == 6, top.childCount())
        s._on_activated(top.child(5), 0)
        check("search window: Show all lists the rest",
              top.childCount() == 8, top.childCount())
        s.workspace_check.click()
        check("search window: Whole workspace adds its other conversations",
              _settled(s) and shown() == [held, second, closed, laned],
              shown())
        s.app_check.click()
        check("search window: All workspaces adds the others, last",
              _settled(s) and shown() == [held, second, closed, laned, away]
              and not s.workspace_check.isEnabled(), shown())
        places = [where(s.tree.topLevelItem(i).data(0, mwin_found)
                        .conversation) for i in range(5)]
        check("search window: every result says where it is",
              "Home" in places[0] and "Agent 1" in places[0]
              and "closed" in places[2] and "agent-7-cccccc" in places[3]
              and "Other" in places[4], places)

        def pick(i):
            s.tree.setCurrentItem(s.tree.topLevelItem(i).child(0))
            return s.go_btn.text()
        label = pick(1)
        check("search window: the preview holds the message",
              f"second {word}" in s.preview.toPlainText())
        check("search window: an open one offers its agent",
              label == "Go to Agent 2", label)
        s.go_btn.click()
        pump(30)
        check("search window: ...and goes to its card",
              win._pages[ws.id].return_card().agent is a2)

        opened = []

        class Dialog(real):
            def exec(self):
                opened.append(self)
                return QDialog.DialogCode.Rejected
        mwin.AddTerminalDialog = Dialog
        label = pick(2)
        s.go_btn.click()
        spec = opened[-1].result_spec(cwd=str(repo))
        check("search window: a closed one opens New Agent on it",
              label == "Resume…" and spec.session_id == closed and spec.resume
              and not spec.lane and spec.model == ""
              and not opened[-1].kind_combo.isEnabled()
              and opened[-1].count() == 1,
              (label, spec.session_id, spec.model))
        # a closed Planner's conversation kept its Planner instructions on
        # the new, ordinary card
        from app import providers
        takes, spec.system_prompt = providers.claude_takes_fresh_prompt, "x"
        providers.claude_takes_fresh_prompt = lambda _program: True
        try:
            args = spec.effective_args()
        finally:
            providers.claude_takes_fresh_prompt = takes
        check("search window: a closed one gets its new card's instructions",
              "--system-prompt-snapshot" in args, args)
        pick(3)
        s.go_btn.click()
        spec = opened[-1].result_spec(cwd=str(repo))
        check("search window: one from a lane resumes in that lane",
              spec.session_id == laned and Path(spec.cwd) == lane
              and lanes.same_path(spec.lane["root"], str(lane))
              and opened[-1].revive_lane() is not None
              and not opened[-1].wants_lane(), (spec.cwd, spec.lane))

        # the conversation's lane got an agent meanwhile, on a newer one
        a2.spec.lane = lanes.clean_lane(
            opened[-1].revive_lane().lane_dict())
        n = len(opened)
        pick(0)
        label = pick(3)
        s.go_btn.click()
        check("search window: one whose lane has an agent is never resumed "
              "beside it", label == "Go to Agent 2" and len(opened) == n
              and "/resume" in s._action_of(
                  s.current().conversation).note, label)
        # a result of an open agent in a lane, which then left it: the
        # conversation must not resume in the main checkout
        a2.spec.session_id, a2.spec.cwd = laned, str(lane)
        s.run()
        _settled(s)
        label = pick(1)
        a2.spec.session_id = str(uuid.uuid4())      # /clear
        cleared = s._action_of(s.current().conversation)
        a2.spec.lane, a2.spec.cwd = {}, str(repo)   # closed
        s.go_btn.click()
        spec = opened[-1].result_spec(cwd=str(repo))
        check("search window: a lane agent's result still knows its lane "
              "once the agent is gone",
              label == "Go to Agent 2" and "/resume" in cleared.note
              and len(opened) == n + 1 and spec.session_id == laned
              and Path(spec.cwd) == lane and bool(spec.lane),
              (label, cleared, spec.cwd, spec.lane))
        a2.spec.session_id = second
        n = len(opened)
        s.run()
        _settled(s)
        # an agent took the closed conversation since the search
        pick(2)
        a2.spec.session_id = closed
        s.go_btn.click()
        check("search window: nor one an agent holds by now",
              len(opened) == n and s.go_btn.text() == "Go to Agent 2",
              (len(opened), s.go_btn.text()))

        # every CLI can be resumed from here
        from app.conversation_search import Conversation
        for provider, kind in (("openai", AgentKind.OPENAI),
                               ("gemini", AgentKind.GEMINI),
                               ("grok", AgentKind.GROK),
                               ("muse", AgentKind.MUSE)):
            sid = str(uuid.uuid4())
            dlg = real("Agent 9", cwd=str(repo), repo_root=str(repo),
                       lane_default=True, resume=Conversation(
                           provider, sid, "", time.time(), ws.id, "Home"))
            spec = dlg.result_spec(cwd=str(repo))
            check(f"search window: a {provider} conversation resumes as "
                  f"itself, without a new lane",
                  spec.kind == kind and spec.session_id == sid
                  and spec.resume and sid in spec.effective_args()
                  and not dlg.wants_lane(),
                  (spec.kind, spec.session_id, spec.effective_args()))
            dlg.deleteLater()

        # the saved default of a new agent never switches a resumed one's
        # model, not even when the login's model list arrives later
        model = next(v for _l, v in providers.get("openai").models if v)
        dlg = real("Agent 9", cwd=str(repo), agent_default={
            "kind": "openai", "model": model, "effort": "",
            "permission_mode": ""}, resume=Conversation(
                "openai", str(uuid.uuid4()), "", time.time(), ws.id, "Home"))
        had = bool(dlg._default)
        dlg._on_codex_checked(None)
        check("search window: a saved default model leaves a resume alone",
              had and dlg.result_spec(cwd=str(repo)).model == "",
              (had, dlg.result_spec(cwd=str(repo)).model))
        dlg.deleteLater()

        page = win._pages[ws.id]
        win._reveal_agent(ws.id, a1.id)
        page.maximize_card(page.card_for(a2.id))
        check("search window: it starts from the maximized agent",
              win._search_snapshot().agent_id == a2.id)
        page.restore_tiling()
        win._reveal_agent(ws.id, a1.id)

        s.edit.setText("nothing says this")
        _settled(s)
        check("search window: no match is said in words",
              s.empty.isVisible() and "Nothing found" in s.empty.text(),
              s.empty.text())
        check("search window: ...and the last result's preview is gone",
              s.preview.isHidden() and s.go_btn.isHidden()
              and s.place.isHidden())
        s.close()
        win.toggle_conversation_search()
        check("search window: opened again, both boxes are off again",
              s.isVisible() and not s.app_check.isChecked()
              and not s.workspace_check.isChecked()
              and s.workspace_check.isEnabled())
        check("search window: it says what to tick to look further",
              _settled(s) and "Whole workspace" in s.empty.text(),
              s.empty.text())
        win.toggle_conversation_search()
        check("search window: the same shortcut closes it",
              not s.isVisible() and not s.searching())
    finally:
        mwin.AddTerminalDialog = real
        win._save_timer.stop()
        win.close()
        app.processEvents()
    shutil.rmtree(tmp, ignore_errors=True)
