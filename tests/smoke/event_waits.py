"""Messages that wait for other agents' lanes (app/event_wait.py,
app/widgets/event_waits.py, the schedule dialog's When…).

Real temp git repos, stubbed workers. The window's own timers are stopped
and each test drives the ticks, so nothing here waits out a minute.
"""

import shutil
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

from .harness import SCRATCH_CWD, check, outside_git, pump
from .lanes import (_commit, _git, _lane_for, _make_repo, _push_to_base,
                    _reviewed, _stub_starts)

BOX = "\x1b[2J\x1b[H❯\xa0"


def _uid(n: int) -> str:
    return f"e{n:05x}" + "0" * 26


def _head(root) -> str:
    return _git(root, "rev-parse", "HEAD")


def _flag(root) -> str:
    """The lane agent's last step: an empty "Task done" commit."""
    _git(root, "commit", "-q", "--allow-empty", "-m", "All good\n\nTask done")
    return _head(root)


def _merge(tmp: Path, work: Path, lane: dict, *extra) -> None:
    """The integrator's pull request for `lane` lands on origin/main."""
    _git(work, "fetch", "-q", "origin")
    other = tmp / f"ship-{len(list(tmp.iterdir()))}"
    _git(tmp, "clone", "-q", str(tmp / "proj-origin.git"), str(other))
    _git(other, "fetch", "-q", str(work), lane["branch"])
    if "--squash" in extra:
        _git(other, "merge", "-q", "--squash", "FETCH_HEAD")
        _git(other, "commit", "-q", "-m", "squashed")
    else:
        _git(other, "merge", "-q", "--no-ff", "-m", "Merge", "FETCH_HEAD")
    _git(other, "push", "-q", "origin", "HEAD:main")
    _git(work, "fetch", "-q", "origin")


@outside_git()
def test_event_wait_lane_facts():
    """What counts as a source's own work, on real lanes: commits made there
    after the wait was armed. Never a fast-forward to the base, a merge of
    it, or another lane's flag that came in with one. A landed revision is
    recognized through a merge, a squash, and after its lane is gone, and a
    git failure raises instead of reading as "not merged"."""
    from app import lanes

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-ew-facts-"))
    work = _make_repo(tmp)
    a = _lane_for(work, "A", _uid(1))
    b = _lane_for(work, "B", _uid(2))
    start = _head(a["root"])
    f = lanes.work_facts(a, start)
    check("event facts: a quiet lane has made nothing",
          f.exists and f.head == start and not f.own and not f.flags)

    _push_to_base(tmp, work, "other.txt", "x")
    _git(work, "fetch", "-q", "origin")
    lanes.refresh_lane(a)
    f = lanes.work_facts(a, start)
    check("event facts: catching up with main is no work of its own",
          f.head != start and not f.own and not f.plain, f)

    _commit(b["root"], "ew-b.txt", "b", "b work")
    flag_b = _flag(b["root"])
    _merge(tmp, work, b)
    _commit(a["root"], "ew-a.txt", "half", "halfway")
    half = _head(a["root"])
    _git(a["root"], "merge", "-q", "--no-edit", "origin/main")
    f = lanes.work_facts(a, start, pinned=half)
    check("event facts: another lane's flag that came in with main is not "
          "this lane's", f.plain == [half] and f.flags == []
          and flag_b != half, f)
    check("event facts: ...and the unmerged commit is kept, not landed",
          f.pin_kept and not f.pin_landed and not f.seen_landed, f)
    check("event facts: commits from before `since` don't count",
          not lanes.work_facts(a, start, since=time.time() + 5).own)

    done = _flag(a["root"])
    _merge(tmp, work, a, "--squash")
    f = lanes.work_facts(a, start, pinned=done)
    check("event facts: a squash merge counts as landed",
          f.flags == [done] and f.pin_landed and f.head_landed, f)
    check("event facts: a flag nobody reviewed is said to be unverified",
          f.pin_issues == ["unreviewed"], f.pin_issues)
    f = lanes.work_facts(b, _head(b["root"]), pinned=flag_b)
    check("event facts: a merged flag is landed", f.pin_landed)
    lanes.remove_lane(b)
    f = lanes.work_facts(b, start, pinned=flag_b)
    check("event facts: ...and still is once its lane is gone",
          not f.exists and f.pin_landed, f)
    c = _lane_for(work, "C", _uid(3))
    c0 = _head(c["root"])
    _commit(c["root"], "ew-c.txt", "c")
    first = _flag(c["root"])
    _commit(c["root"], "ew-c.txt", "c, fixed")
    _flag(c["root"])
    _reviewed(c["root"])
    _merge(tmp, work, c)
    f = lanes.work_facts(c, c0, pinned=first)
    check("event facts: a reviewed flag on top verifies the first one",
          f.pin_landed and f.pin_issues == [], f.pin_issues)
    d = _lane_for(work, "D", _uid(4))
    d0 = _head(d["root"])
    _commit(d["root"], "ew-d.txt", "d")
    first = _flag(d["root"])
    _merge(tmp, work, d)
    lanes.refresh_lane(d)
    _commit(d["root"], "ew-d2.txt", "the next task")
    _flag(d["root"])
    _reviewed(d["root"])
    _merge(tmp, work, d)
    f = lanes.work_facts(d, d0, pinned=first)
    check("event facts: ...but not the next task's, made after it shipped",
          f.pin_landed and f.pin_issues == ["unreviewed"], f.pin_issues)
    real = lanes.RUNNER
    lanes.RUNNER = lambda args, cwd, t: (
        lanes.GitResult(-1, "", "timeout") if "--is-ancestor" in args
        else real(args, cwd, t))
    try:
        lanes.work_facts(a, start, pinned=done)
        raised = False
    except lanes.LaneError:
        raised = True
    finally:
        lanes.RUNNER = real
    check("event facts: a git timeout is an error, never an answer", raised)
    shutil.rmtree(tmp, ignore_errors=True)


