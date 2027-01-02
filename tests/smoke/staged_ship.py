"""Staged Auto-ship: shipping groups of lanes in an order approved once
(app/staged_ship.py, app/widgets/staged_ships.py, the Auto-ship dialog's
Ship in stages).

The runs use a real window, a real repository with an origin and agents whose
child is a stub. The integrator is one of those: the test makes the merge it
would have made. A restart is a new StagedShips on what the session file
holds.
"""

import json
import time
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace

from .event_waits import BOX, _flag, _rig
from .harness import check, outside_git, pump
from .lanes import _commit, _git, _reviewed, _stub_starts
from .plan_e import _land, _swap


def _src(name, **kw):
    from app import event_wait as ew
    return ew.Source(name=name, root=f"C:/l/{name}", branch=f"hive/{name}",
                     repo="C:/r", base="main", **kw)


def _wait(*names, trigger="merged", mode="all", at=1.0, met=(), **kw):
    from app import event_wait as ew
    kw.setdefault("update", True)
    return ew.EventWait(
        text="go on", trigger=trigger, mode=mode, created_ts=at,
        sources=[_src(n, met="f" * 40 if n in met else "") for n in names],
        **kw)


def _key(name):
    return _src(name).key


def _picks(*stages):
    """Stages of (name, wait or None or "this") as order_problem takes
    them."""
    from app import event_wait as ew, staged_ship as ss

    def pick(name, wait):
        opt = ew.Option(name, _src(name).lane(), head="a" * 40)
        kind = (ss.THIS if wait == "this" else
                ss.SCHEDULED if wait is not None else ss.NOW)
        return ss.Pick(ss.LaneOption(opt), ss.Choice(
            kind, kind, kind, None if wait == "this" else wait))
    return [[pick(*p) for p in s] for s in stages]


def _shape(chain):
    return [[k.rsplit("\\", 1)[-1] for k in s] for s in chain.stages]


def test_staged_ship_infer():
    """The stages read from scheduled messages, and the orders that are
    refused because something in them would never start."""
    from app import event_wait as ew, staged_ship as ss
    names = {_key(n): n for n in "23456789"}
    waits = [(_key(n), _wait(*on)) for n, on in (
        ("4", "3"), ("5", "3"), ("6", "3"), ("7", "456"), ("8", "456"),
        ("9", "78"))]
    before = [w.to_dict() for _k, w in waits]
    chains, notes = ss.infer(waits, names, "main")
    check("stages infer: six waits give 3, 4+5+6, 7+8, 9",
          len(chains) == 1 and not notes and _shape(chains[0])
          == [["3"], ["4", "5", "6"], ["7", "8"], ["9"]], (chains, notes))
    check("stages infer: ...with the waits that say so, and no wait changed",
          len(chains[0].why) == 6 and "merged into main" in chains[0].why[0]
          and before == [w.to_dict() for _k, w in waits], chains[0].why)
    late = [(k, w) for k, w in waits[3:]]
    chains, _n = ss.infer(late, names, "main")
    check("stages infer: with 3 landed and its waits gone, three are left",
          _shape(chains[0]) == [["4", "5", "6"], ["7", "8"], ["9"]], chains)
    part = [(_key("7"), _wait("4", "5", "6", met="45")), waits[5]]
    check("stages infer: a source that landed is no stage any more",
          _shape(ss.infer(part, names, "main")[0][0])
          == [["6"], ["7"], ["9"]] or _shape(ss.infer(
              part, names, "main")[0][0]) == [["6", "8"], ["7"], ["9"]],
          _shape(ss.infer(part, names, "main")[0][0]))
    chains, notes = ss.infer(waits[:1] + [
        (_key("5"), _wait("3", "4", mode="any")),
        (_key("6"), _wait("4", trigger="done"))], names, "main")
    check("stages infer: Any of several and Task done are left to the user",
          _shape(chains[0]) == [["3"], ["4"]] and len(notes) == 2
          and all("yourself" in n for n in notes), (chains, notes))
    check("stages infer: Any with one source is a plain merge wait",
          _shape(ss.infer([(_key("5"), _wait("3", mode="any"))], names,
                          "main")[0][0]) == [["3"], ["5"]])
    chains, _n = ss.infer([(_key("4"), _wait("5")), (_key("5"), _wait("4"))],
                          names, "main")
    check("stages infer: a loop is said, not proposed",
          chains[0].stages == [] and "loop" in chains[0].problem, chains)
    chains, notes = ss.infer(waits[:1] + [(_key("8"), _wait("7"))], names,
                             "main")
    check("stages infer: unrelated chains stay apart", len(chains) == 2)
    _c, notes = ss.infer([(_key("4"), _wait("gone"))], names, "main")
    check("stages infer: a lane that can't ship here is said",
          len(notes) == 1 and "gone" in notes[0], notes)
    two = [(_key("4"), _wait("3")), (_key("4"), _wait("9", at=2.0))]
    check("stages infer: two messages for one lane are the user's to pick",
          any("more than one" in n for n in ss.infer(two, names, "main")[1]))

    w = {n: _wait(*on) for n, on in (("4", "3"), ("7", "45"), ("9", "7"))}
    order = ss.order_problem
    check("stages order: a chain in its order is fine", order(_picks(
        [("3", None)], [("4", w["4"]), ("5", None)], [("7", w["7"])],
        [("9", w["9"])]), "main") == "")
    got = order(_picks([("4", w["4"])], [("3", None)]), "main")
    check("stages order: a lane before the one it waits for is refused",
          "4" in got and "earlier stage" in got, got)
    got = order(_picks([("3", None), ("4", w["4"])]), "main")
    check("stages order: ...and so is one in the same stage",
          "earlier stage" in got, got)
    got = order(_picks([("4", _wait("7"))], [("7", w["7"]), ("5", None)]),
                "main")
    check("stages order: a circle is called one", "loop" in got, got)
    got = order(_picks([("4", w["4"])]), "main")
    check("stages order: a merge no stage makes is refused",
          "no stage ships it" in got, got)
    either = _wait("3", "4", mode="any")
    check("stages order: Any needs one of its lanes to land first",
          order(_picks([("3", None)], [("7", either)], [("4", None)]),
                "main") == ""
          and order(_picks([("7", either)], [("3", None), ("4", None)]),
                    "main") != "")
    check("stages order: a Task done wait may be in its source's own stage",
          order(_picks([("3", None), ("4", _wait("3", trigger="done"))]),
                "main") == "")
    nxt = _wait("3")
    nxt.sources[0].task = ew.NEXT
    got = order(_picks([("3", "this")], [("4", nxt)]), "main")
    check("stages order: the finished task never stands in for the next one",
          "next task" in got, got)
    said = ss.warnings(_picks([("3", None)], [("7", either)], [
        ("4", _wait("3", update=False))]))
    check("stages order: an early start and a lane not updated are flagged",
          any(s.startswith("7 may start before") for s in said)
          and any("4's lane is not updated" in s for s in said), said)


