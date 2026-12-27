"""The main window as a whole: the full app run, providers, themes, the top
bar and Options panel, scheduled sends, visible-text rules and review-fix
regressions."""

import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from .harness import ROOT, SCRATCH_CWD, SHOTS, check, outside_git, pump


def test_ai_title_summary():
    """The per-agent summary follows Claude's /resume title when available,
    using an assigned task only until that title is reported. Latest-title
    parsing takes the LAST ai-title record and re-reads when the file changes."""
    import json as _json
    from PySide6.QtWidgets import QApplication
    from app import transcripts
    from app.terminal_agent import TerminalAgent
    from app.process_worker import AgentKind, build_spec

    QApplication.instance() or QApplication([])

    # --- transcript parsing: latest ai-title wins, refreshes on change ---
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-title-"))
    tpath = tmp / "conv.jsonl"
    recs = [{"type": "user", "text": "hi"},
            {"type": "ai-title", "aiTitle": "First guess", "sessionId": "s"},
            {"type": "assistant", "text": "working"},
            {"type": "ai-title", "aiTitle": "Recolor the badge", "sessionId": "s"}]
    tpath.write_text("\n".join(_json.dumps(r) for r in recs) + "\n",
                     encoding="utf-8")
    check("ai-title: returns the LAST title record",
          transcripts._read_latest_ai_title(str(tpath)) == "Recolor the badge",
          transcripts._read_latest_ai_title(str(tpath)))
    with open(tpath, "a", encoding="utf-8") as fh:   # conversation evolves
        fh.write(_json.dumps({"type": "ai-title", "aiTitle": "Add the spinner",
                              "sessionId": "s"}) + "\n")
    check("ai-title: re-reads when the transcript changes",
          transcripts._read_latest_ai_title(str(tpath)) == "Add the spinner")
    check("ai-title: missing file -> empty string",
          transcripts._read_latest_ai_title(str(tmp / "nope.jsonl")) == "")

    # --- summary precedence on the agent ---
    a = TerminalAgent(build_spec(AgentKind.CLAUDE, "Solo", cwd=SCRATCH_CWD))
    seen = []
    a.summary_changed.connect(seen.append)
    check("summary: empty with no task and no title", a.summary() == "")
    a.set_ai_title("Recolor the badge")
    check("summary: falls back to the AI title", a.summary() == "Recolor the badge"
          and seen[-1] == "Recolor the badge", (a.summary(), seen))
    a.set_task("Fix the parser")
    check("summary: AI Hive task does not replace the /resume title",
          a.summary() == "Recolor the badge" and seen[-1] == "Recolor the badge")
    n = len(seen)
    a.set_ai_title("A newer title")
    check("summary: follows the latest /resume title",
          a.summary() == "A newer title" and len(seen) == n + 1
          and seen[-1] == "A newer title", (a.summary(), seen))
    a.deleteLater()


def test_codex_resume_title_in_terminal_header():
    """A Codex card's header shows the thread's opening prompt until Codex
    names the thread, then the latest name its session index gives that
    thread (a half-appended line is skipped), on a live card and on a
    restored, stopped one."""
    import json
    from unittest.mock import patch
    from PySide6.QtWidgets import QApplication
    from app.widgets.terminal_card import TerminalCard
    from app.workspace_manager import WorkspaceManager

    app = QApplication.instance() or QApplication([])
    sid = "11111111-2222-3333-4444-555555555555"
    prompt = "What is a small feature you would like to implement?"
    with tempfile.TemporaryDirectory(prefix="aihive-codex-title-") as tmp, \
            patch.dict(os.environ, {"CODEX_HOME": tmp}):
        home = Path(tmp)
        sessions = home / "sessions" / "2026" / "11" / "29"
        sessions.mkdir(parents=True)
        rollout = sessions / f"rollout-2026-11-29T00-00-00-{sid}.jsonl"
        rollout.write_text(json.dumps({"type": "event_msg", "payload": {
            "type": "user_message", "message": prompt}}) + "\n", encoding="utf-8")
        saved = {"version": 7, "workspaces": [{"project_path": SCRATCH_CWD,
                 "terminals": [{"kind": "openai", "provider": "openai",
                                "name": "Codex", "pty": True, "session_id": sid,
                                "task": "Saved AI Hive task"}]}]}

        mgr = WorkspaceManager()
        mgr.load_session_dict(saved)
        agent, = mgr.all_agents()
        agent.is_running = lambda: True
        card = TerminalCard(agent)
        mgr.refresh_model_effort()
        check("Codex header: uses the opening prompt before Codex names the thread",
              card.task_summary.full_text() == prompt)

        index = home / "session_index.jsonl"
        index.write_text(json.dumps({"id": sid, "thread_name": "Add a header summary",
                                     "updated_at": "2026-11-29T00:01:00Z"}) + "\n",
                         encoding="utf-8")
        mgr.refresh_model_effort()
        check("Codex header: adopts the resume title without a new rollout write",
              card.task_summary.full_text() == "Add a header summary")

        with index.open("a", encoding="utf-8") as fh:
            for thread, name in ((sid, "Show Codex\nthread titles"),
                                 ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", "Other thread")):
                fh.write(json.dumps({"id": thread, "thread_name": name,
                                     "updated_at": "2026-11-29T00:02:00Z"}) + "\n")
            fh.write('{"id":')  # concurrent append has not finished
        mgr.refresh_model_effort()
        check("Codex header: follows the latest valid name for its own thread",
              card.task_summary.full_text() == "Show Codex thread titles")

        restored = WorkspaceManager()
        restored.load_session_dict(saved)
        restored_agent, = restored.all_agents()
        restored_card = TerminalCard(restored_agent)
        restored.refresh_ai_titles()
        check("Codex header: a restored, stopped card shows its resume title",
              restored_card.task_summary.full_text() == "Show Codex thread titles")
        card.deleteLater()
        restored_card.deleteLater()
        app.processEvents()


def _assistant_turn(model="claude-opus-5", effort="high", side=False):
    """A transcript record for one assistant turn."""
    return {"type": "assistant", "isSidechain": side, "effort": effort,
            "message": {"model": model, "role": "assistant"}}


def _model_pick(text):
    """The record a /model or /effort pick writes the instant the user
    chooses."""
    return {"type": "user",
            "message": {"role": "user",
                        "content": f"<local-command-stdout>{text}"
                                   f"</local-command-stdout>"}}


def _mode_record(mode):
    """The record Claude appends the instant the permission mode changes."""
    return {"type": "permission-mode", "permissionMode": mode}


def test_claude_model_display_and_picker():
    """A model id from a transcript or a pick displays as the picker names
    it, and the New Agent picker offers every model claude's /model lists,
    each once, with claude's exact --effort values."""
    from app import providers, transcripts

    # --- model id normalization ---
    cases =[("claude-opus-5", "Opus 5"),
             ("claude-opus-4-8", "Opus 4.8"),
             ("claude-haiku-4-5-20251001", "Haiku 4.5"),
             ("claude-sonnet-5[1m]", "Sonnet 5 (1M)"),
             ("opus", "Opus"),
             ("Opus 4.8 (1M context)", "Opus 4.8 (1M)"),
             ("fable[1m]", "Fable (1M)"),
             ("opusplan", "Opus Plan"),
             ("", "")]
    for raw, want in cases:
        check(f"model: {raw or 'empty'} displays as {want or 'empty'}",
              transcripts.model_display(raw) == want,
              transcripts.model_display(raw))

    # --- the New Terminal model picker offers the CLI's current aliases ---
    claude_prov = providers.get("claude")
    picker_values = [v for _, v in claude_prov.models]
    check("model picker: Default first, then every model claude's /model "
          "lists",
          picker_values[0] == "" and set(picker_values) >= {
              "opus", "sonnet", "fable", "haiku", "claude-haiku-4-5",
              "claude-sonnet-5", "claude-opus-5", "claude-fable-5",
              "claude-opus-4-8", "claude-opus-4-7", "claude-opus-4-6",
              "claude-sonnet-4-6", "opusplan", "claude-opus-5-5",
              "claude-sonnet-5-5", "claude-fable-5-1"}, picker_values)
    # the aliases' models run a native 1M window, so a [1m] entry was a
    # second name for the same model
    check("model picker: no [1m] duplicates and no repeated value",
          not any("[1m]" in v or "1M" in label
                  for label, v in claude_prov.models)
          and len(set(picker_values)) == len(picker_values), picker_values)
    check("model picker: labels carry the model version",
          all(any(ch.isdigit() for ch in label)
              for label, v in claude_prov.models if v not in ("", "opusplan")),
          [label for label, _ in claude_prov.models])
    check("model picker: a saved [1m] agent still launches as it was",
          providers.build_invocation("claude", model="opus[1m]")[1][:2]
          == ["--model", "opus[1m]"])
    check("model picker: efforts match claude --effort exactly",
          claude_prov.efforts == ("", "low", "medium", "high", "xhigh", "max"))


def test_transcript_reads_model_effort_and_mode():
    """The card header shows the model, effort and permission mode the
    agent is on NOW. All three change mid-session (/model, /effort,
    Shift+Tab), so they are read from the transcript: assistant records carry
    the model and effort, a /model or /effort pick writes a record the
    instant the user chooses, and the mode rides on every prompt plus its own
    record. The last one in file order wins; sub-agents never count."""
    import json as _json
    from app import transcripts

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-model-"))
    tpath = tmp / "conv.jsonl"
    _turn, _pick, _mode = _assistant_turn, _model_pick, _mode_record

    def write(recs):
        tpath.write_text("\n".join(_json.dumps(r) for r in recs) + "\n",
                         encoding="utf-8")

    write([{"type": "user", "text": "hi"}, _turn()])
    check("model: a turn reports its model and effort",
          transcripts._read_model_effort(str(tpath)) == ("Opus 5", "high", ""),
          transcripts._read_model_effort(str(tpath)))

    # a /model pick AFTER the last turn is the newer truth (the whole point:
    # an idle agent's switch must show without waiting for another turn)
    write([_turn(),
           _pick("Set model to \x1b[1mSonnet 5\x1b[22m and saved as your "
                 "default for new sessions")])
    check("model: a /model pick after the last turn wins",
          transcripts._read_model_effort(str(tpath)) == ("Sonnet 5", "high", ""),
          transcripts._read_model_effort(str(tpath)))

    write([_turn(),
           _pick("Set model to \x1b[1mSonnet 5\x1b[22m and saved as your "
                 "default for new sessions"),
           _pick("Set effort level to max (this session only): Maximum "
                 "capability with deepest reasoning.")])
    check("model: a /effort pick changes only the effort",
          transcripts._read_model_effort(str(tpath)) == ("Sonnet 5", "max", ""),
          transcripts._read_model_effort(str(tpath)))

    write([_turn(),
           _pick("Set model to \x1b[1mOpus 4.8 (1M context)\x1b[22m and saved "
                 "as your default for new sessions with \x1b[1mhigh\x1b[22m "
                 "effort")])
    check("model: a pick that names an effort applies both",
          transcripts._read_model_effort(str(tpath)) == ("Opus 4.8 (1M)", "high", ""),
          transcripts._read_model_effort(str(tpath)))

    # newer builds quote the name in backticks; they must not reach the badge
    write([_turn(),
           _pick("Set model to `Sonnet 5.5` and saved as your default for new "
                 "sessions with `high` effort")])
    check("model: a backtick-quoted pick shows no backticks",
          transcripts._read_model_effort(str(tpath)) == ("Sonnet 5.5", "high", ""),
          transcripts._read_model_effort(str(tpath)))

    write([_turn(),
           _pick("Set model to `Opus 5.5 (default)` and saved as your default "
                 "for new sessions")])
    check("model: a pick's (default) note is dropped",
          transcripts._read_model_effort(str(tpath)) == ("Opus 5.5", "high", ""),
          transcripts._read_model_effort(str(tpath)))

    # a session-only pick has no "and saved" tail to stop the name at
    write([_turn(), _pick("Set model to `Sonnet 5.5` with `low` effort")])
    check("model: a backtick pick with no tail stops at the closing tick",
          transcripts._read_model_effort(str(tpath)) == ("Sonnet 5.5", "low", ""),
          transcripts._read_model_effort(str(tpath)))
    write([_turn(), _pick("Set model to Sonnet 5.5 with high effort")])
    check("model: a plain pick's name stops before 'with ... effort'",
          transcripts._read_model_effort(str(tpath)) == ("Sonnet 5.5", "high", ""),
          transcripts._read_model_effort(str(tpath)))

    # a turn AFTER a pick wins again (ordering is file order, not kind)
    write([_pick("Set model to \x1b[1mSonnet 5\x1b[22m and saved as your "
                 "default for new sessions"),
           _turn(model="claude-fable-5", effort="max")])
    check("model: a turn after a pick wins again",
          transcripts._read_model_effort(str(tpath)) == ("Fable 5", "max", ""),
          transcripts._read_model_effort(str(tpath)))

    # a sub-agent's model is a different context; <synthetic> is not a model
    write([_turn(), _turn(model="claude-haiku-4-5", effort="low", side=True),
           {"type": "assistant", "message": {"model": "<synthetic>"}}])
    check("model: sidechain and synthetic records never win",
          transcripts._read_model_effort(str(tpath)) == ("Opus 5", "high", ""),
          transcripts._read_model_effort(str(tpath)))

    check("model: missing file reads as unknown",
          transcripts.latest_model_effort(str(tmp), "nope") == ("", "", ""))

    # the reader only touches the tail, so it must still find evidence that sits
    # behind a long stretch of unrelated records (full-scan fallback)
    filler = [{"type": "user", "text": "x" * 400} for _ in range(400)]
    write([_turn(model="claude-opus-4-8", effort="xhigh")] + filler)
    check("model: falls back to a full scan when the tail has no evidence",
          transcripts._read_model_effort(str(tpath)) == ("Opus 4.8", "xhigh", ""),
          transcripts._read_model_effort(str(tpath)))

    # --- the permission mode (Shift+Tab), read off the same transcript ---
    write([_turn(), _mode("plan")])
    check("mode: a permission-mode record is the live mode",
          transcripts._read_model_effort(str(tpath))[2] == "plan",
          transcripts._read_model_effort(str(tpath)))
    write([_mode("plan"), _mode("auto")])
    check("mode: the LAST mode record wins",
          transcripts._read_model_effort(str(tpath))[2] == "auto",
          transcripts._read_model_effort(str(tpath)))
    # an ordinary prompt carries the mode it was submitted under, which is what
    # covers a CLI build that writes no dedicated record
    write([_mode("plan"),
           {"type": "user", "permissionMode": "auto",
            "message": {"role": "user", "content": "go"}}])
    check("mode: a user prompt's own permissionMode counts too",
          transcripts._read_model_effort(str(tpath))[2] == "auto",
          transcripts._read_model_effort(str(tpath)))
    write([_mode("auto"),
           {"type": "user", "isSidechain": True, "permissionMode": "plan",
            "message": {"role": "user", "content": "sub"}}])
    check("mode: a sidechain's mode is a sub-agent's, never this one's",
          transcripts._read_model_effort(str(tpath))[2] == "auto",
          transcripts._read_model_effort(str(tpath)))
    shutil.rmtree(tmp, ignore_errors=True)


def test_permission_mode_launch_flags():
    """The permission mode the user picks, or one adopted from a live
    conversation, reaches claude as --permission-mode and persists. Only a
    token the CLI knows ever launches, so a stale or bogus mode or effort
    never makes claude refuse to start. Ask-each-time relaunches as the
    explicit "manual": claude 2.1.316 starts in auto without a flag, so a
    manual agent came back in auto on reopen."""
    from app import providers
    from app.process_worker import AgentKind, AgentSpec, build_spec

    # translation: the transcript's names are not all launch flags
    # claude 2.1.316 starts in auto without a flag, so ask-each-time needs
    # the explicit "manual" or a manual agent comes back in auto on reopen
    check("mode: 'default' relaunches as the explicit manual flag",
          providers.normalize_permission_mode("default") == "manual"
          and providers.normalize_permission_mode("manual") == "manual"
          and providers.normalize_permission_mode("") == "")
    _, manual_args = providers.build_invocation("claude",
                                                permission_mode="manual")
    check("mode: 'manual' reaches the command line",
          manual_args == ["--permission-mode", "manual"], manual_args)
    check("mode: a real CLI token passes through",
          providers.normalize_permission_mode("auto") == "auto"
          and providers.normalize_permission_mode("plan") == "plan")
    check("mode: an unknown token never reaches the command line",
          providers.normalize_permission_mode("wat") == "")
    check("mode: 'default' reads as manual on the card",
          providers.permission_mode_display("default") == "manual"
          and providers.permission_mode_display("") == "manual")
    # ...and a mode adopted from a conversation must be launchable, even though
    # the New Agent dropdown never offers it
    _, auto_args = providers.build_invocation("claude", permission_mode="auto")
    check("mode: 'auto' survives into the launch flags",
          auto_args == ["--permission-mode", "auto"], auto_args)
    _, bogus_args = providers.build_invocation("claude", permission_mode="wat")
    check("mode: a bogus mode is dropped rather than launched", bogus_args == [])

    # the spec REBUILDS its args, or the new mode would persist while every
    # launch in this process kept using the old flag
    mspec = build_spec(AgentKind.CLAUDE, "Mode", cwd=SCRATCH_CWD)
    check("mode: a fresh spec carries no --permission-mode",
          "--permission-mode" not in mspec.args, mspec.args)
    check("mode: adopting a mode reports the change",
          mspec.set_permission_mode("plan")
          and not mspec.set_permission_mode("plan"))
    check("mode: adopting a mode rebuilds the launch args",
          mspec.args[-2:] == ["--permission-mode", "plan"], mspec.args)
    check("mode: the adopted mode round-trips through the session file",
          AgentSpec.from_dict(mspec.to_dict()).permission_mode == "plan"
          and "--permission-mode" in AgentSpec.from_dict(mspec.to_dict()).args)
    mspec.set_permission_mode("")
    check("mode: going back to the default drops the flag again",
          "--permission-mode" not in mspec.args, mspec.args)

    _, pm_default = providers.build_invocation("claude")
    check("mode: no mode picked omits the flag",
          "--permission-mode" not in pm_default, pm_default)
    _, pm_plan = providers.build_invocation("claude", permission_mode="plan")
    check("mode: a picked mode becomes --permission-mode <mode>",
          pm_plan == ["--permission-mode", "plan"], pm_plan)
    pm_spec = build_spec(AgentKind.CLAUDE, "PM", cwd=SCRATCH_CWD,
                         permission_mode="acceptEdits")
    check("mode: build_spec bakes a picked mode into the args and the "
          "session record",
          "--permission-mode" in pm_spec.effective_args()
          and "acceptEdits" in pm_spec.effective_args()
          and AgentSpec.from_dict(pm_spec.to_dict()).permission_mode
          == "acceptEdits", pm_spec.to_dict())
    # 'ultracode' is an in-session mode, not an --effort value
    _, ultra = providers.build_invocation("claude", effort="ultracode")
    check("effort: a token claude has no --effort for never launches",
          "--effort" not in ultra, ultra)


def test_model_badge_on_agent_and_card():
    """The card's model chip shows the live model, effort and mode, emits
    only on a real change, never blanks a good label on an empty reading,
    and hides when nothing is known. It is inked by PROVIDER under every
    skin: colour is what says whose agent a card is on a split screen."""
    from PySide6.QtWidgets import QApplication
    from app.terminal_agent import TerminalAgent
    from app.process_worker import AgentKind, build_spec
    from app.widgets.terminal_card import TerminalCard

    QApplication.instance() or QApplication([])

    # --- agent-side badge: transient, emits only on a real change ---
    a = TerminalAgent(build_spec(AgentKind.CLAUDE, "Solo", cwd=SCRATCH_CWD,
                                 model="opus", effort="high"))
    seen = []
    a.model_changed.connect(seen.append)
    check("model: badge seeded from the launch flags",
          a.model_badge() == "Opus 5.6 · high · manual", a.model_badge())
    a.set_live_model("Sonnet 5", "max")
    check("model: badge follows the live reading",
          a.model_badge() == "Sonnet 5 · max · manual"
          and seen[-1] == "Sonnet 5 · max · manual",
          (a.model_badge(), seen))
    n = len(seen)
    a.set_live_model("Sonnet 5", "max")
    check("model: no signal when the reading is unchanged", len(seen) == n)
    a.set_live_model("", "")
    check("model: an empty reading never blanks a good label",
          a.model_badge() == "Sonnet 5 · max · manual" and len(seen) == n)
    a.set_live_model("", "", "plan")
    check("model: badge follows the live permission mode",
          a.model_badge() == "Sonnet 5 · max · plan"
          and seen[-1] == "Sonnet 5 · max · plan", (a.model_badge(), seen))
    a.set_live_model("Sonnet 5", "max", "auto")
    check("model: the mode label is the CLI's own name",
          a.model_badge() == "Sonnet 5 · max · auto", a.model_badge())
    b = TerminalAgent(build_spec(AgentKind.CLAUDE, "Bare", cwd="", model="",
                                 effort=""))
    b._live_model = ""      # no launch flag and no saved user default
    check("model: badge hidden when nothing is known", b.model_badge() == "")
    b.set_live_model("Opus 5", "")
    check("model: model alone renders without an effort",
          b.model_badge() == "Opus 5 · manual", b.model_badge())
    sh = TerminalAgent(build_spec(AgentKind.POWERSHELL, "Shell", cwd=""))
    check("model: a shell has no permission mode to show",
          sh.permission_mode_label() == "" and sh.model_badge() == "",
          (sh.permission_mode_label(), sh.model_badge()))

    # --- header: the chip shows/hides with the badge ---
    card = TerminalCard(a)
    card.resize(900, 300); card.show(); pump(80)
    check("model: card chip shows the live model, effort and mode",
          card.model_label.isVisible()
          and card.model_label.text() == "Sonnet 5 · max · auto",
          card.model_label.text())
    # the kind sublabel (#CardRole) is redundant beside that chip -- on an AI
    # agent spec.role only ever held the provider display name ("Claude Code"),
    # and the ~70px it cost came out of the summary. A shell keeps it: there is
    # no model chip to read instead.
    check("model: the AI card hides its redundant provider sublabel",
          not card.role.isVisible() and card.role.text() == "",
          card.role.text())
    card_sh = TerminalCard(sh)
    card_sh.resize(900, 300); card_sh.show(); pump(60)
    check("model: a shell card keeps its kind sublabel",
          card_sh.role.isVisible() and card_sh.role.text() == "PowerShell",
          card_sh.role.text())
    card_sh.deleteLater()
    card2 = TerminalCard(b)
    b._live_model = ""
    card2._on_model(b.model_badge())
    card2.resize(900, 300); card2.show(); pump(60)
    check("model: card chip hidden when the model is unknown",
          not card2.model_label.isVisible())

    # --- the chip is inked by PROVIDER, and the skin never overrides it ---
    # Colour is the only thing on a split screen that says whose agent a card
    # is without reading the model name, so it belongs to the vendor and not
    # to the theme. Read back the RESOLVED palette rather than the QSS text:
    # a property selector that never matched would still leave the rule in the
    # stylesheet, and the chip would quietly keep the gold-dim default.
    from PySide6.QtGui import QPalette as _QPalette
    from app import ui_theme as _ui_theme

    def _chip_ink(agent_kind):
        ag = TerminalAgent(build_spec(agent_kind, "Ink", cwd=""))
        ag.set_live_model("Opus 5", "high", "auto")
        c = TerminalCard(ag)
        c.resize(900, 300); c.show(); pump(40)
        ink = c.model_label.palette().color(
            _QPalette.ColorRole.WindowText).name()
        c.deleteLater(); ag.deleteLater()
        return ink

    app_inst = QApplication.instance()
    was_theme = _ui_theme.ACTIVE_THEME.id
    ink_seen = {}
    for _tid in _ui_theme.THEMES:
        _ui_theme.apply_theme(_tid)
        app_inst.setStyleSheet(_ui_theme.build_qss())
        ink_seen[_tid] = (_chip_ink(AgentKind.CLAUDE),
                          _chip_ink(AgentKind.GEMINI))
    _ui_theme.apply_theme(was_theme)
    app_inst.setStyleSheet(_ui_theme.build_qss())
    want = (_ui_theme.PROVIDER_INK["claude"], _ui_theme.PROVIDER_INK["gemini"])
    check("model: the chip is Claude terracotta / Gemini blue under EVERY skin",
          all(v == want for v in ink_seen.values()), ink_seen)
    check("model: Claude and Gemini are never the same ink",
          want[0] != want[1], want)
    card.detach(); card2.detach()
    card.close(); card2.close()
    a.deleteLater(); b.deleteLater(); sh.deleteLater()


def test_manager_poll_adopts_live_mode():
    """The manager's poll shows the transcript's model and effort without
    saving them, but writes the permission mode back as the next launch
    flag and saves it: claude does not carry a mode across --resume, so an
    agent the user put in plan mode came back ask-each-time on every
    reopen."""
    import json as _json
    from PySide6.QtWidgets import QApplication
    from app import transcripts
    from app.process_worker import AgentKind, build_spec
    from app.workspace_manager import WorkspaceManager

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-model-"))
    _turn, _mode = _assistant_turn, _mode_record
    mgr = WorkspaceManager()
    ws = mgr.create_workspace("Models", str(tmp))
    live = mgr.add_terminal(ws.id, build_spec(AgentKind.CLAUDE, "Live",
                                              cwd=str(tmp)), autostart=False)
    live.spec.session_id = "11111111-2222-3333-4444-555555555555"
    live.is_running = lambda: True    # stand in for a launched process
    conv = Path(transcripts.transcript_path(str(tmp), live.spec.session_id))
    conv.parent.mkdir(parents=True, exist_ok=True)
    conv.write_text(_json.dumps(_turn(model="claude-sonnet-5", effort="low"))
                    + "\n", encoding="utf-8")
    dirtied = []
    mgr.dirty.connect(lambda: dirtied.append(True))
    mgr.refresh_model_effort()
    check("model: the manager poll adopts the transcript's model/effort",
          live.model_badge() == "Sonnet 5 · low · manual", live.model_badge())
    check("model: a reading never marks the session dirty", not dirtied, dirtied)

    # ...except the permission mode, which IS the launch flag for next time:
    # the CLI does not carry a mode across --resume, so an agent the user put
    # in plan mode came back ask-each-time on every reopen
    conv.write_text(_json.dumps(_turn(model="claude-sonnet-5", effort="low"))
                    + "\n" + _json.dumps(_mode("plan")) + "\n",
                    encoding="utf-8")
    mgr.refresh_model_effort()
    check("mode: the manager poll shows the live mode",
          live.model_badge() == "Sonnet 5 · low · plan", live.model_badge())
    check("mode: the live mode is written back as the next launch flag",
          live.spec.permission_mode == "plan"
          and live.spec.args[-2:] == ["--permission-mode", "plan"],
          (live.spec.permission_mode, live.spec.args))
    check("mode: adopting a mode marks the session dirty", dirtied)
    check("mode: the adopted mode reaches the persisted session record",
          mgr.to_session_dict()["workspaces"][0]["terminals"][0].get(
              "permission_mode") == "plan")
    dirtied.clear()
    mgr.refresh_model_effort()
    check("mode: an unchanged mode never re-saves", not dirtied, dirtied)
    # the ask-each-time mode is written "default" in the transcript. Omitting
    # the flag starts claude 2.1.316 in auto, so it relaunches as "manual"
    conv.write_text(_json.dumps(_turn(model="claude-sonnet-5", effort="low"))
                    + "\n" + _json.dumps(_mode("default")) + "\n",
                    encoding="utf-8")
    mgr.refresh_model_effort()
    check("mode: going back to ask-each-time relaunches as manual",
          live.spec.permission_mode == "manual"
          and live.spec.args[-2:] == ["--permission-mode", "manual"],
          live.spec.args)
    check("mode: manual reaches the persisted session record too",
          mgr.to_session_dict()["workspaces"][0]["terminals"][0].get(
              "permission_mode", "-") == "manual")
    shutil.rmtree(conv.parent, ignore_errors=True)
    for agent in mgr.all_agents():
        agent.dispose()
    shutil.rmtree(tmp, ignore_errors=True)


def test_task_summary_fits_header():
    """The header's task summary uses the width it was actually given, keeps
    the full text on hover, becomes a clipboard icon when only an ellipsis
    would fit, and comes back as text once there is room."""
    from PySide6.QtWidgets import QApplication
    from app.terminal_agent import TerminalAgent
    from app.process_worker import AgentKind, build_spec
    from app.widgets.terminal_card import TerminalCard

    QApplication.instance() or QApplication([])
    a = TerminalAgent(build_spec(AgentKind.CLAUDE, "Solo", cwd=SCRATCH_CWD,
                                 model="opus", effort="high"))
    a.set_live_model("Sonnet 5", "max", "auto")
    card = TerminalCard(a)
    card.resize(900, 300); card.show(); pump(80)

    long_task = ("Rework the pty worker so grandchildren die with the job "
                 "object and the graceful stop stays an stdin EOF, then check "
                 "the restart path keeps its pinned conversation")
    a.set_task(long_task)
    pump(80)
    shown = card.task_summary.text()
    check("summary: fits the real header width, not a fixed character count",
          len(shown) > 60, (len(shown), shown))
    check("summary: keeps the untruncated text on hover",
          card.task_summary.toolTip() == long_task)
    card.resize(420, 300); pump(80)
    narrow = card.task_summary.text()
    check("summary: re-fits when the card narrows",
          len(narrow) < len(shown), (len(narrow), len(shown)))
    check("summary: a header with room shows text, not the clipboard",
          not card.task_summary.icon_mode())
    # squeeze only the label: that is what an over-full header does to it
    ts = card.task_summary
    ts.setMinimumWidth(0)
    ts.setFixedWidth(30)
    pump(40)
    check("summary: room for only an ellipsis becomes the clipboard icon",
          ts.icon_mode() and ts.text() == "", (ts.icon_mode(), ts.text()))
    check("summary: the icon keeps the full text for its hover",
          ts.toolTip() == long_task)
    ts.setMinimumWidth(0)
    ts.setMaximumWidth(16777215)
    ts.setFixedWidth(260)
    pump(40)
    check("summary: widening past a few characters brings the text back",
          not ts.icon_mode() and len(ts.text()) > 6, (ts.icon_mode(), ts.text()))
    ts.setMinimumWidth(0)
    ts.setMaximumWidth(16777215)
    a.set_task("")
    pump(40)
    check("summary: empty task clears the label",
          card.task_summary.text() == "" and not card.task_summary.icon_mode())
    check("header: the close button is square",
          card.btn_close.width() == card.btn_close.height(),
          (card.btn_close.width(), card.btn_close.height()))

    card.detach()
    card.close()
    a.deleteLater()


def test_new_agent_starts_on_opus_high():
    """+ Terminal opened on Default, which on Opus 5.5 is the CLI's xhigh:
    more than most tasks need. A new Claude agent starts on Opus 5.6 at
    High, and Default is still one pick away."""
    from PySide6.QtWidgets import QApplication
    from app.process_worker import AgentKind
    from app.widgets.main_window import AddTerminalDialog

    QApplication.instance() or QApplication([])
    dlg = AddTerminalDialog("Agent 1", cwd=str(SCRATCH_CWD))
    try:
        dlg.kind_combo.setCurrentIndex(
            dlg.kind_combo.findData(AgentKind.CLAUDE))
        check("new agent: starts on Opus 5.6 at High",
              (dlg.model_combo.currentData(), dlg.effort_combo.currentData())
              == ("opus", "high"),
              (dlg.model_combo.currentData(), dlg.effort_combo.currentData()))
        spec = dlg.result_spec(str(SCRATCH_CWD))
        check("new agent: launches with --model opus --effort high",
              (spec.model, spec.effort) == ("opus", "high")
              and "--model" in spec.args and "--effort" in spec.args,
              (spec.model, spec.effort, spec.args))
        # flipping Type away and back starts over on the same pick
        dlg.kind_combo.setCurrentIndex(
            dlg.kind_combo.findData(AgentKind.POWERSHELL))
        dlg.kind_combo.setCurrentIndex(
            dlg.kind_combo.findData(AgentKind.CLAUDE))
        check("new agent: Type flipped back starts on Opus/High again",
              (dlg.model_combo.currentData(), dlg.effort_combo.currentData())
              == ("opus", "high"))
        check("new agent: Default stays in the picker",
              dlg.model_combo.findData("") >= 0
              and dlg.effort_combo.findData("") >= 0)
        # High is for Opus: another model picked by hand starts on its own
        # saved effort (Default), and Opus picked back gets High again
        dlg.model_combo.setCurrentIndex(dlg.model_combo.findData("sonnet"))
        dlg.model_combo.activated.emit(dlg.model_combo.currentIndex())
        spec = dlg.result_spec(str(SCRATCH_CWD))
        check("new agent: a hand-picked Sonnet starts on its saved effort",
              (spec.model, spec.effort) == ("sonnet", "")
              and "--effort" not in spec.args,
              (spec.model, spec.effort, spec.args))
        check("new agent: Ctrl+Shift+T repeats Sonnet on Default effort",
              dlg.repeat_pick() == ("sonnet", ""), dlg.repeat_pick())
        dlg.model_combo.setCurrentIndex(dlg.model_combo.findData("opus"))
        dlg.model_combo.activated.emit(dlg.model_combo.currentIndex())
        check("new agent: Opus picked back starts on High again",
              dlg.effort_combo.currentData() == "high",
              dlg.effort_combo.currentData())
        # an effort picked by hand stays through a model change
        dlg.effort_combo.setCurrentIndex(dlg.effort_combo.findData("low"))
        dlg.effort_combo.activated.emit(dlg.effort_combo.currentIndex())
        dlg.model_combo.setCurrentIndex(dlg.model_combo.findData("sonnet"))
        dlg.model_combo.activated.emit(dlg.model_combo.currentIndex())
        check("new agent: a hand-picked effort survives a model change",
              dlg.effort_combo.currentData() == "low",
              dlg.effort_combo.currentData())
    finally:
        dlg.done(0)
        dlg.deleteLater()


def test_new_agent_make_default():
    """New Agent's "Make this the default for new agents" box: ticked, OK
    saves the Type, Model, Effort and Mode, and later dialogs open on them
    instead of the built-in Opus 5.6 at High. A saved model the login
    doesn't offer falls back to that start pick, and a broken saved value
    is dropped."""
    from PySide6.QtWidgets import QApplication
    from app.process_worker import AgentKind, clean_agent_default
    from app.widgets.main_window import AddTerminalDialog

    QApplication.instance() or QApplication([])

    def pick(combo, value):
        combo.setCurrentIndex(combo.findData(value))
        combo.activated.emit(combo.currentIndex())

    dlg = AddTerminalDialog("Agent 1", cwd=str(SCRATCH_CWD))
    try:
        check("make default: the box is there, unticked",
              not dlg.default_check.isChecked()
              and not dlg.default_check.isHidden())
        check("make default: unticked saves nothing", dlg.default_setup() == {})
        pick(dlg.model_combo, "sonnet")
        pick(dlg.effort_combo, "low")
        mode = dlg.mode_combo.itemData(dlg.mode_combo.count() - 1)
        dlg.mode_combo.setCurrentIndex(dlg.mode_combo.count() - 1)
        dlg.default_check.setChecked(True)
        saved = dlg.default_setup()
        check("make default: ticked saves Type, Model, Effort and Mode",
              saved == {"kind": "claude", "model": "sonnet",
                        "effort": "low", "permission_mode": mode}, saved)
    finally:
        dlg.done(0)
        dlg.deleteLater()

    dlg = AddTerminalDialog("Agent 2", cwd=str(SCRATCH_CWD),
                            agent_default=saved)
    try:
        spec = dlg.result_spec(str(SCRATCH_CWD))
        check("make default: the next dialog opens on the saved setup",
              (dlg._kind(), spec.model, spec.effort,
               spec.launch_permission_mode)
              == (AgentKind.CLAUDE, "sonnet", "low", mode)
              and not dlg.default_check.isChecked(),
              (dlg._kind(), spec.model, spec.effort,
               spec.launch_permission_mode))
        check("make default: Ctrl+Shift+T repeats the saved pick",
              dlg.repeat_pick() == ("sonnet", "low"), dlg.repeat_pick())
        # the saved effort goes with the saved model, like High with Opus
        pick(dlg.model_combo, "opus")
        check("make default: another model picked starts on its saved effort",
              dlg.effort_combo.currentData() == "",
              dlg.effort_combo.currentData())
        pick(dlg.model_combo, "sonnet")
        check("make default: the saved model picked back gets its effort",
              dlg.effort_combo.currentData() == "low",
              dlg.effort_combo.currentData())
    finally:
        dlg.done(0)
        dlg.deleteLater()

    dlg = AddTerminalDialog("Agent 3", cwd=str(SCRATCH_CWD), agent_default={
        "kind": "claude", "model": "no-such-model", "effort": "low",
        "permission_mode": ""})
    try:
        check("make default: a model the login lacks falls back to Opus/High",
              (dlg.model_combo.currentData(), dlg.effort_combo.currentData())
              == ("opus", "high"),
              (dlg.model_combo.currentData(), dlg.effort_combo.currentData()))
    finally:
        dlg.done(0)
        dlg.deleteLater()

    dlg = AddTerminalDialog("Agent 4", cwd=str(SCRATCH_CWD),
                            agent_default={"kind": "powershell"})
    try:
        check("make default: another Type opens as the default",
              dlg._kind() == AgentKind.POWERSHELL, dlg._kind())
        dlg.default_check.setChecked(True)
        check("make default: a non-AI Type saves the Type alone",
              dlg.default_setup() == {"kind": "powershell", "model": "",
                                      "effort": "", "permission_mode": ""},
              dlg.default_setup())
        # Claude picked from there still starts on its own start pick
        dlg.kind_combo.setCurrentIndex(
            dlg.kind_combo.findData(AgentKind.CLAUDE))
        check("make default: Claude without a Claude default starts on "
              "Opus/High",
              (dlg.model_combo.currentData(), dlg.effort_combo.currentData())
              == ("opus", "high"))
    finally:
        dlg.done(0)
        dlg.deleteLater()

    check("make default: a broken saved value is dropped",
          all(clean_agent_default(bad) == {} for bad in (
              None, [], {}, {"kind": "nope"}, {"kind": ["claude"]},
              {"kind": "claude", "model": 3},
              {"kind": "claude", "effort": None})))


def test_new_agent_default_names_saved_pick():
    """The New Agent dialog's Default launches Claude with no --model or
    --effort, so the CLI uses whatever /model and /effort last saved from
    any terminal. That read as the previous agent's settings carrying over,
    so Default now says what it resolves to."""
    import json as _json
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    from app import providers
    from app.process_worker import AgentKind
    from app.widgets.main_window import AddTerminalDialog

    QApplication.instance() or QApplication([])
    settings = Path(os.path.expanduser("~")) / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    before = settings.read_bytes() if settings.exists() else None
    state = Path(os.path.expanduser("~")) / ".claude.json"
    state_before = state.read_bytes() if state.exists() else None
    project = Path(tempfile.mkdtemp(prefix="defaults-", dir=SCRATCH_CWD))
    project_settings = project / ".claude" / "settings.json"
    project_settings.parent.mkdir(parents=True)

    def dialog_defaults(saved, models=()):
        """(model Default, effort Default, its tooltip, the spec), then the
        effort Default after picking each of `models` in the Model box."""
        if saved is None:
            settings.unlink(missing_ok=True)
        else:
            settings.write_text(_json.dumps(saved), encoding="utf-8")
        providers._JSON_CACHE.clear()
        dlg = AddTerminalDialog("Agent 1", cwd=str(SCRATCH_CWD))
        try:
            i = dlg.kind_combo.findData(AgentKind.CLAUDE)
            dlg.kind_combo.setCurrentIndex(i)
            m = dlg.model_combo.findData("")
            e = dlg.effort_combo.findData("")
            # the dialog starts on Opus/High; pick Default to test it
            dlg.model_combo.setCurrentIndex(m)
            dlg.effort_combo.setCurrentIndex(e)
            first = (dlg.model_combo.itemText(m), dlg.effort_combo.itemText(e),
                     dlg.effort_combo.itemData(e, Qt.ItemDataRole.ToolTipRole),
                     dlg.result_spec(str(SCRATCH_CWD)))
            picked = []
            for value in models:
                dlg.model_combo.setCurrentIndex(dlg.model_combo.findData(value))
                picked.append(dlg.effort_combo.itemText(
                    dlg.effort_combo.findData("")))
            return first + (picked,)
        finally:
            dlg.done(0)
            dlg.deleteLater()

    def mode_default(cwd):
        providers._JSON_CACHE.clear()
        dlg = AddTerminalDialog("Agent 1", cwd=str(cwd))
        try:
            dlg.kind_combo.setCurrentIndex(
                dlg.kind_combo.findData(AgentKind.CLAUDE))
            return (dlg.mode_combo.itemText(dlg.mode_combo.findData("")),
                    dlg.mode_combo.findData("manual") >= 0)
        finally:
            dlg.done(0)
            dlg.deleteLater()

    try:
        # claude 2.1.316 saves /effort per model; the top-level level was a
        # leftover "high" while Opus ran at xhigh, and Default said high
        per_model = {"model": "opus", "effortLevel": "high",
                     "modelSettings": {
                         "claude-opus-5-6": {"effortLevel": "xhigh"},
                         "claude-sonnet-5-6[1m]": {"effortLevel": "medium"},
                         "claude-haiku-5-5": {"effortLevel": "max"}}}
        _m, effort, _tip, _spec, picked = dialog_defaults(
            per_model, models=("sonnet", "claude-opus-4-8", "haiku", ""))
        check("default: names the effort /effort saved for that model",
              effort == "Default (xhigh, saved by /effort)", effort)
        check("default: the effort Default follows the Model pick",
              picked == ["Default (medium, saved by /effort)",
                         "Default (high, saved by /effort)",
                         "Default (high, saved by /effort)",
                         "Default (xhigh, saved by /effort)"], picked)
        check("default: per-model effort by full id, [1m] or not",
              providers.user_default_effort("claude-opus-5-6[1m]") == "xhigh"
              and providers.user_default_effort("sonnet[1m]") == "medium"
              and providers.user_default_effort("opusplan") == "high",
              [providers.user_default_effort(x) for x in
               ("claude-opus-5-6[1m]", "sonnet[1m]", "opusplan")])

        # no /model pick: claude runs the account's default model, so the
        # per-model levels count only when they all agree
        def no_pick_effort(models):
            providers._JSON_CACHE.clear()
            settings.write_text(_json.dumps({
                "effortLevel": "high", "modelSettings": {
                    m: {"effortLevel": lvl} for m, lvl in models.items()}}),
                encoding="utf-8")
            return providers.user_default_effort()
        agree = no_pick_effort({"claude-opus-5-5": "xhigh",
                                "claude-sonnet-5-5": "xhigh"})
        differ = no_pick_effort({"claude-opus-5-5": "xhigh",
                                 "claude-sonnet-5-5": "low"})
        check("default: no model pick takes the per-model level they share",
              (agree, differ) == ("xhigh", "high"), (agree, differ))
        providers._JSON_CACHE.clear()

        # the startup mode: claude 2.1.316 starts in auto with no flag
        settings.unlink(missing_ok=True)
        state.unlink(missing_ok=True)
        check("default mode: an older CLI's default reads as manual",
              mode_default(SCRATCH_CWD) == ("Default (manual)", True),
              mode_default(SCRATCH_CWD))
        state.write_text(_json.dumps({"hasSeenAutoDefaultNotice": True}),
                         encoding="utf-8")
        check("default mode: the CLI's auto default is named",
              mode_default(SCRATCH_CWD)[0] == "Default (auto)",
              mode_default(SCRATCH_CWD))
        state.write_text(_json.dumps({
            "hasSeenAutoDefaultNotice": True,
            "cachedGrowthBookFeatures": {"tengu_harbor_willow": False}}),
            encoding="utf-8")
        check("default mode: auto default switched off reads as manual",
              mode_default(SCRATCH_CWD)[0] == "Default (manual)",
              mode_default(SCRATCH_CWD))
        state.write_text(_json.dumps({"hasSeenAutoDefaultNotice": True}),
                         encoding="utf-8")
        project_settings.write_text(_json.dumps(
            {"permissions": {"defaultMode": "plan"}}), encoding="utf-8")
        check("default mode: the project's defaultMode beats auto",
              mode_default(project)[0] == "Default (plan)",
              mode_default(project))
        project_settings.write_text(_json.dumps(
            {"permissions": {"defaultMode": "manual"}}), encoding="utf-8")
        check("default mode: a defaultMode of manual beats auto too",
              mode_default(project)[0] == "Default (manual)",
              mode_default(project))
        project_settings.write_text(_json.dumps(
            {"permissions": {"disableAutoMode": "disable"}}),
            encoding="utf-8")
        check("default mode: auto mode disabled in settings reads as manual",
              mode_default(project)[0] == "Default (manual)",
              mode_default(project))
        settings.write_text(_json.dumps(
            {"permissions": {"defaultMode": "acceptEdits"}}), encoding="utf-8")
        project_settings.write_text("{}", encoding="utf-8")
        check("default mode: the user's own defaultMode is named",
              mode_default(project)[0] == "Default (auto edits)",
              mode_default(project))
        settings.unlink()

        model, effort, tip, spec, _p = dialog_defaults(
            {"model": "opus", "effortLevel": "high"})
        check("default: names the model /model saved",
              model == "Default (Opus 5.6, saved by /model)", model)
        check("default: names the effort /effort saved",
              effort == "Default (high, saved by /effort)", effort)
        check("default: the tooltip says how to go back",
              "/effort auto" in (tip or ""), tip)
        check("default: still launches with no --model or --effort",
              spec.model == "" and spec.effort == ""
              and "--model" not in spec.args and "--effort" not in spec.args,
              (spec.model, spec.effort, spec.args))
        model, effort, _tip, _spec, _p = dialog_defaults(
            {"model": "sonnet[1m]", "effortLevel": "max"})
        check("default: a saved [1m] pick names the plain model",
              model == "Default (Sonnet 5.6, saved by /model)", model)
        check("default: a level claude won't read from settings is ignored",
              effort == "Default (recommended)", effort)
        model, _effort, _tip, _spec, _p = dialog_defaults(
            {"model": "opusplan"})
        check("default: a model label's own bracketed note is left out",
              model == "Default (Opus Plan, saved by /model)", model)
        model, effort, _tip, _spec, _p = dialog_defaults(None)
        check("default: nothing saved reads as recommended",
              (model, effort) == ("Default (recommended)",
                                  "Default (recommended)"), (model, effort))
    finally:
        for path, saved in ((settings, before), (state, state_before)):
            if saved is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(saved)
        shutil.rmtree(project, ignore_errors=True)
        providers._JSON_CACHE.clear()


def test_claude_model_table_lookups():
    """The picker label and the modelSettings key both come from one read
    of CLAUDE_MODELS (providers.claude_picker_label). The key parses the
    label, so a label renamed for display would lose the per-model effort;
    every alias here must still reach its full id."""
    from app import providers, reviewers, token_usage, transcripts

    labels = {v: transcripts.claude_model_label(v)
              for v in ("opus", "sonnet[1m]", "haiku", "opusplan",
                        "claude-opus-4-8", "default", "")}
    check("model table: the card label is the picker's, note left out",
          labels == {"opus": "Opus 5.6", "sonnet[1m]": "Sonnet 5.6",
                     "haiku": "Haiku 5.5", "opusplan": "Opus Plan",
                     "claude-opus-4-8": "Opus 4.8", "default": "",
                     "": ""}, labels)
    keys = {v: providers._claude_model_key(v)
            for v in ("opus", "Sonnet[1M]", "fable", "haiku", "opusplan",
                      "claude-opus-5-6[1m]", "default", "")}
    check("model table: each alias reaches the full id claude saves under",
          keys == {"opus": "claude-opus-5-6",
                   "Sonnet[1M]": "claude-sonnet-5-6",
                   "fable": "claude-fable-5-2", "haiku": "claude-haiku-5-5",
                   "opusplan": "", "claude-opus-5-6[1m]": "claude-opus-5-6",
                   "default": "", "": ""}, keys)
    unparsed = [label for label, value in providers.CLAUDE_MODELS
                if value and value != "opusplan"
                and not providers._claude_model_key(value)]
    check("model table: every single-model label still parses to an id",
          unparsed == [], unparsed)
    # a refresh that moves an alias to a new model has to reach the
    # reviewer list and the price table too, or a reviewer can't pick the
    # model and its cost reads as unpriced
    newest = {providers._claude_model_key(v)
              for v in ("opus", "sonnet", "fable", "haiku")}
    offered = {v for _label, v in reviewers.CLAUDE_FULL_IDS}
    check("model table: reviewers offer the same newest models",
          offered == newest
          and reviewers.DEFAULT_MODELS["claude"] in newest,
          (offered, newest))
    unpriced = [label for label, value in providers.CLAUDE_MODELS
                if value and value != "opusplan"
                and token_usage.price_of(
                    providers._claude_model_key(value)) is None]
    check("model table: every single model has a price",
          unpriced == [], unpriced)


def test_gemini_settings_reader():
    """Antigravity's settings go through the same cached reader as
    Claude's (providers._json_file): a good file is read, a half-written
    one keeps the last good reading, a non-object reads as empty and a
    deleted file stops being cached."""
    import json as _json
    from app import providers

    path = (Path(os.path.expanduser("~")) / ".gemini" / "antigravity-cli"
            / "settings.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    before = path.read_bytes() if path.exists() else None
    try:
        providers._JSON_CACHE.clear()
        path.write_text(_json.dumps({"model": "Gemini Test"}),
                        encoding="utf-8")
        good = providers.gemini_user_default_model()
        path.write_text("{half", encoding="utf-8")
        os.utime(path, (1, 1))
        half = providers.gemini_user_default_model()
        path.write_text("[1]", encoding="utf-8")
        os.utime(path, (2, 2))
        listed = providers.gemini_user_default_settings()
        path.unlink()
        gone = providers.gemini_user_default_settings()
        check("gemini settings: read, kept over a half write, emptied by a "
              "non-object and dropped with the file",
              (good, half, listed, gone, str(path) in providers._JSON_CACHE)
              == ("Gemini Test", "Gemini Test", {}, {}, False),
              (good, half, listed, gone))
    finally:
        if before is None:
            path.unlink(missing_ok=True)
        else:
            path.write_bytes(before)
        providers._JSON_CACHE.clear()


def test_new_card_names_what_claude_starts_on():
    """Claude writes no transcript until the first prompt, so a new card on
    Default showed its seed: "Opus · manual" over a terminal that said
    "Opus 5.5 with xhigh effort" and "auto mode on". The seed now names the
    model as the picker does, the effort /effort saved for that model and
    the mode a new conversation starts in."""
    import json as _json
    from PySide6.QtWidgets import QApplication
    from app import providers
    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import TerminalAgent

    QApplication.instance() or QApplication([])
    home = Path(os.path.expanduser("~"))
    settings = home / ".claude" / "settings.json"
    state = home / ".claude.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    saved = {p: (p.read_bytes() if p.exists() else None)
             for p in (settings, state)}
    try:
        settings.write_text(_json.dumps({
            "model": "opus", "effortLevel": "high",
            "modelSettings": {"claude-opus-5-6": {"effortLevel": "xhigh"}}}),
            encoding="utf-8")
        state.write_text(_json.dumps({"hasSeenAutoDefaultNotice": True}),
                         encoding="utf-8")
        providers._JSON_CACHE.clear()
        a = TerminalAgent(build_spec(AgentKind.CLAUDE, "Fresh",
                                     cwd=SCRATCH_CWD))
        check("seed: a Default card names model, saved effort and auto",
              a.model_badge() == "Opus 5.6 · xhigh · auto", a.model_badge())
        check("seed: the launch flags stay off",
              not ({"--model", "--effort", "--permission-mode"}
                   & set(a.spec.args)), a.spec.args)
        b = TerminalAgent(build_spec(AgentKind.CLAUDE, "Picked",
                                     cwd=SCRATCH_CWD, model="sonnet",
                                     permission_mode="plan"))
        check("seed: a picked model takes the top-level effort, a picked "
              "mode wins",
              b.model_badge() == "Sonnet 5.6 · high · plan", b.model_badge())
        c = TerminalAgent(build_spec(AgentKind.CLAUDE, "Manual",
                                     cwd=SCRATCH_CWD, effort="low",
                                     permission_mode="manual"))
        check("seed: an explicit manual launch reads as manual",
              c.model_badge() == "Opus 5.6 · low · manual", c.model_badge())
        for agent in (a, b, c):
            agent.deleteLater()
    finally:
        for path, before in saved.items():
            if before is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(before)
        providers._JSON_CACHE.clear()


def test_narrow_header_drops_words_not_letters():
    """A narrow integrator card clipped its header chips mid-word: "Opus 5.5
    · high ·" and "10% of 1", which read as one percent of a one-token window.
    The header now shortens its chips by whole words, in a fixed order, before
    Qt squeezes anything: the summary to its clipboard, then the integrator's
    role word, the model chip's mode and effort, the badge's " of 1M", and
    the lane counts down to the icon."""
    from PySide6.QtWidgets import QApplication
    from app import ui_theme
    from app.terminal_agent import TerminalAgent
    from app.process_worker import AgentKind, build_spec
    from app.widgets.terminal_card import TerminalCard

    app = QApplication.instance() or QApplication([])
    was_qss = app.styleSheet()
    app.setStyleSheet(ui_theme.build_qss())

    a = TerminalAgent(build_spec(AgentKind.CLAUDE, "Agent 10", cwd=SCRATCH_CWD,
                                 model="opus", effort="high"))
    a.set_live_model("Opus 5.5", "high", "auto")
    a.set_token_usage(100_000, 1_000_000)
    a.set_task("Ship the finished lanes")
    card = TerminalCard(a)
    a.spec.lane = {"branch": "hive/agent-10-test"}
    card.integration_info = lambda _ag: {"integrator": True}
    card.refresh_lane()
    card.show()

    def chips():
        return (card.model_label.text(), card.lane_mark.shown_text(),
                card.token_label.text())

    seen = []
    clipped = []
    for w in range(900, 299, -10):
        card.resize(w, 300)
        pump(15)
        seen.append(chips())
        for name, wid in (("model", card.model_label),
                          ("lane", card.lane_mark),
                          ("tokens", card.token_label),
                          ("title", card.title)):
            if wid.width() < wid.sizeHint().width():
                clipped.append((w, name, wid.width(), wid.sizeHint().width()))
    check("narrow header: no chip is ever narrower than its text",
          clipped == [], clipped[:5])
    check("narrow header: a wide card shows every chip whole",
          seen[0] == ("Opus 5.5 · high · auto", "integrator", "10% of 1M"),
          seen[0])
    forms = {"model": ["Opus 5.5 · high · auto", "Opus 5.5 · high",
                       "Opus 5.5"],
             "lane": ["integrator", ""], "tokens": ["10% of 1M", "10%"]}
    check("narrow header: every chip shows one of its whole-word forms",
          all(m in forms["model"] and ln in forms["lane"]
              and t in forms["tokens"] for m, ln, t in seen),
          sorted(set(seen)))
    order = []
    for prev, cur in zip(seen, seen[1:]):
        for i, name in enumerate(("model", "lane", "tokens")):
            if prev[i] != cur[i]:
                order.append((name, cur[i]))
    firsts = [next((k for k, (n, _t) in enumerate(order) if n == name), -1)
              for name in ("lane", "model", "tokens")]
    check("narrow header: the role word goes first, then the mode, then "
          "the window size", -1 not in firsts and firsts == sorted(firsts),
          order)
    check("narrow header: the chips' full text survives the squeeze",
          card.model_label.full_text() == "Opus 5.5 · high · auto"
          and card.lane_mark.text() == "integrator"
          and card.token_label.full_text() == "10% of 1M",
          (card.model_label.full_text(), card.lane_mark.text(),
           card.token_label.full_text()))
    # Qt gives the layout a resize before the header's filter: the fit must
    # redo the layout itself, not leave a squeezed frame for a posted request
    card.resize(900, 300)
    pump(30)
    card.resize(420, 300)
    QApplication.sendPostedEvents(card, 0)   # the top level's own resize
    squeezed = [(name, wid.width(), wid.sizeHint().width())
                for name, wid in (("model", card.model_label),
                                  ("lane", card.lane_mark),
                                  ("tokens", card.token_label))
                if wid.isVisible() and wid.width() < wid.sizeHint().width()]
    check("narrow header: one resize leaves no chip squeezed before any "
          "posted layout request runs", squeezed == [], squeezed)
    card.resize(900, 300)
    pump(30)
    check("narrow header: widening the card brings every word back",
          chips() == ("Opus 5.5 · high · auto", "integrator", "10% of 1M"),
          chips())
    # a settled header must not keep re-fitting: each fit that changed a chip
    # posts a layout request, and only a fit that changes nothing ends that
    fits = []
    real_fit = card._fit_header
    card._fit_header = lambda: (fits.append(1), real_fit())
    card.resize(420, 300)
    pump(30)
    fits.clear()
    pump(120)
    check("narrow header: a settled header stops re-fitting", fits == [],
          len(fits))

    card.detach()
    card.close()
    a.deleteLater()
    app.setStyleSheet(was_qss)


def test_repo_activity_cache():
    """The Open repo dropdown shows a cached list at once. The fetch runs
    in the background (prefetch, or a click on a stale copy), a failed
    refresh keeps the last good list, and a folder change drops it."""
    import inspect
    from PySide6.QtWidgets import QApplication

    import main as main_mod
    from app import repo_activity
    from app.session_store import SessionStore
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)

    def wait_idle(win):
        for _ in range(100):
            if not win._repo_activity_busy:
                return
            pump(20)

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-repoact-"))
    pa, pb = tmp / "a", tmp / "b"
    pa.mkdir(); pb.mkdir()
    store = SessionStore(path=tmp / "s.json")
    win = create_main_window(store)
    calls = []
    answer = {"error": ""}

    def fake_fetch(path):
        calls.append(path)
        if answer["error"]:
            return {"pull_requests": [], "commits": [], "repo_url": "",
                    "error": answer["error"]}
        return {"pull_requests": [{"number": 7, "title": "Seven",
                                   "state": "open", "merged": False,
                                   "url": "https://github.com/o/r/pull/7"}],
                "commits": [{"sha": "abcdef1234", "message": "first line",
                             "url": "https://github.com/o/r/commit/abc"}],
                "error": "", "repo_url": "https://github.com/o/r"}

    win._repo_activity_fetch = fake_fetch
    mgr = win.manager
    wa = mgr.workspaces[0]
    mgr.set_workspace_path(wa.id, str(pa))
    wb = mgr.create_workspace("B", str(pb))
    mgr.set_active(wb.id)
    page = win._pages[wa.id]

    def labels():
        return [a.text() for a in page.repo_activity_menu.actions()
                if a.text()]

    check("repo activity: the menu opens on a loading line before any fetch",
          labels() == ["Loading recent GitHub activity…"], labels())

    win._prefetch_repo_activity()
    wait_idle(win)
    check("repo activity: prefetch fetches every workspace, the visible "
          "one first", calls == [str(pb), str(pa)], calls)
    check("repo activity: the prefetched list is in the menu",
          "#7  Seven" in labels(), labels())

    menu_actions = page.repo_activity_menu.actions()
    page.repoActivityRequested.emit(wa.id)
    pump(30)
    check("repo activity: a click on a fresh copy fetches nothing",
          len(calls) == 2, calls)

    win._repo_activity[wa.id]["at"] -= repo_activity.STALE_AFTER_S + 1
    page.repoActivityRequested.emit(wa.id)
    wait_idle(win)
    check("repo activity: a click on a stale copy refreshes it",
          calls[2:] == [str(pa)], calls)
    check("repo activity: an unchanged refresh leaves the menu untouched",
          page.repo_activity_menu.actions() == menu_actions)

    answer["error"] = "Could not load GitHub activity: HTTP Error 403"
    win._repo_activity[wa.id]["at"] -= repo_activity.STALE_AFTER_S + 1
    page.repoActivityRequested.emit(wa.id)
    wait_idle(win)
    check("repo activity: a failed refresh keeps the last good list",
          "#7  Seven" in labels(), labels())
    page.repoActivityRequested.emit(wa.id)
    wait_idle(win)
    check("repo activity: after a failed refresh the next click retries",
          len(calls) == 5, calls)

    mgr.set_workspace_path(wa.id, str(pb))
    check("repo activity: a new folder drops the old list",
          wa.id not in win._repo_activity
          and labels() == ["Loading recent GitHub activity…"], labels())
    page.repoActivityRequested.emit(wa.id)
    wait_idle(win)
    check("repo activity: an error with nothing cached shows the error",
          labels() == [answer["error"]], labels())
    page.repoActivityRequested.emit(wa.id)
    wait_idle(win)
    check("repo activity: an error is never treated as fresh",
          len(calls) == 7, calls)

    check("repo activity: create_main_window never starts the prefetch",
          "start_repo_activity_prefetch"
          not in inspect.getsource(main_mod.create_main_window))
    src = inspect.getsource(main_mod.main)
    check("repo activity: main() starts it last, after the startup recovery",
          src.find("start_repo_activity_prefetch")
          > src.find("recover_blocked_at_startup") > 0)

    win.close()
    pump(100)
    shutil.rmtree(tmp, ignore_errors=True)


@outside_git()
def test_repo_connect():
    """A folder with no origin remote gets Connect to repo with the ▾
    greyed; Connect checks the repository can be reached (a private one the
    user can't read is refused, the folder untouched), runs git init when
    the folder is no repository, adds origin, and the header turns back
    into Open repo."""
    from PySide6.QtWidgets import QApplication, QDialog

    from app import repo_activity
    from app.session_store import SessionStore
    from app.widgets import main_window as mw_mod
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)

    def git(*args):
        subprocess.run(["git", *args], capture_output=True, check=True,
                       creationflags=0x08000000)

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-repoconn-"))
    plain, bare, github, other = (tmp / n for n in
                                  ("plain", "bare", "github", "other"))
    for folder in (plain, bare, github, other):
        folder.mkdir()
    git("init", "-q", str(bare))
    git("init", "-q", str(github))
    git("-C", str(github), "remote", "add", "origin",
        "git@github.com:o/r.git")
    git("init", "-q", str(other))
    git("-C", str(other), "remote", "add", "origin",
        "https://gitlab.com/o/r.git")

    # --- the Qt-free half -------------------------------------------------
    check("repo connect: github_repo_url wants exactly owner/repo",
          repo_activity.github_repo_url("https://github.com/o/r.git")
          == "https://github.com/o/r"
          and repo_activity.github_repo_url("https://github.com/o") == ""
          and repo_activity.github_repo_url("https://gitlab.com/o/r") == "")
    check("repo connect: a malformed URL typed into Connect is refused, "
          "never raised",
          repo_activity.github_repo_url("https://[") == ""
          and repo_activity.browser_url("ssh://[x") == "")
    states = {name: repo_activity.repo_state(str(tmp / name))
              for name in ("plain", "bare", "github", "other", "missing")}
    check("repo connect: repo_state reads each kind of folder",
          states == {"plain": "none", "bare": "none", "github": "github",
                     "other": "other", "missing": ""}, states)
    quick = {name: repo_activity.config_has_origin(str(tmp / name))
             for name in ("plain", "bare", "github", "other", "missing")}
    check("repo connect: config_has_origin agrees, from files alone",
          quick == {"plain": False, "bare": False, "github": True,
                    "other": True, "missing": None}, quick)

    calls = []
    reach = {"rc": 0, "out": ""}

    def runner(argv, timeout):
        calls.append(argv[1:3] if argv[1] != "-C" else argv[3:5])
        if argv[1] == "ls-remote":
            return reach["rc"], reach["out"]
        r = subprocess.run(argv, capture_output=True, text=True,
                           creationflags=0x08000000)
        return r.returncode, r.stdout + r.stderr

    err = repo_activity.connect_origin(str(plain), "https://github.com/o",
                                       runner)
    check("repo connect: a URL without a repository is refused before git",
          err and calls == [], (err, calls))
    reach.update(rc=128, out="remote: Repository not found.")
    err = repo_activity.connect_origin(str(plain), "https://github.com/o/p",
                                       runner)
    check("repo connect: an unreachable (private) repository is refused "
          "with git's reason",
          err.startswith(repo_activity.NO_ACCESS_TEXT)
          and "Repository not found" in err, err)
    check("repo connect: ...and the folder is left as it was",
          calls == [["ls-remote", "--heads"]]
          and not (plain / ".git").exists(), calls)
    # a folder inside a parent's repository: Connect would have added
    # origin to the parent, and the sync after it checked GitHub's files
    # out into the parent folder
    inner = bare / "inner"
    inner.mkdir()
    calls.clear()
    reach.update(rc=0, out="")
    err = repo_activity.connect_origin(str(inner), "https://github.com/o/p",
                                       runner)
    check("repo connect: a folder inside another repository is refused "
          "before git, and the parent gets no origin",
          "inside another git repository" in err and calls == []
          and repo_activity.repo_state(str(bare)) == "none"
          and not (inner / ".git").exists(), (err, calls))

    # --- the header -------------------------------------------------------
    store = SessionStore(path=tmp / "s.json")
    win = create_main_window(store)
    mgr = win.manager
    ws = mgr.workspaces[0]
    page = win._pages[ws.id]

    def settle():
        for _ in range(150):
            if not win._repo_state_busy:
                return
            pump(20)

    # a label that changed after the first layout re-laid the header out
    # and resized every agent's terminal (the pty width test)
    first = {name: win._pages[mgr.create_workspace(
                 name, str(tmp / name)).id].repo_btn.text()
             for name in ("plain", "bare", "github")}
    check("repo connect: each page has its final label the moment it "
          "exists, before the probe answers",
          first == {"plain": "Connect to repo", "bare": "Connect to repo",
                    "github": "Open repo"}, first)
    settle()
    mgr.set_active(ws.id)

    mgr.set_workspace_path(ws.id, str(plain))
    settle()
    check("repo connect: a folder with no repository offers Connect to repo",
          page.repo_btn.text() == "Connect to repo"
          and not page.repo_activity_btn.isEnabled(),
          (page.repo_btn.text(), page.repo_activity_btn.isEnabled()))

    # a probe asked for while one is in flight (a Connect finishing while
    # an activation probe still runs) is not dropped: the answer in flight
    # predates the change and must not stick
    import threading
    gate = threading.Event()
    answers_seen = []

    def gated(path):
        if not answers_seen:
            answers_seen.append("none")
            gate.wait(5)
            return repo_activity.STATE_NONE
        answers_seen.append("github")
        return repo_activity.STATE_GITHUB

    win._repo_state_probe = gated
    win._probe_repo_state([ws.id])
    win._probe_repo_state([ws.id])
    gate.set()
    settle()
    win._repo_state_probe = repo_activity.repo_state
    check("repo connect: a probe asked for mid-flight runs after it, so a "
          "stale answer never sticks",
          answers_seen == ["none", "github"]
          and page.repo_btn.text() == "Open repo", answers_seen)

    mgr.set_workspace_path(ws.id, str(github))
    settle()
    check("repo connect: a GitHub origin gets Open repo and its dropdown",
          page.repo_btn.text() == "Open repo"
          and page.repo_activity_btn.isEnabled())
    mgr.set_workspace_path(ws.id, str(other))
    settle()
    check("repo connect: any other origin keeps Open repo (never offers to "
          "replace it)", page.repo_btn.text() == "Open repo")

    # the dialog and the warning are modal: stand-ins answer for the user
    dialogs = []
    answers = []

    class FakeDialog:
        def __init__(self, folder, url="", parent=None):
            dialogs.append((folder, url))

        def exec(self):
            return (QDialog.DialogCode.Accepted if answers.pop(0)
                    else QDialog.DialogCode.Rejected)

        def url(self):
            return "https://github.com/o/new.git"

    warnings = []
    real_dialog = mw_mod.ConnectRepoDialog
    real_warning = mw_mod.QMessageBox.warning
    mw_mod.ConnectRepoDialog = FakeDialog
    mw_mod.QMessageBox.warning = staticmethod(
        lambda *a, **k: warnings.append(a[2] if len(a) > 2 else ""))
    win._repo_connect_runner = runner
    try:
        mgr.set_workspace_path(ws.id, str(plain))
        settle()

        def finish():
            for _ in range(150):
                if win._connect_progress is None:
                    break
                pump(20)
            settle()

        calls.clear()
        reach.update(rc=128, out="remote: Repository not found.")
        answers[:] = [True, False]
        page.repo_btn.click()
        finish()
        check("repo connect: a refused connect says why and reopens the "
              "dialog with the same URL",
              len(warnings) == 1
              and repo_activity.NO_ACCESS_TEXT in warnings[0]
              and dialogs[-1] == (str(plain), "https://github.com/o/new.git"),
              (warnings, dialogs))
        check("repo connect: ...and the header still offers Connect",
              page.repo_btn.text() == "Connect to repo")

        calls.clear()
        reach.update(rc=0, out="")
        answers[:] = [True]
        page.repo_btn.click()
        finish()
        check("repo connect: a reachable repository: git init, then origin",
              calls == [["ls-remote", "--heads"], ["init"],
                        ["remote", "add"]], calls)
        check("repo connect: the header turns into Open repo with its dropdown",
              page.repo_btn.text() == "Open repo"
              and page.repo_activity_btn.isEnabled()
              and repo_activity.origin_url(str(plain))
              == "https://github.com/o/new")
        check("repo connect: the new repository lights up the Lanes toggle",
              page.lanes_box.isVisibleTo(page))
    finally:
        mw_mod.ConnectRepoDialog = real_dialog
        mw_mod.QMessageBox.warning = real_warning

    win.close()
    pump(100)
    shutil.rmtree(tmp, ignore_errors=True)



def test_perf_stall_probe():
    """PERF stall (app/perf_audit.py): a 50 ms timer that measures its own
    lateness names the longest feed and paint inside a gap over 150 ms. The
    factory the suite shares never arms it; main.py does."""
    import inspect
    import re
    from types import SimpleNamespace

    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication

    import main as main_mod
    from app import perf_audit
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from app.widgets import terminal_view as tv
    from main import create_main_window

    QApplication.instance() or QApplication([])

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-perf-"))
    log = tmp / "s.log"

    def perf_lines():
        if not log.exists():
            return []
        return [ln for ln in log.read_text(encoding="utf-8").splitlines()
                if " PERF " in ln]

    try:
        win = create_main_window(SessionStore(path=tmp / "s.json"))
        win.show()
        ws = win.manager.workspace(win.manager.active_id)
        agent = win.manager.add_terminal(
            ws.id, build_spec(AgentKind.CLAUDE, "Stall Probe",
                              cwd=SCRATCH_CWD, pty=True), autostart=False)
        pump(200)
        stall_timers = [t for t in win.findChildren(QTimer, "perfStallTimer")
                        if t.isActive()]
        check("perf: create_main_window writes no PERF line",
              perf_lines() == [], perf_lines())
        check("perf: ...and starts no stall timer",
              win._stall_probe is None and not stall_timers, stall_timers)
        check("perf: only main() arms the probe and writes the startup line",
              "arm_stall_probe" in inspect.getsource(main_mod.main)
              and "phases.write" in inspect.getsource(main_mod.main)
              and "arm_stall_probe" not in
              inspect.getsource(main_mod.create_main_window))

        view = win._pages[ws.id].card_for(agent.id).terminal
        real_feed_screen = view._feed_screen

        def slow_feed_screen(data):
            time.sleep(0.3)      # the feed that holds the event loop
            real_feed_screen(data)

        view._feed_screen = slow_feed_screen
        win.arm_stall_probe()
        check("perf: arm_stall_probe starts the 50 ms timer",
              win._stall_probe.is_running())
        QTimer.singleShot(0, lambda: view.feed("x" * 5000))
        pump(400)
        view._feed_screen = real_feed_screen
        named = [ln for ln in perf_lines()
                 if "PERF stall gap=" in ln and "agent=Stall Probe" in ln]
        check("perf: a 300 ms feed writes exactly one stall line naming it",
              len(named) == 1, perf_lines())
        fields = dict(re.findall(r"(\w+)=(\d+)", named[0])) if named else {}
        check("perf: the line holds the gap, the feed's ms and its size",
              int(fields.get("gap", 0)) >= 290
              and 290 <= int(fields.get("feed", 0)) <= int(fields["gap"])
              and fields.get("feed_chars") == "5000", fields)

        # paint keeps its longest call since the last tick (no events run
        # between these lines, so no tick resets it). The feed's own hook is
        # proven by the stall line above.
        tv._perf_feed_s = tv._perf_paint_s = 0.0
        view.repaint()
        check("perf: paintEvent records itself as the longest paint",
              tv._perf_paint_view is view and tv._perf_paint_s > 0)
        win.close()
        pump(50)
        check("perf: closing the window stops the probe",
              not win._stall_probe.is_running())

        # the rate limit, on a hand-driven clock: no wall time involved
        lines = []
        now = [100.0]
        probe = perf_audit.StallProbe(SimpleNamespace(audit=lines.append),
                                      lambda v: "Fake Agent",
                                      clock=lambda: now[0])
        probe.start()
        probe._timer.stop()      # driven by hand from here
        check("perf: starting resets the longest feed and paint",
              tv._perf_feed_view is None and tv._perf_paint_view is None)
        for _ in range(20):
            now[0] += perf_audit.TICK_MS / 1000
            probe._tick()
        check("perf: on-time ticks write nothing", lines == [], lines)
        for i in range(20):
            tv._perf_feed_s, tv._perf_feed_len = 0.18, 64
            tv._perf_feed_view = view
            now[0] += 0.2 + i / 1000
            probe._tick()
        stalls = [ln for ln in lines if ln.startswith("PERF stall gap=")]
        check("perf: a burst of 20 stalls writes no more than the limit",
              len(stalls) == perf_audit.STALL_LIMIT == len(lines), lines)
        check("perf: a fake stall line names the feed",
              all("feed=180 feed_chars=64 agent=Fake Agent" in ln
                  for ln in stalls), stalls)
        # a tick resets the longest feed: the next window's stall, with no
        # feed in it, names none (checked below)
        while now[0] < 100.0 + perf_audit.STALL_WINDOW_S + 2:
            now[0] += perf_audit.TICK_MS / 1000
            probe._tick()
        check("perf: the window's end reports what it suppressed",
              lines[perf_audit.STALL_LIMIT:]
              == ["PERF stall suppressed=15 worst_gap=219"],
              lines[perf_audit.STALL_LIMIT:])
        now[0] += 0.5
        probe._tick()
        check("perf: a stall in the next window is written again",
              len(lines) == perf_audit.STALL_LIMIT + 2
              and lines[-1].startswith("PERF stall gap=500 paint=0 grid=-")
              and lines[-1].endswith("feed=0 feed_chars=0 agent=-"),
              lines[-1:])
        for _ in range(perf_audit.STALL_LIMIT):
            now[0] += 0.3
            probe._tick()
        probe.stop()
        check("perf: stopping reports a count still pending",
              lines[-1] == "PERF stall suppressed=1 worst_gap=300", lines[-1:])
        failing = perf_audit.StallProbe(
            SimpleNamespace(audit=lambda _l: 1 / 0), lambda v: "",
            clock=lambda: now[0])
        failing.start()
        failing._timer.stop()
        now[0] += 1.0
        failing._tick()
        failing.stop()
        check("perf: a failed write is swallowed", True)
    finally:
        perf_audit.StallProbe._reset_max()   # drop the closed view
        shutil.rmtree(tmp, ignore_errors=True)


def test_perf_hang_stack():
    """PERF hang (app/perf_audit.py): the 95 s "Not Responding" after a
    0.48.0 launch left only `PERF stall gap=95517` with feed and paint near
    20 ms, so nothing said where the GUI thread was. the Python sampler dumps
    every stack while the thread is still stuck, and the tick that ends the
    stall writes the GUI thread's frames to session.log."""
    from unittest.mock import patch
    import threading
    from types import SimpleNamespace

    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication

    from app import perf_audit
    from app.session_store import SessionStore
    from main import create_main_window

    QApplication.instance() or QApplication([])

    # the fold, on a dump shaped like faulthandler's own
    root = r"C:\hive"
    dump = (
        "Timeout (0:00:03)!\n"
        "Thread 0x00002134 (most recent call first):\n"
        '  File "C:\\Python311\\Lib\\threading.py", line 320 in wait\n'
        "\n"
        "Thread 0x000052f0 (most recent call first):\n"
        '  File "C:\\Python311\\Lib\\subprocess.py", line 1209 in wait\n'
        '  File "C:\\Python311\\Lib\\subprocess.py", line 1500 in _communicate\n'
        f'  File "{root}\\app\\lanes.py", line 140 in _subprocess_git\n'
        f'  File "{root}\\.venv\\Lib\\site-packages\\x.py", line 5 in shim\n'
        f'  File "{root}\\app\\widgets\\main_window.py", line 99 in _on_x\n'
        '  File "<frozen importlib._bootstrap>", line 241 in _call\n'
        f'  File "{root}\\main.py", line 382 in main\n')
    want = ("subprocess.py:1209 wait < .. < app/lanes.py:140 _subprocess_git"
            " < .. < app/widgets/main_window.py:99 _on_x < .. < main.py:382 main")
    got = perf_audit.gui_stack(dump, 0x52F0, root)
    check("perf hang: the fold keeps our frames and folds library runs",
          got == want, got)
    check("perf hang: another thread's frames are not the GUI thread's",
          perf_audit.gui_stack(dump, 0x2134, root)
          == "threading.py:320 wait"
          and perf_audit.gui_stack(dump, 0x1, root) == "",
          perf_audit.gui_stack(dump, 0x2134, root))
    newer = dump + (
        "Timeout (0:00:03)!\n"
        "Current thread 0x000052f0 (most recent call first):\n"
        f'  File "{root}\\main.py", line 382 in main\n')
    check("perf hang: the newest dump in the file wins",
          perf_audit.gui_stack(newer, 0x52F0, root) == "main.py:382 main",
          perf_audit.gui_stack(newer, 0x52F0, root))
    deep = "Thread 0x00000007 (most recent call first):\n" + "".join(
        f'  File "{root}\\app\\a.py", line {n} in f{n}\n' for n in range(40))
    parts = perf_audit.gui_stack(deep, 7, root).split(" < ")
    check("perf hang: a deep stack is cut to HANG_FRAMES, innermost first",
          len(parts) == perf_audit.HANG_FRAMES and parts[0] == "app/a.py:0 f0"
          and parts[-1] == "..", parts[-2:])
    # a library run as the last part the cut keeps: one marker, not
    # ".. < .."
    cut_at = perf_audit.HANG_FRAMES - 2
    lib = "Thread 0x00000007 (most recent call first):\n" + "".join(
        f'  File "{root}\\app\\a.py", line {n} in f{n}\n'
        if n != cut_at else '  File "C:\\Python311\\Lib\\x.py", line 1 in y\n'
        for n in range(40))
    parts = perf_audit.gui_stack(lib, 7, root).split(" < ")
    check("perf hang: the cut never doubles the '..' marker",
          parts[-1] == ".." and parts[-2] != "..", parts[-3:])

    # a real dump from a root with a non-ASCII character: faulthandler
    # escapes it ("\xe9"), and our frames must still read as our own
    import importlib.util
    odd_root = Path(tempfile.mkdtemp(prefix="ai-hive-hang-\u00e9-"))
    try:
        (odd_root / "pkg").mkdir()
        (odd_root / "pkg" / "mod.py").write_text(
            "import faulthandler\n"
            "def dump_here(fh):\n"
            "    faulthandler.dump_traceback(file=fh, all_threads=True)\n",
            encoding="utf-8")
        spec = importlib.util.spec_from_file_location(
            "hang_odd_mod", odd_root / "pkg" / "mod.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with open(odd_root / "dump.txt", "w+b") as fh:
            mod.dump_here(fh)
            fh.seek(0)
            text = fh.read().decode("utf-8", "replace")
        got = perf_audit.gui_stack(text, threading.get_ident(), str(odd_root))
        check("perf hang: a non-ASCII root still names our own frames",
              "\\xe9" in text and got.startswith("pkg/mod.py:3 dump_here"),
              got)
    finally:
        shutil.rmtree(odd_root, ignore_errors=True)

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-hang-"))
    dump_path = tmp / "hang.log"
    real_max = perf_audit.HANG_DUMP_MAX
    probes = []
    try:
        # live: a real block, a real sampler dump, a real fold
        dump_path.write_text("a dump from a run that was killed\n",
                             encoding="utf-8")
        lines = []
        probe = perf_audit.StallProbe(SimpleNamespace(audit=lines.append),
                                      lambda v: "", dump_path=str(dump_path),
                                      hang_s=0.6)
        probes.append(probe)
        with patch("faulthandler.dump_traceback_later") as native:
            probe.start()
            check("perf hang: never arm the native watchdog", not native.called)
        check("perf hang: a start keeps an unfolded dump as hang.log.1",
              (tmp / "hang.log.1").read_text(encoding="utf-8")
              == "a dump from a run that was killed\n"
              and not dump_path.exists())

        def stuck_in_test_hang():
            time.sleep(1.2)

        pump(300)
        QTimer.singleShot(0, stuck_in_test_hang)
        pump(400)
        pump(200)   # the quit above may run before the tick after the block
        hangs = [ln for ln in lines if ln.startswith("PERF hang gap=")]
        check("perf hang: a 1.2 s block writes one hang line",
              len(hangs) == 1, lines)
        line = hangs[0] if hangs else ""
        gap = int(line.split("gap=")[1].split()[0]) if line else 0
        frames = line.partition(" stack=")[2].split(" < ")
        check("perf hang: ...with the gap and the blocking frame first",
              gap >= 1150
              and frames[0].startswith("tests/smoke/window.py:")
              and frames[0].endswith(" stuck_in_test_hang")
              and any(f.endswith(" pump") for f in frames), line)
        text = dump_path.read_text(encoding="utf-8")
        check("perf hang: one snapshot includes GUI and sampler stacks",
              text.count("Timeout (") == 1 and "stuck_in_test_hang" in text
              and "_thread_dump" in text)
        pump(200)
        check("perf hang: a dump is folded once",
              len([ln for ln in lines if ln.startswith("PERF hang")]) == 1,
              lines)

        # a block the stop() lands in: no tick folds it, the stop does
        time.sleep(1.2)
        probe.stop()
        tail = lines[-1] if lines else ""
        check("perf hang: stop folds a dump no tick reached",
              tail.startswith("PERF hang gap=")
              and int(tail.split("gap=")[1].split()[0]) >= 1150
              and " test_perf_hang_stack" in tail, tail)
        size = dump_path.stat().st_size
        time.sleep(0.9)
        check("perf hang: a stopped probe leaves the watchdog off",
              dump_path.stat().st_size == size)

        # the caps, on a hand-driven clock with fake dumps
        lines.clear()
        now = [500.0]
        perf_audit.HANG_DUMP_MAX = 4096
        capped = perf_audit.StallProbe(SimpleNamespace(audit=lines.append),
                                       lambda v: "", clock=lambda: now[0],
                                       dump_path=str(dump_path), hang_s=60)
        probes.append(capped)
        capped.start()
        capped._timer.stop()
        me = capped._gui_ident
        for i in range(perf_audit.HANG_LIMIT + 2):
            fake = (f"Thread 0x{me:08x} (most recent call first):\n"
                    f'  File "{perf_audit._ROOT}{os.sep}app{os.sep}x.py",'
                    f" line {i} in f\n").encode() + b"#" * 300 + b"\n"
            capped._record_hang(capped._last, fake.decode())
            now[0] += 2.0
            capped._tick()
        # the same ticks write PERF stall lines too
        hangs = [ln for ln in lines if ln.startswith("PERF hang")]
        check("perf hang: no more than HANG_LIMIT lines a run",
              len(hangs) == perf_audit.HANG_LIMIT
              and all(ln.startswith("PERF hang gap=2000 ") for ln in hangs)
              and hangs[0].endswith("stack=app/x.py:0 f")
              and hangs[-1].endswith(
                  f"stack=app/x.py:{perf_audit.HANG_LIMIT - 1} f"),
              hangs[:1] + hangs[-1:])
        text = dump_path.read_text(encoding="utf-8")
        check("perf hang: a dump file past its cap drops the older dumps",
              len(text) <= perf_audit.HANG_DUMP_MAX + 1024
              and "line 0 in f" not in text
              and f"line {perf_audit.HANG_LIMIT + 1} in f" in text,
              len(text))
        capped.stop()
        check("perf hang: stopping reports what the limit held back",
              lines[-1] == "PERF hang suppressed=2", lines[-1:])

        # Losing the dump file cannot cost the summary or the next sample.
        lines.clear()
        failing = perf_audit.StallProbe(SimpleNamespace(audit=lines.append),
                                        lambda v: "", clock=lambda: now[0],
                                        dump_path=str(tmp), hang_s=0.2)
        probes.append(failing)
        failing.start()
        failing._timer.stop()
        now[0] += 40
        time.sleep(0.2)
        failing._tick()
        hangs = [ln for ln in lines if ln.startswith("PERF hang gap=")]
        check("perf hang: unavailable file still reports the gap",
              len(hangs) == 1 and "gap=40000" in hangs[0]
              and "test_perf_hang_stack" in hangs[0], lines)
        failing.stop()

        # the window passes the dump file beside its session file
        win = create_main_window(SessionStore(path=tmp / "s.json"))
        win.arm_stall_probe()
        probes.append(win._stall_probe)
        check("perf hang: the window's probe dumps to hang.log",
              win._stall_probe._dump_path == str(tmp / "hang.log")
              and win._stall_probe._sampler.is_alive())
        win.close()
        pump(50)
        check("perf hang: closing the window stops the sampler",
              win._stall_probe._sampler is None)
    finally:
        perf_audit.HANG_DUMP_MAX = real_max
        for p in probes:
            try:
                p.stop()
            except RuntimeError:        # its window took it along
                pass
        shutil.rmtree(tmp, ignore_errors=True)

def test_perf_sections():
    """PERF stall top= (app/perf_sections.py): 110 of 129 stalls on the
    user's machine named neither feed nor paint. A named section charges its
    own time (exclusive of the sections inside it) to the tick it ran in,
    and the stall line names the two biggest over TOP_MS."""
    import gc
    import threading
    from types import SimpleNamespace

    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication

    from app import perf_audit
    from app import perf_sections as ps
    from app.perf_sections import perf_section

    QApplication.instance() or QApplication([])
    real_clock = ps._clock
    real_init = subprocess.Popen.__init__
    t = [1000.0]
    try:
        # exclusive time on a hand-driven clock
        ps._clock = lambda: t[0]
        with perf_section("off"):
            t[0] += 1.0
        check("perf sections: nothing counts while disarmed",
              ps.take() == {} and not ps.armed())
        ps.arm()
        with perf_section("outer"):
            t[0] += 0.010
            with perf_section("inner"):
                t[0] += 0.030
            ps.add("feed", 0.004)
            t[0] += 0.005
        got = ps.take()
        check("perf sections: nested time goes to the inner section only",
              {k: round(v, 6) for k, v in got.items()}
              == {"outer": 0.011, "inner": 0.03, "feed": 0.004}, got)
        check("perf sections: a take starts again from nothing",
              ps.take() == {})

        # a gc inside a feed: the feed times itself whole, the gc callback
        # charged its part already, so feed gets only the rest
        with perf_section("outer"):
            c0 = ps.charged()
            ps.add("gc", 0.080)
            ps.add("feed", 0.120, ps.charged() - c0)
            t[0] += 0.130
        got = ps.take()
        check("perf sections: a gc inside a feed is never counted twice",
              {k: round(v, 6) for k, v in got.items()}
              == {"gc": 0.08, "feed": 0.04, "outer": 0.01}, got)

        with perf_section("modal"):
            t[0] += 0.100
            first = ps.take()       # a tick inside a nested event loop
            t[0] += 0.040
            with perf_section("inside"):
                t[0] += 0.020
        second = ps.take()
        check("perf sections: an open section is charged up to each tick",
              round(first.get("modal", 0), 6) == 0.1, first)
        check("perf sections: ...and never again for time before it",
              {k: round(v, 6) for k, v in second.items()}
              == {"modal": 0.04, "inside": 0.02}, second)

        @perf_section("deco")
        def work(a, b=2):
            t[0] += 0.050
            return a + b
        check("perf sections: the decorator passes arguments and result",
              work(1, b=5) == 6 and work.__name__ == "work")
        check("perf sections: ...and times the call",
              round(ps.take().get("deco", 0), 6) == 0.05)

        def elsewhere():
            with perf_section("thread"):
                t[0] += 1.0
            ps.add("thread_add", 1.0)
        th = threading.Thread(target=elsewhere)
        th.start()
        th.join()
        check("perf sections: another thread's sections are not counted",
              ps.take() == {})
        try:
            with perf_section("raises"):
                t[0] += 0.030
                raise KeyError("x")
        except KeyError:
            pass
        check("perf sections: a section that raises is still charged",
              round(ps.take().get("raises", 0), 6) == 0.03)
        check("perf sections: top() keeps the two biggest over the floor",
              ps.top({"a": 0.05, "b": 0.019, "c": 0.2, "d": 0.03}, 0.02)
              == [("c", 0.2), ("a", 0.05)])

        # the hooks, on the real clock
        ps._clock = real_clock
        ps.take()
        gc.collect()
        check("perf sections: a gc collection is named gc",
              ps.take().get("gc", 0) > 0)
        check("perf sections: arming wraps Popen",
              subprocess.Popen.__init__ is not real_init)
        subprocess.run([sys.executable, "-c", "pass"], capture_output=True,
                       timeout=60)
        check("perf sections: a subprocess on the GUI thread is named",
              ps.take().get("subprocess", 0) > 0.001)

        owner = object()
        ps.arm(owner=owner)
        ps.disarm(owner=object())
        check("perf sections: only the probe that armed it disarms it",
              ps.armed())
        ps.disarm(owner=owner)
        check("perf sections: disarming puts Popen back",
              not ps.armed() and subprocess.Popen.__init__ is real_init
              and real_init.__name__ == "__init__")
        with perf_section("after"):
            pass
        check("perf sections: nothing counts after disarm", ps.take() == {})

        # end to end: a real probe, a real timer, a slow section
        lines = []
        probe = perf_audit.StallProbe(SimpleNamespace(audit=lines.append),
                                      lambda v: "")

        def slow_save():
            with perf_section("fake_save"):
                time.sleep(0.3)
        probe.start()
        try:
            pump(150)
            QTimer.singleShot(0, slow_save)
            pump(450)
        finally:
            probe.stop()
        stalls = [ln for ln in lines if ln.startswith("PERF stall gap=")]
        named = [ln for ln in stalls if " top=fake_save:" in ln]
        check("perf sections: a 300 ms section is named on the stall line",
              len(named) == 1, lines)
        import re
        fields = dict(re.findall(r"(\w+)=(\S+)", named[0])) if named else {}
        top_ms = int(fields.get("top", "x:0").split(",")[0].split(":")[1])
        check("perf sections: ...with its time",
              290 <= top_ms <= int(fields.get("gap", 0)), fields)
        check("perf sections: the line keeps the old fields in order",
              re.match(r"PERF stall gap=\d+ paint=\d+ grid=\S+ top=\S+ "
                       r"at=\S+ feed=\d+ feed_chars=\d+ agent=", named[0]
                       if named else ""), named)
        check("perf sampler: at= names where the GUI thread was",
              "tests/smoke/window.py:" in fields.get("at", "")
              and fields.get("at", "").endswith(":slow_save"), fields)
        check("perf sections: stopping the probe disarms them",
              not ps.armed() and subprocess.Popen.__init__ is real_init)
    finally:
        ps._clock = real_clock
        ps.disarm()


def test_perf_section_overhead():
    """The probe stays cheap: a tick with nothing stalled, the sampler's
    idle look and a hundred sections in one tick cost under 1 percent of
    the 50 ms tick (a busy tick has a few feeds, paints and collections)."""
    from types import SimpleNamespace

    from PySide6.QtWidgets import QApplication

    from app import perf_audit
    from app import perf_sections as ps
    from app.perf_sections import perf_section

    QApplication.instance() or QApplication([])
    now = [500.0]
    probe = perf_audit.StallProbe(SimpleNamespace(audit=lambda _l: None),
                                  lambda v: "", clock=lambda: now[0])
    probe.start()
    probe._timer.stop()
    probe._stop_sampler()        # driven by hand below

    def per_call(fn, n):
        best = float("inf")
        for _ in range(5):
            t0 = time.perf_counter()
            for _ in range(n):
                fn()
            best = min(best, (time.perf_counter() - t0) / n)
        return best

    def tick():
        now[0] += perf_audit.TICK_MS / 1000
        probe._tick()

    def section():
        with perf_section("x"):
            pass
    try:
        tick_s = per_call(tick, 2000)
        section_s = per_call(section, 5000)
        add_s = per_call(lambda: ps.add("feed", 0.0), 5000)
        sample_s = per_call(probe._sample, 5000)
    finally:
        probe.stop()
    per_tick = tick_s + 100 * max(section_s, add_s) + 2 * sample_s
    budget = perf_audit.TICK_MS / 1000 / 100
    check("perf overhead: tick + sampler + 100 sections < 1% of a tick",
          per_tick < budget,
          f"tick={tick_s * 1e6:.1f}us section={section_s * 1e6:.2f}us "
          f"add={add_s * 1e6:.2f}us sample={sample_s * 1e6:.2f}us "
          f"total={per_tick * 1e6:.0f}us budget={budget * 1e6:.0f}us")
    ps.take()
    # the best of several passes: a single one on a busy machine timed the
    # other work too
    off_s = per_call(section, 5000)
    check("perf overhead: a disarmed section costs under 2 us",
          off_s < 2e-6, f"{off_s * 1e6:.2f}us")


def test_perf_where_of():
    """at= (perf_audit.where_of): one field, no spaces, the innermost frame
    and our own innermost after a "<" when they differ."""
    import copy

    from app import perf_audit

    root = str(ROOT)
    got, line = perf_audit.where_of(sys._getframe(), root), sys._getframe().f_lineno
    check("perf where: our own innermost frame alone",
          got == f"tests/smoke/window.py:{line}:test_perf_where_of", got)
    seen = []

    class Probe:
        def __deepcopy__(self, memo):
            # the frame of copy.deepcopy, pure-Python stdlib, as innermost
            seen.append(perf_audit.where_of(sys._getframe(1), root))
            return self
    copy.deepcopy(Probe())
    check("perf where: a library frame, then our caller after <",
          len(seen) == 1 and seen[0].startswith("copy.py:")
          and seen[0].endswith(":test_perf_where_of")
          and "<tests/smoke/window.py:" in seen[0], seen)
    check("perf where: no spaces in the field",
          all(" " not in w for w in seen + [got]))
    check("perf where: no frame", perf_audit.where_of(None, root) == "?")


def test_perf_summary_tool():
    """tools/perf_summary.py: counts and time per cause from a session.log,
    how many stalls stay unnamed, and it never writes the log."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "perf_summary", ROOT / "tools" / "perf_summary.py")
    summary = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(summary)

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-perfsum-"))
    log = tmp / "session.log"
    text = (
        "2026-12-05 10:00:00 pid=1 SAVE ws=1 terminals=[2]\n"
        # an old line: feed names it
        "2026-12-05 10:00:01 pid=1 PERF stall gap=300 paint=10 grid=80x24"
        " feed=180 feed_chars=64 agent=Agent 3\n"
        # an old line with neither: unnamed
        "2026-12-05 10:00:02 pid=1 PERF stall gap=200 paint=0 grid=-"
        " feed=0 feed_chars=0 agent=-\n"
        "2026-12-08 10:00:00 pid=2 PERF stall gap=400 paint=0 grid=-"
        " top=save_write:300,gc:60 at=encoder.py:257:iterencode<app/"
        "session_store.py:230:save feed=0 feed_chars=0 agent=-\n"
        "2026-12-08 10:00:01 pid=2 PERF stall gap=250 paint=0 grid=-"
        " top=gc:120 at=- feed=0 feed_chars=0 agent=-\n"
        "2026-12-08 10:00:02 pid=2 PERF stall gap=260 paint=0 grid=-"
        " top=- at=main.py:812:main feed=0 feed_chars=0 agent=-\n"
        "2026-12-08 10:00:03 pid=2 PERF stall suppressed=7 worst_gap=900\n"
        "2026-12-08 10:00:04 pid=2 PERF hang gap=4210 stack=threading.py:1"
        " _wait < .. < app/lanes.py:140 _subprocess_git < .. < main.py:1"
        " main\n"
        "2026-12-08 10:00:05 pid=2 PERF stall gap=999 top=par")  # half-written
    log.write_text(text, encoding="utf-8")
    before = log.stat().st_mtime_ns
    try:
        stalls, hangs = summary.read_lines([str(log)])
        check("perf summary: reads stalls and hangs, skips a partial line",
              len(stalls) == 6 and len(hangs) == 1, (stalls, hangs))
        out = summary.summarize(stalls, hangs)
        check("perf summary: counts stalls and the suppressed ones",
              out.startswith("5 stalls from 2026-12-05 10:00:01 to "
                             "2026-12-08 10:00:02, 1410 ms in all, 7 more "
                             "suppressed"), out)
        check("perf summary: named and unnamed",
              "named: 3 (60%), unnamed: 2 (1 of them placed by the sampler"
              in out, out)
        lines = out.splitlines()
        row = {ln.split()[0]: ln.split()[1:] for ln in lines
               if ln.startswith("  ") and len(ln.split()) >= 3}
        check("perf summary: time per cause",
              row.get("save_write", [])[:2] == ["1", "300"]
              and row.get("feed", [])[:2] == ["1", "180"], row)
        check("perf summary: gc counted in every stall it topped or joined",
              any(ln.split()[:3] == ["gc", "2", "180"] for ln in lines), out)
        check("perf summary: where the unnamed stall was",
              "      1  main.py:812:main" in lines, out)
        check("perf summary: hangs by our innermost frame",
              any("app/lanes.py:140 _subprocess_git" in ln for ln in lines),
              out)
        recent = summary.summarize(*summary.read_lines(
            [str(log)], since="2026-12-08"))
        check("perf summary: --since drops older lines",
              recent.startswith("3 stalls from 2026-12-08"), recent)
        check("perf summary: the log is only read",
              log.stat().st_mtime_ns == before
              and log.read_text(encoding="utf-8") == text)
        check("perf summary: a missing file is an error, not a crash",
              summary.main([str(tmp / "nope.log")]) == 2)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_perf_startup_line():
    """PERF startup: every launch phase in whole ms, and a total from the
    moment Windows created the process."""
    import re
    from types import SimpleNamespace

    from app import perf_audit
    from app.session_store import SessionStore

    phases = perf_audit.StartupPhases(time.perf_counter(), update=1.25,
                                      imports=0.4)
    with phases.measure("setup"):
        pass
    with phases.measure("window"):
        time.sleep(0.01)
    line = phases.line()
    check("perf-startup: the line is all key=integer pairs",
          re.fullmatch(r"PERF startup( \w+=\d+)+", line) is not None, line)
    fields = dict(re.findall(r"(\w+)=(\d+)", line))
    check("perf-startup: every phase and the total are present",
          list(fields) == [*perf_audit.STARTUP_PHASES, "total"], list(fields))
    check("perf-startup: carried and measured phases in ms",
          fields["update"] == "1250" and fields["imports"] == "400"
          and int(fields["window"]) >= 10 and fields["cli_gate"] == "0",
          fields)
    age = perf_audit.process_age_s()
    check("perf-startup: the total counts from the process's creation",
          sys.platform != "win32" or (age is not None and 0 < age < 86400),
          age)
    check("perf-startup: a negative time reads 0, never a minus sign",
          "total=0" in phases.line(total_s=-0.5), phases.line(total_s=-0.5))

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-perf-startup-"))
    try:
        phases.write(SessionStore(path=tmp / "s.json"))
        text = (tmp / "s.log").read_text(encoding="utf-8")
        check("perf-startup: write() appends the line to session.log",
              " PERF startup update=1250 " in text
              and not (tmp / "s.json").exists(), text)
        phases.write(SimpleNamespace(audit=lambda _l: 1 / 0))
        check("perf-startup: a failed write is swallowed", True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    import main as main_mod
    src = (ROOT / "main.py").read_text(encoding="utf-8")
    measured = [p for p in perf_audit.STARTUP_PHASES
                if f'phases.measure("{p}")' in src]
    check("perf-startup: main() measures every phase it doesn't carry",
          measured == [p for p in perf_audit.STARTUP_PHASES
                       if p not in ("update", "imports")], measured)
    check("perf-startup: the imports time is carried from module level, and "
          "the launch runs no update to time",
          "_STARTUP_IMPORTS_S = time.perf_counter() - _t" in src
          and isinstance(main_mod._STARTUP_IMPORTS_S, float)
          and "update=" not in src.split("StartupPhases(", 1)[1].split(")")[0])


def test_repo_activity_browser_url():
    """The origin remote forms git prints map to the github.com page."""
    from app import repo_activity

    cases = {
        "git@github.com:o/r.git": "https://github.com/o/r",
        "https://github.com/o/r.git/": "https://github.com/o/r",
        "ssh://git@github.com/o/r.git": "https://github.com/o/r",
        "https://gitlab.com/o/r.git": "",
        "": "",
    }
    got = {k: repo_activity.browser_url(k) for k in cases}
    check("repo url: origin forms map to the github.com browser URL",
          got == cases, got)


def test_no_em_dashes_in_visible_text():
    """No em dash reaches the reader. The app's visible strings (labels,
    tooltips, dialog copy, terminal notices, the board markdown) are checked by
    parsing every module and looking at string literals that are NOT
    docstrings; comments and docstrings are prose for us, not for the user, and
    are deliberately out of scope."""
    import ast

    targets = [ROOT / "main.py"] + sorted((ROOT / "app").rglob("*.py"))
    offenders = []
    for path in targets:
        if not path.exists():
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
        docs = set()
        for node in ast.walk(tree):
            body = getattr(node, "body", None)
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef,
                                 ast.AsyncFunctionDef)) and body \
                    and isinstance(body[0], ast.Expr) \
                    and isinstance(body[0].value, ast.Constant) \
                    and isinstance(body[0].value.value, str):
                docs.add(id(body[0].value))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) \
                    and id(node) not in docs and "—" in node.value:
                offenders.append(f"{path.name}:{node.lineno}")
    check("text: no em dash in any user-visible string",
          not offenders, ", ".join(offenders[:8]))


# ------------------------------------------------------------ application ---

def _wait_until(pred, timeout_ms=10000, step=50):
    """Pump until pred() holds or the timeout passes; returns pred()."""
    deadline = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < deadline:
        if pred():
            return True
        pump(step)
    return pred()


def _snap(widget, name):
    widget.grab().save(str(SHOTS / f"{name}.png"))


def _assert_tiling(page, n, when="added"):
    """The page's grid holds n cards exactly where compute_grid puts them,
    with no stretch left on a row or column the plan no longer uses."""
    from app.tiling import compute_grid

    plan = compute_grid(n)
    ok = len(page.cards) == n
    detail = ""
    for i, card in enumerate(page.cards):
        got = page.grid.getItemPosition(page.grid.indexOf(card))
        want = tuple(plan.cells[i])
        if got != want:
            ok = False
            detail = f"card {i}: got {got}, want {want}"
            break
    for c in range(plan.vcols, page.grid.columnCount()):
        if page.grid.columnStretch(c) != 0:
            ok = False
            detail = f"stale column stretch at col {c}"
    for r in range(plan.rows, page.grid.rowCount()):
        if page.grid.rowStretch(r) != 0:
            ok = False
            detail = f"stale row stretch at row {r}"
    check(f"tiling applied: n={n} ({when})", ok, detail)


def _app_window(prefix, size=(1600, 900)):
    """(app, tmp, win) for a shown window on a temp session."""
    from PySide6.QtWidgets import QApplication
    from app.session_store import SessionStore
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)
    tmp = Path(tempfile.mkdtemp(prefix=prefix))
    win = create_main_window(SessionStore(path=tmp / "session.json"))
    win.resize(*size)
    win.show()
    pump(200)
    return app, tmp, win


def test_app_workspaces_and_rename():
    """A first run opens one workspace with one idle agent. Workspaces
    created and renamed show in the sidebar; a workspace row and a card
    title rename inline, Escape cancels and Enter commits; and agent
    numbering counts per workspace."""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    from app.process_worker import AgentKind, build_spec

    app, tmp, win = _app_window("ai-hive-smoke-")
    check("app: stylesheet applied", "TerminalCard" in app.styleSheet())
    mgr = win.manager
    check("boot: window shown", win.isVisible())
    check("boot: first-run default workspace exists", len(mgr.workspaces) == 1)
    check("boot: first-run default agent is idle",
          len(mgr.workspaces[0].agents) == 1
          and not mgr.workspaces[0].agents[0].is_running())
    _snap(win, "01_boot")

    proj_alpha = tmp / "proj-alpha"
    proj_bravo = tmp / "proj-bravo"
    proj_alpha.mkdir()
    proj_bravo.mkdir()
    alpha = mgr.workspaces[0]
    mgr.rename_workspace(alpha.id, "Alpha")
    alpha.project_path = str(proj_alpha)
    bravo = mgr.create_workspace("Beta", str(proj_bravo))
    pump(100)
    check("ws: sidebar has 2 rows", len(win.sidebar._rows) == 2)
    check("ws: rename reflected in sidebar",
          win.sidebar._rows[alpha.id][1].name_label.text() == "Alpha")
    mgr.rename_workspace(bravo.id, "Bravo")
    pump(50)
    check("ws: second rename reflected",
          win.sidebar._rows[bravo.id][1].name_label.text() == "Bravo")
    check("ws: Alpha row is active",
          win.sidebar._rows[alpha.id][1].property("active") is True
          and win.sidebar._rows[bravo.id][1].property("active") is False)

    mgr.remove_terminal(alpha.id, alpha.agents[0].id)
    pump(100)
    page = win._pages[alpha.id]
    check("ws: empty state visible with 0 terminals", page.empty.isVisible())
    _snap(win, "02_two_workspaces")

    # a workspace row renames inline: Escape cancels, Enter commits
    alpha_row = win.sidebar._rows[alpha.id][1]
    alpha_row.start_rename()
    alpha_row.rename_edit.setText("ShouldNotStick")
    QTest.keyClick(alpha_row.rename_edit, Qt.Key.Key_Escape)
    pump(50)
    check("rename: Escape cancels instead of committing",
          mgr.workspace(alpha.id).name == "Alpha"
          and alpha_row.name_label.text() == "Alpha",
          mgr.workspace(alpha.id).name)
    alpha_row.start_rename()
    alpha_row.rename_edit.setText("AlphaPrime")
    QTest.keyClick(alpha_row.rename_edit, Qt.Key.Key_Return)
    pump(50)
    check("rename: Enter commits", mgr.workspace(alpha.id).name == "AlphaPrime")

    # a card title renames inline the same way, and only the name changes
    mgr.add_terminal(alpha.id, build_spec(AgentKind.CMD, "Tile 1",
                                          cwd=str(proj_alpha)),
                     autostart=False)
    pump(30)
    rc = page.cards[0]
    orig_name = rc.agent.spec.name
    orig_role = rc.agent.spec.role
    QTest.mouseDClick(rc.title, Qt.MouseButton.LeftButton)
    check("card rename: double-click opens the editor",
          rc._renaming and rc.title_edit.isVisible())
    rc.title_edit.setText("NopeName")
    QTest.keyClick(rc.title_edit, Qt.Key.Key_Escape)
    pump(50)
    check("card rename: Escape cancels",
          not rc._renaming and rc.agent.spec.name == orig_name
          and rc.title.text() == orig_name, rc.agent.spec.name)
    rc.start_rename()
    rc.title_edit.setText("MyCoder")
    QTest.keyClick(rc.title_edit, Qt.Key.Key_Return)
    pump(50)
    check("card rename: Enter commits the new name",
          rc.agent.spec.name == "MyCoder" and rc.title.text() == "MyCoder"
          and rc.agent.spec.role == orig_role and rc.agent.spec.custom_name,
          f"name={rc.agent.spec.name} role={rc.agent.spec.role}")

    # numbering: seeded from THIS workspace's agents, each workspace on its own
    mgr.add_terminal(alpha.id, build_spec(AgentKind.CMD, "Agent 7",
                                          cwd=str(proj_alpha)), autostart=False)
    check("naming: proposal seeded from existing agents",
          mgr.next_agent_name(alpha.id) == "Agent 8", mgr.next_agent_name(alpha.id))
    check("naming: other workspace resets to Agent 1",
          mgr.next_agent_name(bravo.id) == "Agent 1", mgr.next_agent_name(bravo.id))
    win.close()
    pump(100)
    shutil.rmtree(tmp, ignore_errors=True)


def test_app_tiling_and_maximize():
    """Cards tile 1..6 exactly as compute_grid plans, and shrinking leaves
    no stale stretch. Maximize (the card button, Ctrl+Up) shows one card
    and hides the rest without touching their processes or the session;
    restore (again, Ctrl+Down) puts the same tiling back. Adding an agent
    or closing the maximized one leaves maximize, so nothing is stranded."""
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QKeyEvent, QShortcut

    from app.process_worker import AgentKind, build_spec
    from app.widgets.terminal_view import TerminalView

    _app, tmp, win = _app_window("ai-hive-tiling-")
    mgr = win.manager
    alpha = mgr.workspaces[0]
    proj = tmp / "proj"
    proj.mkdir()
    mgr.remove_terminal(alpha.id, alpha.agents[0].id)
    pump(100)
    page = win._pages[alpha.id]

    idle_ids = []
    for n in range(1, 7):
        agent = mgr.add_terminal(
            alpha.id, build_spec(AgentKind.CMD, f"Tile {n}", cwd=str(proj)),
            autostart=False)
        idle_ids.append(agent.id)
        pump(30)
        _assert_tiling(page, n)
        if n in (1, 3, 5, 6):
            _snap(win, f"03_tiles_{n}")
    check("tiling: sidebar stats show 6 total",
          mgr.workspace_stats(alpha.id)["total"] == 6)

    # shrink 6 -> 3 exercises the stale-stretch reset (vcols 3 -> 2)
    for agent_id in idle_ids[3:]:
        mgr.remove_terminal(alpha.id, agent_id)
    pump(50)
    _assert_tiling(page, 3, "after shrinking from 6")
    _snap(win, "04_shrink_3")

    # maximize is a transient VIEW: it never persists or touches siblings'
    # processes, and restoring reproduces the prior tiling verbatim
    solo_dirty = {"n": 0}
    solo_conn = mgr.dirty.connect(
        lambda: solo_dirty.__setitem__("n", solo_dirty["n"] + 1))
    tip_tiled = page.cards[0].btn_max.toolTip()
    page.toggle_solo(page.cards[0])
    pump(30)
    max_pos = page.grid.getItemPosition(page.grid.indexOf(page.cards[0]))
    check("maximize: soloed card spans full grid at (0,0)",
          page.cards[0].isVisible() and max_pos == (0, 0, 1, 1), max_pos)
    check("maximize: sibling cards hidden (processes untouched)",
          not page.cards[1].isVisible() and not page.cards[2].isVisible())
    check("maximize: button shows the restore icon",
          page.cards[0].btn_max.restored)
    check("maximize: the button's tooltip changes to the restore action",
          page.cards[0].btn_max.toolTip()
          and page.cards[0].btn_max.toolTip() != tip_tiled,
          (tip_tiled, page.cards[0].btn_max.toolTip()))
    check("maximize: no stale row/col stretch while soloed",
          page.grid.columnStretch(1) == 0 and page.grid.rowStretch(1) == 0)
    _snap(win, "04b_maximized")

    page.toggle_solo(page.cards[0])   # restore
    pump(30)
    _assert_tiling(page, 3, "after restore")  # the exact prior arrangement
    check("restore: all cards visible again",
          all(c.isVisible() for c in page.cards))
    check("restore: button shows the maximize icon",
          not page.cards[0].btn_max.restored)
    check("maximize: solo toggling never marks the session dirty",
          solo_dirty["n"] == 0, solo_dirty["n"])
    mgr.dirty.disconnect(solo_conn)

    # Ctrl+Up maximizes the selected agent, Ctrl+Down shows them all again
    ctrl = Qt.KeyboardModifier.ControlModifier
    tv = TerminalView(rows=6, cols=80)
    for k in (Qt.Key.Key_Up, Qt.Key.Key_Down):
        ev = QKeyEvent(QEvent.Type.ShortcutOverride, k, ctrl)
        ev.ignore()
        tv.event(ev)
        check(f"ctrl+arrow: a focused terminal leaves Ctrl+{k.name[4:]} "
              "to the window", not ev.isAccepted())
    tv.deleteLater()
    mgr.set_active(alpha.id)
    win._set_focused_card(page.cards[1])
    # the offscreen platform has no active window, so fire the shortcuts
    # directly; the keys they are bound to are checked by name
    keys = {s.key().toString(): s for s in win.findChildren(QShortcut)}
    check("ctrl+arrow: Ctrl+Up and Ctrl+Down are window shortcuts",
          {"Ctrl+Up", "Ctrl+Down"} <= set(keys), sorted(keys))
    keys["Ctrl+Up"].activated.emit()
    pump(30)
    check("ctrl+up: maximizes the selected agent only",
          page._solo_card is page.cards[1] and page.cards[1].isVisible()
          and not page.cards[0].isVisible()
          and not page.cards[2].isVisible())
    keys["Ctrl+Up"].activated.emit()
    pump(30)
    check("ctrl+up: again on the maximized agent changes nothing",
          page._solo_card is page.cards[1])
    keys["Ctrl+Down"].activated.emit()
    pump(30)
    _assert_tiling(page, 3, "after Ctrl+Down")
    check("ctrl+down: restores every agent to its tile",
          page._solo_card is None and all(c.isVisible() for c in page.cards)
          and not page.cards[1].btn_max.restored)
    keys["Ctrl+Down"].activated.emit()
    pump(30)
    check("ctrl+down: with nothing maximized changes nothing",
          page._solo_card is None and all(c.isVisible() for c in page.cards))

    # adding an agent while maximized exits solo so the new card is visible
    page.toggle_solo(page.cards[0])
    pump(20)
    solo_tmp = mgr.add_terminal(
        alpha.id, build_spec(AgentKind.CMD, "Solo Tmp", cwd=str(proj)),
        autostart=False)
    pump(30)
    tmp_card = page.card_for(solo_tmp.id)
    check("maximize: adding an agent exits solo",
          page._solo_card is None and tmp_card.isVisible())

    # closing the maximized card restores the rest, never a blank area
    page.toggle_solo(tmp_card)
    pump(20)
    mgr.remove_terminal(alpha.id, solo_tmp.id)
    pump(30)
    check("maximize: closing the soloed card exits solo",
          page._solo_card is None)
    _assert_tiling(page, 3, "after closing the soloed card")
    win.close()
    pump(100)
    shutil.rmtree(tmp, ignore_errors=True)


def test_card_header_tokens_and_tools():
    """The card header shows the context-usage badge only while there is
    usage, and the task the agent works on beside its name. A-/A+/maximize
    collapse to a hint strip and float out on hover without moving
    anything to their right, and a narrow card cannot squeeze them into
    ellipses: past three cards across a 1080p screen Qt shrank every header
    item below its minimum and "A-" and "A+" read "..."."""
    from PySide6.QtCore import QEvent, QPointF
    from PySide6.QtGui import QEnterEvent

    from app.process_worker import AgentKind, build_spec

    _app, tmp, win = _app_window("ai-hive-header-")
    mgr = win.manager
    ws = mgr.workspaces[0]
    mgr.remove_terminal(ws.id, ws.agents[0].id)
    for n in range(3):
        mgr.add_terminal(ws.id, build_spec(AgentKind.CMD, f"Tile {n + 1}",
                                           cwd=SCRATCH_CWD), autostart=False)
    pump(100)
    tok_card = win._pages[ws.id].cards[0]

    check("tokens: card badge hidden before any usage",
          not tok_card.token_label.isVisible())
    tok_card.agent.set_token_usage(200_000, 1_000_000)
    pump(20)
    check("tokens: card badge shows the percentage",
          tok_card.token_label.isVisible()
          and tok_card.token_label.text() == "20% of 1M",
          tok_card.token_label.text())
    tok_card.agent.set_token_usage(0, 0)
    pump(20)
    check("tokens: card badge hides again when usage clears",
          not tok_card.token_label.isVisible())

    # the usage chip and the close button sit to the strip's RIGHT and the
    # summary carries the stretch, so nothing right of the strip moves as
    # the pointer crosses it
    tools = tok_card.header_tools
    hlay = tok_card.header.layout()
    check("header tools: buttons hidden while the pointer is elsewhere",
          not tok_card.btn_font_dec.isVisible()
          and not tok_card.btn_font_inc.isVisible()
          and not tok_card.btn_max.isVisible()
          and tools.hint.isVisibleTo(tools))
    tail = tok_card.btn_close.parentWidget()
    check("header tools: usage chip and close sit right of the strip",
          tail is tok_card.token_label.parentWidget()
          and hlay.indexOf(tools) < hlay.indexOf(tail)
          and tail.layout().indexOf(tok_card.token_label)
          < tail.layout().indexOf(tok_card.btn_close))
    collapsed_w = tools.width()
    pos = QPointF(2, 2)
    tools.enterEvent(QEnterEvent(pos, pos, tools.mapToGlobal(pos)))
    pump(10)
    check("header tools: hover reveals all three buttons",
          tok_card.btn_font_dec.isVisibleTo(tools.tray)
          and tok_card.btn_font_inc.isVisibleTo(tools.tray)
          and tok_card.btn_max.isVisibleTo(tools.tray)
          and tools.tray.isVisible()
          and not tools.hint.isVisibleTo(tools))
    check("header tools: expanding costs the layout nothing",
          tools.width() == collapsed_w,
          (collapsed_w, tools.width()))
    check("header tools: the tray floats left of the strip, inside the header",
          tools.tray.parentWidget() is tok_card.header
          and tools.tray.geometry().right() <= tools.geometry().right() + 1
          and tools.tray.width() > collapsed_w + 40,
          (tools.tray.geometry(), tools.geometry()))
    tok_card.header.setFixedWidth(470)   # 4 cards across a 1080p screen
    pump(10)
    check("header tools: a narrow card cannot squeeze the buttons",
          all(b.width() >= b.sizeHint().width()
              for b in (tok_card.btn_font_dec, tok_card.btn_font_inc,
                        tok_card.btn_max)),
          [(b.width(), b.sizeHint().width())
           for b in (tok_card.btn_font_dec, tok_card.btn_font_inc,
                     tok_card.btn_max)])
    check("header tools: the tray stays inside a narrow header",
          0 <= tools.tray.x()
          and tools.tray.geometry().right() < tok_card.header.width(),
          (tools.tray.geometry(), tok_card.header.width()))
    tok_card.header.setMinimumWidth(0)
    tok_card.header.setMaximumWidth(16777215)
    pump(10)
    # the real cursor is nowhere near an offscreen widget, so the deferred
    # re-check (which keeps the buttons up while the pointer is over one of
    # them) collapses again
    tools.leaveEvent(QEvent(QEvent.Type.Leave))
    pump(20)
    check("header tools: collapse again once the pointer leaves",
          not tok_card.btn_max.isVisibleTo(tools.tray)
          and not tools.tray.isVisible()
          and tools.hint.isVisibleTo(tools))

    # the header names the task so agents are tellable apart at a glance
    long_task = "Refactor the authentication module and add integration tests"
    tok_card.agent.set_task(long_task)
    pump(20)
    check("task summary: header shows the current task",
          tok_card.task_summary.isVisible()
          and tok_card.task_summary.toolTip() == long_task
          and tok_card.task_summary.text().startswith("Refactor"),
          tok_card.task_summary.text())
    tok_card.agent.set_task("")
    pump(20)
    check("task summary: blank when there is no task",
          tok_card.task_summary.text() == "", tok_card.task_summary.text())
    win.close()
    pump(100)
    shutil.rmtree(tmp, ignore_errors=True)


def test_line_mode_card_history_and_hints():
    """A line-mode card's input keeps a draft through an accidental Up, and
    a command that needs a real terminal (bare claude, vim) gets a local
    hint that says what to use instead; cls clears the console locally."""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    from app.process_worker import AgentKind, build_spec

    _app, tmp, win = _app_window("ai-hive-linecard-")
    mgr = win.manager
    ws = mgr.workspaces[0]
    agent = mgr.add_terminal(ws.id, build_spec(AgentKind.CMD, "Line",
                                               cwd=SCRATCH_CWD),
                             autostart=False)
    pump(50)
    card = win._pages[ws.id].card_for(agent.id)

    card._history = ["old command"]
    card._hist_idx = 1
    card.input.setText("my draft")
    QTest.keyClick(card.input, Qt.Key.Key_Up)
    check("history: Up recalls previous", card.input.text() == "old command")
    QTest.keyClick(card.input, Qt.Key.Key_Down)
    check("history: Down restores draft", card.input.text() == "my draft")
    card.input.clear()

    agent.send_command("claude")
    check("hint: bare claude explains the line-mode limitation",
          "can't run here" in card.console.toPlainText()
          and 'Claude Code (interactive)' in card.console.toPlainText())
    agent.send_command('claude -p "hello"')
    check("hint: claude -p passes without the hint",
          card.console.toPlainText().count("can't run here") == 1)
    agent.send_command("vim notes.txt")
    check("hint: vim flagged as full-screen app",
          "full-screen terminal app" in card.console.toPlainText())
    agent.send_command("cls")
    check("clear: cls empties the console locally",
          card.console.toPlainText() == "" and len(agent.log) == 0)
    win.close()
    pump(100)
    shutil.rmtree(tmp, ignore_errors=True)


def test_app():
    """The whole app with real child processes: output streams into a card,
    a typed line round-trips through stdin, a terminal opens in its
    workspace folder, a hidden workspace keeps streaming, the card's close
    button ends its process, and closing the window kills every child and
    grandchild (job object) and saves. A reopen starts exactly the agents
    that were running and leaves the stopped ones idle."""
    from PySide6.QtCore import QProcess, Qt
    from PySide6.QtTest import QTest

    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from main import create_main_window

    _app, tmp, win = _app_window("ai-hive-smoke-")
    mgr = win.manager
    proj_alpha = tmp / "proj-alpha"
    proj_bravo = tmp / "proj-bravo"
    proj_alpha.mkdir()
    proj_bravo.mkdir()
    alpha = mgr.workspaces[0]
    mgr.rename_workspace(alpha.id, "Alpha")
    alpha.project_path = str(proj_alpha)
    bravo = mgr.create_workspace("Bravo", str(proj_bravo))
    mgr.remove_terminal(alpha.id, alpha.agents[0].id)
    for n in range(3):       # idle agents: the saved run state needs both kinds
        mgr.add_terminal(alpha.id, build_spec(
            AgentKind.CMD, f"Tile {n + 1}", cwd=str(proj_alpha)),
            autostart=False)
    pump(100)
    page = win._pages[alpha.id]

    # -- live streaming --------------------------------------------------
    ticker = mgr.add_terminal(alpha.id, build_spec(
        AgentKind.CUSTOM, "Ticker", cwd=str(proj_alpha),
        program=sys.executable,
        args=["-u", "-c",
              "import time\nfor i in range(2000): print(f'tick {i}', flush=True); time.sleep(0.05)"]))
    ticker_card = page.card_for(ticker.id)
    check("stream: live output reaches console",
          _wait_until(lambda: "tick 5" in ticker_card.console.toPlainText(), 15000),
          ascii(ticker_card.console.toPlainText()[-200:]))
    _snap(win, "05_streaming")

    # -- stdin round-trip via the real input line -------------------------
    echo = mgr.add_terminal(alpha.id, build_spec(
        AgentKind.CUSTOM, "Echo", cwd=str(proj_alpha),
        program=sys.executable,
        args=["-u", "-c",
              "import sys\nfor line in sys.stdin: print('echo:'+line.strip(), flush=True)"]))
    echo_card = page.card_for(echo.id)
    _wait_until(lambda: echo.is_running(), 8000)
    echo_card.input.setText("hello hive")
    QTest.keyClick(echo_card.input, Qt.Key.Key_Return)
    check("stdin: round-trip through input line",
          _wait_until(lambda: "echo:hello hive" in echo_card.console.toPlainText(),
                      10000),
          ascii(echo_card.console.toPlainText()[-200:]))
    check("stdin: input line cleared after submit", echo_card.input.text() == "")
    check("stdin: local echo rendered",
          "> hello hive" in echo_card.console.toPlainText())

    # -- terminal cwd == workspace project folder -------------------------
    cwd_agent = mgr.add_terminal(alpha.id, build_spec(
        AgentKind.CUSTOM, "Cwd", cwd=str(proj_alpha),
        program=sys.executable,
        args=["-u", "-c", "import os; print('CWD=' + os.getcwd(), flush=True)"]))
    cwd_card = page.card_for(cwd_agent.id)
    check("cwd: terminal opens in the workspace project folder",
          _wait_until(lambda: f"CWD={proj_alpha}" in cwd_card.console.toPlainText(),
                      10000),
          ascii(cwd_card.console.toPlainText()[-200:]))
    mgr.remove_terminal(alpha.id, cwd_agent.id)
    mgr.remove_terminal(alpha.id, echo.id)
    pump(100)
    _assert_tiling(page, 4, "after two closed")  # 3 idle + ticker

    # -- background retention across workspace switch ---------------------
    bravo_row = win.sidebar._rows[bravo.id][1]
    QTest.mouseClick(bravo_row, Qt.MouseButton.LeftButton)  # real click
    pump(100)
    check("retention: Bravo is active after row click",
          mgr.active_id == bravo.id)
    check("retention: ticker card hidden", not ticker_card.isVisible())
    before = len(ticker_card.console.toPlainText())
    pump(1500)
    after = len(ticker_card.console.toPlainText())
    check("retention: hidden terminal kept streaming",
          after > before and not ticker_card.isVisible(),
          f"before={before} after={after}")
    check("retention: process still running while hidden", ticker.is_running())
    QTest.mouseClick(win.sidebar._rows[alpha.id][1], Qt.MouseButton.LeftButton)
    pump(100)
    check("retention: back to Alpha", mgr.active_id == alpha.id)
    _snap(win, "06_after_switch")

    # the session carries per-terminal run state (lazy-restore correctness)
    payload = mgr.to_session_dict()
    alpha_terms = next(w for w in payload["workspaces"]
                       if w["id"] == alpha.id)["terminals"]
    check("session: per-terminal run state persisted",
          any(t["running"] for t in alpha_terms)
          and any(not t["running"] for t in alpha_terms), alpha_terms)

    # -- close a card via its real close button ---------------------------
    proc = ticker.worker.process()
    QTest.mouseClick(page.card_for(ticker.id).btn_close,
                     Qt.MouseButton.LeftButton)
    check("close: process terminated",
          _wait_until(lambda: proc.state() == QProcess.ProcessState.NotRunning,
                      8000))
    pump(100)
    check("close: card removed from page",
          page.card_for(ticker.id) is None and len(page.cards) == 3)
    _assert_tiling(page, 3, "after the close button")
    _snap(win, "07_after_close")

    # -- clean shutdown: no zombies, session saved -------------------------
    zombie = mgr.add_terminal(alpha.id, build_spec(
        AgentKind.CMD, "Zombie", cwd=str(proj_alpha)))
    _wait_until(lambda: zombie.is_running(), 10000)
    zombie.send_command("ping -t 127.0.0.1")
    _wait_until(lambda: "Reply" in page.card_for(zombie.id).console.toPlainText()
                or "127.0.0.1" in page.card_for(zombie.id).console.toPlainText(),
                10000)
    all_agents = mgr.all_agents()
    # the grandchildren THIS test started (ping under the zombie's cmd), by
    # pid: a machine-wide "is any PING.EXE running" failed whenever anything
    # else on the box happened to be pinging
    root_pid = zombie.worker.process().processId()

    def grandkid_pids():
        return [pid for pid in zombie.worker.job_process_ids()
                if pid != root_pid]
    # the console echoes the typed command at once, so wait for the job
    # itself to hold the ping before trusting the list
    _wait_until(lambda: bool(grandkid_pids()), 10000)
    grandkids = grandkid_pids()
    win.close()
    procs = [a.worker.process() for a in all_agents if a.worker.process()]
    check("shutdown: every child process terminated",
          _wait_until(lambda: all(
              p.state() == QProcess.ProcessState.NotRunning for p in procs), 6000))
    pump(300)

    def pid_alive(pid):
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                             capture_output=True, text=True).stdout
        return str(pid) in out
    # Windows ends a closed job's processes asynchronously, so a fixed beat
    # here failed under load (1 run in 5 at 8 workers). `ping -t` never
    # ends by itself, so one the job missed still outlives the wait.
    check("shutdown: the zombie's grandchildren died with it (job tree kill)",
          grandkids and _wait_until(
              lambda: not any(pid_alive(pid) for pid in grandkids), 5000),
          grandkids)
    check("shutdown: session persisted",
          (tmp / "session.json").exists()
          and "Bravo" in (tmp / "session.json").read_text(encoding="utf-8"))

    # -- restore round-trip: lazy start honors saved run state ------------
    store = SessionStore(path=tmp / "session.json")
    win2 = create_main_window(store)
    win2.resize(1600, 900)
    win2.show()
    pump(150)
    mgr2 = win2.manager
    alpha2 = next(w for w in mgr2.workspaces if w.name == "Alpha")
    running_flags = [a.autostart_on_restore for a in alpha2.agents]
    check("restore: run state loaded per agent",
          any(running_flags) and not all(running_flags), running_flags)
    win2.autostart_active_workspace()
    to_start = [a for a in alpha2.agents if a.autostart_on_restore]
    to_stay = [a for a in alpha2.agents if not a.autostart_on_restore]
    check("restore: previously-running agents autostart",
          _wait_until(lambda: all(a.is_running() for a in to_start), 15000))
    pump(500)
    check("restore: stopped agents stay idle (no side-effect re-runs)",
          all(not a.is_running() for a in to_stay))
    win2.close()
    procs2 = [a.worker.process() for a in mgr2.all_agents()
              if a.worker.process()]
    check("restore: second shutdown clean",
          _wait_until(lambda: all(
              p.state() == QProcess.ProcessState.NotRunning for p in procs2),
              6000))
    pump(200)

    shutil.rmtree(tmp, ignore_errors=True)


def test_codex_model_picker():
    """New Codex terminals use the CLI catalog's exact model IDs, and grey
    out the models the picked login's plan lacks."""
    import json
    from unittest.mock import patch

    from PySide6.QtWidgets import QApplication

    from app import providers
    from app.process_worker import AgentKind
    from app.widgets.main_window import AddTerminalDialog

    app = QApplication.instance() or QApplication([])
    with tempfile.TemporaryDirectory() as folder, patch.dict(
            os.environ, {"CODEX_HOME": folder}):
        cache = Path(folder) / "models_cache.json"
        dlg = AddTerminalDialog("Agent 1")
        try:
            codex_idx = dlg.kind_combo.findData(AgentKind.OPENAI)
            shell_idx = dlg.kind_combo.findData(AgentKind.POWERSHELL)
            dlg.kind_combo.setCurrentIndex(codex_idx)

            combo = dlg.model_combo
            check("codex picker: Default delegates model choice to Codex",
                  combo.currentText() == "Default" and "--model" not in
                  dlg.result_spec(SCRATCH_CWD).effective_args())
            for label, slug in (("GPT-6.2-Sol", "gpt-6.2-sol"),
                                ("GPT-6.2-Astra", "gpt-6.2-astra"),
                                ("GPT-6.1 Terra", "gpt-6.1-terra"),
                                ("GPT-6-Luna", "gpt-6-luna"),
                                ("GPT-5.6-Sol", "gpt-5.6-sol")):
                index = combo.findText(label)
                combo.setCurrentIndex(index)
                spec = dlg.result_spec(SCRATCH_CWD)
                check(f"codex picker: fallback {label} launches its exact ID",
                      index > 0 and spec.model == slug
                      and spec.effective_args()[-2:] == ["--model", slug])

            cache.write_text(json.dumps({"models": [
                {"slug": "gpt-6-luna", "display_name": "GPT-6-Luna",
                 "visibility": "list", "priority": 20},
                {"slug": "gpt-reserve", "display_name": "GPT-Reserve",
                 "visibility": "hide", "priority": 1},
                {"slug": "gpt-6.2-astra", "display_name": "GPT-6.2-Astra",
                 "visibility": "list", "priority": 10},
            ]}), encoding="utf-8")
            dlg.kind_combo.setCurrentIndex(shell_idx)
            dlg.kind_combo.setCurrentIndex(codex_idx)
            model = combo.model()
            rows = [(combo.itemText(i), combo.itemData(i))
                    for i in range(combo.count())
                    if model.item(i).isEnabled()]
            check("codex picker: offers only visible cached models in CLI "
                  "order",
                  rows == [("Default", ""), ("GPT-6.2-Astra", "gpt-6.2-astra"),
                           ("GPT-6-Luna", "gpt-6-luna")], rows)
            grey = [combo.itemText(i) for i in range(combo.count())
                    if not model.item(i).isEnabled() and combo.itemText(i)]
            note = providers.UNAVAILABLE_NOTE
            check("codex picker: the models the login's plan lacks show "
                  "greyed out, saying why, and never launch",
                  f"GPT-6.2-Sol ({note})" in grey
                  and not any("Astra" in t and "6.2" in t for t in grey)
                  and all(combo.itemData(i) is None
                          for i in range(combo.count())
                          if not model.item(i).isEnabled()), grey)
            combo.setCurrentIndex(combo.findText("GPT-6.2-Astra"))
            check("codex picker: launches a cached entry with its exact ID",
                  dlg.result_spec(SCRATCH_CWD).effective_args()[-2:]
                  == ["--model", "gpt-6.2-astra"])
        finally:
            # its own `codex debug models` ask ends before the next dialog
            end = time.monotonic() + 5
            while dlg._codex_checking and time.monotonic() < end:
                app.processEvents()
                time.sleep(0.01)
            dlg.done(0)
            dlg.deleteLater()
            app.processEvents()

    # a login Codex never ran interactively has no cache: every model was
    # offered, a Go plan's included. The dialog asks `codex debug models`
    # for the picked login and redraws on its answer, keeping the pick.
    go = json.dumps({"models": [
        {"slug": "gpt-6-luna", "display_name": "GPT-6-Luna",
         "visibility": "list", "priority": 2},
        {"slug": "gpt-5.6-luna", "display_name": "GPT-5.6-Luna",
         "visibility": "list", "priority": 3}]})
    asked = []
    import threading
    # held until the first draw is checked: the real ask takes a moment
    release = threading.Event()

    def fake_run(program, env):
        asked.append(env.get("CODEX_HOME"))
        release.wait(5)
        return go

    with tempfile.TemporaryDirectory() as folder, patch.dict(
            os.environ, {"CODEX_HOME": folder}), \
            patch.object(providers, "detected", lambda key: True), \
            patch.object(providers, "_run_codex_models", fake_run):
        dlg = AddTerminalDialog("Agent 1")
        try:
            dlg.kind_combo.setCurrentIndex(
                dlg.kind_combo.findData(AgentKind.OPENAI))
            combo = dlg.model_combo
            check("codex picker: with nothing known every model is offered",
                  combo.findText("GPT-6.2-Sol") > 0
                  and combo.model().item(
                      combo.findText("GPT-6.2-Sol")).isEnabled())
            combo.setCurrentIndex(combo.findText("GPT-6-Luna"))
            release.set()
            end = time.monotonic() + 5
            while dlg._codex_checking and time.monotonic() < end:
                app.processEvents()
                time.sleep(0.01)
            model = combo.model()
            on = [combo.itemData(i) for i in range(combo.count())
                  if model.item(i).isEnabled()]
            check("codex picker: the login's answer greys out what its plan "
                  "lacks and keeps the pick",
                  asked == [folder] and on == ["", "gpt-6-luna",
                                               "gpt-5.6-luna"]
                  and combo.currentData() == "gpt-6-luna"
                  and not model.item(combo.findText(
                      f"GPT-6.2-Sol ({providers.UNAVAILABLE_NOTE})"))
                  .isEnabled(), (asked, on))
            dlg.kind_combo.setCurrentIndex(
                dlg.kind_combo.findData(AgentKind.POWERSHELL))
            dlg.kind_combo.setCurrentIndex(
                dlg.kind_combo.findData(AgentKind.OPENAI))
            check("codex picker: one ask per login per dialog",
                  asked == [folder], asked)
        finally:
            providers._CODEX_FETCHED.pop(providers._codex_key(folder), None)
            dlg.done(0)
            dlg.deleteLater()
            app.processEvents()


def test_plan_gated_model_choices():
    """Models a login's plan lacks are greyed out, never hidden or offered:
    Codex by the login's own catalog beside the others' (a Go login got
    only the Lunas from OpenAI), Claude by its subscription (Pro has no
    Fable unless extra usage is on). The New Agent picker and the
    Reviewers dialog both draw them greyed and unselectable."""
    import json
    from unittest.mock import patch

    from PySide6.QtWidgets import QApplication

    from app import providers
    from app.process_worker import AgentKind
    from app.widgets.main_window import AddTerminalDialog
    from app.widgets.reviewers_dialog import ReviewersDialog

    app = QApplication.instance() or QApplication([])
    OK, OFF = providers.MODEL_OK, providers.MODEL_UNAVAILABLE

    def catalog(home, *slugs):
        os.makedirs(home, exist_ok=True)
        Path(home, "models_cache.json").write_text(json.dumps({"models": [
            {"slug": s_, "display_name": s_.upper(), "visibility": "list",
             "priority": i} for i, s_ in enumerate(slugs)]}),
            encoding="utf-8")

    with tempfile.TemporaryDirectory() as root:
        go, plus = os.path.join(root, "go"), os.path.join(root, "plus")
        catalog(go, "gpt-6-luna")
        catalog(plus, "gpt-6.2-sol", "gpt-pro-x", "gpt-6-luna")
        rows = providers.codex_model_choices(go, [plus, go])
        check("plan choices: a Codex login offers its own list first, then "
              "greys out every other model it lacks, once each",
              [v for _l, v, st in rows if st == OK] == ["", "gpt-6-luna"]
              and "gpt-pro-x" in [v for _l, v, st in rows if st == OFF]
              and "gpt-6.2-astra" in [v for _l, v, st in rows if st == OFF]
              and len({v for _l, v, _st in rows}) == len(rows), rows)
        empty = os.path.join(root, "empty")
        check("plan choices: a login with nothing known offers every model",
              [(l, v) for l, v, st in providers.codex_model_choices(
                  empty, [plus]) if st == OK] == list(providers.CODEX_MODELS))

        seen = {}

        def fake_run(program, env):
            seen["CODEX_HOME"] = env.get("CODEX_HOME")
            return "not json"
        with patch.object(providers, "detected", lambda key: True), \
                patch.object(providers, "_run_codex_models", fake_run):
            got = providers.fetch_codex_models(empty)
        check("plan choices: the Codex ask runs on that login's folder and "
              "a bad answer changes nothing",
              got == () and seen.get("CODEX_HOME") == empty
              and providers.codex_listed_models(empty) is None, seen)

        answer = json.dumps({"models": [
            {"slug": "gpt-6-luna", "visibility": "list", "priority": 1}]})
        with patch.object(providers, "detected", lambda key: True), \
                patch.object(providers, "_run_codex_models",
                             lambda program, env: answer):
            providers.fetch_codex_models(go)
        try:
            os.utime(Path(go, "models_cache.json"),
                     (time.time() - 60, time.time() - 60))
            catalog(plus, "gpt-6-luna")
            catalog(go, "gpt-6-luna", "gpt-6.2-sol")
            later = time.time() + 60
            os.utime(Path(go, "models_cache.json"), (later, later))
            check("plan choices: a cache Codex rewrote after the ask wins "
                  "over the ask's answer",
                  [v for _l, v in providers.codex_listed_models(go)]
                  == ["", "gpt-6-luna", "gpt-6.2-sol"])
        finally:
            providers._CODEX_FETCHED.pop(providers._codex_key(go), None)

    rows = providers.claude_model_choices("pro", False)
    off = [v for _l, v, st in rows if st == OFF]
    check("plan choices: Claude Pro greys out every Fable, and only those",
          off and all("fable" in v for v in off)
          and "fable" in off and "claude-fable-5" in off
          and [r[2] for r in rows] == sorted((r[2] for r in rows),
                                             key=lambda x: x != OK), rows)
    check("plan choices: extra usage, Max or an unknown plan keeps Fable",
          all(st == OK for _l, _v, st in providers.claude_model_choices(
              "pro", True))
          and all(st == OK for _l, _v, st in providers.claude_model_choices(
              "max", False))
          and all(st == OK for _l, _v, st in providers.claude_model_choices(
              "", False)))

    with tempfile.TemporaryDirectory() as home, patch.dict(
            os.environ, {"CLAUDE_CONFIG_DIR": home}):
        Path(home, ".credentials.json").write_text(json.dumps(
            {"claudeAiOauth": {"subscriptionType": "pro"}}), encoding="utf-8")
        Path(home, ".claude.json").write_text(json.dumps(
            {"oauthAccount": {"hasExtraUsageEnabled": False}}),
            encoding="utf-8")
        dlg = AddTerminalDialog("Agent 1", cwd=SCRATCH_CWD)
        try:
            dlg.kind_combo.setCurrentIndex(
                dlg.kind_combo.findData(AgentKind.CLAUDE))
            combo = dlg.model_combo
            model = combo.model()
            fable = combo.findText(
                f"Fable 5.2 ({providers.UNAVAILABLE_NOTE})")
            check("plan choices: New Agent greys out Fable on a Pro login "
                  "and still starts on Opus",
                  fable > 0 and not model.item(fable).isEnabled()
                  and combo.itemData(fable) is None
                  and combo.findData("fable") < 0
                  and combo.currentData() == providers.CLAUDE_START_MODEL,
                  [combo.itemText(i) for i in range(combo.count())])
        finally:
            dlg.done(0)
            dlg.deleteLater()
            app.processEvents()

    inh = [{"provider": "openai", "model": "gpt-6.2-sol", "effort": "high"}]
    choices = {"openai": [("GPT-6-Luna", "gpt-6-luna", True),
                          ("GPT-6.2-Sol", "gpt-6.2-sol", False)],
               "claude": [("Opus 5.6", "claude-opus-5-6", True),
                          ("Fable 5.2", "claude-fable-5-2", False)]}
    dlg = ReviewersDialog("Reviewers: W", "intro",
                          [("lane", "Implementers", inh, None)], choices)
    row = dlg.editors["lane"].rows[0]
    box = row.model
    sol = box.findData("gpt-6.2-sol")
    check("plan choices: Reviewers greys out what the reviewer's login "
          "lacks and keeps a saved pick as it was",
          sol > 0 and not box.model().item(sol).isEnabled()
          and box.model().item(box.findData("gpt-6-luna")).isEnabled()
          and providers.UNAVAILABLE_NOTE in box.itemText(sol)
          and dlg.values()["lane"][0]["model"] == "gpt-6.2-sol")
    dlg.set_choices({**choices,
                     "openai": [("GPT-6.2-Sol", "gpt-6.2-sol", True)]})
    check("plan choices: fresher rows keep the pick and can turn it on",
          box.model().item(box.findData("gpt-6.2-sol")).isEnabled()
          and box.currentData() == "gpt-6.2-sol")
    lone = ReviewersDialog("Reviewers: W", "intro", [("lane", "I", [
        {"provider": "claude", "model": "claude-opus-5-6",
         "effort": "high"}], None)], choices)
    other = lone.editors["lane"].rows[0]
    other.provider.setCurrentIndex(other.provider.findData("openai"))
    check("plan choices: switching a row's CLI starts on a model the login "
          "has, not the greyed default",
          other.model.currentData() == "gpt-6-luna",
          other.model.currentData())
    lone.editors["lane"]._add_default()
    added = lone.editors["lane"].rows[-1]
    check("plan choices: Add reviewer starts the new row on a model the "
          "login has",
          added.value()["provider"] == "claude"
          and added.model.currentData() == "claude-opus-5-6",
          added.value())
    # a start pick the plan answer later greys out moves to one the login
    # has; a model the user picked by hand stays, greyed (code review)
    lone.editors["lane"].set_choices({
        "openai": choices["openai"],
        "claude": [("Opus 5.6", "claude-opus-5-6", False),
                   ("Sonnet 5.6", "claude-sonnet-5-6", True)]})
    check("plan choices: a start pick the fresher rows grey out moves to "
          "a model the login has",
          added.model.currentData() == "claude-sonnet-5-6",
          added.model.currentData())
    other.model.setCurrentIndex(other.model.findData("gpt-6-luna"))
    other.model.activated.emit(other.model.currentIndex())
    lone.editors["lane"].set_choices({
        "openai": [("GPT-6-Luna", "gpt-6-luna", False),
                   ("GPT-6.2-Sol", "gpt-6.2-sol", True)],
        "claude": choices["claude"]})
    check("plan choices: a hand-picked model stays when fresher rows grey "
          "it out",
          other.model.currentData() == "gpt-6-luna",
          other.model.currentData())
    lone.deleteLater()
    row.provider.setCurrentIndex(row.provider.findData("claude"))
    fable = box.findData("claude-fable-5-2")
    check("plan choices: the Claude reviewer row greys out its lacks too",
          fable >= 0 and not box.model().item(fable).isEnabled()
          and box.currentData() != "claude-fable-5-2")
    dlg.deleteLater()
    app.processEvents()


def test_grok_model_picker():
    """New Grok terminals offer grok's own catalog, not the old grok-build id."""
    import json
    from unittest.mock import patch

    from PySide6.QtWidgets import QApplication

    from app.process_worker import AgentKind
    from app.widgets.main_window import AddTerminalDialog
    from app import providers

    app = QApplication.instance() or QApplication([])
    with tempfile.TemporaryDirectory() as folder, patch.dict(
            os.environ, {"GROK_HOME": folder}):
        cache = Path(folder) / "models_cache.json"
        dlg = AddTerminalDialog("Agent 1")
        try:
            grok_idx = dlg.kind_combo.findData(AgentKind.GROK)
            shell_idx = dlg.kind_combo.findData(AgentKind.POWERSHELL)
            dlg.kind_combo.setCurrentIndex(grok_idx)

            combo = dlg.model_combo
            rows = [(combo.itemText(i), combo.itemData(i))
                    for i in range(combo.count())]
            check("grok picker: without a catalog, offers grok 1.0.92's models",
                  rows == list(providers.GROK_MODELS)
                  and ("grok-build", "grok-build") not in rows, rows)
            check("grok picker: Default omits -m",
                  combo.currentText() == "Default" and "-m" not in
                  dlg.result_spec(SCRATCH_CWD).effective_args())
            for label, model_id in providers.GROK_MODELS[1:]:
                index = combo.findText(label)
                combo.setCurrentIndex(index)
                spec = dlg.result_spec(SCRATCH_CWD)
                check(f"grok picker: fallback {label} launches its exact id",
                      index > 0 and spec.model == model_id
                      and spec.effective_args()[-2:] == ["-m", model_id])

            cache.write_text(json.dumps({"models": {
                "grok-4.5": {"info": {"id": "grok-4.5", "name": "Grok 4.5",
                                      "hidden": False}},
                "hidden-one": {"info": {"id": "grok-hidden", "name": "Secret",
                                        "hidden": True}},
                "bad id": {"info": {"id": "not a model", "name": "Broken"}},
                "grok-4.7-build-fast": {
                    "info": {"id": "grok-4.7-build-fast",
                             "name": "Grok 4.7 Fast"}},
                "alias": {"info": {"model": "grok-4.7", "name": "Grok 4.7"}},
            }}), encoding="utf-8")
            dlg.kind_combo.setCurrentIndex(shell_idx)
            dlg.kind_combo.setCurrentIndex(grok_idx)
            rows = [(combo.itemText(i), combo.itemData(i))
                    for i in range(combo.count())]
            check("grok picker: uses the catalog, in its order, hidden and "
                  "unsafe ids left out",
                  rows == [("Default", ""),
                           ("Grok 4.5", "grok-4.5"),
                           ("Grok 4.7 Fast", "grok-4.7-build-fast"),
                           ("Grok 4.7", "grok-4.7")], rows)
            combo.setCurrentIndex(combo.findText("Grok 4.7 Fast"))
            check("grok picker: launches a cached entry with its exact id",
                  dlg.result_spec(SCRATCH_CWD).effective_args()[-2:]
                  == ["-m", "grok-4.7-build-fast"])
            live = list(rows)

            cache.write_text("{", encoding="utf-8")
            dlg.kind_combo.setCurrentIndex(shell_idx)
            dlg.kind_combo.setCurrentIndex(grok_idx)
            rows = [(combo.itemText(i), combo.itemData(i))
                    for i in range(combo.count())]
            check("grok picker: a half-written catalog keeps the last good list",
                  rows == live, rows)

            cache.write_text(json.dumps({"models": []}), encoding="utf-8")
            dlg.kind_combo.setCurrentIndex(shell_idx)
            dlg.kind_combo.setCurrentIndex(grok_idx)
            rows = [(combo.itemText(i), combo.itemData(i))
                    for i in range(combo.count())]
            check("grok picker: a catalog with no model object uses the fallback",
                  rows == list(providers.GROK_MODELS), rows)
        finally:
            dlg.done(0)
            dlg.deleteLater()
            app.processEvents()


def test_gemini_model_picker_plan_gating():
    """The Gemini picker offers what `agy models` lists for the signed-in
    plan and shows the rest of agy's catalog greyed out and unselectable,
    with a clarifier, behind a separator. The check runs once per dialog off
    the GUI thread and redraws the picker, keeping a pick the plan has."""
    import threading
    from unittest.mock import patch

    from PySide6.QtCore import QEventLoop, QTimer
    from PySide6.QtWidgets import QApplication

    from app import providers
    from app.process_worker import AgentKind
    from app.widgets.main_window import AddTerminalDialog

    app = QApplication.instance() or QApplication([])
    out = ("\u280b Fetching available models...\r\x1b[K"
           "gemini-4-hydrogen-high\tGemini 4 Hydrogen (High)\n"
           "gemini-4-hydrogen-low\tGemini 4 Hydrogen (Low)\n"
           "gemini-3.8-flash-high\tGemini 3.8 Flash (High)\n"
           "gemini-4-neon-high\tGemini 4 Neon (High)\n"
           "claude-sonnet-4-6\tClaude Sonnet 4.6 (Thinking)\n")
    live = providers.parse_gemini_models(out)
    check("gemini picker: agy models output parses to display names, "
          "spinner skipped",
          live[:3] == (("Default", ""),
                       ("Gemini 4 Hydrogen (High)", "Gemini 4 Hydrogen (High)"),
                       ("Gemini 4 Hydrogen (Low)", "Gemini 4 Hydrogen (Low)"))
          and len(live) == 6, live)
    check("gemini picker: no model lines parse to unknown",
          providers.parse_gemini_models("Fetching available models...\n")
          == () and providers.parse_gemini_models(
              "A new version of agy is available.\n") == ())

    OK = providers.GEMINI_OK
    rows = providers.gemini_model_choices(live)
    off = [label for label, v, state in rows
           if state == providers.GEMINI_UNAVAILABLE and v == ""]
    check("gemini picker: catalog models the plan lacks are unavailable, "
          "a plan's effort variant counts as having the model",
          "Gemini 4 Carbon" in off and "Gemini 4 Argon" in off
          and "Gemini 4 Neon" not in off
          and "Gemini 4 Hydrogen (Medium)" in off
          and all(s == OK for _l, _v, s in rows[:len(live)])
          and len(rows) == len(live) + len(off), off)
    unknown = providers.gemini_model_choices(())
    check("gemini picker: with no live list every launchable model is "
          "offered and the plan-only families never launch",
          [(l, v) for l, v, s in unknown if s == OK]
          == list(providers.GEMINI_MODELS)
          and [(l, v) for l, v, s in unknown if s != OK]
          == [(n, "") for n in providers.GEMINI_PLAN_FAMILIES]
          and all(" (" not in n for n in providers.GEMINI_PLAN_FAMILIES),
          unknown)

    from app import transcripts
    check("gemini picker: XHigh is read as an effort, label and slug",
          transcripts.parse_gemini_model_effort("Gemini 4 Hydrogen (XHigh)")
          == ("Gemini 4 Hydrogen", "xhigh")
          and transcripts.parse_gemini_model_effort("gemini-4-hydrogen-xhigh")
          == ("Gemini 4 Hydrogen", "xhigh"))

    class FailedRun:
        returncode, stdout = 1, ""

    saved = providers._GEMINI_MODELS_CACHE
    providers._GEMINI_MODELS_CACHE = live
    try:
        with patch.object(providers, "resolve_program", lambda key: "agy"), \
                patch.object(providers, "detected", lambda key: True), \
                patch("subprocess.run", lambda *a, **k: FailedRun()):
            got = providers.fetch_gemini_models()
        check("gemini picker: a failed agy ask forgets the last answer "
              "(it may be another account's plan)",
              got == () and providers._GEMINI_MODELS_CACHE is None)
    finally:
        providers._GEMINI_MODELS_CACHE = saved

    # held until the first draw is checked: real agy takes about a second
    release = threading.Event()

    def fake_fetch():
        release.wait(5)
        providers._GEMINI_MODELS_CACHE = live
        return live

    def pump_until(cond, ms=3000):
        end = time.monotonic() + ms / 1000
        while not cond() and time.monotonic() < end:
            loop = QEventLoop()
            QTimer.singleShot(20, loop.quit)
            loop.exec()

    saved = providers._GEMINI_MODELS_CACHE
    providers._GEMINI_MODELS_CACHE = None
    try:
        with patch.object(providers, "detected", lambda key: True), \
                patch.object(providers, "fetch_gemini_models", fake_fetch):
            dlg = AddTerminalDialog("Agent 1")
            try:
                dlg.kind_combo.setCurrentIndex(
                    dlg.kind_combo.findData(AgentKind.GEMINI))
                combo = dlg.model_combo
                texts = [combo.itemText(i) for i in range(combo.count())]
                fam = combo.findText("Gemini 4 Carbon")
                check("gemini picker: while agy is asked, a faint row says "
                      "the list may change and the families wait, greyed",
                      any(t.startswith("Checking which models") for t in texts)
                      and dlg._gemini_check == "running" and fam > 0
                      and not combo.model().item(fam).isEnabled(), texts)
                combo.setCurrentIndex(
                    combo.findText("Gemini 3.8 Flash (High)"))
                release.set()
                pump_until(lambda: dlg._gemini_check == "done")
                model = combo.model()
                texts = [combo.itemText(i) for i in range(combo.count())]
                carbon = combo.findText(
                    "Gemini 4 Carbon (unavailable on your connected "
                    "subscription)")
                first_off = next((i for i in range(1, combo.count())
                                  if combo.itemData(i) is None), -1)
                check("gemini picker: plan-less models are greyed, "
                      "unselectable and say why, after a separator",
                      carbon > 0 and not model.item(carbon).isEnabled()
                      and combo.itemData(carbon) is None
                      and model.item(carbon).toolTip()
                      and first_off > 0 and combo.itemText(first_off) == ""
                      and not any(t.startswith("Checking") for t in texts),
                      texts)
                check("gemini picker: the live list comes first, in agy's "
                      "order",
                      texts[:4] == ["Default", "Gemini 4 Hydrogen (High)",
                                    "Gemini 4 Hydrogen (Low)",
                                    "Gemini 3.8 Flash (High)"], texts)
                check("gemini picker: the redraw keeps the user's pick",
                      combo.currentText() == "Gemini 3.8 Flash (High)"
                      and dlg.result_spec(SCRATCH_CWD).model
                      == "Gemini 3.8 Flash (High)",
                      combo.currentText())
                if SHOTS:
                    dlg.show()
                    combo.showPopup()
                    app.processEvents()
                    combo.view().window().grab().save(
                        str(Path(SHOTS) / "gemini_model_picker.png"))
                    combo.hidePopup()
            finally:
                dlg.done(0)
                dlg.deleteLater()
                app.processEvents()
    finally:
        providers._GEMINI_MODELS_CACHE = saved

def test_provider_launch_args():
    """Each provider's argv: Claude's --model/--effort flags, a quoted
    Windows path unwrapped, Gemini's multiword model kept as one argument,
    and Grok's -m, pinned --resume/--session-id and no --add-dir (grok
    1.0.92 refuses it beside --resume and fails to open a fresh session)."""
    from app import providers
    from app.process_worker import AgentKind, build_spec

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-argv-"))
    proj_a = tmp / "a"
    proj_a.mkdir()

    prog, args = providers.build_invocation("claude", model="opus", effort="high")
    check("providers: claude --model/--effort flags",
          args == ["--model", "opus", "--effort", "high"], args)
    spec = build_spec(AgentKind.CLAUDE, "C", cwd=str(proj_a), model="sonnet", effort="max")
    check("providers: build_spec routes claude + pty",
          spec.provider == "claude" and spec.pty
          and "--model" in spec.effective_args() and "max" in spec.effective_args())
    # template expansion must not depend on whether the CLI is installed on
    # this machine (Codex may legitimately exist here)
    check("providers: saved openai model alias still expands",
          providers.build_invocation("openai", model="gpt-5.6")[1]
          == ["--model", "gpt-5.6"])
    prog, args = providers.build_invocation(
        "openai", custom_command='"C:\\Program Files\\OpenAI\\codex.exe" --full-auto')
    check("providers: quoted Windows path unwrapped for launch",
          prog == r"C:\Program Files\OpenAI\codex.exe" and args == ["--full-auto"],
          (prog, args))
    # Gemini rides the Antigravity CLI (agy): its model values are multiword
    # display strings and MUST stay one argv entry, and its spec shares
    # Claude's --continue resume + --add-dir board access (agy 1.0.16)
    _, gargs = providers.build_invocation("gemini", model="Gemini 3.6 Flash (High)", effort="high")
    check("providers: gemini model flag builds correctly",
          gargs == ["--model", "Gemini 3.6 Flash (High)"], gargs)
    gspec = build_spec(AgentKind.GEMINI, "G", cwd=str(proj_a),
                       model="Gemini 3.6 Flash (High)", effort="high")
    gspec.resume = True
    gspec.extra_dirs = [str(proj_a)]
    # no pinned conversation id, so this is the --continue fallback
    check("providers: gemini resumes with --continue + board --add-dir",
          gspec.provider == "gemini" and gspec.pty
          and "--continue" in gspec.effective_args()
          and "--add-dir" in gspec.effective_args())

    # Grok rides the xAI CLI (grok 0.2.93): single-token model ids expand
    # through -m, it's a template provider (no MCP/system-prompt wiring), and
    # its spec resumes with --continue like Claude/Gemini.
    _, xargs = providers.build_invocation("grok", model="grok-build")
    check("providers: grok template expands -m {model}",
          xargs == ["-m", "grok-build"], xargs)
    _, xdef = providers.build_invocation("grok", model="")
    check("providers: grok default omits -m flag", xdef == [], xdef)
    xspec = build_spec(AgentKind.GROK, "X", cwd=str(proj_a), model="grok-build")
    check("providers: build_spec routes grok + pty",
          xspec.provider == "grok" and xspec.pty
          and "-m" in xspec.effective_args())
    xspec.resume = True
    check("providers: grok with no pin resumes with --continue",
          "--continue" in xspec.effective_args())
    # pinned like Claude (grok 1.0.92): --resume <id>, or --session-id <id>
    # on a fresh start; the board folder goes in with --add-dir
    pin = "0f0f0f0f-1111-4222-8333-444444444444"
    xspec.session_id = pin
    xargs = xspec.effective_args()
    check("providers: a pinned grok resumes its own id, never --continue",
          xargs[xargs.index("--resume") + 1] == pin
          and "--continue" not in xargs, xargs)
    xspec.resume = False
    xargs = xspec.effective_args()
    check("providers: a fresh grok start declares its id",
          xargs[xargs.index("--session-id") + 1] == pin
          and "--resume" not in xargs, xargs)
    xspec2 = build_spec(AgentKind.GROK, "X2", cwd=str(proj_a))
    xspec2.resume = True
    xspec2.extra_dirs = [str(proj_a)]
    # grok 1.0.92 refuses --add-dir beside --resume/--continue and fails to
    # open a fresh session with one ("a session works only in its cwd")
    check("providers: grok never emits --add-dir",
          "--add-dir" not in xspec2.effective_args()
          and "--add-dir" not in xspec.effective_args(),
          xspec2.effective_args())
    shutil.rmtree(tmp, ignore_errors=True)


def test_explicit_grid_layouts():
    """A fixed layout ("3x2") reads width x height like a screen size,
    overflow widens a horizontal strip and keeps a vertical stack vertical,
    and every palette swatch applies the layout it shows. Rows-first
    parsing once applied every non-square layout transposed."""
    from app.tiling import Cell, explicit_grid, parse_layout

    ep = explicit_grid(2, 2, 2)
    check("grid: 2x2/2 agents fills TL,TR + 2 empty",
          ep.agent_cells == [Cell(0, 0, 1, 1), Cell(0, 1, 1, 1)]
          and len(ep.empty_cells) == 2)
    check("grid: over-capacity rebalances squarish (2x2/5 -> 3 cols x 2 rows)",
          explicit_grid(2, 2, 5).rows == 2 and explicit_grid(2, 2, 5).cols == 3)
    # overflow of a horizontal strip must widen/wrap naturally, not stack a
    # sparse extra row (the reported bug): 2x1 + a 3rd agent -> 3x1 (not 2x2),
    # 3x1 + a 4th -> 2x2 (not 3x2).
    e21 = explicit_grid(1, 2, 3)     # was 2x1, now 3 agents
    check("grid: 2x1 + 3rd agent -> 3x1 (not 2x2)",
          (e21.rows, e21.cols) == (1, 3) and len(e21.empty_cells) == 0)
    e31 = explicit_grid(1, 3, 4)     # was 3x1, now 4 agents
    check("grid: 3x1 + 4th agent -> 2x2 (not 3x2)",
          (e31.rows, e31.cols) == (2, 2) and len(e31.empty_cells) == 0)
    # a deliberate vertical stack stays vertical on overflow (orientation bias)
    e12 = explicit_grid(2, 1, 3)     # was 1x2, now 3 agents
    check("grid: 1x2 + 3rd agent stays vertical -> 1x3",
          (e12.rows, e12.cols) == (3, 1))
    # layout strings read WIDTH x HEIGHT (like screen resolutions): "3x1" is
    # three cards side by side, "1x3" three stacked. Parsing them rows-first
    # made every non-square layout apply TRANSPOSED vs its palette diagram.
    check("grid: parse_layout is width x height",
          parse_layout("auto") is None
          and parse_layout("3x2") == (2, 3)      # 3 across, 2 down
          and parse_layout("3x1") == (1, 3)      # horizontal strip
          and parse_layout("1x3") == (3, 1))     # vertical stack
    from app.widgets.grid_selector import LAYOUTS
    mismatched = [(s, r, c, parse_layout(s))
                  for (_lbl, s, r, c) in LAYOUTS
                  if s != "auto" and parse_layout(s) != (r, c)]
    check("grid: every palette swatch matches its applied layout (WYSIWYG)",
          not mismatched, mismatched)
    offered = {s for _lbl, s, _r, _c in LAYOUTS}
    check("grid: 3x1, 1x3, 4x1, 1x4 offered",
          {"3x1", "1x3", "4x1", "1x4"} <= offered, offered)


def test_workspace_folder_board_and_activity_panel():
    """Through the real window: the sidebar badge counts a workspace's
    agents, a new agent takes the workspace's folder, a fixed layout shows
    empty slots and persists, a Claude agent creates its workspace's board
    and writes its task to the roster, and the Activity panel opens, lists
    the roster and floats over a narrow window instead of widening it (it
    pushed the window off a 1080p screen)."""
    from PySide6.QtWidgets import QApplication

    from app import ui_theme
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-wsboard-"))
    proj_a, proj_b = tmp / "a", tmp / "b"
    proj_a.mkdir(); proj_b.mkdir()
    store = SessionStore(path=tmp / "s.json")
    win = create_main_window(store)
    win.resize(1500, 900)
    win.show()
    pump(150)
    mgr = win.manager
    wa = mgr.workspaces[0]
    mgr.rename_workspace(wa.id, "Alpha")
    mgr.set_workspace_path(wa.id, str(proj_a))
    mgr.create_workspace("Beta", str(proj_b))
    mgr.remove_terminal(wa.id, wa.agents[0].id)
    mgr.add_terminal(wa.id, build_spec(AgentKind.CMD, mgr.next_agent_name(wa.id),
                                       cwd=str(proj_a)), autostart=False)

    # dashboard stats reach the sidebar row's count badge
    row = win.sidebar._rows[wa.id][1]
    check("dashboard: count badge shows the agent tally",
          row.count_badge._count == 1, row.count_badge._count)
    check("dashboard: one agent not started yet -> stopped (grey) state",
          row.count_badge._state == "stopped", row.count_badge._state)

    # a folder change reaches new agents
    win.manager.set_workspace_path(wa.id, str(proj_b))
    na = mgr.add_terminal(wa.id, build_spec(AgentKind.CMD, "X", cwd=""), autostart=False)
    check("folder: new agent inherits changed path", na.spec.cwd == str(proj_b))
    win.manager.set_workspace_path(wa.id, str(proj_a))

    # a fixed layout applies through the page and persists
    page = win._pages[wa.id]
    page.set_layout("3x2")
    check("grid: page applies fixed layout with empty slots",
          len(page._empty_slots) >= 1)
    win.manager.set_layout(wa.id, "3x2")
    saved = {w["id"]: w for w in mgr.to_session_dict()["workspaces"]}
    check("grid: layout persisted", saved[wa.id].get("layout") == "3x2",
          saved[wa.id].get("layout"))

    # a Claude agent creates the shared board with a roster
    cl = mgr.add_terminal(wa.id, build_spec(AgentKind.CLAUDE, "Claude", cwd=str(proj_a)),
                          autostart=False)
    board = proj_a / ".aihive" / "board.md"
    check("board: Claude agent creates shared board", board.is_file())
    check("board: launch injects --add-dir + system prompt",
          "--add-dir" in cl.spec.effective_args()
          and "--append-system-prompt" in cl.spec.effective_args())
    cl.set_task("wiring auth")
    pump(30)
    check("board: current task written to roster",
          "wiring auth" in board.read_text(encoding="utf-8"))
    check("board: Beta workspace stays isolated",
          not (proj_b / ".aihive" / "board.md").is_file()
          or "Claude" not in (proj_b / ".aihive" / "board.md").read_text(encoding="utf-8"))

    # the Activity panel opens and lists the roster
    win._toggle_activity(wa.id)
    check("activity: panel opens", win.activity_panel.is_open())
    check("activity: roster lists agents", len(win.activity_panel._items) >= 1)
    win._toggle_activity(wa.id)
    pump(250)  # let the conceal animation finish
    check("activity: panel closes", not win.activity_panel.is_open())

    # a narrow window: the panel floats over the terminals instead of raising
    # the window's minimum width (which pushed the window off a 1080p screen)
    win.resize(1250, 900)
    pump(100)
    min_before = win.minimumSizeHint().width()
    win._toggle_activity(wa.id)
    # the 160 ms reveal ran past a fixed 300 ms pump on a loaded parallel
    # run (width 167 of 320), so wait for it to settle, up to 5 s
    for _ in range(100):
        pump(50)
        if win.activity_panel.width() == 320:
            break
    check("activity: narrow window floats the panel",
          win._activity_floating and win.activity_panel.width() == 320,
          (win._activity_floating, win.activity_panel.width()))
    check("activity: open panel leaves the window's minimum width alone",
          win.minimumSizeHint().width() <= min_before,
          (min_before, win.minimumSizeHint().width()))
    # the header's right end holds New Agent and this panel's own toggle
    page = win._pages[wa.id]
    check("activity: the floating panel starts below the workspace "
          "header",
          win.activity_panel.geometry().top() == page.header.height() > 0,
          (win.activity_panel.geometry(), page.header.height()))
    win._toggle_activity(wa.id)
    pump(250)

    win.close()
    pump(200)
    ui_theme.CONSOLE_FONT_PX = ui_theme.DEFAULT_CONSOLE_PX
    shutil.rmtree(tmp, ignore_errors=True)


def _repoint_window(prefix):
    """(tmp, pa, pb, win, mgr, wa): a shown window whose first workspace
    points at pa and holds no agent."""
    from PySide6.QtWidgets import QApplication
    from app.session_store import SessionStore
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)
    tmp = Path(tempfile.mkdtemp(prefix=prefix))
    pa, pb = tmp / "a", tmp / "b"
    pa.mkdir(); pb.mkdir()
    win = create_main_window(SessionStore(path=tmp / "s.json"))
    win.resize(1500, 900)
    win.show()
    pump(120)
    mgr = win.manager
    wa = mgr.workspaces[0]
    mgr.set_workspace_path(wa.id, str(pa))
    mgr.remove_terminal(wa.id, wa.agents[0].id)
    return tmp, pa, pb, win, mgr, wa


@outside_git()
def test_workspace_repoint_takes_agents_and_board():
    """A workspace pointed at a new folder takes its agents along: their cwd
    follows, their board access moves to the new board, and that board
    exists at once. The model's set_layout drives the page. A folder with
    no repository reads as no changed files, fast."""
    from app.coordination import git_changed_files
    from app.process_worker import AgentKind, build_spec

    tmp, pa, pb, win, mgr, wa = _repoint_window("ai-hive-repoint-")
    check("repoint: a folder with no repository has no changed files",
          git_changed_files(str(pa)) == [])
    cl = mgr.add_terminal(wa.id, build_spec(AgentKind.CLAUDE, "Claude",
                                            cwd=str(pa)), autostart=False)
    mgr.set_workspace_path(wa.id, str(pb))
    check("repoint: an existing agent's cwd follows the new folder",
          cl.spec.cwd == str(pb))
    check("repoint: its board access moves to the new board",
          any(str(pb) in d for d in cl.spec.extra_dirs), cl.spec.extra_dirs)
    check("repoint: the new board is scaffolded at once",
          (pb / ".aihive" / "board.md").is_file())
    mgr.set_layout(wa.id, "2x2")
    check("layout: the model's set_layout updates the page",
          win._pages[wa.id]._layout == "2x2")
    win.close()
    pump(200)
    shutil.rmtree(tmp, ignore_errors=True)


def test_line_card_font_survives_global_change():
    """A line-mode card's own font size is a per-widget stylesheet, so the
    app stylesheet cannot override it, and a global font change keeps it."""
    from app import ui_theme
    from app.process_worker import AgentKind, build_spec

    tmp, pa, pb, win, mgr, wa = _repoint_window("ai-hive-linefont-")
    try:
        line = mgr.add_terminal(wa.id, build_spec(
            AgentKind.CMD, "Line", cwd=str(pa), pty=False), autostart=False)
        lcard = win._pages[wa.id].card_for(line.id)
        lcard._font_delta(+3)
        want = ui_theme.CONSOLE_FONT_PX + 3
        check("line font: the card applies its size per widget",
              f"{want}px" in lcard.console.styleSheet(),
              lcard.console.styleSheet())
        check("line font: current_font_px reflects the override",
              lcard.current_font_px() == want)
        win._change_global_font(-1)
        check("line font: a global change keeps the card's own size",
              f"{want}px" in lcard.console.styleSheet(),
              lcard.console.styleSheet())
        win.close()
        pump(200)
    finally:
        ui_theme.CONSOLE_FONT_PX = ui_theme.DEFAULT_CONSOLE_PX
        shutil.rmtree(tmp, ignore_errors=True)


def test_activity_button_follows_workspace():
    """The Activity button is lit on the workspace the panel is open for:
    switching workspace moves the light, closing the panel clears all."""
    tmp, pa, pb, win, mgr, wa = _repoint_window("ai-hive-actbtn-")
    wb = mgr.create_workspace("B", str(pb))
    win._toggle_activity(wa.id)
    check("activity button: lit on A when the panel is open on A",
          win._pages[wa.id].activity_btn.isChecked())
    mgr.set_active(wb.id)
    pump(30)
    check("activity button: switching to B moves the light to B",
          not win._pages[wa.id].activity_btn.isChecked()
          and win._pages[wb.id].activity_btn.isChecked())
    win._toggle_activity(wb.id)
    pump(30)
    check("activity button: closing the panel clears every button",
          not win._pages[wa.id].activity_btn.isChecked()
          and not win._pages[wb.id].activity_btn.isChecked())
    win.close()
    pump(200)
    shutil.rmtree(tmp, ignore_errors=True)


def test_private_csi_never_underlines():
    """A keyboard-protocol private CSI (modifyOtherKeys "ESC[>4;2m") is
    stripped before the screen sees it. Read as plain SGR it was SGR 4, and
    every glyph after it in Claude's output came out underlined."""
    from PySide6.QtWidgets import QApplication
    from app.widgets.terminal_view import TerminalView

    QApplication.instance() or QApplication([])
    tv = TerminalView(rows=4, cols=30)
    tv.feed("\x1b[>4;2m\x1b[38;2;255;193;7mGOLD")  # modifyOtherKeys + truecolor
    cell = next(tv.screen.buffer[0][c] for c in range(30)
                if tv.screen.buffer[0][c].data.strip())
    check("render: modifyOtherKeys never forces an underline",
          not cell.underscore and cell.fg == "ffc107")
    tv.deleteLater()


def test_themes():
    """Winamp-style skin registry: apply_theme rewrites Palette/ANSI/fonts in
    place (so all Palette.X reads follow the skin), Scriptorium Dark stays the
    shipped palette, build_qss reflects the active theme, and the choice
    persists across a save/restore."""
    from PySide6.QtWidgets import QApplication
    from app import ui_theme
    from app.session_store import SessionStore
    from main import create_main_window, setup_application

    check("themes: ids match their keys and names are unique",
          all(k == t.id for k, t in ui_theme.THEMES.items())
          and len({t.name for t in ui_theme.THEMES.values()})
          == len(ui_theme.THEMES))

    # apply_theme mutates the SAME Palette/ANSI_16 objects in place
    ansi_obj = ui_theme.ANSI_16
    ui_theme.apply_theme("scriptorium-dark")
    dark_qss = ui_theme.build_qss()
    ui_theme.apply_theme("illuminated-manuscript")
    check("themes: apply_theme mutates Palette in place (same refs update)",
          ui_theme.Palette.BG_ROOT == "#e6d7b1"
          and ui_theme.Palette.CARDHEAD_FG == "#f0d777")
    check("themes: ANSI_16 is refreshed in the SAME list object",
          ui_theme.ANSI_16 is ansi_obj and ui_theme.ANSI_16[0] == "#5a4636")
    ms_qss = ui_theme.build_qss()
    check("themes: build_qss reflects the active skin",
          "#e6d7b1" in ms_qss and "#e6d7b1" not in dark_qss
          and "#12100c" in dark_qss)
    check("themes: unknown id falls back to default",
          ui_theme.apply_theme("nope").id == ui_theme.DEFAULT_THEME_ID)

    # persistence: a saved theme restores and drives the dropdown
    app = QApplication.instance() or QApplication([])
    setup_application(app)
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-theme-"))
    store = SessionStore(path=tmp / "s.json")
    store.save({"version": 3, "active": "w", "workspaces": [
        {"id": "w", "name": "W", "project_path": str(tmp), "layout": "auto",
         "terminals": []}], "ui": {"theme": "illuminated-manuscript"}})
    win = create_main_window(store)
    check("themes: saved skin restored on launch",
          win._theme_id == "illuminated-manuscript"
          and ui_theme.Palette.BG_ROOT == "#e6d7b1")
    check("themes: dropdown reflects the restored skin",
          win.top_bar.theme_select.currentData() == "illuminated-manuscript")
    # Phase B ornament: the illuminated page border shows + opens root margins
    # only for the manuscript skin; hidden and flush for the others
    # isHidden(), not isVisible(): the window isn't shown in this headless test,
    # so isVisible() is always False; isHidden() reflects the explicit setVisible
    check("themes: manuscript shows the illuminated border",
          not win._page_border.isHidden()
          and win._root_layout.contentsMargins().top() > 0)
    # The top bar sits flush under the border's top strip. A gap there read
    # as part of the header band and the bar's contents looked low in it.
    from app.widgets.ornaments import PageBorder as _PB
    for tid in ("illuminated-manuscript", "adeptus-mechanicus"):
        win._change_theme(tid)
        mg = win._root_layout.contentsMargins()
        check(f"themes: {tid} top bar flush under the top strip",
              mg.top() == _PB.INSET + _PB.THICK and mg.left() > mg.top(),
              f"margins top={mg.top()} left={mg.left()}")
    win._change_theme("obsidian")
    check("themes: live switch updates palette + dropdown",
          ui_theme.Palette.BG_ROOT == "#0f1117"
          and win.top_bar.theme_select.currentData() == "obsidian")
    check("themes: non-manuscript skin hides the border (flush)",
          win._page_border.isHidden()
          and win._root_layout.contentsMargins().top() == 0)
    check("themes: switch is written to the session payload",
          win._session_payload()["ui"]["theme"] == "obsidian")
    win.close()

    # the ornament widgets paint without error under both illuminated and
    # plain themes (exercises the QSvgRenderer + QPainter paths)
    from app.widgets.ornaments import DropCap, LogoRoundel, PageBorder
    for tid in ("illuminated-manuscript", "adeptus-mechanicus", "scriptorium-dark"):
        ui_theme.apply_theme(tid)
        for W in (DropCap, LogoRoundel, PageBorder):
            w = W("A") if W is DropCap else W()
            w.resize(200, 160)
            w.grab()  # runs paintEvent; raises if the paint path is broken
            w.deleteLater()

    # The Mechanicus aquila draws its right half once and mirrors it with
    # <use>. QtSvg drops what it can't parse without a word, which would leave
    # a one-winged or blank crest, so both wings must come out phosphor green.
    ui_theme.apply_theme("adeptus-mechanicus")
    pb = PageBorder()
    pb.resize(900, 120)
    crest = pb.grab().toImage()
    pb.deleteLater()
    ui_theme.apply_theme(ui_theme.DEFAULT_THEME_ID)

    def _phosphor(x0, x1, y0=PageBorder.INSET,
                  y1=PageBorder.INSET + PageBorder.THICK):
        return sum(1 for x in range(x0, x1) for y in range(y0, y1)
                   if (c := crest.pixelColor(x, y)).green() > 170
                   and c.green() > c.red() + 60)
    left, right = _phosphor(400, 440), _phosphor(460, 500)
    check("themes: mechanicus aquila paints both wings",
          left > 40 and right > 40, f"left={left} right={right}")
    # The heads sit above the wing arms, so these rows see only the body's
    # <use>s: about 38 green pixels a side, none with the body dropped.
    left, right = _phosphor(437, 449, 7, 12), _phosphor(451, 463, 7, 12)
    check("themes: mechanicus aquila paints both heads",
          left > 15 and right > 15, f"left={left} right={right}")

    # SHAPED-ICON GUARANTEE. The artwork is exported flat on a near-black
    # ground; shipping that unkeyed put a hard black square in the title bar,
    # the taskbar, Alt+Tab and the Start tile (all of which can be light), and
    # the same bitmap backs LogoRoundel, where it read as a cold black tile on
    # the warm panel. generate_app_icon.py keys the ground out and trims to the
    # mark, so both assets must arrive with see-through corners; a future flat
    # re-export that skipped that step would fail here rather than quietly
    # reinstating the square.
    from PySide6.QtGui import QImage
    icons = str(ROOT / "app" / "assets" / "icons")
    shaped, opaque_corner = [], []
    for asset in ("app_logo.png", "app_icon.ico"):
        img = QImage(os.path.join(icons, asset))
        if img.isNull():
            opaque_corner.append(f"{asset}: missing")
            continue
        w, h = img.width(), img.height()
        alphas = [img.pixelColor(x, y).alpha() for x, y in
                  ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1))]
        (shaped if not any(alphas) else opaque_corner).append(
            f"{asset}: {alphas}")
        # and the mark itself has to still be there — a key that ate the
        # artwork would also leave the corners clear. A RATIO, because the
        # .ico hands QImage whichever single frame it likes (a 16px one here),
        # so an absolute sample count would only measure that choice.
        step_x, step_y = max(1, w // 40), max(1, h // 40)
        pts = [(x, y) for y in range(0, h, step_y) for x in range(0, w, step_x)]
        ink = sum(1 for x, y in pts if img.pixelColor(x, y).alpha() > 200)
        if ink < len(pts) * 0.25:
            opaque_corner.append(
                f"{asset}: only {ink}/{len(pts)} samples are opaque")
    check("themes: shipped icon assets are shaped, not opaque squares",
          len(shaped) == 2 and not opaque_corner, opaque_corner)

    # CONTRAST GUARANTEE (chrome): every skin's text tokens must clearly read
    # on their own backgrounds — the fix behind the white-on-vellum report.
    from PySide6.QtGui import QColor
    from app.widgets.terminal_view import (contrast_ratio, legible_color,
                                           LEGIBLE_TARGET)
    fails = []
    for t in ui_theme.THEMES.values():
        pairs = [  # (fg, bg, min-ratio, label)
            (t.text, t.bg_panel, 4.5, "text/panel"),
            (t.text, t.bg_card, 4.5, "text/card"),
            (t.text, t.bg_root, 4.5, "text/root"),
            (t.console_fg, t.bg_console, 4.5, "console"),
            (t.cardhead_fg, t.bg_cardhead, 4.5, "cardhead"),
            (t.appname_fg, t.bg_panel, 4.0, "appname"),
            (t.input_echo, t.bg_input, 4.0, "input-echo"),
            (t.text_dim, t.bg_panel, 3.0, "text_dim"),
            (t.cardhead_sub, t.bg_cardhead, 3.0, "cardhead_sub"),
            (t.selection_fg, t.selection, 3.0, "selection"),
        ]
        for fg, bg, mn, label in pairs:
            r = contrast_ratio(QColor(fg), QColor(bg))
            if r < mn:
                fails.append(f"{t.id}:{label}={r:.2f}<{mn}")
    check("themes: all chrome text meets contrast in every skin", not fails, fails)

    # VENDOR INK. The model chip is coloured by provider and NOT by the skin,
    # so it is the one chrome token a new theme cannot tune -- every skin has
    # to stay readable under it instead. Every running-head is dark today,
    # including the manuscript's ultramarine, which is why the inks are lifted
    # from the vendors' own #d97757 / #4285f4 (those land at 3.8:1 and 3.3:1
    # there). A future light running-head fails here rather than shipping a
    # washed-out chip.
    ink_fails = []
    for t in ui_theme.THEMES.values():
        for key, ink in ui_theme.PROVIDER_INK.items():
            r = contrast_ratio(QColor(ink), QColor(t.bg_cardhead))
            if r < 4.5:
                ink_fails.append(f"{t.id}:{key}={r:.2f}")
    check("themes: vendor model-chip inks read on every running-head",
          not ink_fails, ink_fails)

    # the checked-checkbox tick must be clearly visible on the accent fill in
    # every skin (the near-invisible-default-tick report). _check_icon_path
    # picks black/white for max contrast; assert the chosen tick clears the 3:1
    # graphical-contrast target on each accent.
    ck_fails = []
    for t in ui_theme.THEMES.values():
        path = ui_theme._check_icon_path(t.accent_gold)
        if not path or not os.path.isfile(path):
            ck_fails.append(f"{t.id}:no-icon")
            continue
        with open(path, encoding="utf-8") as f:
            stroke = f.read().split("stroke='")[1].split("'")[0]
        r = contrast_ratio(QColor(stroke), QColor(t.accent_gold))
        if r < 3.0:
            ck_fails.append(f"{t.id}:tick={r:.2f}")
    check("themes: checkbox tick contrasts with its accent fill", not ck_fails,
          ck_fails)

    # CONTRAST GUARANTEE (terminal): whatever color a child emits, the glyph is
    # forced readable on its actual background (the invisible-Claude-on-vellum
    # bug); text that is already readable is left untouched.
    vellum, ink = QColor("#fbf4df"), QColor("#0d0d0d")
    check("legible: white-on-vellum rescued to readable",
          contrast_ratio(legible_color(QColor("#ffffff"), vellum), vellum)
          >= LEGIBLE_TARGET - 0.05)
    check("legible: light-grey-on-vellum rescued to readable",
          contrast_ratio(legible_color(QColor("#c9d1d9"), vellum), vellum)
          >= LEGIBLE_TARGET - 0.05)
    check("legible: dark-on-dark rescued to readable",
          contrast_ratio(legible_color(QColor("#222222"), ink), ink)
          >= LEGIBLE_TARGET - 0.05)
    already = QColor("#c9d1d9")
    check("legible: already-readable text is left unchanged",
          legible_color(already, ink) == already)
    check("legible: hue is preserved when rescuing (blue stays blueish)",
          legible_color(QColor("#88bbff"), vellum).hue()
          in range(QColor("#88bbff").hue() - 25, QColor("#88bbff").hue() + 25))

    ui_theme.apply_theme("scriptorium-dark")  # leave the default active
    shutil.rmtree(tmp, ignore_errors=True)


def test_saved_look_before_widgets():
    """main() makes the saved theme and console font active in
    setup_application, before any widget exists. Applied after the window
    was built, each one restyled every widget through
    QApplication.setStyleSheet (4.5 s for one user's 2700 widgets), and the
    font branch called set_font_size on every card, a full replay of each
    restored screen (5.8 s more). A per-agent font still beats the global one,
    and a session whose values aren't active yet (the suite's path) still
    gets both from _restore_ui_state."""
    from PySide6.QtWidgets import QApplication

    from app import ui_theme
    from app.pty_worker import HAS_CONPTY
    from app.session_store import SessionStore
    from app.widgets import terminal_card as tc
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-look-"))
    term = {"role": "", "cwd": str(tmp), "user_program": "", "user_args": [],
            "provider": "", "model": "", "effort": "", "custom_command": "",
            "is_orchestrator": False, "task": "", "assignment": "idle",
            "auto_created": False, "session_id": "", "kind": "powershell",
            "running": False}
    terminals = [{**term, "name": "Line", "pty": False, "font_px": 18}]
    if HAS_CONPTY:
        terminals += [{**term, "name": "Plain", "pty": True, "font_px": 0},
                      {**term, "name": "Own", "pty": True, "font_px": 18}]
    store = SessionStore(path=tmp / "session.json")
    store.save({"version": 3, "active": "w", "workspaces": [
        {"id": "w", "name": "W", "project_path": str(tmp), "layout": "auto",
         "terminals": terminals}],
        "ui": {"theme": "adeptus-mechanicus", "console_font_px": 15,
               "terminal_font": "theme", "terminal_letter_px": 2}})

    def cards(win):
        return {c.agent.spec.name: c
                for c in win._pages[win.manager.workspaces[0].id].cards}

    def fonts_hold(win, label):
        by_name = cards(win)
        check(f"look: {label}: a line-mode agent keeps its own font",
              "font-size: 18px" in by_name["Line"].console.styleSheet(),
              by_name["Line"].console.styleSheet())
        if HAS_CONPTY:
            check(f"look: {label}: a pty card follows the saved global font",
                  by_name["Plain"].terminal.font_size() == 15,
                  by_name["Plain"].terminal.font_size())
            check(f"look: {label}: a pty agent's own font beats the global one",
                  by_name["Own"].terminal.font_size() == 18,
                  by_name["Own"].terminal.font_size())
            # Terminal font "theme" on Adeptus Mechanicus, and spacing, reach
            # both, the Own card at its own size
            faces = [(c.terminal.font_families(), c.terminal.letter_spacing())
                     for c in (by_name["Plain"], by_name["Own"])]
            check(f"look: {label}: every pty card has the saved terminal "
                  "font and letter spacing",
                  faces == [(["Share Tech Mono", "Consolas"], 2)] * 2, faces)

    real_set = QApplication.setStyleSheet
    real_init = tc.TerminalCard.__init__
    restyles, built, loads = [], [], []

    def counting_set(self, qss):
        if built:
            restyles.append(len(qss))
        return real_set(self, qss)

    def marking_init(self, *a, **kw):
        built.append(True)
        return real_init(self, *a, **kw)

    chrome = app.property("chromeFamily") or "Segoe UI"
    try:
        # main()'s path: load once, apply the look, hand the factory the
        # session it already has
        session = store.load()
        setup_application(app, session.get("ui"))
        check("look: setup_application makes the saved theme active",
              ui_theme.ACTIVE_THEME.id == "adeptus-mechanicus")
        check("look: ...and the saved console font",
              ui_theme.CONSOLE_FONT_PX == 15)
        check("look: ...and the terminal font and letter spacing",
              ui_theme.TERMINAL_FONT == "theme"
              and ui_theme.TERMINAL_LETTER_PX == 2)
        real_load = store.load
        store.load = lambda: loads.append(True) or real_load()
        QApplication.setStyleSheet = counting_set
        tc.TerminalCard.__init__ = marking_init
        try:
            win = create_main_window(store, session)
        finally:
            QApplication.setStyleSheet = real_set
            tc.TerminalCard.__init__ = real_init
            del store.load
        check("look: precondition - the window built its cards", built)
        check("look: no app restyle once the first card exists",
              restyles == [], restyles)
        check("look: the factory reuses the session main() loaded",
              loads == [])
        check("look: the theme dropdown reflects the saved theme",
              win._theme_id == "adeptus-mechanicus"
              and win.top_bar.theme_select.currentData()
              == "adeptus-mechanicus")
        fonts_hold(win, "main path")
        win.close()

        # the suite's path: nothing active yet, so _restore_ui_state applies
        # both late, as it always did
        ui_theme.apply_theme(ui_theme.DEFAULT_THEME_ID)
        ui_theme.CONSOLE_FONT_PX = ui_theme.DEFAULT_CONSOLE_PX
        ui_theme.TERMINAL_FONT = ui_theme.DEFAULT_TERMINAL_FONT
        ui_theme.TERMINAL_LETTER_PX = 0
        app.setStyleSheet(ui_theme.build_qss(chrome))
        win2 = create_main_window(store)
        check("look: late path: the saved theme is restored",
              win2._theme_id == "adeptus-mechanicus"
              and ui_theme.ACTIVE_THEME.id == "adeptus-mechanicus")
        check("look: late path: ...and the saved console font",
              ui_theme.CONSOLE_FONT_PX == 15)
        fonts_hold(win2, "late path")
        win2.close()
    finally:
        # ui_theme is process-wide and later tests expect the default look
        ui_theme.apply_theme(ui_theme.DEFAULT_THEME_ID)
        ui_theme.CONSOLE_FONT_PX = ui_theme.DEFAULT_CONSOLE_PX
        ui_theme.TERMINAL_FONT = ui_theme.DEFAULT_TERMINAL_FONT
        ui_theme.TERMINAL_LETTER_PX = 0
        app.setStyleSheet(ui_theme.build_qss(chrome))
        shutil.rmtree(tmp, ignore_errors=True)


def test_single_instance_guard():
    """One AI Hive per user: a kernel mutex, and a second acquisition is
    refused (fail closed). Uses its own mutex name, since the real app may
    be running during a test run."""
    from main import _single_instance_guard

    mtx = f"Local\\ai-hive-test-{os.getpid()}"
    first = _single_instance_guard(mtx)
    check("guard: first instance acquires the mutex", bool(first))
    second = _single_instance_guard(mtx)
    check("guard: second instance is refused (fail closed)", second is None)
    if sys.platform == "win32" and first:
        import ctypes
        ctypes.windll.kernel32.CloseHandle(first)


def test_only_the_user_renames():
    """set_name, the user's rename, is the only thing that renames an agent:
    it changes the display name alone, flags it custom so numbering skips
    it, and the flag survives a save (the degraded one too). Task, name and
    assignment changes each mark the session dirty."""
    from PySide6.QtWidgets import QApplication

    from app.process_worker import AgentKind, AgentSpec, build_spec
    from app.terminal_agent import AssignmentState
    from app.workspace_manager import WorkspaceManager

    QApplication.instance() or QApplication([])
    mgr = WorkspaceManager()
    ws = mgr.create_workspace("Names", project_path=SCRATCH_CWD)
    a1 = mgr.add_terminal(ws.id, build_spec(AgentKind.CMD, "Agent 1",
                                            cwd=SCRATCH_CWD), autostart=False)
    dirty = {"n": 0}
    mgr.dirty.connect(lambda: dirty.__setitem__("n", dirty["n"] + 1))
    a1.set_task("write the docs")
    check("autosave: task change marks dirty", dirty["n"] >= 1, dirty["n"])
    before = dirty["n"]
    a1.set_assignment(AssignmentState.COMPLETED)
    check("autosave: assignment change marks dirty", dirty["n"] > before)

    names_seen = []
    a1.name_changed.connect(names_seen.append)
    before = dirty["n"]
    a1.set_name("Scribe")
    check("rename: set_name changes only the display name",
          a1.spec.name == "Scribe" and a1.spec.role == "cmd",
          f"name={a1.spec.name} role={a1.spec.role}")
    check("rename: set_name flags the name custom, emits and marks dirty",
          a1.spec.custom_name and names_seen == ["Scribe"]
          and dirty["n"] > before, names_seen)
    mgr.add_terminal(ws.id, build_spec(AgentKind.CMD, "Agent 2",
                                       cwd=SCRATCH_CWD), autostart=False)
    check("rename: next_agent_name is max+1, ignoring custom names",
          mgr.next_agent_name(ws.id) == "Agent 3", mgr.next_agent_name(ws.id))
    restored = AgentSpec.from_dict(a1.spec.to_dict())
    check("rename: custom_name round-trips through to_dict/from_dict",
          restored.name == "Scribe" and restored.custom_name is True,
          f"name={restored.name} custom={restored.custom_name}")
    check("rename: the degraded save keeps custom_name",
          "custom_name" in mgr._agent_dict_safe(a1))
    for a in mgr.all_agents():
        a.dispose()


def test_session_load_recovery():
    """A session.json AI Hive cannot use never stops the launch: it is
    renamed to .bak, session.json.1 is restored with a notice and kept aside
    where no save rotates it, and a malformed shape is normalized before any
    startup reader sees it. A file PowerShell's Set-Content wrote (cp1252)
    used to raise at load and lose the session."""
    import json as _json
    from PySide6.QtWidgets import QApplication

    from app.session_store import SessionStore, normalize_session
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-loadfix-"))

    def load(store):
        try:
            return store.load(), None
        except Exception as e:  # noqa: BLE001 - the check is that it can't
            return None, e

    def log_of(sp):
        try:
            return sp.with_suffix(".log").read_text(encoding="utf-8")
        except OSError:
            return ""

    # --- cp1252 (what PowerShell 5.1 Set-Content writes), .json.1 is good ---
    d = tmp / "cp1252"
    d.mkdir()
    sp = d / "session.json"
    good = {"version": 6, "workspaces": [{"name": "Good", "terminals": []}]}
    prev = sp.with_suffix(".json.1")
    prev.write_text(_json.dumps(good), encoding="utf-8")
    sp.write_bytes('{"workspaces": [{"name": "caf…"}]}'.encode("cp1252"))
    store = SessionStore(path=sp)
    got, raised = load(store)
    keep = d / "session.json.1.keep"
    check("load-recover: a cp1252 session.json does not raise",
          raised is None, repr(raised))
    check("load-recover: ...it is renamed to .bak with a LOAD-FAIL line",
          sp.with_suffix(".json.bak").is_file() and not sp.exists()
          and "LOAD-FAIL UnicodeDecodeError" in log_of(sp), log_of(sp))
    check("load-recover: ...and the valid session.json.1 is restored",
          got == good and "LOAD-RECOVER from session.json.1" in log_of(sp),
          (got, log_of(sp)))
    check("load-recover: ...kept aside under a name no save rotates",
          keep.is_file()
          and _json.loads(keep.read_text(encoding="utf-8")) == good)
    check("load-recover: ...and the user gets a notice that says so",
          "session.json.1" in store.load_notice
          and "session.json.bak" in store.load_notice
          and "session.json.1.keep" in store.load_notice
          and "—" not in store.load_notice, store.load_notice)

    kept_bytes = keep.read_bytes()
    store.save({"version": 6, "gen": 1, "workspaces": []})
    store.save({"version": 6, "gen": 2, "workspaces": []})
    store.save({"version": 6, "gen": 3, "workspaces": []})
    check("load-recover: saves after a failed load rotate session.json.1 as "
          "usual, but the kept copy survives unchanged",
          keep.read_bytes() == kept_bytes
          and _json.loads(prev.read_text(encoding="utf-8")).get("gen") == 2,
          prev.read_text(encoding="utf-8")[:80])

    # a second failed load never overwrites the first kept copy
    sp.write_text("{truncated", encoding="utf-8")
    got2, raised = load(SessionStore(path=sp))
    keeps = sorted(p.name for p in d.iterdir() if ".keep" in p.name)
    check("load-recover: a later failed load keeps the first copy and adds "
          "a timestamped one",
          raised is None and got2.get("gen") == 2 and len(keeps) == 2
          and keep.read_bytes() == kept_bytes, keeps)

    # --- a [] root ---------------------------------------------------------
    d = tmp / "list-root"
    d.mkdir()
    sp = d / "session.json"
    sp.write_text("[]", encoding="utf-8")
    store = SessionStore(path=sp)
    got, raised = load(store)
    check("load-recover: a [] root is a failed load: renamed to .bak, "
          "audited, and an empty session",
          raised is None and got == {}
          and sp.with_suffix(".json.bak").read_text(encoding="utf-8") == "[]"
          and "LOAD-FAIL root is list" in log_of(sp), (got, log_of(sp)))
    check("load-recover: ...with a notice that nothing could be restored",
          "no earlier copy" in store.load_notice, store.load_notice)
    store.save({"version": 6, "workspaces": []})
    store.save({"version": 6, "workspaces": []})
    check("load-recover: ...and the [] file never becomes session.json.1",
          _json.loads(sp.with_suffix(".json.1").read_text(
              encoding="utf-8")) == {"version": 6, "workspaces": []})
    sp.write_text('"x"', encoding="utf-8")
    got, raised = load(SessionStore(path=sp))
    check("load-recover: a string root is refused the same way",
          raised is None and got.get("version") == 6
          and "LOAD-FAIL root is str" in log_of(sp), log_of(sp))

    # --- malformed fields: the ticket's normalization -----------------------
    d = tmp / "fields"
    d.mkdir()
    sp = d / "session.json"
    sp.write_text(_json.dumps({
        "version": 6, "ui": None,
        "workspaces": [1, "x", None,
                       {"name": "Kept", "terminals": [None, 3, {}]},
                       {"name": "Odd", "terminals": "x"}]}),
        encoding="utf-8")
    store = SessionStore(path=sp)
    got, raised = load(store)
    check("load-recover: \"ui\": null becomes {} and non-object workspace "
          "and terminal entries are dropped, with audit lines",
          raised is None and got["ui"] == {}
          and [w["name"] for w in got["workspaces"]] == ["Kept", "Odd"]
          and got["workspaces"][0]["terminals"] == [{}]
          and got["workspaces"][1]["terminals"] == []
          and "LOAD-SKIP" in log_of(sp) and sp.is_file(), (got, log_of(sp)))
    check("load-recover: a wrong-typed workspaces list becomes empty",
          normalize_session({"workspaces": {"a": 1}})["workspaces"] == [])
    try:
        setup_application(app, got.get("ui"))
        win = create_main_window(store, got)
        ok, why = True, ""
    except Exception as e:  # noqa: BLE001
        win, ok, why = None, False, repr(e)
    check("load-recover: the startup readers survive what load() returned",
          ok and win is not None
          and [w.name for w in win.manager.workspaces] == ["Kept", "Odd"], why)
    if win is not None:
        win.close()
        app.processEvents()

    # --- a launch stopped between the rename and its first save -----------
    d = tmp / "missing"
    d.mkdir()
    sp = d / "session.json"
    sp.with_suffix(".json.1").write_text('{"version": 6, "gen": "prev"}',
                                         encoding="utf-8")
    store = SessionStore(path=sp)
    got, raised = load(store)
    check("load-recover: a missing session.json beside a session.json.1 is "
          "recovered again, not a first run",
          raised is None and got.get("gen") == "prev"
          and "session.json missing" in log_of(sp)
          and "could not find" in store.load_notice, (got, store.load_notice))
    sp.write_text("{broken", encoding="utf-8")
    load(SessionStore(path=sp))
    sp.write_text("{broken again", encoding="utf-8")
    load(SessionStore(path=sp))
    baks = sorted(p.name for p in d.iterdir() if ".bak" in p.name)
    check("load-recover: a second unreadable file never replaces the first "
          ".bak", len(baks) == 2
          and (d / "session.json.bak").read_text(encoding="utf-8")
          == "{broken", baks)
    sp.with_suffix(".json.1").write_text(
        '{"version": 6, "workspaces": [{"name": "Prev"}]}', encoding="utf-8")
    sp.write_text('{"version": 6, "workspaces": null}', encoding="utf-8")
    got, raised = load(SessionStore(path=sp))
    check("load-recover: a workspace list that is no list is a failed load, "
          "so its first save cannot rotate the good copy away",
          raised is None and got.get("workspaces") == [{"name": "Prev"}]
          and "LOAD-FAIL workspaces is NoneType" in log_of(sp), got)
    sp.write_text('{"version": 6, "workspaces": [null, 3]}', encoding="utf-8")
    got, raised = load(SessionStore(path=sp))
    check("load-recover: ...and so is a list with no usable workspace in it",
          raised is None and got.get("workspaces") == [{"name": "Prev"}]
          and "workspaces has no usable entry" in log_of(sp), got)

    class RefusingStore(SessionStore):
        def _archive(self, src, name):
            raise PermissionError("access is denied")
    sp.write_text("{broken", encoding="utf-8")
    refusing = RefusingStore(path=sp)
    got, raised = load(refusing)
    check("load-recover: a folder Windows refuses during recovery still "
          "opens AI Hive, with a notice and a LOAD-ERROR line",
          raised is None and got == {} and "LOAD-ERROR PermissionError"
          in log_of(sp) and "could not read the folder" in refusing.load_notice,
          (got, refusing.load_notice))
    fresh = tmp / "fresh" / "session.json"
    store = SessionStore(path=fresh)
    check("load-recover: a first run (no files at all) is quiet",
          store.load() == {} and not store.load_notice
          and not fresh.parent.exists())
    shutil.rmtree(tmp, ignore_errors=True)


def test_hook_rearmed_on_restore_without_bridge():
    """A restored agent gets its SessionStart hook back even when the board
    bridge is off (no Qt network, or the listen failed): the hook does not
    need the bridge, and an agent without it loses its live conversation id
    on /clear or /compact."""
    from PySide6.QtWidgets import QApplication
    from app import session_hook
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-harden-"))
    win = create_main_window(SessionStore(path=tmp / "s.json"))
    try:
        ws = win.manager.workspaces[0]
        spec = build_spec(AgentKind.CLAUDE, "Restored", cwd=str(tmp), pty=True)
        agent = win.manager.add_terminal(ws.id, spec, autostart=False)
        win.bridge.enabled = False          # no Qt network / listen failed
        agent.spec.settings_path = ""        # an un-armed restored agent
        agent.spec.env.pop(session_hook.AGENT_ID_ENV, None)
        win._rearm_agent_configs()
        check("hook: re-armed on restore even when the bridge is disabled",
              agent.spec.settings_path == win._hook_settings_path
              and agent.spec.env.get(session_hook.AGENT_ID_ENV) == agent.id)
    finally:
        win.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_esc_carry_is_bounded():
    """A partial escape at the end of a chunk is carried to the next one so
    a split sequence still parses, but an unterminated OSC is not carried
    forever: re-prepending it to every chunk grew memory without bound and
    swallowed the stream. Only the view's own state shows the bound."""
    from PySide6.QtWidgets import QApplication
    from app.widgets.terminal_view import TerminalView, _MAX_ESC_CARRY

    QApplication.instance() or QApplication([])
    v = TerminalView()
    v.feed("\x1b[")  # a short, genuine partial escape is carried
    check("esc carry: a short partial escape is still carried",
          v._esc_carry == "\x1b[")
    v.feed("m")      # completes it
    v.feed("\x1b]0;" + "A" * (_MAX_ESC_CARRY + 100))  # unterminated OSC
    check("esc carry: an over-long unterminated OSC is not carried unbounded",
          len(v._esc_carry) <= _MAX_ESC_CARRY)
    v.feed("B" * 8000)
    check("esc carry: the carry stays bounded across chunks",
          len(v._esc_carry) <= _MAX_ESC_CARRY)
    v.deleteLater()


def test_scrollback_stays_anchored_past_history_cap():
    """A view scrolled back into history keeps showing the same lines while
    output keeps coming, also once history is full and every new line drops
    the oldest one. Counting by history length, the view drifted a line per
    line of output as soon as the cap was reached."""
    from PySide6.QtWidgets import QApplication
    from app.widgets.terminal_view import TerminalView, HISTORY_LINES

    QApplication.instance() or QApplication([])
    v = TerminalView()
    for i in range(HISTORY_LINES + 200):
        v.feed(f"line{i}\r\n")
    v.scroll_by(40)                  # the user scrolls back
    shown = v.visible_text()
    check("scrollback: precondition - the view is scrolled back",
          v.scroll_offset() == 40
          and f"line{HISTORY_LINES + 199}" not in shown, v.scroll_offset())
    v.feed("A\r\nB\r\nC\r\n")       # more lines scroll into a full history
    check("scrollback: a full history keeps the view on the same lines",
          v.visible_text() == shown, (shown[:60], v.visible_text()[:60]))
    v.deleteLater()


def test_codex_submit_waits_for_echo():
    """Auto-continue typed its line into Codex 0.180 and the Enter became a
    new line in the box: Codex reads typed text as a paste until it has drawn
    it, 690-805 ms after the write, and the Enter came at 350 ms. Reproduced
    live 2/2 before the fix, 0/6 after."""
    from PySide6.QtWidgets import QApplication
    from app import terminal_agent as ta
    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import TerminalAgent
    from app.widgets.main_window import AUTO_CONTINUE_TEXT

    QApplication.instance() or QApplication([])

    def agent():
        writes = []
        a = TerminalAgent(build_spec(AgentKind.OPENAI, "Codex",
                                     cwd=SCRATCH_CWD, pty=True))
        a.worker = type("W", (), {
            "write": lambda s, d: (writes.append(d), True)[1],
            "is_running": lambda s: True, "start": lambda s: None,
            "restart": lambda s: None, "dispose": lambda s: None})()
        a._prompt_ready = True
        return a, writes

    drawn = ("\x1b[?2026h\x1b[?25l\x1b[63;1H\u203a\x1b[63;3H"
             + AUTO_CONTINUE_TEXT + "\x1b[?2026l")
    floor = ta.TASK_SUBMIT_MS + 150

    a, writes = agent()
    a.nudge(AUTO_CONTINUE_TEXT)
    pump(floor)
    check("codex-submit: no Enter while Codex has not drawn the text",
          writes == [AUTO_CONTINUE_TEXT], writes)
    a._on_pty_output("", drawn)
    check("codex-submit: ...nor in the same instant it does, its paste "
          "window is still open", "\r" not in writes, writes)
    a.write("\r")
    check("codex-submit: the user's own Enter in that window does not cancel "
          "AI Hive's", a.submit_in_flight())
    del writes[1:]
    pump(ta.CODEX_ECHO_BEAT_MS + 150)
    check("codex-submit: one Enter follows a beat later",
          writes == [AUTO_CONTINUE_TEXT, "\r"], writes)
    check("codex-submit: ...and nothing is left in flight",
          not a.submit_in_flight())

    a, writes = agent()
    a.nudge("line one\n" + "more\n" * 400)
    pump(floor)
    a._on_pty_output("", "\x1b[63;3H[Pasted Content 2008 chars]")
    pump(ta.CODEX_ECHO_BEAT_MS + 150)
    check("codex-submit: Codex's collapsed-paste placeholder counts as the "
          "echo", writes[-1:] == ["\r"], writes[1:])

    a, writes = agent()
    a.nudge(AUTO_CONTINUE_TEXT)
    a._on_pty_output("", drawn)
    a.restart()
    pump(floor + ta.CODEX_ECHO_BEAT_MS)
    check("codex-submit: a restart inside the beat drops the Enter",
          "\r" not in writes, writes)

    import time as _time
    a, writes = agent()
    check("codex-submit: nothing is typed when its Enter might miss the "
          "deadline", not a.nudge("late", deadline=_time.time() + 3)
          and not writes, writes)

    saved = ta.TASK_ECHO_TIMEOUT_MS
    ta.TASK_ECHO_TIMEOUT_MS = 600
    try:
        a, writes = agent()
        a.nudge(AUTO_CONTINUE_TEXT)
        pump(600 + ta.CODEX_ECHO_BEAT_MS + 200)
        check("codex-submit: with no echo at all the Enter still goes",
              writes.count("\r") == 1, writes)
    finally:
        ta.TASK_ECHO_TIMEOUT_MS = saved


def test_task_submit_waits_for_echo():
    """A task delivered at launch in a fresh git folder was typed but never
    submitted (agent lanes, Phase 2 finding). Claude stalled ~570 ms after its
    first frame, so the text and the Enter sent 350 ms later reached it as one
    chunk, and a CR inside a chunk is part of a paste. The Enter now waits
    until Claude has drawn the text, never sooner than TASK_SUBMIT_MS, with
    TASK_ECHO_TIMEOUT_MS as the fallback. Reproduced live 6/6 before the fix,
    0/6 after."""
    from PySide6.QtWidgets import QApplication
    from app import terminal_agent as ta
    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import TerminalAgent

    QApplication.instance() or QApplication([])

    def agent(kind=AgentKind.CLAUDE):
        writes = []
        a = TerminalAgent(build_spec(kind, "Echo", cwd=SCRATCH_CWD, pty=True))
        a.worker = type("W", (), {
            "write": lambda s, d: (writes.append(d), True)[1],
            "is_running": lambda s: True, "start": lambda s: None,
            "restart": lambda s: None, "dispose": lambda s: None,
            "send_line": lambda s, t: True})()
        a._prompt_ready = True
        return a, writes

    task = "Use the Write tool to create a file named out.txt"
    # what the classic renderer actually sent in the live run: cursor moves
    # stand in for the spaces, so only a despaced match finds it
    drawn = ("\x1b[?25l\x1b[2D\x1b[3B\r\x1b[2C\x1b[3AUse the Write tool to "
             "create\x1b[32Ga\x1b[34Gfile\x1b[39Gnamed\x1b[45Gout.txt")

    floor = ta.TASK_SUBMIT_MS + 150   # past the floor, well short of the fallback

    a, writes = agent()
    a.nudge(task)
    check("submit-echo: the text is typed at once", writes == [task], writes)
    pump(floor)
    check("submit-echo: no Enter while Claude has not drawn the text (the "
          "stalled-event-loop case)", "\r" not in writes, writes)
    a._on_pty_output("", drawn)
    check("submit-echo: the Enter follows the echo at once past the floor",
          writes[-1:] == ["\r"], writes)
    check("submit-echo: ...and opens a turn like any submit", a._turn_open)
    pump(ta.TASK_SUBMIT_MS)
    check("submit-echo: exactly one Enter", writes.count("\r") == 1, writes)

    a, writes = agent()
    a.nudge(task)
    a._on_pty_output("", drawn)
    pump(100)
    check("submit-echo: an early echo still waits for the floor",
          "\r" not in writes, writes)
    pump(floor)
    check("submit-echo: ...then the Enter goes", writes.count("\r") == 1,
          writes)

    a, writes = agent()
    a._on_pty_output("", "Use the Write tool to create a file named out.txt")
    a.nudge(task)
    pump(floor)
    check("submit-echo: the same words on screen BEFORE the typing don't "
          "count", "\r" not in writes, writes)
    a._on_pty_output("", "\x1b[2K")
    check("submit-echo: ...nor does unrelated output after it",
          "\r" not in writes, writes)

    a, writes = agent()
    a.nudge("line one of a plan\nline two\nline three")
    check("submit-echo: a multi-line task is one bracketed paste",
          writes and writes[0].startswith(ta.PASTE_ON), writes)
    pump(floor)
    a._on_pty_output("", "\x1b[3A\x1b[2C[Pasted\x1b[11Gtext\x1b[16G#1 +2 lines]")
    check("submit-echo: Claude's collapsed-paste placeholder counts as the "
          "echo", writes[-1:] == ["\r"], writes)

    saved = ta.TASK_ECHO_TIMEOUT_MS
    ta.TASK_ECHO_TIMEOUT_MS = 600
    try:
        a, writes = agent()
        a.nudge(task)
        pump(800)
        check("submit-echo: with no echo at all the Enter still goes after "
              "the fallback (the old behavior, never worse)",
              writes.count("\r") == 1, writes)
        a._on_pty_output("", drawn)
        pump(floor)
        check("submit-echo: ...and a late echo adds no second Enter",
              writes.count("\r") == 1, writes)

        a, writes = agent()
        a.nudge(task)
        a.restart()
        a._on_pty_output("", drawn)
        pump(800)
        check("submit-echo: a restart drops the pending Enter, echo or "
              "fallback", "\r" not in writes, writes)
    finally:
        ta.TASK_ECHO_TIMEOUT_MS = saved

    # the echo came, the Enter waits out the floor, and a restart lands in
    # between: the CR must not reach the fresh TUI
    a, writes = agent()
    a.nudge(task)
    a._on_pty_output("", drawn)
    a.restart()
    pump(floor)
    check("submit-echo: a restart after the echo, inside the floor, drops "
          "the Enter", "\r" not in writes, writes)

    # two bodies typed before either Enter reach Claude as ONE prompt, so a
    # second nudge waits until the first one's Enter is written
    a, writes = agent()
    outcomes = []
    check("submit-echo: a second nudge while one is in flight is refused",
          a.nudge("Continue", outcomes.append) is True
          and a.submit_in_flight() and a.nudge("Continue") is False
          and writes == ["Continue"], writes)
    a._on_pty_output("", "\x1b[3A\x1b[2CContinue")
    pump(floor)
    check("submit-echo: ...the first gets its one Enter and reports it",
          writes == ["Continue", "\r"] and outcomes == [True]
          and not a.submit_in_flight(), (writes, outcomes))
    check("submit-echo: ...then the next nudge goes as its own submit",
          a.nudge("Continue") is True and writes[-1] == "Continue", writes)

    a, writes = agent(AgentKind.POWERSHELL)
    a.nudge("Get-ChildItem")
    pump(floor)
    check("submit-echo: other TUIs keep the plain fixed beat",
          writes[-1:] == ["\r"], writes)


def _sched_agent(name, writes, pty=True):
    """A Claude agent with a stub worker that is 'running' and appends each
    write to writes[id(worker)]."""
    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import TerminalAgent

    a = TerminalAgent(build_spec(AgentKind.CLAUDE, name, cwd=SCRATCH_CWD,
                                 pty=pty))
    a.worker = type("W", (), {
        "is_running": lambda s: True,
        "write": lambda s, d: (writes.setdefault(id(s), []).append(d),
                               True)[1],
        "start": lambda s: None, "dispose": lambda s: None})()
    a._prompt_ready = True
    return a


def _sched_sent(agent, writes):
    return "".join(writes.get(id(agent.worker), []))


def _sched_window(prefix):
    """(tmp, win, mgr, ws) for a shown window on a temp session."""
    from PySide6.QtWidgets import QApplication
    from app.session_store import SessionStore
    from main import create_main_window

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix=prefix))
    win = create_main_window(SessionStore(path=tmp / "s.json"))
    win.show()
    return tmp, win, win.manager, win.manager.workspaces[0]


def test_schedule_parsing():
    """What a person types into a "send in" or "at" box parses: a bare
    number is minutes, 1h30, 90s, 2:15, and a clock already past today is
    tomorrow. The confirmation names today and tomorrow by calendar date,
    also across a DST night, and a malformed persisted row decodes to None
    instead of costing the agent its other messages."""
    import time as _time
    from app import scheduled_send as ss

    delays = {"45": 2700, "45m": 2700, "30 min": 1800, "1h": 3600,
              "1h30": 5400, "1h30m": 5400, "1.5h": 5400, "90s": 90,
              "2:15": 8100, "1h 30m 10s": 5410}
    bad = ["", "   ", "abc", "0", "45x", "-5", "200h"]  # 200h > the week cap
    check("schedule: delays parse (bare number = minutes, 1h30, 90s, 2:15)",
          all(ss.parse_delay(k) == v for k, v in delays.items()),
          {k: ss.parse_delay(k) for k, v in delays.items()
           if ss.parse_delay(k) != v})
    check("schedule: junk and non-positive delays are rejected",
          all(ss.parse_delay(b) is None for b in bad),
          [b for b in bad if ss.parse_delay(b) is not None])
    # a bare clock has no date, so a time already past today means tomorrow --
    # the rollover that matters when scheduling late at night for the morning
    anchor = _time.mktime((2026, 8, 7, 14, 0, 0, 0, 0, -1))
    later = ss.parse_clock("15:30", anchor)
    tomorrow = ss.parse_clock("03:30", anchor)
    check("schedule: a clock still ahead today resolves to today",
          later is not None and 0 < later - anchor < 86400
          and _time.localtime(later).tm_mday == 7)
    check("schedule: a clock already past resolves to TOMORROW",
          tomorrow is not None and _time.localtime(tomorrow).tm_mday == 8)
    check("schedule: pm/am clocks parse",
          ss.parse_clock("3pm", anchor) == ss.parse_clock("15:00", anchor))
    check("schedule: an impossible clock is rejected",
          ss.parse_clock("25:00", anchor) is None)
    # "tomorrow" means the next calendar date, never "under 36 hours": at
    # Sunday 23:00 a send for Tuesday 01:00 is 26 hours off. The DST nights
    # (EU and US, 2026) must count by date too.
    def at(*ymdhm):
        return _time.mktime(ymdhm + (0, 0, 0, -1))

    def dated(ts):
        return _time.strftime("%d %b at %H:%M", _time.localtime(ts))

    sunday = at(2026, 8, 9, 23, 0)
    check("schedule: the confirmation names today and tomorrow by date",
          (ss.format_clock(at(2026, 8, 9, 23, 30), sunday),
           ss.format_clock(at(2026, 8, 10, 1, 0), sunday))
          == ("today at 23:30", "tomorrow at 01:00"))
    check("schedule: the second midnight within 36 hours is not tomorrow",
          ss.format_clock(at(2026, 8, 11, 1, 0), sunday)
          == dated(at(2026, 8, 11, 1, 0)))
    bad_dst = []
    for y, mo, d in ((2026, 3, 28), (2026, 10, 24), (2026, 3, 7),
                     (2026, 10, 31)):
        eve = at(y, mo, d, 23, 0)
        nxt = _time.localtime(eve + 7200)   # the next date, any DST
        tomorrow_ts = at(nxt.tm_year, nxt.tm_mon, nxt.tm_mday, 23, 30)
        after = at(nxt.tm_year, nxt.tm_mon, nxt.tm_mday + 1, 0, 30)
        got = (ss.format_clock(tomorrow_ts, eve), ss.format_clock(after, eve))
        if got != ("tomorrow at 23:30", dated(after)):
            bad_dst.append((y, mo, d, got))
    check("schedule: tomorrow stays right across a DST change", not bad_dst,
          bad_dst)
    check("schedule: countdowns format h:mm:ss / m:ss and clamp at zero",
          (ss.format_countdown(3862), ss.format_countdown(724),
           ss.format_countdown(9), ss.format_countdown(-5))
          == ("1:04:22", "12:04", "0:09", "0:00"))
    check("schedule: an unusable persisted row decodes to None, not a crash",
          ss.ScheduledMessage.from_dict({"text": "", "due_ts": 1}) is None
          and ss.ScheduledMessage.from_dict({"text": "x"}) is None
          and ss.ScheduledMessage.from_dict({"text": "x", "due_ts": "no"})
          is None)


def test_schedule_queue_on_agent():
    """An agent holds its scheduled messages, shows the soonest, refuses an
    empty one, caps how many it holds, and edits one in place (same id, so
    it keeps its spot); a missed message given a future time is pending
    again."""
    import time as _time
    from PySide6.QtWidgets import QApplication
    from app import scheduled_send as ss

    QApplication.instance() or QApplication([])
    now = _time.time()
    a = _sched_agent("Coder", {})
    edges = []
    a.scheduled_changed.connect(lambda: edges.append(1))
    msg = a.schedule_message("run the smoke suite", now + 600)
    check("schedule: a queued message is held and announced once",
          msg is not None and len(a.pending_scheduled()) == 1 and edges == [1])
    check("schedule: an empty message is refused",
          a.schedule_message("   ", now + 60) is None)
    check("schedule: the soonest message is the one shown",
          a.schedule_message("later", now + 9000) is not None
          and a.next_scheduled().text == "run the smoke suite")
    check("schedule: nothing is due before its time", a.due_scheduled(now) == [])
    check("schedule: it is due at its time",
          [m.text for m in a.due_scheduled(now + 601)]
          == ["run the smoke suite"])
    for i in range(ss.MAX_PER_AGENT):
        a.schedule_message(f"filler {i}", now + 4000 + i)
    check("schedule: an agent caps how many it will hold",
          len(a.pending_scheduled()) == ss.MAX_PER_AGENT)
    a._scheduled = [m for m in a._scheduled if not m.text.startswith("filler")]

    # editing in place, instead of cancel + recreate (which would silently
    # lose its spot in the queue)
    edges.clear()
    ok = a.reschedule(msg.id, "run the smoke suite twice", now + 1200)
    check("schedule: reschedule edits text and due_ts in place, same id",
          ok and msg.text == "run the smoke suite twice"
          and msg.due_ts == now + 1200 and edges == [1])
    check("schedule: an unknown id is refused",
          not a.reschedule("no-such-id", "x", now + 60))
    check("schedule: empty text is refused, existing message unchanged",
          not a.reschedule(msg.id, "   ", now + 1)
          and msg.text == "run the smoke suite twice")
    stale = a.schedule_message("stale", now - 10)
    a.mark_scheduled_missed(stale.id)
    check("schedule: a missed message given a future time revives to PENDING",
          a.reschedule(stale.id, "stale", now + 300)
          and stale.state == ss.PENDING)
    a.deleteLater()


def test_schedule_delivery_is_a_nudge():
    """A due message is typed into its agent and counts as sent once its
    Enter went in. It is a nudge, never an assignment: task, assignment and
    role stay. An agent that is not ready is retried until the give-up
    window, then the message is kept as MISSED; an agent parked on the plan
    limit is never typed into. The countdown never touches the session
    file, runs only while something is queued, and delivers on its own
    timer."""
    import time as _time
    from PySide6.QtCore import QEventLoop, QTimer
    from app import scheduled_send as ss
    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import AssignmentState
    from app.widgets.main_window import SCHEDULE_GIVE_UP_S

    tmp, win, mgr, ws = _sched_window("ai-hive-sched-")
    now = _time.time()
    writes: dict = {}

    def mk(name):
        return _sched_agent(name, writes)

    def sent(agent):
        return _sched_sent(agent, writes)

    def seated(name):
        """A Claude agent with a card showing its empty input box, as a
        Claude message waits for one (MainWindow._schedule_hold). The
        worker is the real one with its I/O stubbed: the card needs it."""
        agent = mgr.add_terminal(ws.id, build_spec(
            AgentKind.CLAUDE, name, cwd=SCRATCH_CWD, pty=True),
            autostart=False)
        w = agent.worker
        w.is_running = lambda: True
        w.write = lambda data: (writes.setdefault(id(w), []).append(data),
                                True)[1]
        w.start = lambda: None
        agent._prompt_ready = True
        win._card_for_agent(agent.id).terminal.feed(
            "\x1b[2J\x1b[H❯\xa0")
        return agent

    def drawn(agent, text):
        """Claude draws the typed text, and the Enter follows past the floor."""
        agent._on_pty_output("", text)
        loop = QEventLoop(); QTimer.singleShot(450, loop.quit); loop.exec()

    d = seated("Deliver")
    d.set_task("the original task")
    d.set_assignment(AssignmentState.COMPLETED)
    d.spec.role = "Reviewer"
    before = (d.current_task, d.assignment, d.spec.role)
    due = d.schedule_message("please continue", now - 1)
    win._tick_schedules()
    check("schedule: a due message is typed into the agent",
          "please continue" in sent(d))
    check("schedule: ...but is not sent until its Enter goes in",
          d.scheduled_messages() == [due] and due.in_flight
          and "\r" not in sent(d))
    drawn(d, "please continue")
    check("schedule: delivery leaves task/assignment/role untouched "
          "(it is a nudge)",
          (d.current_task, d.assignment, d.spec.role) == before,
          (d.current_task, d.assignment, d.spec.role))
    check("schedule: a sent message is dropped from the queue",
          d.scheduled_messages() == [] and sent(d).endswith("\r"))
    check("schedule: delivery does not stamp the user-input clock "
          "(the work it starts still pulses the sidebar)",
          d._last_input_ts == 0.0)

    # --- a refusal is retried, then given up on as MISSED -------------------
    r = mk("NotReady")
    r._prompt_ready = False
    late = r.schedule_message("go", now - 5)
    ws.agents.append(r)
    win._tick_schedules()
    check("schedule: an agent whose prompt is not ready is not typed into",
          sent(r) == "")
    check("schedule: ...and the message stays queued for the next tick",
          late.is_pending() and late.attempts == 1)
    late.due_ts = now - SCHEDULE_GIVE_UP_S - 1
    win._tick_schedules()
    check("schedule: past the give-up window it becomes MISSED, not sent",
          late.state == ss.MISSED and sent(r) == "")
    check("schedule: a missed message is KEPT so the user can see it",
          [m.state for m in r.scheduled_messages()] == [ss.MISSED])

    # an agent parked on the plan limit must not be typed into: the text would
    # land in the limit's options menu, not the prompt underneath it
    b = mk("Blocked")
    b.mark_limit_blocked(now + 3600)
    b.schedule_message("go", now - 1)
    ws.agents.append(b)
    win._tick_schedules()
    check("schedule: an agent parked on the plan limit is not typed into",
          sent(b) == "" and b.pending_scheduled())

    # --- the countdown tick must never touch the session file ---------------
    saves = []
    mgr.dirty.connect(lambda: saves.append(1))
    t = mk("Ticker")
    ws.agents.append(t)
    mgr._wire_agent(ws, t)
    t.schedule_message("soon", now + 3600)
    queued_saves = len(saves)
    check("schedule: queueing a message DOES mark the session dirty "
          "(the queue is persisted)", queued_saves >= 1)
    for _ in range(5):
        win._tick_schedules()
    check("schedule: the per-second tick marks the session dirty ZERO times",
          len(saves) == queued_saves, len(saves) - queued_saves)
    t.cancel_scheduled(t.next_scheduled().id)
    check("schedule: cancelling drops it and marks dirty",
          not t.scheduled_messages() and len(saves) > queued_saves)

    # the tick only RUNS while something is queued, so a hive with nothing
    # scheduled pays nothing for the feature
    for agent in (d, r, b, t):
        agent._scheduled.clear()
    win._sync_schedule_timer()
    check("schedule: the tick timer stops when nothing is queued",
          not win._schedule_timer.isActive())
    t.schedule_message("wake up", now + 60)
    win._sync_schedule_timer()
    check("schedule: the tick timer runs while something is queued",
          win._schedule_timer.isActive())
    # QTimer.start() RESTARTS a running timer, and this is called from
    # workspaceStatsChanged (every couple of seconds per busy agent): an
    # unconditional start would reset the countdown forever. Let it run down
    # a little first: a restart puts it back at the full 50 s.
    win._schedule_timer.setInterval(50000)
    win._schedule_timer.start()
    loop = QEventLoop(); QTimer.singleShot(300, loop.quit); loop.exec()
    win._sync_schedule_timer()
    left = win._schedule_timer.remainingTime()
    check("schedule: re-syncing an already-running tick does not restart it",
          0 <= left <= 49800, left)
    win._schedule_timer.setInterval(1000)

    check("schedule: workspace stats count agents holding a message",
          mgr.workspace_stats(ws.id)["scheduled"] == 1)

    # every check above drives _tick_schedules by hand; this one queues a
    # message, touches nothing, and waits for it to arrive
    live = seated("Live")
    live.schedule_message("wake up and work", _time.time() + 0.2)
    win._sync_schedule_timer()
    pump(1600)
    drawn(live, "wake up and work")
    check("schedule: the countdown fires on its own timer and delivers",
          "wake up and work" in sent(live) and not live.scheduled_messages(),
          sent(live))
    win.close()
    shutil.rmtree(tmp, ignore_errors=True)


def test_schedule_persistence():
    """Pending messages are saved with their agent, the degraded save
    included (a dropped hand-off is a real loss). On load a message still
    ahead comes back pending, and one that came due while the app was
    closed comes back MISSED, never sent: a 3am message must not fire at
    10am into a conversation that has moved on."""
    import time as _time
    from PySide6.QtWidgets import QApplication
    from app import scheduled_send as ss
    from app.workspace_manager import WorkspaceManager

    QApplication.instance() or QApplication([])
    now = _time.time()
    mgr = WorkspaceManager()
    ws = mgr.create_workspace("Sched", project_path=SCRATCH_CWD)
    ahead, behind = now + 7200, now - 7200
    keeper = _sched_agent("Keeper", {})
    keeper.schedule_message("still ahead", ahead)
    keeper.schedule_message("long overdue", behind)
    ws.agents.append(keeper)
    data = mgr.to_session_dict()
    rows = [t_ for w in data["workspaces"] for t_ in w["terminals"]
            if t_.get("name") == "Keeper"]
    check("schedule: pending messages are persisted with the agent",
          len(rows) == 1 and len(rows[0].get("scheduled", [])) == 2,
          rows)
    m2 = WorkspaceManager()
    m2.load_session_dict(data)
    back = next((x for x in m2.all_agents() if x.spec.name == "Keeper"), None)
    states = {m.text: m.state for m in (back.scheduled_messages() if back else [])}
    check("schedule: a message still ahead comes back PENDING",
          states.get("still ahead") == ss.PENDING, states)
    check("schedule: a message that came due while the app was closed comes "
          "back MISSED, never sent", states.get("long overdue") == ss.MISSED,
          states)
    check("schedule: a session with no queue restores cleanly",
          m2.load_session_dict({"workspaces": [{"id": "w", "name": "W",
                                                "project_path": SCRATCH_CWD,
                                                "terminals": []}]}) is None)
    broken = _sched_agent("Broken", {})
    broken.schedule_message("survive the degrade", ahead)
    broken.spec.kind = "not-an-enum"       # AgentSpec.to_dict raises on .value
    degraded = mgr._agent_dict_safe(broken)
    check("schedule: the degraded save record still carries the queue",
          len(degraded.get("scheduled", [])) == 1, degraded)
    for agent in (keeper, broken, *m2.all_agents()):
        agent.deleteLater()


def test_schedule_gesture():
    """Ctrl+Shift+Enter in a terminal asks for a countdown with what is
    typed in the box, sends nothing to the child, and captures a wrapped
    message in full but never Claude's footer hint or divider under the box
    (a line of dashes once showed up in a scheduled message). Plain
    Ctrl+Enter still inserts a newline, which is how multi-line input works
    in Claude Code."""
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QKeyEvent
    from PySide6.QtWidgets import QApplication
    from app.widgets.terminal_view import TerminalView

    QApplication.instance() or QApplication([])
    ctrl_shift = (Qt.KeyboardModifier.ControlModifier
                  | Qt.KeyboardModifier.ShiftModifier)

    def captured(screen):
        view = TerminalView(rows=24, cols=80)
        seen = []
        view.scheduleRequested.connect(seen.append)
        view.feed(screen)
        view.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return,
                                     ctrl_shift, "\r"))
        view.deleteLater()
        return seen

    view = TerminalView(rows=24, cols=80)
    seen, keys = [], []
    view.scheduleRequested.connect(seen.append)
    view.keyInput.connect(keys.append)

    def press(key, mods):
        view.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, key, mods, "\r"))

    view.feed("> run the tests")
    press(Qt.Key.Key_Return, ctrl_shift)
    check("schedule: Ctrl+Shift+Enter asks for a countdown, carrying what is "
          "typed", seen == ["run the tests"], seen)
    check("schedule: ...and sends NOTHING to the child (no submit, no clear)",
          keys == [], keys)
    press(Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
    check("schedule: plain Ctrl+Enter still inserts a newline",
          keys == ["\n"] and len(seen) == 1, (keys, seen))
    view.deleteLater()

    got = captured("> line one\r\nline two")
    check("schedule: a real wrapped continuation line is captured in full",
          got == ["line one\nline two"], got)
    # Claude paints its footer hint right under the box, no blank line, then
    # puts the caret back on the input row
    got = captured("> send this only" "\x1b[2;1H? for shortcuts" "\x1b[1;17H")
    check("schedule: the footer hint under the box is not swept into the "
          "captured message", got == ["send this only"], got)
    got = captured("> send this only" + "\x1b[2;1H" + ("─" * 40)
                   + "\x1b[3;1H? for shortcuts" + "\x1b[1;17H")
    check("schedule: a divider row under the box is not swept into the "
          "captured message", got == ["send this only"], got)


def test_schedule_composer():
    """The composer opens prefilled with what was typed, on a usable
    default delay; each preset means what its label says ("5:00" once read
    back as five hours); the caption names the fire time and how far off it
    is; a clock and a delay are never both in force; an empty message or an
    unparseable time cannot be scheduled. Editing a queued entry rewrites
    it in place, and confirming from the terminal gesture clears the
    child's input box so the text is never submitted twice."""
    import re as _re
    import time as _time
    from PySide6.QtWidgets import QDialog, QDialogButtonBox
    from app import scheduled_send as ss
    from app.widgets.main_window import ScheduleMessageDialog

    tmp, win, mgr, ws = _sched_window("ai-hive-sched-composer-")
    now = _time.time()
    writes: dict = {}
    comp = _sched_agent("Composer", writes)
    dlg = ScheduleMessageDialog(comp, parent=win, prefill="deploy the thing")
    ok_btn = dlg.buttons.button(QDialogButtonBox.StandardButton.Ok)
    check("schedule: the composer opens prefilled with what was typed",
          dlg.text_edit.toPlainText() == "deploy the thing")
    check("schedule: it opens on a usable default delay",
          ok_btn.isEnabled() and dlg.result_message() is not None)
    preset_bad = []
    for label, seconds in ScheduleMessageDialog.PRESETS:
        dlg._set_preset(seconds)
        got = ss.parse_delay(dlg.delay_edit.text())
        if got != seconds:
            preset_bad.append(f"{label}: {dlg.delay_edit.text()!r}={got}")
    check("schedule: every preset button means what its label says",
          not preset_bad, preset_bad)
    dlg.delay_edit.setText("90m")
    dlg._revalidate()
    text, when = dlg.result_message()
    check("schedule: a custom delay resolves to a fire time",
          text == "deploy the thing" and 5300 < when - _time.time() < 5500)
    # the caption names the wall clock and how long that is from now. The
    # countdown is read as a value: _revalidate reads the clock twice, so
    # "1:30:00" and "1:29:59" are both right
    when_text = dlg.when_label.text()
    left = _re.search(r", in (\d+):(\d{2}):(\d{2})\.", when_text)
    left_s = (int(left[1]) * 3600 + int(left[2]) * 60 + int(left[3])
              if left else -1)
    check("schedule: the composer says exactly when it will fire",
          ss.format_clock(when) in when_text and 5390 < left_s <= 5400,
          when_text)
    dlg.clock_edit.setText("03:30")
    dlg._on_time_edited(False)
    check("schedule: typing a clock clears the delay field (one answer only)",
          dlg.delay_edit.text() == ""
          and dlg.result_message()[1] == ss.parse_clock("03:30"))
    dlg.text_edit.setPlainText("   ")
    check("schedule: an empty message cannot be scheduled",
          not ok_btn.isEnabled() and dlg.result_message() is None)
    dlg.text_edit.setPlainText("ok")
    dlg.clock_edit.setText("nonsense")
    dlg._on_time_edited(False)
    check("schedule: an unparseable time cannot be scheduled",
          not ok_btn.isEnabled() and dlg.result_message() is None)
    comp.schedule_message("already queued", now + 60)
    dlg.refresh_pending()
    check("schedule: the composer lists what is already queued",
          dlg.pending_box.count() > 0)

    # editing an existing entry in place, via its row's edit button
    target = comp.next_scheduled()
    dlg._start_edit(target)
    check("schedule: edit loads the message's text into the form",
          dlg.text_edit.toPlainText() == "already queued"
          and dlg.editing_id == target.id)
    check("schedule: the OK button reads Save while editing",
          ok_btn.text() == "Save")
    dlg._cancel(target)
    check("schedule: cancelling the row you're editing exits edit mode",
          dlg.editing_id is None and ok_btn.text() == "Schedule")
    dlg.deleteLater()

    editable = _sched_agent("Editable", writes)
    ws.agents.append(editable)
    original = editable.schedule_message("first draft", now + 500)
    real_exec = ScheduleMessageDialog.exec
    try:
        def fake_edit_exec(self):
            self._start_edit(self.agent.next_scheduled())
            self.text_edit.setPlainText("revised draft")
            self.delay_edit.setText("15m")
            self._revalidate()
            return QDialog.DialogCode.Accepted
        ScheduleMessageDialog.exec = fake_edit_exec
        win._on_schedule_message(editable.id)
    finally:
        ScheduleMessageDialog.exec = real_exec
    check("schedule: editing through the popup rewrites the entry in place",
          [m.text for m in editable.scheduled_messages()] == ["revised draft"]
          and editable.next_scheduled().id == original.id,
          [m.text for m in editable.scheduled_messages()])

    gest = _sched_agent("Gesture", writes)
    ws.agents.append(gest)
    try:
        ScheduleMessageDialog.exec = lambda self: (
            self.text_edit.setPlainText("scheduled from the terminal"),
            self.delay_edit.setText("10m"), self._revalidate(),
            QDialog.DialogCode.Accepted)[-1]
        win._on_schedule_message(gest.id, "scheduled from the terminal")
    finally:
        ScheduleMessageDialog.exec = real_exec
    check("schedule: confirming queues the message",
          [m.text for m in gest.pending_scheduled()]
          == ["scheduled from the terminal"])
    check("schedule: ...and clears the child's input box (double-Escape), so "
          "the text is never submitted twice",
          _sched_sent(gest, writes) == "\x1b\x1b")
    win.close()
    shutil.rmtree(tmp, ignore_errors=True)


def test_schedule_chips():
    """A card shows a countdown chip to its soonest message only while it
    holds one, flips it to a warning when a message is missed, and the
    sidebar row's clock does the same; a click on that clock opens the
    schedule and is not also a row-wide 'reveal the card' click."""
    import time as _time
    from app.process_worker import AgentKind, build_spec
    from app.widgets.sidebar import AgentRow

    tmp, win, mgr, ws = _sched_window("ai-hive-sched-chips-")
    page = win._pages[ws.id]
    chip_agent = mgr.add_terminal(
        ws.id, build_spec(AgentKind.CLAUDE, "Chip", cwd=SCRATCH_CWD),
        autostart=False)
    card = page.card_for(chip_agent.id)
    check("schedule: a card with nothing queued shows no countdown chip",
          card is not None and not card.sched_mark.isVisible())
    chip_agent.schedule_message("later", _time.time() + 724)
    check("schedule: the chip appears with the countdown to the soonest one",
          card.sched_mark.isVisible() and "12:0" in card.sched_mark.text(),
          card.sched_mark.text())
    chip_agent.mark_scheduled_missed(chip_agent.next_scheduled().id)
    check("schedule: a missed message flips the chip to its warning state",
          card.sched_mark.property("missed") is True
          and "missed" in card.sched_mark.text())
    chip_agent.cancel_scheduled(chip_agent.scheduled_messages()[0].id)
    check("schedule: cancelling the last message hides the chip again",
          not card.sched_mark.isVisible())

    sb_agent = mgr.add_terminal(
        ws.id, build_spec(AgentKind.CLAUDE, "SidebarSched", cwd=SCRATCH_CWD),
        autostart=False)
    row = AgentRow(ws.id, sb_agent)
    check("schedule: the sidebar row's clock is hidden with nothing queued",
          row.sched_mark.isHidden())
    sb_agent.schedule_message("ping later", _time.time() + 300)
    row.refresh(sb_agent)
    check("schedule: it shows once something is queued",
          not row.sched_mark.isHidden())
    sched_hits, act_hits = [], []
    row.schedRequested.connect(lambda w, a: sched_hits.append((w, a)))
    row.activated.connect(lambda w, a: act_hits.append((w, a)))
    row.sched_mark.click()
    check("schedule: clicking it emits schedRequested(ws_id, agent_id)",
          sched_hits == [(ws.id, sb_agent.id)], sched_hits)
    check("schedule: ...and the click is CONSUMED, not also a row-wide "
          "'reveal the card' activation", act_hits == [], act_hits)
    row.deleteLater()
    win.close()
    shutil.rmtree(tmp, ignore_errors=True)


def _sched_rules_window(prefix):
    """A shown window whose schedule tick is driven by hand (the window's
    own 1 s tick would retry between the checks), with a second workspace
    kept off screen. `seated(name, ...)` adds an agent whose worker writes
    into `worker.writes` and succeeds while `worker.ok`, whose notices land
    in `agent.notes`, and whose card shows `screen` (an empty Claude input
    box by default)."""
    from types import SimpleNamespace
    from PySide6.QtWidgets import QApplication
    from app import terminal_agent as ta
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from main import create_main_window

    QApplication.instance() or QApplication([])
    box = "\x1b[2J\x1b[H❯\xa0"
    tmp = Path(tempfile.mkdtemp(prefix=prefix))
    win = create_main_window(SessionStore(path=tmp / "s.json"))
    win.show()
    mgr = win.manager
    ws = mgr.workspaces[0]
    audits = []
    win._schedule_audit = audits.append
    win._sync_schedule_timer = lambda: None
    win._schedule_timer.stop()
    other = mgr.create_workspace("Hidden one", SCRATCH_CWD)
    win.stack.setCurrentWidget(win._pages[ws.id])

    def seated(name, kind=AgentKind.CLAUDE, workspace=None, screen=box):
        agent = mgr.add_terminal((workspace or ws).id, build_spec(
            kind, name, cwd=SCRATCH_CWD, pty=True), autostart=False)
        w = agent.worker
        w.writes, w.ok = [], True
        w.is_running = lambda: True
        w.write = lambda data: (w.writes.append(data), w.ok)[1]
        w.start = lambda: None
        w.restart = lambda: None
        agent._prompt_ready = True
        agent.notes = []
        agent.notice = agent.notes.append
        if screen is not None:
            win._card_for_agent(agent.id).terminal.feed(screen)
        return agent

    def close():
        win.close()
        shutil.rmtree(tmp, ignore_errors=True)

    return SimpleNamespace(win=win, mgr=mgr, ws=ws, other=other, box=box,
                           audits=audits, seated=seated, close=close,
                           floor=ta.TASK_SUBMIT_MS + 100)


def _ship_reason(win, ws, agent):
    """What Ship finished lanes says about typing into `agent`."""
    real_finished = win._finished_lanes
    win._finished_lanes = lambda _ws, a: [(a, None)]
    try:
        return win._ship_state(ws, agent)[1]
    finally:
        win._finished_lanes = real_finished


def test_sched_rules_expiry():
    """Expiry comes first: a message past SCHEDULE_GIVE_UP_S goes MISSED
    even into a ready agent (the PC slept through it) and wakes nothing. A
    message whose Enter could not go in before the give-up, the Claude echo
    wait included, is never typed. The missed notice names no cause it did
    not see."""
    import time as _time
    from app import scheduled_send as ss
    from app import terminal_agent as ta
    from app.widgets.main_window import SCHEDULE_GIVE_UP_S

    f = _sched_rules_window("ai-hive-sched-expiry-")
    win, seated, other = f.win, f.seated, f.other
    try:
        woke = []
        real_wake = win._wake_agent
        win._wake_agent = lambda agent: (woke.append(agent.spec.name), True)[1]
        now = _time.time()
        exp = seated("Expired")
        old = exp.schedule_message("from before the sleep", now - 20 * 60)
        win._tick_schedules()
        check("sched rules: a message 20 minutes past due goes MISSED, not sent",
              old.state == ss.MISSED and exp.worker.writes == [],
              (old.state, exp.worker.writes))
        check("sched rules: ...says it expired while asleep or busy",
              any("came due 20 minutes ago" in n for n in exp.notes), exp.notes)
        sleepy = seated("Expired asleep")
        sleepy.worker.is_running = lambda: False
        sleepy.spec.session_id = "11111111-2222-3333-4444-555555555555"
        sleepy.mark_asleep()
        so = sleepy.schedule_message("also old", now - 20 * 60)
        check("sched rules: (the expiry fixture really is asleep)",
              sleepy.is_asleep())
        win._tick_schedules()
        check("sched rules: ...and wakes nothing", woke == []
              and so.state == ss.MISSED and sleepy.is_asleep(), (woke, so.state))
        win._wake_agent = real_wake

        tc = seated("Too close", workspace=other)
        mt = tc.schedule_message("no time left",
                                 _time.time() - SCHEDULE_GIVE_UP_S + 0.15)
        win._tick_schedules()
        pump(300)
        win._tick_schedules()
        check("sched rules: a message its Enter can't reach in time is never "
              "typed, and goes MISSED", tc.worker.writes == []
              and mt.state == ss.MISSED and not tc.typed_text_left(),
              (tc.worker.writes, mt.state))
        # a Claude Enter waits for the echo, up to TASK_ECHO_TIMEOUT_MS: a
        # message with less than that left is never typed either, or its Enter
        # could be dropped with the text left in the box
        te = seated("Echo too close", workspace=other)
        me = te.schedule_message("echo would come late",
                                 _time.time() - SCHEDULE_GIVE_UP_S
                                 + ta.TASK_ECHO_TIMEOUT_MS / 1000 / 2)
        win._tick_schedules()
        check("sched rules: a Claude message with less time left than its "
              "echo wait is never typed", te.worker.writes == []
              and not me.in_flight and not te.typed_text_left(),
              (te.worker.writes, me.state))
        te.cancel_scheduled(me.id)

        gv = seated("Gave up", workspace=other)
        mg = gv.schedule_message("held once", now - SCHEDULE_GIVE_UP_S - 5)
        mg.attempts = 1                 # a draft held it once, then went away
        win._tick_schedules()
        check("sched rules: a window that passed with nothing blocking says so",
              mg.state == ss.MISSED and any("within 15 minutes" in n
                                            for n in gv.notes), gv.notes)
    finally:
        f.close()


def test_sched_rules_one_submit_in_flight():
    """One typed submit is in flight per agent, for every provider, so two
    messages due together never share a prompt. A message is sent only once
    its Enter is written: a failed body write, a restart or an exited child
    before the Enter keeps it pending (MISSED as interrupted past the
    give-up). A user Enter on the drawn text is the submit, and Ship never
    clears a box whose text waits for its Enter."""
    import time as _time
    from app import scheduled_send as ss
    from app.process_worker import AgentKind
    from app.widgets.main_window import SCHEDULE_GIVE_UP_S

    f = _sched_rules_window("ai-hive-sched-inflight-")
    win, seated, other, floor = f.win, f.seated, f.other, f.floor
    try:
        now = _time.time()
        two = seated("Two")
        m1 = two.schedule_message("first message", now - 2)
        m2 = two.schedule_message("second message", now - 1)
        win._tick_schedules()
        check("sched rules: two due together: only the first body is typed",
              two.worker.writes == ["first message"] and m1.in_flight
              and m2.is_pending() and not m2.in_flight, two.worker.writes)
        win._tick_schedules()
        check("sched rules: ...the next tick types nothing while it is in "
              "flight", two.worker.writes == ["first message"],
              two.worker.writes)
        two._on_pty_output("", "first message")
        pump(floor)
        check("sched rules: ...its Enter goes, and only then is it sent",
              two.worker.writes == ["first message", "\r"]
              and two.find_scheduled(m1.id) is None, two.worker.writes)
        win._card_for_agent(two.id).terminal.feed(f.box)   # Claude empties it
        win._tick_schedules()
        two._on_pty_output("", "second message")
        pump(floor)
        check("sched rules: ...then the second goes as its own submit",
              two.worker.writes == ["first message", "\r", "second message",
                                    "\r"] and not two.scheduled_messages(),
              two.worker.writes)

        bad = seated("Bad write")
        bad.worker.ok = False
        mb = bad.schedule_message("never arrives", now - 1)
        win._tick_schedules()
        pump(floor)
        check("sched rules: a failed body write queues no Enter",
              bad.worker.writes == ["never arrives"]
              and not bad.submit_in_flight(), bad.worker.writes)
        check("sched rules: ...and the message is kept, not marked sent",
              mb.is_pending() and not mb.in_flight and mb.attempts == 1)

        rs = seated("Restarted")
        mr = rs.schedule_message("caught by a restart", now - 1)
        win._tick_schedules()
        rs.restart()
        pump(floor)
        check("sched rules: a restart before the Enter keeps the message "
              "PENDING inside the give-up window",
              mr.is_pending() and not mr.in_flight
              and rs.find_scheduled(mr.id) is mr
              and "\r" not in rs.worker.writes, (mr.state, rs.worker.writes))
        # the child exits before the Enter: interrupted, not text left behind
        ex = seated("Exited", workspace=other)
        mx = ex.schedule_message("child goes away", now - 1)
        win._tick_schedules()
        ex.worker.is_running = lambda: False
        pump(floor)
        ex._on_pty_output("", "child goes away")
        pump(floor)
        check("sched rules: a child that exits before the Enter keeps the "
              "message PENDING, with no text-left guard",
              mx.is_pending() and not mx.in_flight
              and not ex.typed_text_left(), (mx.state, ex.notes))

        ue = seated("User Enter", workspace=other)
        mu = ue.schedule_message("user beats the timer", now - 1)
        win._tick_schedules()
        ue._on_pty_output("", "user beats the timer")
        ue.write("\r")                          # before the 350 ms floor
        check("sched rules: a user Enter on the drawn text sends it",
              ue.find_scheduled(mu.id) is None and not ue.submit_in_flight(),
              ue.worker.writes)
        pump(floor)
        check("sched rules: ...and no second Enter follows into the next "
              "prompt", ue.worker.writes == ["user beats the timer", "\r"],
              ue.worker.writes)
        # ...but before Claude drew it, that CR may be read as part of the paste
        mu2 = ue.schedule_message("not drawn yet", now - 1)
        win._card_for_agent(ue.id).terminal.feed(f.box)
        win._tick_schedules()
        ue.write("\r")
        check("sched rules: a user Enter before Claude drew the text leaves "
              "AI Hive's own Enter armed", ue.submit_in_flight()
              and ue.find_scheduled(mu2.id) is mu2, ue.worker.writes)
        ue._on_pty_output("", "not drawn yet")
        pump(floor)
        check("sched rules: ...which then goes and makes it sent",
              ue.worker.writes[-2:] == ["\r", "\r"]
              and ue.find_scheduled(mu2.id) is None, ue.worker.writes)

        ue.nudge("in flight for ship")
        ship_busy = _ship_reason(win, other, ue)
        check("sched rules: Ship refuses while a message is going in",
              "going into the integrator" in ship_busy, ship_busy)
        ue._on_pty_output("", "in flight for ship")
        pump(floor)

        rs2 = seated("Restarted late")
        mr2 = rs2.schedule_message("late and caught", now - 1)
        win._tick_schedules()
        mr2.due_ts = _time.time() - SCHEDULE_GIVE_UP_S - 1
        rs2.restart()
        check("sched rules: ...and MISSED as interrupted past it",
              mr2.state == ss.MISSED
              and any("interrupted before it was submitted" in n
                      for n in rs2.notes), (mr2.state, rs2.notes))

        ps = seated("Shell", kind=AgentKind.POWERSHELL, workspace=other,
                    screen=None)
        p1 = ps.schedule_message("Get-Date", now - 2)
        ps.schedule_message("Get-Location", now - 1)
        win._tick_schedules()
        check("sched rules: a non-Claude agent also types one message at a "
              "time", ps.worker.writes == ["Get-Date"] and p1.in_flight
              and ps.nudge("other") is False, ps.worker.writes)
        pump(floor)
        win._tick_schedules()
        pump(floor)
        check("sched rules: ...the second goes after the first one's Enter",
              ps.worker.writes == ["Get-Date", "\r", "Get-Location", "\r"]
              and not ps.scheduled_messages(), ps.worker.writes)
        check("sched rules: each send is audited only once its Enter went in",
              sum(1 for a in f.audits if a.startswith("SENT agent=Shell")) == 2,
              f.audits)
    finally:
        f.close()


def test_sched_rules_deadline_between_text_and_enter():
    """The give-up deadline holds between the text and its Enter: a PC that
    suspends there must not submit it hours later on wake. The message goes
    MISSED with its text left in the box, and nothing more is typed in after
    it until the user submits a line. An Enter whose write fails does the
    same, Ship says so before it clears any box, and Send now there says
    how to unblock it."""
    import contextlib
    import time as _time
    import types as _types
    from app import scheduled_send as ss
    from app import terminal_agent as ta
    from app.process_worker import AgentKind
    from app.widgets import main_window as _mw
    from app.widgets.main_window import (SCHEDULE_GIVE_UP_S,
                                         ScheduleMessageDialog)

    f = _sched_rules_window("ai-hive-sched-deadline-")
    win, seated, other, floor = f.win, f.seated, f.other, f.floor

    @contextlib.contextmanager
    def suspended(hours=1.0):
        # both clocks the Enter's fate reads: the agent's deadline check and
        # the window's give-up check
        real = _time
        jumped = _types.SimpleNamespace(
            **{k: getattr(real, k) for k in dir(real) if not k.startswith("__")})
        jumped.time = lambda: real.time() + hours * 3600
        ta.time = _mw.time = jumped
        try:
            yield
        finally:
            ta.time = _mw.time = real

    try:
        now = _time.time()
        # more than the Claude echo wait left when typed (`nudge` types
        # nothing closer), then the agent's clock jumps an hour
        left = ta.TASK_ECHO_TIMEOUT_MS / 1000 + 2
        sl = seated("Suspended")
        ms = sl.schedule_message("just inside the window",
                                 _time.time() - SCHEDULE_GIVE_UP_S + left)
        win._tick_schedules()
        typed = list(sl.worker.writes)
        with suspended():                       # the deadline passes
            sl._on_pty_output("", "just inside the window")
            pump(floor)
        check("sched rules: an Enter due past the give-up is dropped, not sent",
              typed == ["just inside the window"]
              and "\r" not in sl.worker.writes and ms.state == ss.MISSED,
              (typed, sl.worker.writes, ms.state))
        check("sched rules: ...says its text is left in the box",
              any("left in the input box" in n for n in sl.notes), sl.notes)
        win._card_for_agent(sl.id).terminal.feed(f.box)   # even if it looks empty
        nxt = sl.schedule_message("next one", _time.time() - 1)
        win._tick_schedules()
        check("sched rules: ...and nothing more is typed in after it",
              sl.typed_text_left() and sl.worker.writes == typed
              and sl.nudge("auto-continue") is False and nxt.is_pending(),
              sl.worker.writes)
        sl.write("\x1b[D")                      # a cursor key: still there
        win._tick_schedules()
        check("sched rules: ...not even after a cursor key",
              sl.typed_text_left() and sl.worker.writes == typed + ["\x1b[D"],
              sl.worker.writes)
        sl.write("\r")                          # the user sends the box
        win._tick_schedules()
        check("sched rules: ...until the user submits a line",
              not sl.typed_text_left() and sl.worker.writes[-1] == "next one",
              sl.worker.writes)
        sl.restart()

        # the child exits, then the deadline passes before the Enter: nothing
        # is left in a box, so the message is interrupted, not "left"
        gx = seated("Gone at deadline")
        mg = gx.schedule_message("child gone too",
                                 _time.time() - SCHEDULE_GIVE_UP_S + left)
        win._tick_schedules()
        gx.worker.is_running = lambda: False
        with suspended():
            gx._on_pty_output("", "child gone too")
            pump(floor)
        check("sched rules: a deadline that passes after the child exited is "
              "interrupted, with no text-left guard",
              mg.state == ss.MISSED and not gx.typed_text_left()
              and any("interrupted" in n for n in gx.notes)
              and not any("left in the input box" in n for n in gx.notes),
              gx.notes)

        # the text went in, its Enter write failed on the same child
        ew = seated("Enter fails", kind=AgentKind.POWERSHELL, workspace=other,
                    screen=None)
        ew.worker.write = lambda data: (ew.worker.writes.append(data),
                                        data != "\r")[1]
        me = ew.schedule_message("Get-Process", now - 1)
        win._tick_schedules()
        pump(floor)
        win._tick_schedules()
        check("sched rules: a failed Enter types no second copy behind the "
              "first", ew.worker.writes == ["Get-Process", "\r"]
              and not me.in_flight and ew.typed_text_left(), ew.worker.writes)
        check("sched rules: ...and goes MISSED, its text left in the box, so "
              "a hand-sent copy is never followed by a retry",
              me.state == ss.MISSED and any("left in the input box" in n
                                            for n in ew.notes), ew.notes)
        check("sched rules: ...and stays on the list, the only copy if the "
              "child goes first", ew.find_scheduled(me.id) is me)
        ew.write("\r")                          # the user's Enter fails too
        check("sched rules: ...a user Enter that did not go in keeps the guard",
              ew.typed_text_left())
        ship_why = _ship_reason(win, other, ew)
        check("sched rules: ...and Ship says so before it clears any box",
              "left its text" in ship_why, ship_why)
        told = []
        real_info = _mw.QMessageBox.information
        _mw.QMessageBox.information = staticmethod(
            lambda *a, **k: told.append(a[2]))
        try:
            stuck = ew.schedule_message("stuck behind it", now - 1)
            ew.mark_scheduled_missed(stuck.id)
            sdlg = ScheduleMessageDialog(ew, parent=win)
            sdlg._send_now(stuck)
            sdlg.done(0)
            sdlg.deleteLater()
        finally:
            _mw.QMessageBox.information = real_info
        check("sched rules: ...Send now there says how to unblock it",
              told and "Press Enter in its card" in told[0]
              and ew.worker.writes.count("stuck behind it") == 0, told)
        ew.cancel_scheduled(stuck.id)
        sf = seated("Send now fails", kind=AgentKind.POWERSHELL,
                    workspace=other, screen=None)
        sf.worker.write = lambda data: (sf.worker.writes.append(data),
                                        data != "\r")[1]
        fm = sf.schedule_message("Get-Item", now - 1)
        sf.mark_scheduled_missed(fm.id)
        fdlg = ScheduleMessageDialog(sf, parent=win)
        fdlg._send_now(fm)
        fdlg.done(0)
        fdlg.deleteLater()
        pump(floor)
        check("sched rules: a Send now whose Enter fails says its text is "
              "left and how to unblock it", fm.state == ss.MISSED
              and sf.find_scheduled(fm.id) is fm
              and any("Press Enter in its card" in n for n in sf.notes),
              sf.notes)
        ew.worker.write = lambda data: (ew.worker.writes.append(data), True)[1]
        ew.write("\r")
        win._tick_schedules()
        pump(floor)
        check("sched rules: ...one that did releases it, and nothing is resent",
              not ew.typed_text_left()
              and ew.worker.writes.count("Get-Process") == 1, ew.worker.writes)
    finally:
        f.close()


def test_sched_rules_entry_in_flight():
    """An entry on its way is shown as 'sending' in an open list, and back
    to its countdown when a restart drops its Enter, without marking the
    session dirty. It can't be edited or cancelled until its Enter makes it
    sent, and a deleted agent's pending Enter never fires."""
    import time as _time
    import shiboken6
    from PySide6.QtWidgets import QLabel, QToolButton
    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import TerminalAgent
    from app.widgets.main_window import ScheduleMessageDialog

    f = _sched_rules_window("ai-hive-sched-entry-")
    win, seated, other, floor = f.win, f.seated, f.other, f.floor
    try:
        now = _time.time()
        lf = seated("Listed", workspace=other)
        lf.schedule_message("watched", now - 1)
        ldlg = ScheduleMessageDialog(lf, parent=win)
        dirty = []
        f.mgr.dirty.connect(lambda: dirty.append(1))

        def row_text():
            pump(0)
            return [lb.text() for lb in ldlg.findChildren(QLabel)
                    if "watched" in lb.text() and lb.isVisibleTo(ldlg)]

        win._tick_schedules()
        into = row_text()
        lf.restart()
        out = row_text()
        check("sched rules: an open list shows 'sending', then the countdown "
              "again when a restart drops the Enter",
              any(t.startswith("sending") for t in into)
              and out and not any(t.startswith("sending") for t in out),
              (into, out))
        check("sched rules: ...without marking the session dirty", dirty == [],
              len(dirty))
        ldlg.done(0)
        ldlg.deleteLater()

        gone = TerminalAgent(build_spec(AgentKind.POWERSHELL, "Gone",
                                        cwd=SCRATCH_CWD, pty=True))
        gone.worker = type("W", (), {
            "is_running": lambda s: True, "write": lambda s, d: True,
            "start": lambda s: None, "dispose": lambda s: None})()
        gone._prompt_ready = True
        heard = []
        gone.nudge("bye", heard.append)
        shiboken6.delete(gone)
        pump(floor)
        check("sched rules: a deleted agent's pending Enter never fires",
              heard == [], heard)

        ef = seated("In flight", workspace=other)
        mf = ef.schedule_message("on its way", now - 1)
        win._tick_schedules()
        check("sched rules: an entry in flight refuses cancel and edit",
              mf.in_flight and not ef.cancel_scheduled(mf.id)
              and not ef.reschedule(mf.id, "changed", now + 600)
              and ef.find_scheduled(mf.id) is mf and mf.text == "on its way")
        fdlg = ScheduleMessageDialog(ef, parent=win)
        tools = [b.text() for b in fdlg.findChildren(QToolButton)]
        check("sched rules: ...and its row offers no edit or cancel, only "
              "'sending'", "✏" not in tools and "✕" not in tools
              and any(lb.text().startswith("sending")
                      for lb in fdlg.findChildren(QLabel)), tools)
        fdlg.done(0)
        fdlg.deleteLater()
        ef._on_pty_output("", "on its way")
        pump(floor)
        check("sched rules: ...until its Enter makes it sent",
              ef.find_scheduled(mf.id) is None)
    finally:
        f.close()


def test_sched_rules_waits_for_an_empty_box():
    """A Claude message waits out a draft in the input box (and leaves the
    draft as it was), a screen with no recognizable box, or a missing card,
    and goes once the box is drawn empty. A workspace that is not on screen
    still has its cards, so its agents get their messages."""
    import time as _time

    f = _sched_rules_window("ai-hive-sched-box-")
    win, seated, other = f.win, f.seated, f.other
    try:
        now = _time.time()
        dr = seated("Draft", screen="\x1b[2J\x1b[H❯\xa0half a thought")
        md = dr.schedule_message("scheduled text", now - 1)
        win._tick_schedules()
        term = win._card_for_agent(dr.id).terminal
        check("sched rules: a draft in Claude's box defers delivery",
              dr.worker.writes == [] and md.is_pending() and not md.in_flight,
              dr.worker.writes)
        check("sched rules: ...and the draft is left as it was",
              term._input_text() == "half a thought", term._input_text())
        term.feed("\x1b[2J\x1b[Hsome reply text with no input box")
        win._tick_schedules()
        check("sched rules: a screen with no recognizable box defers too",
              dr.worker.writes == [] and md.is_pending())
        term.feed(f.box)
        win._tick_schedules()
        check("sched rules: ...it goes once the box is drawn empty",
              dr.worker.writes == ["scheduled text"])
        cardless = seated("Cardless")
        real_card_for = win._card_for_agent
        win._card_for_agent = lambda aid: (None if aid == cardless.id
                                           else real_card_for(aid))
        mc = cardless.schedule_message("no card", now - 1)
        win._tick_schedules()
        win._card_for_agent = real_card_for
        check("sched rules: a Claude agent with no card waits, untyped",
              cardless.worker.writes == [] and mc.is_pending()
              and mc.attempts == 1, cardless.worker.writes)

        hid = seated("Hidden", workspace=other)
        mh = hid.schedule_message("to a hidden workspace", now - 1)
        win._tick_schedules()
        check("sched rules: a hidden workspace's agent still gets its message",
              win.stack.currentWidget() is not win._pages[other.id]
              and hid.worker.writes == ["to a hidden workspace"]
              and mh.in_flight, hid.worker.writes)
    finally:
        f.close()


def test_sched_rules_send_now():
    """Send now on a missed message obeys the same one-submit guard: refused
    while another submit is in flight, typed once however often it is
    clicked, sent only after its Enter, and still MISSED when a restart
    drops that Enter."""
    import time as _time
    from app import scheduled_send as ss
    from app.widgets.main_window import ScheduleMessageDialog

    f = _sched_rules_window("ai-hive-sched-sendnow-")
    win, floor = f.win, f.floor
    try:
        now = _time.time()
        sn = f.seated("Send now")
        missed = sn.schedule_message("send me now", now - 1)
        sn.mark_scheduled_missed(missed.id)
        sn.nudge("busy with this")
        dlg = ScheduleMessageDialog(sn, parent=win)
        dlg._send_now(missed)
        check("sched rules: Send now while a submit is in flight is refused",
              sn.worker.writes == ["busy with this"]
              and sn.find_scheduled(missed.id) is missed
              and missed.state == ss.MISSED and not missed.in_flight,
              sn.worker.writes)
        sn._on_pty_output("", "busy with this")
        pump(floor)
        dlg._send_now(missed)
        check("sched rules: ...once free it is typed, kept until its Enter",
              sn.worker.writes[-1] == "send me now" and missed.in_flight
              and sn.find_scheduled(missed.id) is missed, sn.worker.writes)
        dlg._send_now(missed)
        check("sched rules: ...and a second click types nothing more",
              sn.worker.writes.count("send me now") == 1, sn.worker.writes)
        sn._on_pty_output("", "send me now")
        pump(floor)
        check("sched rules: ...then the Enter makes it sent",
              sn.worker.writes[-1] == "\r"
              and sn.find_scheduled(missed.id) is None, sn.worker.writes)
        again = sn.schedule_message("restart eats this", now - 1)
        sn.mark_scheduled_missed(again.id)
        dlg._send_now(again)
        sn.restart()
        check("sched rules: Send now whose Enter a restart drops stays MISSED",
              sn.find_scheduled(again.id) is again and again.state == ss.MISSED
              and not again.in_flight)
        dlg.done(0)
        dlg.deleteLater()
    finally:
        f.close()


def test_topbar_extras_autosize():
    """The top bar's non-essential controls live in a QScrollArea (so the
    window's minimum width is a small constant, not the sum of everything the
    bar could show - see the responsive-layout fix). Built with
    `setWidgetResizable(False)`, which means Qt does NOT automatically resize
    the content widget when ITS OWN layout's sizeHint changes later.

    Reported live: a usage pill starts hidden and only gains its real (much
    wider) size once a reading arrives. Without `_AutoSizingScrollContent`,
    `_extras` stayed frozen at the narrower size it had when it was last laid
    out, and its own QHBoxLayout crammed the newly-widened pill into that
    stale rect - two pills drawing on top of each other, garbled and
    unreadable. `_AutoSizingScrollContent` catches the `QEvent.LayoutRequest`
    Qt already sends `_extras` whenever its layout invalidates and resizes it
    to match, so this covers ANY future cause of a size change, not just
    usage pills.
    """
    import time as _time
    from PySide6.QtGui import QFontMetrics
    from PySide6.QtWidgets import QApplication
    from app.widgets.main_window import TopBar
    from app import claude_usage as cu

    QApplication.instance() or QApplication([])
    bar = TopBar()
    bar.show()
    bar.resize(1920, 42)
    QApplication.instance().processEvents()

    def limit(key, pct, resets):
        return cu.Limit(key=key, label=cu._LABELS[key], short=cu._SHORT[key],
                        percent=pct, resets_at=resets)

    now = _time.time()
    good = cu.Usage(limits=(limit("five_hour", 21.0, now + 4800),
                            limit("seven_day", 64.0, now + 400000)),
                    fetched_at=now, plan="pro")
    bar.set_usage(good)
    QApplication.instance().processEvents()

    check("topbar-autosize: both Claude pills became visible",
          bar.usage_badge.isVisible() and bar.usage_weekly_badge.isVisible())
    check("topbar-autosize: _extras grew to fit its now-wider content",
          bar._extras.width() >= bar._extras.layout().sizeHint().width())
    check("topbar-autosize: the two pills do not overlap",
          not bar.usage_badge.geometry().intersects(
              bar.usage_weekly_badge.geometry()),
          (bar.usage_badge.geometry(), bar.usage_weekly_badge.geometry()))

    # The MINIMUM is what makes a squeeze impossible rather than unlikely: a
    # QHBoxLayout with less room than its children's minimums shrinks them
    # PAST those minimums, and any moment where this widget is narrower than
    # its row would truncate a pill that has the pixels to spare. `resize()`
    # is clamped to `minimumWidth`, so nothing can put it in that state.
    check("topbar-autosize: the row's minimum is its real content width",
          bar._extras.minimumWidth()
          == bar._extras.layout().sizeHint().width())
    bar._extras.resize(120, bar._extras.height())
    check("topbar-autosize: the row refuses to be squeezed below its content",
          bar._extras.width() >= bar._extras.layout().sizeHint().width())
    for name, pill in (("5-hour", bar.usage_badge),
                       ("weekly", bar.usage_weekly_badge)):
        room = (pill.width() - (pill._PAD + pill._RING + pill._GAP)
                - pill._PAD)
        check(f"topbar-autosize: a squeezed row still fits the {name} "
              "pill's text",
              room >= QFontMetrics(pill._text_font(),
                                   pill).horizontalAdvance(pill._text))
    bar.deleteLater()


def test_options_panel():
    """Every top-bar SETTING lives in one anchored Options popup.

    The bar is a 42px strip and it lost the argument with its own contents.
    Five successive attempts rearranged the same fourteen widgets inside it and
    it was still too small; the scrolling row's answer to running out of room
    is to slide a control out of view with no affordance saying it did. So the
    settings moved out, and only the glanceable readouts and the two primary
    actions keep permanent space.

    What is checked here is the whole contract of that move: the bar keeps
    exactly the right widgets, the panel owns the rest, every switch still
    emits its own signal and every `set_*` reflector still reflects WITHOUT
    emitting (the restore path depends on that - eight saves would fire at
    launch otherwise), and the placement is clamped so the panel cannot open
    off the edge of the window or the screen.
    """
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QToolButton
    from app import ui_theme
    from app.widgets.main_window import TopBar
    from app.widgets.ornaments import anchored_popup_pos

    app = QApplication.instance() or QApplication([])
    app.setStyleSheet(ui_theme.build_qss())
    bar = TopBar()
    bar.resize(1400, 42)
    bar.show()
    app.processEvents()
    panel = bar.options_panel

    # --- 1. what stayed on the bar, and what left ------------------------
    row = bar._extras.layout()
    on_row = [row.itemAt(i).widget() for i in range(row.count())]
    check("options: the bar's scrolling row holds the usage pills and the +",
          on_row == [bar.usage_badge, bar.usage_weekly_badge, bar.gemini_badge,
                     bar.gemini_weekly_badge, bar.codex_badge,
                     bar.codex_secondary_badge, bar.grok_badge,
                     bar.grok_secondary_badge, bar.muse_badge,
                     bar.muse_secondary_badge, bar.usage_add_btn],
          [w.objectName() or type(w).__name__ for w in on_row])
    moved = [bar.recover_btn, bar.resume_btn, bar.sound_btn, bar.taskbar_btn,
             bar.auto_update_btn, bar.updates_manage_btn,
             bar.update_pill, bar.theme_select, bar.font_dec_btn,
             bar.font_inc_btn]
    check("options: every setting lives in the panel, not on the bar",
          all(panel.isAncestorOf(w) for w in moved),
          [type(w).__name__ for w in moved if not panel.isAncestorOf(w)])
    check("options: the essential actions stay pinned on the bar",
          bar.toggle_btn.parent() is bar
          and bar.options_btn.parent() is bar)

    # --- 2. the panel is a real popup, built once ------------------------
    # NOT a QMenu: a QWidgetAction DELETES its reparented widget on release,
    # which crashed the earlier overflow design, and a widget parked in an
    # unopened menu genuinely is not isVisible(), which broke every visibility
    # assertion in this suite. A plain Qt.Popup has neither problem.
    check("options: the panel is a Qt.Popup window",
          bool(panel.windowFlags() & Qt.WindowType.Popup))
    check("options: it is not delete-on-close (its children carry state)",
          not panel.testAttribute(Qt.WidgetAttribute.WA_DeleteOnClose))
    bar.options_btn.click()
    app.processEvents()
    check("options: clicking the button opens it", panel.isVisible())
    same = bar.options_panel
    panel.hide()
    app.processEvents()
    bar.options_btn.click()
    app.processEvents()
    check("options: reopening reuses the SAME panel, never a rebuild",
          bar.options_panel is same and panel.isVisible())

    # A second click on the button must CLOSE the panel. The popup grab hands
    # that press to the panel, which closes as for any outside click, and Qt
    # then replays the press to the button, whose click reopened the panel.
    # QTest clicks bypass the grab, so feed the panel the press it would get.
    from PySide6.QtCore import QEvent, QPointF
    from PySide6.QtGui import QMouseEvent

    def press_at(global_pt):
        g = QPointF(global_pt)
        ev = QMouseEvent(QEvent.Type.MouseButtonPress,
                         QPointF(panel.mapFromGlobal(global_pt)), g,
                         Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
                         Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(panel, ev)
        app.processEvents()

    no_replay = Qt.WidgetAttribute.WA_NoMouseReplay
    press_at(bar.options_btn.mapToGlobal(bar.options_btn.rect().center()))
    check("options: a press on the button closes the open panel",
          not panel.isVisible())
    check("options: ...and is not replayed to the button to reopen it",
          panel.testAttribute(no_replay))
    bar.options_btn.click()
    app.processEvents()
    check("options: opening again re-arms the replay for other clicks",
          panel.isVisible() and not panel.testAttribute(no_replay))
    press_at(bar.toggle_btn.mapToGlobal(bar.toggle_btn.rect().center()))
    check("options: a press elsewhere closes it and still replays there",
          not panel.isVisible() and not panel.testAttribute(no_replay))
    panel.hide()

    # --- 3. every switch: click emits, set_* reflects and stays silent ----
    # Each row is a real track-and-thumb ToggleSwitch (green/slid-right when
    # armed, grey/slid-left when off) plus a separate plain-words QLabel -
    # this replaced a whole-row button whose own text carried an LED glyph,
    # which read as a clickable link rather than a switch.
    cases = [
        ("startup recovery", bar.recover_btn, bar.recover_label,
         bar.startupRecoveryToggled, bar.set_startup_recovery,
         bar.startup_recovery, True),
        ("auto continue", bar.resume_btn, bar.resume_label,
         bar.autoContinueToggled, bar.set_auto_continue,
         bar.auto_continue, True),
        ("chime", bar.sound_btn, bar.sound_label,
         bar.soundToggled, bar.set_sound_enabled,
         lambda: bar._sound_on, True),
        ("reply chime", bar.reply_sound_btn, bar.reply_sound_label,
         bar.replySoundToggled, bar.set_reply_sound_enabled,
         lambda: bar._reply_sound_on, False),
        ("taskbar count", bar.taskbar_btn, bar.taskbar_label,
         bar.taskbarBadgeToggled, bar.set_taskbar_badge,
         lambda: bar._taskbar_badge, True),
        ("cli updates", bar.auto_update_btn, bar.auto_update_label,
         bar.autoUpdateToggled, bar.set_auto_update,
         bar.auto_update, False),
    ]
    for name, btn, _label, signal, setter, getter, default in cases:
        seen = []
        signal.connect(seen.append)
        check(f"options: {name} starts at its documented default",
              getter() is default and btn.isChecked() is default,
              (getter(), btn.isChecked()))
        btn.click()
        check(f"options: clicking {name} flips it and emits the new value",
              seen == [not default] and getter() is (not default)
              and btn.isChecked() is (not default), (name, seen, getter()))
        setter(default)
        check(f"options: set_* for {name} reflects without re-emitting",
              seen == [not default] and getter() is default
              and btn.isChecked() is default, (name, seen))
        signal.disconnect(seen.append)

    # every row says what it does in words, not in a glyph the tooltip
    # explains - that was the whole reason for leaving the 42px strip
    # (test_options_panel_rows checks no glyph is left in a caption)
    captions = [label.text() for _n, _b, label, *_r in cases]
    check("options: every switch has its own caption in words",
          all(len([w for w in c.split() if w.isalpha()]) >= 2
              for c in captions)
          and len(set(captions)) == len(captions), captions)

    # --- 4. the appearance rows still drive the same signals -------------
    themed = []
    bar.themeChanged.connect(themed.append)
    ids = [bar.theme_select.itemData(i)
           for i in range(bar.theme_select.count())]
    other = [i for i in ids if i != bar.theme_select.currentData()][0]
    bar.theme_select.setCurrentIndex(bar.theme_select.findData(other))
    check("options: the theme row still emits themeChanged", themed == [other],
          themed)
    bar.set_theme(ids[0])
    check("options: set_theme reflects without re-emitting",
          themed == [other] and bar.theme_select.currentData() == ids[0])
    deltas = []
    bar.globalFontDelta.connect(deltas.append)
    bar.font_dec_btn.click()
    bar.font_inc_btn.click()
    check("options: the font steppers still emit -1 / +1", deltas == [-1, 1],
          deltas)

    # --- 5. no Claude login hides the two recovery rows, nothing else -----
    bar.set_recovery_available(False)
    check("options: no-Claude hides the recovery rows inside the panel",
          not bar.recover_btn.isVisibleTo(panel)
          and not bar.resume_btn.isVisibleTo(panel)
          and bar.sound_btn.isVisibleTo(panel)
          and bar.usage_add_btn.isVisible())
    bar.set_recovery_available(True)

    # --- 6. the placement is clamped, same helper the layout palette uses -
    # The Options button sits at the RIGHT end of a possibly-ultrawide bar, so
    # left-anchoring a panel under it spills off the window on a narrow window
    # and off the display on a wide one.
    panel.adjustSize()
    pos = anchored_popup_pos(bar.options_btn, panel.size())
    screen = bar.screen() or QApplication.primaryScreen()
    avail = screen.availableGeometry()
    win = bar.window().geometry()
    check("options: the panel opens inside the app window",
          pos.x() >= min(win.x(), avail.x())
          and pos.x() + panel.width()
          <= max(win.x() + win.width(), avail.x() + avail.width()),
          (pos.x(), panel.width(), win))
    check("options: ...and on the screen",
          pos.y() >= avail.y()
          and pos.y() + panel.height() <= avail.y() + avail.height(),
          (pos.y(), panel.height(), avail))

    # --- 7. the bar can now shrink far further than it could -------------
    check("options: the bar's minimum width is a small constant",
          bar.minimumSizeHint().width() < 1000,
          bar.minimumSizeHint().width())

    # --- 8. one control per setting: no duplicate lives on the bar -------
    bar_buttons = [w for w in bar.findChildren(QToolButton)
                   if w.parent() is bar]
    # the Log button is no setting: it opens something (the event log
    # window), so it belongs on the bar. So is the AI Hive update button
    # beside the version badge: an action, not a preference.
    check("options: the bar itself carries exactly four buttons",
          set(bar_buttons) == {bar.toggle_btn, bar.options_btn,
                               bar.log_btn, bar.app_update_btn},
          [w.objectName() for w in bar_buttons])
    bar.deleteLater()


def test_keep_awake():
    """Options > Keep the PC awake (app/keep_awake.py): off by default, one
    Windows call per change and none repeated, the screen held with the
    system, and both released when the switch goes off or the window closes.
    Holding only the system on AC power let the screen go dark and Windows
    lock after 10 minutes, which the user reported as the PC sleeping. The
    Windows calls are stubbed for the window part, so the suite never holds
    the test machine awake."""
    from PySide6.QtWidgets import QApplication
    from app import keep_awake
    from app.session_store import SessionStore
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)

    if sys.platform == "win32":
        # harmless on the real machine: released at once, and the state
        # belongs to this test process anyway. The call returns the state
        # this thread had, so it reads back what hold() really asked for.
        import ctypes
        state = ctypes.WinDLL("kernel32").SetThreadExecutionState
        state.argtypes, state.restype = [ctypes.c_uint32], ctypes.c_uint32
        held = keep_awake.hold(True)
        asked = state(keep_awake.ES_CONTINUOUS)
        check("keep-awake: on asks Windows for the system and the screen",
              held and asked == (keep_awake.ES_CONTINUOUS
                                 | keep_awake.ES_SYSTEM_REQUIRED
                                 | keep_awake.ES_DISPLAY_REQUIRED), hex(asked))
        rearmed, released = keep_awake.rearm(), keep_awake.hold(False)
        asked = state(keep_awake.ES_CONTINUOUS)
        check("keep-awake: off asks for nothing",
              rearmed and released and asked == keep_awake.ES_CONTINUOUS,
              hex(asked))
        watch = keep_awake.DisplayWatch(lambda state: None)
        started = watch.start()
        watch.stop()
        check("keep-awake: Windows accepts the display watch and ends it",
              started and watch._handle is None)

    # -- the window, with Windows stubbed -------------------------------------
    calls = []
    fake = {"ok": True}

    def fake_hold(on):
        calls.append(on)
        return fake["ok"]

    class FakeWatch:
        def __init__(self, on_state):
            self.fire, self.running = on_state, False

        def start(self):
            self.running = True
            return True

        def stop(self):
            self.running = False

    saved = (keep_awake.hold, keep_awake.DisplayWatch)
    keep_awake.DisplayWatch = FakeWatch
    keep_awake.hold = fake_hold
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-awake-"))
    try:
        win = create_main_window(SessionStore(path=tmp / "s.json"))
        win.show(); pump(60)
        tb = win.top_bar
        check("keep-awake: off by default, no Windows call, saved as false",
              not win._keep_awake and not tb.keep_awake_btn.isChecked()
              and calls == []
              and win._session_payload()["ui"]["keep_awake"] is False, calls)
        check("keep-awake: the switch sits in Options > Automation",
              tb.keep_awake_btn.parentWidget()
              is tb.recover_btn.parentWidget()
              and "Keep the PC awake" in tb.keep_awake_label.text()
              and "OFF" in tb.keep_awake_btn.toolTip())
        emitted = []
        tb.keepAwakeToggled.connect(emitted.append)
        tb.set_keep_awake(True); tb.set_keep_awake(False)
        check("keep-awake: set_keep_awake reflects without emitting",
              emitted == [] and calls == [])

        tb.keep_awake_btn.click()
        check("keep-awake: on asks Windows once and saves it",
              win._keep_awake and calls == [True]
              and emitted == [True]
              and win._session_payload()["ui"]["keep_awake"] is True
              and "ON" in tb.keep_awake_btn.toolTip(), calls)
        win._apply_keep_awake()
        check("keep-awake: an unchanged need makes no second call",
              calls == [True], calls)

        # closing the lid ends the hold without a word, so waking up (the
        # display turns on) must ask again. It once stayed lost until a
        # restart, with the switch still on.
        watch = win._display_watch
        del calls[:]
        # from a foreign thread, as Windows calls it
        t = threading.Thread(target=watch.fire, args=(1,))
        t.start(); t.join()
        check("keep-awake: the display thread itself calls nothing",
              watch.running and calls == [], calls)
        pump(30)
        check("keep-awake: the display coming on asks for the hold afresh",
              calls == [False, True] and win._keep_awake_held, calls)
        # lid closed: a request here would hold a shut laptop awake in its bag
        del calls[:]
        watch.fire(0); pump(30)
        check("keep-awake: the display going off asks for nothing",
              calls == [], calls)
        fake["ok"] = False
        watch.fire(1); pump(30)
        check("keep-awake: a failed re-ask is not taken for a hold",
              not win._keep_awake_held)
        fake["ok"] = True
        watch.fire(1); pump(30)
        check("keep-awake: ...so the next display-on tries again",
              calls[-1] is True and win._keep_awake_held, calls)

        tb.keep_awake_btn.click()
        check("keep-awake: off releases", not win._keep_awake
              and calls[-1] is False and not win._keep_awake_held, calls)
        del calls[:]
        watch.fire(1); pump(30)
        check("keep-awake: off, the display coming on holds nothing",
              not watch.running and calls == [], calls)

        del calls[:]
        win._restore_ui_state({"ui": {"keep_awake": True}})
        check("keep-awake: a saved ON holds at load",
              win._keep_awake and tb.keep_awake_btn.isChecked()
              and calls == [True], calls)
        win.close(); pump(30)
        check("keep-awake: closing the window releases it",
              calls[-1] is False
              and not win._display_watch.running, calls)
        win.deleteLater(); pump(30)
    finally:
        keep_awake.hold, keep_awake.DisplayWatch = saved
        shutil.rmtree(tmp, ignore_errors=True)


def test_options_panel_rows():
    """The Options rows draw at the app's 13px body size: at 12px (sections
    at 11px) the panel read as a smaller, blurrier font than the window
    behind it. The switch rows' icons were glyphs typed into the caption, and Windows
    drew some as colour emoji (bell, coffee, arrows) and the rest as thin
    text symbols, so the icon column looked like a jumble (reported live).
    Every row now takes its icon from the one icon font, in its own slot,
    with a plain caption beside it. The two columns also each get their own
    width: an even split clipped the left column's longest caption once the
    icon slot made it a few pixels wider."""
    import unicodedata
    from PySide6.QtWidgets import QApplication, QLabel
    from app import ui_theme
    from app.widgets import options_panel as op
    from app.widgets.main_window import TopBar

    app = QApplication.instance() or QApplication([])
    app.setStyleSheet(ui_theme.build_qss())
    bar = TopBar()
    bar.resize(1400, 42)
    bar.show()
    bar.options_panel.open_under(bar.options_btn)
    app.processEvents()
    panel = bar.options_panel
    sizes = {lbl.objectName(): lbl.font().pixelSize()
             for lbl in panel.findChildren(QLabel)
             if lbl.objectName() in ("OptionsRowLabel", "OptionsSection")}
    check("options: row labels and action buttons use the 13px body size",
          sizes.get("OptionsRowLabel") == 13
          and bar.shortcuts_btn.font().pixelSize() == 13,
          (sizes, bar.shortcuts_btn.font().pixelSize()))
    check("options: section captions are no smaller than 12px",
          (sizes.get("OptionsSection") or 0) >= 12, sizes)
    labels = panel.findChildren(op.OptionLabel)
    check("options icons: every switch row has an icon label",
          len(labels) >= 18, len(labels))
    symbol_caps = [lb.text() for lb in labels
                   if any(unicodedata.category(c) in ("So", "Sm", "Co")
                          or ord(c) > 0xFFFF for c in lb.text())]
    check("options icons: no glyph left in a caption", symbol_caps == [],
          symbol_caps)
    bad_icons = [(lb.text(), lb.icon()) for lb in labels
                 if len(lb.icon()) != 1
                 or unicodedata.category(lb.icon()) != "Co"]
    check("options icons: each icon is one icon-font code point",
          bad_icons == [], bad_icons)
    family = op.icon_family()
    if family:
        fams = {tuple(lb.icon_label.font().families()) for lb in labels}
        check("options icons: every icon draws in the icon font",
              all(fams_ and fams_[0] in op.ICON_FONTS for fams_ in fams),
              fams)
    else:
        check("options icons: no icon font, so no empty boxes",
              not any(lb.icon_label.isVisibleTo(lb) for lb in labels))
    body = panel._body
    body.resize(body.sizeHint())
    app.processEvents()
    clipped = [(lb.text(), lb.width(), lb.sizeHint().width())
               for lb in labels
               if lb.isVisibleTo(panel)
               and lb.width() < lb.sizeHint().width()]
    check("options icons: no caption clipped at the panel's natural size",
          clipped == [], clipped)
    panel.hide()
    bar.deleteLater()


def test_options_panel_fits_a_laptop():
    """Stacked in one column, the Options panel grew to about 820 logical px,
    the whole usable height of a 15" 1080p laptop at 125%, so the next
    setting would have run off the bottom (reported live). It is two columns
    now, and a window too short even for that scrolls the panel rather than
    clipping its last rows."""
    from PySide6.QtWidgets import QApplication, QLayout, QVBoxLayout, QWidget
    from app import ui_theme
    from app.widgets.main_window import TopBar

    app = QApplication.instance() or QApplication([])
    app.setStyleSheet(ui_theme.build_qss())
    win = QWidget()
    lay = QVBoxLayout(win)
    lay.setContentsMargins(0, 0, 0, 0)
    bar = TopBar(win)
    lay.addWidget(bar)
    lay.addStretch(1)
    win.resize(1366, 760)
    win.move(0, 0)
    win.show()
    # every optional row showing: the tallest the panel gets today
    bar.set_sleep_idle(True)
    bar.bold_word_starts_btn.click()
    panel = bar.options_panel
    panel.open_under(bar.options_btn)
    app.processEvents()
    left = bar.recover_btn.parentWidget()
    right = bar.theme_select.parentWidget()
    check("options fit: Automation and Appearance sit in separate columns",
          left is not right and left.parentWidget() is right.parentWidget()
          and left.x() < right.x(), (left.x(), right.x()))
    check("options fit: Agents stays left, Free up RAM goes right",
          bar.agent_lanes_btn.parentWidget() is left
          and bar.sleep_idle_btn.parentWidget() is right)
    check("options fit: every row showing, the panel is under 560px tall",
          panel.height() < 560 and panel.height() == panel.sizeHint().height(),
          panel.size().toTuple())
    # the offscreen screen is 800x600, so the bound in force here is the
    # screen's, about 558px under the button, not the 760px window's
    check("options fit: ...and needs no scroll bar in the 600px offscreen "
          "screen", panel._scroll.verticalScrollBar().maximum() == 0)
    panel.grab().save(str(SHOTS / "options_panel.png"))
    panel.hide()

    win.resize(1366, 360)
    app.processEvents()
    panel.open_under(bar.options_btn)
    app.processEvents()
    sb = panel._scroll.verticalScrollBar()
    anchor_bottom = bar.options_btn.mapToGlobal(
        bar.options_btn.rect().bottomLeft()).y()
    check("options fit: a short window caps the panel inside the window",
          win.geometry().contains(panel.geometry()),
          (panel.geometry().getRect(), win.geometry().getRect()))
    check("options fit: ...still dropped under the Options button, not "
          "flipped up over the bar", panel.y() >= anchor_bottom,
          (panel.y(), anchor_bottom))
    check("options fit: ...and the rows scroll instead of being clipped",
          sb.isVisible() and sb.maximum() > 0, sb.maximum())
    check("options fit: ...with the scroll bar beside the rows, not over them",
          panel._scroll.viewport().width() >= panel._body.minimumSizeHint()
          .width(), (panel._scroll.viewport().width(),
                     panel._body.minimumSizeHint().width()))
    panel.hide()

    # narrower than the two columns: they stack, and the panel scrolls.
    # The bar's layout would hold the test window wider than this.
    lay.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
    win.setMinimumSize(0, 0)
    win.resize(500, 600)
    app.processEvents()
    panel.open_under(bar.options_btn)
    app.processEvents()
    check("options fit: a narrow window stacks the columns",
          panel._stacked and right.y() > left.y() and right.x() == left.x(),
          ((left.x(), left.y()), (right.x(), right.y())))
    check("options fit: ...and the stacked panel stays inside the window",
          win.geometry().contains(panel.geometry())
          and panel._scroll.verticalScrollBar().maximum() > 0,
          (panel.geometry().getRect(), win.geometry().getRect()))
    panel.hide()
    win.resize(1366, 760)
    app.processEvents()
    panel.open_under(bar.options_btn)
    app.processEvents()
    check("options fit: ...and a wide window puts them side by side again",
          not panel._stacked and right.x() > left.x()
          and not panel._col_seps[0][1].isVisible(),
          (left.x(), right.x()))
    panel.hide()
    win.close()
    win.deleteLater()


def test_options_panel_refits_while_open():
    """A row that grows while the Options panel is open (the update pill
    appearing) must fit the panel again. A popup never resizes itself, and
    inside the scroll area the wider body was clipped at the right edge,
    switches included. The scroll area also sits inside the panel's 1px
    border, so a scroll bar can't draw over it."""
    from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget
    from app import ui_theme
    from app.widgets.main_window import TopBar

    app = QApplication.instance() or QApplication([])
    app.setStyleSheet(ui_theme.build_qss())
    win = QWidget()
    lay = QVBoxLayout(win)
    lay.setContentsMargins(0, 0, 0, 0)
    bar = TopBar(win)
    lay.addWidget(bar)
    lay.addStretch(1)
    win.resize(1366, 560)
    win.move(0, 0)
    win.show()
    panel = bar.options_panel
    panel.open_under(bar.options_btn)
    app.processEvents()
    before = panel.width()
    bar.note_update_pending("Claude Code 9.9.9 is waiting for a restart "
                            "of AI Hive before it can install")
    for _ in range(3):
        app.processEvents()
    body_min = panel._body.minimumSizeHint().width()
    check("options refit: a pill shown with the panel open widens it",
          panel.width() > before and panel.size() == panel.sizeHint(),
          (before, panel.width(), panel.sizeHint().toTuple()))
    check("options refit: ...so the rows are not clipped at the right edge",
          panel._scroll.viewport().width() >= body_min,
          (panel._scroll.viewport().width(), body_min))
    check("options refit: ...and the panel stays inside the window",
          win.geometry().contains(panel.geometry()),
          (panel.geometry().getRect(), win.geometry().getRect()))
    bar.note_update_pending("")
    for _ in range(3):
        app.processEvents()
    check("options refit: hiding the pill shrinks it back",
          panel.width() == before, (before, panel.width()))
    check("options refit: the rows sit inside the panel's 1px border",
          panel._scroll.geometry().topLeft().toTuple() == (1, 1)
          and panel._scroll.geometry().right() == panel.width() - 2,
          panel._scroll.geometry().getRect())
    panel.hide()
    win.close()
    win.deleteLater()


def test_topbar_extras_grow_with_window():
    """The extras row must take every pixel a wider window can give it.

    `QAbstractScrollArea.sizeHint()` is a small constant unrelated to what is
    inside it, so with the breadcrumb holding the layout's stretch the row
    stayed frozen at that constant no matter how wide the window got -
    identically on a 1280px laptop and a 3440px ultrawide, with most of the
    bar's controls parked off-screen behind a permanent scrollbar (reported
    live on a 1440p monitor). `_HWheelScrollArea.sizeHint()` reports the
    content's real width instead, so the QHBoxLayout satisfies it before
    handing the leftover to the breadcrumb.

    Two properties are checked together because either one alone is
    satisfiable by the wrong fix: the row GROWS with the window (a fixed-width
    row fails), and the WINDOW's minimum stays a small constant (a row that
    simply demands its full width fails - that is the >2000px minimum the
    scroll area was introduced to remove).
    """
    from PySide6.QtWidgets import QApplication, QWidget, QVBoxLayout
    app = QApplication.instance() or QApplication([])
    from app.widgets.main_window import TopBar

    host = QWidget()
    v = QVBoxLayout(host)
    v.setContentsMargins(0, 0, 0, 0)
    bar = TopBar(host)
    v.addWidget(bar)
    host.show()

    # The row starts EMPTY - every usage pill is hidden until it has something
    # to say - and an empty row is narrower than the scroll area's own floor,
    # so nothing about growth is observable on it. Put all four pills into
    # their loading state first, which is the state the bar is genuinely in a
    # second after launch.
    bar.mark_usage_loading()
    app.processEvents()

    # Sized RELATIVE to the row's own natural width rather than at fixed pixel
    # widths: font metrics differ between the offscreen platform and a real
    # screen, and a fixed 1280px is already roomy enough here that the row
    # would sit at its full width for every sample and "growth" could not be
    # observed at all.
    # ...and OFFSET by the bar's own minimum, because the pinned chrome (the
    # sidebar toggle, the identity block, Log, Options) is served
    # before the row is: sampling below that floor measures three windows that
    # all leave the row at its minimum, which says nothing about growth.
    natural = bar._extras.sizeHint().width()
    base = bar.minimumSizeHint().width()
    narrow, mid, wide = (base + natural // 3, base + (natural * 2) // 3,
                         base + natural * 2)

    widths = {}
    for w in (narrow, mid, wide):
        host.resize(w, 120)
        app.processEvents()
        widths[w] = bar._extras_scroll.width()

    check("topbar-grow: the extras row widens as the window does",
          widths[narrow] < widths[mid] < widths[wide], widths)
    check("topbar-grow: a wide window fits the row's whole natural width",
          widths[wide] >= natural, (widths[wide], natural))
    check("topbar-grow: ...and then no scrollbar is needed",
          not bar._extras_scroll.horizontalScrollBar().isVisible())

    # the scroll area's own minimum is what decides how narrow the WINDOW may
    # be; it must stay a small constant rather than tracking the content
    check("topbar-grow: the row's minimum stays a small constant",
          bar._extras_scroll.minimumSizeHint().width() <= 120,
          bar._extras_scroll.minimumSizeHint().width())
    check("topbar-grow: so the whole bar still fits a laptop width",
          bar.minimumSizeHint().width() < 1000,
          bar.minimumSizeHint().width())
    host.deleteLater()


@outside_git()
def test_fullscreen_f11():
    """F11 leaves only the agent grid. Resting the cursor on the top edge
    floats the top bar and the active workspace header over the grid,
    resting it on the left edge floats the sidebar at its pre-F11 width (or
    the rail, when the sidebar was collapsed), and neither reveal resizes
    the terminals. F11 again puts everything back where it was, and the
    Options panel's Fullscreen switch does the same as F11 and follows it.
    Ctrl+T adds a terminal even while a terminal has focus."""
    from PySide6.QtCore import QEvent, QPoint, Qt
    from PySide6.QtGui import QKeyEvent, QShortcut
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    from app.session_store import SessionStore
    from app.ui_theme import Palette
    from app.widgets import fullscreen
    from app.widgets.sidebar import WorkspaceRail
    from app.widgets.terminal_view import TerminalView
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)

    class Cursor:          # the offscreen platform has no real pointer
        at = QPoint(0, 0)

        @staticmethod
        def pos():
            return Cursor.at

    real_cursor = fullscreen.QCursor
    fullscreen.QCursor = Cursor
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-fullscreen-"))
    try:
        store = SessionStore(path=tmp / "s.json")
        win = create_main_window(store)
        win.resize(1200, 700)
        win.show()
        pump(100)
        win.isActiveWindow = lambda: True
        fs = win._fullscreen
        mgr = win.manager
        wa = mgr.workspaces[0]
        wb = mgr.create_workspace("Bravo")
        mgr.set_active(wa.id)
        win.body_split.setSizes([260, 940])
        pump(50)
        width = win.body_split.sizes()[0]

        keys = {s.key().toString() for s in win.findChildren(QShortcut)}
        check("fullscreen: F11 and Ctrl+T are window shortcuts",
              {"F11", "Ctrl+T"} <= keys, keys)

        def rest(x, y, ms):
            Cursor.at = win._central.mapToGlobal(QPoint(x, y))
            for _ in range(ms // fullscreen.POLL_MS + 1):
                fs._poll()

        QTest.keyClick(win, Qt.Key.Key_F11)
        pump(50)
        page_a, page_b = win._pages[wa.id], win._pages[wb.id]
        check("fullscreen: F11 enters fullscreen",
              fs.active and win.isFullScreen(), win.windowState())
        check("fullscreen: top bar, headers and sidebar are gone",
              not win.top_bar.isVisible() and page_a.header.isHidden()
              and page_b.header.isHidden() and not win.sidebar.isVisible()
              and win.body_split.count() == 1,
              (win.top_bar.isVisible(), win.body_split.count()))
        payload = win._session_payload()["ui"]
        check("fullscreen: a save records the pre-F11 sidebar and window",
              payload["sidebar_collapsed"] is False
              and payload["window"]["maximized"] is False
              and payload["sidebar_width"] == width, payload)

        grid = win.stack.geometry()
        rest(500, 0, fullscreen.REVEAL_MS - 2 * fullscreen.POLL_MS)
        check("fullscreen: a short rest on the top edge shows nothing",
              not fs.top.isVisible())
        rest(500, 0, 2 * fullscreen.POLL_MS)
        check("fullscreen: resting on the top edge floats the top bar and "
              "the active header in",
              fs.top.isVisible() and win.top_bar.isVisible()
              and page_a.header.parent() is fs.top
              and page_a.header.isVisible(),
              (fs.top.isVisible(), page_a.header.parent()))
        bar = win.top_bar
        identity = (bar.toggle_btn, bar._logo, bar._name, bar._version,
                    bar.app_update_btn)
        check("fullscreen: the floating top bar leaves out the menu, logo, "
              "name, version and update button",
              not any(x.isVisible() for x in identity)
              and bar.options_btn.isVisible()
              and page_a.add_agent_btn.isVisible(),
              [x.isVisible() for x in identity])
        check("fullscreen: the top edge reveals in 750 ms",
              fullscreen.REVEAL_MS == 750, fullscreen.REVEAL_MS)
        check("fullscreen: the overlay covers the grid, never resizes it",
              win.stack.geometry() == grid
              and fs.top.geometry().top() == 0
              and fs.top.height() == win.top_bar.height()
              + page_a.header.height(),
              (win.stack.geometry(), grid, fs.top.geometry()))
        shot = fs.top.grab().toImage()
        edge = shot.pixelColor(shot.width() // 2, shot.height() - 1).name()
        check("fullscreen: a gold line parts the floating header from the "
              "cards", edge == Palette.ACCENT_GOLD.lower(), edge)

        mgr.set_active(wb.id)
        check("fullscreen: switching workspace lends the new header",
              page_b.header.parent() is fs.top
              and page_a.header.parent() is page_a
              and page_a.header.isHidden(),
              (page_a.header.parent(), page_b.header.parent()))

        rest(500, 400, fullscreen.CONCEAL_GRACE_MS)
        check("fullscreen: moving off the top overlay hides it again",
              not fs.top.isVisible() and page_b.header.parent() is page_b
              and page_b.layout().indexOf(page_b.header) == 0
              and page_b.header.isHidden())

        rest(0, 300, fullscreen.REVEAL_MS)
        check("fullscreen: resting on the left edge floats the sidebar "
              "at its pre-F11 width",
              fs.left.isVisible() and win.sidebar.parent() is fs.left
              and fs.left.width() == width and win.stack.geometry() == grid,
              (fs.left.isVisible(), fs.left.width(), width))
        rest(800, 300, fullscreen.CONCEAL_GRACE_MS)
        check("fullscreen: moving off the sidebar hides it",
              not fs.left.isVisible())

        win._toggle_sidebar()
        rest(800, 300, 2 * fullscreen.CONCEAL_GRACE_MS)
        check("fullscreen: Ctrl+Shift+B shows the sidebar until the cursor "
              "has been over it",
              fs.left.isVisible())
        rest(5, 300, fullscreen.POLL_MS)
        rest(800, 300, fullscreen.CONCEAL_GRACE_MS)
        check("fullscreen: ... and leaving it then hides it",
              not fs.left.isVisible())

        rest(500, 0, fullscreen.REVEAL_MS)
        QTest.keyClick(win, Qt.Key.Key_F11)
        pump(50)
        check("fullscreen: F11 again restores the window",
              not fs.active and not win.isFullScreen()
              and not fs.top.isVisible(), win.windowState())
        check("fullscreen: top bar and headers are back in their layouts",
              win._root_layout.indexOf(win.top_bar) == 0
              and win.top_bar.isVisible()
              and page_b.header.parent() is page_b
              and page_b.layout().indexOf(page_b.header) == 0
              and page_b.header.isVisible() and not page_a.header.isHidden())
        check("fullscreen: leaving it shows the top bar's identity block again",
              all(x.isVisible() for x in identity),
              [x.isVisible() for x in identity])
        check("fullscreen: the sidebar is back at its width",
              win.body_split.count() == 2
              and win.body_split.widget(0) is win.sidebar
              and win.body_split.sizes()[0] == width
              and win.body_split.isCollapsible(0)
              and not win.body_split.isCollapsible(1)
              and win.ws_rail.isHidden(),
              (win.body_split.sizes(), win.size(), width))

        win._toggle_sidebar()
        QTest.keyClick(win, Qt.Key.Key_F11)
        pump(50)
        check("fullscreen: a collapsed sidebar leaves the rail for the "
              "left edge", win.ws_rail.parent() is fs.left
              and fs.left.width() == WorkspaceRail.WIDTH
              and win.body_split.sizes()[0] == 0)
        check("fullscreen: the splitter handle on the left edge cannot be dragged",
              not win.body_split.handle(1).isEnabled())
        check("fullscreen: a save keeps the sidebar collapsed",
              win._session_payload()["ui"]["sidebar_collapsed"] is True)
        rest(0, 300, fullscreen.REVEAL_MS)
        check("fullscreen: the left edge shows the thin rail",
              fs.left.isVisible() and win.ws_rail.isVisible())
        win.showNormal()
        pump(50)
        check("fullscreen: leaving fullscreen another way puts the chrome "
              "back", not fs.active and win.top_bar.isVisible()
              and win._body_lay.indexOf(win.ws_rail) == 0
              and win.ws_rail.isVisible()
              and win.body_split.sizes()[0] == 0
              and win.body_split.handle(1).isEnabled())
        win._toggle_sidebar()
        check("fullscreen: the sidebar still reopens at its width",
              win.body_split.sizes()[0] == width, win.body_split.sizes())

        bar = win.top_bar
        check("fullscreen: the Options panel has a Fullscreen switch, off",
              bar.options_panel.isAncestorOf(bar.fullscreen_btn)
              and not bar.fullscreen_btn.isChecked())
        bar._open_options()
        bar.fullscreen_btn.click()
        pump(50)
        check("fullscreen: the Options switch enters fullscreen and closes "
              "the panel", fs.active and win.isFullScreen()
              and not bar.options_panel.isVisible()
              and bar.fullscreen_btn.isChecked(), win.windowState())
        QTest.keyClick(win, Qt.Key.Key_F11)
        pump(50)
        check("fullscreen: F11 leaving turns the switch off",
              not fs.active and not bar.fullscreen_btn.isChecked())
        QTest.keyClick(win, Qt.Key.Key_F11)
        pump(50)
        check("fullscreen: F11 entering turns the switch on",
              fs.active and bar.fullscreen_btn.isChecked())
        bar.fullscreen_btn.click()
        pump(50)
        check("fullscreen: the switch leaves fullscreen too",
              not fs.active and not win.isFullScreen()
              and win.top_bar.isVisible()
              and not bar.fullscreen_btn.isChecked(), win.windowState())

        tv = TerminalView(rows=6, cols=80)
        ctrl = Qt.KeyboardModifier.ControlModifier
        ev_t = QKeyEvent(QEvent.Type.ShortcutOverride, Qt.Key.Key_T, ctrl)
        ev_n = QKeyEvent(QEvent.Type.ShortcutOverride, Qt.Key.Key_N, ctrl)
        ev_t.ignore()
        ev_n.ignore()
        tv.event(ev_t)
        tv.event(ev_n)
        check("ctrl+t: a focused terminal leaves Ctrl+T to the window, "
              "keeps Ctrl+N", not ev_t.isAccepted() and ev_n.isAccepted())
        tv.deleteLater()
        win.close()
        pump(100)
    finally:
        fullscreen.QCursor = real_cursor
        shutil.rmtree(tmp, ignore_errors=True)


def test_fullscreen_from_maximized_skips_restore_size():
    """F11 out of fullscreen to a maximized window used to shrink it to
    its restore-down size for a frame, then maximize it: Qt's Windows
    plugin restores before it maximizes. F11 from maximized lends the
    window its maximized rect as the restore rect, and leaving fullscreen
    by any path hands the real one back. A normal window lends nothing.
    The placement calls themselves only act on the Windows platform."""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    from app.session_store import SessionStore
    from app.widgets import fullscreen
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)

    calls = []
    real = fullscreen._hold_restore_rect, fullscreen._put_restore_rect
    fullscreen._hold_restore_rect = lambda w: calls.append("hold") or "rect"
    fullscreen._put_restore_rect = lambda w, r: calls.append(("put", r))
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-fullscreen-max-"))
    try:
        win = create_main_window(SessionStore(path=tmp / "s.json"))
        win.showMaximized()
        pump(100)
        fs = win._fullscreen
        check("fullscreen-max: no window placement off the Windows platform",
              fullscreen._hwnd(win) == 0, app.platformName())
        QTest.keyClick(win, Qt.Key.Key_F11)
        pump(50)
        check("fullscreen-max: F11 from maximized lends the maximized rect",
              fs.active and calls == ["hold"], calls)
        QTest.keyClick(win, Qt.Key.Key_F11)
        pump(50)
        check("fullscreen-max: F11 again maximizes and hands the real "
              "restore rect back",
              not fs.active and win.isMaximized()
              and calls == ["hold", ("put", "rect")]
              and fs._restore_rect is None, (calls, win.windowState()))
        QTest.keyClick(win, Qt.Key.Key_F11)
        pump(50)
        win.showNormal()
        pump(50)
        check("fullscreen-max: leaving another way hands it back too",
              not fs.active and calls[-1] == ("put", "rect")
              and len(calls) == 4, calls)
        del calls[:]
        QTest.keyClick(win, Qt.Key.Key_F11)
        pump(50)
        QTest.keyClick(win, Qt.Key.Key_F11)
        pump(50)
        check("fullscreen-max: a normal window lends nothing",
              not fs.active and calls == [], calls)
        win.close()
        pump(100)
    finally:
        fullscreen._hold_restore_rect, fullscreen._put_restore_rect = real
        shutil.rmtree(tmp, ignore_errors=True)


def test_fullscreen_squares_window_edges():
    """Windows 11 drew a 1px border and rounded corners on the fullscreen
    window, and after F11 again on the maximized one too, so the wallpaper
    showed around it. Entering fullscreen squares the edges and leaving it
    by any path, from maximized or normal, hands them back to Windows
    after the window has its state again."""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    from app.session_store import SessionStore
    from app.widgets import fullscreen
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)

    calls = []
    real = fullscreen._square_edges
    fullscreen._square_edges = (
        lambda w, square: calls.append((square, w.windowState())))
    full = Qt.WindowState.WindowFullScreen
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-fullscreen-edges-"))
    try:
        win = create_main_window(SessionStore(path=tmp / "s.json"))
        win.showMaximized()
        pump(100)
        fs = win._fullscreen
        QTest.keyClick(win, Qt.Key.Key_F11)
        pump(50)
        check("fullscreen-edges: F11 squares the edges",
              fs.active and [c[0] for c in calls] == [True], calls)
        QTest.keyClick(win, Qt.Key.Key_F11)
        pump(50)
        check("fullscreen-edges: F11 again hands them back once maximized",
              not fs.active and [c[0] for c in calls] == [True, False]
              and not calls[-1][1] & full
              and calls[-1][1] & Qt.WindowState.WindowMaximized, calls)
        QTest.keyClick(win, Qt.Key.Key_F11)
        pump(50)
        win.showNormal()
        pump(50)
        check("fullscreen-edges: leaving another way hands them back too",
              not fs.active and [c[0] for c in calls[2:]] == [True, False],
              calls)
        del calls[:]
        QTest.keyClick(win, Qt.Key.Key_F11)
        pump(50)
        QTest.keyClick(win, Qt.Key.Key_F11)
        pump(50)
        check("fullscreen-edges: a normal window gets them back as normal",
              [c[0] for c in calls] == [True, False]
              and not calls[-1][1] & full, calls)
        fullscreen._square_edges = real
        real(win, True)
        real(win, False)
        check("fullscreen-edges: no DWM call off the Windows platform",
              fullscreen._hwnd(win) == 0, app.platformName())
        win.close()
        pump(100)
    finally:
        fullscreen._square_edges = real
        shutil.rmtree(tmp, ignore_errors=True)


def test_new_agent_full_terminal_box_hidden_for_ai():
    """The 'Full terminal' box is a forced, disabled tick for AI agents, so
    the dialog hides its row for them and shows it for shells and scripts."""
    from PySide6.QtWidgets import QApplication
    from app.process_worker import AgentKind
    from app.widgets.main_window import AddTerminalDialog

    QApplication.instance() or QApplication([])
    dlg = AddTerminalDialog("Agent 1", cwd=str(SCRATCH_CWD))
    row = dlg._form

    def shown() -> bool:
        return row.isRowVisible(dlg.pty_check)

    dlg.kind_combo.setCurrentIndex(dlg.kind_combo.findData(AgentKind.CLAUDE))
    check("full terminal box: hidden for Claude and still forced on",
          not shown() and dlg.pty_check.isChecked())
    ps = dlg.kind_combo.findData(AgentKind.POWERSHELL)
    dlg.kind_combo.setCurrentIndex(ps)
    check("full terminal box: shown for PowerShell", shown())
    dlg.kind_combo.setCurrentIndex(
        dlg.kind_combo.findData(AgentKind.PYTHON_SCRIPT))
    check("full terminal box: shown for a Python script", shown())
    for kind in (AgentKind.OPENAI, AgentKind.GEMINI, AgentKind.GROK):
        idx = dlg.kind_combo.findData(kind)
        if idx < 0:
            continue
        dlg.kind_combo.setCurrentIndex(idx)
        check(f"full terminal box: hidden for {kind.name}", not shown())
    dlg.deleteLater()


def test_ctrl_tab_cycles_agents():
    """Ctrl+Tab focuses the next agent of the active workspace: left to
    right along a row, then the next row down from its left end, and back
    to the first after the last. Ctrl+Shift+Tab cycles workspaces top to
    bottom. A focused terminal lets both through, a maximized agent hands
    the maximize on, and Options > Help lists every window shortcut."""
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QKeyEvent, QShortcut
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QMessageBox

    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from app.widgets import shortcuts_help
    from app.widgets.terminal_view import TerminalView
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)

    ctrl = Qt.KeyboardModifier.ControlModifier
    shift = Qt.KeyboardModifier.ShiftModifier
    tv = TerminalView(rows=6, cols=80)
    for key, mods, name in ((Qt.Key.Key_Tab, ctrl, "Ctrl+Tab"),
                            (Qt.Key.Key_Backtab, ctrl | shift,
                             "Ctrl+Shift+Tab")):
        ev = QKeyEvent(QEvent.Type.ShortcutOverride, key, mods)
        ev.ignore()
        tv.event(ev)
        check(f"ctrl+tab: a focused terminal leaves {name} to the window",
              not ev.isAccepted())
    for key, mods in ((Qt.Key.Key_Tab, Qt.KeyboardModifier.NoModifier),
                      (Qt.Key.Key_Backtab, shift)):
        ev = QKeyEvent(QEvent.Type.ShortcutOverride, key, mods)
        ev.ignore()
        tv.event(ev)
        check(f"ctrl+tab: plain {key.name} still goes to the terminal",
              ev.isAccepted())
    tv.deleteLater()

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-ctrl-tab-"))
    try:
        win = create_main_window(SessionStore(path=tmp / "s.json"))
        win.resize(1200, 700)
        win.show()
        pump(100)
        mgr = win.manager
        ws = mgr.workspaces[0]
        mgr.set_active(ws.id)
        page = win._pages[ws.id]
        while len(page.cards) < 5:   # a fresh window may start with one
            mgr.add_terminal(ws.id, build_spec(AgentKind.CMD, "T",
                                               cwd=SCRATCH_CWD),
                             autostart=False)
        pump(50)
        cards = list(page.cards)

        keys = {s.key().toString(): s for s in win.findChildren(QShortcut)}
        check("ctrl+tab: Ctrl+Tab and Ctrl+Shift+Tab are window shortcuts",
              {"Ctrl+Tab", "Ctrl+Shift+Tab"} <= set(keys), sorted(keys))

        win._focused_card = None
        seen = []
        for _ in range(6):
            keys["Ctrl+Tab"].activated.emit()
            pump(10)
            seen.append(win._focused_card)
        cells = [page.grid.getItemPosition(page.grid.indexOf(c))[:2]
                 for c in cards]
        check("ctrl+tab: five agents tile as 3 on top, 2 below",
              [r for r, _ in cells] == [0, 0, 0, 1, 1], cells)
        check("ctrl+tab: the first press lands on the top-left agent, then "
              "left to right, the next row, and wraps to the first",
              seen == cards + cards[:1],
              [cards.index(c) if c in cards else c for c in seen])
        check("ctrl+tab: only the stepped-to card shows as focused",
              [c.property("focused") is True for c in cards]
              == [True] + [False] * 4)

        # real key presses, through Qt's shortcut map
        win._set_focused_card(cards[1])
        QTest.keyClick(win, Qt.Key.Key_Tab, ctrl)
        pump(20)
        check("ctrl+tab: the real key press steps to the next agent",
              win._focused_card is cards[2])

        # Ctrl+Shift+Tab cycles workspaces top to bottom and wraps to the top
        ws2 = mgr.create_workspace("Workspace 2")
        ws3 = mgr.create_workspace("Workspace 3")
        pump(20)
        ws_ids = [w.id for w in mgr.workspaces]
        check("ctrl+shift+tab: three workspaces exist in order",
              ws_ids == [ws.id, ws2.id, ws3.id], ws_ids)
        mgr.set_active(ws.id)
        pump(10)
        seen_ws = []
        for _ in range(3):
            QTest.keyClick(win, Qt.Key.Key_Backtab, ctrl | shift)
            pump(20)
            seen_ws.append(mgr.active_id)
        check("ctrl+shift+tab: cycles workspaces top to bottom and wraps",
              seen_ws == [ws2.id, ws3.id, ws.id], seen_ws)

        page.maximize_card(cards[1])
        pump(20)
        keys["Ctrl+Tab"].activated.emit()
        pump(20)
        check("ctrl+tab: with an agent maximized, the next one is "
              "maximized instead",
              page._solo_card is cards[2] and cards[2].isVisible()
              and not cards[1].isVisible()
              and win._focused_card is cards[2])
        page.restore_tiling()
        pump(20)

        # maximized from its own button, focus left on a hidden card: the
        # step counts from the card on screen
        win._set_focused_card(cards[0])
        page.maximize_card(cards[2])
        pump(20)
        keys["Ctrl+Tab"].activated.emit()
        pump(20)
        check("ctrl+tab: with focus on a hidden card, the step counts from "
              "the maximized one", page._solo_card is cards[3],
              cards.index(page._solo_card) if page._solo_card else None)
        page.restore_tiling()
        pump(20)

        # exact keys, not substrings: "Ctrl+T" hides inside "Ctrl+Tab"
        documented = {part for k, _ in shortcuts_help.WINDOW_ROWS
                      for part in k.split(" or ")}
        missing = [k for k in keys if k not in documented]
        check("shortcuts help: every window shortcut is listed", not missing,
              missing)
        win.top_bar.shortcuts_btn.click()
        pump(50)
        boxes = win.findChildren(QMessageBox, "ShortcutsHelp")
        check("shortcuts help: Options > Help opens the list",
              len(boxes) == 1 and boxes[0].isVisible()
              and "Ctrl+Tab" in boxes[0].text())
        win.top_bar.shortcuts_btn.click()
        pump(50)
        check("shortcuts help: a second click closes the list",
              not [b for b in win.findChildren(QMessageBox, "ShortcutsHelp")
                   if b.isVisible()])
        win.top_bar.shortcuts_btn.click()
        pump(50)
        for b in win.findChildren(QMessageBox, "ShortcutsHelp"):
            b.done(0)     # OK: hidden now, deleted only later
        win.top_bar.shortcuts_btn.click()
        pump(50)
        shown = [b for b in win.findChildren(QMessageBox, "ShortcutsHelp")
                 if b.isVisible()]
        check("shortcuts help: a click right after OK opens it again",
              len(shown) == 1, len(shown))
        for box in win.findChildren(QMessageBox, "ShortcutsHelp"):
            box.close()
        win.close()
        pump(100)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_windows_close_from_their_button_and_esc():
    """The button that opened a window could only bring it forward, and Esc
    did nothing in the event log and the agent map: closing one meant a trip
    to its X. The Layout palette and the log's scope list closed on a second
    press and opened again, since Qt replayed the press to the button."""
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QMouseEvent, QShortcut
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QMessageBox
    from app.session_store import SessionStore
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-window-toggle-"))
    win = create_main_window(SessionStore(path=tmp / "session.json"))

    def esc():
        target = QApplication.activePopupWidget() or \
            QApplication.activeWindow()
        QTest.keyClick(target.focusWidget() or target, Qt.Key.Key_Escape)
        pump(30)

    def press_anchor(popup, anchor):
        """The press Qt's popup grab hands the popup (QTest skips it)."""
        g = anchor.mapToGlobal(anchor.rect().center())
        QApplication.sendEvent(popup, QMouseEvent(
            QEvent.Type.MouseButtonPress, QPointF(popup.mapFromGlobal(g)),
            QPointF(g), Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier))
        return popup.testAttribute(Qt.WidgetAttribute.WA_NoMouseReplay)

    try:
        win.show()
        a = win.manager.create_workspace("one", str(tmp))
        b = win.manager.create_workspace("two", str(tmp))
        pump(100)
        page_a, page_b = win._pages[a.id], win._pages[b.id]

        # --- the event log
        log_btn = win.top_bar.log_btn
        log_btn.click()
        pump(30)
        log = win._event_log_window
        check("toggle: Log opens the event log", log.isVisible())
        log_btn.click()
        pump(30)
        check("toggle: Log again closes it", not log.isVisible())
        log_btn.click()
        pump(30)
        check("toggle: a third click opens the same window",
              win._event_log_window is log and log.isVisible())
        esc()
        check("esc: closes the event log", not log.isVisible())
        log_btn.click()
        pump(30)
        log.search.setFocus()
        log.search.setText("abc")
        esc()
        check("esc: a typed search is cleared first",
              log.isVisible() and log.search.text() == "")
        log.scope_btn.click()
        pump(30)
        esc()
        check("esc: with the scope list open closes only the list",
              log.isVisible() and not log.scope.isVisible())
        log.scope_btn.click()
        pump(30)
        check("toggle: a press on the scope button closes its list for good",
              press_anchor(log.scope, log.scope_btn))
        log.scope.close()
        log.showMinimized()
        pump(30)
        log_btn.click()
        pump(30)
        check("toggle: Log brings a minimized log back",
              log.isVisible() and not log.isMinimized())
        QTest.keyClick(log, Qt.Key.Key_L, Qt.KeyboardModifier.ControlModifier
                       | Qt.KeyboardModifier.ShiftModifier)
        pump(30)
        check("toggle: Ctrl+Shift+L closes the log from inside it",
              not log.isVisible())
        main_key = [s for s in win.findChildren(
            QShortcut, options=Qt.FindChildOption.FindDirectChildrenOnly)
            if s.key().toString() == "Ctrl+Shift+L"]
        check("toggle: a held Ctrl+Shift+L does not flap the log",
              len(main_key) == 1 and not main_key[0].autoRepeat())

        # --- the agent map
        page_a.map_btn.click()
        pump(30)
        amap = win._map_window
        page_b.map_btn.click()
        pump(30)
        check("toggle: another workspace's Map switches the open map",
              amap.isVisible() and amap.workspace_id() == b.id)
        page_b.map_btn.click()
        pump(30)
        check("toggle: the same Map button closes it", not amap.isVisible())
        page_b.map_btn.click()
        pump(30)
        esc()
        check("esc: closes the agent map", not amap.isVisible())

        # --- the lanes explainer
        def explainers():
            return [x for x in win.findChildren(QMessageBox, "LanesExplainer")
                    if x.isVisible()]
        page_a.lanes_help_btn.click()
        pump(30)
        check("toggle: ? opens the lanes explainer", len(explainers()) == 1)
        page_a.lanes_help_btn.click()
        pump(30)
        check("toggle: ? again closes it", not explainers())

        # --- accounts, and the token history inside it
        win.top_bar.accounts_btn.click()
        pump(30)
        dlg = win._accounts_dialog
        check("toggle: Manage opens the accounts", dlg.isVisible())
        dlg._history_reader = lambda *_a, **_k: None
        dlg.open_history("claude")
        hist = dlg._history
        dlg.open_history("openai")
        check("toggle: another provider switches the token history",
              hist.isVisible() and hist.provider == "openai")
        dlg.open_history("openai")
        check("toggle: the same provider closes it",
              not shiboken_visible(hist))
        win.open_accounts()
        check("toggle: a usage pill's menu never closes the accounts",
              dlg.isVisible())
        win.top_bar.accounts_btn.click()
        check("toggle: Manage again closes them", not shiboken_visible(dlg))
        pump(30)

        # --- the Layout palette
        page = win.stack.currentWidget()
        page.grid_button.click()
        pump(30)
        popup = QApplication.activePopupWidget()
        check("toggle: a press on Layout closes its palette for good",
              popup is not None and press_anchor(popup, page.grid_button))
        if popup is not None and shiboken_visible(popup):
            popup.close()
        pump(30)

        # --- the one notice whose buttons gave Esc nothing to press
        win._show_lane_kept("A", {"root": str(tmp), "branch": "hive/a"},
                            None, "test")
        pump(30)
        check("esc: the lane kept notice opens", len(win._lane_boxes) == 1)
        esc()
        check("esc: closes the lane kept notice", not win._lane_boxes)
    finally:
        win.close()
        pump(100)
        shutil.rmtree(tmp, ignore_errors=True)


def test_held_esc_is_one_tap():
    """A held Esc closed the event log and its repeats then went to the
    terminal behind it, interrupting the agent. Two dialogs on top of each
    other both closed."""
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QKeyEvent
    from PySide6.QtWidgets import QApplication, QDialog
    from app import esc_hold
    from app.widgets.terminal_view import TerminalView

    app = QApplication.instance() or QApplication([])
    esc_hold.install(app)
    esc_hold.install(app)
    flt = app.findChildren(esc_hold.EscHoldFilter)
    check("held esc: the filter goes on once", len(flt) == 1)
    flt = flt[0]

    def send(target, repeat=False, kind=QEvent.Type.KeyPress):
        ev = QKeyEvent(kind, Qt.Key.Key_Escape,
                       Qt.KeyboardModifier.NoModifier,
                       "" if kind == QEvent.Type.ShortcutOverride else "\x1b",
                       repeat)
        ev.ignore()
        QApplication.sendEvent(target, ev)
        return ev

    view = TerminalView()
    sent = []
    view.keyInput.connect(sent.append)
    under, over = QDialog(), QDialog()
    real_down, down = esc_hold._esc_down, [False]
    esc_hold._esc_down = lambda: down[0]
    try:
        view.show()
        under.show()
        over.show()
        pump(30)
        send(over)
        for _ in range(5):
            send(under, repeat=True)
        check("held esc: closes the dialog in front, not the next one",
              not over.isVisible() and under.isVisible())
        for _ in range(5):
            send(view, repeat=True)
        check("held esc: its repeats never reach the agent", sent == [], sent)
        check("held esc: a repeat can't fire an Esc shortcut either",
              send(view, True, QEvent.Type.ShortcutOverride).isAccepted())
        send(view)
        send(view, kind=QEvent.Type.KeyRelease)
        send(view)
        check("held esc: every tap still reaches the agent",
              sent == ["\x1b", "\x1b"], sent)

        # the first press closed a window Qt never saw (the folder picker):
        # its first repeat looks like a new press
        sent.clear()
        down[0] = True
        QApplication.sendEvent(view, QEvent(QEvent.Type.WindowActivate))
        send(view)
        send(view, repeat=True)
        pump(60)
        send(view)
        check("held esc: a hold that began in another window is dropped "
              "until the key is up", sent == [], sent)
        down[0] = False
        pump(60)
        send(view)
        check("held esc: the next tap counts again", sent == ["\x1b"], sent)
    finally:
        esc_hold._esc_down = real_down
        flt._set_foreign(False)
        for w in (view, under, over):
            w.close()
            w.deleteLater()
        pump(30)


def shiboken_visible(widget) -> bool:
    """isVisible() of a widget that may already be deleted."""
    import shiboken6
    return shiboken6.isValid(widget) and widget.isVisible()


def test_new_agent_spawns_at_card_size():
    """A new agent spawned at the worker's default 100x30, not at its card's
    size. add_terminal starts it in the same call stack as the retile, while
    the card's resize still sat in TerminalView's 120 ms debounce. Measured
    with a stub worker: cards that settled at 56x93 and 56x61 spawned at
    30x100, so the child drew its first frame at the wrong width, and a
    conversation resumed from the New Agent dialog wrapped its whole dump
    at 100 columns. _on_terminal_added now lays the page out and flushes the
    card's size before add_terminal starts the agent."""
    from PySide6.QtWidgets import QApplication

    from app import pty_worker
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from app.widgets.terminal_view import TerminalView
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)

    # the size each worker is spawned at; nothing is launched
    spawned = {}
    flushes = []
    orig_start = pty_worker.PtyWorker.start
    orig_flush = TerminalView.flush_resize

    def flush(view):
        flushes.append(view)
        orig_flush(view)

    pty_worker.PtyWorker.start = (
        lambda w: spawned.setdefault(w.spec.name, (w.rows, w.cols)))
    TerminalView.flush_resize = flush
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-spawn-size-"))
    try:
        win = create_main_window(SessionStore(path=tmp / "s.json"))
        mgr = win.manager

        def add(ws_id, name):
            agent = mgr.add_terminal(ws_id, build_spec(
                AgentKind.POWERSHELL, name, cwd=SCRATCH_CWD, pty=True))
            return win._pages[ws_id].card_for(agent.id)

        def settled(card):
            return (card.terminal.screen.lines, card.terminal.screen.columns)

        # the first run adds its agent before show(), and so may anything
        # else: no geometry to flush, and settle_layout sizes them at launch
        first = mgr.workspaces[0]
        add(first.id, "Early")
        check("spawn size: an agent added before the window is shown "
              "spawns without a flush or an error",
              "Early" in spawned and not flushes, (spawned, len(flushes)))

        win.resize(1200, 700)
        win.show()
        pump(200)

        card = add(first.id, "Visible")
        pump(400)
        check("spawn size: a card added to the visible page spawns at its "
              "settled size", spawned.get("Visible") == settled(card),
              (spawned.get("Visible"), settled(card)))

        # the first card of an empty page also shows the page's grid
        empty = mgr.create_workspace("Empty", SCRATCH_CWD)
        mgr.set_active(empty.id)
        pump(200)
        card = add(empty.id, "Lone")
        pump(400)
        check("spawn size: the first card on an empty visible page spawns "
              "at its settled size", spawned.get("Lone") == settled(card),
              (spawned.get("Lone"), settled(card)))

        hidden = mgr.create_workspace("Hidden", SCRATCH_CWD)
        pump(200)
        card = add(hidden.id, "Hidden1")
        pump(400)
        check("spawn size: a card added to a hidden page spawns at its "
              "settled size", spawned.get("Hidden1") == settled(card),
              (spawned.get("Hidden1"), settled(card)))
        # a second card retiles the first; opening the page then lays it
        # out for real, and the new card keeps the size it spawned at
        card = add(hidden.id, "Hidden2")
        mgr.set_active(hidden.id)
        pump(400)
        check("spawn size: ...and one added beside it keeps its spawn size "
              "once the page is opened", spawned.get("Hidden2") == settled(card)
              and card.agent.worker.cols == settled(card)[1],
              (spawned.get("Hidden2"), settled(card)))
        check("spawn size: no new card spawned at the worker default",
              all(size != (pty_worker.DEFAULT_ROWS, pty_worker.DEFAULT_COLS)
                  for name, size in spawned.items() if name != "Early"),
              spawned)
        win.close()
        pump(100)
    finally:
        pty_worker.PtyWorker.start = orig_start
        TerminalView.flush_resize = orig_flush
        shutil.rmtree(tmp, ignore_errors=True)


def test_menus_and_combos_open_instantly():
    """Qt fades a QMenu in and scrolls a QComboBox list down for about 140 ms
    unless the process-wide effect flags are off. setup_application turns
    them off, so a dropdown shows complete on its first frame."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    from main import setup_application

    app = QApplication.instance() or QApplication([])
    for effect in (Qt.UIEffect.UI_AnimateMenu, Qt.UIEffect.UI_FadeMenu,
                   Qt.UIEffect.UI_AnimateCombo):
        QApplication.setEffectEnabled(effect, True)
    setup_application(app)
    for name in ("UI_AnimateMenu", "UI_FadeMenu", "UI_AnimateCombo"):
        check(f"instant popups: {name} is off after setup",
              not QApplication.isEffectEnabled(getattr(Qt.UIEffect, name)))