def _src(**kw):
    from app import event_wait as ew
    return ew.Source(**{"name": "Search", "root": "C:/x", "branch": "hive/x",
                        "repo": "C:/r", "start": "s" * 40, **kw})


def _look(facts=None, view=None, **kw):
    from app import event_wait as ew, lanes
    facts = {"exists": True, "head": "h", "base_head": "m", **(facts or {})}
    view = {"head": "h", "read_at": 0.0, **(view or {})}
    return ew.Look(facts=lanes.WorkFacts(**facts), view=lanes.LaneView(
        uid="u", branch="hive/x", root="C:/x", **view), **kw)


def test_event_wait_rules():
    """Each trigger's rule, on made-up looks. Next commit takes a halfway
    one. Task done needs a verified flag at the tip, a clean lane, everyone
    idle for SETTLE_S and a read from after that. Merged pins the finished
    revision: the agent's next task never replaces it, an amended flag is
    looked for again."""
    from app import event_wait as ew
    from app.auto_ship import SETTLE_S

    s = _src()
    ew.observe(s, ew.COMMIT, _look({"own": ["j"], "plain": []}))
    check("event rules: concluding a merge of main is no new commit",
          not s.met)
    ew.observe(s, ew.COMMIT, _look({"own": ["c"], "plain": ["c"]}))
    check("event rules: a halfway commit is a Next commit", s.met == "c")
    s = _src()
    for trig in (ew.DONE, ew.MERGED):
        ew.observe(s, trig, _look({"own": ["c"], "plain": ["c"]},
                                  {"ahead": 1}))
        check(f"event rules: ...and never counts as {trig}", not s.met)

    # ---- Task done
    s = _src()
    flagged = {"own": ["h", "c"], "plain": ["h", "c"], "flags": ["h"]}
    ew.observe(s, ew.DONE, _look(flagged, {
        "done": "h", "done_issues": ["unreviewed"]}, mono=0))
    check("event rules: an unverified flag never fires Task done",
          not s.met and not s.settling and "not verified" in s.note, s.note)

    def look(mono, read=0.0, **kw):
        return _look(flagged, {"done": "h", "read_at": 1000 + read}, mono=mono,
                     now=1000 + mono, **kw)
    ew.observe(s, ew.DONE, look(0))
    ew.observe(s, ew.DONE, look(SETTLE_S - 1, SETTLE_S - 1))
    check("event rules: it waits out the settle time", not s.met)
    ew.observe(s, ew.DONE, look(SETTLE_S + 1, 5))
    check("event rules: ...then wants a read from after it",
          not s.met and s.want_read)
    ew.observe(s, ew.DONE, look(SETTLE_S + 2, 5, working=True))
    ew.observe(s, ew.DONE, look(SETTLE_S + 3, SETTLE_S + 3))
    check("event rules: an agent that got busy starts the wait over",
          not s.met and s.settling[1] == SETTLE_S + 3)
    ew.observe(s, ew.DONE, look(3 * SETTLE_S, 3 * SETTLE_S))
    check("event rules: settled, verified and read again fires it",
          s.met == "h")
    ew.observe(s, ew.DONE, _look({"head": "n", "pin_kept": True},
                                 {"head": "n"}))
    check("event rules: the agent's next work leaves it met", s.met == "h")
    ew.observe(s, ew.DONE, _look({"head": "n"}, {"head": "n"}))
    check("event rules: a flag that was amended away is looked for again",
          not s.met and not s.pinned)

    # This task, then the next one flagged on top before it had settled
    s = _src(pinned="h", task=ew.THIS)
    top = {"own": ["h2"], "plain": ["h2"], "flags": ["h2"], "pin_kept": True}
    for t in (0, 2 * SETTLE_S):
        ew.observe(s, ew.DONE, _look(
            {**top, "head": "h2"},
            {"head": "h2", "done": "h2", "read_at": t}, mono=t, now=t))
        check("event rules: a newer flag never replaces the picked task",
              s.pinned == "h", s)
    check("event rules: ...its review covers that task too", s.met == "h", s)

    # ---- Merged
    s = _src()
    ew.observe(s, ew.MERGED, _look(flagged, {"ahead": 2, "done": "h"}))
    check("event rules: the first finished revision is remembered",
          s.pinned == "h" and not s.met)
    ew.observe(s, ew.MERGED, _look(
        {"flags": ["h2", "h"], "own": ["h2", "h"], "pin_kept": True},
        {"ahead": 4, "done": "h2"}))
    check("event rules: the next task's flag never replaces it",
          s.pinned == "h" and not s.met)
    ew.observe(s, ew.MERGED, _look({"own": ["h2", "h"], "pin_kept": True,
                                    "pin_landed": True}, {"ahead": 2}))
    check("event rules: it is met once that revision landed, with the base "
          "it landed in", s.met == "h" and s.met_in == "m")
    s = _src()
    ew.observe(s, ew.MERGED, _look({}, {}))
    check("event rules: an idle lane with nothing in it is not merged work",
          not s.met)
    s = _src(pinned="old")
    changed = ew.observe(s, ew.MERGED, _look({"flags": ["new"]}))
    check("event rules: an amended flag is replaced by the new one",
          changed and s.pinned == "new")

    # ---- the card closed
    s = _src(seen="w")
    gone = _look({"exists": False, "head": ""}, gone=True)
    ew.observe(s, ew.MERGED, gone)
    w = ew.EventWait(text="t", sources=[s, _src(root="C:/y", name="B")])
    check("event rules: a source removed before merge breaks an All wait",
          s.broken == "Search removed before merge"
          and w.broken() == s.broken, s.broken)
    w.mode = ew.ANY
    check("event rules: ...not an Any wait with another lane left",
          w.broken() == "")
    ew.observe(s, ew.MERGED, _look({"exists": False, "head": "",
                                    "seen_landed": True}, gone=True))
    check("event rules: ...and recorded work that did land still counts",
          s.met == "w" and not s.broken)
    check("event rules: no answer from git changes nothing",
          not ew.observe(_src(pinned="p"), ew.MERGED, ew.Look(gone=True)))

    # ---- arming
    opt = ew.Option(name="S", lane=_src().lane(), head="h", ready=ew.DONE,
                    work="f", ahead=1)
    this, nxt = (ew.arm(opt, ew.MERGED, t, 50.0) for t in (ew.THIS, ew.NEXT))
    check("event rules: This task pins the finished work, Next task leaves "
          "it out", this.pinned == "f" and not nxt.pinned
          and nxt.since == 50.0 and nxt.start == "h")
    every, some = ew.ALL, ew.ANY
    check("event rules: a cycle is found through other lanes",
          ew.find_cycle("me", every, ["a"], {
              "a": [(every, ["b"])], "b": [(every, ["me"])]})
          == ["a", "b", "me"]
          and ew.find_cycle("me", every, ["a"], {
              "a": [(every, ["b"])], "b": [(every, ["a"])]}) == []
          and ew.find_cycle("", every, ["a"], {"a": [(every, [""])]}) == [])
    back = {"a": [(every, ["me"])]}
    check("event rules: an Any with another way to start is no cycle",
          ew.find_cycle("me", some, ["a", "c"], back) == []
          and ew.find_cycle("me", every, ["a", "c"], back) == ["a", "me"]
          and ew.find_cycle("me", some, ["a"], back) == ["a", "me"]
          and ew.find_cycle("me", every, ["a"],
                            {"a": [(some, ["me", "c"])]}) == [])


