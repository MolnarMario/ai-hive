"""The Planner role, its Collaborators and the one consultation.

Every agent's child is a stub and every model a fake: `Planning.ask` is
replaced, and the command lines are only read, or run on a script of the
test's own. No CLI starts, and the real accounts are never asked.
"""

import json
import os
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from .event_waits import BOX, _flag, _rig, _uid
from .harness import check, outside_git, pump
from .lanes import _commit, _git, _stub_starts
from .plan_e import _swap

SPARK = {"provider": "claude", "model": "claude-opus-5-6", "effort": "high"}
SOL = {"provider": "openai", "model": "gpt-6.2-sol", "effort": "high"}
SOL_LOW = {"provider": "openai", "model": "gpt-6.2-sol", "effort": "low"}
NEON = {"provider": "gemini", "model": "Gemini 4 Neon (High)", "effort": ""}


def _draft(state="draft", old="", new=""):
    from app import plan_contracts as pc
    text = pc.EXAMPLE_PLAN.replace("state: final", f"state: {state}")
    assert old in text, old
    return text.replace(old, new, 1)


@contextmanager
def _app(prefix, names=("Lead", "Other"), **kinds):
    """event_waits' window: laned Claude agents, the first the integrator,
    and one unlaned agent per `kinds` (name=AgentKind value)."""
    from app import providers
    from app.process_worker import AgentKind, build_spec
    with _stub_starts() as starts, _swap(
            (providers, "detected", lambda _k: True),
            (providers, "claude_takes_fresh_prompt", lambda _p: True)):
        r = _rig(prefix, names)
        r.starts, r.said, r.asked = starts, [], []
        win = r.win
        win._lane_message = lambda title, text: r.said.append((title, text))
        r.answer = True
        win.planning.confirm = lambda title, text: (
            r.asked.append((title, text)), r.answer)[1]
        win.planning._timer.setInterval(10 ** 9)

        def seat(name, kind, n):
            spec = build_spec(AgentKind(kind), name, cwd=str(r.work),
                              pty=True)
            spec.uid = _uid(n)
            a = win.manager.add_terminal(r.ws.id, spec, autostart=False)
            spec.session_id = f"{n:08x}-2222-3333-4444-555555555555"
            w = a.worker
            w.writes = []
            w.is_running = lambda: True
            w.write = lambda data: (w.writes.append(data), True)[1]
            w.start = w.restart = lambda: None
            a._prompt_ready = True
            a.stop_would_lose = lambda *_a: ""  # its child has no job
            win._card_for_agent(a.id).terminal.feed(BOX)
            return a
        r.by = dict(zip(names, r.agents))
        for a in r.agents:
            a.stop_would_lose = lambda *_a: ""  # its child has no job
        for i, (name, kind) in enumerate(kinds.items()):
            r.by[name] = seat(name, kind, 50 + i)

        def enter(a):
            from app import terminal_agent as ta
            a._on_pty_output("", "[Pasted text #1 +20 lines]")
            pump(ta.TASK_SUBMIT_MS + 150)
            a._busy = False
            a._close_awaited_turn()
            win._card_for_agent(a.id).terminal.feed(BOX)
        r.enter = enter
        r.typed_in = lambda a: "".join(a.worker.writes)
        try:
            win.manager.set_integrator(r.ws.id, r.agents[0].id)
            yield r
        finally:
            r.close()


def _saved_ws(r):
    """The workspace as the session file holds it."""
    data = json.loads(json.dumps(r.win.manager.to_session_dict()))
    return next(w for w in data["workspaces"] if w["id"] == r.ws.id)


def _wait(seen, ms=4000):
    until = time.monotonic() + ms / 1000
    while not seen() and time.monotonic() < until:
        pump(20)
    return seen()


# ------------------------------------------------------------ no window ---

def test_planner_collaborator_list():
    """What a list may hold, and that it is nobody's reviewer list."""
    from app import collaborators as co
    from app import providers
    check("collaborators: every AI CLI in the catalog can be one",
          set(co.PROVIDERS) == set(providers.AI_PROVIDER_KEYS))
    rows = co.clean([SOL, SOL_LOW, SOL, NEON, {"provider": "grok"},
                     {"provider": "nobody"}, {"provider": "openai",
                                              "model": "x", "effort": "wild"},
                     {"provider": "claude", "model": "--evil"}, 7])
    check("collaborators: two efforts of one model stay, a twin goes, and "
          "nothing is repaired into another model",
          rows == [SOL, SOL_LOW, NEON,
                   {"provider": "grok", "model": "", "effort": ""}], rows)
    check("collaborators: Gemini has no effort of its own",
          co.effort_in_model("gemini") and not co.effort_in_model("openai")
          and co.label(NEON) == "Gemini 4 Neon (High)"
          and co.label(SOL).endswith("(high)"),
          (co.label(NEON), co.label(SOL)))
    text = co.prompt(_draft(old="Exclude cloud", new="```\n## Fake\nExclude "
                            "cloud"), [("AGENTS.md", "Tabs only.")])
    check("collaborators: the draft and the rules travel as fenced data",
          text.startswith("Help improve this plan before implementation.")
          and "````markdown\n# Workspace search" in text
          and "Tabs only." in text and "No material suggestions" in text)


def test_planner_collaborator_commands():
    """Each CLI's own switches against tools, writes and saved sessions."""
    from app import collaborators as co
    with tempfile.TemporaryDirectory(prefix="ai-hive-consult-") as tmp:
        got = {p: co.invocation({"provider": p, "model": "m-1",
                                 "effort": "" if p == "gemini" else "high"},
                                "prog", tmp, "THE DRAFT")
               for p in co.PROVIDERS}
        for p, inv in got.items():
            line = " ".join(inv.argv)
            check(f"consult command: {p} gets the picked model, and the "
                  "draft once", "m-1" in inv.argv and (
                      (inv.stdin == "THE DRAFT") + ("THE DRAFT" in inv.argv)
                      + ("consultation.md" in line) == 1), line)
        c = got["claude"].argv
        check("consult command: claude has no tools, servers or settings",
              c[c.index("--tools") + 1] == "" and "--strict-mcp-config" in c
              and "--setting-sources=" in c
              and "--no-session-persistence" in c, c)
        x = got["openai"].argv
        check("consult command: codex reads only, with its shell off",
              x[x.index("--sandbox") + 1] == "read-only"
              and "features.shell_tool=false" in x
              and "--ignore-user-config" in x and "--ephemeral" in x
              and got["openai"].answer_file, x)
        g = got["grok"].argv
        check("consult command: grok may only read, and writes are denied",
              g[g.index("--tools") + 1] == "read_file"
              and {"Bash", "Edit", "Write", "MCPTool"}
              <= {v for k, v in zip(g, g[1:]) if k == "--deny"}, g)
        m = got["gemini"].argv
        deny = json.loads(m[m.index("--settings") + 1])["permissions"]["deny"]
        check("consult command: gemini is denied commands and writes",
              {"command(*)", "write_file(*)", "edit_file(*)"} <= set(deny), m)
        u = got["muse"].argv
        check("consult command: muse has no shell, writes or web",
              {"--disable-write", "--disable-shell",
               "--disable-web-tools"} <= set(u), u)
        long = co.invocation(NEON, "prog", tmp, "x" * 40_000)
        check("consult command: a draft too long for a command line goes in "
              "a file", max(map(len, long.argv)) < 2000
              and (Path(tmp) / "consultation.md").stat().st_size == 40_000)

        # the runner, on a script that stands in for a CLI
        script = Path(tmp) / "cli.py"
        script.write_text(
            "import sys, time\n"
            "text = sys.stdin.read()\n"
            "if 'HANG' in text: time.sleep(60)\n"
            "if 'BREAK' in text: print('boom', file=sys.stderr); sys.exit(3)\n"
            "print('' if 'MUTE' in text else 'got ' + text)\n",
            encoding="utf-8")
        fake = lambda _r, _p, _f, text: co.Invocation(
            [sys.executable, str(script)], text)
        with _swap((co, "invocation", fake)):
            env = dict(os.environ)
            ok = co.ask(SOL, "hello", "x", env)
            broke = co.ask(SOL, "BREAK", "x", env)
            mute = co.ask(SOL, "MUTE", "x", env)
            hung = co.ask(SOL, "HANG", "x", env, timeout=0.5)
        check("consult run: the answer comes back", ok == ("got hello", ""),
              ok)
        check("consult run: a failure is said, never taken for advice",
              broke[0] == "" and "boom" in broke[1] and mute[0] == ""
              and "without an answer" in mute[1] and hung[0] == ""
              and "no answer" in hung[1], (broke, mute, hung))


def test_planner_records():
    """A consultation outlives a restart, and an open call is not asked
    again by code."""
    from app import consult
    d = consult.Draft("C:/p", "C:/p/draft.hive.md", "Search")
    c = d.start(_draft(), [SOL, SOL_LOW, NEON])
    c.calls[0].state, c.calls[0].text = consult.DONE, "Do X.\n## Not mine"
    c.calls[1].state = consult.ASKED
    saved = json.loads(json.dumps([d.to_dict()]))
    said = []
    back = consult.load([*saved, {**saved[0], "extra": 1}, "junk"],
                        said.append)
    b = back[0].last
    check("consult record: finished replies come back, an open call is "
          "unsure and one never asked says so",
          len(back) == 1 and [x.state for x in b.calls]
          == [consult.DONE, consult.UNSURE, consult.FAILED]
          and b.calls[0].text == c.calls[0].text and b.source == c.source
          and [x.id for x in b.calls] == [x.id for x in c.calls], b)
    check("consult record: an unreadable one is dropped and audited",
          len(said) == 2, said)
    check("consult record: nothing goes on while an answer is missing, "
          "unless the user says so", not b.ready())
    b.closed = True
    text = consult.advice(b)
    check("consult record: advice names the revision and each model, and a "
          "missing answer is not a clean one",
          b.ready() and b.revision[:12] in text and "Codex GPT" in text
          and "This says nothing about the draft." in text
          and "```text\nDo X.\n## Not mine\n```" in text, text)
    check("consult record: advice belongs to its revision",
          not back[0].stale(c.source) and back[0].stale(c.source + "\nx"))


