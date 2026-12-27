"""Usage readouts: token and plan usage, the Gemini usage poll, and the
usage pills in the top bar."""

import os
import shutil
import tempfile
import time
from pathlib import Path

from .harness import SCRATCH_CWD, check, pump


def test_token_usage_badge():
    """The card header shows a compact context-window usage badge (e.g.
    "20% of 1M") read from the transcript's last assistant usage record.
    Transient like the AI title: computed from input+cache+output tokens,
    sized to the model's window, sidechains skipped, never persisted."""
    import json as _json
    from PySide6.QtWidgets import QApplication
    from app import transcripts
    from app.terminal_agent import TerminalAgent
    from app.process_worker import AgentKind, build_spec

    QApplication.instance() or QApplication([])

    # --- context-window sizing per model ---
    check("tokens: opus-4.x sized to the 1M window",
          transcripts.context_window_for("claude-opus-4-8") == 1_000_000)
    check("tokens: unknown model falls back to 200K",
          transcripts.context_window_for("some-old-model") == 200_000)

    # --- transcript parsing: last main-turn usage, sidechains skipped ---
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-tokens-"))
    tpath = tmp / "conv.jsonl"

    def _asst(inp, cc, cr, out, model="claude-opus-4-8", side=False):
        return {"type": "assistant", "isSidechain": side,
                "message": {"model": model, "role": "assistant",
                            "usage": {"input_tokens": inp,
                                      "cache_creation_input_tokens": cc,
                                      "cache_read_input_tokens": cr,
                                      "output_tokens": out}}}

    recs = [{"type": "user", "text": "hi"},
            _asst(10, 0, 100, 50),                 # early main turn
            _asst(5, 0, 999999, 5, side=True),     # sub-agent: must be ignored
            _asst(100, 900, 199000, 1000)]         # latest main turn -> 201000
    tpath.write_text("\n".join(_json.dumps(r) for r in recs) + "\n",
                     encoding="utf-8")
    used, window = transcripts._read_latest_token_usage(str(tpath))
    check("tokens: sums the LAST main-conversation usage record, never a "
          "sidechain's", used == 201000, used)
    check("tokens: window bumped to 1M when a turn exceeds 200K",
          window == 1_000_000, window)
    check("tokens: missing file -> (0, 0)",
          transcripts._read_latest_token_usage(str(tmp / "nope.jsonl")) == (0, 0))

    # re-reads when the transcript grows
    with open(tpath, "a", encoding="utf-8") as fh:
        fh.write(_json.dumps(_asst(1, 0, 299999, 0)) + "\n")  # -> 300000
    used2, _ = transcripts._read_latest_token_usage(str(tpath))
    check("tokens: re-reads when the transcript changes", used2 == 300000, used2)

    # a compaction writes no usage record: until the next turn, the reading
    # is the smallest prompt seen (110 above) plus the summary at 4 chars/token
    with open(tpath, "a", encoding="utf-8") as fh:
        fh.write(_json.dumps({"type": "system", "subtype": "compact_boundary",
                              "compactMetadata": {"trigger": "auto",
                                                  "preTokens": 300000}}) + "\n")
        fh.write(_json.dumps({"type": "user", "isCompactSummary": True,
                              "message": {"role": "user",
                                          "content": "s" * 4000}}) + "\n")
    used3, _ = transcripts._read_latest_token_usage(str(tpath))
    check("tokens: a compaction drops the reading without waiting for a turn",
          used3 == 110 + 1000, used3)
    with open(tpath, "a", encoding="utf-8") as fh:
        fh.write(_json.dumps(_asst(2, 0, 49998, 0)) + "\n")   # -> 50000
    used4, _ = transcripts._read_latest_token_usage(str(tpath))
    check("tokens: the next real turn replaces the compaction estimate",
          used4 == 50000, used4)

    def _boundary(post=None, side=False):
        meta = {"trigger": "auto", "preTokens": 300000}
        if post is not None:
            meta["postTokens"] = post
        return {"type": "system", "subtype": "compact_boundary",
                "isSidechain": side, "compactMetadata": meta}

    def _summary(chars):
        return {"type": "user", "isCompactSummary": True,
                "message": {"role": "user", "content": "s" * chars}}

    def _read(recs, name):
        p = tmp / name
        p.write_text("\n".join(_json.dumps(r) for r in recs) + "\n",
                     encoding="utf-8")
        return transcripts._read_latest_token_usage(str(p))

    # newer Claude records what the compaction kept, preserved tail included
    used5, _ = _read([_asst(0, 0, 60000, 10), _boundary(9000),
                      _summary(4000)], "post.jsonl")
    check("tokens: a boundary's postTokens beats the summary estimate",
          used5 == 60000 + 9000, used5)
    # a turn after a compaction carries the old summary, so it can't be the
    # floor even when its prompt is smaller than the first turn's
    used6, _ = _read([_asst(0, 0, 60000, 10), _boundary(), _summary(400),
                      _asst(0, 0, 40000, 10), _boundary(5000),
                      _summary(400)], "twice.jsonl")
    check("tokens: the floor comes from before the first compaction",
          used6 == 60000 + 5000, used6)
    used7, _ = _read([_asst(0, 0, 60000, 10), _boundary(5000, side=True),
                      _summary(400)], "side.jsonl")
    check("tokens: a sub-agent's compaction leaves the reading alone",
          used7 == 60010, used7)
    # haiku sizes at 200K: a 300K turn means the 1M beta, which a compaction
    # doesn't take away
    used8, window8 = _read([_asst(0, 0, 50000, 0, model="claude-haiku-4-5"),
                            _asst(0, 0, 300000, 0, model="claude-haiku-4-5"),
                            _boundary(5000)], "beta.jsonl")
    check("tokens: a compaction keeps the 1M window a turn proved",
          (used8, window8) == (55000, 1_000_000), (used8, window8))
    check("tokens: a summary block whose text isn't a string never raises",
          transcripts._message_text(
              {"message": {"content": [{"type": "text", "text": 5},
                                       {"type": "text", "text": "ok"}]}})
          == "ok")

    # --- agent badge formatting + transient emission ---
    a = TerminalAgent(build_spec(AgentKind.CLAUDE, "Solo", cwd=SCRATCH_CWD))
    seen = []
    a.tokens_changed.connect(seen.append)
    check("tokens: badge empty before any usage", a.token_badge() == "")
    a.set_token_usage(200_000, 1_000_000)
    check("tokens: badge formats as '20% of 1M'",
          a.token_badge() == "20% of 1M" and seen[-1] == "20% of 1M",
          (a.token_badge(), seen))
    a.set_token_usage(50_000, 200_000)
    check("tokens: 200K window renders as 'K'", a.token_badge() == "25% of 200K")
    n = len(seen)
    a.set_token_usage(50_000, 200_000)   # unchanged -> no re-emit
    check("tokens: no signal when usage is unchanged", len(seen) == n)
    a.set_token_usage(0, 0)              # cleared -> badge hidden again
    check("tokens: clearing usage empties the badge", a.token_badge() == "")
    a.deleteLater()


def _claude_limit(key, pct, resets=None):
    from app import claude_usage as cu
    return cu.Limit(key=key, label=cu._LABELS[key], short=cu._SHORT[key],
                    percent=pct, resets_at=resets)


def _claude_window(name):
    """A shown, wide main window on a temp session (wide enough that the top
    bar's overflow collapse never hides a pill)."""
    from PySide6.QtWidgets import QApplication
    from main import create_main_window, setup_application
    from app.session_store import SessionStore
    app = QApplication.instance() or QApplication([])
    setup_application(app)
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-usage-"))
    win = create_main_window(SessionStore(path=tmp / name))
    win.show()
    win.resize(2400, 900)
    app.processEvents()
    return app, win, tmp


def test_plan_usage_parsing_and_format():
    """The Claude plan-usage payload parses into windows, each pill picks its
    own window and never the other's, and the badge line reads countdown
    first, then local wall-clock."""
    import time as _time
    from app import claude_usage as cu

    now = _time.time()
    limit = _claude_limit

    # --- parsing the real payload shape (captured from /api/oauth/usage) ---
    payload = {
        "five_hour": {"utilization": 21.0,
                      "resets_at": "2026-08-02T12:29:59.983234+00:00",
                      "limit_dollars": None},
        "seven_day": None,               # Pro has no weekly window
        "seven_day_opus": None,
        "extra_usage": {"is_enabled": False},
        "limits": [{"kind": "session", "percent": 21}],
    }
    lims = cu.parse_utilization(payload)
    check("plan-usage: parses five_hour utilization", len(lims) == 1
          and lims[0].key == "five_hour" and lims[0].percent == 21.0)
    check("plan-usage: resets_at parsed to epoch seconds",
          abs(lims[0].resets_at - 1785673799.983234) < 1.0)
    check("plan-usage: null windows skipped, not reported as 0%",
          all(l.key != "seven_day" for l in lims))
    check("plan-usage: garbage payload yields no limits",
          cu.parse_utilization({"five_hour": "nonsense"}) == ()
          and cu.parse_utilization({}) == ())
    check("plan-usage: epoch resets_at also accepted",
          cu.parse_utilization(
              {"five_hour": {"utilization": 5, "resets_at": 1785673799}}
          )[0].resets_at == 1785673799.0)

    # --- headline picks the most-constrained window ---
    multi = cu.Usage(limits=(limit("five_hour", 21.0), limit("seven_day", 64.0)))
    check("plan-usage: headline is the highest-utilization window",
          cu.headline(multi).key == "seven_day")
    check("plan-usage: headline of an empty reading is None",
          cu.headline(cu.Usage()) is None and cu.headline(None) is None)

    # --- five_hour/weekly: the two SEPARATE selectors the two pills use.
    # Unlike headline, neither ever falls back to the other window - that
    # would let one pill silently show the other's number.
    check("plan-usage: five_hour never falls back to the 7d window",
          cu.five_hour(multi).key == "five_hour")
    check("plan-usage: weekly never falls back to the 5h window",
          cu.weekly(multi).key == "seven_day")
    max_plan = cu.Usage(limits=(limit("five_hour", 10.0),
                                limit("seven_day_opus", 30.0),
                                limit("seven_day_sonnet", 55.0)))
    check("plan-usage: weekly picks the most-constrained 7d window on Max",
          cu.weekly(max_plan).key == "seven_day_sonnet")
    check("plan-usage: five_hour/weekly of an empty reading are None",
          cu.five_hour(cu.Usage()) is None and cu.weekly(cu.Usage()) is None
          and cu.five_hour(None) is None and cu.weekly(None) is None)
    check("plan-usage: five_hour is None when the plan has no 5h window",
          cu.five_hour(cu.Usage(limits=(limit("seven_day", 10.0),))) is None)
    check("plan-usage: weekly is None when the plan has no 7d window",
          cu.weekly(cu.Usage(limits=(limit("five_hour", 10.0),))) is None)

    # --- the badge line: countdown FIRST, then wall-clock, in local time ---
    line = cu.format_limit(limit("five_hour", 21.0, now + 4800), now=now)
    check("plan-usage: line reads 'Claude 21% used, resets in 1h20m at HH:MM'",
          line.startswith("Claude 21% used, resets in 1h20m at ")
          and len(line.split(" at ")[1]) == 5, line)
    check("plan-usage: local wall-clock, not UTC",
          line.endswith(_time.strftime("%H:%M", _time.localtime(now + 4800))))
    check("plan-usage: window named only when the plan has several",
          cu.format_limit(limit("seven_day", 64.0, now + 600), now=now,
                          with_label=True).startswith("7d Claude 64% used"))
    check("plan-usage: a spent window spells out 'limit reached'",
          cu.format_limit(limit("five_hour", 100.0, now + 600),
                          now=now).startswith("limit reached, resets in 10m"))
    check("plan-usage: no reset time degrades to the bare percent",
          cu.format_limit(limit("five_hour", 21.0)) == "Claude 21% used")
    check("plan-usage: countdown formats scale",
          (cu.format_countdown(4800), cu.format_countdown(600),
           cu.format_countdown(30)) == ("1h20m", "10m", "30s"))
    # --- format_countdown_dh: days+hours only, for the 7-day pill ---
    check("plan-usage: dh countdown drops minutes at every scale",
          (cu.format_countdown_dh(6 * 86400 + 23 * 3600 + 45 * 60),
           cu.format_countdown_dh(6 * 86400),
           cu.format_countdown_dh(13 * 3600 + 45 * 60),
           cu.format_countdown_dh(1800))
          == ("6d23h", "6d", "13h", "<1h"))
    check("plan-usage: format_limit(days_only=True) uses the dh countdown",
          cu.format_limit(limit("seven_day", 40.0, now + 6 * 86400 + 3600),
                          now=now, days_only=True).startswith(
                              "Claude 40% used, resets in 6d1h at "))
    check("plan-usage: format_limit(days_only=False) keeps minutes",
          cu.format_limit(limit("seven_day", 40.0, now + 4800), now=now,
                          days_only=False).startswith(
                              "Claude 40% used, resets in 1h20m at "))
    check("plan-usage: age formats scale",
          (cu.format_since(2), cu.format_since(42), cu.format_since(180),
           cu.format_since(7200)) == ("just now", "42s ago", "3m ago", "2h ago"))

    # --- blocked/resets_at: the hook other features build on ---
    spent = cu.Usage(limits=(limit("five_hour", 100.0, now + 900),))
    check("plan-usage: blocked reports the spent window",
          spent.blocked is not None and spent.blocked.key == "five_hour")
    check("plan-usage: blocked carries when it frees up",
          spent.resets_at == now + 900)
    check("plan-usage: headroom means not blocked",
          cu.Usage(limits=(limit("five_hour", 99.0, now),)).blocked is None)


def test_plan_usage_never_writes_credentials():
    """The Claude usage read only reads `.credentials.json`, and an expired
    or missing login sends no request."""
    import json as _json
    import time as _time
    from app import claude_usage as cu

    now = _time.time()
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-usage-"))

    # --- credentials are read-only, and a dead token never hits the wire ---
    creds = tmp / ".credentials.json"
    creds.write_text(_json.dumps({"claudeAiOauth": {
        "accessToken": "not-a-real-token", "subscriptionType": "pro",
        "expiresAt": int((now - 3600) * 1000)}}), encoding="utf-8")
    before = creds.read_bytes()
    old_env = os.environ.get("CLAUDE_CONFIG_DIR")
    os.environ["CLAUDE_CONFIG_DIR"] = str(tmp)
    try:
        expired = cu.fetch()
        check("plan-usage: expired token short-circuits (no request)",
              expired.error == "expired" and not expired.limits)
        check("plan-usage: credentials file never rewritten",
              creds.read_bytes() == before)
        creds.unlink()
        check("plan-usage: missing credentials report no-auth, never raise",
              cu.fetch().error == "no-auth")
    finally:
        if old_env is None:
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
        else:
            os.environ["CLAUDE_CONFIG_DIR"] = old_env


def test_plan_usage_pills_in_window():
    """A Claude reading fills the 5h and 7d pills, never marks the session
    dirty (it polls every minute), raises planLimitReached and
    planLimitCleared once per edge, arms a poll just after a near reset,
    speeds up only for Claude agents' work, and never brings back a closed
    pill."""
    import time as _time
    from app import claude_usage as cu

    now = _time.time()
    limit = _claude_limit
    app, win, tmp = _claude_window("session.json")

    badge = win.top_bar.usage_badge
    weekly_badge = win.top_bar.usage_weekly_badge

    claude_poll = win.usage_poller("claude")
    check("plan-usage: polling is opt-in, so the suite never fetches",
          not claude_poll.is_running() and win.plan_usage() is None)
    check("plan-usage: badge hidden until a reading arrives",
          not badge.isVisible() and not badge.has_reading())

    good = cu.Usage(limits=(limit("five_hour", 21.0, now + 4800),),
                    fetched_at=now, plan="pro")
    win._on_usage_ready(good)
    app.processEvents()
    check("plan-usage: reading shows the badge with the full line, labelled "
          "5h so it's tellable apart from the 7d pill beside it",
          badge.isVisible()
          and badge._text.startswith("5h Claude 21% used, resets in"))
    check("plan-usage: tooltip carries plan, every window, and the age",
          "Pro plan" in badge.toolTip() and "Current session" in badge.toolTip()
          and "Updated" in badge.toolTip())
    check("plan-usage: plan_usage() exposes the reading",
          win.plan_usage() is good)
    check("plan-usage: the 5h reading has no 7d window, so the weekly pill "
          "stays empty",
          not weekly_badge.has_reading())

    # --- the separate 7d pill: its own window, its own days+hours format ---
    weekly_reading = cu.Usage(
        limits=(limit("five_hour", 21.0, now + 4800),
               limit("seven_day", 40.0, now + 6 * 86400 + 3600)),
        fetched_at=now, plan="max")
    win._on_usage_ready(weekly_reading)
    app.processEvents()

    # Not an exact-string match: the widget formats against the REAL clock
    # (unlike the pure format_limit() checks above, which pin `now`), and
    # this whole test function runs long enough that a minute can genuinely
    # tick over between the reading landing and the assertion running. So
    # this checks the SHAPE (5h keeps minutes, 7d drops them), which is the
    # thing days_only actually controls, rather than the exact digits.
    def _countdown(text):
        return text.split("resets in ")[1].split(" at ")[0]

    five_cd = _countdown(badge._text)
    weekly_cd = _countdown(weekly_badge._text)
    check("plan-usage: the 5h pill still shows the 5h window, to the minute",
          badge._text.startswith("5h Claude 21% used, resets in")
          and five_cd.endswith("m"))
    check("plan-usage: the 7d pill shows the 7d window, days+hours only "
          "(no minutes)",
          weekly_badge._text.startswith("7d Claude 40% used, resets in")
          and "m" not in weekly_cd
          and ("d" in weekly_cd or weekly_cd.endswith("h")
               or weekly_cd == "<1h"))
    check("plan-usage: the two pills never share a window",
          badge.window == "five_hour" and weekly_badge.window == "weekly")
    win._on_usage_ready(good)
    app.processEvents()

    # a reading is TRANSIENT: it must never schedule a save (this polls every
    # minute forever; wiring it to dirty would thrash session.json)
    win._save_timer.stop()
    win._on_usage_ready(cu.Usage(limits=(limit("five_hour", 22.0, now + 4700),),
                                 fetched_at=now, plan="pro"))
    check("plan-usage: a reading never marks the session dirty",
          not win._save_timer.isActive())

    # edges: rising once, level-stable, falling once
    seen = {"hit": 0, "clear": 0, "limit": None}
    win.planLimitReached.connect(
        lambda l: seen.update(hit=seen["hit"] + 1, limit=l))
    win.planLimitCleared.connect(lambda: seen.update(clear=seen["clear"] + 1))
    blocked = cu.Usage(limits=(limit("five_hour", 100.0, now + 120),),
                       fetched_at=now, plan="pro")
    win._on_usage_ready(blocked)
    win._on_usage_ready(blocked)          # level, not a new edge
    check("plan-usage: planLimitReached fires once on the rising edge",
          seen["hit"] == 1 and seen["clear"] == 0)
    check("plan-usage: the edge carries the reset time",
          seen["limit"] is not None and seen["limit"].resets_at == now + 120)
    check("plan-usage: blocked badge reads 'limit reached'",
          badge._text.startswith("5h limit reached, resets in"))
    check("plan-usage: an extra poll is armed for just after the reset",
          claude_poll.reset_poll_armed()
          and claude_poll.reset_poll_remaining_ms() > 120000)
    win._on_usage_ready(good)
    check("plan-usage: planLimitCleared fires once on the falling edge",
          seen["clear"] == 1 and seen["hit"] == 1)
    check("plan-usage: a reset beyond the next poll arms nothing extra",
          not claude_poll.reset_poll_armed())
    # a weekly window can reset days out; that is the minute poll's job, not a
    # multi-day QTimer (whose interval is 32-bit anyway)
    win._on_usage_ready(cu.Usage(limits=(limit("seven_day", 100.0,
                                               now + 3 * 86400),),
                                 fetched_at=now, plan="max"))
    check("plan-usage: a far-off reset is left to the ordinary poll",
          not claude_poll.reset_poll_armed())
    win._on_usage_ready(good)

    # --- the window feeds the shared cadence (app.usage_poll) the right
    # agents: only a CLAUDE agent's work speeds Claude's poll. The cadence
    # rules themselves (thresholds, grace, backoff) are test_usage_poll_policy.
    from app import usage_poll as up
    from app.process_worker import AgentKind, build_spec
    hot = cu.Usage(limits=(limit("five_hour", 95.0, now + 600),),
                   fetched_at=now, plan="pro")
    win._on_usage_ready(hot)
    check("plan-usage: nearly spent but no Claude agent anywhere polls at "
          "the unused rate",
          claude_poll.interval_ms() == up.UNUSED_POLL_MS,
          claude_poll.interval_ms())

    ws_hot = win.manager.create_workspace("usage-hot", str(tmp))
    agent_hot = win.manager.add_terminal(
        ws_hot.id, build_spec(AgentKind.CMD, "Hot", cwd=str(tmp)),
        autostart=False)
    agent_hot.spec.provider = "gemini"
    agent_hot._busy = True            # what _mark_busy sets on an output burst
    check("plan-usage: a Gemini agent working does not speed Claude's poll up",
          claude_poll.interval_ms() == up.UNUSED_POLL_MS)
    agent_hot.spec.provider = "claude"
    agent_hot._busy = False
    check("plan-usage: an idle Claude agent in a workspace means the idle rate",
          claude_poll.interval_ms() == up.IDLE_POLL_MS,
          claude_poll.interval_ms())
    agent_hot._busy = True
    check("plan-usage: nearly spent + a Claude agent working polls at 30 s",
          claude_poll.interval_ms() == up.URGENT_POLL_MS,
          claude_poll.interval_ms())
    agent_hot._busy = False
    win.manager.remove_workspace(ws_hot.id)
    win._on_usage_ready(good)
    win._save_timer.stop()

    # (failure greying rules: test_usage_poll_policy)
    over = cu.Usage(limits=(limit("five_hour", 21.0, time.time() - 5),),
                    fetched_at=time.time() - 60, plan="pro")
    win._on_usage_ready(over)
    check("plan-usage: a window whose reset passed after the reading greys",
          badge.is_stale())
    win._on_usage_ready(good)
    win._save_timer.stop()

    # closing is a UI preference; a reading never brings the pill back
    win._on_usage_tracker_toggled("claude_five_hour", False)
    app.processEvents()
    check("plan-usage: closing the pill removes it from the bar",
          not badge.isVisible())
    check("plan-usage: a later reading cannot resurrect a closed pill",
          (win._on_usage_ready(good), app.processEvents(),
           not badge.isVisible())[-1])
    win.close()