def test_staged_ship_record():
    """The saved record: read back as a whole or not at all, never beside
    another way, paused with the integrator role, and tasks that can't be
    told apart are the user's to pick."""
    from app import auto_ship, event_wait as ew, staged_ship as ss
    a = ss.Member(_src("4", pinned="1" * 40), ss.THIS, "This task")
    w = _wait("4")
    b = ss.Member(_src("7"), ss.SCHEDULED, "Scheduled: go on", w.id,
                  ss.mark(w))
    seq = ss.Sequence("lead", "main", [ss.Stage([a], "Base"), ss.Stage([b])])
    seq.stages[0].request = ss.Request("r", 5.0, [[a.key, "hive/4",
                                                   "1" * 40]])
    rec = seq.to_dict()
    raw = json.loads(json.dumps({"on": True, "all": True, "stages": rec}))
    cfg = auto_ship.clean(raw)
    check("stages record: it survives the session file",
          cfg["stages"] == rec and ss.load(cfg["stages"]) == seq, cfg)
    check("stages record: never on beside every lane",
          not auto_ship.is_on(cfg) and auto_ship.owns(cfg))
    for name, hurt in (
            ("a lost field", lambda r: r.pop("target")),
            ("an unknown field", lambda r: r.update(more=1)),
            ("a lane twice", lambda r: r["stages"][1]["members"].append(
                r["stages"][0]["members"][0])),
            ("an empty stage", lambda r: r["stages"][1].update(members=[])),
            ("a lost commit", lambda r: r["stages"][0]["members"][0][
                "source"].update(pinned="")),
            ("a request out of turn", lambda r: r["stages"][1].update(
                request={**r["stages"][0]["request"],
                         "work": [[b.key, "x", "y"]]})),
            ("another format", lambda r: r.update(format=2)),
            ("no record at all", lambda r: r.clear())):
        bad = json.loads(json.dumps(raw))
        hurt(bad["stages"])
        got = auto_ship.clean(bad)
        check(f"stages record: {name} turns everything off and is kept",
              not auto_ship.owns(got) and got["stages"]["status"] == "broken"
              and got["stages"]["raw"] == bad["stages"]
              and auto_ship.clean(json.loads(json.dumps(got))) == got, got)
    check("stages record: a list for a record is no crash",
          not auto_ship.owns(auto_ship.clean({"on": True, "stages": [1]})))
    off = auto_ship.disarmed(cfg)
    check("stages record: without its integrator it pauses and says why",
          off["stages"]["status"] == ss.PAUSED and auto_ship.owns(off)
          and "integrator" in off["stages"]["why"]
          and off["stages"]["stages"] == rec["stages"], off["stages"])

    check("stages mark: what a message recorded is no edit",
          ss.mark(w) == ss.mark(w.from_dict({**w.to_dict()})))
    sealed = ss.mark(w)
    w.sources[0].pinned = "2" * 40
    check("stages mark: ...nor is a source's progress", ss.mark(w) == sealed)
    w.text = "do something else"
    check("stages mark: another text is another task", ss.mark(w) != sealed)

    def opt(ready="", ahead=0, held=(), working=False, **kw):
        o = ew.Option("4", _src("4").lane(), head="a" * 40, ahead=ahead,
                      ready=ready, work="1" * 40 if ready else "", **kw)
        return ss.LaneOption(o, ss.choices(o, list(held), working))
    one, two = _wait("3"), _wait("9")
    check("stages task: finished work offers this task and the next",
          [c.kind for c in opt(ew.DONE).choices] == [ss.THIS, ss.NEXT]
          and opt(ew.DONE).default() == f"this:{'1' * 40}")
    check("stages task: with a message coming too, the user has to say which",
          opt(ew.DONE, held=[one]).default() == ""
          and opt(ahead=1, held=[one]).default() == ""
          and opt(held=[one, two]).default() == "")
    check("stages task: an idle lane with one message ships that",
          opt(held=[one]).default().startswith("scheduled:"))
    check("stages task: merged work is never offered again",
          [c.kind for c in opt(ew.MERGED).choices] == [ss.NEXT])


NAMES = ("Lead", "A2", "A3", "A4", "A5", "A6", "A7", "A8", "A9")


@contextmanager
def _ships(prefix, names=NAMES):
    """A window with an integrator and lanes, its Auto-ship waits cut to
    nothing."""
    from app import auto_ship, staged_ship as ss
    from app.widgets.staged_ships import Draft, StagedShips
    with _stub_starts(), _swap((auto_ship, "SETTLE_S", 0.0)):
        r = _rig(prefix, names)
        try:
            win, ws, lead = r.win, r.ws, r.agents[0]
            win._auto_ship_timer.setInterval(10 ** 8)
            # lanes are read when the test says so: a read is dozens of git
            # calls, and one on the side holds the repository's lock
            pokes = []
            win.lane_service.poke = lambda *_a: pokes.append(1)
            win.lane_service._poke_repo = lambda *_a: None
            for timer in (win.lane_service._poll_timer,
                          win.lane_service._fetch_timer,
                          win.lane_service._first_fetch):
                timer.stop()
                timer.start = lambda *_a: None
            win.manager.set_integrator(ws.id, lead.id)
            audit, told = [], []
            real = win._store_audit
            win._store_audit = lambda m: (audit.append(m), real(m))[1]
            win._lane_message = lambda title, text: told.append(text)
            h = SimpleNamespace(r=r, win=win, ws=ws, lead=lead, ss=ss,
                                audit=audit, told=told, pokes=pokes,
                                by={a.spec.name: a for a in r.agents})

            def look(times=1):
                for _ in range(times):
                    win._check_auto_ship(ws.id)
                    win.lane_ops.drain()
            h.look = look

            def tick(poll=True):
                """What a minute brings: the lanes read, enough looks for
                every question about them, and the read after the wait. A
                poll is dozens of git calls, so only one is real."""
                if poll:
                    r.step(3)
                look(4)
                for a in ws.agents:
                    if a.lane_view is not None:
                        a.lane_view = replace(a.lane_view,
                                              read_at=time.time())
                look(2)
            h.tick, by = tick, h.by
            h.box = lambda text="": win._card_for_agent(
                lead.id).terminal.feed(BOX + text)
            r.step(1)
            for a in r.agents:  # the cards are laid out now
                win._card_for_agent(a.id).terminal.feed(BOX)

            def rest(a):
                a._busy = False
                a._close_awaited_turn()
                r.enter(a, "")
            h.rest = rest

            def finish(name, reviewed=True):
                a = h.by[name]
                a._busy = False
                a._close_awaited_turn()
                a._last_submit_ts = 0.0
                root = a.spec.lane["root"]
                # as the lane rules ask, or the review is no proof
                _git(root, "merge", "-q", "--no-edit", "origin/main")
                _commit(root, f"{name}.txt", f"{name} {len(audit)}")
                sha = _flag(root)
                if reviewed:
                    _reviewed(root)
                return sha
            h.finish = finish

            def draft(*stages, **tasks):
                """The stages by name, each lane on its default task or the
                kind given for it."""
                d = win.staged_ships.drafted(ws.id)
                offers = {o.name: o for o in win.staged_ships.options(ws.id)
                          if o.key}

                def task(n):
                    o = offers[n]
                    return next((c.key for c in o.choices
                                 if c.kind == tasks.get(n)), o.default())
                return Draft([{"name": "", "lanes": {
                    offers[n].key: task(n) for n in s}} for s in stages],
                    d.token)
            h.draft = draft
            h.approve = lambda *s, **t: win.staged_ships.approve(
                ws.id, draft(*s, **t))
            h.seq = lambda: ss.load(ws.auto_ship.get("stages"))
            h.asks = lambda: r.typed(lead).count("Ship the finished lanes")

            def asked():
                """The lanes the last request names."""
                last = r.typed(lead).rpartition("Ship the finished")[2]
                return [n for n, a in h.by.items()
                        if a.spec.lane["branch"] + " at" in last]
            h.asked = asked

            def enter(a):
                """Claude draws what was typed and its Enter goes in, however
                busy this PC is."""
                until = time.monotonic() + 10
                for typed in a._pending_submits[-1:]:
                    r.enter(a, typed.needle)
                while a.submit_in_flight() and time.monotonic() < until:
                    pump(50)
            h.start = lambda *names: [enter(by[n]) for n in names]
            h.enter = lambda: (enter(lead), win._check_auto_ship(ws.id))

            h.disk = lambda: (r.tmp / "s.json").read_text("utf-8")

            def restart(disk=""):
                """AI Hive died: only the session file is left."""
                data = json.loads(disk or h.disk())
                kept = next(w for w in data["workspaces"]
                            if w["id"] == ws.id)["auto_ship"]
                ws.auto_ship = auto_ship.clean(kept)
                win.staged_ships.check = lambda *_a: None    # its timers
                win.staged_ships.deleteLater()
                win.staged_ships = StagedShips(win)
                lead._pending_submits = []
                lead._typed_left = ""
            h.restart = restart
            yield h
        finally:
            r.close()


