"""Saved prompts (app/saved_prompts.py, app/widgets/saved_prompts.py): the
stored rows, a shortcut into the selected agent, one prompt to several agents
at once, and never into a draft or an open question. Stubbed workers."""

import json
import shutil
import tempfile
from pathlib import Path

from .harness import SHOTS, check, pump
from .window import _sched_rules_window


def _keys(win) -> dict:
    from PySide6.QtGui import QShortcut
    return {s.key().toString(): s for s in win.findChildren(QShortcut)
            if s.isEnabled()}


def _typed(agent) -> list:
    return [w for w in agent.worker.writes if w != "\r"]


def test_saved_prompt_rows():
    """One bad row never costs the others, and no prompt can hold a key the
    window, the terminal or another prompt uses."""
    from app import saved_prompts as sp
    from app.widgets.saved_prompts import window_keys

    rows, bad = sp.clean([
        {"id": "a", "name": "Review", "text": "Review it", "key": "Ctrl+Shift+1"},
        {"id": "a", "name": 7, "text": "same id", "key": "Ctrl+Shift+1"},
        {"id": "c", "text": "window key", "key": "Ctrl+Shift+T"},
        {"id": "d", "text": "  "}, "junk", {"text": 4}], window_keys())
    check("saved prompts: bad rows are dropped and counted, good ones kept",
          [r["text"] for r in rows] == ["Review it", "same id", "window key"]
          and bad == 3, (rows, bad))
    check("saved prompts: a doubled or taken key goes, the prompt stays",
          [r["key"] for r in rows] == ["Ctrl+Shift+1", "", ""], rows)
    check("saved prompts: every row has its own id",
          len({r["id"] for r in rows}) == 3)
    check("saved prompts: no record is no error, a broken one is",
          sp.clean(None) == ([], 0) and sp.clean({"a": 1}) == ([], 1))
    offered = sp.free_keys(rows, rows[1]["id"], window_keys())
    check("saved prompts: only free keys are offered",
          "Ctrl+Shift+2" in offered and "Ctrl+Shift+1" not in offered
          and not set(offered) & window_keys()
          and not {"Ctrl+Shift+C", "Ctrl+Shift+V", "Ctrl+Shift+A",
                   "Ctrl+Shift+Z"} & set(offered), offered)
    check("saved prompts: without a name the first line stands in",
          sp.title(sp.new(text="\n  Run the tests\nand fix")) ==
          "Run the tests")