def test_plan_usage_failure_pills():
    """No Claude login hides both pills and stops polling. An expired login
    at launch keeps the pill checking (an agent renews it within seconds),
    and only a failure that lasts shows the can't-read pill, which a reading
    replaces and which never reopens a closed pill."""
    import time as _time
    from PySide6.QtWidgets import QApplication
    from app import claude_usage as cu
    from app import usage_poll as up
    from app.session_store import SessionStore
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    now = _time.time()
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-usage-"))
    good = cu.Usage(limits=(_claude_limit("five_hour", 21.0, now + 4800),),
                    fetched_at=now, plan="pro")

    # no Claude login at all: hide for good rather than show an empty pill
    win3 = create_main_window(SessionStore(path=tmp / "noauth.json"))
    win3.show()
    win3.usage_poller("claude")._running = True   # as start() leaves it
    win3._on_usage_ready(cu.Usage(error="no-auth"))
    app.processEvents()
    check("plan-usage: no-auth hides both Claude pills and stops polling",
          not win3.top_bar.usage_badge.isVisible()
          and not win3.top_bar.usage_weekly_badge.isVisible()
          and not win3.usage_poller("claude").is_running())
    win3.close()

    # A poll that fails with NO earlier reading used to leave a hole in the bar
    # — reported live as "did you delete the usage readout?" after a restart hit
    # an http 429 (and CLI 2.1.220 no longer writes the cachedUsageUtilization
    # seed that used to paint a number instantly). It must say so instead.
    win4 = create_main_window(SessionStore(path=tmp / "unreadable.json"))
    win4.show()
    p4 = win4.usage_poller("claude")
    p4._running = True                  # as start() leaves it, minus the fetch
    b4 = win4.top_bar.usage_badge
    b4.mark_loading()                   # as start_usage_polling leaves it
    win4._on_usage_ready(cu.Usage(error="expired"))
    app.processEvents()
    # the usual launch after a long break: the token ran out and the first
    # Claude agent renews it seconds later. Reported live as an error pill
    # at startup that then sat there for minutes.
    check("plan-usage: an expired login at launch keeps the pill checking",
          b4.isVisible() and b4._loading and "unreadable" not in b4._text
          and b4._text == "Claude 5h usage, checking...", b4._text)
    check("plan-usage: ...and its tooltip says an agent renews the login",
          "expired" in b4.toolTip() and "renews" in b4.toolTip(), b4.toolTip())
    check("plan-usage: an expired login is re-read in 2 s, not a cadence",
          p4.is_running() and 0 < p4.next_poll_at() - time.time()
          <= up.LOCAL_RECHECK_MS / 1000 + 1)
    p4._fail.at -= up.STARTUP_PATIENCE_S    # no agent renewed it for 3 minutes
    win4._on_usage_ready(cu.Usage(error="expired"))
    app.processEvents()
    check("plan-usage: a failure with no reading shows the can't-read pill",
          b4.isVisible() and "unreadable" in b4._text
          and "click to refresh" in b4._text)
    check("plan-usage: the can't-read pill is not mistaken for a reading",
          not b4.has_reading() and b4.has_content()
          and win4.plan_usage() is None)
    check("plan-usage: its tooltip names the failure and the way out",
          "expired" in b4.toolTip() and "Click to try again" in b4.toolTip())
    check("plan-usage: polling continues (only no-auth is terminal)",
          p4.is_running() and p4.next_poll_at() > 0)
    # and a real number supersedes the error pill entirely
    win4._on_usage_ready(good)
    app.processEvents()
    check("plan-usage: a later reading replaces the can't-read pill",
          b4.isVisible() and b4.has_reading()
          and b4._text.startswith("5h Claude 21% used") and not b4._unreadable)
    # an error is not a reason to force the readout back onto a bar the user
    # deliberately cleared
    win4._on_usage_tracker_toggled("claude_five_hour", False)
    win4._on_usage_ready(cu.Usage(error="expired"))
    app.processEvents()
    check("plan-usage: a closed readout stays closed when a poll fails",
          not b4.isVisible())
    win4.close()


def test_usage_trackers_preference():
    """The per-pill usage picker: the X that closes one readout, the + that
    brings it back, and the preference that remembers.

    The preference is per pill, one entry per window, and the + is its only
    control. It replaced one boolean for every readout, which made a
    Claude-only user keep Gemini pills (and their ~3 s subprocess) or lose
    all of them. An older session's boolean migrates.
    """
    import json as _json
    import pathlib
    import tempfile
    import time as _time
    from PySide6.QtWidgets import QApplication
    from app import claude_usage as cu
    from app.session_store import SessionStore
    from app.widgets.main_window import (USAGE_TRACKER_KEYS,
                                         USAGE_TRACKER_LABELS)
    from main import create_main_window

    QApplication.instance() or QApplication([])
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="ai-hive-trackers-"))
    now = _time.time()
    good = cu.Usage(limits=(cu.Limit(key="five_hour",
                                     label=cu._LABELS["five_hour"],
                                     short=cu._SHORT["five_hour"],
                                     percent=21.0, resets_at=now + 4800),),
                    fetched_at=now, plan="pro")

    store = SessionStore(path=tmp / "s.json")
    win = create_main_window(store)
    win.show()
    # wide enough that the top bar's overflow collapse never kicks in - this
    # test is about the pill picker's content/visibility logic, not layout
    win.resize(2400, 900)
    app = QApplication.instance()
    app.processEvents()
    bar = win.top_bar

    check("usage-trackers: every readout is on by default",
          all(bar.usage_trackers()[k] for k in USAGE_TRACKER_KEYS))
    check("usage-trackers: ...but no pill is on the bar without content",
          not bar.usage_badge.isVisible()
          and not bar.usage_weekly_badge.isVisible()
          and not bar.gemini_badge.isVisible()
          and not bar.gemini_weekly_badge.isVisible())
    check("usage-trackers: the + picker is on the bar",
          bar.usage_add_btn.isVisible())
    # it once took text padding and drew a 37x26 pill, unlike the other +
    # buttons (the glyph size is test_usage_add_glyph_matches_sidebar)
    add = bar.usage_add_btn
    check("usage-trackers: the + picker is square",
          add.width() == add.height() == bar.USAGE_ADD_BTN_SIDE,
          (add.width(), add.height()))

    # the menu mirrors the preference and is rebuilt per click, so it can never
    # show a stale checkmark
    menu = bar.build_tracker_menu()
    acts = menu.actions()
    check("usage-trackers: one checkable entry per known readout",
          all(a.isCheckable() for a in acts)
          and [a.text() for a in acts]
          == [*USAGE_TRACKER_LABELS.values(), "Codex usage", "Grok usage",
              "Muse usage"])
    check("usage-trackers: the entries start checked",
          all(a.isChecked() for a in acts))

    # put content in all five so visibility is decided by the preference alone
    win._on_usage_ready(good)
    bar.mark_usage_loading()
    app.processEvents()
    check("usage-trackers: loading counts as content, so the bar fills at once",
          bar.gemini_badge.isVisible() and bar.gemini_weekly_badge.isVisible()
          and bar.codex_badge.isVisible() and bar.grok_badge.isVisible()
          and not bar.grok_secondary_badge.isVisible()
          and bar.usage_badge.isVisible() and bar.usage_weekly_badge.isVisible())

    # the X closes exactly one pill
    seen = []
    bar.usageTrackerToggled.connect(lambda k, on: seen.append((k, on)))
    bar.gemini_weekly_badge.close_btn.click()
    app.processEvents()
    check("usage-trackers: the X emits (its own key, False)",
          seen == [("gemini_weekly", False)], seen)
    check("usage-trackers: it closes that pill and no other",
          not bar.gemini_weekly_badge.isVisible()
          and bar.gemini_badge.isVisible() and bar.usage_badge.isVisible())
    check("usage-trackers: a later reading cannot resurrect a closed pill",
          (bar.mark_usage_loading(), app.processEvents(),
           not bar.gemini_weekly_badge.isVisible())[-1])

    # ...and closing IS a save, while a reading still is NOT
    win._save_timer.stop()
    win._on_usage_tracker_toggled("gemini_five_hour", False)
    check("usage-trackers: closing a pill schedules a save (a UI preference)",
          win._save_timer.isActive())
    win._save_timer.stop()
    win._on_usage_ready(good)
    check("usage-trackers: a reading still never marks the session dirty",
          not win._save_timer.isActive())

    win._on_usage_tracker_toggled("claude_weekly", False)
    check("usage-trackers: the + survives every pill being closed",
          (win._on_usage_tracker_toggled("claude_five_hour", False),
           app.processEvents(),
           bar.usage_add_btn.isVisible()
           and not bar.usage_badge.isVisible()
           and not bar.usage_weekly_badge.isVisible())[-1])
    win._on_usage_tracker_toggled("codex_five_hour", False)
    win._on_usage_tracker_toggled("grok_primary", False)
    win._on_usage_tracker_toggled("muse_primary", False)
    check("usage-trackers: the menu now shows every readout unchecked",
          not any(a.isChecked() for a in bar.build_tracker_menu().actions()))
    check("usage-trackers: the legacy usage_visible mirror follows: off",
          win._session_payload()["ui"]["usage_visible"] is False)
    # any readout counts, not only Claude's: a Gemini-only user reopening
    # in an older AI Hive must still see usage as on
    win._on_usage_tracker_toggled("gemini_weekly", True)
    check("usage-trackers: the mirror is on with only a non-Claude pill on",
          win._session_payload()["ui"]["usage_visible"] is True)
    win._on_usage_tracker_toggled("gemini_weekly", False)
    app.processEvents()

    # no Claude login hides the recovery switches, but NEVER the picker: a
    # Gemini-only user would otherwise have no control at all
    bar.set_recovery_available(False)
    # isVisibleTo(options_panel), NOT isVisible(): the two switches live in
    # the Options popup, which is closed here, so isVisible() is False for
    # every one of them and the assertion would pass while testing nothing.
    check("usage-trackers: no-Claude hides the recovery rows, not the picker",
          not bar.recover_btn.isVisibleTo(bar.options_panel)
          and not bar.resume_btn.isVisibleTo(bar.options_panel)
          and bar.usage_add_btn.isVisible())
    bar.set_recovery_available(True)

    # re-checking brings it back, in its loading state rather than as a gap
    win._on_usage_tracker_toggled("claude_five_hour", True)
    app.processEvents()
    check("usage-trackers: re-checking restores the pill, showing loading",
          bar.usage_badge.isVisible() and bar.usage_badge.has_content()
          and "checking" in bar.usage_badge._text)
    check("usage-trackers: its sibling stays closed, closing one leaves the "
          "other alone",
          not bar.usage_weekly_badge.isVisible())

    win._save_session()
    win.close()

    saved = _json.loads((tmp / "s.json").read_text(encoding="utf-8-sig"))
    check("usage-trackers: persisted per key under ui.usage_trackers",
          saved["ui"]["usage_trackers"]["gemini_weekly"] is False
          and saved["ui"]["usage_trackers"]["claude_five_hour"] is True
          and saved["ui"]["usage_trackers"]["claude_weekly"] is False)
    check("usage-trackers: the legacy usage_visible mirror follows: on",
          saved["ui"]["usage_visible"] is True)

    win2 = create_main_window(SessionStore(path=tmp / "s.json"))
    check("usage-trackers: restored per key on reopen",
          win2.top_bar.usage_trackers() == saved["ui"]["usage_trackers"])
    win2.close()

    # MIGRATION off the older single boolean. A user who hid the whole readout
    # must not have it put back; and the newer key wins when both are present.
    saved["ui"].pop("usage_trackers")
    saved["ui"]["usage_visible"] = False
    (tmp / "legacy.json").write_text(_json.dumps(saved), encoding="utf-8")
    win3 = create_main_window(SessionStore(path=tmp / "legacy.json"))
    check("usage-trackers: legacy usage_visible=False closes every pill",
          not any(win3.top_bar.usage_trackers().values()))
    win3.close()

    saved["ui"]["usage_visible"] = True
    (tmp / "legacy_on.json").write_text(_json.dumps(saved), encoding="utf-8")
    win4 = create_main_window(SessionStore(path=tmp / "legacy_on.json"))
    check("usage-trackers: legacy usage_visible=True opens every pill",
          all(win4.top_bar.usage_trackers().values()))
    win4.close()

    saved["ui"]["usage_trackers"] = {"claude_five_hour": False,
                                     "claude_weekly": False,
                                     "gemini_five_hour": True,
                                     "gemini_weekly": True}
    saved["ui"]["usage_visible"] = True          # deliberately contradictory
    (tmp / "both.json").write_text(_json.dumps(saved), encoding="utf-8")
    win5 = create_main_window(SessionStore(path=tmp / "both.json"))
    check("usage-trackers: the per-key preference wins over the legacy mirror",
          win5.top_bar.usage_trackers()["claude_five_hour"] is False)
    win5.close()


def test_usage_add_plus_is_centred():
    """The picker's + drew as the font glyph, which sat right of and below
    the middle of its square. PlusButton paints the cross itself; the ink
    must have the same margin on all four sides."""
    from PySide6.QtGui import QColor
    from PySide6.QtWidgets import QApplication, QWidget
    from app import ui_theme
    from app.ui_theme import Palette
    from app.widgets.header_icons import PlusButton
    from app.widgets.main_window import TopBar

    QApplication.instance() or QApplication([])
    host = QWidget()
    host.setStyleSheet(ui_theme.build_qss())
    btn = PlusButton(host)
    btn.setObjectName("UsageTrackerAdd")
    side = TopBar.USAGE_ADD_BTN_SIDE
    btn.setFixedSize(side, side)
    img = btn.grab().toImage()
    ink = QColor(Palette.TEXT_DIM).rgb()
    xs, ys = [], []
    # skip the 1px border, which may share the ink's colour in some themes
    for y in range(2, side - 2):
        for x in range(2, side - 2):
            if img.pixel(x, y) == ink:
                xs.append(x)
                ys.append(y)
    check("usage-add: the + is painted", bool(xs))
    if xs:
        left, right = min(xs), side - 1 - max(xs)
        top, bottom = min(ys), side - 1 - max(ys)
        check("usage-add: the + is centred both ways",
              left == right and top == bottom,
              (left, right, top, bottom))
    host.deleteLater()


def test_gemini_usage_read_disables_agy_auto_update():
    """The terminal window that flashed over the desktop during a Gemini poll
    was agy's OWN auto-updater, not any console AI Hive creates.

    `agy --print /usage` spawns its updater, whose grandchild gets a console
    Windows 11 shows for ~280ms. Creation flags never reach a grandchild, so
    the read asks agy not to update. agy compares the value as a string: "1"
    and "TRUE" both still flashed.
    """
    import os
    from app import gemini_usage

    check("gemini env: the exact lowercase literal agy compares against",
          gemini_usage.AUTO_UPDATE_OFF ==
          {"AGY_CLI_DISABLE_AUTO_UPDATE": "true"},
          gemini_usage.AUTO_UPDATE_OFF)

    seen = {}

    class _Res:
        returncode = 0
        stdout = ""

    import subprocess
    real = subprocess.run

    def fake_run(argv, **kw):
        seen["argv"] = argv
        seen["kw"] = kw
        return _Res()

    subprocess.run = fake_run
    try:
        gemini_usage._read_usage("agy.exe", 8.0)
    finally:
        subprocess.run = real

    env = seen["kw"].get("env") or {}
    check("gemini env: the usage read passes the disable flag to the child",
          env.get("AGY_CLI_DISABLE_AUTO_UPDATE") == "true", env.get(
              "AGY_CLI_DISABLE_AUTO_UPDATE"))
    check("gemini env: it INHERITS the rest of the environment rather than "
          "replacing it (agy needs PATH/APPDATA to find its own state)",
          all(env.get(k) == v for k, v in os.environ.items()), len(env))
    check("gemini env: os.environ itself is never mutated, so the user's own "
          "agy sessions keep auto-updating",
          "AGY_CLI_DISABLE_AUTO_UPDATE" not in os.environ)
    if os.name == "nt":
        check("gemini env: CREATE_NO_WINDOW stays for the child we DO control",
              seen["kw"].get("creationflags", 0) & 0x08000000)