ORDER = [["A3"], ["A4", "A5", "A6"], ["A7", "A8"], ["A9"]]


@outside_git()
def test_staged_ship_from_messages():
    """The spec's own case: six scheduled messages give four stages. Each
    merge lets the next stage's messages go out, which starts its lanes. A2
    is dirty and unrelated all along, and A6 finishes late."""
    from app import auto_ship
    with _ships("ai-hive-stages-") as h:
        r, win, ws, by = h.r, h.win, h.ws, h.by
        root2 = by["A2"].spec.lane["root"]
        with open(f"{root2}/loose.txt", "w") as f:
            f.write("half")
        by["A3"]._busy = True
        r.step(1)
        for name, on in (("A4", ["A3"]), ("A5", ["A3"]), ("A6", ["A3"]),
                         ("A7", ["A4", "A5", "A6"]),
                         ("A8", ["A4", "A5", "A6"]), ("A9", ["A7", "A8"])):
            r.arm(by[name], [by[n] for n in on], update=True, text="go on")
        kept = json.dumps([a.event_wait_dicts() for a in r.agents])
        desk = win.staged_ships
        chains, notes = desk.propose(ws.id)
        names = {o.key: o.name for o in desk.options(ws.id)}
        got = [[names[k] for k in s] for s in chains[0].stages]
        check("stages run: the messages give the four groups",
              got == ORDER and not notes, (got, notes))
        d = h.draft(*ORDER)
        seen = desk.check_draft(ws.id, d)
        check("stages run: the same groups by hand can be approved, and the "
              "lane left out is named",
              seen.problem == "" and seen.excluded == ["A2"], seen)
        h.look()
        check("stages run: a preview changes and sends nothing",
              "stages" not in ws.auto_ship and h.asks() == 0 and kept
              == json.dumps([a.event_wait_dicts() for a in r.agents]))
        check("stages run: a lane in two stages is refused",
              "two stages" in desk.approve(ws.id, h.draft(
                  *ORDER[:3], ["A9", "A3"])))
        check("stages run: an empty stage is refused",
              "no lane" in desk.approve(ws.id, h.draft(["A3"], [])))
        check("stages run: approved", desk.approve(ws.id, d) == ""
              and auto_ship.owns(ws.auto_ship)
              and not auto_ship.is_on(ws.auto_ship), h.told)
        card = win._card_for_agent(h.lead.id)
        check("stages run: the chip says where it stands",
              "Stage 1/4 · 0/1 ready" in card.lane_mark.text(),
              card.lane_mark.text())

        h.finish("A3")
        h.tick()
        check("stages run: stage 1 is asked for alone, once",
              h.asks() == 1 and h.asked() == ["A3"], h.asked())
        h.enter()
        h.tick(False)
        check("stages run: ...and nothing more until it is merged",
              h.asks() == 1 and h.seq().stages[0].request.state == "asked"
              and "shipping" in card.lane_mark.text(), card.lane_mark.text())
        h.rest(h.lead)
        h.tick(False)
        check("stages run: a reply from the integrator is no merge",
              not h.seq().stages[0].merged_at and h.asks() == 1)
        _land(h, by["A3"])
        h.tick()
        s1 = h.seq().stages[0]
        check("stages run: the merge closes stage 1, with its pull request",
              s1.merged_at and s1.pulls == [[7, ""]], s1)
        h.start("A4", "A5", "A6")
        m4 = h.seq().stages[1].members[0]
        check("stages run: a message that went out starts its lane's task",
              r.typed(by["A4"]).count("go on") == 1 and m4.started
              and not by["A4"].event_waits(), m4)

        h.finish("A4")
        h.finish("A5")
        h.tick()
        check("stages run: two of three ship nothing, however long",
              h.asks() == 1 and "Stage 2/4 · 2/3 ready"
              in card.lane_mark.text(), card.lane_mark.text())
        h.finish("A6")
        h.tick()
        check("stages run: then the three go together, without A2",
              h.asks() == 2 and h.asked() == ["A4", "A5", "A6"], h.asked())
        h.enter()
        h.rest(h.lead)
        _land(h, by["A4"], by["A5"], by["A6"])
        h.tick()
        h.start("A7", "A8")
        check("stages run: the merge lets stage 3's messages go out, and "
              "stage 4's waits on", all(m.started for m in
                                        h.seq().stages[2].members)
              and r.typed(by["A7"]).count("go on") == 1
              and len(by["A9"].event_waits()) == 1, h.seq().stages[2])
        check("stages run: the unrelated lane was left alone, and no box "
              "came up", h.told == [] and open(
                  f"{root2}/loose.txt").read() == "half", h.told)


@outside_git()
def test_staged_ship_whole_run():
    """The same four groups set up by hand, to the end: exactly four
    requests, each only after the merge before it, and once the last stage
    is merged it is off and nothing more ships."""
    from app import auto_ship
    with _ships("ai-hive-stages-run-") as h:
        win, ws, by = h.win, h.ws, h.by
        with open(f"{by['A2'].spec.lane['root']}/loose.txt", "w") as f:
            f.write("half")
        by["A3"]._busy = True
        h.r.step(1)
        check("stages full: the groups by hand are approved",
              h.approve(*ORDER) == "" and [
                  [m.name for m in s.members] for s in h.seq().stages]
              == ORDER, h.told)
        for n, group in enumerate(ORDER, 1):
            for name in group:
                h.finish(name)
            h.tick()
            check(f"stages full: stage {n} is asked for by itself, once",
                  h.asks() == n and h.asked() == group, h.asked())
            h.enter()
            h.rest(h.lead)
            _land(h, *(by[name] for name in group))
            h.tick()
        check("stages full: four requests, and it switched itself off",
              h.asks() == 4 and h.seq().status == h.ss.DONE
              and all(s.merged_at for s in h.seq().stages)
              and not auto_ship.owns(ws.auto_ship)
              and not win._auto_ship_timer.isActive()
              and "Stage" not in win._card_for_agent(
                  h.lead.id).lane_mark.text(), h.seq())
        h.finish("A4")
        h.finish("A9")
        h.tick()
        check("stages full: work finished later ships nothing",
              h.asks() == 4 and h.told == [], h.told)