def test_planner_plan_check():
    """Validate and import say the same, and the command only reads."""
    from app import plan_check, plans, reviewers
    from app import plan_preflight as pf
    broken = _draft(old="- agent: build", new="- agent: ghost")
    check("validate: a malformed file has the import's own errors",
          plan_check.check(broken).errors == plans.parse(broken).errors
          and "Line " in plan_check.report(plan_check.check(broken), "x.md"))
    got = plan_check.check(_draft(old="## Open questions\nNone",
                                  new="## Open questions\n- Which font?"))
    text = plan_check.report(got, "x.md")
    check("validate: an open choice is no format error, and said apart",
          got.ok and len(got.open) == 1 and "Which font?" in text
          and "Not checked here" in text, text)
    check("validate: the same choice in a final file is an error",
          plan_check.check(_draft("final", "## Open questions\nNone",
                                  "## Open questions\n- Which font?")
                           ).errors[0].code == plans.E_UNRESOLVED)
    setup = plan_check.check(_draft(
        old="- accept: Only current-workspace", new="- accept: TBD, only")
    ).setup
    check("validate: what would block a start is named with its line",
          len(setup) == 1 and setup[0].line and "TBD" in setup[0].message,
          setup)
    check("validate: a clean file has none", pf.offline(
        plans.parse(_draft("final")).plan) == ((), ()))
    with tempfile.TemporaryDirectory(prefix="ai-hive-check-") as tmp:
        path = Path(tmp) / "my plan.hive.md"
        path.write_text(broken, encoding="utf-8")
        before = path.read_bytes()
        assert reviewers.write_shims(tmp, command=plan_check.COMMAND,
                                     script=plan_check.__file__)
        run = subprocess.run(
            ["cmd", "/c", str(Path(tmp) / "aihive-plan.cmd"), "validate",
             str(path)], capture_output=True, text=True, encoding="utf-8",
            cwd=tmp, creationflags=0x08000000)
        check("validate: the command prints the same report",
              run.returncode == 1 and run.stdout.strip()
              == plan_check.report(plan_check.check(broken), path.name)
              and path.read_bytes() == before, (run.stdout, run.stderr))


def test_planner_match_plan():
    """Update plan to match workspace is a new revision with the workspace's
    integrator, and touches nothing else."""
    from app import plans
    plan = plans.parse(_draft("final")).plan
    got = plans.with_integrator(plan, SPARK, [SOL_LOW, SPARK])
    new = got.plan
    check("match: the integrator and its reviewers are the given ones",
          not got.errors and new.profile(new.integrator.agent).reviewer()
          == SPARK and new.reviewer_list(new.integrator.reviewers)
          == [SOL_LOW, SPARK], got.errors)
    check("match: a profile that says the same is used, tasks stay",
          new.integrator.agent == "lead" and len(new.profiles) == 3
          and new.tasks == plan.tasks and new.revision != plan.revision)


# ------------------------------------------------------------- the role ---

@outside_git()
def test_planner_role():
    """One Planner per workspace, any AI CLI, kept in the manager and in the
    session."""
    from app import coordination
    from app.workspace_manager import WorkspaceManager
    with _app("ai-hive-planner-role-", Claude="claude",
              Cody="openai", Gem="gemini", Gro="grok", Mu="muse",
              Sh="powershell") as r:
        m, ws, by = r.win.manager, r.ws, r.by
        ai = ("Claude", "Cody", "Gem", "Gro", "Mu")
        check("planner role: every AI CLI can plan, a plain terminal can't",
              not any(m.can_plan(by[n]) for n in ai)
              and "AI agent" in m.can_plan(by["Sh"])
              and not m.set_planner(ws.id, by["Sh"].id))
        check("planner role: nobody has it by default",
              m.planner(ws.id) is None and all(
                  not m.is_planner(a) for a in ws.agents))
        lead = by["Lead"]
        check("planner role: never both roles on one card",
              not m.set_planner(ws.id, lead.id) and "both roles"
              in m.can_plan(lead))
        for n in ai:
            assert m.set_planner(ws.id, by[n].id)
            spec, told = by[n].spec, coordination.planner_text(
                ws.name, n, ws.board.path, None, by[n].spec.provider)
            args = " ".join(spec.effective_args())
            if n == "Gem":
                rules = Path(spec.extra_dirs[-1]) / "AGENTS.md"
                there = rules.read_text(encoding="utf-8") == told
            elif n == "Mu":
                there = True        # outside a lane it has no such channel
            else:
                there = told in args
            check(f"planner role: {n} launches with the planner's "
                  "instructions and no lane rules", there
                  and "aihive-review" not in args, args)
            check(f"planner role: ...and it is the only one after {n}",
                  [a.spec.name for a in ws.agents if m.is_planner(a)] == [n])
        cody = by["Cody"]
        m.set_planner(ws.id, cody.id)
        check("planner role: Codex may write where its plans go",
              "--add-dir" in cody.spec.effective_args()
              and ws.board.dir in cody.spec.effective_args())
        other = by["Other"]
        m.set_planner(ws.id, other.id)
        check("planner role: a laned one drops the commit and Task done "
              "rules, and can't be the integrator",
              "You are the agent Other, the Planner" in
              other.spec.system_prompt
              and "git commit --allow-empty" not in other.spec.system_prompt
              and "Planner" in m.can_integrate(other)
              and not m.set_integrator(ws.id, other.id))
        check("planner role: a resume of the conversation asks for the new "
              "instructions, a new conversation does not need to",
              other.spec.fresh_prompt == other.spec.session_id)
        from app import reviewers
        check("planner role: a laned one keeps its reviewers file, which a "
              "CLI that isn't restarted needs once the role goes",
              os.path.isfile(other.spec.env.get(reviewers.REVIEWERS_ENV, "")))
        other.spec.resume = True
        args = other.spec.effective_args()
        check("planner role: ...with Claude Code's own switch",
              args[args.index("--system-prompt-snapshot") + 1] == "off")
        other.spec.resume = False
        check("planner role: ...only then", "--system-prompt-snapshot"
              not in other.spec.effective_args())
        for provider, n in (("openai", "Cody"), ("gemini", "Gem"),
                            ("grok", "Gro"), ("muse", "Mu")):
            check(f"planner role: {n} needs only a lane to integrate",
                  by[n].spec.provider == provider
                  and "own lane" in m.can_integrate(by[n]))
        second = m.create_workspace("Second", str(r.work))
        check("planner role: another workspace is its own",
              m.planner(second.id) is None
              and not m.set_planner(second.id, other.id))
        m.set_collaborators(ws.id, [SOL, NEON])
        had = m.workspace_reviewers(ws.id, "lane")
        data = json.loads(json.dumps(m.to_session_dict()))

        def load(change=lambda w: None):
            d = json.loads(json.dumps(data))
            d["workspaces"] = [w for w in d["workspaces"]
                               if w["id"] == ws.id]
            change(d["workspaces"][0])
            m2 = WorkspaceManager()
            m2.load_session_dict(d)
            return m2, m2.workspaces[0]
        m2, w2 = load()
        check("planner role: a restart keeps it and the Collaborators, by "
              "uid", m2.planner(w2.id).spec.uid == other.spec.uid
              and w2.collaborators == [SOL, NEON]
              and "the Planner of the" in m2.planner(w2.id).spec.system_prompt
              and m2.planner(w2.id).spec.fresh_prompt
              == other.spec.session_id
              and m2.workspace_reviewers(w2.id, "lane") == had)
        m3, w3 = load(lambda w: w.update(planner=lead.spec.uid))
        check("planner role: a file that gives one agent both keeps the "
              "integrator", m3.planner(w3.id) is None
              and m3.integrator(w3.id).spec.uid == lead.spec.uid)
        m4, w4 = load(lambda w: [w.pop(k) for k in (
            "planner", "collaborators", "drafts", "role_notes")])
        check("planner role: an older file has none", m4.planner(w4.id)
              is None and w4.collaborators == [] and w4.drafts == [])
        for x in (m2, m3, m4):
            for a in x.all_agents():
                a.dispose()
        m.set_planner(ws.id, by["Claude"].id)
        m.set_planner(ws.id, "")
        check("planner role: removed, it is an ordinary agent again",
              "BEFORE starting substantial work" in
              by["Claude"].spec.system_prompt)
        m.set_planner(ws.id, by["Gem"].id)
        m.remove_terminal(ws.id, by["Gem"].id)
        check("planner role: closing its card clears it and picks nobody",
              ws.planner_uid == "" and m.planner(ws.id) is None)