def test_gemini_usage_polling_is_offthread_and_optin():
    """The Gemini readout must never block the GUI thread, and must never poll
    unless main.py asks for it.

    `gemini_usage.fetch()` shells out to `agy --print /usage` for about 3 s.
    Called inline on every tick, it froze the app for ~6 s a minute and made
    this suite run the user's real CLI. Same rule as the Claude readout:
    off-thread, and opt-in via start_usage_polling."""
    import pathlib
    import tempfile

    from PySide6.QtWidgets import QApplication

    from app import gemini_usage
    from app.session_store import SessionStore
    from main import create_main_window

    QApplication.instance() or QApplication([])
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="ai-hive-gemusage-"))

    calls = []
    real = gemini_usage.fetch
    gemini_usage.fetch = lambda *a, **k: (calls.append(1), None)[1]
    try:
        win = create_main_window(SessionStore(path=tmp / "s.json"))
        check("gemini-usage: building a window does NOT shell out to the CLI",
              calls == [], len(calls))
        gpoll = win.usage_poller("gemini")
        check("gemini-usage: ...and does not start the poller either",
              not gpoll.is_running())

        # the countdown tick retunes from the reading it has, never a fetch
        win._tick_usage()
        check("gemini-usage: the tick never fetches", calls == [], len(calls))

        # in-flight guard: an 8s CLI timeout is longer than the urgent
        # interval, so a timer must not launch a thread per tick
        gpoll._inflight = True
        gpoll.poll()
        check("gemini-usage: a poll already in flight is not stacked",
              calls == [], len(calls))

        win._on_gemini_usage_ready(None)
        check("gemini-usage: a finished poll clears the in-flight guard",
              not gpoll._inflight)
        check("gemini-usage: building a window puts no pill on the bar",
              not win.top_bar.gemini_badge.isVisible()
              and not win.top_bar.usage_badge.isVisible())
        # a failed read must SAY so rather than vanish: the badge used to hide
        # itself, and a blanket try/except hid that it had, so with agy absent
        # the readout simply ceased to exist with no way to ask it to retry
        check("gemini-usage: a failed read shows the can't-read pill",
              (win._on_gemini_usage_ready(
                  gemini_usage.GeminiUsage(error="no-data")),
               win.top_bar.gemini_badge.has_content()
               and not win.top_bar.gemini_badge.has_reading())[-1])
        win.close()

        # With both Gemini pills closed nothing consumes the reading, so the
        # ~3s subprocess is skipped entirely - that is the point of letting a
        # Claude-only user close them. The CLAUDE poll is NOT gated this way:
        # planLimitReached/planLimitCleared/plan_usage() hang off it.
        import app.claude_usage as _cu
        real_claude = _cu.fetch
        _cu.fetch = lambda *a, **k: _cu.Usage(error="no-data")
        try:
            win2 = create_main_window(SessionStore(path=tmp / "off.json"))
            win2._on_usage_tracker_toggled("gemini_five_hour", False)
            win2._on_usage_tracker_toggled("gemini_weekly", False)
            calls.clear()
            win2.start_usage_polling()
            check("gemini-usage: both trackers off means the poll never arms",
                  not win2.usage_poller("gemini").is_running() and calls == [],
                  len(calls))
            check("gemini-usage: ...but the Claude poll keeps running",
                  win2.usage_poller("claude").is_running())
            win2._on_usage_tracker_toggled("gemini_weekly", True)
            deadline = time.time() + 5
            while not calls and time.time() < deadline:
                time.sleep(0.01)          # the fetch runs on its own thread
            check("gemini-usage: re-enabling arms the timer and fetches at once",
                  win2.usage_poller("gemini").is_running() and len(calls) == 1,
                  len(calls))
            check("gemini-usage: a re-enabled pill shows loading, not a gap",
                  win2.top_bar.gemini_weekly_badge.has_content())
            win2.close()

            # ...and a window that never opted in must not shell out even when
            # a tracker is switched on at runtime
            win3 = create_main_window(SessionStore(path=tmp / "noopt.json"))
            win3._on_usage_tracker_toggled("gemini_five_hour", False)
            calls.clear()
            win3._on_usage_tracker_toggled("gemini_five_hour", True)
            check("gemini-usage: a window that never opted in never fetches",
                  calls == [] and not win3.usage_poller("gemini").is_running(),
                  len(calls))
            win3.close()
        finally:
            _cu.fetch = real_claude
    finally:
        gemini_usage.fetch = real


class _FakeClockPoller:
    """A GPT usage poller and pill on a fake clock, driven without threads or
    network. `make()` builds another poller on the same clock."""

    def __init__(self):
        from PySide6.QtWidgets import QApplication
        QApplication.instance() or QApplication([])
        self.clock = [time.time()]
        self.active = [False]
        self.poller, self.pill = self.make()

    def make(self, used=None):
        from app import usage_poll as up
        from app.widgets.codex_usage_badge import CodexUsageBadge
        pill = CodexUsageBadge()
        src = up.UsageSource(name="t", fetch=lambda: None,
                             agent_providers=("openai",),
                             tracker_keys=("codex_five_hour",))
        extra = {} if used is None else {"used": used}
        poller = up.UsagePoller(src, pills=lambda: [pill],
                                active=lambda: self.active[0],
                                wanted=lambda: True,
                                clock=lambda: self.clock[0], **extra)
        poller._running = True          # as start() leaves it, minus the fetch
        return poller, pill

    def good(self, pct=40.0, age=0.0, resets_in=4 * 3600):
        from app import codex_usage as xu
        return xu.CodexUsage(limit=xu.CodexLimit(pct, self.clock[0] + resets_in),
                             fetched_at=self.clock[0] - age)

    def gap(self, poller=None):
        return round((poller or self.poller).next_poll_at() - self.clock[0])


def test_usage_poll_cadence_rules():
    """Every usage pill polls on one policy (app.usage_poll), set by the
    user: 90 s while that provider's agents work, 30 s from 90% used, 6
    minutes while none do, 30 minutes when no agent or reviewer uses the
    provider. A pill greys only after two cadences (never under 3 minutes)."""
    from app import usage_poll as up

    class L:
        def __init__(self, pct, resets_at=None):
            self.percent, self.resets_at = pct, resets_at

    check("usage-poll: the user's cadence, in ms",
          (up.POLL_MS, up.URGENT_POLL_MS, up.IDLE_POLL_MS, up.URGENT_PCT)
          == (90_000, 30_000, 360_000, 90.0))
    check("usage-poll: no agent working means the idle rate, whatever the %",
          up.cadence_ms([L(99)], active=False) == up.IDLE_POLL_MS)
    check("usage-poll: no agent of the provider in any workspace polls "
          "every 30 min",
          up.UNUSED_POLL_MS == 30 * 60_000
          and up.cadence_ms([L(99)], active=False, used=False)
          == up.UNUSED_POLL_MS
          and up.cadence_ms([L(50)], active=True, used=False) == up.POLL_MS)
    check("usage-poll: working below 90% polls every 90 s",
          up.cadence_ms([L(50)], active=True) == up.POLL_MS)
    check("usage-poll: working at 90% or more polls every 30 s",
          up.cadence_ms([L(90)], active=True) == up.URGENT_POLL_MS
          and up.cadence_ms([L(50), L(95)], active=True) == up.URGENT_POLL_MS)
    check("usage-poll: a spent window is the reset poll's job, not 30 s",
          up.cadence_ms([L(100)], active=True) == up.POLL_MS)
    check("usage-poll: stale_after is two cadences, never under 3 minutes",
          up.stale_after_s(up.IDLE_POLL_MS) == 720
          and up.stale_after_s(up.POLL_MS) == 180
          and up.stale_after_s(up.URGENT_POLL_MS) == 180)

    # --- provider_active: only this provider's agents, with a grace ---
    class A:
        def __init__(self, provider, busy=False, worked_ago=None):
            self.spec = type("S", (), {"provider": provider})()
            self._busy = busy
            self._at = 0.0 if worked_ago is None else time.time() - worked_ago

        def is_busy(self):
            return self._busy

        def last_work_at(self):
            return self._at

    check("usage-poll: a busy agent of the provider is activity",
          up.provider_active([A("claude", busy=True)], ("claude",)))
    check("usage-poll: another provider's busy agent is not",
          not up.provider_active([A("gemini", busy=True)], ("claude",)))
    check("usage-poll: work inside the grace still counts",
          up.provider_active([A("openai", worked_ago=60)], ("openai",)))
    check("usage-poll: work older than the grace does not",
          not up.provider_active(
              [A("openai", worked_ago=up.ACTIVE_GRACE_S + 5)], ("openai",)))

    check("usage-poll: any agent of the provider, idle or stopped, is use",
          up.provider_used([A("grok")], ("grok",))
          and not up.provider_used([A("claude"), A("muse")], ("grok",))
          and not up.provider_used([], ("grok",)))
    check("usage-poll: a provider some lane's reviewers run on is use too",
          up.provider_used([A("claude")], ("openai",), {"openai"})
          and not up.provider_used([A("claude")], ("openai",), {"claude"}))