@outside_git()
def test_staged_ship_once():
    """A restart before the request, while it goes in, after it, and before
    its merge is seen. One request each time, the full group, and an
    uncertain one is the user's."""
    from app import plan_dispatch
    with _ships("ai-hive-stages-once-", ("Lead", "A4", "A5")) as h:
        win, ws, by, ss = h.win, h.ws, h.by, h.ss
        by["A4"]._busy = by["A5"]._busy = True
        h.r.step(1)
        ok = win._save_now
        check("stages once: approved", h.approve(["A4", "A5"]) == "", h.told)
        h.finish("A4")
        h.tick()
        h.restart()
        h.tick()
        check("stages once: a restart before it is asked keeps the group",
              h.asks() == 0 and len(h.seq().stages[0].members) == 2)
        h.finish("A5")
        win._save_now = lambda: False
        h.tick()
        check("stages once: nothing is typed while nothing can be saved",
              h.asks() == 0 and h.seq().stages[0].request is None)
        win._save_now = ok
        win.staged_ships._retry.clear()

        # it dies between the save and the first character
        send, died = win._send_ship, []
        win._send_ship = lambda *a: died.append(h.disk())
        h.tick()
        check("stages once: it is on disk before it is typed",
              len(died) == 1 and '"asking"' in died[0] and h.asks() == 0)
        win._send_ship = send
        h.restart(died[0])
        with _swap((plan_dispatch, "_was_said", lambda _a, _t: None)):
            h.tick()
        req = h.seq().stages[0].request
        check("stages once: when nobody can tell, the user is asked",
              h.asks() == 0 and req and req.state == ss.UNSURE
              and "needs you" in win.staged_ships.chip(ws), req)
        win.staged_ships.ask_again(ws.id)
        h.tick()
        check("stages once: Ask again asks, once, for the whole group",
              h.asks() == 1 and h.asked() == ["A4", "A5"], h.asked())

        # it dies while the request goes in, and its words are there
        h.restart()
        with _swap((plan_dispatch, "_was_said", lambda _a, _t: True)):
            h.tick()
        check("stages once: found in the conversation, it counts as asked",
              h.asks() == 1 and h.seq().stages[0].request.state == ss.ASKED)
        h.rest(h.lead)
        h.restart()
        h.tick()
        check("stages once: a restart after it asks nothing again",
              h.asks() == 1)
        _land(h, by["A4"])
        h.tick()
        check("stages once: a partial merge does not move it on, or shrink "
              "what is waited for", not h.seq().stages[0].merged_at
              and h.asks() == 1 and "Not merged yet: A5"
              in win.staged_ships.status_text(ws),
              win.staged_ships.status_text(ws))
        _land(h, by["A5"])
        h.restart()
        h.tick()
        check("stages once: a merge made while AI Hive was closed counts",
              h.asks() == 1 and h.seq().stages[0].merged_at)


@outside_git()
def test_staged_ship_not_asked():
    """A request that certainly did not go in pauses the stages, and one
    whose conversation shows nothing after a crash is asked for again. The
    lanes are read again after the wait, for real here."""
    from app import plan_dispatch
    with _ships("ai-hive-stages-not-", ("Lead", "A7")) as h:
        win, ws, by, ss = h.win, h.ws, h.by, h.ss
        by["A7"]._busy = True
        h.r.step(1)
        check("stages not asked: approved", h.approve(["A7"]) == "")
        h.finish("A7", reviewed=False)
        h.tick()
        check("stages not asked: a flag nobody reviewed ships nothing",
              h.asks() == 0 and "not verified"
              in win.staged_ships.status_text(ws),
              win.staged_ships.status_text(ws))
        _reviewed(by["A7"].spec.lane["root"])
        by["Lead"].nudge = lambda *_a: False
        h.r.step(1)
        h.look(3)
        h.pokes.clear()
        h.look(3)
        check("stages not asked: no request on a read from before the wait, "
              "and one new read asked for", len(h.pokes) <= 1
              and h.seq().status == ss.ON and h.told == []
              and "reading the lanes again" in
              win.staged_ships.status_text(ws),
              win.staged_ships.status_text(ws))
        h.r.step(1)
        h.look(2)
        check("stages not asked: one that could not go in pauses it, unsent",
              h.seq().status == ss.PAUSED
              and h.seq().stages[0].request is None, h.seq())
        del by["Lead"].nudge
        h.tick(False)
        check("stages not asked: ...and is not tried again by itself",
              h.asks() == 0 and len(h.told) == 1, h.told)
        check("stages not asked: Resume asks",
              win.staged_ships.resume(ws.id) == ""
              and (h.tick(False), h.asks())[1] == 1)
        h.enter()

        # the transcript shows that nothing was said: asked for real
        h.restart()
        cfg = json.loads(json.dumps(ws.auto_ship))
        cfg["stages"]["stages"][0]["request"]["state"] = "asking"
        check("stages not asked: the text was noted as sent before its Enter",
              len(cfg["sent"]) == 1, cfg["sent"])
        win.manager.set_auto_ship(ws.id, cfg)
        h.rest(h.lead)
        with _swap((plan_dispatch, "_was_said", lambda _a, _t: False)):
            h.tick()
        check("stages not asked: proof that nothing went in starts the wait "
              "over", h.asks() == 2 and h.asked() == ["A7"], h.asks())
        h.enter()
        h.rest(h.lead)
        # the lane's next task is finished before the user has it asked again
        by["A7"]._last_submit_ts = time.time()
        h.finish("A7")
        h.tick()
        win.staged_ships.ask_again(ws.id)
        h.tick()
        check("stages not asked: Ask again never takes the next task along",
              h.asks() == 2 and "newer work"
              in win.staged_ships.status_text(ws),
              win.staged_ships.status_text(ws))


@outside_git()
def test_staged_ship_next_task():
    """A4 is done and waits for A5. Its agent's own fix is still the task
    that was approved. Once A4 was sent something new, only the finished
    commit is, and the next task's work never ships on it."""
    with _ships("ai-hive-stages-next-", ("Lead", "A4", "A5")) as h:
        desk, a4 = h.win.staged_ships, h.by["A4"]
        a4._busy = h.by["A5"]._busy = True
        h.r.step(1)
        check("stages next: approved", h.approve(["A4", "A5"]) == "")
        h.finish("A4")
        h.tick()
        fix = h.finish("A4")
        h.tick()
        m = h.seq().stages[0].members[0]
        check("stages next: a fix within the task moves the approval",
              m.source.pinned == fix and m.kind == h.ss.NOW, m)
        a4._last_submit_ts = time.time() + 2    # the user's next task
        h.look()
        check("stages next: anything new sent to the lane seals it",
              h.seq().stages[0].members[0].kind == h.ss.THIS)
        h.win._save_now()       # the app's own save, off in this rig
        h.restart()
        a4._last_submit_ts = 0.0
        h.tick(False)
        m = h.seq().stages[0].members[0]
        check("stages next: a question alone holds nothing, also after a "
              "restart", m.kind == h.ss.THIS and m.source.pinned == fix
              and not desk.state(h.ws.id).problems, m)
        h.finish("A4")
        h.finish("A5")
        h.tick()
        desk = h.win.staged_ships
        check("stages next: the next task's work holds the stage",
              h.asks() == 0 and h.seq().stages[0].members[0].source.pinned
              == fix and "newer work" in desk.status_text(h.ws),
              desk.status_text(h.ws))
        check("stages next: ...until the user approves it",
              h.approve(["A4", "A5"]) == "" and (h.tick(), h.asks())[1] == 1
              and h.asked() == ["A4", "A5"], desk.status_text(h.ws))

    # the same with a flag that no review saw. `looks`: AI Hive looked at the
    # lane between the message and the next flag, or not
    for looks in (True, False):
        with _ships("ai-hive-stages-unrev-", ("Lead", "A4")) as h:
            desk, a4 = h.win.staged_ships, h.by["A4"]
            a4._busy = True
            h.r.step(1)
            h.approve(["A4"])
            first = h.finish("A4", reviewed=False)
            h.tick()
            told = time.time() + 2      # the user's next task
            a4._last_submit_ts = told
            if looks:
                h.look()
            time.sleep(max(0.0, told + 1.1 - time.time()))
            h.finish("A4")
            a4._last_submit_ts = told   # finish() clears it
            h.tick()
            m = h.seq().stages[0].members[0]
            check("stages next: an unverified flag is no approval of the "
                  f"next task either, looked={looks}",
                  h.asks() == 0 and m.source.pinned == first
                  and "newer work" in desk.status_text(h.ws),
                  (m, desk.status_text(h.ws)))