@outside_git()
def test_planner_card():
    """Make, Replace and Remove from the card: what holds them, the restart
    on the same conversation, and the message for a CLI that keeps its old
    instructions."""
    from app.widgets import main_window as mw
    with _app("ai-hive-planner-card-", Claude="claude",
              Gro="grok") as r:
        win, m, ws = r.win, r.win.manager, r.ws
        c, g, other = r.by["Claude"], r.by["Gro"], r.by["Other"]
        moved = []
        win._restart_in_place = lambda _w, a, why: moved.append(a.spec.name)
        card = win._card_for_agent(c.id)
        card._refresh_actions()
        check("planner card: every card offers it, without a badge",
              "Make planner" in card.btn_planner.toolTip()
              and card.planner_mark.isHidden() and card._planner_menu()
              is None)

        def click(a):
            win._on_lane_action(ws.id, a.id, "planner")
        c._busy = True
        click(c)
        c._busy = False
        check("planner card: a working agent is left alone",
              m.planner(ws.id) is None and "finished its turn"
              in r.said[-1][1] and not r.asked, r.said)
        _commit(other.spec.lane["root"], "x.txt", "x")
        r.step()
        click(other)
        check("planner card: unshipped work in a lane is not hidden by a "
              "role", m.planner(ws.id) is None and "not shipped yet"
              in r.said[-1][1], r.said)
        r.answer = False
        click(c)
        check("planner card: Cancel changes nothing",
              m.planner(ws.id) is None and "Planner" in r.asked[-1][1]
              and str(r.work) in r.asked[-1][1])
        r.answer = True
        click(c)
        check("planner card: a yes gives it, and Claude restarts on its own "
              "conversation", m.planner(ws.id) is c and moved == ["Claude"]
              and not ws.role_notes)
        menu = card._planner_menu()
        texts = [a.text() for a in menu.actions() if a.text()]
        check("planner card: a badge, with Collaborators in its menu",
              not card.planner_mark.isHidden() and "Collaborators…" in texts
              and "Preview draft…" in texts, texts)
        assert win._save_now()
        from app.session_store import SessionStore
        from main import create_main_window
        again = create_main_window(SessionStore(path=r.tmp / "s.json"))
        try:
            back = again._card_for_agent(
                again.manager.planner(ws.id).id)
            pump(50)
            check("planner card: the badge is back after a restart",
                  back.agent.spec.uid == c.spec.uid
                  and not back.planner_mark.isHidden())
        finally:
            again.close()
        for s in r.asked:
            check("planner card: no em dash in a dialog",
                  chr(0x2014) not in "".join(s))

        click(g)
        check("planner card: replacing names both, and both change",
              m.planner(ws.id) is g and "Claude is the Planner now"
              in r.asked[-1][1] and moved == ["Claude", "Claude"],
              (r.asked[-1], moved))
        check("planner card: Grok keeps its first instructions, so it is "
              "told in a message", g.spec.uid in ws.role_notes)
        g._busy = True
        win.planning.tick()
        check("planner card: ...not while it works", not r.typed_in(g))
        g._busy = False
        g.spec.session_id, sid = "f" * 32, g.spec.session_id
        kept = dict(ws.role_notes)
        win.planning.tick()
        check("planner card: ...nor into another conversation",
              not r.typed_in(g) and not ws.role_notes)
        g.spec.session_id = sid
        ws.role_notes.update(kept)
        with _swap((win.event_waits, "_hold", lambda _a, _w: "")):
            win.planning.tick()
            r.enter(g)
            win.planning.tick()
        check("planner card: ...once",
              r.typed_in(g).count("the Planner of the") == 1
              and not ws.role_notes, r.typed_in(g)[:300])
        click(g)
        check("planner card: Remove role keeps folder and conversation",
              m.planner(ws.id) is None and g.spec.session_id == sid
              and g.spec.cwd == str(r.work)
              and "took the Planner role off you"
              in ws.role_notes[g.spec.uid]["text"])
        check("planner card: nothing was typed into anyone else",
              not any(r.typed_in(a) for a in (c, other, r.by["Lead"])))
        assert mw


@outside_git()
def test_planner_ships_nothing():
    """The Planner's lane is no shipment, no event source and no reason for
    the Stop hook to ask for a commit."""
    from app import lanes
    with _app("ai-hive-planner-ship-", ("Lead", "Other", "Third")) as r:
        win, m, ws = r.win, r.win.manager, r.ws
        lead, other, third = r.agents
        for a in (other, third):
            _commit(a.spec.lane["root"], f"{a.spec.name}.txt", "x")
            _flag(a.spec.lane["root"])
        r.step()
        names = lambda: ([a.spec.name for a, _v in
                          win._finished_lanes(ws, lead)],
                         [x.name for x in win._auto_ship_lanes(ws, lead)],
                         [o.name for o in win.event_waits.options(third)])
        check("planner ships: an ordinary lane is in all three",
              names() == (["Other", "Third"], ["Other", "Third"],
                          ["Lead", "Other"]), names())
        m.set_planner(ws.id, other.id)
        check("planner ships: the Planner's is in none",
              names() == (["Third"], ["Third"], ["Lead"]), names())
        entry = next(e for _k, (_repo, es) in
                     win.lane_service._collect().items() for e in es
                     if e["uid"] == other.spec.uid)
        check("planner ships: the Stop hook sees a role",
              entry["role"] == lanes.PLANNER_ROLE)


@outside_git()
def test_planner_replace_integrator():
    """Replace integrator: named, confirmed, and for an agent without a lane
    only once its lane is there."""
    from app import lanes
    with _app("ai-hive-planner-repl-", ("Lead", "Other"),
              Claude="claude") as r:
        win, m, ws = r.win, r.win.manager, r.ws
        lead, other, c = r.by["Lead"], r.by["Other"], r.by["Claude"]
        r.step()
        info = win._integration_info(other)["role"]
        check("replace integrator: offered while another holds the role",
              info[0] == "Replace integrator…" and info[1]
              and "Lead" in info[2], info)
        m.set_auto_ship(ws.id, {"on": True, "all": True, "uids": [],
                                "sent": []})
        said, yes, moved = [], [False], []
        win._restart_in_place = lambda _w, a, why: moved.append(a.spec.name)
        win._confirm_replace_integrator = lambda a, b: (
            said.append((a.spec.name, b.spec.name)), yes[0])[1]
        win._toggle_integrator(ws.id, other)
        check("replace integrator: Cancel keeps the holder",
              m.integrator(ws.id) is lead and said == [("Other", "Lead")])
        lead._busy = True
        yes[0] = True
        win._toggle_integrator(ws.id, other)
        lead._busy = False
        check("replace integrator: a working one is not cut off",
              m.integrator(ws.id) is lead and "Lead" in r.said[-1][1])
        win._lane_pending.add(other.spec.uid)
        win._toggle_integrator(ws.id, other)
        win._lane_pending.discard(other.spec.uid)
        check("replace integrator: a lane that is still being made takes no "
              "role over", m.integrator(ws.id) is lead
              and "still being made" in r.said[-1][1], r.said[-1])
        win._toggle_integrator(ws.id, other)
        check("replace integrator: both change together, Auto-ship off",
              m.integrator(ws.id) is other and not ws.auto_ship["on"]
              and lead.spec.lane and not m.is_integrator(lead))
        check("replace integrator: both reopen their conversation with the "
              "new instructions", moved == ["Lead", "Other"]
              and not ws.role_notes, (moved, ws.role_notes))
        lead.stop_would_lose = lambda *_a: "command"
        win._toggle_integrator(ws.id, other)
        win._toggle_integrator(ws.id, lead)
        note = ws.role_notes.get(lead.spec.uid, {}).get("text", "")
        view = SimpleNamespace(done="d" * 40)
        with _swap((win, "_finished_lanes", lambda *_a: [(other, view)])):
            why = win._ship_state(ws, lead)[1]
        check("replace integrator: one whose restart would lose work is told "
              "in a message, and ships wait for it", "INTEGRATOR" in note
              and "Lead" not in moved[2:] and "told about its new role"
              in why, (moved, why, note[:80]))
        lead.stop_would_lose = lambda *_a: ""
        win._toggle_integrator(ws.id, other)
        # asleep, on a Claude Code that keeps its first instructions
        from app import providers
        lead.worker.is_running = lambda: False
        with _swap((providers, "claude_takes_fresh_prompt", lambda _p: False),
                   (lead, "is_asleep", lambda: True),
                   (win, "_finished_lanes", lambda *_a: [(other, view)])):
            win._toggle_integrator(ws.id, lead)
            win.planning.tick()
            check("replace integrator: a sleeping one that can't take them on "
                  "a resume is told once it is awake, before any ship",
                  "INTEGRATOR" in ws.role_notes[lead.spec.uid]["text"]
                  and not r.typed_in(lead)
                  and "Wake it" in win._ship_state(ws, lead)[1])
        lead.worker.is_running = lambda: True
        r.enter(other)     # its own role message went in
        win._toggle_integrator(ws.id, other)

        # an agent without a lane
        sid = c.spec.session_id
        c.worker.is_running = lambda: False
        yes[0] = False
        win._confirm_integrator_adopt = lambda a: yes[0]
        win._toggle_integrator(ws.id, c)
        check("replace integrator: cancelling the move changes nothing",
              m.integrator(ws.id) is other and not c.spec.lane
              and c.spec.session_id == sid)
        yes[0] = True

        def fail(*_a, **_k):
            raise lanes.LaneError("git", "no room")
        with _swap((lanes, "create_lane", fail)):
            win._toggle_integrator(ws.id, c)
            check("replace integrator: ...and the holder keeps the role "
                  "while the lane is made", m.integrator(ws.id) is other)
            win.lane_ops.drain()
        check("replace integrator: a lane that fails keeps it for good",
              m.integrator(ws.id) is other and not c.spec.lane
              and not win._integrator_replaces)
        c.spec.session_id = sid
        win._integrator_handoff[c.spec.uid] = "Background: it did X."
        win._toggle_integrator(ws.id, c)
        win.lane_ops.drain()
        check("replace integrator: with its lane there, it takes over in a "
              "new conversation", m.integrator(ws.id) is c
              and c.spec.lane and c.spec.session_id != sid
              and "INTEGRATOR" in c.spec.system_prompt, c.spec.lane)
        check("replace integrator: the approved summary waits for it",
              ws.role_notes.get(c.spec.uid, {}).get("text")
              == "Background: it did X.")
        c.spec.session_id = "a" * 32
        c._busy = True
        win.planning.tick()
        c.spec.session_id = "b" * 32
        c._busy = False
        win.planning.tick()
        check("replace integrator: ...and never goes into a later one",
              c.spec.uid not in ws.role_notes and not r.typed_in(c),
              ws.role_notes)


CODEX_BOX = "\x1b[2J\x1b[H\x1b[1m\u203a\x1b[22m "
CODEX_EMPTY = CODEX_BOX + "\x1b[2mAsk Codex to do anything\x1b[0m\x1b[1;3H"