def test_event_wait_persistence():
    """A wait is saved with its agent, the degraded record included, with
    everything it recorded. One caught while it was being typed in, or
    while Send now was held, comes back asking the user instead of going
    out again. A record this build can't read is never guessed at."""
    from PySide6.QtWidgets import QApplication
    from app import event_wait as ew
    from app.process_worker import AgentKind, build_spec
    from app.workspace_manager import WorkspaceManager

    QApplication.instance() or QApplication([])
    mgr = WorkspaceManager()
    ws = mgr.create_workspace("Waits", project_path=SCRATCH_CWD)
    agent = mgr.add_terminal(ws.id, build_spec(
        AgentKind.CLAUDE, "Keeper", cwd=SCRATCH_CWD, pty=True),
        autostart=False)
    dirty = []
    mgr.dirty.connect(lambda: dirty.append(1))
    plain = ew.EventWait(text="plain", session="s", update=True, sources=[
        _src(pinned="p", since=5.0, seen="q", task=ew.NEXT)])
    check("event save: arming one marks the session dirty",
          agent.add_event_wait(plain) and dirty)
    n = len(dirty)
    agent.set_event_status(plain, "1 of 2 merged", ew.QUIET)
    check("event save: what the card shows never does", len(dirty) == n)
    for text, kw in (("typing", {"state": ew.SENDING}),
                     ("now", {"bypass": True}),
                     ("asked", {"state": ew.UNSURE, "why": "because"})):
        agent.add_event_wait(ew.EventWait(text=text, sources=[_src()], **kw))
    data = mgr.to_session_dict()
    row = next(t for w in data["workspaces"] for t in w["terminals"]
               if t["name"] == "Keeper")
    row["event_waits"] += [
        {"text": "odd", "trigger": "deployed", "mode": "all",
         "sources": [_src().to_dict()]},
        {"text": "lost a lane", "trigger": "merged", "mode": "all",
         "sources": [_src().to_dict(), {"root": 3}]}, 7, {"text": ""}]
    back = WorkspaceManager()
    back.load_session_dict(data)
    got = {w.text: w for w in back.all_agents()[-1].event_waits()}
    check("event save: a wait comes back as it was",
          got["plain"].to_dict() == plain.to_dict(), got.get("plain"))
    check("event save: one caught mid-delivery comes back unsure",
          got["typing"].state == ew.UNSURE
          and "may have been sent" in got["typing"].why)
    check("event save: ...and so does a held Send now",
          got["now"].state == ew.UNSURE and not got["now"].bypass)
    check("event save: an unsure one keeps its reason",
          got["asked"].state == ew.UNSURE and got["asked"].why == "because")
    check("event save: an unknown trigger or an unreadable lane is not "
          "guessed at", got["odd"].state == ew.UNSURE
          and got["lost a lane"].state == ew.UNSURE)
    check("event save: junk rows cost nothing else", len(got) == 6, list(got))
    agent.spec.kind = "not-an-enum"
    check("event save: the degraded record carries them too",
          len(mgr._agent_dict_safe(agent)["event_waits"]) == 4)
    # a sleeping agent is fine: the message wakes it
    agent._event_waits = [plain]
    agent.worker.job_process_ids = lambda: [1]
    agent._extras_in = lambda ids: []
    check("event save: a waiting message doesn't keep its agent awake",
          agent._hold_in_child(time.time() + 1e6) != "scheduled message")
    plain.state = ew.SENDING
    check("event save: ...one being typed in does",
          agent._hold_in_child(time.time() + 1e6) == "scheduled message")