@outside_git()
def test_staged_ship_scope():
    """What was approved is what ships: a task that is replaced, a message
    that is edited, a lane or an integrator that goes, and a target that
    moves all hold it. A merge by hand counts, pausing keeps the evidence
    coming, and an edit keeps what is done."""
    with _ships("ai-hive-stages-scope-",
                ("Lead", "A4", "A5", "A6", "A7", "A8")) as h:
        r, win, ws, by, ss = h.r, h.win, h.ws, h.by, h.ss
        desk = win.staged_ships
        first = h.finish("A4")
        r.step(1)
        r.arm(by["A5"], [by["A4"]], update=True)
        r.arm(by["A6"], [by["A4"], by["A5"]], mode="any", update=True)
        old = h.finish("A7")
        r.step(1)
        r.arm(by["A7"], [by["A5"]], update=False)
        r.step(1)
        check("stages scope: a flag from before and a message is two tasks",
              "Pick which task of A7" in h.approve(["A4"], ["A5"], ["A7"]))
        check("stages scope: a circular order is refused",
              "earlier stage" in h.approve(["A5"], ["A4"]))
        check("stages scope: approved with this task and the next picked",
              h.approve(["A4"], ["A5"], ["A7"], A7=ss.SCHEDULED) == "")
        early = desk.drafted(ws.id)
        h.box("my own words")
        h.tick()
        check("stages scope: a draft in the integrator's box is waited for",
              h.asks() == 0 and "input box" in desk.status_text(ws),
              desk.status_text(ws))
        second = h.finish("A4")
        h.tick()
        h.box()
        h.tick(False)
        check("stages scope: newer work can't ship on the old approval",
              h.asks() == 0 and first != second
              and "newer work" in desk.status_text(ws)
              and "needs you" in desk.chip(ws), desk.status_text(ws))
        logged = sum("on hold" in x for x in h.audit)
        h.look(2)
        check("stages scope: ...which is said once, not on every look",
              logged == 1 == sum("on hold" in x for x in h.audit))
        check("stages scope: a new approval takes the new work",
              h.approve(["A4"], ["A5"], ["A7"], A7=ss.SCHEDULED) == ""
              and (h.tick(), h.asks())[1] == 1)
        h.enter()
        h.rest(h.lead)

        _land(h, by["A4"])
        desk.pause(ws.id)
        h.tick()
        check("stages scope: a merge while paused is still seen",
              h.seq().stages[0].merged_at and h.seq().status == ss.PAUSED
              and "paused" in desk.chip(ws))
        check("stages scope: an edit of stages that moved on is refused",
              "moved on" in desk.approve(ws.id, early))
        early.stages, early.token = [], desk.token(ws.id)
        check("stages scope: ...and so is one that leaves nothing to ship",
              "Add a stage" in desk.approve(ws.id, early))
        h.start("A5")           # its message still went out
        h.finish("A5")
        h.tick()
        check("stages scope: paused, nothing is asked, and messages still "
              "go out", h.asks() == 1 and h.seq().stages[1].members[0]
              .started and r.typed(by["A5"]).count("go on") == 1)
        d = desk.drafted(ws.id)
        d.stages.append({"name": "Tools", "lanes": {next(
            o.key for o in desk.options(ws.id) if o.name == "A8"): "next"}})
        seen = desk.check_draft(ws.id, d)
        said = ss.changes(h.seq(), desk.drafted_stages(ws.id, d, seen, 1.0))
        check("stages scope: an edit says what it changes, and warns about a "
              "lane nobody starts", any("A8 is added to stage 4" in s
                                        for s in said)
              and any("A8 has no scheduled" in s for s in seen.warnings),
              (said, seen))
        before = h.seq().stages
        check("stages scope: approved again, the done stage and the started "
              "task are kept", desk.approve(ws.id, d) == ""
              and h.seq().stages[0] == before[0]
              and h.seq().stages[1].members[0].started
              and h.seq().status == ss.ON and len(h.seq().stages) == 4)

        # A5 is merged by hand before AI Hive asks
        _land(h, by["A5"])
        h.tick()
        check("stages scope: a merge by hand moves it on without a request",
              h.asks() == 1 and h.seq().stages[1].merged_at
              and h.seq().stages[1].request is None, h.seq().stages[1])
        h.start("A7")
        h.tick()
        m7 = h.seq().stages[2].members[0]
        check("stages scope: the flag from before never ships as the next "
              "task", h.asks() == 1 and m7.started and not m7.source.pinned
              and old not in r.typed(h.lead), m7)


@outside_git()
def test_staged_ship_changes():
    """What the approval rests on goes away: the integrator, the target, a
    lane, a scheduled message. Each holds it with the reason."""
    with _ships("ai-hive-stages-goes-",
                ("Lead", "A5", "A6", "A8")) as h:
        r, win, ws, by, ss = h.r, h.win, h.ws, h.by, h.ss
        desk = win.staged_ships
        by["A5"]._busy = True
        r.step(1)
        check("stages change: approved", h.approve(["A5"], ["A8"]) == "")
        win.manager.set_integrator(ws.id, "")
        h.finish("A5")
        h.tick()
        check("stages change: without its integrator it is paused",
              h.seq().status == ss.PAUSED and h.asks() == 0
              and "integrator" in desk.resume(ws.id))
        win.manager.set_integrator(ws.id, h.lead.id)
        h.tick(False)
        check("stages change: ...and a new one does not go on by itself",
              h.asks() == 0)
        h.lead.spec.lane["base"] = "develop"
        desk.resume(ws.id)
        check("stages change: another target pauses it again",
              h.seq().status == ss.PAUSED and "develop" in h.seq().why
              and h.asks() == 0, h.seq().why)
        h.lead.spec.lane["base"] = "main"
        check("stages change: ...until the user resumes",
              desk.resume(ws.id) == "" and (h.tick(False), h.asks())[1] == 1)
        h.enter()
        h.rest(h.lead)
        _land(h, by["A5"])
        win.manager.remove_terminal(ws.id, by["A8"].id)
        h.tick()
        h.look(2)
        check("stages change: a closed lane pauses it, and the stage keeps "
              "its place", h.seq().status == ss.PAUSED and "A8" in h.seq().why
              and len(h.seq().stages) == 2 and h.asks() == 1, h.seq().why)

        # an edited and a cancelled message
        desk.end(ws.id)
        check("stages change: ended, nothing is left on",
              "stages" not in ws.auto_ship and desk.chip(ws) == "")
        h.finish("A5")
        r.step(1)
        w6 = r.arm(by["A6"], [by["A5"]], update=True, text="six")
        check("stages change: a new order", h.approve(["A5"], ["A6"]) == "")
        new = w6.from_dict(w6.to_dict())
        new.text = "something else"
        by["A6"].replace_event_wait(w6.id, new)
        h.look()
        check("stages change: an edited message no longer has the approval",
              any("was edited" in p for p in desk.state(ws.id).problems),
              desk.state(ws.id).problems)
        by["A6"].drop_event_wait(w6.id)
        h.look()
        check("stages change: ...nor does a cancelled one's lane",
              any("cancelled" in p for p in desk.state(ws.id).problems), desk.state(ws.id).problems)