@outside_git()
def test_other_cli_integrator():
    """Any AI CLI can be the integrator. Codex ships every way Claude does;
    one whose screen can't show an open approval ships only on the user's
    click, and none but Claude ever has its box cleared."""
    from .lanes import _lane_for
    with _app("ai-hive-cli-lead-", ("Lead", "Work"), Cody="openai",
              Gem="gemini", Gro="grok") as r:
        win, m, ws = r.win, r.win.manager, r.ws
        r.step()
        cody, gem, gro = (r.by[n] for n in ("Cody", "Gem", "Gro"))
        for a in (cody, gem, gro):
            lane = _lane_for(r.work, a.spec.name, a.spec.uid)
            assert m.set_agent_lane(ws.id, a.id, lane, lane["root"])
        box = win._card_for_agent(cody.id).terminal
        box.feed(CODEX_EMPTY)
        moved = []
        win._restart_in_place = lambda _w, a, why: moved.append(a.spec.name)
        win._confirm_replace_integrator = lambda *_a: True
        win._confirm_ship = lambda *_a: r.asked.append("ship") or True
        _commit(r.by["Work"].spec.lane["root"], "work.txt", "done")
        flag = _flag(r.by["Work"].spec.lane["root"])
        r.step()

        def note(a):
            return ws.role_notes.get(a.spec.uid, {}).get("text", "")

        def told(a):
            m.set_role_note(ws.id, a.spec.uid, "")

        win._toggle_integrator(ws.id, cody)
        check("cli integrator: Codex takes the role, its instructions in its "
              "launch and in its conversation", m.integrator(ws.id) is cody
              and "INTEGRATOR" in cody.spec.system_prompt
              and "Cody" in moved and "INTEGRATOR" in note(cody)
              and "INTEGRATOR" not in r.by["Lead"].spec.system_prompt,
              (moved, note(cody)[:80]))
        told(cody)
        cody.spec.model = "gpt-6.2-sol"
        cody._live_model, cody._live_effort = "GPT-6.2 Sol", "high"
        now = win.plans.desk(ws.id).dispatcher.integrator_now()
        check("cli integrator: a plan reads a Codex one's own model",
              (now.provider, now.model, now.effort)
              == ("openai", "gpt-6.2-sol", "high"), now)
        offer = win._auto_ship_offer(ws, cody)
        check("cli integrator: Codex may auto-ship", offer[1]
              and not m.click_only(cody), offer)
        only = frozenset([r.by["Work"].spec.uid])
        done = win._ship_state(ws, cody, only=only)[0]
        from app import auto_ship
        sig = sorted((auto_ship.lane_key(a.spec.lane["root"]), v.done)
                     for a, v in done)
        check("cli integrator: a Codex box seen empty holds nothing back",
              len(sig) == 1 and sig[0][1] == flag
              and win._auto_ship_hold(ws, cody, only, sig)[1] == "",
              win._auto_ship_hold(ws, cody, only, sig))
        cody.mark_limit_blocked(None, from_startup=False)
        check("cli integrator: a usage limit behind that empty box holds "
              "Auto-ship",
              "usage limit" in win._auto_ship_hold(ws, cody, only, sig)[1])
        cody.clear_limit_block()
        box.feed(CODEX_BOX + "half a thought")
        check("cli integrator: text in it holds Auto-ship",
              "input box" in win._auto_ship_hold(ws, cody, only, sig)[1])
        cody.write("x")
        cody._busy = False
        cody.worker.writes.clear()
        win._ship_lanes(ws.id, cody)
        check("cli integrator: ...and a click, which clears nothing there",
              not r.typed_in(cody) and "unsent text" in r.said[-1][1],
              (r.typed_in(cody), r.said[-1:]))
        box.feed(CODEX_EMPTY)
        win._ship_lanes(ws.id, cody)
        check("cli integrator: an empty one gets the request",
              flag[:12] in r.typed_in(cody), r.typed_in(cody))
        r.enter(cody)

        from app import staged_ship as ss
        seq = ss.Sequence(cody.spec.uid, "main", [], approved_at=1.0)
        seq.status = ss.PAUSED
        with _swap((win.staged_ships, "sequence", lambda _w: seq),
                   (m, "integrator", lambda _w: gro)):
            why = win.staged_ships.resume(ws.id)
        check("cli integrator: paused stages don't go on with Grok",
              "only" in why and seq.status == ss.PAUSED, why)
        gro.write("x")
        gro._busy = False
        win._toggle_integrator(ws.id, gro)
        check("cli integrator: a possible draft holds Grok's role, since its "
              "message would go in later", m.integrator(ws.id) is cody
              and "unsent text" in r.said[-1][1], r.said[-1])
        gro.write("\r")
        gro._busy = False
        gro._close_awaited_turn()
        gro.worker.writes.clear()
        check("cli integrator: the dialog has the user look for an approval",
              "asking for an approval" in win.planning._how_told(gro)
              and "approval" not in win.planning._how_told(cody))
        win._toggle_integrator(ws.id, gro)
        check("cli integrator: Grok is told in a message",
              m.integrator(ws.id) is gro and "Gro" not in moved
              and "INTEGRATOR" in note(gro), note(gro)[:80])
        told(gro)
        offer = win._auto_ship_offer(ws, gro)
        check("cli integrator: Grok's chip says why it has no Auto-ship",
              not offer[1] and "approval" in offer[2], offer)
        win._edit_auto_ship(ws.id, gro)
        check("cli integrator: ...and no other way in opens it",
              r.said[-1][0] == "Auto-ship not available"
              and "click" in win._auto_ship_hold(ws, gro, only, sig)[1]
              and not ws.auto_ship["on"], r.said[-1])
        desk = win.plans.desk(ws.id)
        check("cli integrator: a plan can't ship through it",
              desk.dispatcher._can_ship(
                  SimpleNamespace(target=gro.spec.lane["base"]), gro,
                  str(r.work)).ok is False
              and cody in desk.can_lead() and gro not in desk.can_lead())
        r.asked.clear()
        win._ship_skip_confirm = True
        win._ship_lanes(ws.id, gro)
        check("cli integrator: a click ships, and always asks first",
              r.asked == ["ship"] and flag[:12] in r.typed_in(gro),
              (r.asked, r.said[-1:]))
        r.enter(gro)

        r.answer, r.asked[:] = False, []
        win._toggle_integrator(ws.id, gro)
        check("cli integrator: removing Grok's role asks, and Cancel keeps "
              "it", m.integrator(ws.id) is gro and len(r.asked) == 1
              and "approval" in r.asked[0][1], r.asked)
        r.answer = True
        win._toggle_integrator(ws.id, gro)
        r.answer = False
        win._toggle_integrator(ws.id, gem)
        check("cli integrator: so does giving it to Gemini",
              m.integrator(ws.id) is None and len(r.asked) == 3, r.asked)
        r.answer = True
        win._toggle_integrator(ws.id, gem)
        rules = (Path(gem.spec.extra_dirs[-1]) / "AGENTS.md").read_text(
            encoding="utf-8")
        check("cli integrator: Gemini's rules file is the integrator's, and "
              "the message points there", "INTEGRATOR" in rules
              and "AGENTS.md" in note(gem), note(gem))


# ------------------------------------------------------- draft to final ---