def test_saved_prompt_shortcut():
    """The shortcut types the prompt into the selected agent and submits it,
    from a focused terminal too. It never joins a draft, never answers an
    open approval, and a second press while it waits adds nothing."""
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QKeyEvent
    from PySide6.QtTest import QTest
    from app import saved_prompts as sp
    from app.process_worker import AgentKind

    f = _sched_rules_window("ai-hive-prompts-key-")
    win, prompts = f.win, f.win.saved_prompts
    tips = []
    prompts._tip = lambda card, text: tips.append(text)
    try:
        one, two = f.seated("One"), f.seated("Two")
        prompts.rows = [sp.new("Review", "Review my changes", "Ctrl+Shift+1")]
        prompts.changed()
        pid = prompts.rows[0]["id"]
        prompts.fire(pid)
        check("saved prompts: with no agent selected nothing is sent",
              not _typed(one) and not _typed(two)
              and "Click an agent first" in tips[-1], tips)

        card = win._card_for_agent(two.id)
        win._set_focused_card(card)
        override = QKeyEvent(
            QEvent.Type.ShortcutOverride, Qt.Key.Key_1,
            Qt.KeyboardModifier.ControlModifier
            | Qt.KeyboardModifier.ShiftModifier, "")
        override.ignore()
        card.terminal.event(override)
        check("saved prompts: a focused terminal leaves the key to the app",
              not override.isAccepted())
        two.current_task = "the task it has"
        win.activateWindow()
        pump(50)
        QTest.keyClick(win, Qt.Key.Key_1,
                       Qt.KeyboardModifier.ControlModifier
                       | Qt.KeyboardModifier.ShiftModifier)
        check("saved prompts: the shortcut types into the selected agent only",
              _typed(two) == ["Review my changes"] and not _typed(one),
              (_typed(one), _typed(two)))
        two._on_pty_output("", "Review my changes")
        pump(f.floor)
        check("saved prompts: ...submits it, and nothing is left queued",
              two.worker.writes == ["Review my changes", "\r"]
              and not two.scheduled_messages(), two.worker.writes)
        check("saved prompts: ...and the agent's task is not replaced",
              two.current_task == "the task it has")

        # a draft in the box
        card.terminal.feed(f.box + "half a thought")
        two.worker.writes.clear()
        prompts.fire(pid)
        prompts.fire(pid)
        check("saved prompts: a draft is never joined, and pressing again "
              "queues no second copy",
              not two.worker.writes and len(two.scheduled_messages()) == 1
              and "draft" in tips[-1], (two.worker.writes, tips))
        check("saved prompts: ...and the card says it waits and why",
              "waiting" in card.sched_mark.text()
              and "draft" in card.sched_mark.toolTip()
              and "Review" in card.sched_mark.toolTip(),
              (card.sched_mark.text(), card.sched_mark.toolTip()))
        card.terminal.feed(f.box)
        win._tick_schedules()
        check("saved prompts: ...it goes in by itself once the box is free",
              two.worker.writes == ["Review my changes"], two.worker.writes)

        # Codex: its box is not read by the schedule's own check
        codex = f.seated("Codex", kind=AgentKind.OPENAI,
                         screen="\x1b[2J\x1b[H› half a thought")
        codex._last_key_ts = codex.last_submit_at() + 1e9
        win._set_focused_card(win._card_for_agent(codex.id))
        prompts.fire(pid)
        check("saved prompts: a Codex draft holds it too",
              not codex.worker.writes and "draft" in tips[-1],
              (codex.worker.writes, tips[-1]))
        codex._last_key_ts = 0.0
        codex._title_waiting = True
        codex._emit_waiting()
        win._tick_schedules()
        check("saved prompts: an open approval is never answered with it",
              not codex.worker.writes
              and "asking" in codex.next_scheduled().held,
              codex.next_scheduled().held)
        codex._title_waiting = False
        codex._turn_waiting = True
        codex._emit_waiting()
        win._tick_schedules()
        check("saved prompts: ...a question in plain words can be",
              codex.worker.writes == ["Review my changes"],
              codex.worker.writes)

        # missed, then sent by hand while the draft is still there
        from app.widgets.main_window import ScheduleMessageDialog
        late = f.seated("Late", screen=f.box + "half a thought")
        win._set_focused_card(win._card_for_agent(late.id))
        prompts.fire(pid)
        msg = late.next_scheduled()
        late.mark_scheduled_missed(msg.id)
        later = ScheduleMessageDialog(late, parent=win)
        later._send_now(msg)
        win._tick_schedules()
        check("saved prompts: 'send now' on a missed one still spares a draft",
              not late.worker.writes and msg.is_pending(),
              (late.worker.writes, msg.state))
        win._card_for_agent(late.id).terminal.feed(f.box)
        win._tick_schedules()
        check("saved prompts: ...and sends it once the box is free",
              late.worker.writes == ["Review my changes"], late.worker.writes)
        later.reject()
        from app.scheduled_send import ScheduledMessage
        check("saved prompts: a stored one is still known as a saved prompt",
              ScheduledMessage.from_dict(msg.to_dict()).saved == "Review")

        # Grok's screen can't be read: typed now into the card on screen, or
        # refused, and never left in a queue
        grok = f.seated("Grok", kind=AgentKind.GROK, screen="ready")
        win._set_focused_card(win._card_for_agent(grok.id))
        grok._last_key_ts = grok.last_submit_at() + 1e9     # typed, erased
        prompts.fire(pid)
        check("saved prompts: the shortcut reaches a Grok card, also after a "
              "draft was erased", grok.worker.writes == ["Review my changes"],
              (grok.worker.writes, tips[-1]))
        prompts.fire(pid)
        check("saved prompts: ...and queues nothing when it can't go in",
              not grok.scheduled_messages() and "Not sent" in tips[-1], tips)
        grok._drop_pending_submits()
        grok.worker.writes.clear()
        view = win._card_for_agent(grok.id).terminal
        view.feed("\r\n".join(f"line {i}" for i in range(200)))
        view.scroll_by(20)
        prompts.fire(pid)
        check("saved prompts: ...nor while its prompt is scrolled out of "
              "sight", view.scroll_offset() > 0 and not grok.worker.writes
              and "Scroll down" in tips[-1], (view.scroll_offset(), tips[-1]))
        said = prompts.send(prompts.rows[0], [grok.id])
        check("saved prompts: a send to several agents never types into a "
              "screen that can't be read",
              not grok.worker.writes and not grok.scheduled_messages()
              and "shortcut" in said[grok.id], said)

        # the maximized card is the one the user sees
        f.win._pages[f.ws.id].maximize_card(win._card_for_agent(one.id))
        prompts.fire(pid)
        check("saved prompts: a maximized card gets it, not the focused one "
              "hidden behind it", _typed(one) == ["Review my changes"],
              _typed(one))

        one.worker.is_running = lambda: False
        tips.clear()
        before = list(one.worker.writes)
        one._drop_pending_submits()
        for m in one.scheduled_messages():
            one.cancel_scheduled(m.id)
        prompts.fire(pid)
        check("saved prompts: a stopped agent gets nothing and the user is "
              "told", one.worker.writes == before
              and not one.scheduled_messages() and "Start the agent" in tips[0],
              tips)
        prompts.rows = []
        prompts.changed()
        check("saved prompts: a deleted prompt's shortcut is gone",
              "Ctrl+Shift+1" not in _keys(win))
    finally:
        f.close()