@outside_git()
def test_staged_ship_owner_and_dialog():
    """One thing ships per workspace: a plan and approved stages refuse each
    other, both ways, and the older two ways end the stages only by the
    user's own pick. The dialog approves what it shows."""
    from PySide6.QtWidgets import QApplication
    from app import auto_ship, plan_dispatch, ui_theme
    from app.widgets.auto_ship_dialog import AutoShipDialog
    with _ships("ai-hive-stages-dlg-", ("Lead", "A3", "A4", "A5")) as h:
        r, win, ws, by, ss = h.r, h.win, h.ws, h.by, h.ss
        desk = win.staged_ships
        by["A3"]._busy = True
        r.step(1)
        r.arm(by["A4"], [by["A3"]], update=True, text="<b>four</b>")
        r.step(1)

        def dialog():
            return AutoShipDialog("Lead", ws.auto_ship, [
                (by["A3"].spec.uid, "A3", "")], win, desk, ws.id)
        dlg = dialog()
        dlg.show()
        ok = dlg.buttons.button(dlg.buttons.StandardButton.Ok)
        check("stages dialog: off, on every lane as before",
              not dlg.on.isChecked() and dlg.every.isChecked()
              and dlg.panel.isHidden() and dlg.values()["all"])
        dlg.on.setChecked(True)
        dlg.picked.setChecked(True)
        check("stages dialog: selected lanes need a pick, as before",
              not ok.isEnabled() and not dlg.box.isHidden())
        dlg.staged.setChecked(True)
        panel = dlg.panel
        check("stages dialog: no stage, nothing to approve",
              not panel.isHidden() and ok.text() == "Approve stages"
              and not ok.isEnabled() and dlg.box.isHidden())
        panel.build_btn.click()
        text = panel.details.toPlainText()
        check("stages dialog: built from the messages, it shows lanes, tasks, "
              "reviewers and why",
              panel.table.rowCount() == 2 and ok.isEnabled()
              and "A4: Scheduled: <b>four</b>" in text and "Reviewed by" in text
              and "Once A3 is merged into main" in text
              and "Excluded: A5" in panel.footer.text()
              and "after stage 2" in panel.footer.text(), text)
        app, old = QApplication.instance(), QApplication.instance().styleSheet()
        app.setStyleSheet(ui_theme.build_qss())
        pump(50)
        head = panel.table.horizontalHeader()
        shade = head.grab().toImage().pixelColor(2, 4).name()
        app.setStyleSheet(old)
        check("stages dialog: the table's header follows the theme",
              shade == ui_theme.Palette.BG_PANEL.lower(), shade)
        room = dlg.screen().availableGeometry()
        check("stages dialog: it stays on the screen, and fits a laptop's",
              room.contains(dlg.geometry())
              and dlg.minimumSizeHint().height() <= 600
              and dlg.scroll.minimumSizeHint().width() <= 700
              and panel.minimumSizeHint().width()
              <= dlg.scroll.viewport().width(),
              (dlg.geometry(), dlg.minimumSizeHint(),
               panel.minimumSizeHint(), dlg.scroll.viewport().width()))
        panel.table.selectRow(1)
        panel.up_btn.click()
        check("stages dialog: an order that can't work can't be approved",
              not ok.isEnabled() and "earlier stage"
              in panel.problem_label.text() and panel.index() == 0,
              panel.problem_label.text())
        panel.down_btn.click()
        panel.add_btn.click()
        key5 = next(o.key for o in desk.options(ws.id) if o.name == "A5")
        check("stages dialog: a lane is offered in one stage only",
              not panel.rows[_lane_key(desk, ws, "A3")][0].isEnabled()
              and panel.rows[key5][0].isEnabled())
        box, gone = panel.rows[key5][0], []
        box.destroyed.connect(lambda *_a: gone.append(1))
        box.toggled.connect(lambda _on: gone.append("still there"))
        box.click()
        check("stages dialog: a ticked lane's box outlives its own click",
              gone == ["still there"] and panel.rows[key5][0] is not box
              and not box.isVisible(), gone)
        panel.name_edit.textEdited.emit("Tools")
        check("stages dialog: added by hand, renamed, with its warning",
              ok.isEnabled() and "Stage 3: Tools" in
              panel.details.toPlainText() and "A5 has no scheduled start"
              in panel.details.toPlainText(), panel.details.toPlainText())
        panel.remove_btn.click()
        dlg.reject()
        check("stages dialog: Cancel approves nothing",
              "stages" not in ws.auto_ship)
        dlg.deleteLater()

        dlg = dialog()
        dlg.show()
        dlg.on.setChecked(True)
        dlg.staged.setChecked(True)
        dlg.panel.build_btn.click()
        with _swap((win.plans, "going", lambda _w: True)):
            dlg.accept()
            check("stages owner: a plan at work refuses the stages",
                  "stages" not in ws.auto_ship
                  and "plan is at work" in dlg.panel.banner.text())
        dlg.accept()
        check("stages dialog: Approve stages turns them on",
              dlg.values() == {"stages": True, "then": ""} and h.seq().status == ss.ON)
        dlg.deleteLater()
        caps = plan_dispatch.HiveDispatcher._no_auto_ship(ws)
        check("stages owner: ...and approved stages keep a plan from "
              "starting, saying how to end them",
              caps.ok is False and "in stages" in caps.detail, caps)
        desk.pause(ws.id)
        check("stages owner: paused ones too", plan_dispatch.HiveDispatcher
              ._no_auto_ship(ws).ok is False)
        desk.resume(ws.id)

        dlg = dialog()
        dlg.show()
        ok = dlg.buttons.button(dlg.buttons.StandardButton.Ok)
        panel = dlg.panel
        check("stages dialog: opened on stages that are on, it shows them",
              dlg.on.isChecked() and dlg.staged.isChecked()
              and ok.isHidden() and not panel.pause_btn.isHidden()
              and panel.table.item(1, 2).text() == "Waiting for stage 1",
              panel.table.item(1, 2).text())
        panel.pause_btn.click()
        check("stages dialog: Pause holds them", h.seq().status == ss.PAUSED
              and not panel.resume_btn.isHidden())
        panel.resume_btn.click()
        panel.edit_btn.click()
        check("stages dialog: Edit stages starts from what was approved",
              not ok.isHidden() and ok.isEnabled()
              and "As approved: Scheduled" in panel.details.toPlainText()
              and "None. Approving" in panel.details.toPlainText(),
              panel.details.toPlainText())
        dlg.every.setChecked(True)
        check("stages dialog: another way says that it ends the stages",
              not dlg.ends.isHidden() and ok.text() == "OK")
        dlg.reject()
        dlg.deleteLater()

        # through the chip's own way in
        win._ask_auto_ship = lambda *_a: None
        win._edit_auto_ship(ws.id, h.lead)
        check("stages dialog: Close leaves the stages on",
              auto_ship.owns(ws.auto_ship))
        win._ask_auto_ship = lambda *_a: {"on": True, "all": True, "uids": []}
        win._edit_auto_ship(ws.id, h.lead)
        check("stages dialog: picking every lane ends them and turns that on",
              "stages" not in ws.auto_ship and auto_ship.is_on(ws.auto_ship)
              and ws.auto_ship["all"], ws.auto_ship)
        win.manager.set_auto_ship(ws.id, {**ws.auto_ship, "on": True,
                                          "stages": {"status": "on"}})
        dlg = dialog()
        check("stages dialog: a record that can't be read ships nothing and "
              "is said", not auto_ship.owns(ws.auto_ship)
              and "could not be read" in dlg.panel.banner.text())
        dlg.deleteLater()
        pump(1)