def test_usage_poller_retry_backoff_and_stale():
    """A failed poll retries in 10 s and leaves the pill in colour; a 429
    backs off to a 16 minute cap that a click clears; the pill greys only
    when polls fail on a reading past stale_after (one failure once greyed a
    still-right number); work starting polls an overdue reading at once."""
    from app import codex_usage as xu
    from app import usage_poll as up

    f = _FakeClockPoller()
    clock, active, good, gap = f.clock, f.active, f.good, f.gap
    poller, pill = f.poller, f.pill
    poller.deliver(good())
    check("usage-poll: a reading schedules the next poll one cadence out",
          gap() == up.IDLE_POLL_MS // 1000, gap())
    check("usage-poll: the pill learns the idle stale_after",
          pill._stale_after == up.stale_after_s(up.IDLE_POLL_MS))

    poller.deliver(xu.CodexUsage(error="urlerror"))
    check("usage-poll: a transient failure retries in 10 s, not 6 minutes",
          gap() == up.RETRY_MS // 1000, gap())
    check("usage-poll: one failure leaves the pill in colour",
          pill.has_reading() and not pill.is_stale())
    check("usage-poll: the tooltip says what failed and when it retries",
          "urlerror" in pill.toolTip() and "Next try in" in pill.toolTip(),
          pill.toolTip())
    poller.deliver(xu.CodexUsage(error="urlerror"))
    check("usage-poll: the retry failing too falls back to the cadence",
          gap() == up.IDLE_POLL_MS // 1000, gap())

    poller.deliver(good())
    poller.deliver(xu.CodexUsage(error="http 429"))
    check("usage-poll: a 429 never quick-retries; it backs off",
          poller.backoff() == 1 and gap() == 2 * up.IDLE_POLL_MS // 1000, gap())
    for _ in range(4):
        poller.deliver(xu.CodexUsage(error="http 429"))
    check("usage-poll: the backoff is capped at 16 minutes",
          poller.interval_ms() == up.BACKOFF_CAP_MS, poller.interval_ms())
    poller._inflight = True             # keep refresh() from spawning a fetch
    poller.refresh()
    poller._inflight = False
    check("usage-poll: a click on the pill clears the backoff",
          poller.backoff() == 0 and gap() == up.IDLE_POLL_MS // 1000, gap())

    # stale by age, not by one failure
    poller.deliver(good(age=up.stale_after_s(up.IDLE_POLL_MS) + 60))
    check("usage-poll: an old reading with healthy polls is not stale",
          not pill.is_stale())
    poller.deliver(xu.CodexUsage(error="timeouterror"))
    check("usage-poll: failing polls on a reading past stale_after grey it",
          pill.is_stale())
    poller.deliver(good())
    check("usage-poll: a good reading clears the failure and the grey",
          not pill.is_stale() and "timeouterror" not in pill.toolTip())

    # work starting after an idle stretch polls at once when overdue
    poller.tick()
    clock[0] += 60
    poller.tick()
    check("usage-poll: idle and a minute old, nothing is due yet",
          gap() == up.IDLE_POLL_MS // 1000 - 60, gap())
    active[0] = True
    clock[0] += 40
    poller.tick()
    check("usage-poll: work starting makes a 100 s old reading due now",
          gap() <= 0, gap())
    poller.deliver(good())
    check("usage-poll: working, the cadence is 90 s",
          gap() == up.POLL_MS // 1000, gap())
    check("usage-poll: ...and the pill's stale_after follows it",
          pill._stale_after == up.stale_after_s(up.POLL_MS))


def test_usage_poller_unused_wake_and_reset():
    """A provider no agent uses polls every 30 minutes until one is added; a
    wall-clock jump (sleep) polls 5 s later; a reset before the next poll
    arms a poll just after it."""
    from app import usage_poll as up

    f = _FakeClockPoller()
    clock, good, gap = f.clock, f.good, f.gap
    poller = f.poller
    poller.deliver(good())

    # no agent of the provider anywhere: 30 min, until one is added
    used = [False]
    lone, lone_pill = f.make(used=lambda: used[0])

    def lgap():
        return round(lone.next_poll_at() - clock[0])
    check("usage-poll: with nothing read yet, an unused provider still "
          "retries at the idle rate",
          lone.cadence_ms() == up.IDLE_POLL_MS, lone.cadence_ms())
    lone.deliver(good())
    check("usage-poll: a provider no workspace uses polls every 30 min",
          lgap() == up.UNUSED_POLL_MS // 1000
          and lone_pill._stale_after == up.stale_after_s(up.UNUSED_POLL_MS),
          lgap())
    lone.tick()
    for _ in range(7):              # ticks 20 s apart in life; under the
        clock[0] += 60              # wake gap here, so no sleep is seen
        lone.tick()
    used[0] = True
    lone.tick()
    check("usage-poll: adding an agent makes a 420 s old reading due now",
          lgap() <= 0, lgap())
    lone.stop()

    # waking from sleep
    poller.tick()
    clock[0] += 2 * 3600
    poller.tick()
    check("usage-poll: a wall-clock jump (sleep) polls 5 s later",
          gap() == up.WAKE_DELAY_MS // 1000, gap())
    poller.tick()                       # the next tick must not undo that
    check("usage-poll: the retune leaves the wake poll alone",
          gap() == up.WAKE_DELAY_MS // 1000, gap())

    # a poll just after the reset when it lands before the next poll
    poller.deliver(good(resets_in=60))
    check("usage-poll: a reset inside the cadence arms a poll just after it",
          poller.reset_poll_armed()
          and 60_000 < poller.reset_poll_remaining_ms() <= 60_000 + up.RESET_GRACE_MS)
    poller.deliver(good(resets_in=3 * 3600))
    check("usage-poll: a reset beyond the next poll arms nothing extra",
          not poller.reset_poll_armed())
    poller.deliver(good(pct=100.0, resets_in=3 * 3600))
    check("usage-poll: a spent window arms its reset poll hours out",
          poller.reset_poll_armed())
    poller.stop()


def test_usage_poller_startup_and_expired():
    """No login and nothing read clears the pill and stops polling. An
    expired login is re-read every 2 s (no request) and shows the can't-read
    pill only after the startup patience; a first network failure keeps the
    pill checking with retries that lengthen to 30 s, and a 429 waits up to 4
    minutes."""
    from app import codex_usage as xu
    from app import usage_poll as up

    f = _FakeClockPoller()
    clock, make, good = f.clock, f.make, f.good

    # no login and nothing ever read: the readout goes away and polling stops
    fresh, fresh_pill = make()
    gone = []
    fresh.absent.connect(lambda: gone.append(1))
    fresh.deliver(xu.CodexUsage(error="no-auth"))
    check("usage-poll: no-auth with no reading clears the pill and stops",
          not fresh.is_running() and not fresh_pill.has_content() and gone == [1])
    other, other_pill = make()
    other_pill.mark_loading()
    other.deliver(xu.CodexUsage(error="expired"))
    ogap = lambda: round(other.next_poll_at() - clock[0])
    check("usage-poll: an expired login at startup keeps the pill checking",
          other_pill._loading and "unreadable" not in other_pill._text
          and other.is_running(), other_pill._text)
    check("usage-poll: an expired login is re-read every 2 s (no request)",
          ogap() == up.LOCAL_RECHECK_MS // 1000, ogap())
    for _ in range(10):
        clock[0] += 2
        other.deliver(xu.CodexUsage(error="expired"))
    other.tick()
    check("usage-poll: the retune leaves the 2 s re-read alone",
          ogap() == up.LOCAL_RECHECK_MS // 1000, ogap())
    clock[0] += 2
    other.deliver(xu.CodexUsage(error="urlerror"))
    check("usage-poll: re-reads are not network attempts (first retry is 3 s)",
          ogap() == up.STARTUP_RETRY_MS[0] // 1000, ogap())
    clock[0] += up.STARTUP_PATIENCE_S
    other.deliver(xu.CodexUsage(error="expired"))
    check("usage-poll: expired past the patience window shows the can't-read pill",
          other_pill.has_content() and not other_pill.has_reading()
          and "unreadable" in other_pill._text, other_pill._text)
    check("usage-poll: ...and keeps re-reading every 2 s to heal itself",
          ogap() == up.LOCAL_RECHECK_MS // 1000, ogap())
    other.deliver(good())
    check("usage-poll: a renewed login lands the number at once",
          other_pill.has_reading() and not other_pill._unreadable)
    other.stop()

    # --- startup: keep trying, and say so, until the first number lands ---
    start, start_pill = make()
    start_pill.mark_loading()
    start.deliver(xu.CodexUsage(error="urlerror"))
    sgap = lambda: round(start.next_poll_at() - clock[0])
    check("usage-poll: a first failure keeps the pill on its checking line",
          start_pill._loading and start_pill._text == "GPT usage, checking..."
          and "unreadable" not in start_pill._text
          and not start_pill._unreadable, start_pill._text)
    check("usage-poll: the tooltip names the error and says it retries itself",
          "urlerror" in start_pill.toolTip()
          and "Trying again" in start_pill.toolTip(), start_pill.toolTip())
    check("usage-poll: startup retries in 3 s, not 10 s or 6 minutes",
          sgap() == up.STARTUP_RETRY_MS[0] // 1000, sgap())
    seen = []
    for _ in range(6):
        clock[0] += 3
        start.deliver(xu.CodexUsage(error="timeouterror"))
        seen.append(sgap())
    check("usage-poll: startup retries lengthen to 30 s and stay there",
          seen == [5, 10, 15, 30, 30, 30], seen)
    start.tick()
    check("usage-poll: the retune leaves a startup retry alone",
          sgap() == 30, sgap())
    start.deliver(xu.CodexUsage(error="http 429"))
    check("usage-poll: a startup 429 waits 30 s then doubles",
          sgap() == 30 and start.backoff() >= 1, sgap())
    for _ in range(5):
        start.deliver(xu.CodexUsage(error="http 429"))
    check("usage-poll: a startup 429 wait is capped at 4 minutes",
          sgap() == up.STARTUP_429_CAP_MS // 1000, sgap())
    clock[0] += up.STARTUP_PATIENCE_S
    start.deliver(xu.CodexUsage(error="urlerror"))
    check("usage-poll: past the patience window the pill says unreadable",
          "unreadable" in start_pill._text and not start_pill._loading
          and start.is_running(), start_pill._text)
    start.deliver(good())
    check("usage-poll: the first real reading replaces it and resets the streak",
          start_pill.has_reading() and not start_pill._loading
          and start._fail.attempts == 0 and "checking" not in start_pill._text)
    start.deliver(xu.CodexUsage(error="urlerror"))
    check("usage-poll: after a reading, failures use the ordinary retry",
          sgap() == up.RETRY_MS // 1000 and start_pill.has_reading(), sgap())
    start.stop()


def test_usage_pills_all_on_shared_policy():
    """Every pill on the bar has a source in `usage_sources()` and so the
    shared policy (Gemini once polled on its own 5 minute clock and GPT had
    no backoff), and a laned agent's reviewers count as use of their
    provider."""
    import pathlib
    import tempfile
    from PySide6.QtWidgets import QApplication
    from app import usage_poll as up
    from app.session_store import SessionStore
    from app.widgets.main_window import USAGE_TRACKER_KEYS, usage_sources
    from app.widgets.ornaments import UsagePillBadge
    from main import create_main_window

    QApplication.instance() or QApplication([])

    # --- every pill on the bar is on this policy ---
    covered = sorted(k for src in usage_sources() for k in src.tracker_keys)
    check("usage-poll: every tracker key has exactly one source",
          covered == sorted(USAGE_TRACKER_KEYS), covered)
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="ai-hive-usagepoll-"))
    win = create_main_window(SessionStore(path=tmp / "s.json"))
    for key in USAGE_TRACKER_KEYS:
        poller = win._poller_for(key)
        pills = poller.source.tracker_keys if poller else ()
        check(f"usage-poll: the {key} pill is fed by a shared poller",
              poller is not None and key in pills
              and isinstance(win.top_bar._usage_pills[key], UsagePillBadge))
    check("usage-poll: with no agents anywhere and nothing read yet, every "
          "provider polls at the idle rate",
          {p.cadence_ms() for p in win._usage_pollers.values()}
          == {up.IDLE_POLL_MS})
    for p in win._usage_pollers.values():
        p._reading = object()       # read once: only `used` decides now
    check("usage-poll: with no agents anywhere, every provider polls at the "
          "unused rate once read",
          {p.cadence_ms() for p in win._usage_pollers.values()}
          == {up.UNUSED_POLL_MS})
    rws = win.manager.create_workspace("usage-review", str(tmp))
    from app.process_worker import AgentKind as _AK, build_spec as _bs
    laned = win.manager.add_terminal(
        rws.id, _bs(_AK.CMD, "Laned", cwd=str(tmp)), autostart=False)
    laned.spec.provider = "claude"
    check("usage-poll: a laneless agent's reviewers run nothing",
          win.manager.review_providers() == set(),
          win.manager.review_providers())
    laned.spec.lane = {"branch": "hive/x"}
    check("usage-poll: a laned agent's default GPT reviewer keeps the GPT "
          "pills off the unused rate",
          win.manager.review_providers() == {"openai"}
          and win.usage_poller("codex").cadence_ms() == up.IDLE_POLL_MS
          and win.usage_poller("grok").cadence_ms() == up.UNUSED_POLL_MS,
          win.manager.review_providers())
    laned.spec.lane = {}            # never a real lane to retire
    win.manager.remove_workspace(rws.id)
    for p in win._usage_pollers.values():
        p._reading = None
    check("usage-poll: GPT pills follow OpenAI agents, Gemini follow Gemini, "
          "Grok follows Grok",
          win.usage_poller("codex").source.agent_providers == ("openai",)
          and win.usage_poller("gemini").source.agent_providers == ("gemini",)
          and win.usage_poller("grok").source.agent_providers == ("grok",))
    win.close()


def test_gemini_usage_reads_both_cli_output_shapes():
    """The quota table parses whether the CLI printed it to a pipe or a terminal.

    Both samples are real captured output: tabs down a pipe; padded columns,
    a "Quota:" heading, CRLF and escape sequences on a terminal. The read once
    ran under a pseudo-console (it leaked conhost children and fixed no
    flashing window), and the terminal shape must keep parsing if it returns.
    See `gemini_usage._read_usage`."""
    import shutil

    from app import gemini_usage

    piped = ("Gemini Models\tWeekly Limit Remaining\t100%\t2026-08-25T10:58:17Z\n"
             "Gemini Models\tFive Hour Limit Remaining\t42%\t2026-08-20T16:52:27Z\n"
             "Claude and GPT models\tWeekly Limit Remaining\t100%\t"
             "2026-08-27T11:52:27Z\n")
    terminal = gemini_usage._ESCAPES.sub("", (
        "\x1b[1t\x1b[c\x1b[?1004h\x1b[?9001hQuota:\r\n"
        "Gemini Models          Weekly Limit Remaining     100%  "
        "2026-08-25T10:58:17Z\r\n"
        "Gemini Models          Five Hour Limit Remaining   42%  "
        "2026-08-20T16:52:27Z\r\n"
        "Claude and GPT models  Weekly Limit Remaining     100%  "
        "2026-08-27T11:52:27Z\r\n")).replace("\r\n", "\n")

    real_read, real_which = gemini_usage._read_usage, shutil.which
    shutil.which = lambda name: "agy.exe"
    try:
        for label, text in (("piped", piped), ("terminal", terminal)):
            gemini_usage._read_usage = lambda exe, t, _t=text: _t
            usage = gemini_usage.fetch_cli()
            five = next((l for l in (usage.limits if usage else ())
                         if l.key == "five_hour"), None)
            week = next((l for l in (usage.limits if usage else ())
                         if l.key == "seven_day"), None)
            check("gemini-shape: " + label + " output reads 58% of the 5h window used",
                  five is not None and abs(five.percent - 58.0) < 0.01, five)
            check("gemini-shape: " + label + " output reads the weekly window too",
                  week is not None and abs(week.percent - 0.0) < 0.01, week)
    finally:
        gemini_usage._read_usage, shutil.which = real_read, real_which


def test_usage_pill_geometry_and_close():
    """Every usage pill is as wide as its text by one formula, and a hover X
    closes it without refreshing and without changing its width.

    The Gemini pills were once pinned to 315px and elided into it, truncating
    the reading and taking 630px of the bar."""
    import os
    import tempfile
    from PySide6.QtWidgets import QApplication
    from PySide6.QtGui import QFont, QFontMetrics
    from app.widgets.gemini_usage_badge import GeminiUsageBadge
    from app.widgets.ornaments import PlanUsageBadge
    from app import gemini_usage

    QApplication.instance() or QApplication([])
    badge = GeminiUsageBadge(window="five_hour")
    weekly_badge = GeminiUsageBadge(window="weekly")
    plan_badge = PlanUsageBadge(window="five_hour")

    check("usage-pill: no content before a reading arrives",
          badge.has_content() is False)
    check("usage-pill: the loading state IS content, so the bar is never blank",
          (badge.mark_loading(), badge.has_content() is True)[-1])
    check("usage-pill: the loading line names its own tracker",
          "5h" in badge._text and "checking" in badge._text
          and "7d" in (weekly_badge.mark_loading(), weekly_badge._text)[-1])
    check("usage-pill: the loading pill paints with no number to draw",
          not badge.grab().isNull())

    lim_five_hour = gemini_usage.GeminiLimit(
        key="five_hour", label="Five Hour Limit (5h)", short="5h",
        percent=13.0, resets_at=time.time() + 3600.0)
    lim_weekly = gemini_usage.GeminiLimit(
        key="seven_day", label="Weekly Limit (all models)", short="7d",
        percent=2.5, resets_at=time.time() + 86400.0)

    reading = gemini_usage.GeminiUsage(limits=(lim_five_hour, lim_weekly))
    badge.set_usage(reading)
    weekly_badge.set_usage(reading)

    check("usage-pill: 5h badge shows the 5h limit text",
          "5h Gemini 13%" in badge._text)
    check("usage-pill: weekly badge shows the 7d limit text",
          "7d Gemini 2%" in weekly_badge._text)
    check("usage-pill: has_content is True once a reading is in",
          badge.has_content() is True)

    # the formula, and that BOTH classes use the same one. Bound to the
    # instance (the paint device `paintEvent` itself uses), same reason
    # `_measure_width` is: an unbound QFontMetrics(font) resolves against the
    # primary screen and can disagree with what actually gets painted.
    def want(instance, text):
        fm = QFontMetrics(instance._text_font(), instance)
        return instance._chrome_width() + fm.horizontalAdvance(text)

    # spelled out from the constants as well, not only through
    # `_chrome_width`: production sizes the pill with that helper, so a
    # close-button reservation added there would pass a check built on it
    check("usage-pill: width is ring + pads + text; the X reserves none",
          badge.width() == want(badge, badge._text)
          == badge._PAD * 2 + badge._RING + badge._GAP + badge._TEXT_SLACK
          + QFontMetrics(badge._text_font(), badge).horizontalAdvance(
              badge._text))
    # ONE formula, not a per-subclass copy. The two pills are given the same
    # font first, deliberately: a measurement follows the pill's OWN font now
    # (the fix for pills that measured one face and painted another), so two
    # widgets in different polish states measuring differently is correct
    # behaviour and would make this a test of nothing.
    same_font = QFont(plan_badge.font())
    plan_badge.setFont(same_font)
    badge.setFont(same_font)
    check("usage-pill: Claude and Gemini measure an identical string alike",
          plan_badge._measure_width("21% used, resets in 1h20m at 14:49")
          == badge._measure_width("21% used, resets in 1h20m at 14:49"))
    check("usage-pill: the X sits inside the text's own run",
          badge.close_btn.x() < badge.width() - badge._PAD
          and badge.close_btn.x() + badge._CLOSE_W
          <= badge.width() - badge._PAD + 1)

    # the hover X (isVisibleTo, not isVisible: these badges are never shown,
    # so a real isVisible() would be False either way and prove nothing)
    check("usage-pill: the X is hidden until the pill is hovered",
          not badge.close_btn.isVisibleTo(badge))
    w_before = badge.width()
    badge.enterEvent(None)
    check("usage-pill: hovering reveals the X",
          badge.close_btn.isVisibleTo(badge))
    check("usage-pill: hovering does NOT change the width",
          badge.width() == w_before)
    check("usage-pill: the hovered pill paints its fade under the X",
          badge._hovering and not badge.grab().isNull())
    badge.leaveEvent(None)
    check("usage-pill: leaving hides the X again",
          not badge.close_btn.isVisibleTo(badge))

    closed, refreshed = [], []
    badge.closeRequested.connect(lambda: closed.append(1))
    badge.refreshRequested.connect(lambda: refreshed.append(1))
    badge.close_btn.click()
    check("usage-pill: the X closes, and does NOT trigger a refresh",
          closed == [1] and refreshed == [])

    # a can't-read pill is content too, on the Gemini side as well as Claude's
    blank = GeminiUsageBadge(window="five_hour")
    blank.mark_unreadable("no-data")
    check("usage-pill: an unreadable Gemini pill says so and offers a refresh",
          blank.has_content() and not blank.has_reading()
          and "click to refresh" in blank._text
          and not blank.grab().isNull())
    blank.deleteLater()

    real_cli = gemini_usage.fetch_cli
    with tempfile.TemporaryDirectory() as tmpdir:
        old_env = os.environ.get("GEMINI_CONFIG_DIR")
        try:
            os.environ["GEMINI_CONFIG_DIR"] = tmpdir
            gemini_usage.fetch_cli = lambda *a, **k: None
            failed = gemini_usage.fetch()
            check("gemini-usage: a failed CLI read reports no-data, never raises",
                  failed.error == "no-data" and failed.limits == ()
                  and not failed.ok)
            check("gemini-usage: a fetch writes nothing to disk",
                  list(Path(tmpdir).iterdir()) == [])
        finally:
            gemini_usage.fetch_cli = real_cli
            if old_env is None:
                os.environ.pop("GEMINI_CONFIG_DIR", None)
            else:
                os.environ["GEMINI_CONFIG_DIR"] = old_env

    badge.deleteLater()
    weekly_badge.deleteLater()


def test_usage_pill_never_truncates():
    """A pill is as wide as the text it PAINTS, whatever the font turns out
    to be, and it repairs itself if it ever is not.

    Reported live with screenshots ("5h 86% used, resets n..."): the pills
    measured with the application font and painted with the widget's (Inter
    when installed), so the paint-time elide cut the reading. The measurement
    follows the widget's font, and a pill too narrow at paint time widens
    itself from the painter's own metrics.
    """
    from PySide6.QtCore import QTimer, QEventLoop
    from PySide6.QtGui import QFont, QFontMetrics
    from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget
    from app import claude_usage
    from app.widgets.ornaments import PlanUsageBadge

    app = QApplication.instance() or QApplication([])

    def spin(ms=60):
        loop = QEventLoop()
        QTimer.singleShot(ms, loop.quit)
        loop.exec()

    def painted_advance(pill):
        """What the pill's own painting metrics say the line needs."""
        return QFontMetrics(pill._text_font(), pill).horizontalAdvance(
            pill._text)

    def text_room(pill):
        return pill.width() - (pill._PAD + pill._RING + pill._GAP) - pill._PAD

    host = QWidget()
    lay = QVBoxLayout(host)
    pill = PlanUsageBadge(host, window="five_hour")
    lay.addWidget(pill)
    host.resize(900, 60)
    host.show()
    pill.set_usage(claude_usage.Usage(
        limits=(claude_usage.Limit(key="five_hour", label="5h", short="5h",
                                   percent=86.0,
                                   resets_at=time.time() + 4800),),
        fetched_at=time.time(), plan="max"))
    spin()

    check("usage-pill: the text font follows the widget's own family",
          pill._text_font().family() == pill.font().family()
          and pill._text_font().pixelSize() == pill._TEXT_PX)
    check("usage-pill: a fresh reading fits with room to spare",
          text_room(pill) >= painted_advance(pill))

    # a font swapped under a line that has NOT changed: `_set_text` would
    # early-return, so only `changeEvent` can keep the width honest
    # Compared against what the pill PAINTS with, not the font asked for: an
    # app stylesheet an earlier test left behind can override setFont, and
    # then the honest outcome is that nothing moves.
    def follows(width_before, adv_before):
        adv = painted_advance(pill)
        moved = pill.width() - width_before
        return (text_room(pill) >= adv
                and (moved > 0) == (adv > adv_before)
                and (moved < 0) == (adv < adv_before))

    before, adv_before = pill.width(), painted_advance(pill)
    wide = QFont("Courier New")
    wide.setPixelSize(13)
    pill.setFont(wide)
    spin()
    widened, adv_wide = pill.width(), painted_advance(pill)
    check("usage-pill: a font change re-measures the pill",
          follows(before, adv_before), (before, widened, adv_before, adv_wide))

    # ...and the same the other way, so a narrower face gives the bar its
    # pixels back rather than leaving a padded pill behind. Measured against
    # the WIDE width, not the original: what a bare QFont() resolves to
    # depends on the widget's polish state, which the suite's earlier tests
    # can have moved - the invariant here is that the pill follows its font
    # in both directions, not what the default face happens to be.
    narrow = QFont("Segoe UI")
    narrow.setPixelSize(11)
    pill.setFont(narrow)
    spin()
    check("usage-pill: a narrower font shrinks the pill back",
          follows(widened, adv_wide), (widened, pill.width(), adv_wide,
                                       painted_advance(pill)))

    # THE MEASUREMENT ITSELF IS WRONG: the exact shape of the reported bug.
    # Re-running it would repeat the error, so the repair has to come from
    # the painter's metrics.
    class Undersizing(PlanUsageBadge):
        def _measure_width(self, text):
            return int(super()._measure_width(text) * 0.62)

    broken = Undersizing(host, window="five_hour")
    lay.addWidget(broken)
    broken.set_usage(claude_usage.Usage(
        limits=(claude_usage.Limit(key="five_hour", label="5h", short="5h",
                                   percent=86.0,
                                   resets_at=time.time() + 4800),),
        fetched_at=time.time(), plan="max"))
    check("usage-pill: a broken measurement starts out too narrow",
          text_room(broken) < painted_advance(broken))
    broken.grab()      # one paint is all the repair needs
    spin()
    healed = broken.width()
    check("usage-pill: painting too narrow widens the pill instead of eliding",
          text_room(broken) >= painted_advance(broken))
    broken.grab()
    spin()
    check("usage-pill: the repair settles - it never oscillates",
          broken.width() == healed)

    # and the repair is bounded: a pill that cannot be helped asks once
    calls = []
    real = broken._reassert_width
    broken._reassert_width = lambda: calls.append(1) or real()
    for _ in range(3):
        broken.grab()
        spin()
    check("usage-pill: a settled pill asks for no further repair",
          calls == [])

    broken.deleteLater()
    pill.deleteLater()
    host.deleteLater()


def test_usage_pill_provider_inks():
    """Each usage pill wears its agent's colour and turns red at 85%.

    Claude terracotta, Gemini blue, GPT in the running-head's title ink, Grok
    in its own orchid, so the pills tell apart at a glance and only the one
    near its limit changes. The pills sit on the TOP BAR, which is vellum on
    the light skin, so the inks are checked against every skin's bg_panel:
    the lifted vendor inks and the near-white title ink both vanish on vellum.
    """
    import time as _time
    from PySide6.QtWidgets import QApplication
    from PySide6.QtGui import QColor
    from app import ui_theme, claude_usage as cu, gemini_usage as gu
    from app import codex_usage as xu
    from app import grok_usage as gk
    from app.widgets.ornaments import PlanUsageBadge
    from app.widgets.gemini_usage_badge import GeminiUsageBadge
    from app.widgets.codex_usage_badge import CodexUsageBadge
    from app.widgets.grok_usage_badge import GrokUsageBadge
    from app.widgets.terminal_view import contrast_ratio

    QApplication.instance() or QApplication([])
    reset = _time.time() + 4800

    def claude(pct):
        b = PlanUsageBadge(window="five_hour")
        b.set_usage(cu.Usage(limits=(cu.Limit("five_hour", "Session (5h)",
                                              "5h", pct, reset),)))
        return b

    def gemini(pct):
        b = GeminiUsageBadge(window="five_hour")
        b.set_usage(gu.GeminiUsage(limits=(gu.GeminiLimit(
            "five_hour", "5-hour", "5h", pct, reset),)))
        return b

    def gpt(pct):
        b = CodexUsageBadge()
        b.set_usage(xu.CodexUsage(limit=xu.CodexLimit(pct, reset)))
        return b

    def grok(pct):
        b = GrokUsageBadge()
        b.set_usage(gk.GrokUsage(limit=gk.GrokLimit(pct, reset, "weekly")))
        return b

    check("usage-ink: the Claude pill reads like the Gemini pill",
          claude(21.0)._text.startswith("5h Claude 21% used, resets in")
          and gemini(18.0)._text.startswith("5h Gemini 18% used, resets in")
          and grok(8.0)._text.startswith("7d Grok 8% used, resets in"),
          (claude(21.0)._text, gemini(18.0)._text, grok(8.0)._text))
    check("usage-ink: the Codex pill is labelled GPT",
          gpt(30.0)._text.startswith("GPT 30% used, resets in")
          and "ChatGPT" not in gpt(30.0)._text, gpt(30.0)._text)

    was = ui_theme.ACTIVE_THEME.id
    fails, reds, inks_ok = [], [], True
    try:
        for tid, t in ui_theme.THEMES.items():
            ui_theme.apply_theme(tid)
            want = {"claude": ui_theme.usage_pill_ink("claude"),
                    "gemini": ui_theme.usage_pill_ink("gemini"),
                    "codex": ui_theme.usage_pill_ink("codex"),
                    "grok": ui_theme.usage_pill_ink("grok")}
            if not t.light:
                inks_ok &= (want["claude"] == ui_theme.PROVIDER_INK["claude"]
                            and want["gemini"] == ui_theme.PROVIDER_INK["gemini"]
                            and want["codex"] == t.cardhead_fg
                            and want["grok"] == ui_theme.GROK_PILL_INK)
            for key, make in (("claude", claude), ("gemini", gemini),
                              ("codex", gpt), ("grok", grok)):
                low, edge, high = make(84.0), make(85.0), make(97.0)
                if low._color().name() != QColor(want[key]).name():
                    fails.append(f"{tid}:{key} at 84%={low._color().name()}")
                if (edge._color().name() != QColor(t.red).name()
                        or high._color().name() != QColor(t.red).name()):
                    reds.append(f"{tid}:{key}")
                r = contrast_ratio(QColor(want[key]), QColor(t.bg_panel))
                if r < 4.5:
                    fails.append(f"{tid}:{key} contrast {r:.2f}")
                for b in (low, edge, high):
                    b.deleteLater()
    finally:
        ui_theme.apply_theme(was)
    check("usage-ink: under 85% each pill wears its agent's ink, readable on "
          "every skin's top bar", not fails, fails)
    check("usage-ink: dark skins use the card chip's vendor inks and the "
          "running-head title ink for GPT", inks_ok)
    check("usage-ink: at 85% and above every pill turns the skin's red",
          not reds, reds)
    check("usage-ink: the agents' resting inks differ on every skin",
          all(len({ui_theme.apply_theme(tid) and None,
                   ui_theme.usage_pill_ink("claude"),
                   ui_theme.usage_pill_ink("gemini"),
                   ui_theme.usage_pill_ink("codex"),
                   ui_theme.usage_pill_ink("grok")} - {None}) == 4
              for tid in ui_theme.THEMES))
    ui_theme.apply_theme(was)


def test_codex_usage_tracks_reported_windows():
    """The header and picker follow changes in the signed-in account's limits."""
    from PySide6.QtWidgets import QApplication

    from app import codex_usage as xu
    from app import usage_poll as up
    from app.session_store import SessionStore
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    now = time.time()

    def window(seconds, percentage, remaining):
        return {"limit_window_seconds": seconds, "used_percent": percentage,
                "reset_after_seconds": remaining}

    go = xu.parse_usage({
        "plan_type": "go",
        "rate_limit": {"primary_window": window(30 * 86400, 10, 20 * 86400),
                       "secondary_window": None},
    }, now)
    plus = xu.parse_usage({
        "plan_type": "plus",
        "rate_limit": {"primary_window": window(5 * 3600, 3, 4 * 3600),
                       "secondary_window": window(7 * 86400, 5, 6 * 86400 + 9 * 3600)},
    }, now)
    weekly_only = xu.parse_usage({
        "planType": "team",
        "rateLimit": {"primaryWindow": {"used_percent": "bad"},
                      "secondaryWindow": window(7 * 86400, 95, 90)},
    }, now)
    huge = xu.parse_usage({
        "plan_type": "plus",
        "rate_limit": {"primary_window": window(5 * 3600, 3, 4 * 3600),
                       "secondary_window": window(7 * 86400, 10 ** 400, 60)},
    }, now)
    check("codex usage: an out-of-range number in one window keeps the "
          "other window's reading",
          huge.limit is not None and huge.limit.percent == 3, huge)
    farout = xu.parse_usage({
        "plan_type": "plus",
        "rate_limit": {"primary_window": window(5 * 3600, 3, 4 * 3600),
                       "secondary_window": window(7 * 86400, 10, 1e308)},
    }, now)
    isobad = xu.parse_usage({
        "plan_type": "plus",
        "rate_limit": {"primary_window": window(5 * 3600, 3, 4 * 3600),
                       "secondary_window": {"limit_window_seconds": 7 * 86400,
                                            "used_percent": 10,
                                            "reset_at": "0001-01-01T00:00:00"}},
    }, now)
    check("codex usage: an ISO reset Windows can't convert keeps both numbers",
          isobad.limit is not None and isobad.limit.percent == 3
          and isobad.secondary_limit is not None
          and isobad.secondary_limit.resets_at is None, isobad)
    check("codex usage: an unrepresentable reset is unknown, the number stays",
          farout.secondary_limit is not None
          and farout.secondary_limit.resets_at is None
          and farout.secondary_limit.percent == 10, farout)
    far = xu.CodexLimit(percent=5.0, resets_at=1e300, window_seconds=7 * 86400)
    try:
        far_text = xu.format_limit(far, now=now)
    except (OverflowError, OSError, ValueError) as exc:
        far_text = repr(exc)
    check("codex usage: a reset time the platform can't represent still "
          "shows the number", far_text == "7d GPT 5% used", far_text)
    check("codex usage: plan and both windows reach the shared polling policy",
          plus.plan == "plus" and plus.ok and up.limits_of(plus) == plus.limits
          and [limit.percent for limit in plus.limits] == [3, 5]
          and weekly_only.ok
          and up.cadence_ms(up.limits_of(weekly_only), active=True) == up.URGENT_POLL_MS)

    with tempfile.TemporaryDirectory(prefix="ai-hive-codex-usage-") as tmp:
        win = create_main_window(SessionStore(path=Path(tmp) / "s.json"))
        try:
            win.resize(2400, 900)
            win.show()
            bar = win.top_bar
            first, second = bar.codex_badge, bar.codex_secondary_badge
            bar.set_usage_left(True)

            def codex_actions():
                return {a.text(): a for a in bar.build_tracker_menu().actions()
                        if a.text().startswith("Codex ")}

            bar.mark_usage_loading()
            check("codex usage: startup shows one generic GPT placeholder",
                  first.isVisible() and not second.isVisible()
                  and list(codex_actions()) == ["Codex usage"])
            # the second tracker has no entry or X until its window is
            # reported, so switching the first off must take it along, or the
            # poller keeps running and a pill appears later
            codex_actions()["Codex usage"].trigger()
            check("codex usage: switching GPT usage off before any reading "
                  "turns the unseen second tracker off too",
                  not bar.usage_trackers()["codex_five_hour"]
                  and not bar.usage_trackers()["codex_secondary"]
                  and not win.usage_poller("codex").wanted())
            codex_actions()["Codex usage"].trigger()
            check("codex usage: switching GPT usage back on leaves the second "
                  "tracker's own choice alone",
                  bar.usage_trackers()["codex_five_hour"]
                  and not bar.usage_trackers()["codex_secondary"])
            codex_actions()["Codex usage"].trigger()
            win._on_codex_usage_ready(plus)
            check("codex usage: no GPT pill appears after GPT usage was "
                  "switched off at startup",
                  not first.isVisible() and not second.isVisible())
            codex_actions()["Codex 5-hour usage"].trigger()
            codex_actions()["Codex weekly usage"].trigger()
            win._on_codex_usage_ready(go)
            check("codex usage: a monthly account has one monthly pill and option",
                  first.isVisible() and not second.isVisible()
                  and first._text.startswith("Monthly GPT 90% left")
                  and list(codex_actions()) == ["Codex monthly usage"])
            win._on_codex_usage_ready(plus)
            check("codex usage: Plus adds the weekly pill on the next reading",
                  first.isVisible() and second.isVisible()
                  and first._text.startswith("5h GPT 97% left")
                  and second._text.startswith("7d GPT 95% left, resets in 6d")
                  and "GPT (plus)" in second.toolTip()
                  and list(codex_actions()) == ["Codex 5-hour usage", "Codex weekly usage"])
            second.close_btn.click()
            win._on_codex_usage_ready(plus)
            weekly_action = codex_actions()["Codex weekly usage"]
            check("codex usage: a closed weekly pill stays off after another poll",
                  first.isVisible() and not second.isVisible()
                  and not weekly_action.isChecked())
            weekly_action.trigger()
            check("codex usage: the weekly pill can be restored on its own",
                  first.isVisible() and second.isVisible())

            win._on_codex_usage_ready(weekly_only)
            win._on_codex_usage_ready(xu.CodexUsage(error="urlerror"))
            check("codex usage: a failed poll preserves the only reported window",
                  not first.isVisible() and second.isVisible()
                  and second._text.startswith("7d GPT 5% left")
                  and list(codex_actions()) == ["Codex weekly usage"])
            # with only the weekly window reported, the primary tracker is on
            # but has no entry or X; closing the only pill must stop the
            # poller, not leave a hidden tracker polling
            second.close_btn.click()
            check("codex usage: closing the only reported window's pill stops "
                  "polling, whatever hidden tracker is still on",
                  bar.usage_trackers()["codex_five_hour"]
                  and not win.usage_poller("codex").wanted())
            codex_actions()["Codex weekly usage"].trigger()
            win._on_codex_usage_ready(go)
            check("codex usage: a return to one window removes the weekly option",
                  first.isVisible() and not second.isVisible()
                  and list(codex_actions()) == ["Codex monthly usage"])

            same = xu.parse_usage({
                "plan_type": "pro",
                "rate_limit": {"primary_window": window(7 * 86400, 1, 86400),
                               "secondary_window": window(7 * 86400, 2, 86400)},
            }, now)
            win._on_codex_usage_ready(same)
            check("codex usage: two windows of one length get distinct options",
                  list(codex_actions()) == ["Codex weekly usage",
                                            "Codex secondary usage"])

            fresh = create_main_window(SessionStore(path=Path(tmp) / "f.json"))
            try:
                fresh._restore_ui_state({"ui": {"usage_trackers": {
                    "codex_five_hour": False, "codex_secondary": True}}})
                check("codex usage: a saved weekly-only choice still polls "
                      "before the first reading",
                      fresh.usage_poller("codex").wanted())
            finally:
                fresh.close()
                app.processEvents()

            win._restore_ui_state({"ui": {"usage_trackers": {"codex_five_hour": False}}})
            win._on_codex_usage_ready(plus)
            check("codex usage: the legacy hidden preference applies to both pills",
                  not first.isVisible() and not second.isVisible()
                  and not any(a.isChecked() for a in codex_actions().values()))
        finally:
            win.close()
            app.processEvents()


def test_gemini_usage_tracks_reported_windows():
    """Gemini pills and picker follow the account's reported limits (e.g.
    weekly-only on Gemini Plus vs 5h + weekly on Gemini Pro), never showing
    the weekly reading twice or offering an absent 5h tracker."""
    import shutil
    from PySide6.QtWidgets import QApplication

    from app import gemini_usage as gu
    from app.session_store import SessionStore
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    now = time.time()

    plus_out = (
        "Gemini Models\tWeekly Limit Remaining\t70%\t2026-12-06T21:09:38Z\n"
        "Claude and GPT models\tWeekly Limit Remaining\t100%\t1970-01-01T00:00:00Z\n"
        "Claude and GPT models\tFive Hour Limit Remaining\t100%\t1970-01-01T00:00:00Z\n"
    )
    real_read, real_which = gu._read_usage, shutil.which
    shutil.which = lambda name: "agy.exe"
    gu._read_usage = lambda exe, t: plus_out
    try:
        parsed_plus = gu.fetch_cli()
    finally:
        gu._read_usage, shutil.which = real_read, real_which

    check("gemini-plus: CLI with only Gemini weekly produces only seven_day",
          parsed_plus is not None and len(parsed_plus.limits) == 1
          and parsed_plus.limits[0].key == "seven_day"
          and abs(parsed_plus.limits[0].percent - 30.0) < 0.01,
          parsed_plus)

    five = gu.GeminiLimit("five_hour", gu._LABELS["five_hour"], "5h", 18.0, now + 3600)
    week = gu.GeminiLimit("seven_day", gu._LABELS["seven_day"], "7d", 23.0, now + 6 * 86400 + 9 * 3600)
    weekly_only = gu.GeminiUsage(limits=(week,), fetched_at=now)
    pro = gu.GeminiUsage(limits=(five, week), fetched_at=now)

    check("gemini-plus: five_hour() never falls back to weekly()",
          gu.five_hour(weekly_only) is None
          and gu.weekly(weekly_only) == week
          and gu.five_hour(pro) == five)

    with tempfile.TemporaryDirectory(prefix="ai-hive-gemini-usage-") as tmp:
        win = create_main_window(SessionStore(path=Path(tmp) / "s.json"))
        try:
            win.resize(2400, 900)
            win.show()
            bar = win.top_bar
            g5, g7 = bar.gemini_badge, bar.gemini_weekly_badge

            def gemini_actions():
                return {a.text(): a for a in bar.build_tracker_menu().actions()
                        if a.text().startswith("Gemini ")}

            bar.mark_usage_loading()
            check("gemini usage: startup shows both Gemini placeholders",
                  g5.isVisible() and g7.isVisible()
                  and list(gemini_actions()) == ["Gemini 5 hour usage",
                                                 "Gemini weekly usage"])

            win._on_gemini_usage_ready(weekly_only)
            check("gemini usage: weekly-only account shows only the weekly pill and option",
                  not g5.isVisible() and g7.isVisible()
                  and g7._text.startswith("7d Gemini 23% used")
                  and list(gemini_actions()) == ["Gemini weekly usage"])

            g7.close_btn.click()
            check("gemini usage: closing the only reported Gemini pill stops polling",
                  not g7.isVisible()
                  and not gemini_actions()["Gemini weekly usage"].isChecked()
                  and bar.usage_trackers()["gemini_five_hour"]
                  and not win.usage_poller("gemini").wanted())

            gemini_actions()["Gemini weekly usage"].trigger()
            win._on_gemini_usage_ready(weekly_only)
            win._on_gemini_usage_ready(gu.GeminiUsage(error="no-data"))
            check("gemini usage: a failed poll preserves the weekly pill and keeps 5h hidden",
                  not g5.isVisible() and g7.isVisible()
                  and g7._text.startswith("7d Gemini 23% used")
                  and list(gemini_actions()) == ["Gemini weekly usage"])

            win._on_gemini_usage_ready(pro)
            check("gemini usage: Pro adds the 5h pill and menu option on the next reading",
                  g5.isVisible() and g7.isVisible()
                  and g5._text.startswith("5h Gemini 18% used")
                  and g7._text.startswith("7d Gemini 23% used")
                  and list(gemini_actions()) == ["Gemini 5 hour usage",
                                                 "Gemini weekly usage"])

            win._on_gemini_usage_ready(weekly_only)
            check("gemini usage: returning to weekly-only hides the 5h pill and option again",
                  not g5.isVisible() and g7.isVisible()
                  and list(gemini_actions()) == ["Gemini weekly usage"])
        finally:
            win.close()
            app.processEvents()


def test_codex_summary_reads_first_real_prompt():
    """A Codex card's summary is the conversation's first real user prompt,
    even after the rollout grows past the tail window the live usage is read
    from. Reading only the tail made a later prompt look like the summary,
    and Codex's injected <environment_context> turn must never be the summary."""
    import json as _json
    from app import transcripts

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-codex-"))
    path = tmp / "rollout-2026-01-01T00-00-00-test-sid.jsonl"

    def _rec(kind, payload):
        return _json.dumps({"timestamp": "2026-01-01T00:00:00Z",
                            "type": kind, "payload": payload})

    lines = [
        _rec("session_meta", {"id": "test-sid", "cwd": SCRATCH_CWD}),
        _rec("event_msg", {"type": "user_message", "message":
                           "<environment_context>cwd</environment_context>"}),
        _rec("event_msg", {"type": "user_message",
                           "message": "Fix the header summary"}),
    ]
    filler = _rec("event_msg", {"type": "agent_message", "message": "x" * 1000})
    lines += [filler] * 400   # pushes the first prompt out of the tail window
    lines += [
        _rec("event_msg", {"type": "user_message", "message": "A later prompt"}),
        _rec("turn_context", {"model": "gpt-5", "effort": "high",
                              "approval_policy": "on-request"}),
        _rec("event_msg", {"type": "token_count", "info": {
            "last_token_usage": {"total_tokens": 1234},
            "model_context_window": 200000}}),
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    check("codex summary: test rollout is larger than the head window",
          path.stat().st_size > 262144 + 131072, path.stat().st_size)

    transcripts._CODEX_PATHS["test-sid"] = str(path)
    try:
        sid, model, effort, mode, used, window, summary = \
            transcripts.latest_codex_state(SCRATCH_CWD, "test-sid", 0)
    finally:
        transcripts._CODEX_PATHS.pop("test-sid", None)
        transcripts._CODEX_CACHE.pop(str(path), None)
    check("codex summary: first real prompt, not a later one or env context",
          summary == "Fix the header summary", summary)
    check("codex summary: live usage still comes from the tail",
          used == 1234 and window == 200000 and effort == "high",
          (used, window, effort))


def _grok_payloads(now):
    """Billing payloads the Grok CLI's proxy returns, around a week that runs
    today (a fixed date went past and the pill then said "resets now")."""
    from datetime import datetime as _dtz, timezone as _tz

    def _iso(t):
        return _dtz.fromtimestamp(t, _tz.utc).isoformat(
            timespec="milliseconds")
    week_start, week_end = _iso(now - 86400), _iso(now + 6 * 86400)
    weekly = {
        "config": {
            "currentPeriod": {
                "type": "USAGE_PERIOD_TYPE_WEEKLY",
                "start": week_start,
                "end": week_end,
            },
            "creditUsagePercent": 8.0,
            "productUsage": [{"product": "GrokBuild", "usagePercent": 8.0},
                             {"product": "PRODUCT_UNSPECIFIED",
                              "usagePercent": 1}],
            "prepaidBalance": {"val": 0},
            "billingPeriodEnd": week_end,
        }
    }
    omitted = {
        "config": {
            "currentPeriod": {
                "type": "USAGE_PERIOD_TYPE_WEEKLY",
                "start": "2026-11-25T00:00:00+00:00",
                "end": "2026-12-02T00:00:00+00:00",
            },
            "onDemandCap": {"val": 0},
            "onDemandUsed": {"val": 0},
            "isUnifiedBillingUser": True,
        }
    }
    monthly_empty = {
        "config": {
            "monthlyLimit": {"val": 0},
            "used": {"val": 169},
            "onDemandCap": {"val": 0},
            "billingPeriodEnd": "2026-12-01T00:00:00+00:00",
        }
    }
    monthly_real = {
        "config": {
            "monthlyLimit": {"val": 2000},
            "used": {"val": 500},
            "onDemandCap": {"val": 5000},
            "onDemandUsed": {"val": 300},
            "billingPeriodEnd": "2026-12-01T00:00:00+00:00",
        }
    }
    fresh = {
        "config": {
            "currentPeriod": {
                "type": "USAGE_PERIOD_TYPE_WEEKLY",
                "start": week_start,
                "end": week_end,
            },
            "isUnifiedBillingUser": True,
            "prepaidBalance": {"val": 0},
            "additionalUsageLimit": {"state": "STATE_NONE",
                                     "spent": {"val": 0}},
            "billingPeriodStart": week_start,
            "billingPeriodEnd": week_end,
        }
    }
    return {"iso": _iso, "week_start": week_start, "week_end": week_end,
            "weekly": weekly, "omitted": omitted,
            "monthly_empty": monthly_empty, "monthly_real": monthly_real,
            "fresh": fresh}


def test_grok_usage_parses_billing():
    """``creditUsagePercent`` is the plan window. An omitted percent is not
    zero (except in a running unified week), a monthly limit of zero is not
    an allowance, and pay-as-you-go appears only when its cap is above
    zero."""
    from app import grok_usage as gk

    now = time.time()
    p = _grok_payloads(now)
    _iso, week_end, weekly, omitted, monthly_empty, monthly_real, fresh = (
        p[k] for k in ("iso", "week_end", "weekly", "omitted",
                       "monthly_empty", "monthly_real", "fresh"))
    nano = "2026-11-30T18:42:23.426236900Z"
    from datetime import datetime as _dt
    parsed_nano = gk._timestamp(nano)
    check("grok usage: a nanosecond timestamp still parses",
          parsed_nano is not None and abs(
              parsed_nano - _dt.fromisoformat(
                  "2026-11-30T18:42:23.426236+00:00").timestamp()) < 0.001,
          parsed_nano)

    lite = gk.parse_billing(weekly, monthly_empty, plan="SuperGrok Lite",
                            now=now)
    check("grok usage: weekly credits are the plan window, not 0% of a "
          "zero monthly limit",
          lite.ok and lite.plan == "SuperGrok Lite"
          and lite.limit is not None and lite.limit.kind == "weekly"
          and lite.limit.percent == 8.0
          and lite.secondary_limit is None
          and lite.products == (("Grok Build", 8.0),), lite)
    # the server leaves the percent out until the first use in a period:
    # the real payload of a fresh SuperGrok Lite week (2026-12-09)
    unused = gk.parse_billing(fresh, monthly_empty, plan="SuperGrok Lite",
                              now=now)
    check("grok usage: a running week with no percent yet reads as 0%",
          unused.ok and unused.limit is not None
          and unused.limit.percent == 0.0 and unused.limit.kind == "weekly"
          and unused.limit.resets_at == gk._timestamp(week_end)
          and unused.limit.window_seconds == 6 * 86400 + 86400
          and unused.secondary_limit is None, unused)
    blank = gk.parse_billing(omitted, monthly_empty, now=now)
    check("grok usage: an omitted percent in an ended period is not "
          "invented as zero",
          not blank.ok and blank.error == "no-limits"
          and blank.limit is None, blank)
    import copy as _copy
    not_unified = _copy.deepcopy(fresh)
    not_unified["config"]["isUnifiedBillingUser"] = False
    no_period = _copy.deepcopy(fresh)
    del no_period["config"]["currentPeriod"]
    future = _copy.deepcopy(fresh)
    future["config"]["currentPeriod"]["start"] = _iso(now + 3600)
    check("grok usage: no percent and no running unified period stays unread",
          all(gk.parse_billing(c, monthly_empty, now=now).error == "no-limits"
              for c in (not_unified, no_period, future)))
    check("grok usage: a failed monthly request never turns into an "
          "unused week",
          gk.parse_billing(fresh, {}, now=now,
                           monthly_failed=True).error == "no-limits")
    dates_in_billing = _copy.deepcopy(fresh)
    del dates_in_billing["config"]["currentPeriod"]["start"]
    del dates_in_billing["config"]["currentPeriod"]["end"]
    fallback = gk.parse_billing(dates_in_billing, monthly_empty, now=now)
    check("grok usage: an unused week takes its dates from the billing "
          "period when the period has none",
          fallback.ok and fallback.limit.percent == 0.0
          and fallback.limit.resets_at == gk._timestamp(week_end), fallback)
    skewed = _copy.deepcopy(fresh)
    skewed["config"]["currentPeriod"]["start"] = _iso(now + 120)
    check("grok usage: a week that started 2 min ahead of a slow local "
          "clock still reads as 0%",
          gk.parse_billing(skewed, monthly_empty, now=now).ok)
    check("grok usage: a monthly allowance still beats an unused week",
          gk.parse_billing(fresh, monthly_real, now=now).limit.kind
          == "monthly")
    both = gk.parse_billing(weekly, monthly_real, now=now)
    check("grok usage: a monthly allowance and pay-as-you-go are the second "
          "window, and the cap wins",
          both.limit is not None and both.limit.kind == "weekly"
          and both.secondary_limit is not None
          and both.secondary_limit.kind == "ondemand"
          and abs(both.secondary_limit.percent - 6.0) < 0.01, both)
    monthly_only = gk.parse_billing({"config": None}, monthly_real, now=now)
    check("grok usage: a monthly allowance stands alone when credits omit "
          "a percent",
          monthly_only.limit is not None
          and monthly_only.limit.kind == "monthly"
          and abs(monthly_only.limit.percent - 25.0) < 0.01
          and monthly_only.secondary_limit is not None
          and monthly_only.secondary_limit.kind == "ondemand", monthly_only)
    check("grok usage: the shared poller sees both windows",
          [limit.percent for limit in both.limits] == [8.0, 6.0])



def test_grok_usage_fetch_never_sends_expired_token():
    """The Grok usage read only reads the auth file: no file is no-auth, an
    expired token sends nothing, and a live read asks the CLI's billing
    proxy without the token in any URL."""
    import json as _json
    import os
    from app import grok_usage as gk

    p = _grok_payloads(time.time())
    weekly, monthly_empty = p["weekly"], p["monthly_empty"]
    calls = []

    def boom(*_a, **_k):
        calls.append(1)
        raise AssertionError("expired token must not be sent")

    real_open = gk.urllib.request.urlopen
    gk.urllib.request.urlopen = boom
    old = os.environ.get("GROK_AUTH_PATH")
    try:
        with tempfile.TemporaryDirectory(prefix="ai-hive-grok-auth-") as tmp:
            path = Path(tmp) / "auth.json"
            os.environ["GROK_AUTH_PATH"] = str(path)
            missing = gk.fetch()
            check("grok usage: no login file is no-auth and sends nothing",
                  missing.error == "no-auth" and calls == [], missing)
            path.write_text(_json.dumps({
                "scope": {"key": "secret-token",
                          "expires_at": "2020-01-01T00:00:00Z",
                          "user_id": "u"}
            }), encoding="utf-8")
            expired = gk.fetch()
            check("grok usage: an expired token is expired and sends nothing",
                  expired.error == "expired" and calls == [], expired)
            path.write_text(_json.dumps({
                "scope": {"key": "secret-token",
                          "expires_at": "2099-01-01T00:00:00Z",
                          "user_id": "u"}
            }), encoding="utf-8")

            def fake_open(req, timeout=0):
                calls.append(req.full_url)
                body = {"config": None}
                if "format=credits" in req.full_url:
                    body = weekly
                elif req.full_url.rstrip("/").endswith("/billing"):
                    body = monthly_empty
                elif req.full_url.rstrip("/").endswith("/settings"):
                    body = {"subscription_tier_display": "SuperGrok Lite"}
                raw = _json.dumps(body).encode()

                class _Resp:
                    def read(self):
                        return raw

                    def __enter__(self):
                        return self

                    def __exit__(self, *_a):
                        return False

                return _Resp()

            gk.urllib.request.urlopen = fake_open
            live = gk.fetch()
            check("grok usage: a live read asks the CLI billing proxy and "
                  "names the plan",
                  live.ok and live.plan == "SuperGrok Lite"
                  and live.limit is not None and live.limit.percent == 8.0
                  and any("format=credits" in url for url in calls)
                  and not any("secret-token" in url for url in calls),
                  (live, calls))
    finally:
        gk.urllib.request.urlopen = real_open
        if old is None:
            os.environ.pop("GROK_AUTH_PATH", None)
        else:
            os.environ["GROK_AUTH_PATH"] = old



def test_grok_usage_pills_follow_windows():
    """The Grok pills follow the reported windows: one weekly pill, a
    pay-as-you-go pill only once its own tracker is on, a failed poll keeps
    what is shown, and a closed pill stays off."""
    from PySide6.QtWidgets import QApplication
    from app import grok_usage as gk
    from app.session_store import SessionStore
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    now = time.time()
    p = _grok_payloads(now)
    lite = gk.parse_billing(p["weekly"], p["monthly_empty"],
                            plan="SuperGrok Lite", now=now)
    both = gk.parse_billing(p["weekly"], p["monthly_real"], now=now)

    with tempfile.TemporaryDirectory(prefix="ai-hive-grok-usage-") as tmp:
        win = create_main_window(SessionStore(path=Path(tmp) / "s.json"))
        try:
            win.resize(2400, 900)
            win.show()
            bar = win.top_bar
            first, second = bar.grok_badge, bar.grok_secondary_badge

            def grok_actions():
                return {a.text(): a for a in bar.build_tracker_menu().actions()
                        if a.text().startswith("Grok ")}

            bar.mark_usage_loading()
            check("grok usage: startup shows one generic Grok placeholder",
                  first.isVisible() and not second.isVisible()
                  and list(grok_actions()) == ["Grok usage"])
            grok_actions()["Grok usage"].trigger()
            check("grok usage: switching Grok off before any reading turns "
                  "the unseen second tracker off too",
                  not bar.usage_trackers()["grok_primary"]
                  and not bar.usage_trackers()["grok_secondary"]
                  and not win.usage_poller("grok").wanted())
            grok_actions()["Grok usage"].trigger()
            check("grok usage: switching Grok back on leaves the second "
                  "tracker's own choice alone",
                  bar.usage_trackers()["grok_primary"]
                  and not bar.usage_trackers()["grok_secondary"])
            win._on_grok_usage_ready(lite)
            check("grok usage: a weekly plan shows one weekly pill",
                  first.isVisible() and not second.isVisible()
                  and first._text.startswith("7d Grok 8% used, resets in")
                  and "Grok (SuperGrok Lite)" in first.toolTip()
                  and "Grok Build: 8% used" in first.toolTip()
                  and list(grok_actions()) == ["Grok weekly usage"])
            win._on_grok_usage_ready(both)
            check("grok usage: pay-as-you-go stays hidden until its own "
                  "tracker is on",
                  first.isVisible() and not second.isVisible()
                  and list(grok_actions()) == ["Grok weekly usage",
                                               "Grok pay-as-you-go usage"]
                  and not grok_actions()["Grok pay-as-you-go usage"].isChecked())
            grok_actions()["Grok pay-as-you-go usage"].trigger()
            win._on_grok_usage_ready(both)
            check("grok usage: turning pay-as-you-go on shows its pill",
                  first.isVisible() and second.isVisible()
                  and second._text.startswith("PAYG Grok 6% used"))
            win._on_grok_usage_ready(gk.GrokUsage(error="urlerror"))
            check("grok usage: a failed poll keeps the windows already shown",
                  first.isVisible() and second.isVisible()
                  and first._text.startswith("7d Grok 8% used")
                  and second._text.startswith("PAYG Grok 6% used"))
            second.close_btn.click()
            win._on_grok_usage_ready(both)
            check("grok usage: a closed pay-as-you-go pill stays off",
                  first.isVisible() and not second.isVisible()
                  and not grok_actions()["Grok pay-as-you-go usage"].isChecked())
        finally:
            win.close()
            app.processEvents()


def test_grok_expired_signin_names_the_fix():
    """An expired Grok token is renewed only by a running Grok, never by AI
    Hive, so a click re-reads the same expired file. The pill used to say
    "unreadable, click to refresh" and the click seemed to do nothing
    (reported live). It must name the fix, and keep re-reading the file on
    the 2 s local recheck so the number lands as soon as an agent renews it.
    """
    from PySide6.QtWidgets import QApplication
    from app import grok_usage as gk
    from app import usage_poll as up
    from app.widgets.grok_usage_badge import GrokUsageBadge

    QApplication.instance() or QApplication([])
    clock = [time.time()]
    pill = GrokUsageBadge()
    pill.mark_loading()
    src = up.UsageSource(name="grok", fetch=lambda: None,
                         agent_providers=("grok",), tracker_keys=("grok",))
    poller = up.UsagePoller(src, pills=lambda: [pill], active=lambda: False,
                            wanted=lambda: True, clock=lambda: clock[0])
    poller._running = True              # as start() leaves it, minus the fetch

    poller.deliver(gk.GrokUsage(error="expired"))
    check("grok expired: at launch the pill keeps checking",
          pill._loading and pill._text == "Grok usage, checking...", pill._text)
    check("grok expired: ...and its tooltip says a Grok agent renews it",
          "expired" in pill.toolTip() and "Grok agent" in pill.toolTip(),
          pill.toolTip())
    check("grok expired: the file is re-read in 2 s, not a cadence",
          round(poller.next_poll_at() - clock[0])
          == up.LOCAL_RECHECK_MS // 1000)

    poller._fail.at -= up.STARTUP_PATIENCE_S   # no agent renewed it for 3 min
    poller.deliver(gk.GrokUsage(error="expired"))
    check("grok expired: the pill names the fix, not a click",
          pill._text == "Grok sign-in expired, start a Grok agent to renew",
          pill._text)
    check("grok expired: ...its tooltip explains why a click cannot fix it",
          "Only Grok itself renews" in pill.toolTip()
          and "sign in again" in pill.toolTip(), pill.toolTip())
    check("grok expired: the 2 s recheck keeps going past startup",
          round(poller.next_poll_at() - clock[0])
          == up.LOCAL_RECHECK_MS // 1000)

    poller.deliver(gk.GrokUsage(error="http 500"))
    check("grok expired: any other failure still offers the click",
          pill._text == "Grok usage unreadable, click to refresh", pill._text)

    poller.deliver(gk.GrokUsage(limit=gk.GrokLimit(12.0, clock[0] + 3600,
                                                   "weekly"),
                                fetched_at=clock[0]))
    check("grok expired: a renewed token's reading replaces the pill",
          pill._text.startswith("7d Grok 12% used"), pill._text)

    poller.deliver(gk.GrokUsage(error="expired"))
    check("grok expired: expiring after a reading keeps the number and the "
          "tooltip names the fix",
          pill._text.startswith("7d Grok 12% used")
          and "Start any Grok agent" in pill.toolTip(), pill.toolTip())


def test_grok_expired_token_is_renewed_hourly():
    """With no Grok running, nothing renews an expired Grok token, so the
    pill stayed empty until the user started an agent. The poller's fetch
    now runs `grok models` (stubbed here) once, re-reads the file, and asks
    again at most once an hour. A plain fetch() never launches anything."""
    import json as _json
    from app import grok_usage as gk
    from app.widgets.main_window import usage_sources
    from app.widgets.grok_usage_badge import GrokUsageBadge

    runs = []
    real_runner, real_open = gk._renew_runner, gk.urllib.request.urlopen
    real_state = dict(gk._renew_state)
    old = os.environ.get("GROK_AUTH_PATH")

    def body(expires):
        return _json.dumps({"scope": {"key": "secret-token",
                                      "expires_at": expires,
                                      "user_id": "u"}})

    def fake_open(req, timeout=0):
        raw = _json.dumps({"config": {"creditUsagePercent": 5,
                                      "currentPeriod": {"type": "WEEKLY"}}}
                          ).encode()

        class _Resp:
            def read(self):
                return raw

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        return _Resp()

    try:
        with tempfile.TemporaryDirectory(prefix="ai-hive-grok-renew-") as tmp:
            path = Path(tmp) / "auth.json"
            os.environ["GROK_AUTH_PATH"] = str(path)
            gk.urllib.request.urlopen = fake_open
            gk._renew_state.update(at=0.0, mono=None, ok=None, missed=None)
            path.write_text(body("2020-01-01T00:00:00Z"), encoding="utf-8")

            def renews(timeout):        # what grok does: rewrite its own file
                runs.append(timeout)
                path.write_text(body("2099-01-01T00:00:00Z"), encoding="utf-8")
                return True

            gk._renew_runner = renews
            plain = gk.fetch()
            check("grok renew: a plain fetch never launches grok",
                  plain.error == "expired" and runs == [], (plain, runs))

            gk._renew_runner = lambda timeout: False    # grok not installed
            missing = gk.fetch(renew=True)
            check("grok renew: a grok that cannot start costs no hourly "
                  "cooldown and reports no renewal",
                  missing.error == "expired" and gk._renew_state["mono"] is None
                  and gk.last_renewal() == (0.0, None), gk._renew_state)
            gk._renew_runner = renews
            check("grok renew: ...and it looks for grok again after a minute",
                  gk.fetch(renew=True).error == "expired" and runs == [], runs)
            gk._renew_state["missed"] -= gk.RENEW_MISS_GAP_S + 1
            grok_src = [s for s in usage_sources() if s.name == "grok"][0]
            renewed = grok_src.fetch()
            check("grok renew: the app's poll has grok renew an expired token "
                  "and reads the number",
                  renewed.ok and renewed.limit.percent == 5.0
                  and len(runs) == 1, (renewed, runs))
            check("grok renew: the outcome is recorded as a success",
                  gk.last_renewal()[1] is True, gk.last_renewal())

            path.write_text(body("2020-01-01T00:00:00Z"), encoding="utf-8")
            again = gk.fetch(renew=True)
            check("grok renew: a second expiry within the hour does not "
                  "launch grok again",
                  again.error == "expired" and len(runs) == 1, (again, runs))

            gk._renew_state["mono"] -= gk.RENEW_GAP_S + 1
            gk._renew_runner = lambda timeout: (runs.append(timeout), True)[1]
            failed = gk.fetch(renew=True)
            check("grok renew: an hour later it asks again",
                  len(runs) == 2 and failed.error == "expired", runs)
            check("grok renew: a renewal that left the token expired is a "
                  "failure", gk.last_renewal()[1] is False, gk.last_renewal())
            check("grok renew: the token never reaches the launch",
                  all("secret" not in repr(r) for r in runs), runs)
            os.environ["GROK_AUTH_PATH"] = "rel/grok/auth.json"
            env_path = gk._renew_env()["GROK_AUTH_PATH"]
            os.environ["GROK_AUTH_PATH"] = str(path)
            check("grok renew: a relative auth path reaches grok absolute, "
                  "since grok runs in another folder",
                  Path(env_path).is_absolute()
                  and env_path.replace("\\", "/").endswith("rel/grok/auth.json"),
                  env_path)

            planted = Path(tmp) / "planted"
            planted.mkdir()
            (planted / "grok.exe").write_bytes(b"MZ")
            vetted = Path(tmp) / "vetted"
            vetted.mkdir()
            (vetted / "grok.exe").write_bytes(b"MZ")
            here, old_path = os.getcwd(), os.environ.get("PATH", "")
            os.chdir(planted)
            try:
                os.environ["PATH"] = os.pathsep.join(
                    [".", str(planted), str(vetted)])
                picked = gk._renew_exe()
            finally:
                os.chdir(here)
                os.environ["PATH"] = old_path
            check("grok renew: a grok.exe in the working folder is never run, "
                  "and a real one further down PATH still is",
                  picked and Path(picked).parent == vetted, picked)
            check("grok renew: the suite guards the real renewal launch",
                  getattr(real_runner, "__name__", "") == "renew"
                  and real_runner.__module__ != gk.__name__, real_runner)

            from PySide6.QtWidgets import QApplication
            QApplication.instance() or QApplication([])
            pill = GrokUsageBadge()
            pill.mark_unreadable("expired")
            check("grok renew: the tooltip says the renewal did not work",
                  "without success" in pill.toolTip()
                  and "once an hour" in pill.toolTip(), pill.toolTip())
    finally:
        gk._renew_runner = real_runner
        gk.urllib.request.urlopen = real_open
        gk._renew_state.clear()
        gk._renew_state.update(real_state)
        if old is None:
            os.environ.pop("GROK_AUTH_PATH", None)
        else:
            os.environ["GROK_AUTH_PATH"] = old


def test_usage_pills_show_left():
    """The Options switch "Show usage left" flips every usage pill from
    "21% used" to "79% left", and the ring with it. The red warning still
    keys on the share USED, so 85% used is red in both wordings. The switch
    is a persisted UI preference, default off."""
    import pathlib
    import tempfile
    import time as _time
    from PySide6.QtWidgets import QApplication
    from PySide6.QtGui import QColor
    from app import claude_usage as cu, gemini_usage as gu
    from app import codex_usage as xu
    from app import grok_usage as gk
    from app.session_store import SessionStore
    from app.widgets.ornaments import Palette, PlanUsageBadge
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    reset = _time.time() + 4800

    check("usage-left: pct_text words used and left so they add up to 100",
          (cu.pct_text(21.4), cu.pct_text(21.4, left=True),
           cu.pct_text(120.0, left=True))
          == ("21% used", "79% left", "0% left"))
    climit = cu.Limit("five_hour", "Session (5h)", "5h", 21.0, reset)
    glimit = gu.GeminiLimit("five_hour", "5-hour", "5h", 18.0, reset)
    xlimit = xu.CodexLimit(30.0, reset)
    glimit_grok = gk.GrokLimit(8.0, reset, "weekly")
    check("usage-left: every provider's formatter takes the flag",
          cu.format_limit(climit, left=True).startswith("Claude 79% left, ")
          and gu.format_limit(glimit, left=True).startswith("Gemini 82% left, ")
          and xu.format_limit(xlimit, left=True).startswith("GPT 70% left, ")
          and gk.format_limit(glimit_grok, left=True).startswith(
              "7d Grok 92% left, "),
          (cu.format_limit(climit, left=True),
           gu.format_limit(glimit, left=True),
           xu.format_limit(xlimit, left=True),
           gk.format_limit(glimit_grok, left=True)))
    check("usage-left: the default wording is unchanged",
          cu.format_limit(climit).startswith("Claude 21% used, "))
    spent = cu.Limit("five_hour", "Session (5h)", "5h", 100.0, reset)
    check("usage-left: a spent window still says limit reached",
          cu.format_limit(spent, left=True).startswith("limit reached"))

    b = PlanUsageBadge(window="five_hour")
    b.set_usage(cu.Usage(limits=(climit,)))
    used_ring = b._ring_percent()
    b.set_show_left(True)
    check("usage-left: the pill rewords itself and its ring shows what is left",
          b._text.startswith("5h Claude 79% left, ")
          and used_ring == 21.0 and b._ring_percent() == 79.0,
          (b._text, used_ring, b._ring_percent()))
    check("usage-left: the tooltip uses the same wording",
          "79% left" in b.toolTip() and "% used" not in b.toolTip(),
          b.toolTip())
    hot = PlanUsageBadge(window="five_hour")
    hot.set_show_left(True)
    hot.set_usage(cu.Usage(limits=(cu.Limit("five_hour", "Session (5h)",
                                             "5h", 85.0, reset),)))
    check("usage-left: 85% used (15% left) is still red",
          hot._text.startswith("5h Claude 15% left")
          and hot._color().name() == QColor(Palette.RED).name(),
          (hot._text, hot._color().name()))
    for w in (b, hot):
        w.deleteLater()

    tmp = pathlib.Path(tempfile.mkdtemp(prefix="ai-hive-usage-left-"))
    store = SessionStore(path=tmp / "s.json")
    win = create_main_window(store)
    bar = win.top_bar
    check("usage-left: the switch defaults to off",
          not win._usage_left and not bar.usage_left_btn.isChecked())
    bar.usage_badge.set_usage(cu.Usage(limits=(climit,)))
    emitted = []
    bar.usageLeftToggled.connect(emitted.append)
    win._save_timer.stop()
    bar.usage_left_btn.click()
    check("usage-left: a click emits True, rewords every pill and saves",
          emitted == [True] and win._usage_left
          and all(p._show_left for p in bar._usage_pills.values())
          and "79% left" in bar.usage_badge._text
          and win._save_timer.isActive(),
          (emitted, bar.usage_badge._text))
    check("usage-left: the preference is persisted under ui",
          win._session_payload()["ui"].get("usage_left") is True)
    win._save_session()
    win.close()
    app.processEvents()
    win2 = create_main_window(store)
    check("usage-left: a reopened window restores the switch and the pills",
          win2._usage_left and win2.top_bar.usage_left_btn.isChecked()
          and all(p._show_left for p in win2.top_bar._usage_pills.values()))
    win2._restore_ui_state({"ui": {}})
    check("usage-left: a session that predates the feature defaults it off",
          not win2._usage_left
          and not win2.top_bar.usage_badge._show_left)
    win2.close()
    app.processEvents()


def test_usage_pills_compact():
    """Options > "Compact usage pills" turns every usage pill into a short
    capsule: the percent inside the ring, the window and the countdown
    beside it, the provider told by colour alone (so even a loading or
    can't-read capsule keeps its provider's ink). The tooltip keeps the full
    line. A persisted UI preference, default off."""
    import pathlib
    import tempfile
    import time as _time
    from PySide6.QtWidgets import QApplication
    from PySide6.QtGui import QColor
    from app import claude_usage as cu, codex_usage as xu, ui_theme
    from app.session_store import SessionStore
    from app.widgets.ornaments import Palette, PlanUsageBadge
    from app.widgets.codex_usage_badge import CodexUsageBadge
    from app.widgets.grok_usage_badge import GrokUsageBadge
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    now = _time.time()
    climit = cu.Limit("five_hour", "Session (5h)", "5h", 34.0, now + 18 * 60 + 30)

    b = PlanUsageBadge(window="five_hour")
    b.set_usage(cu.Usage(limits=(climit,), fetched_at=now))
    full_w = b.width()
    b.set_compact(True)
    check("usage-compact: the line is window + countdown, percent in the ring",
          b._text == "5h 18m" and b._c_num == "34"
          and (b._c_label, b._c_value) == ("5h", "18m"), (b._text, b._c_num))
    check("usage-compact: the pill is far narrower than the sentence",
          b.width() * 2 < full_w, (b.width(), full_w))
    check("usage-compact: the width is still the one formula over the text",
          b.width() == b._measure_width(b._text), (b.width(),
                                                    b._measure_width(b._text)))
    check("usage-compact: the tooltip keeps the full wording",
          "34% used" in b.toolTip() and "resets in" in b.toolTip(),
          b.toolTip())
    import math as _math
    from PySide6.QtGui import QFontMetrics
    sizes, misfits = {}, []
    inner_r = (b._C_RING - b._RING_PEN) / 2.0
    for n in ("1", "8", "28", "99", "100"):
        f = b._ring_number_font(n, b._C_RING)
        sizes[n] = f.pixelSize()
        box = QFontMetrics(f, b).tightBoundingRect(n)
        # every corner of the digits' box stays inside the stroke
        if _math.hypot(box.width() / 2.0, box.height() / 2.0) > inner_r:
            misfits.append((n, f.pixelSize(), box.width(), box.height()))
    check("usage-compact: the ring's number is big, and fits inside the ring",
          sizes["1"] >= 11 and sizes["28"] >= 10 and sizes["99"] >= 10
          and sizes["100"] >= b._C_NUM_MIN_PX and not misfits,
          (sizes, misfits))
    b.set_show_left(True)
    check("usage-compact: Show usage left flips the ring's number",
          b._c_num == "66" and b._text == "5h 18m", (b._c_num, b._text))
    b.set_show_left(False)
    repainted = []
    orig_update = b.update
    b.update = lambda *a: repainted.append(1)
    b.set_usage(cu.Usage(limits=(cu.Limit("five_hour", "Session (5h)", "5h",
                                          35.0, climit.resets_at),),
                         fetched_at=now))
    b.update = orig_update
    check("usage-compact: a percent move under an unchanged line repaints",
          b._c_num == "35" and b._text == "5h 18m" and repainted,
          (b._c_num, b._text, repainted))
    check("usage-compact: the X sits inside the right cap",
          b.close_btn.x() + b._CLOSE_W <= b.width() - b._C_PAD_R + 1
          and b.close_btn.x() > 0, (b.close_btn.x(), b.width()))
    b.set_compact(False)
    check("usage-compact: switching back restores the sentence and its width",
          b._text.startswith("5h Claude 35% used, resets in ")
          and b.width() == b._measure_width(b._text)
          and b.width() >= full_w - 2, (b._text, b.width(), full_w))

    week = PlanUsageBadge(window="weekly")
    week.set_compact(True)
    week.set_usage(cu.Usage(limits=(cu.Limit("seven_day", "Weekly", "7d",
                                             100.0, now + 86400 * 2 + 3700),),
                            fetched_at=now))
    check("usage-compact: a long countdown drops its minutes, a spent "
          "window reads 100 in a red ring",
          week._text == "7d 2d1h" and week._c_num == "100"
          and week._color().name() == QColor(Palette.RED).name(),
          (week._text, week._c_num))
    near = PlanUsageBadge(window="weekly")
    near.set_compact(True)
    near.set_usage(cu.Usage(limits=(cu.Limit("seven_day", "Weekly", "7d",
                                             99.8, now + 86400 * 2 + 3700),),
                            fetched_at=now))
    used_num = near._c_num
    near.set_show_left(True)
    check("usage-compact: 99.8% is not rounded onto a spent window",
          used_num == "99" and near._c_num == "1", (used_num, near._c_num))
    near.set_show_left(False)
    near.set_usage(cu.Usage(limits=(cu.Limit("seven_day", "Weekly", "7d",
                                             84.9, now + 86400 * 2 + 3700),),
                            fetched_at=now))
    hits = []
    near.update = lambda *a: hits.append(1)
    near.set_usage(cu.Usage(limits=(cu.Limit("seven_day", "Weekly", "7d",
                                             85.1, now + 86400 * 2 + 3700),),
                            fetched_at=now))
    del near.update
    check("usage-compact: crossing into red under the same number repaints",
          near._c_num == "85" and hits, (near._c_num, hits))
    soon = PlanUsageBadge(window="weekly")
    soon.set_compact(True)
    soon.set_usage(cu.Usage(limits=(cu.Limit("seven_day", "Weekly", "7d",
                                             10.0, now + 3 * 3600 + 600),),
                            fetched_at=now))
    check("usage-compact: under ten hours the minutes come back",
          soon._text == "7d 3h09m" or soon._text == "7d 3h10m", soon._text)

    loading = PlanUsageBadge(window="weekly")
    loading.set_compact(True)
    loading.mark_loading()
    ink = ui_theme.usage_pill_ink("claude")
    check("usage-compact: loading names its window and keeps the Claude ink",
          loading._text == "7d …" and loading._c_num == ""
          and (not ink or loading._color().name() == QColor(ink).name()),
          (loading._text, loading._color().name(), ink))
    gpt = CodexUsageBadge()
    gpt.set_compact(True)
    gpt.mark_unreadable("boom")
    grok = GrokUsageBadge(secondary=True)
    grok.set_compact(True)
    grok.mark_loading()
    check("usage-compact: a pill with no window names its provider",
          gpt._text == "GPT" and grok._text == "Grok …",
          (gpt._text, grok._text))
    from app import muse_usage as mu
    from app.widgets.muse_usage_badge import MuseUsageBadge
    muse = MuseUsageBadge()
    muse.set_compact(True)
    muse.set_usage(mu.MuseUsage(limit=mu.MuseLimit(
        percent=8.0, resets_at=now + 80 * 60, kind="window"), fetched_at=now))
    check("usage-compact: Muse's rolling window, which has no length "
          "label, still names its provider",
          muse._text.startswith("Muse 1h") and muse._c_num == "8",
          muse._text)
    gpt.set_usage(xu.CodexUsage(limit=xu.CodexLimit(51.0, now + 86 * 60,
                                                    5 * 3600),
                                fetched_at=now))
    check("usage-compact: a GPT reading uses its window label",
          gpt._text.startswith("5h 1h2") and gpt._c_num == "51", gpt._text)
    full = PlanUsageBadge(window="five_hour")
    full.mark_loading()
    check("usage-compact: the full pill still greys while loading",
          full._color().name() == QColor(Palette.TEXT_DIM).name())
    for w in (b, week, near, soon, loading, gpt, grok, full):
        w.grab()      # paints both modes' code paths without raising
        w.deleteLater()

    tmp = pathlib.Path(tempfile.mkdtemp(prefix="ai-hive-usage-compact-"))
    store = SessionStore(path=tmp / "s.json")
    win = create_main_window(store)
    bar = win.top_bar
    check("usage-compact: the switch defaults to off",
          not win._usage_compact and not bar.usage_compact_btn.isChecked()
          and not any(p._compact for p in bar._usage_pills.values()))
    emitted = []
    bar.usageCompactToggled.connect(emitted.append)
    win._save_timer.stop()
    bar.usage_compact_btn.click()
    check("usage-compact: a click emits True, compacts every pill and saves",
          emitted == [True] and win._usage_compact
          and all(p._compact for p in bar._usage_pills.values())
          and win._save_timer.isActive(), emitted)
    check("usage-compact: the preference is persisted under ui",
          win._session_payload()["ui"].get("usage_compact") is True)
    win._save_session()
    win.close()
    app.processEvents()
    win2 = create_main_window(store)
    check("usage-compact: a reopened window restores the switch and the pills",
          win2._usage_compact and win2.top_bar.usage_compact_btn.isChecked()
          and all(p._compact for p in win2.top_bar._usage_pills.values()))
    win2._restore_ui_state({"ui": {}})
    check("usage-compact: a session that predates the feature defaults it off",
          not win2._usage_compact
          and not win2.top_bar.usage_badge._compact)
    win2.close()
    app.processEvents()


def _write_jsonl(path, records):
    import json as _json
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(_json.dumps(rec) + "\n")


def test_token_history_reads_claude_and_codex():
    """Token usage counts each Claude reply once (its blocks share a
    message id), splits cache writes by their lifetime, skips the synthetic
    model, steps Codex's running totals (a repeated event adds nothing),
    prices known models and reports the rest as unpriced."""
    from app import token_usage as tu

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-token-usage-"))
    now = time.time()
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now - 3600)) + "Z"
    old = time.strftime("%Y-%m-%dT%H:%M:%S",
                        time.gmtime(now - 40 * 86400)) + "Z"
    usage = {"input_tokens": 10, "cache_creation_input_tokens": 1000,
             "cache_read_input_tokens": 100_000, "output_tokens": 50,
             "cache_creation": {"ephemeral_1h_input_tokens": 1000,
                                "ephemeral_5m_input_tokens": 0},
             "output_tokens_details": {"thinking_tokens": 20}}
    first = dict(usage, output_tokens=5)
    claude = tmp / "claude" / "proj" / "s.jsonl"
    _write_jsonl(claude, [
        # two blocks of one reply: the last one's output count is final
        {"type": "assistant", "timestamp": stamp, "requestId": "r1",
         "effort": "high", "message": {"id": "m1", "model": "claude-opus-5-5",
                                       "usage": first}},
        {"type": "assistant", "timestamp": stamp, "requestId": "r1",
         "effort": "high", "message": {"id": "m1", "model": "claude-opus-5-5",
                                       "usage": usage}},
        {"type": "assistant", "timestamp": stamp, "message": {
            "id": "m2", "model": "<synthetic>", "usage": usage}},
        {"type": "assistant", "timestamp": stamp, "requestId": "r3",
         "message": {"id": "m3", "model": "claude-future-9",
                     "usage": usage}},
        {"type": "assistant", "timestamp": old, "requestId": "r4",
         "message": {"id": "m4", "model": "claude-opus-5-5", "usage": usage}},
        {"type": "user", "timestamp": stamp, "message": {"content": "hi"}},
        "not json at all",
    ])
    # forks of that conversation start with a copy of reply m1, one of
    # them only its early block, in front of the original in either order
    for name, part in (("a-fork.jsonl", first), ("z-fork.jsonl", usage)):
        _write_jsonl(tmp / "claude" / "proj" / name, [
            {"type": "assistant", "timestamp": stamp, "requestId": "r1",
             "effort": "high", "message": {"id": "m1",
                                           "model": "claude-opus-5-5",
                                           "usage": part}},
        ])
    codex_dir = tmp / "codex" / "sessions"

    def count(total, last):
        keys = ("input_tokens", "cached_input_tokens", "output_tokens",
                "reasoning_output_tokens")
        return {"timestamp": stamp, "type": "event_msg", "payload": {
            "type": "token_count", "info": {
                "total_token_usage": dict(zip(keys, total)),
                "last_token_usage": dict(zip(keys, last))}}}
    rollout = [
        {"timestamp": stamp, "type": "turn_context",
         "payload": {"model": "gpt-6.2-sol", "effort": "medium"}},
        count((1000, 400, 100, 30), (1000, 400, 100, 30)),
        count((1000, 400, 100, 30), (1000, 400, 100, 30)),   # repeated
        count((3000, 1400, 150, 30), (2000, 1000, 50, 0)),
    ]
    _write_jsonl(codex_dir / "2026" / "r.jsonl", rollout)
    # a rollout that copies the events it was forked from, then goes on
    _write_jsonl(codex_dir / "2026" / "fork.jsonl", rollout + [
        {"timestamp": "2099-01-01T00:00:00Z", "type": "turn_context",
         "payload": {"model": "gpt-6.2-sol", "effort": "medium"}},
        dict(count((3100, 1400, 160, 30), (100, 0, 10, 0)),
             timestamp="2099-01-01T00:00:00Z"),
    ])
    hist = tu.read_history(30, now=now, claude_dir=str(tmp / "claude"),
                           codex_dirs=(str(codex_dir),))
    opus = hist.by("model", "claude").get(("claude", "claude-opus-5-5"))
    check("tokens: a Claude reply counts once, in its fork too, with its "
          "final output",
          opus is not None and opus.turns == 1 and opus.output == 50
          and opus.cache_read == 100_000 and opus.cache_write == 1000
          and opus.reasoning == 20)
    # 10 x $4 + 1000 x $8 (1 hour write) + 100000 x $0.20 + 50 x $20, per M
    want = (10 * 4 + 1000 * 8 + 100_000 * 0.20 + 50 * 20) / 1e6
    check("tokens: Claude priced with the 1 hour cache write",
          abs(opus.cost - want) < 1e-9, (opus.cost, want))
    check("tokens: the synthetic model is not a model",
          not any(m == "<synthetic>" for (_p, m) in hist.by("model")))
    future = hist.by("model").get(("claude", "claude-future-9"))
    check("tokens: an unknown model is counted, unpriced",
          future is not None and future.cost == 0
          and future.unpriced == future.tokens > 0)
    check("tokens: a record before the period is left out",
          hist.total("claude").turns == 2)
    gpt = hist.by("model", "openai").get(("openai", "gpt-6.2-sol"))
    check("tokens: Codex steps its running totals, repeats add nothing, "
          "a fork's copies count once, a future stamp not at all",
          gpt is not None and gpt.turns == 2 and gpt.input == 1600
          and gpt.cache_read == 1400 and gpt.output == 150)
    want = (1600 * 2 + 1400 * 0.10 + 150 * 10) / 1e6
    check("tokens: Codex priced with its cached input rate",
          abs(gpt.cost - want) < 1e-9, (gpt.cost, want))
    check("tokens: effort is kept per provider",
          ("openai", "medium") in hist.by("effort")
          and ("claude", "high") in hist.by("effort"))
    from datetime import date, timedelta
    span = tu.period_days(10, now)
    check("tokens: the period counts dates, one per day",
          len(span) == 10 and len(set(span)) == 10
          and all(date.fromisoformat(b) - date.fromisoformat(a)
                  == timedelta(days=1) for a, b in zip(span, span[1:])))
    check("tokens: the period is its days, today last",
          len(hist.days) in (30, 31)
          and hist.days[-1] == time.strftime("%Y-%m-%d"))
    reads = []
    real_reader = tu.read_claude_file
    tu.read_claude_file = lambda path: (reads.append(path),
                                        real_reader(path))[1]
    try:
        again = tu.read_history(30, now=now, claude_dir=str(tmp / "claude"),
                                codex_dirs=(str(codex_dir),))
    finally:
        tu.read_claude_file = real_reader
    check("tokens: an unchanged file is not read again",
          reads == [] and again.total().tokens == hist.total().tokens, reads)
    gone = str(tmp / "claude" / "proj" / "gone.jsonl")
    tu._FILE_CACHE[gone] = (0, 0, {})
    tu.read_history(30, now=now, claude_dir=str(tmp / "claude"),
                    codex_dirs=(str(codex_dir),))
    held = str(claude)
    tu._FILE_CACHE.pop(held, None)
    check("tokens: a transcript that could not be opened is not cached",
          tu._read_cached(held, lambda p: None) is None
          and held not in tu._FILE_CACHE)
    def broken(path):
        raise OSError("the cloud file went away mid-read")
    check("tokens: a transcript failing mid-read is skipped, not cached",
          tu._read_cached(held, broken) is None
          and held not in tu._FILE_CACHE)
    real_reader = tu.read_claude_file
    tu.read_claude_file = broken
    try:
        partial = tu.read_history(30, now=now, claude_dir=str(tmp / "claude"),
                                  codex_dirs=(str(codex_dir),))
    finally:
        tu.read_claude_file = real_reader
    from app.widgets.usage_history_dialog import UsageHistoryDialog
    check("tokens: unreadable transcripts make the totals say partial",
          partial.unreadable >= 1 and partial.total("openai").turns == 2
          and "partial" in UsageHistoryDialog._read_text(partial))
    tu._read_cached(held, tu.read_claude_file)
    check("tokens: a transcript gone from disk leaves the cache",
          gone not in tu._FILE_CACHE and str(claude) in tu._FILE_CACHE)
    check("tokens: model ids lose their date and context suffix",
          tu.price_key("claude-haiku-4-5-20251001") == "claude-haiku-4-5"
          and tu.price_key("claude-opus-5-5[1m]") == "claude-opus-5-5"
          and tu.price_key("openai/gpt-6.2-sol") == "gpt-6.2-sol"
          and tu.price_key("gpt-5.4-2026-03-05") == "gpt-5.4")
    bad = tmp / "bad" / "b.jsonl"
    _write_jsonl(bad, [{"type": "assistant", "timestamp": stamp,
                        "requestId": ["x"], "message": {
                            "id": {"no": 1}, "model": "claude-opus-5-5",
                            "usage": usage}}] * 2)
    odd = tu.read_history(30, now=now, claude_dir=str(tmp / "bad"),
                          codex_dirs=())
    check("tokens: a record with odd ids neither raises nor merges",
          odd.total().turns == 2)
    check("tokens: number formats",
          tu.format_tokens(48_000_000_000) == "48B"
          and tu.format_tokens(1_270_000_000) == "1.27B"
          and tu.format_tokens(162_000) == "162K"
          and tu.format_tokens(100_000) == "100K"
          and tu.format_tokens(900_000) == "900K"
          and tu.format_cost(41615.03) == "$41,615.03"
          and tu.format_cost(0.001) == "<$0.01")


def test_token_usage_window():
    """The Token usage window shows the period's cost, a bar per day, the
    breakdowns, and follows its provider, period and mode picks."""
    from PySide6.QtWidgets import QApplication
    from app import token_usage as tu
    from app.widgets.usage_history_dialog import DailyChart, UsageHistoryDialog

    app = QApplication.instance() or QApplication([])
    now = time.time()
    asked = []

    def reader(days, now=None):
        asked.append(days)
        hist = tu.History(days=tu.period_days(days, now))
        today = hist.days[-1]
        a = tu.Cell(input=100, cache_read=900, output=50, turns=3, cost=2.0)
        b = tu.Cell(input=10, output=5, turns=1, cost=0.5)
        hist.cells[(today, "claude", "claude-opus-5-5", "high")] = a
        hist.cells[(hist.days[0], "openai", "gpt-6.2-sol", "medium")] = b
        return hist

    dlg = UsageHistoryDialog("claude", None, reader=reader, clock=lambda: now)
    check("usage window: says it is gathering the numbers while it reads",
          dlg.is_waiting()
          and dlg.loading.title.text() == "Gathering your token usage..."
          and not dlg.loading.bar.isHidden())
    deadline = time.monotonic() + 10
    while dlg._job is not None and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    check("usage window: the figures replace the notice once read",
          not dlg.is_waiting())
    check("usage window: opens on the picked provider and 30 days",
          dlg.provider == "claude" and asked == [30]
          and dlg.cost.text() == "$2.00*")
    check("usage window: the breakdown lists that provider's models",
          dlg.table.rowCount() == 1
          and dlg.table.item(0, 0).text() == "claude-opus-5-5")
    dlg.set_provider(None)
    check("usage window: all providers add up",
          dlg.cost.text() == "$2.50*" and dlg.table.rowCount() == 2
          and dlg.chart.series == ["claude", "openai"])
    dlg.set_breakdown("effort")
    check("usage window: by effort names the provider",
          dlg.table.item(0, 0).text() == "Claude Code, high")
    dlg.set_breakdown("day")
    check("usage window: by day, newest first",
          dlg.table.rowCount() == 2 and dlg.table.item(0, 1).text() == "$2.00")
    dlg.set_mode("tokens")
    today = dlg.history().days[-1]
    check("usage window: the chart switches to tokens",
          dlg.chart.values[today]["claude"] == 1050)
    dlg.set_days(7)
    while dlg._job is not None and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    check("usage window: a new period is read once",
          asked == [30, 7] and len(dlg.history().days) in (7, 8))
    dlg.set_days(30)
    check("usage window: a period read before is kept", asked == [30, 7]
          and dlg.status.text().startswith("Read "))
    slow = []
    dlg._reader = lambda days, now=None: slow.append(days) or time.sleep(0.3) \
        or reader(days, now)
    dlg.set_days(90)
    check("usage window: a new period clears the old figures while it reads",
          dlg.cost.text() == "..." and dlg.table.rowCount() == 0
          and "Reading" in dlg.quality.text() and dlg.is_waiting())
    while dlg._job is not None and time.monotonic() < deadline + 10:
        app.processEvents()
        time.sleep(0.01)
    check("usage window: then shows the new period",
          dlg.cost.text() == "$2.50*" and not dlg.is_waiting())

    def broken(days, now=None):
        raise OSError("locked")
    dlg._reader = broken
    dlg.load(force=True)
    while dlg._job is not None and time.monotonic() < deadline + 15:
        app.processEvents()
        time.sleep(0.01)
    check("usage window: a failed read says so instead of showing zeros",
          dlg.is_waiting() and dlg.loading.bar.isHidden()
          and dlg.loading.title.text() == "Could not read the transcripts"
          and "OSError" in dlg.loading.detail.text())
    dlg._reader = reader
    dlg.load(force=True)
    check("usage window: Refresh after a failure says it is reading again",
          dlg.is_waiting() and not dlg.loading.bar.isHidden()
          and dlg.loading.title.text() == "Gathering your token usage...")
    while dlg._job is not None and time.monotonic() < deadline + 20:
        app.processEvents()
        time.sleep(0.01)
    calls = []

    def counted(days, now=None):
        calls.append(days)
        time.sleep(0.2)
        return reader(days, now)
    dlg._reader = counted
    dlg.load(force=True)
    dlg.set_days(30)
    dlg.set_days(90)
    check("usage window: a period picked again while it reads is read once",
          calls.count(90) <= 1)
    while dlg._job is not None and time.monotonic() < deadline + 20:
        app.processEvents()
        time.sleep(0.01)
    hist = tu.History(days=["2026-12-09"])
    hist.cells[("2026-12-09", "claude", "claude-haiku-4-5", "")] = tu.Cell(
        input=1, cost=1.0, turns=1)
    hist.cells[("2026-12-09", "claude", "claude-haiku-4-5-20251001",
                "")] = tu.Cell(input=2, cost=2.0, turns=1)
    dlg.histories[dlg.days] = hist
    dlg.set_breakdown("model")
    check("usage window: a dated id and its bare id are one row",
          dlg.table.rowCount() == 1 and dlg.table.item(0, 1).text() == "$3.00")
    hist = tu.History(days=["2026-12-09"])
    hist.cells[("2026-12-09", "claude", "claude-opus-5-5", "")] = tu.Cell(
        turns=1)
    dlg.histories[dlg.days] = hist
    dlg.set_breakdown("model")
    check("usage window: a priced model with no tokens costs $0.00",
          dlg.table.rowCount() == 1 and dlg.table.item(0, 1).text() == "$0.00")
    chart = DailyChart()
    chart.mode = "cost"
    ticks = DailyChart.ticks(0.004)
    ticks6 = DailyChart.ticks(6.2)
    check("usage window: a $2.50 step keeps its cents",
          [chart._fmt_tick(v, ticks6[1] - ticks6[0]) for v in ticks6]
          == ["$0.00", "$2.50", "$5.00", "$7.50"])
    check("usage window: sub-cent grid labels stay distinct",
          len({chart._fmt_tick(v, ticks[1] - ticks[0]) for v in ticks})
          == len(ticks))
    dlg.resize(980, 860)
    dlg.show()
    app.processEvents()
    dlg.grab()      # paints without raising
    check("usage window: grid values are round",
          DailyChart.ticks(93.4) == [0, 50, 100]
          and DailyChart.ticks(9200) == [0, 5000, 10000]
          and DailyChart.ticks(0) == [0.0, 1.0])
    dlg.close()
    app.processEvents()


def _cache_turn(at, model="claude-opus-5-6", ident="m1", long=900, short=0,
                read=277_000, side=False):
    """An assistant record sent at epoch `at`, with its cache usage."""
    from datetime import datetime, timezone
    stamp = datetime.fromtimestamp(at, timezone.utc).isoformat()
    return {"type": "assistant", "isSidechain": side,
            "timestamp": stamp.replace("+00:00", "Z"),
            "message": {"id": ident, "model": model, "role": "assistant",
                        "usage": {"input_tokens": 100,
                                  "cache_creation_input_tokens": long + short,
                                  "cache_read_input_tokens": read,
                                  "output_tokens": 300,
                                  "cache_creation": {
                                      "ephemeral_1h_input_tokens": long,
                                      "ephemeral_5m_input_tokens": short}}}}


def test_prompt_cache_reading():
    """What a transcript says about the prompt cache: when the last main
    turn was sent, the lifetime it asked for, and what loses it early."""
    import json as _json
    import time as _time
    from app import prompt_cache as pc, transcripts

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-cache-"))
    now = float(int(_time.time()))

    def read(name, *recs):
        p = tmp / name
        p.write_text("\n".join(_json.dumps(r) for r in recs) + "\n",
                     encoding="utf-8")
        transcripts._read_latest_token_usage(str(p))
        return transcripts._USAGE_CACHE[str(p)][4]

    r = read("plain.jsonl", _cache_turn(now - 600, ident="a"),
             _cache_turn(now - 300, ident="b"),
             _cache_turn(now - 200, ident="b"),
             _cache_turn(now - 10, ident="s", side=True))
    check("cache: read from the last main turn's first record, never a "
          "sidechain's", r == pc.CacheReading(now - 300, 3600, "Opus 5.6",
                                              False), r)
    check("cache: a turn within the hour is cached",
          pc.reason(r, now, "Opus 5.6") == pc.FRESH)
    check("cache: it runs out one hour after the turn",
          pc.reason(r, now + 3299, "Opus 5.6") == pc.FRESH
          and pc.reason(r, now + 3300, "Opus 5.6") == pc.EXPIRED)
    r5 = read("short.jsonl", _cache_turn(now, long=0, short=900))
    check("cache: a 5 minute turn runs out after 5 minutes",
          r5.ttl == 300 and pc.reason(r5, now + 299) == pc.FRESH
          and pc.reason(r5, now + 300) == pc.EXPIRED, r5)
    kept = read("kept.jsonl", _cache_turn(now - 60, ident="a"),
                _cache_turn(now, ident="b", long=0))
    check("cache: a turn that only read the cache renews the same lifetime",
          kept.at == now and kept.ttl == 3600, kept)
    check("cache: a turn that reports no caching says nothing",
          read("none.jsonl", _cache_turn(now, long=0, read=0)) is None
          and pc.reason(None, now) == "" and pc.state("") == "")
    boundary = {"type": "system", "subtype": "compact_boundary",
                "compactMetadata": {"postTokens": 9000}}
    check("cache: a compaction loses it",
          pc.reason(read("comp.jsonl", _cache_turn(now), boundary), now)
          == pc.COMPACTED)
    check("cache: ...until the next turn",
          pc.reason(read("comp2.jsonl", _cache_turn(now - 60, ident="a"),
                         boundary, _cache_turn(now, ident="b")), now)
          == pc.FRESH)
    check("cache: another model has its own",
          pc.reason(r, now, "Sonnet 5.6") == pc.MODEL
          and pc.reason(r, now, "Sonnet") == pc.MODEL)
    same = ["Opus 5.6", "Opus 5.6 (1M)", "Opus", "Opus Plan", "Default", ""]
    check("cache: the same model under another name, or one that can't be "
          "told, does not lose it",
          [m for m in same if pc.reason(r, now, m) != pc.FRESH] == [])

    pick = {"type": "user", "timestamp": _cache_turn(now)["timestamp"],
            "message": {"role": "user", "content":
                        "<local-command-stdout>Set model to `Sonnet 5.6`"
                        "</local-command-stdout>"}}
    picked = read("pick.jsonl", _cache_turn(now - 60), pick)
    check("cache: a /model pick since the last turn is read with its time",
          (picked.model, picked.pick, picked.pick_at)
          == ("Opus 5.6", "Sonnet 5.6", now), picked)
    check("cache: ...and dropped by the next turn",
          read("pick2.jsonl", _cache_turn(now - 60, ident="a"), pick,
               _cache_turn(now, ident="b")).pick == "")

    late = now - 300 + 4 * 3600 + 20 * 60
    tip = pc.tip(pc.EXPIRED, r, late, 278_300)
    check("cache: the expired tooltip says how long ago and how much",
          "4h 20m ago" in tip and "1 hour" in tip and "278K tokens" in tip,
          tip)
    check("cache: the cached tooltip says what is left",
          "Expires in about 55 min" in pc.tip(pc.FRESH, r, now, 278_300),
          pc.tip(pc.FRESH, r, now, 278_300))
    check("cache: every reason has a tooltip that starts with the state",
          pc.tip(pc.FRESH, r, now, 1).startswith("Cached:")
          and all(pc.tip(w, r, late, 1).startswith("Not cached:")
                  for w in (pc.EXPIRED, pc.COMPACTED, pc.MODEL, pc.LOGIN)))


def test_prompt_cache_mark():
    """The card's cache icon: shown beside the context badge on a Claude card
    only, turned over by the clock and by a move to another account, with its
    own Options switch that survives a reopen."""
    import time as _time
    from PySide6.QtWidgets import QApplication
    from app import prompt_cache as pc, transcripts
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from app.terminal_agent import TerminalAgent
    from app.widgets.main_window import TopBar
    from app.widgets.terminal_card import TerminalCard
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)
    now = _time.time()
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-cachemark-"))
    try:
        agent = TerminalAgent(build_spec(AgentKind.CLAUDE, "Cache",
                                         cwd=SCRATCH_CWD))
        card = TerminalCard(agent)
        card.resize(700, 300)
        card.show()
        mark = card.cache_mark
        reading = pc.CacheReading(now - 60, 3600, "Opus 5.6", False)
        agent.set_cache_reading(reading)
        check("cache icon: never without the context badge",
              mark.isHidden() and mark.toolTip() == "")
        agent.set_token_usage(278_300, 1_000_000)
        pump(20)
        check("cache icon: a cached conversation shows the plain box",
              mark.isVisible() and mark.state() == pc.CACHED
              and mark.toolTip().startswith("Cached:"), mark.state())
        check("cache icon: it sits between the badge and the close button",
              card.token_label.geometry().right() < mark.x()
              and mark.geometry().right() < card.btn_close.x())
        cached_img = mark.grab().toImage()

        seen = []
        agent.cache_changed.connect(seen.append)
        real_time = _time.time
        try:
            _time.time = lambda: now + 3600
            agent.refresh_cache_state()
            agent.refresh_cache_state()
            check("cache icon: the clock alone turns it over, once",
                  seen == [pc.UNCACHED] and mark.state() == pc.UNCACHED, seen)
            check("cache icon: uncached looks different",
                  mark.grab().toImage() != cached_img)
            _time.time = lambda: now + 3 * 3600
            mark.refresh_tip()       # what the pointer arriving does
            check("cache icon: the tooltip is as of the hover",
                  "3h 1m ago" in mark.toolTip(), mark.toolTip())
        finally:
            _time.time = real_time
        agent.refresh_cache_state()
        # the switch sets the account, then restarts. A turn that ended just
        # before it is read only now, and still ran on the old account
        agent.spec.account = "other"
        agent.set_cache_reading(reading._replace(at=now - 30))
        check("cache icon: it is lost before the restart too",
              mark.state() == pc.UNCACHED)
        agent._session_started = now - 10
        agent._launch_login = "other"
        agent.set_cache_reading(reading._replace(at=now - 20))
        check("cache icon: a move to another account loses the cache",
              mark.state() == pc.UNCACHED and "account" in mark.toolTip(),
              mark.toolTip())
        agent.set_cache_reading(reading._replace(at=now))
        check("cache icon: a turn on that account brings it back",
              mark.state() == pc.CACHED)

        # Opus by /model, then reopened, which passes the card's own model
        agent._session_started = now + 1
        agent.spec.model = "sonnet"
        agent.refresh_cache_state()
        check("cache icon: a relaunch on another model loses the cache",
              mark.state() == pc.UNCACHED and "Opus 5.6" in mark.toolTip(),
              mark.toolTip())
        agent.spec.model = "opus"
        agent.set_cache_reading(reading._replace(
            at=now, pick="Sonnet 5.6", pick_at=now + 0.5))
        check("cache icon: a /model pick from before the relaunch is over",
              mark.state() == pc.CACHED, mark.toolTip())
        agent.set_cache_reading(reading._replace(
            at=now, pick="Sonnet 5.6", pick_at=now + 2))
        check("cache icon: one made since the relaunch loses the cache",
              mark.state() == pc.UNCACHED)
        agent.spec.model = ""
        agent.set_cache_reading(reading._replace(at=now))
        check("cache icon: a relaunch that names no model keeps it",
              mark.state() == pc.CACHED)
        agent.spec.model = "sonnet"
        agent.set_cache_reading(reading._replace(at=now + 2))
        check("cache icon: a turn since the launch settles the model",
              mark.state() == pc.CACHED)

        # a narrow card keeps the icon whole
        for w in (420, 340):
            card.resize(w, 300)
            pump(20)
            check(f"cache icon: not squeezed at {w}px",
                  mark.width() == mark.SIZE + 4 and mark.isVisible(),
                  mark.width())

        bar = TopBar()
        emitted = []
        bar.cacheMarksToggled.connect(emitted.append)
        check("cache option: on by default, with a row in Options",
              bar.cache_marks_btn.isChecked()
              and bar.options_panel.isAncestorOf(bar.cache_marks_btn))
        on_tip = bar.cache_marks_btn.toolTip()
        bar.cache_marks_btn.click()
        check("cache option: a click turns it off and emits False",
              emitted == [False] and not bar.cache_marks_btn.isChecked())
        check("cache option: switch and caption both explain each state",
              on_tip.startswith("Cache status: ON")
              and bar.cache_marks_btn.toolTip().startswith("Cache status: OFF")
              and bar.cache_marks_label.toolTip()
              == bar.cache_marks_btn.toolTip())
        bar.deleteLater()

        win = create_main_window(SessionStore(path=tmp / "session.json"))
        win._save_timer.stop()
        win._on_cache_marks_toggled(False)
        check("cache option: off hides the icon and keeps the badge",
              mark.isHidden() and not card.token_label.isHidden())
        check("cache option: flipping it schedules a save",
              win._save_timer.isActive()
              and win._session_payload()["ui"]["cache_marks"] is False)
        win._on_cache_marks_toggled(True)
        check("cache option: on shows the current state at once",
              not mark.isHidden() and mark.state() == pc.CACHED)

        # the manager's poll is what feeds it
        ws = win.manager.create_workspace("Cache", SCRATCH_CWD)
        polled = win.manager.add_terminal(
            ws.id, build_spec(AgentKind.CLAUDE, "Polled", cwd=SCRATCH_CWD),
            autostart=False)
        polled.spec.session_id = "cache-test"
        polled.is_running = lambda: True
        old = (transcripts.latest_token_usage,
               transcripts.latest_cache_reading)
        try:
            transcripts.latest_token_usage = lambda *_a: (5000, 1_000_000)
            transcripts.latest_cache_reading = lambda *_a: reading._replace(
                pick="Sonnet 5.6", pick_at=now)
            win.manager.refresh_ai_titles()
        finally:
            (transcripts.latest_token_usage,
             transcripts.latest_cache_reading) = old
        check("cache icon: the poll reads it, and a /model switch loses it",
              polled.cache_state() == pc.UNCACHED
              and "Opus 5.6" in polled.cache_tip(), polled.cache_tip())
        del polled.is_running

        win._on_cache_marks_toggled(False)
        win.top_bar.set_cache_marks(False)
        win._save_session()
        win.close()
        app.processEvents()
        TerminalCard.set_cache_marks_enabled(True)
        again = create_main_window(SessionStore(path=tmp / "session.json"))
        check("cache option: off survives a close and reopen",
              not again._cache_marks
              and not again.top_bar.cache_marks_btn.isChecked()
              and not TerminalCard.cache_marks_enabled())
        again._restore_ui_state({"ui": {}})
        check("cache option: a session that predates it defaults on",
              again._cache_marks and TerminalCard.cache_marks_enabled())
        again._save_timer.stop()
        again.close()
        app.processEvents()
        card.detach()
        card.deleteLater()
        agent.dispose()
    finally:
        TerminalCard.set_cache_marks_enabled(True)   # the flag is global
        shutil.rmtree(tmp, ignore_errors=True)