def test_saved_prompt_window():
    """The window: a new prompt is kept as it is typed, and one Send reaches
    every ticked agent, in hidden workspaces too, once each."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QMessageBox
    from app.process_worker import AgentKind
    from app.widgets import saved_prompts as wsp
    from main import setup_application

    setup_application(QApplication.instance() or QApplication([]))
    f = _sched_rules_window("ai-hive-prompts-window-")
    win, prompts = f.win, f.win.saved_prompts
    saves = []
    win._schedule_save = lambda: saves.append(1)
    real_ask = QMessageBox.question
    try:
        a, b = f.seated("A"), f.seated("B")
        off = f.seated("Off")
        off.worker.is_running = lambda: False
        shell = f.seated("Shell", kind=AgentKind.POWERSHELL, screen=None)
        muse = f.seated("Muse", kind=AgentKind.MUSE, screen=None)
        far = f.seated("Far", workspace=f.other)
        win._set_focused_card(win._card_for_agent(a.id))
        opened = []
        real_exec = wsp.SavedPromptsDialog.exec
        wsp.SavedPromptsDialog.exec = lambda d: opened.append(d)
        try:
            win.top_bar.prompts_btn.click()
            _keys(win)["Ctrl+Shift+P"].activated.emit()
        finally:
            wsp.SavedPromptsDialog.exec = real_exec
        check("saved prompts: the bar button and Ctrl+Shift+P open the window",
              len(opened) == 2)

        dlg = wsp.SavedPromptsDialog(prompts, a.id, win)
        dlg.show()
        check("saved prompts: an empty list opens on a new prompt",
              dlg.list.count() == 1 and dlg.current() is not None
              and not dlg.send_btn.isEnabled())
        dlg.name.setText("Wrap up")
        dlg.name.textEdited.emit("Wrap up")
        dlg.text.setPlainText("Commit your work.\nThen stop.")
        dlg.key.setCurrentIndex(dlg.key.findData("Ctrl+Shift+2"))
        check("saved prompts: what is typed is kept and saved as it is typed",
              prompts.to_list()[0]["name"] == "Wrap up"
              and prompts.to_list()[0]["key"] == "Ctrl+Shift+2" and saves
              and "Ctrl+Shift+2" in _keys(win), prompts.to_list())
        items = {i.data(0, Qt.ItemDataRole.UserRole): i for i in dlg._items()}
        check("saved prompts: AI agents only, the selected one ticked",
              set(items) == {x.id for x in (a, b, off, muse, far)}
              and shell.id not in items and dlg.picked() == [a.id])
        items[a.id].parent().setCheckState(0, Qt.CheckState.Checked)
        check("saved prompts: a workspace's tick takes its agents, never a "
              "stopped or unreadable one", set(dlg.picked()) == {a.id, b.id}, dlg.picked())
        items[b.id].setCheckState(0, Qt.CheckState.Unchecked)
        check("saved prompts: ...and shows when only some of them are ticked",
              items[a.id].parent().checkState(0)
              == Qt.CheckState.PartiallyChecked)
        pump(50)
        dlg.grab().save(str(SHOTS / "saved_prompts.png"))
        items[b.id].setCheckState(0, Qt.CheckState.Checked)
        items[far.id].setCheckState(0, Qt.CheckState.Checked)
        check("saved prompts: the button says how many",
              dlg.send_btn.text() == "Send to 3 agents", dlg.send_btn.text())
        for x in (a, far):          # the layout above redrew the cards
            win._card_for_agent(x.id).terminal.feed(f.box)
        win._card_for_agent(b.id).terminal.feed(f.box + "my draft")
        dlg.send()
        body = "\x1b[200~Commit your work.\rThen stop.\x1b[201~"
        check("saved prompts: one Send reaches every ticked agent, hidden "
              "workspace included",
              _typed(a) == [body] and _typed(far) == [body]
              and not _typed(b), (_typed(a), _typed(far), _typed(b)))
        check("saved prompts: ...the window stays to say who waits, and a "
              "second click sends nothing",
              dlg.isVisible() and "B: It waits" in dlg.result.text()
              and "2 of 3" in dlg.result.text()
              and not dlg.send_btn.isEnabled(), dlg.result.text())
        items[far.id].setCheckState(0, Qt.CheckState.Checked)
        pump(f.floor)
        far._drop_pending_submits()
        for m in far.scheduled_messages():
            far.cancel_scheduled(m.id)
        dlg.send()
        check("saved prompts: the window closes when everyone took it",
              not dlg.isVisible(), dlg.result.text())

        dlg = wsp.SavedPromptsDialog(prompts, "", win)
        dlg.add()
        check("saved prompts: a second one isn't offered the first one's key",
              dlg.list.count() == 2
              and dlg.key.findData("Ctrl+Shift+2") < 0)
        dlg.reject()
        check("saved prompts: an empty prompt is not kept",
              [r["name"] for r in prompts.rows] == ["Wrap up"])
        dlg = wsp.SavedPromptsDialog(prompts, "", win)
        QMessageBox.question = lambda *_a, **_k: QMessageBox.StandardButton.No
        dlg.delete()
        kept = len(prompts.rows)
        QMessageBox.question = lambda *_a, **_k: QMessageBox.StandardButton.Yes
        dlg.delete()
        check("saved prompts: Delete asks first", kept == 1
              and not prompts.rows and dlg.list.count() == 0
              and not dlg.text.isEnabled())
        dlg.reject()
    finally:
        QMessageBox.question = real_ask
        f.close()


def test_saved_prompts_persist():
    """Prompts and their shortcuts come back after a restart."""
    from PySide6.QtWidgets import QApplication
    from app import saved_prompts as sp
    from app.session_store import SessionStore
    from main import create_main_window

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-prompts-save-"))
    path = tmp / "s.json"
    win = create_main_window(SessionStore(path=path))
    win.saved_prompts.rows = [
        sp.new("Tests", "Run the tests\nand fix what fails", "Ctrl+Shift+3"),
        sp.new("Only begun")]
    win.saved_prompts.changed()
    check("saved prompts: a change starts a save", win._save_timer.isActive())
    win.close()
    stored = json.loads(path.read_text(encoding="utf-8"))["ui"]
    check("saved prompts: they are in the session file, unfinished ones not",
          [r["name"] for r in stored["saved_prompts"]] == ["Tests"], stored)
    again = create_main_window(SessionStore(path=path))
    check("saved prompts: they come back with their shortcut",
          again.saved_prompts.rows == stored["saved_prompts"]
          and "Ctrl+Shift+3" in _keys(again), again.saved_prompts.rows)
    again.close()
    shutil.rmtree(tmp, ignore_errors=True)