@outside_git()
def test_staged_ship_and_roles():
    """A role holder's lane is never shipped, so an agent whose lane a stage
    still waits for gets no role until the user takes it out."""
    with _ships("ai-hive-stages-roles-", ("Lead", "A4", "A5")) as h:
        ws, by, hold = h.ws, h.by, h.win.planning.lane_hold
        h.finish("A4")
        h.r.step(1)
        check("stages roles: before any order an idle lane is free",
              hold(ws, by["A5"], unread=True) == "", hold(ws, by["A5"]))
        check("stages roles: approved", h.approve(["A4"], ["A5"]) == "")
        check("stages roles: a lane in a later stage gets no role",
              "still has to ship" in hold(ws, by["A5"], unread=True),
              hold(ws, by["A5"]))
        h.win.planning.confirm = lambda *_a: True
        h.win.planning.act(ws.id, by["A5"], "planner")
        check("stages roles: ...and the click says why",
              h.win.manager.planner(ws.id) is None
              and "still has to ship" in h.told[-1], h.told)
        h.win.staged_ships.end(ws.id)
        check("stages roles: out of the stages it is free again",
              hold(ws, by["A5"], unread=True) == "")


def _lane_key(desk, ws, name):
    return next(o.key for o in desk.options(ws.id) if o.name == name)


@contextmanager
def _after(prefix):
    """_ships with what the PC does after it, on a PC that can't
    hibernate."""
    from app import power_actions
    from app.widgets.auto_ship_dialog import AutoShipDialog
    from .harness import POWER_ACTIONS
    with _swap((power_actions, "unavailable",
                lambda what: "No." if what == "hibernate" else "")), \
            _ships(prefix, ("Lead", "A3", "A4")) as h:
        win, ws, after = h.win, h.ws, h.win.after_ship
        POWER_ACTIONS.clear()
        h.done = POWER_ACTIONS
        h.after = after

        def dialog(then=""):
            return AutoShipDialog("Lead", ws.auto_ship, [
                (h.by["A3"].spec.uid, "A3", "")], win, win.staged_ships,
                ws.id, then)
        h.dialog = dialog

        def pick(**got):
            win._ask_auto_ship = lambda *_a: got
            win._edit_auto_ship(ws.id, h.lead)
        h.pick = pick

        def look():
            want = after._wants.get(ws.id)
            if want is not None:
                want.looked = 0.0
            for _ in range(2):
                after.tick()
                win.lane_ops.drain()
                pump(20)
        h.later = look

        def ship(name):
            """Its lane is done and asked for."""
            sha = h.finish(name)
            h.tick()
            h.enter()
            return sha
        h.ship = ship
        yield h


@outside_git()
def test_after_ship_picked():
    """What the PC does once picked lanes are merged: only after the target
    has every commit, with no agent at work, after a countdown the user can
    cancel."""
    from PySide6.QtWidgets import QApplication
    from app import auto_ship
    from app.widgets.after_ship import COUNTDOWN_S
    with _after("ai-hive-after-a-") as h:
        win, ws, by, after = h.win, h.ws, h.by, h.after
        dialog, pick, look, a3 = h.dialog, h.pick, h.later, by["A3"].spec
        dlg = dialog()
        model, ok = dlg.then.model(), dlg.buttons.button(
            dlg.buttons.StandardButton.Ok)
        check("after ship: the dialog offers nothing until Auto-ship is on",
              not dlg.then.isEnabled() and dlg.values()["then"] == "")
        dlg.on.setChecked(True)
        check("after ship: what this PC can't do is greyed out",
              [model.item(i).isEnabled() for i in range(model.rowCount())]
              == [True, True, False, True, True]
              and dlg.then.itemText(2) == "Hibernate")
        dlg.then.setCurrentIndex(dlg.then.findData("sleep"))
        check("after ship: the pick is part of the answer",
              dlg.values()["then"] == "sleep" and not ok.isHidden())
        dlg.deleteLater()

        # picked lanes: off as soon as they are sent, still waiting to land
        pick(on=True, all=False, uids=[a3.uid], then="sleep")
        check("after ship: the chip's menu says so",
              win._auto_ship_offer(ws, h.lead)[0]
              == "Auto-ship (A3, then sleep)…",
              win._auto_ship_offer(ws, h.lead)[0])
        look()
        check("after ship: nothing sent, nothing happens",
              after._box is None and after.armed())
        sha = h.ship("A3")
        check("after ship: asked, Auto-ship is off and it waits for the "
              "merge", h.asks() == 1 and not auto_ship.is_on(ws.auto_ship)
              and [r[2] for r in after._wants[ws.id].due] == [sha]
              and win._auto_ship_offer(ws, h.lead)[0]
              == "Auto-ship (shipping, then sleep)…", after._wants)
        h.rest(h.lead)
        look()
        check("after ship: an idle integrator is not a merge",
              after._box is None and "not merged" in after.note(ws.id),
              after.note(ws.id))
        dlg = dialog("sleep")
        check("after ship: while it waits, the dialog can still change it",
              not dlg.on.isChecked() and dlg.then.isEnabled()
              and dlg.values()["then"] == "sleep")
        dlg.deleteLater()
        pick(on=False, all=False, uids=[], then="shutdown")
        check("after ship: changed, it waits for the same commits",
              after.chosen(ws.id) == "shutdown"
              and len(after._wants[ws.id].due) == 1)
        pick(on=False, all=False, uids=[], then="sleep")

        _land(h, by["A3"])
        by["A4"]._busy = True
        look()
        check("after ship: merged, but another agent is working",
              after._box is None and after.note(ws.id) == "A4 is working",
              after.note(ws.id))
        by["A4"]._busy = False
        look()
        check("after ship: merged and quiet, it counts down",
              after._box is not None and h.done == []
              and f"sleep in {COUNTDOWN_S} seconds" in after._box.label.text())
        over = dialog()
        over.setModal(True)
        after._close_box()
        over.show()
        look()
        check("after ship: Cancel can be clicked over an open dialog",
              QApplication.activeModalWidget() is after._box
              and after._box is not None)
        over.reject()
        over.deleteLater()
        win.planning._live["c"] = [None, None, None, ws.id, False]
        after._count()
        check("after ship: a model asked about a draft holds it",
              after._box is None and after._hold(ws, after._wants[ws.id]))
        win.planning._live.clear()
        look()
        by["A4"]._busy = True
        after._count()
        check("after ship: work that starts takes the countdown back",
              after._box is None and after.armed())
        by["A4"]._busy = False
        look()
        after._box.reject()
        check("after ship: Cancel ends it for good",
              not after.armed() and after._box is None
              and h.done == [])
        look()
        check("after ship: ...and nothing comes back", after._box is None)