@outside_git()
def test_planner_consultation():
    """New plan, one consultation, the advice back, the final file: each only
    by a click, each model once."""
    from app import consult
    from app.widgets import plan_window as pw
    with _app("ai-hive-planner-consult-", Claude="claude",
              Bystander="claude") as r:
        win, m, ws, p = r.win, r.win.manager, r.ws, r.win.planning
        c = r.by["Claude"]
        m.set_planner(ws.id, c.id)
        had = _saved_ws(r)["reviewers"]
        calls, gate, bad = [], [False], set()

        def ask(row, text, _program, _env, _started, **_k):
            calls.append((row, text))
            while gate[0]:
                time.sleep(0.02)
            if row["model"] in bad:
                return "", "It ran out of usage."
            return f"Advice of {row['model']} {row['effort']}", ""
        p.ask = ask

        # New plan
        dlg = pw.NewPlanDialog(win.plans.desk(ws.id), win)
        dlg.goal.setPlainText("Search my chats")
        check("planner flow: New plan starts on the Planner",
              dlg.agents.currentData() == c.id and dlg._to_planner()
              and dlg.crew.isVisibleTo(dlg))
        c._busy = True
        dlg._picked()
        check("planner flow: one that is busy says why and names the way "
              "out", "pick another agent" in dlg.problem.text(),
              dlg.problem.text())
        dlg._send()
        c._busy = False
        check("planner flow: ...and gets nothing", not r.typed_in(c)
              and not ws.drafts)
        dlg._send()
        r.enter(c)
        d = ws.drafts[-1]
        brief = r.typed_in(c)
        check("planner flow: the brief names the exact files, in .aihive",
              Path(d.folder).is_dir() and Path(d.folder).parent
              == Path(ws.board.dir) / "plans" and all(
                  d.file(n) in brief for n in (
                      consult.DRAFT_FILE, consult.ADVICE_FILE,
                      consult.FINAL_FILE)), brief[:400])
        check("planner flow: ...and who integrates here now",
              "integrator now is claude /" in brief)
        check("planner flow: git sees none of it",
              ".aihive" not in _git(r.work, "status", "--porcelain"))

        # Preview
        win._on_lane_action(ws.id, c.id, "draft")
        w = p.windows[ws.id]
        check("planner flow: no draft yet is said, with nothing to send",
              "not written the draft" in w.head.text()
              and w.consult_btn.isHidden())
        Path(d.path).write_text(_draft(), encoding="utf-8")
        w.look()
        check("planner flow: the preview shows the plan and sends nothing",
              "Workspace search" in w.head.text()
              and "Stage 1: Foundation" in w.page.toPlainText()
              and "##" not in w.page.toPlainText()
              and not calls, w.page.toPlainText()[:200])

        # the picker
        picks = [None]
        p.ask_collaborators = lambda *_a: picks[0]
        w.consult_btn.click()
        check("planner flow: closing the picker leaves the draft pending",
              not calls and d.last is None and not d.skipped)
        picks[0] = ([SOL, SOL_LOW, NEON], False)
        w.consult_btn.click()
        check("planner flow: saving a list is not sending a draft",
              not calls and ws.collaborators == [SOL, SOL_LOW, NEON]
              and w.consult_btn.text() == "Consult 3 models now")
        picks[0] = ([NEON], True)
        p.edit_collaborators(ws.id, w, d)
        check("planner flow: a list for one plan leaves the workspace's",
              d.models(ws.collaborators) == [NEON]
              and ws.collaborators == [SOL, SOL_LOW, NEON])
        d.override = None
        w.look()

        # a file that moved on since the preview
        Path(d.path).write_text(_draft(old="newest first", new="oldest "
                                       "first"), encoding="utf-8")
        w.consult_btn.click()
        check("planner flow: a draft nobody looked at is not sent",
              not calls and "changed since" in w.note.text())
        w.look()

        # the consultation
        bad.add(NEON["model"])
        gate[0] = True
        disk = []
        real = win._save_now
        win._save_now = lambda: (real(), disk.append([
            x.state for x in d.last.calls] if d.last else []))[0]
        w.consult_btn.click()
        check("planner flow: all are asked at once, saved before the first",
              disk[0] == [consult.ASKED] * 3 and _wait(
                  lambda: len(calls) == 3) and not w.stop_btn.isHidden())
        check("planner flow: the same draft to each, with what was picked",
              sorted(str(x) for x, _t in calls)
              == sorted(map(str, (SOL, SOL_LOW, NEON)))
              and len({t for _x, t in calls}) == 1
              and "oldest first" in calls[0][1])
        w._consult()
        check("planner flow: no second one beside it", len(calls) == 3)
        check("planner flow: the role can't move under it",
              "still reading" in p.leaving_hold(ws, c))
        Path(d.path).write_text(_draft(), encoding="utf-8")
        gate[0] = False
        check("planner flow: the answers land", _wait(
            lambda: not d.last.running()))
        check("planner flow: a missing answer is named, and holds the advice",
              [x.state for x in d.last.calls]
              == [consult.DONE, consult.DONE, consult.FAILED]
              and "ran out of usage" in w.models.text()
              and w.send_btn.isHidden() and not w.retry_btn.isHidden()
              and not w.go_on_btn.isHidden(), w.models.text())
        bad.clear()
        r.answer = False
        w.look()
        w.retry_btn.click()
        check("planner flow: a retry on a changed draft says which revision "
              "it sends", len(calls) == 3
              and d.last.revision[:12] in r.asked[-1][1], r.asked[-1])
        r.answer = True
        w.retry_btn.click()
        _wait(lambda: not d.last.running())
        check("planner flow: Retry missing only asks just that one, with "
              "the same model and draft", len(calls) == 4
              and calls[3][0] == NEON and calls[3][1] == calls[0][1]
              and d.last.ready() and len(d.consultations) == 1)

        # back to the Planner, on a draft that changed meanwhile
        w.look()
        typed = len(c.worker.writes)
        shown = []
        p.show_changes = lambda _d, now, _p: (shown.append(now), False)[1]
        w.send_btn.click()
        check("planner flow: a changed draft is shown before its old advice "
              "goes back", len(shown) == 1 and not w.tabs["changes"]
              .isHidden() and len(c.worker.writes) == typed)
        p.show_changes = lambda *_a: True
        c._busy = True
        w.send_btn.click()
        check("planner flow: a busy Planner gets nothing",
              len(c.worker.writes) == typed and "can't take it"
              in w.note.text(), w.note.text())
        c._busy = False
        sid, c.spec.session_id = c.spec.session_id, "0" * 32
        r.answer = False
        w.send_btn.click()
        check("planner flow: nor does another conversation, unasked",
              len(c.worker.writes) == typed
              and r.asked[-1][0] == "Another conversation")
        c.spec.session_id, r.answer = sid, True
        w.send_btn.click()
        r.enter(c)
        told = "".join(c.worker.writes[typed:])
        advice = Path(d.file(consult.ADVICE_FILE)).read_text(encoding="utf-8")
        check("planner flow: the Planner gets one line, the file the advice",
              told.count(d.file(consult.ADVICE_FILE)) == 1
              and "Advice of" not in told and "has changed since" in told
              and d.file(consult.FINAL_FILE) in told
              and all(f"Advice of {x['model']}" in advice
                      for x in (SOL, NEON))
              and d.last.revision[:12] in advice and d.last.sent, told)
        check("planner flow: no model is asked by any of that",
              len(calls) == 4)
        r.answer = False
        w._consult()
        check("planner flow: another round only by a click that says so",
              len(calls) == 4 and r.asked[-1][0] == "Consult again"
              and d.last.revision not in r.asked[-1][1]
              and consult.revision(w.source)[:12] in r.asked[-1][1])
        r.answer = True

        # the same text again: only a model that has not answered it
        now = Path(d.path).read_text(encoding="utf-8")
        Path(d.path).write_text(d.last.source, encoding="utf-8")
        w.look()
        asked = len(r.asked)
        w._consult()
        check("planner flow: a draft everybody answered goes to nobody again",
              len(calls) == 4 and len(r.asked) == asked
              and "nobody was asked again" in w.note.text(), w.note.text())
        m.set_collaborators(ws.id, [SOL, SOL_LOW, NEON, SPARK])
        w._consult()
        _wait(lambda: not d.last.running())
        check("planner flow: a model picked later reads it alone, the "
              "answers there stay", len(calls) == 5 and calls[4][0] == SPARK
              and calls[4][1] == calls[0][1] and len(d.consultations) == 1
              and [x.state for x in d.last.calls] == [consult.DONE] * 4,
              (len(calls), d.last.calls))
        # one that failed, replaced by another: the old pick is out of it
        OTHER = {**SPARK, "effort": "low"}
        d.last.calls[3].state = consult.FAILED
        m.set_collaborators(ws.id, [SOL, SOL_LOW, NEON, OTHER])
        w._consult()
        _wait(lambda: not d.last.running())
        check("planner flow: a failed model the user replaced is not waited "
              "for or asked again", [x[0] for x in calls[5:]] == [OTHER]
              and [x.row() for x in d.last.calls] == [SOL, SOL_LOW, NEON, OTHER]
              and d.last.ready(), d.last.calls)
        # another round, then the first text once more
        first = d.last
        Path(d.path).write_text(now, encoding="utf-8")
        w.look()
        w._consult()
        _wait(lambda: not d.last.running())
        n = len(calls)
        Path(d.path).write_text(first.source, encoding="utf-8")
        w.look()
        w._consult()
        check("planner flow: a change taken back shows the advice on that "
              "text again", d.last is first and len(calls) == n
              and len(d.consultations) == 2
              and "nobody was asked again" in w.note.text()
              and first.revision[:12] in Path(d.file(consult.ADVICE_FILE))
              .read_text(encoding="utf-8"), w.note.text())
        del calls[4:]
        m.set_collaborators(ws.id, [SOL, SOL_LOW, NEON])
        Path(d.path).write_text(now, encoding="utf-8")
        w.look()

        # the final file
        check("planner flow: nothing to open before there is a final file",
              w.open_btn.isHidden() and p.open_final(ws.id, d, w))
        final = Path(d.file(consult.FINAL_FILE))
        final.write_text(_draft("final", "- agent: build", "- agent: ghost"),
                         encoding="utf-8")
        seen = []
        with _swap((pw.TextDialog, "exec", lambda s: seen.append(
                s.text.toPlainText()))):
            p.open_final(ws.id, d, w)
        desk = win.plans.desk(ws.id)
        check("planner flow: a malformed one gets the import's errors and "
              "stays", "ghost" in seen[0] and final.is_file()
              and desk.plan is None)
        final.write_text(_draft("final"), encoding="utf-8")
        n = len(ws.agents)
        with _swap((desk.dispatcher, "_can_ship", lambda *_a:
                    __import__("app.plan_contracts", fromlist=["Check"])
                    .Check(True))):
            p.open_final(ws.id, d, w)
        check("planner flow: a good one is in Plans, unapproved and "
              "unstarted", desk.plan is not None and desk.run is None
              and desk.store.load(ws.id).approved == ""
              and len(ws.agents) == n)

        # skipping, on another draft
        assert p.begin(ws.id, c, "Something else") == ""
        r.enter(c)
        d2 = ws.drafts[-1]
        Path(d2.path).write_text(_draft(), encoding="utf-8")
        w.look(d2)
        c._busy = True
        w.skip_btn.click()
        c._busy = False
        check("planner flow: a skip the Planner could not take can be "
              "clicked again", not d2.skipped and w.note.text()
              and not w.skip_btn.isHidden(), w.note.text())
        w.skip_btn.click()
        r.enter(c)
        check("planner flow: skipping is recorded and asks no model",
              d2.skipped == consult.revision(_draft()) and d2.last is None
              and "skipped by user" in w.models.text() and len(calls) == 4)
        check("planner flow: the code reviewers are what they were",
              _saved_ws(r)["reviewers"] == had)
        check("planner flow: nobody else got a word", not any(
            r.typed_in(a) for a in ws.agents if a is not c))

        # a restart in the middle of a call
        gate[0] = True
        w.consult_btn.click()
        _wait(lambda: len(calls) == 7)
        back = consult.load(_saved_ws(r)["drafts"])
        check("planner flow: after a restart an open call is unsure and the "
              "finished ones are kept",
              {x.state for x in back[-1].last.calls} == {consult.UNSURE}
              and back[0].last.ready() and len(calls) == 7)
        gate[0] = False
        _wait(lambda: not d2.last.running())