def _rig(prefix: str, names: tuple):
    """A window on a real repo with a laned, seated Claude agent per name.
    `step()` polls the lanes, ticks the waits and lets both queues drain.
    `typed(agent)` is what reached its child."""
    from PySide6.QtWidgets import QApplication
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from main import create_main_window

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix=prefix))
    work = _make_repo(tmp)
    win = create_main_window(SessionStore(path=tmp / "s.json"))
    win.show()
    win._save_timer.stop()
    win._schedule_timer.stop()
    win._sync_schedule_timer = lambda: None
    win._refresh_idle_lanes = lambda *_a: None  # the wait does its own
    audits, log = [], []
    win._schedule_audit = audits.append
    ws = win.manager.create_workspace("Repo", str(work))
    win.manager.set_active(ws.id)

    def seat(name, n, laned=True):
        lane = _lane_for(work, name, _uid(n)) if laned else {}
        spec = build_spec(AgentKind.CLAUDE, name,
                          cwd=lane.get("root") or str(work), pty=True)
        spec.uid, spec.lane = _uid(n), lane
        agent = win.manager.add_terminal(ws.id, spec, autostart=False)
        spec.session_id = f"{n:08x}-2222-3333-4444-555555555555"
        w = agent.worker
        w.writes = []
        w.is_running = lambda: True
        w.write = lambda data: (w.writes.append(data), True)[1]
        w.start = w.restart = lambda: None
        agent._prompt_ready = True
        win._card_for_agent(agent.id).terminal.feed(BOX)
        return agent

    agents = [seat(name, i + 1) for i, name in enumerate(names)]
    real = win.event_hub.scheduled
    win.event_hub.scheduled = lambda a, sent, text, why="", after=None: (
        log.append((sent, text, why, after)),
        real(a, sent, text, why, after))[1]
    win._sync_lane_service()

    def step(times=4):
        # one poll: only the test itself moves a lane between two steps
        win.lane_service.poll()
        win.lane_service.drain()
        for _ in range(times):
            win._schedule_woke = False
            win.event_waits._retry.clear()
            win.event_waits.tick()
            win.lane_ops.drain()

    def arm(agent, sources, **kw):
        from app import event_wait as ew
        opts = {o.name: o for o in win.event_waits.options(agent)}
        trigger = kw.pop("trigger", ew.MERGED)
        task = kw.pop("task", ew.THIS)
        wait = ew.EventWait(
            text=kw.pop("text", "go on"), trigger=trigger,
            session=agent.spec.session_id,
            sources=[ew.arm(opts[s.spec.name], trigger, task)
                     for s in sources], **kw)
        assert agent.add_event_wait(wait)
        return wait

    def enter(agent, text="go on"):
        """Claude draws the text, so its Enter goes in."""
        from app import terminal_agent as ta
        agent._on_pty_output("", text)
        pump(ta.TASK_SUBMIT_MS + 100)
        win._card_for_agent(agent.id).terminal.feed(BOX)

    def close():
        win.close()
        win.lane_ops.drain()
        shutil.rmtree(tmp, ignore_errors=True)

    return SimpleNamespace(
        tmp=tmp, work=work, win=win, ws=ws, agents=agents, audits=audits,
        log=log, step=step, arm=arm, enter=enter, seat=seat, close=close,
        typed=lambda a: "".join(a.worker.writes))