@outside_git()
def test_after_ship_waits_for_work_due_soon():
    """An agent that looks idle still keeps the PC on while work of its own
    is due soon: a scheduled message, a usage limit's reset, sub-agents."""
    import time
    from app import transcripts
    from app.process_worker import AgentKind
    with _after("ai-hive-after-d-") as h:
        win, by, after, look = h.win, h.by, h.after, h.later
        h.pick(on=True, all=True, uids=[], then="shutdown")
        h.ship("A3")
        h.rest(h.lead)
        _land(h, by["A3"])
        look()
        check("after ship, due soon: nothing due, it counts down",
              after._box is not None, after.note(h.ws.id))
        a4, hour = by["A4"], 3600

        msg = a4.schedule_message("go on", time.time() + hour)
        after._count()
        look()
        check("after ship, due soon: a scheduled message keeps the PC on",
              after._box is None and "scheduled message for A4"
              in after.note(h.ws.id), after.note(h.ws.id))
        msg.due_ts = time.time() + 72 * hour
        look()
        check("after ship, due soon: ...one in three days does not",
              after._box is not None, after.note(h.ws.id))
        msg.due_ts = time.time() + hour
        kind, a4.spec.kind = a4.spec.kind, AgentKind.POWERSHELL
        after._count()
        look()
        check("after ship, due soon: ...and so does a terminal's own",
              after._box is None and "scheduled message for A4"
              in after.note(h.ws.id), after.note(h.ws.id))
        a4.spec.kind = kind
        a4._scheduled.clear()

        win._auto_continue = True
        with _swap((a4, "is_running", lambda: True)):
            a4.mark_limit_blocked(time.time() + hour, from_startup=False)
            after._count()
            look()
            check("after ship, due soon: a limit that resets soon keeps the "
                  "PC on", after._box is None and "A4 goes on"
                  in after.note(h.ws.id), after.note(h.ws.id))
            win._auto_continue = False
            look()
            check("after ship, due soon: ...not when nothing resumes the "
                  "agent", after._box is not None, after.note(h.ws.id))
            win._auto_continue = True
            a4.clear_limit_block()
            a4.mark_limit_blocked(time.time() + 72 * hour,
                                  from_startup=False)
            look()
            check("after ship, due soon: ...nor a weekly limit",
                  after._box is not None, after.note(h.ws.id))
            a4.clear_limit_block()

            a4.spec.session_id = "after-ship-sub"
            with _swap((transcripts, "working_subagents",
                        lambda path, *_a: ["scout"]
                        if "after-ship-sub" in path else [])):
                after._count()
                look()
                check("after ship, due soon: running sub-agents keep the PC "
                      "on", after._box is None and "A4 has sub-agents"
                      in after.note(h.ws.id), after.note(h.ws.id))
        check("after ship, due soon: and the PC stayed on throughout",
              h.done == [])


@outside_git()
def test_after_ship_every():
    """Every lane, chosen while the ship is under way: it means that ship,
    happens once, and no older merge sets it off."""
    from app import auto_ship
    from app.widgets.after_ship import COUNTDOWN_S
    with _after("ai-hive-after-b-") as h:
        win, ws, by, after = h.win, h.ws, h.by, h.after
        pick, look, a3 = h.pick, h.later, by["A3"].spec
        pick(on=True, all=True, uids=[])
        sha = h.ship("A3")
        pick(on=True, all=True, uids=[], then="sleep")
        check("after ship: picked during a ship, it means that ship",
              [r[2] for r in after._wants[ws.id].due] == [sha],
              after._wants)
        h.rest(h.lead)
        _land(h, by["A3"])
        look()
        check("after ship: every lane, merged: it counts down",
              after._box is not None, after.note(ws.id))
        for _ in range(COUNTDOWN_S):
            after._count()
        check("after ship: at zero it happens, once",
              h.done == ["sleep"] and not after.armed()
              and after._box is None, h.done)
        check("after ship: Auto-ship itself stays on",
              auto_ship.is_on(ws.auto_ship))
        pick(on=True, all=True, uids=[], then="sleep")
        pick(on=False, all=True, uids=[], then="")
        check("after ship: turning Auto-ship off forgets it",
              not after.armed())

        # the merged work is still on record as sent while Auto-ship is off
        h.r.step(1)
        win.manager.set_auto_ship(ws.id, {**ws.auto_ship, "sent": [
            [auto_ship.lane_key(a3.lane["root"]), sha]]})
        pick(on=True, all=True, uids=[], then="shutdown")
        look()
        check("after ship: an old merge is not the one it waits for",
              after._box is None and after._wants[ws.id].due == [],
              after._wants)


@outside_git()
def test_after_ship_stages():
    """Stages: after the last one is merged, never when the user ends them,
    and AI Hive closes before Windows does."""
    from app.widgets.after_ship import COUNTDOWN_S
    with _after("ai-hive-after-c-") as h:
        win, ws, by, after = h.win, h.ws, h.by, h.after
        dialog, pick, look = h.dialog, h.pick, h.later
        by["A3"]._busy = True
        h.r.step(1)
        h.approve(("A3",), ("A4",))
        pick(stages=True, then="shutdown")
        win.staged_ships.end(ws.id)
        check("after ship: ending the stages keeps the PC on",
              not after.armed())
        h.r.step(1)
        h.approve(("A3",), ("A4",))
        pick(stages=True, then="shutdown")
        dlg = dialog()
        dlg.show()
        ok = dlg.buttons.button(dlg.buttons.StandardButton.Ok)
        hidden = ok.isHidden()
        dlg.then.setCurrentIndex(dlg.then.findData("logoff"))
        shown = not ok.isHidden() and ok.isEnabled() and ok.text() == "OK"
        dlg.accept()
        check("after ship: with stages on, only this changes",
              hidden and shown and dlg.values()
              == {"stages": True, "then": "logoff"})
        dlg.deleteLater()
        h.ship("A3")
        h.rest(h.lead)
        _land(h, by["A3"])
        h.tick()
        look()
        check("after ship: one stage merged is not all of them",
              after._box is None and "stage" in after.note(ws.id),
              after.note(ws.id))
        h.ship("A4")
        h.rest(h.lead)
        _land(h, by["A4"])
        h.tick()
        look()
        check("after ship: the last stage merged, it counts down",
              after._box is not None
              and "shut down in" in after._box.label.text(),
              (after.note(ws.id), ws.auto_ship.get("stages")))
        h.done.clear()
        for _ in range(COUNTDOWN_S):
            after._count()
        check("after ship: AI Hive closes before Windows shuts down",
              win._closing and h.done == ["shutdown"], h.done)
        saved = json.loads(win.store.path.read_text(encoding="utf-8"))
        check("after ship: ...saved, without the shutdown in it",
              saved["workspaces"] and "then" not in saved["workspaces"][0][
                  "auto_ship"])


def test_power_actions():
    """What this PC offers is read without an error, and nothing unknown is
    ever done."""
    from app import power_actions as pa
    got = {key: pa.unavailable(key) for key, _n, _v in pa.ACTIONS}
    check("power: log off and shut down are always there",
          got["logoff"] == got["shutdown"] == "", got)
    check("power: the other two are there, or say why not", all(
        "did not say" not in why for why in got.values()), got)
    check("power: an unknown action is refused", pa.unavailable("format"))
    empty = bytes(76)
    with _swap((pa, "_capabilities", lambda: empty)):
        check("power: no sleep state, no sleep", pa.unavailable("sleep"))
    s0 = bytes(1 if i == 20 else 0 for i in range(76))
    with _swap((pa, "_capabilities", lambda: s0)):
        check("power: a Modern Standby PC can sleep, the other way",
              pa.unavailable("sleep") == "" and not pa._classic_sleep(s0))