@outside_git()
def test_planner_sweep():
    """The Planner runs aihive-consult by itself: every Collaborator reads the
    draft once, a changed draft goes round again with what was decided, and
    nothing that is settled comes back. Its final plan is then in Plans,
    unconfirmed, without anyone picking a file."""
    import io
    import threading
    from contextlib import redirect_stdout
    from app import consult, consult_command, plans
    from app.widgets import plan_window as pw
    with _app("ai-hive-planner-sweep-", Claude="claude") as r:
        win, m, ws, p = r.win, r.win.manager, r.ws, r.win.planning
        c = r.by["Claude"]
        pointer = c.spec.env[consult.CONSULT_ENV]
        calls, bad = [], set()

        def ask(row, text, *_a, **_k):
            calls.append((row, text))
            return (("", "It ran out of usage.") if row["model"] in bad
                    else (f"Advice {len(calls)}", ""))
        p.ask = ask

        def command(**kw):
            """The real command, in a thread, while AI Hive ticks."""
            out, code = io.StringIO(), []
            old = os.environ.get(consult.CONSULT_ENV)
            os.environ[consult.CONSULT_ENV] = pointer

            def run():
                code.append(consult_command.main([], **kw))
            with redirect_stdout(out):
                t = threading.Thread(target=run, daemon=True)
                t.start()
                until = time.monotonic() + 20
                while t.is_alive() and time.monotonic() < until:
                    p.tick()
                    pump(30)
                t.join(1)
            if old is None:
                os.environ.pop(consult.CONSULT_ENV)
            else:
                os.environ[consult.CONSULT_ENV] = old
            return (code or [None])[0], out.getvalue()

        code, said = command()
        check("planner sweep: an agent with no draft is told so", code == 2
              and "no draft open" in said and not calls, said)
        m.set_planner(ws.id, c.id)
        m.set_collaborators(ws.id, [SOL, NEON])
        dlg = pw.NewPlanDialog(win.plans.desk(ws.id), win)
        dlg.goal.setPlainText("Search my chats")
        dlg._send()
        r.enter(c)
        d = ws.drafts[-1]
        check("planner sweep: its brief has it run the command, after the "
              "user confirmed", consult.COMMAND in r.typed_in(c)
              and "confirm" in r.typed_in(c))
        code, said = command()
        check("planner sweep: no draft yet asks nobody", code == 1
              and "no draft at" in said and not calls, said)
        Path(d.path).write_text("# Nope\n", encoding="utf-8")
        code, said = command()
        check("planner sweep: nor does a broken one", code == 1
              and "format problems" in said and not calls, said)

        Path(d.path).write_text(_draft(), encoding="utf-8")
        bad.add(NEON["model"])
        code, said = command()
        check("planner sweep: one that gave no answer is named, and the user "
              "decides", len(calls) == 2 and code == 0
              and "ran out of usage" in said and "ask whether to" in said,
              said)
        bad.clear()
        code, said = command()
        check("planner sweep: running it again asks only that one",
              len(calls) == 3 and calls[-1][0] == NEON
              and "Not everyone answered" not in said
              and consult.RULES in said, said)
        code, said = command()
        check("planner sweep: an unchanged draft is never sent twice",
              len(calls) == 3 and code == 0 and "exactly as it is now" in said,
              (len(calls), code, said))
        # a virus scanner holds each of the two files for a moment
        real, held = consult.write, []

        def locked_answer(path, text):
            if "consult.request" not in path and len(held) < 3:
                held.append(path)
                raise PermissionError(13, "in use")
            real(path, text)
        with _swap((consult, "write", locked_answer)):
            code, said = command()
        check("planner sweep: an answer that can't be written yet still "
              "arrives", len(held) == 3 and code == 0
              and "exactly as it is now" in said, (len(held), code, said[:200]))
        request = Path(d.folder) / consult.REQUEST_FILE
        request.write_text(json.dumps({"id": "ab" * 16}), encoding="utf-8")

        def locked(*_a, **_k):
            raise PermissionError(13, "in use")
        consult.open = locked       # shadows the builtin in that module
        try:
            first = consult.take_request(str(request))
        finally:
            del consult.open
        check("planner sweep: a request that can't be read yet is kept",
              first == "" and request.exists()
              and consult.take_request(str(request)) == "ab" * 16
              and not request.exists())
        check("planner sweep: the advice is the Planner's to judge, and the "
              "user gets recommendations",
              "recommend" in consult.RULES.lower()
              and c.typed_tasks() == 1)

        Path(d.path).write_text(_draft(old="newest first", new="oldest "
                                       "first"), encoding="utf-8")
        code, said = command()
        again = calls[-1][1]
        check("planner sweep: a changed draft goes round again with what "
              "changed", len(calls) == 5 and code == 0
              and "+" in again and "oldest first" in again
              and "already" in again.lower() and len(d.consultations) == 2,
              again[:600])
        Path(d.path).write_text(_draft(), encoding="utf-8")
        code, said = command()
        check("planner sweep: a change taken back asks nobody again, the "
              "first round answers", len(calls) == 5 and code == 0
              and len(d.consultations) == 2 and "Advice 1" in said, said[:300])
        check("planner sweep: ...and is the round the preview and advice.md "
              "show", d.last.revision == consult.revision(_draft())
              and "Advice 1" in Path(d.file(consult.ADVICE_FILE)).read_text(
                  encoding="utf-8"))
        Path(d.path).write_text(_draft(old="newest first", new="oldest "
                                       "first"), encoding="utf-8")

        code, said = command()
        check("planner sweep: ...and back once more, its own round",
              len(calls) == 5 and code == 0 and "Advice 4" in said
              and d.last.revision == consult.revision(d.read()), said[:300])

        # the user sends the Planner back to this draft after a newer one
        newer = p._new_draft(ws, "Something else")
        Path(newer.folder).mkdir(parents=True, exist_ok=True)
        ws.drafts.append(newer)
        p._point(ws)
        before = json.loads(Path(pointer).read_text(encoding="utf-8"))
        said = p.send_advice(ws.id, d, win)
        r.enter(c)
        check("planner sweep: the command follows the draft the Planner was "
              "sent back to", said == "" and before["folder"] == newer.folder
              and json.loads(Path(pointer).read_text(encoding="utf-8"))
              ["folder"] == d.folder and ws.drafts[-1] is d, said)
        check("planner sweep: nothing of it is left in the folder",
              not list(Path(d.folder).glob("consult.*")),
              os.listdir(d.folder))

        # a file the user only looks at, while the Planner writes this one
        from app.widgets import planning as pl
        other = r.tmp / "other.hive.md"
        other.write_text(_draft(), encoding="utf-8")
        with _swap((pl.QFileDialog, "getOpenFileName", staticmethod(
                lambda *_a, **_k: (str(other), "")))):
            looked = p.choose(ws.id, win)
        p._point(ws)
        check("planner sweep: a draft opened to look at is not the one the "
              "command sends", looked in ws.drafts and ws.drafts[-1] is d
              and json.loads(Path(pointer).read_text(encoding="utf-8"))
              ["folder"] == d.folder)

        # the final plan
        desk = win.plans.desk(ws.id)
        final = Path(d.file(consult.FINAL_FILE))
        final.write_text(_draft("final")[:300], encoding="utf-8")
        p.tick(), p.tick()
        check("planner final: half a file is not shown", desk.plan is None)
        final.write_text(_draft("final"), encoding="utf-8")
        p.tick()
        check("planner final: nor one that may still be written",
              desk.plan is None)
        p.tick()
        btn = win._pages[ws.id].plans_btn
        check("planner final: then it is in Plans by itself, and the button "
              "says so", desk.plan is not None and desk.unseen
              and btn.property("plan") == "ready",
              (desk.message, btn.property("plan")))
        check("planner final: nothing is confirmed or started",
              desk.store.load(ws.id).approved == "" and desk.run is None)
        btn.click()
        w = win.plans.windows[ws.id]
        check("planner final: its window opens on the plan",
              w.page.isVisible()
              and "Workspace search" in w.reader.view.toPlainText()
              and not desk.unseen and btn.property("plan") != "ready")

        # the same plan once more, and the file the user saw before it
        desk.picks = {"filters": (SPARK, [SOL_LOW])}
        final.write_text(_draft("final", "newest first", "oldest first"),
                         encoding="utf-8")
        p.tick(), p.tick()
        t = desk.plan.task("filters")
        check("planner final: written again it replaces the plan and keeps "
              "the models the user picked", "oldest first" in desk.plan.source
              and desk.plan.reviewer_list(t.reviewers) == [SOL_LOW], t)
        had = desk.plan
        p.tick(), p.tick()
        check("planner final: an unchanged file is taken once",
              desk.plan is had)
        check("planner final: what was taken is remembered",
              _saved_ws(r)["drafts"][-1]["final"] == d.final
              and plans.parse(final.read_text(encoding="utf-8")).plan)


@outside_git()
def test_planner_sweep_models():
    """Without a pick, Astra checks a plan. Without Astra the user is asked,
    and no other model stands in."""
    from app import collaborators as co
    from app import consult, session_hook
    check("collaborators: Opus 5.6 builds and Astra 6.3 checks by default",
          co.DEFAULT_DOER == {"provider": "claude",
                              "model": "claude-opus-5-6", "effort": "high"}
          and co.DEFAULT_ADVISER == {"provider": "openai",
                                     "model": "gpt-6.3-astra",
                                     "effort": "high"})
    with _swap((co, "missing", lambda _row: "")):
        check("collaborators: with no pick it is the usual one",
              co.picked([]) == [co.DEFAULT_ADVISER]
              and co.picked([SOL]) == [SOL])
    with _swap((co, "missing", lambda _row: "Codex is not installed.")):
        check("collaborators: nobody stands in for it", co.picked([]) == [])
        with _app("ai-hive-planner-nobody-", Claude="claude") as r:
            ws, p = r.ws, r.win.planning
            r.win.manager.set_planner(ws.id, r.by["Claude"].id)
            p._usual = (0.0, [])
            d = p._new_draft(ws, "Search")
            ws.drafts.append(d)
            Path(d.folder).mkdir(parents=True, exist_ok=True)
            Path(d.path).write_text(_draft(), encoding="utf-8")
            ok, said = p._next_round(ws, d)
            check("planner sweep: no usual model asks the user who checks it",
                  not ok and "not installed" in said
                  and "user" in said.lower() and d.last is None, said)
    check("planner sweep: exactly its two commands run without asking",
          session_hook.PLANNER_COMMANDS
          == (consult.NEW_COMMAND, consult.COMMAND)
          and session_hook.PLANNER_ALLOW_RULES == tuple(
              f"{shell}({c})" for c in (consult.NEW_COMMAND, consult.COMMAND)
              for shell in ("Bash", "PowerShell")))