@outside_git()
def test_event_wait_two_merges_one_delivery():
    """The spec's main case on real lanes: a message for two merges. An
    unrelated merge, one source's merge and that source starting new work
    send nothing. The second merge updates the recipient's lane and sends
    exactly once, with both changes there. The delivery is on disk before
    the text is typed, and gone from it after the Enter."""
    from app import event_wait as ew
    from app.workspace_manager import WorkspaceManager

    with _stub_starts():
        r = _rig("ai-hive-ew-two-", ("Search", "Filters", "Other", "QA"))
        a, b, other, qa = r.agents
        try:
            r.step(1)
            wait = r.arm(qa, [a, b], update=True)
            root = Path(qa.spec.lane["root"])
            r.step()
            card = r.win._card_for_agent(qa.id)
            check("event send: the card says what it waits for",
                  wait.status == "0 of 2 merged · Waiting for Search, Filters"
                  and "0 of 2 merged" in card.sched_mark.text(),
                  card.sched_mark.text())
            for agent, name in ((a, "ew-a.txt"), (b, "ew-b.txt"),
                                (other, "ew-o.txt")):
                _commit(agent.spec.lane["root"], name, name)
                _flag(agent.spec.lane["root"])
            r.step()
            _merge(r.tmp, r.work, other.spec.lane)
            r.step()
            check("event send: finished work and an unrelated merge send "
                  "nothing", r.typed(qa) == "" and not wait.met())
            pinned = wait.sources[0].pinned
            _merge(r.tmp, r.work, a.spec.lane)
            _commit(a.spec.lane["root"], "ew-a2.txt", "next task")
            _flag(a.spec.lane["root"])
            r.step()
            check("event send: one merge of two keeps waiting, on the "
                  "revision that was finished first",
                  wait.status == "1 of 2 merged · Waiting for Filters"
                  and wait.sources[0].met == pinned and r.typed(qa) == "",
                  wait.status)
            check("event send: ...and leaves the recipient's lane alone",
                  not (root / "ew-a.txt").exists())

            saved = []
            real = r.win._save_now
            r.win._save_now = lambda: (saved.append(
                ([w.state for w in qa.event_waits()], r.typed(qa))),
                real())[1]
            _merge(r.tmp, r.work, b.spec.lane)
            r.step()
            check("event send: the second merge sends it",
                  r.typed(qa) == "go on", r.typed(qa))
            check("event send: ...with both changes in the lane",
                  (root / "ew-a.txt").exists() and (root / "ew-b.txt").exists()
                  and not (root / "ew-a2.txt").exists())
            check("event send: ...recorded as going out before a character "
                  "was typed", saved and saved[0] == ([ew.SENDING], ""),
                  saved)
            back = WorkspaceManager()
            back.load_session_dict(r.win.store.load())
            again = [w for x in back.all_agents() for w in x.event_waits()]
            check("event send: a restart at that moment asks, never resends",
                  [w.state for w in again] == [ew.UNSURE], again)
            r.step()
            check("event send: nothing types it twice meanwhile",
                  r.typed(qa).count("go on") == 1)
            r.enter(qa)
            check("event send: its Enter ends the wait",
                  r.typed(qa) == "go on\r" and not qa.event_waits()
                  and not card.sched_mark.isVisible())
            back = WorkspaceManager()
            back.load_session_dict(r.win.store.load())
            check("event send: ...on disk too, at once",
                  not any(x.event_waits() for x in back.all_agents()))
            check("event send: the event log has the source revisions",
                  len(r.log) == 1 and r.log[0][0]
                  and [x["name"] for x in r.log[0][3]]
                  == ["Search", "Filters"], r.log)
            r.step()
            check("event send: exactly one delivery", r.typed(qa) == "go on\r")
        finally:
            r.close()


@outside_git()
def test_event_wait_holds_and_attention():
    """Nothing the user has is overwritten: a draft, a question, a running
    turn, local work in the lane and a shared lane each hold a ready
    message, and it goes once they clear. A source removed before its merge
    and another conversation need the user, a dropped Enter is never typed
    again by itself, and Send now skips the wait but never a draft."""
    from app import event_wait as ew

    with _stub_starts():
        r = _rig("ai-hive-ew-hold-", ("Search", "QA", "Shared"))
        a, qa, shared = r.agents
        try:
            r.step(1)
            wait = r.arm(qa, [a], update=True)
            _commit(a.spec.lane["root"], "ew-a.txt", "a")
            _flag(a.spec.lane["root"])
            r.step()
            term = r.win._card_for_agent(qa.id).terminal
            root = Path(qa.spec.lane["root"])
            (root / "ew-a.txt").write_text("mine")
            _merge(r.tmp, r.work, a.spec.lane)

            term.feed("half a thought")
            r.step()
            check("event hold: a draft holds it and is named",
                  wait.status == "Ready · Finish your draft first"
                  and wait.level == ew.HELD and r.typed(qa) == "",
                  wait.status)
            term.feed(BOX)
            qa.is_waiting = lambda: True
            r.step(1)
            check("event hold: ...so does a question",
                  "question" in wait.status and r.typed(qa) == "")
            del qa.is_waiting
            qa.is_busy = lambda: True
            r.step(1)
            check("event hold: ...and a running turn",
                  "turn to end" in wait.status and r.typed(qa) == "")
            wait.bypass = True
            r.step(1)
            check("event hold: ...which Send now waits out too",
                  "turn to end" in wait.status and r.typed(qa) == "")
            wait.bypass = False
            del qa.is_busy
            r.step()
            check("event hold: local work in the lane holds the update",
                  "Lane not updated" in wait.status and r.typed(qa) == ""
                  and (root / "ew-a.txt").read_text() == "mine", wait.status)
            (root / "ew-a.txt").unlink()
            r.win.manager.lane_mates = lambda agent: [shared]
            r.step()
            check("event hold: a lane shared since is not moved either",
                  "other agents" in wait.status and r.typed(qa) == "",
                  wait.status)
            del r.win.manager.lane_mates
            r.step()
            check("event hold: once clear, it goes",
                  r.typed(qa) == "go on" and (root / "ew-a.txt").exists(),
                  (wait.status, r.typed(qa)))

            # the child restarts before the Enter
            qa._submit_gen += 1
            qa._drop_pending_submits()
            r.step()
            check("event hold: a dropped Enter asks the user, once in the log",
                  wait.state == ew.UNSURE and wait.level == ew.ATTENTION
                  and r.typed(qa) == "go on"
                  and [x[0] for x in r.log] == [False], (wait, r.log))
            check("event hold: ...and Send now warns it may go twice",
                  "twice" in r.win.event_waits.send_now_warning(qa, wait))
            qa.drop_event_wait(wait.id)
            qa.worker.writes.clear()

            # another conversation
            wait = r.arm(qa, [shared])
            before = qa.spec.session_id
            from app.widgets import event_waits as ctl
            real = ctl._never_written
            ctl._never_written = lambda agent, sid: False
            qa.spec.session_id = "99999999-2222-3333-4444-555555555555"
            r.step(1)
            check("event hold: another conversation needs the user",
                  wait.level == ew.ATTENTION
                  and "conversation" in wait.status, wait.status)
            check("event hold: ...and Send now refuses to go into it",
                  "another conversation" in r.win.event_waits.send_now(
                      qa, wait) and not wait.bypass)
            ctl._never_written = lambda agent, sid: True
            r.win.event_waits._blank.clear()
            r.step(1)
            check("event hold: one that never held a message is no change",
                  wait.session == qa.spec.session_id
                  and wait.level == ew.QUIET, wait.status)
            ctl._never_written = real
            qa.spec.session_id = wait.session = before

            # the source goes, then Send now
            _commit(shared.spec.lane["root"], "ew-s.txt", "s")
            r.step()
            r.win.manager.remove_terminal(r.ws.id, shared.id)
            r.step()
            check("event hold: a source closed before its merge needs the "
                  "user", wait.status == "Shared removed before merge"
                  and wait.level == ew.ATTENTION, wait.status)
            check("event hold: the card shows it as a warning",
                  r.win._card_for_agent(qa.id).sched_mark.property("missed")
                  is True)
            check("event hold: Send now warns about the missing code",
                  "missing" in r.win.event_waits.send_now_warning(qa, wait))
            term.feed("half a thought")
            r.win.event_waits.send_now(qa, wait)
            r.step()
            check("event hold: Send now still never joins a draft",
                  r.typed(qa) == "" and "draft" in wait.status, wait.status)
            term.feed(BOX)
            r.step()
            r.enter(qa)
            check("event hold: ...and goes out once it is gone",
                  r.typed(qa) == "go on\r" and not qa.event_waits(),
                  r.typed(qa))
        finally:
            r.close()


@outside_git()
def test_event_wait_done_and_sleep():
    """Task done end to end: an unverified flag sends nothing, a reviewed
    one goes after the settle time and a fresh read. The recipient has no
    lane and is asleep: it is woken for it, once."""
    from app import event_wait as ew
    from app.auto_ship import SETTLE_S

    with _stub_starts():
        r = _rig("ai-hive-ew-done-", ("Search",))
        a = r.agents[0]
        try:
            qa = r.seat("QA", 9, laned=False)
            r.step(1)
            wait = r.arm(qa, [a], trigger=ew.DONE)
            first = r.arm(qa, [a], trigger=ew.COMMIT, text="first look")
            _commit(a.spec.lane["root"], "ew-a.txt", "a")
            r.step(2)
            check("event done: a halfway commit fires only Next commit",
                  r.typed(qa) == "first look" and not wait.met(),
                  r.typed(qa))
            r.enter(qa, "first look")
            check("event done: ...once", not qa.find_event_wait(first.id))
            qa._close_awaited_turn()
            qa.worker.writes.clear()
            _flag(a.spec.lane["root"])
            r.step()
            check("event done: an unverified flag never fires",
                  not wait.met() and "not verified" in wait.sources[0].note,
                  wait.sources[0].note)
            _reviewed(a.spec.lane["root"])
            r.step()
            src = wait.sources[0]
            check("event done: a verified one starts the settle time",
                  src.settling and not src.met, src)
            sha, mono, wall = src.settling
            src.settling = (sha, mono - SETTLE_S - 1, wall - SETTLE_S - 1)

            woke = []
            qa.is_asleep = lambda: not woke
            qa.worker.is_running = lambda: bool(woke)
            r.win._wake_agent = lambda agent: (woke.append(agent), True)[1]
            qa.is_busy = lambda: False
            r.step()
            check("event done: settled, it wakes the recipient once and goes",
                  woke == [qa] and r.typed(qa) == "go on",
                  (len(woke), r.typed(qa), wait.status))
        finally:
            r.close()