@outside_git()
def test_planner_in_chat():
    """The user just tells the Planner what to build. It gets its files and
    instructions by its own command, and sends nobody to New plan."""
    import io
    import threading
    from contextlib import redirect_stdout
    from app import collaborators, consult, coordination, plan_check
    told = coordination.planner_text("W", "P", "C:/x/board.md")
    check("planner chat: asked for something, it begins by itself",
          consult.NEW_COMMAND in told and "tell the user to use" not in told
          and "Never send the user there" in told
          and "separate plan" in told, told)
    with _app("ai-hive-planner-chat-", Claude="claude") as r:
        m, ws, p = r.win.manager, r.ws, r.win.planning
        c = r.by["Claude"]

        def command(run=lambda: plan_check.main(["new"])):
            out, code = io.StringIO(), []
            with redirect_stdout(out):
                t = threading.Thread(target=lambda: code.append(run()),
                                     daemon=True)
                t.start()
                until = time.monotonic() + 20
                while t.is_alive() and time.monotonic() < until:
                    p.tick()
                    pump(30)
                t.join(1)
            return (code or [None])[0], out.getvalue()
        old = os.environ.get(consult.CONSULT_ENV)
        os.environ[consult.CONSULT_ENV] = c.spec.env[consult.CONSULT_ENV]
        try:
            code, said = command()
            check("planner chat: an agent that is not the Planner gets no "
                  "files", code == 2 and "Make planner" in said
                  and not ws.drafts, said)
            m.set_planner(ws.id, c.id)
            p._timer.stop()
            p.start()
            check("planner chat: AI Hive listens before there is any draft",
                  p._timer.isActive())
            p.tick()
            code, said = command()
            d = ws.drafts[-1] if ws.drafts else None
            check("planner chat: the Planner gets a folder and its "
                  "instructions, and nothing is typed into it",
                  code == 0 and d is not None
                  and d.file(consult.BRIEF_FILE) in said
                  and not r.typed_in(c), said)
            brief = Path(d.file(consult.BRIEF_FILE)).read_text(
                encoding="utf-8")
            check("planner chat: they name the files and go by the chat",
                  all(d.file(n) in brief for n in (
                      consult.DRAFT_FILE, consult.FINAL_FILE,
                      consult.DECISIONS_FILE)) and "told you in our chat"
                  in brief and "asking me what I want" not in brief,
                  brief[:600])
            check("planner chat: the draft is the Planner's, and kept",
                  (d.planner, d.session) == (c.spec.uid, c.spec.session_id)
                  and len(_saved_ws(r)["drafts"]) == 1)
            check("planner chat: git sees none of it, and no request is left",
                  ".aihive" not in _git(r.work, "status", "--porcelain")
                  and not list(Path(ws.board.dir).glob("newplan.*"))
                  and not list(Path(ws.board.dir).glob("consult.*")))
            Path(d.path).write_text(_draft(), encoding="utf-8")
            r.win._on_lane_action(ws.id, c.id, "draft")
            check("planner chat: the draft goes by its title",
                  "Workspace search" in p.windows[ws.id].pick.itemText(0))
            code, said = command()
            check("planner chat: a separate plan gets a folder of its own",
                  code == 0 and len(ws.drafts) == 2
                  and ws.drafts[-1].folder != d.folder
                  and Path(d.path).read_text(encoding="utf-8") == _draft(),
                  said)
            # the user goes back to the first one and confirms it
            from app import consult_command
            from app.widgets import planning as pl
            other, calls = ws.drafts[-1], []
            p.ask = lambda row, text, *_a, **_k: (
                calls.append(text), ("Advice", ""))[1]
            m.set_collaborators(ws.id, [SOL])
            def save(draft, text, at):
                Path(draft.path).write_text(text, encoding="utf-8")
                os.utime(draft.path, (at, at))
            now = time.time()
            order = list(ws.drafts)
            code, said = command(lambda: consult_command.main([]))
            check("planner chat: back at an earlier plan, its draft is the "
                  "one that is checked, not the newest", code == 0
                  and len(calls) == 1 and "Advice" in said
                  and d.last is not None and other.last is None, said)
            save(other, _draft(old="newest first", new="oldest first"),
                 now + 10)
            save(d, _draft(old="newest first", new="by name"), now + 20)
            save(other, Path(other.path).read_text(encoding="utf-8"),
                 now + 30)
            code, said = command(lambda: consult_command.main([]))
            check("planner chat: one saved again unchanged, as it is told "
                  "to, goes before another that was changed", code == 0
                  and len(calls) == 2 and "oldest first" in calls[1]
                  and other.last is not None
                  and len(d.consultations) == 1, said)
            check("planner chat: neither moves the plans' order",
                  ws.drafts == order)

            # the earlier plan is finished and started, the newer a draft
            plan_desk, got = r.win.plans, []
            final = Path(d.file(consult.FINAL_FILE))
            final.write_text(_draft("final"), encoding="utf-8")
            p.tick(), p.tick()
            shown = plan_desk.desk(ws.id).plan
            run = ["run-1"]
            with _swap((plan_desk, "going", lambda _ws: bool(run[0])),
                       (p, "_run_id", lambda _ws: run[0]),
                       (plan_desk, "receive",
                        lambda _w, plan, again: got.append((plan, again)))):
                final.write_text(_draft("final", "newest first",
                                        "oldest first"), encoding="utf-8")
                p.tick(), p.tick()
                check("planner chat: a new version of the plan that runs is "
                      "shown, whichever plan is newest", shown is not None
                      and len(got) == 1 and got[0][1]
                      and "oldest first" in got[0][0].source, got)
                side = Path(other.file(consult.FINAL_FILE))
                side.write_text(_draft("final"), encoding="utf-8")
                p.tick(), p.tick()
                check("planner chat: another plan waits until that is over",
                      len(got) == 1 and not other.final)
                p.open_final(ws.id, other, r.win)
                check("planner chat: opening it beside the running one "
                      "changes nothing about which runs",
                      p._in_plans(ws) is d)
                kept = consult.load(_saved_ws(r)["drafts"])
                check("planner chat: a restart still knows which one runs",
                      [x.id for x in kept if x.run == "run-1"] == [d.id])
                # the first run is over, and the opened one is started
                run[0] = ""
                check("planner chat: with none running it is the one Plans "
                      "shows", p._in_plans(ws) is other)
                other.final = consult.revision(_draft("final"))
                run[0] = "run-2"
                p.tick(), p.tick()
                side.write_text(_draft("final", "newest first",
                                       "by name"), encoding="utf-8")
                p.tick(), p.tick()
                check("planner chat: started after that run, it gets its own "
                      "new versions shown", other.run == "run-2"
                      and len(got) == 2 and got[1][1]
                      and "by name" in got[1][0].source, got)
                side.unlink()
            d.run = other.run = other.final = ""
            d.shown, other.shown = 1.0, 0.0
            check("planner chat: both its instructions say so",
                  "once more, unchanged" in told
                  and "once more, unchanged" in brief)

            # a network folder that is gone blocks each look
            looks, real = [], consult.take_request
            with _swap((consult, "take_request", lambda path: (
                    looks.append(path), time.sleep(0.05), "")[2]),
                    (pl, "SLOW_LOOK_S", 0.04)):
                for _ in range(4):
                    p.tick()
            check("planner chat: a dead folder is looked at once, then left "
                  "alone for a while", len(looks) == 1
                  and p._away[ws.id] > time.monotonic(), looks)
            p._away.clear()
            running, c.is_running = c.is_running, lambda: False
            with _swap((consult, "take_request", lambda path: (
                    looks.append(path), real(path))[1])):
                p.tick()
            c.is_running = running
            check("planner chat: nor is a stopped Planner listened to for a "
                  "new plan", len(looks) == 2
                  and "newplan" not in looks[1], looks)

            p.overrides[ws.id] = [NEON]
            with _swap((collaborators, "missing",
                        lambda row: f"No {row['provider']} here.")):
                code, said = command()
            last = ws.drafts[-1]
            brief = Path(last.file(consult.BRIEF_FILE)).read_text(
                encoding="utf-8")
            check("planner chat: ...also while the one before is still being "
                  "talked about", code == 0
                  and len({x.folder for x in ws.drafts}) == 3, said)
            check("planner chat: who is picked in New plan is for that plan",
                  last.override is None and p.overrides[ws.id] == [NEON])
            check("planner chat: a model this PC lacks is asked about, each "
                  "for its own job",
                  "No claude here. So ask me which provider, model and effort "
                  "builds" in brief and "No openai here. So ask me which "
                  "provider, model and effort reviews" in brief, brief)
        finally:
            if old is None:
                os.environ.pop(consult.CONSULT_ENV)
            else:
                os.environ[consult.CONSULT_ENV] = old


def test_planner_old_draft():
    """A draft kept by an older AI Hive loads, and its finished plan is not
    offered as news."""
    from app import consult
    old = consult.Draft("C:/x", "C:/x/draft.md")
    data = old.to_dict()
    data.pop("final")
    got = consult.load([data])
    check("planner records: an older draft loads, its final plan unknown",
          len(got) == 1 and got[0].final == consult.UNKNOWN, got)


@outside_git()
def test_planner_card_collaborators():
    """The Planner's card offers Collaborators where others have Reviewers."""
    with _app("ai-hive-planner-tray-") as r:
        win, ws, a = r.win, r.ws, r.by["Other"]
        card = win._card_for_agent(a.id)
        before = win._integration_info(a)
        check("planner tray: a laned agent has reviewers",
              "reviewers" in before and card._judges() == "reviewers")
        win.manager.set_planner(ws.id, a.id)
        info = win._integration_info(a)
        check("planner tray: the Planner has Collaborators in their place",
              "reviewers" not in info and "collaborators" in info
              and card._judges() == "collaborators", list(info))
        opened = []
        win.planning.edit_collaborators = lambda ws_id, *_a, **_k: \
            opened.append(ws_id)
        card.btn_reviewers.click()
        check("planner tray: the button opens them", opened == [ws.id])


@outside_git()
def test_planner_dialog():
    """The Collaborators dialog keeps to what each CLI offers."""
    from app import collaborators as co
    from app import providers
    from app.widgets.collaborators_dialog import (BUILT_IN,
                                                  CollaboratorsDialog)
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    offered = {"openai": [("Default", "", True), ("Sol", "gpt-6.2-sol", True),
                          ("Gone", "gpt-gone", False)]}
    with _swap((providers, "detected", lambda k: k != "muse"),
               (co, "model_choices", lambda p: offered.get(
                   p, [("Default", "", True),
                       ("Gemini 4 Neon (High)", "Gemini 4 Neon (High)",
                        True)]))):
        dlg = CollaboratorsDialog("t", [SOL, NEON], for_plan=True)
        check("collaborators dialog: the rows are the saved ones",
              dlg.value() == [SOL, NEON] and dlg.save_btn.isEnabled())
        gem = dlg.rows[1]
        check("collaborators dialog: Gemini's effort is in its model",
              gem.effort.currentText() == BUILT_IN
              and not gem.effort.isEnabled())
        dlg._add(dict(SOL))
        dlg._sync()
        check("collaborators dialog: a twin can't be saved",
              not dlg.save_btn.isEnabled() and "twice" in dlg.problem.text())
        last = dlg.rows[2]
        last.effort.setCurrentIndex(last.effort.findData("low"))
        check("collaborators dialog: another effort can",
              dlg.save_btn.isEnabled()
              and dlg.value() == [SOL, NEON, SOL_LOW]
              and dlg.footer.text().startswith("3 models"))
        i = last.model.findData("gpt-gone")
        check("collaborators dialog: a model the login lacks is greyed out "
              "with the reason", not last.model.model().item(i).isEnabled()
              and "plan" in last.model.model().item(i).toolTip())
        j = last.provider.findData("muse")
        check("collaborators dialog: so is a CLI that isn't installed",
              not last.provider.model().item(j).isEnabled())
        for row in list(dlg.rows):
            dlg._remove(row)
        check("collaborators dialog: an empty list is no pick",
              not dlg.save_btn.isEnabled())
        dlg.only.setChecked(True)
        check("collaborators dialog: a pick can stay with its plan",
              dlg.only_this_plan() and not CollaboratorsDialog(
                  "t", []).only_this_plan())
        dlg.deleteLater()


@outside_git()
def test_planner_integrator_strip():
    """A plan that wants another integrator than the workspace has: both are
    shown, and only the user's click changes either."""
    from app import plan_contracts as pc
    with _app("ai-hive-planner-strip-", ("Lead", "Other")) as r:
        win, m, ws = r.win, r.win.manager, r.ws
        desk = win.plans.desk(ws.id)
        desk.dispatcher.capabilities = lambda p: pc.example_capabilities(p)
        lead = r.by["Lead"]
        lead.spec.model, lead.spec.effort = "claude-opus-5-6", "medium"
        m.set_workspace_reviewers(ws.id, "integrator", [SOL])
        win.plans.show(ws.id)
        w = win.plans.windows[ws.id]
        from app import plans
        desk.take(plans.parse(_draft("final")).plan)
        s = w.strip
        check("integrator strip: it stays off the page that is read",
              w.page.isVisible() and s.isHidden())
        w.read_btn.click()
        check("integrator strip: a mismatch shows both sides",
              not s.isHidden() and "(high)" in s.cells[1, 1].text()
              and "(medium)" in s.cells[1, 2].text()
              and s.make_btn.isHidden(),
              [x.text() for x in s.cells.values()])
        old = desk.plan
        s.match_btn.click()
        check("integrator strip: the plan can take the workspace's, as a new "
              "version nobody approved", desk.plan.revision != old.revision
              and s.isHidden() and desk.store.load(ws.id).approved == ""
              and m.integrator(ws.id) is lead
              and m.workspace_reviewers(ws.id, "integrator") == [SOL])
        desk.take(old)
        desk._confirm(old)
        w.refresh()
        s.match_btn.click()
        check("integrator strip: a confirmed plan that was matched has to be "
              "confirmed again", desk.plan.revision != old.revision
              and desk.store.load(ws.id).approved == old.revision
              and w.page.isVisible() and w.confirm_btn.isVisible(),
              desk.message)
        m.set_integrator(ws.id, "")
        w.reading = False
        w.refresh()
        check("integrator strip: nobody yet links to Make Integrator",
              not s.isHidden() and s.match_btn.isHidden()
              and not s.make_btn.isHidden()
              and [a.spec.name for a in desk.can_lead()]
              == ["Lead", "Other"] and m.integrator(ws.id) is None)


def test_new_agent_role():
    """New Agent's Role: a free role is a tick, given before the first
    launch, and a taken one is greyed out until its card is closed."""
    from app.process_worker import AgentKind
    from app.widgets.main_window import AddTerminalDialog
    from PySide6.QtWidgets import QDialog
    from .harness import resume_list_loaded
    with _app("ai-hive-new-role-") as r:
        win, m, ws = r.win, r.win.manager, r.ws
        seen = []

        def pick(dlg, kind):
            dlg.kind_combo.setCurrentIndex(dlg.kind_combo.findData(kind))

        def add(setup):
            def fake_exec(dlg):
                resume_list_loaded(dlg)
                seen.append(dlg)
                setup(dlg, dlg.role_checks["integrator"],
                      dlg.role_checks["planner"])
                return QDialog.DialogCode.Accepted
            before = list(ws.agents)
            with _swap((AddTerminalDialog, "exec", fake_exec)):
                win._on_add_terminal_clicked(ws.id)
            win.lane_ops.drain(60)
            pump(50)
            return [a for a in ws.agents if a not in before]

        def launches(agent):
            return [" ".join(c[2]) for c in r.starts.calls
                    if c[0] == agent.spec.name]

        # Lead is the integrator, nobody is the Planner
        def planner(dlg, lead, plan):
            check("new agent role: a taken role is greyed out and says who "
                  "has it", not lead.isEnabled() and not lead.isChecked()
                  and "taken" in lead.text() and "Lead" in lead.toolTip())
            check("new agent role: a free one is offered, unticked",
                  plan.isEnabled() and not plan.isChecked()
                  and dlg.role() == "")
            lead.click()
            check("new agent role: a click on a taken one does nothing",
                  dlg.role() == "")
            dlg._set_count(3)
            plan.click()
            check("new agent role: a role is for one agent",
                  dlg.role() == "planner" and dlg.count() == 1
                  and not dlg.count_plus.isEnabled())
            pick(dlg, AgentKind.POWERSHELL)
            check("new agent role: a terminal has none",
                  dlg.role() == "" and plan.isHidden())
            pick(dlg, AgentKind.CLAUDE)
            plan.click()
            if dlg.lane_check.isChecked():
                dlg.lane_check.click()
        new = add(planner)
        check("new agent role: the new agent is the Planner",
              len(new) == 1 and m.planner(ws.id) is new[0]
              and not new[0].spec.lane)
        ran = launches(new[0])
        check("new agent role: it launches once, as the Planner",
              len(ran) == 1 and new[0].spec.system_prompt in ran[0]
              and "Planner" in new[0].spec.system_prompt, ran)
        check("new agent role: the role is saved",
              _saved_ws(r)["planner"] == new[0].spec.uid)

        def both_taken(_dlg, lead, plan):
            check("new agent role: with both taken neither can be ticked",
                  not lead.isEnabled() and not plan.isEnabled())
        add(both_taken)

        # closing the holder's card frees the role
        win._close_agent(ws.id, r.by["Lead"].id)
        win.lane_ops.drain(60)

        def integrator(dlg, lead, plan):
            check("new agent role: closing its card frees the role",
                  lead.isEnabled() and lead.text() == "Integrator"
                  and not plan.isEnabled())
            if dlg.lane_check.isChecked():
                dlg.lane_check.click()
            lead.click()
            check("new agent role: the integrator gets its own lane",
                  dlg.role() == "integrator" and dlg.wants_lane())
            dlg.lane_check.click()
            check("new agent role: no lane, no integrator",
                  dlg.role() == "" and not dlg.wants_lane())
            lead.click()
            lead.click()
            check("new agent role: unticking it gives the lane choice back",
                  not dlg.wants_lane())
            dlg.join_combo.setCurrentIndex(1)
            check("new agent role: a shared lane can't be the integrator's",
                  not lead.isEnabled() and "Share lane" in lead.toolTip())
            dlg.join_combo.setCurrentIndex(0)
            for kind in (AgentKind.OPENAI, AgentKind.GEMINI, AgentKind.GROK,
                         AgentKind.MUSE):
                pick(dlg, kind)
                lead.click()
                check(f"new agent role: {kind.value} can integrate, and one "
                      "that ships only on a click says so",
                      dlg.role() == "integrator" and dlg.wants_lane()
                      and ("only when you click" in lead.toolTip())
                      == (kind is not AgentKind.OPENAI), lead.toolTip())
                lead.click()
            pick(dlg, AgentKind.CLAUDE)
            lead.click()
        new = add(integrator)
        check("new agent role: the new agent is the integrator, in a lane",
              len(new) == 1 and m.integrator(ws.id) is new[0]
              and os.path.isdir(new[0].spec.lane["root"]))
        ran = launches(new[0])
        check("new agent role: it launches once, as the integrator",
              len(ran) == 1 and new[0].spec.system_prompt in ran[0]
              and "INTEGRATOR" in new[0].spec.system_prompt, ran)

        # the role goes to somebody else while the dialog is open
        m.set_integrator(ws.id, "")

        def raced(_dlg, lead, _plan):
            lead.click()
            m.set_integrator(ws.id, r.by["Other"].id)
        new = add(raced)
        check("new agent role: a role filled meanwhile is never taken over",
              len(new) == 1 and m.integrator(ws.id) is r.by["Other"])

        # Muse without a lane takes no instructions at launch
        m.set_planner(ws.id, "")

        def muse(dlg, _lead, plan):
            pick(dlg, AgentKind.MUSE)
            if dlg.lane_check.isChecked():
                dlg.lane_check.click()
            plan.click()
        new = add(muse)
        note = ws.role_notes.get(new[0].spec.uid, {})
        check("new agent role: a Muse Planner without a lane is told in a "
              "message, in whichever conversation it begins",
              m.planner(ws.id) is new[0] and not new[0].spec.lane
              and "Planner" in note.get("text", "")
              and note["session"] == "", note)

        dlg = AddTerminalDialog("A", cwd=str(r.work))
        check("new agent role: outside git there is no integrator, a Planner "
              "there is", not dlg.role_checks["integrator"].isEnabled()
              and dlg.role_checks["planner"].isEnabled())
        for d in (*seen, dlg):
            d.done(0)
            d.deleteLater()