@outside_git()
def test_event_wait_dialog():
    """The schedule dialog's When…: lanes that can't be waited for are
    greyed with the reason, finished work asks which task, the preview says
    the exact condition, a loop is explained and can't be saved, and one
    with every-lane Auto-ship offers picked lanes. In and At still work.
    Editing keeps what a wait recorded, and one kind turns into the
    other."""
    from PySide6.QtWidgets import QDialog, QDialogButtonBox, QMessageBox
    from app import event_wait as ew
    from app.widgets.main_window import ScheduleMessageDialog

    with _stub_starts():
        r = _rig("ai-hive-ew-dlg-", ("Search", "Filters", "QA", "Lead"))
        a, b, qa, lead = r.agents
        win = r.win
        real_exec = ScheduleMessageDialog.exec
        try:
            r.seat("Loose", 9, laned=False)
            win.manager.set_integrator(r.ws.id, lead.id)
            _commit(a.spec.lane["root"], "ew-a.txt", "a")
            _flag(a.spec.lane["root"])
            _merge(r.tmp, r.work, a.spec.lane)
            r.step(1)

            def dialog():
                return ScheduleMessageDialog(qa, parent=win, prefill="go",
                                             events=win.event_waits)
            dlg = dialog()
            ok = dlg.buttons.button(QDialogButtonBox.StandardButton.Ok)
            panel = dlg.when_panel
            check("event dialog: it opens on In, as before",
                  dlg.mode_in.isChecked() and dlg.result_wait() is None
                  and dlg.result_message() is not None)
            dlg.mode_when.click()
            check("event dialog: When with nothing picked can't be saved",
                  not ok.isEnabled() and dlg.result_message() is None)
            rows = {x.opt.name: x for x in panel.rows.values()}
            check("event dialog: a laneless agent and the integrator are "
                  "greyed, with the reason",
                  not rows["Loose"].box.isEnabled()
                  and rows["Loose"].status.text() == "has no lane"
                  and not rows["Lead"].box.isEnabled()
                  and "integrator" in rows["Lead"].status.text())
            rows["Search"].box.setChecked(True)
            rows["Filters"].box.setChecked(True)
            check("event dialog: merged work asks which task is meant",
                  not rows["Search"].task.isHidden()
                  and rows["Search"].task.itemText(0) == "This task (merged)"
                  and rows["Filters"].task.isHidden())
            check("event dialog: the preview says the exact condition",
                  panel.condition.text() == "Once Search and Filters are "
                  "merged into main, this goes to QA."
                  and panel.progress.text() == "1 of 2 merged"
                  and ok.isEnabled(), panel.condition.text())
            panel.any_btn.click()
            check("event dialog: Any reads as or",
                  "Search or Filters is merged" in panel.condition.text())
            rows["Search"].task.setCurrentIndex(1)
            check("event dialog: Next task is not there yet",
                  panel.progress.text() == "0 of 2 merged")
            panel.all_btn.click()
            wait = dlg.result_wait()
            check("event dialog: it arms what was picked",
                  wait.trigger == ew.MERGED and wait.mode == ew.ALL
                  and wait.update and wait.session == qa.spec.session_id
                  and [s.task for s in wait.sources] == [ew.NEXT, ""], wait)
            panel.trigger.setCurrentIndex(ew.TRIGGERS.index(ew.COMMIT))
            check("event dialog: only Merged offers to update the lane",
                  panel.update_box.isHidden()
                  and not dlg.result_wait().update)
            panel.trigger.setCurrentIndex(0)
            panel.update_box.setChecked(False)
            check("event dialog: without the update it says code may be "
                  "missing", "may be missing" in panel.update_hint.text())

            # Filters already waits for QA
            loop = r.arm(b, [qa])
            panel.refresh()
            check("event dialog: a loop is explained and can't be saved",
                  "loop" in panel.problem_label.text()
                  and "QA waits for Filters, which waits for QA"
                  in panel.problem_label.text() and not ok.isEnabled()
                  and dlg.result_wait() is None, panel.problem_label.text())
            panel.any_btn.click()
            check("event dialog: ...Any with another lane is no loop",
                  ok.isEnabled() and panel.problem_label.isHidden(),
                  panel.problem_label.text())
            b.drop_event_wait(loop.id)
            either = r.arm(b, [qa, a], task=ew.NEXT, mode=ew.ANY)
            keys = [k for k, _n in panel.pending()]
            free = win.event_waits.cycle(qa, ew.ALL, keys)
            either.sources[1].broken = "Search removed before merge"
            check("event dialog: a closed lane is no other way to start",
                  free == "" and "loop" in win.event_waits.cycle(
                      qa, ew.ALL, keys), (free, keys))
            b.drop_event_wait(either.id)
            dlg.reject()
            dlg.deleteLater()

            # every-lane Auto-ship waits for QA's own unfinished work
            # (an earlier flag under it changes nothing)
            _flag(qa.spec.lane["root"])
            _commit(qa.spec.lane["root"], "ew-q.txt", "q")
            win.manager.set_auto_ship(r.ws.id, {"on": True, "all": True})
            r.step(1)
            dlg = dialog()
            dlg.mode_when.click()
            row = next(x for x in dlg.when_panel.rows.values()
                       if x.opt.name == "Filters")
            row.box.setChecked(True)
            asked, clicked = [], []

            def choose(label):
                def run(box):
                    asked.append(box.text())
                    clicked[:] = [x for x in box.buttons()
                                  if x.text().startswith(label)]
                    return 0
                return run
            real_box = (QMessageBox.exec, QMessageBox.clickedButton)
            QMessageBox.clickedButton = lambda box: clicked[0]
            shown = []
            win._ask_auto_ship = lambda name, cfg, rows_, _ws="": (
                shown.append(cfg), {"on": True, "all": False,
                                    "uids": cfg["uids"]})[1]
            try:
                QMessageBox.exec = choose("Cancel")
                dlg.accept()
                check("event dialog: the Auto-ship loop is shown first, and "
                      "Cancel keeps the dialog",
                      len(asked) == 1 and "never sent" in asked[0]
                      and dlg.result() != QDialog.DialogCode.Accepted
                      and win.manager.workspace(r.ws.id).auto_ship["all"])
                QMessageBox.exec = choose("Pick lanes")
                dlg.accept()
            finally:
                QMessageBox.exec, QMessageBox.clickedButton = real_box
            ship = win.manager.workspace(r.ws.id).auto_ship
            check("event dialog: picked lanes come preset, and only the "
                  "user's OK there changes what ships",
                  shown and shown[0]["uids"] == [b.spec.uid]
                  and ship["uids"] == [b.spec.uid] and not ship["all"]
                  and dlg.result() == QDialog.DialogCode.Accepted, shown)
            dlg.deleteLater()

            # through the window: hold it, edit it, turn it into a timed one
            def run(setup, prefill=""):
                def fake(self):
                    setup(self)
                    return QDialog.DialogCode.Accepted
                ScheduleMessageDialog.exec = fake
                win._on_schedule_message(qa.id, prefill)
                ScheduleMessageDialog.exec = real_exec

            def pick(d):
                d.mode_when.click()
                next(x for x in d.when_panel.rows.values()
                     if x.opt.name == "Filters").box.setChecked(True)
            qa.worker.writes.clear()
            run(pick, "typed in the box")
            held = qa.event_waits()
            check("event dialog: Schedule holds it and clears the box",
                  [w.text for w in held] == ["typed in the box"]
                  and r.typed(qa) == "\x1b\x1b" and win._schedule_pending())
            held[0].sources[0].pinned = "f" * 40

            def reword(d):
                d._start_edit_wait(held[0])
                d.text_edit.setPlainText("reworded")
            run(reword)
            now = qa.event_waits()
            check("event dialog: editing the text keeps what was recorded",
                  len(now) == 1 and now[0].text == "reworded"
                  and now[0].id == held[0].id
                  and now[0].sources[0].pinned == "f" * 40, now)

            def timed(d):
                d._start_edit_wait(now[0])
                d._set_preset(900)
            run(timed)
            check("event dialog: it can become a timed message",
                  not qa.event_waits()
                  and [m.text for m in qa.pending_scheduled()]
                  == ["reworded"])

            def lanes_again(d):
                d._start_edit(qa.next_scheduled())
                pick(d)
            run(lanes_again)
            check("event dialog: ...and back",
                  not qa.pending_scheduled()
                  and [w.text for w in qa.event_waits()] == ["reworded"])

            # cancelled while it was being edited: the next message must
            # not go out on what the old one had seen
            old = qa.event_waits()[0]
            old.sources[0].met = old.sources[0].pinned = "e" * 40

            def instead(d):
                d._start_edit_wait(old)
                d._cancel_wait(old)
                d.text_edit.setPlainText("another one")
            run(instead)
            check("event dialog: a new message after a cancelled edit starts "
                  "from nothing recorded",
                  [(w.text, w.sources[0].name, w.sources[0].met)
                   for w in qa.event_waits()] == [("another one", "Filters",
                                                   "")], qa.event_waits())
        finally:
            ScheduleMessageDialog.exec = real_exec
            r.close()


def test_event_wait_codex_box():
    """Codex's box is empty when only its faint hint is behind the caret, as
    codex 0.180.0 draws it. The Escape that clears a scheduled text counts
    as a key, and held the message as a draft until the next line went in."""
    import tempfile as _tmp
    from PySide6.QtWidgets import QApplication
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from main import create_main_window

    QApplication.instance() or QApplication([])
    tmp = Path(_tmp.mkdtemp(prefix="ai-hive-ew-codex-"))
    win = create_main_window(SessionStore(path=tmp / "s.json"))
    try:
        win.show()
        agent = win.manager.add_terminal(
            win.manager.workspaces[0].id, build_spec(
                AgentKind.OPENAI, "Cody", cwd=SCRATCH_CWD, pty=True),
            autostart=False)
        sent = []
        agent.worker.is_running = lambda: True
        agent.worker.write = lambda data: (sent.append(data), True)[1]
        term = win._card_for_agent(agent.id).terminal
        glyph = "\x1b[2J\x1b[H\x1b[1m\u203a\x1b[22m "
        term.feed(glyph + "check the filters")
        text = term._input_text()
        win._clear_scheduled_draft(agent, text)
        check("event codex: the text is still there, so it is a draft",
              sent == ["\x1b\x1b"] and win.event_waits._draft(agent), text)
        term.feed(glyph + "\x1b[2mAsk Codex to do anything\x1b[0m\x1b[1;3H")
        check("event codex: a box that shows only its hint is no draft",
              win._maybe_draft(agent)
              and not win.event_waits._draft(agent))
        term.feed(glyph + "Ask Codex to do anything\x1b[1;3H")
        check("event codex: the same words typed in are one",
              win.event_waits._draft(agent))

        # the other CLIs: no empty box to recognize, so our own Escape has
        # to be the last key and the text gone from the box
        for kind, name in ((AgentKind.GEMINI, "Gem"), (AgentKind.GROK, "Gro"),
                           (AgentKind.MUSE, "Mu")):
            other = win.manager.add_terminal(
                win.manager.workspaces[0].id, build_spec(
                    kind, name, cwd=SCRATCH_CWD, pty=True), autostart=False)
            other.worker.is_running = lambda: True
            other.worker.write = lambda data: True
            box = win._card_for_agent(other.id).terminal
            glyph = "\x1b[2J\x1b[H> "
            box.feed(glyph + "check the filters")
            other.write("s")
            check(f"event {name}: typed text is a draft",
                  win.event_waits._draft(other))
            win._clear_scheduled_draft(other, box._input_text())
            check(f"event {name}: still one while the box shows it",
                  win.event_waits._draft(other))
            box.feed(glyph + "Type your message\x1b[1;3H")
            check(f"event {name}: none once the Escape cleared it",
                  win._maybe_draft(other)
                  and not win.event_waits._draft(other))
            time.sleep(0.02)        # the clock's own step on Windows
            other.write("n")
            check(f"event {name}: the next key typed is one again",
                  win.event_waits._draft(other))
    finally:
        win.close()
        shutil.rmtree(tmp, ignore_errors=True)
