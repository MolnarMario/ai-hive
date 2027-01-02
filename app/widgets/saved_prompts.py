"""Saved prompts: the window that keeps them, their shortcuts, and sending one
to the selected agent or to several at once. The rows are app/saved_prompts.py.

ONLY THE USER SENDS. A prompt goes out on its shortcut or on the window's Send
button, never by itself, and no bridge op may send, add or change one.

HOW IT GOES IN. `send` queues the prompt on each agent as a scheduled message
that is due now, and the schedule tick types it (`MainWindow._deliver_scheduled`).
So it wakes a sleeping agent, goes in once, is retried while something holds
it, shows on the card where it can be cancelled, and is kept as missed after
SCHEDULE_GIVE_UP_S instead of being lost. `ScheduledMessage.saved` marks it, and
adds `hold`: a shortcut is pressed while the user works in that very card, so
a draft or an open approval is far likelier than when a timer fires.

WHOSE BOX CAN BE READ. Only Claude's and Codex's screens tell AI Hive that the
box is empty and that nothing is being asked (READABLE). A Gemini, Grok or Muse
agent may have an approval open that looks like a quiet prompt, and Enter would
answer it. Those get a prompt only from its shortcut, in the card the user has
in front of them, typed there and then or refused (`_type_seen`). It is never
queued for them and never part of a send to several agents.

Only AI agents get one. Several lines pasted into a shell would run.
"""

from __future__ import annotations

import time

from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (QDialog, QHBoxLayout, QLabel, QLineEdit,
                               QListWidget, QListWidgetItem, QMessageBox,
                               QPlainTextEdit, QPushButton, QToolTip,
                               QTreeWidget, QTreeWidgetItem, QVBoxLayout)

from .. import saved_prompts as sp
from ..coordination import sanitize_text
from ..perf_sections import perf_section
from ..process_worker import AI_KINDS
from ..providers import READABLE
from .ornaments import DropDownComboBox
from .shortcuts_help import WINDOW_ROWS

ID = Qt.ItemDataRole.UserRole


def window_keys() -> set:
    """Every key the window itself uses, from the list a smoke check keeps
    complete."""
    return {part for keys, _ in WINDOW_ROWS for part in keys.split(" or ")}


class SavedPrompts:
    """The user's prompts and their shortcuts, owned by the main window."""

    def __init__(self, win):
        self.win = win
        self.rows: list = []
        self._shortcuts: list = []

    # ------------------------------------------------------------- rows ---

    def restore(self, saved) -> None:
        self.rows, bad = sp.clean(saved, window_keys())
        if bad:
            self.win.store.audit(f"LOAD-SKIP {bad} saved prompt(s) unusable")
        self._bind()

    def to_list(self) -> list:
        """For the session file. A prompt without text is one the user has
        only begun."""
        return [dict(r) for r in self.rows if r["text"].strip()]

    def changed(self) -> None:
        self._bind()
        self.win._schedule_save()

    def _bind(self) -> None:
        for shortcut in self._shortcuts:
            shortcut.setEnabled(False)      # deleteLater leaves it live
            shortcut.deleteLater()
        self._shortcuts = []
        for row in self.rows:
            if not row["key"] or not row["text"].strip():
                continue
            shortcut = QShortcut(QKeySequence(row["key"]), self.win)
            # a held key would send it again and again
            shortcut.setAutoRepeat(False)
            shortcut.activated.connect(
                lambda pid=row["id"]: self.fire(pid))
            self._shortcuts.append(shortcut)

    # ---------------------------------------------------------- sending ---

    def selected_card(self):
        """The card the user is looking at: the maximized one, else the
        focused one, in the workspace on screen."""
        page = self.win._pages.get(self.win.manager.active_id)
        if page is None:
            return None
        card = page._solo_card or self.win._focused_card
        return card if card in page.cards else None

    def fire(self, pid: str) -> None:
        """A prompt's shortcut: into the selected agent, at once."""
        row = next((r for r in self.rows if r["id"] == pid), None)
        if row is None:
            return
        card = self.selected_card()
        if card is None:
            self._tip(None, "Click an agent first, then press the shortcut.")
            return
        agent = card.agent
        why = self.refusal(agent)
        if not why:
            why = (self.send(row, [agent.id]).get(agent.id, "")
                   if agent.spec.provider in READABLE
                   else self._type_seen(agent, card, row))
        if why:
            self._tip(card, f"“{sp.title(row)}”: {why}")

    def _tip(self, card, text: str) -> None:
        at = card if card is not None else self.win
        QToolTip.showText(at.mapToGlobal(QPoint(at.width() // 3, 40)), text,
                          at)

    @staticmethod
    def refusal(agent) -> str:
        """Why `agent` can't be sent a prompt at all, or ""."""
        if agent.spec.kind not in AI_KINDS or not agent.is_pty:
            return "Saved prompts go to AI agents only."
        if agent.is_limit_blocked():
            return "Not sent. Its usage limit is reached."
        if not (agent.is_running() or agent.is_asleep()
                or agent.start_coming()):
            return "Not sent. Start the agent first."
        return ""

    @classmethod
    def window_refusal(cls, agent) -> str:
        """The same for the window, where the user does not see the card."""
        return cls.refusal(agent) or (
            "" if agent.spec.provider in READABLE else
            "Not sent. AI Hive can't tell whether this agent is asking you "
            "something. Click its card and press the prompt's shortcut.")

    def _type_seen(self, agent, card, row: dict) -> str:
        """Type `row` into the card on screen now, or say why not."""
        if agent.is_asleep() or not agent.prompt_ready():
            return "Not sent. Wait until the agent is up."
        if card.terminal.scroll_offset() > 0:
            # its live prompt, and whatever it asks there, is out of sight
            return "Not sent. Scroll down to its prompt first."
        if agent.is_waiting() and not agent.only_asks_in_words():
            return "Not sent. Answer its question first."
        if card.has_draft() or agent.typed_text_left():
            return "Not sent. Send or clear the text in its input box first."
        text = sanitize_text(row["text"]).strip()

        def done(ok: bool) -> None:
            if self.win.event_hub is not None:
                self.win.event_hub.scheduled(
                    agent, ok, text, "" if ok else "its Enter could not go in",
                    saved=True)
        if not agent.nudge(text, done):
            return "Not sent. Another message is still going in."
        self.win._schedule_audit(f"SAVED-PROMPT to={agent.spec.name}")
        return ""

    def send(self, row: dict, agent_ids) -> dict:
        """Send `row` to each agent. Returns what the user should know,
        {agent id: text}: why one was refused, or what its prompt waits
        for. An agent that took it is not in there."""
        said, sent = {}, []
        text = sanitize_text(row["text"]).strip()
        by_id = {a.id: a for a in self.win.manager.all_agents()}
        for aid in agent_ids:
            agent = by_id.get(aid)
            if agent is None:
                said[aid] = "Not sent. It was closed."
                continue
            why = self.window_refusal(agent)
            if why:
                said[aid] = why
                continue
            if any(m.saved and m.text == text
                   for m in agent.pending_scheduled()):
                # pressed again because nothing seemed to happen
                said[aid] = self._waits(agent) or "It is already going in."
                continue
            msg = agent.schedule_message(text, time.time())
            if msg is None:
                said[aid] = ("Not sent. Too many messages already wait for "
                             "it.")
                continue
            msg.saved = sp.title(row)
            sent.append(agent)
        if sent:
            self.win._schedule_audit(
                "SAVED-PROMPT to=" + ",".join(a.spec.name for a in sent))
            self.win._tick_schedules()
            self.win._sync_schedule_timer()
        for agent in sent:
            why = self._waits(agent)
            if why:
                said[agent.id] = why
        return said

    def _waits(self, agent) -> str:
        """What keeps its queued prompt out, for the user, or ""."""
        msg = next((m for m in agent.pending_scheduled()
                    if m.saved and not m.in_flight), None)
        if msg is None:
            return ""
        if agent.is_asleep() or not agent.prompt_ready():
            return "It goes in once the agent is up."
        if agent.submit_in_flight():
            return ""       # right behind the message going in now
        why = self.win._message_hold(agent, msg)
        return f"It waits, because {why}." if why else ""

    def hold(self, agent) -> str:
        """What keeps a saved prompt out beyond MainWindow._schedule_hold,
        in its words. A question asked in plain words is no hold: the prompt
        may be the answer."""
        if agent.is_waiting() and not agent.only_asks_in_words():
            return "it is asking you something"
        # Claude's box was read already (_schedule_hold)
        if (agent.spec.provider != "claude"
                and self.win.event_waits._draft(agent)):
            return "there may be a draft in its input box"
        return ""

    # ----------------------------------------------------------- window ---

    def open(self) -> None:
        card = self.selected_card()
        dialog = SavedPromptsDialog(
            self, card.agent.id if card is not None else "", self.win)
        dialog.exec()
        dialog.deleteLater()


class SavedPromptsDialog(QDialog):
    """Left the prompts, right the selected one and who gets it. What is
    typed is kept as it is typed, so there is no Save and closing loses
    nothing."""

    @perf_section("dialog")
    def __init__(self, prompts: SavedPrompts, agent_id: str = "",
                 parent=None):
        super().__init__(parent)
        self.prompts = prompts
        self._loading = False
        self.setWindowTitle("Saved prompts")
        self.setObjectName("SavedPrompts")
        self.resize(780, 560)
        root = QHBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(14)

        left = QVBoxLayout()
        left.setSpacing(8)
        self.list = QListWidget(self)
        self.list.setObjectName("SavedPromptList")
        self.list.setAccessibleName("Saved prompts")
        self.list.setFixedWidth(240)
        left.addWidget(self.list, 1)
        row = QHBoxLayout()
        self.new_btn = QPushButton("+ New", self)
        self.delete_btn = QPushButton("Delete", self)
        row.addWidget(self.new_btn)
        row.addWidget(self.delete_btn)
        row.addStretch(1)
        left.addLayout(row)
        root.addLayout(left)

        right = QVBoxLayout()
        right.setSpacing(6)
        right.addWidget(QLabel("Name", self))
        self.name = QLineEdit(self)
        self.name.setMaxLength(sp.NAME_MAX)
        self.name.setPlaceholderText("Optional, such as Review my changes")
        self.name.setAccessibleName("Name")
        right.addWidget(self.name)
        right.addWidget(QLabel("Message", self))
        self.text = QPlainTextEdit(self)
        self.text.setPlaceholderText("What to send, word for word")
        self.text.setAccessibleName("Message")
        self.text.setTabChangesFocus(True)
        right.addWidget(self.text, 3)
        keys = QHBoxLayout()
        keys.addWidget(QLabel("Shortcut", self))
        self.key = DropDownComboBox(self)
        self.key.setAccessibleName("Shortcut")
        keys.addWidget(self.key)
        note = QLabel("Sends it to the selected agent at once", self)
        note.setObjectName("SavedPromptNote")
        keys.addWidget(note)
        keys.addStretch(1)
        right.addLayout(keys)
        right.addSpacing(6)
        right.addWidget(QLabel("Send to", self))
        self.targets = QTreeWidget(self)
        self.targets.setObjectName("SavedPromptTargets")
        self.targets.setAccessibleName("Send to")
        self.targets.setHeaderHidden(True)
        right.addWidget(self.targets, 3)
        self.result = QLabel("", self)
        self.result.setObjectName("SavedPromptNote")
        self.result.setTextFormat(Qt.TextFormat.PlainText)
        self.result.setWordWrap(True)
        self.result.hide()
        right.addWidget(self.result)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.close_btn = QPushButton("Close", self)
        self.send_btn = QPushButton("Send", self)
        buttons.addWidget(self.close_btn)
        buttons.addWidget(self.send_btn)
        right.addLayout(buttons)
        root.addLayout(right, 1)
        # Enter in the name field must send nothing
        for btn in (self.new_btn, self.delete_btn, self.close_btn,
                    self.send_btn):
            btn.setAutoDefault(False)

        self._fill_targets(agent_id)
        for r in prompts.rows:
            self._add_item(r)
        self.list.currentRowChanged.connect(lambda _i: self._load())
        self.name.textEdited.connect(lambda _t: self._edited())
        self.text.textChanged.connect(self._edited)
        self.key.currentIndexChanged.connect(lambda _i: self._edited())
        self.targets.itemChanged.connect(self._on_ticked)
        self.new_btn.clicked.connect(lambda _on=False: self.add())
        self.delete_btn.clicked.connect(lambda _on=False: self.delete())
        self.close_btn.clicked.connect(self.accept)
        self.send_btn.clicked.connect(lambda _on=False: self.send())
        if prompts.rows:
            self.list.setCurrentRow(0)
            self.list.setFocus()
        else:
            self.add()

    # ---------------------------------------------------------- prompts ---

    def current(self) -> dict | None:
        item = self.list.currentItem()
        pid = item.data(ID) if item is not None else None
        return next((r for r in self.prompts.rows if r["id"] == pid), None)

    def _add_item(self, row: dict) -> QListWidgetItem:
        item = QListWidgetItem(self.list)
        item.setData(ID, row["id"])
        self._label(item, row)
        return item

    @staticmethod
    def _label(item, row: dict) -> None:
        item.setText(sp.title(row) + (f"\n{row['key']}" if row["key"]
                                      else ""))

    def add(self) -> None:
        row = next((r for r in self.prompts.rows
                    if not r["text"].strip() and not r["name"].strip()), None)
        if row is None:
            row = sp.new()
            self.prompts.rows.append(row)
            self._add_item(row)
        self.list.setCurrentRow(self.prompts.rows.index(row))
        self.name.setFocus()

    def delete(self) -> None:
        row = self.current()
        if row is None:
            return
        if row["text"].strip() and QMessageBox.question(
                self, "Delete saved prompt",
                f"Delete “{sp.title(row)}”?") \
                != QMessageBox.StandardButton.Yes:
            return
        at = self.prompts.rows.index(row)
        self.prompts.rows.remove(row)
        self.list.takeItem(at)
        self.prompts.changed()
        self._load()

    def _load(self) -> None:
        """Show the selected prompt."""
        row = self.current()
        self._loading = True
        self.name.setText(row["name"] if row else "")
        self.text.setPlainText(row["text"] if row else "")
        self.key.clear()
        self.key.addItem("None", "")
        if row:
            for key in sp.free_keys(self.prompts.rows, row["id"],
                                    window_keys()):
                self.key.addItem(key, key)
            self.key.setCurrentIndex(max(self.key.findData(row["key"]), 0))
        self._loading = False
        for w in (self.name, self.text, self.key, self.delete_btn):
            w.setEnabled(row is not None)
        self.result.hide()
        self._sync()

    def _edited(self) -> None:
        row = self.current()
        if self._loading or row is None:
            return
        row["name"] = sanitize_text(self.name.text())
        row["text"] = sanitize_text(self.text.toPlainText())
        row["key"] = self.key.currentData() or ""
        self._label(self.list.currentItem(), row)
        self.prompts.changed()
        self._sync()

    # ---------------------------------------------------------- targets ---

    def _fill_targets(self, agent_id: str) -> None:
        """Every AI agent under its workspace, whose own tick takes all of
        them. The workspace on screen comes first and open."""
        manager = self.prompts.win.manager
        for ws in sorted(manager.workspaces,
                         key=lambda w: w.id != manager.active_id):
            agents = [a for a in ws.agents
                      if a.spec.kind in AI_KINDS and a.is_pty]
            if not agents:
                continue
            top = QTreeWidgetItem(self.targets, [ws.name])
            for agent in agents:
                why = self.prompts.window_refusal(agent)
                about = ("limit reached" if agent.is_limit_blocked()
                         else "stopped" if self.prompts.refusal(agent)
                         else "only from its card, with the shortcut" if why
                         else "asleep, wakes up for it" if agent.is_asleep()
                         else agent.summary())
                item = QTreeWidgetItem(
                    top, [agent.spec.name + (f"  ·  {about}" if about
                                             else "")])
                item.setData(0, ID, agent.id)
                item.setToolTip(0, why or about)
                if why:
                    # no checkbox: the workspace's tick must not take it
                    item.setFlags(Qt.ItemFlag.NoItemFlags)
                    continue
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(0, Qt.CheckState.Checked
                                   if agent.id == agent_id
                                   else Qt.CheckState.Unchecked)
            if self._agents_of(top):
                top.setFlags(top.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                self._show_share(top)
            top.setExpanded(ws.id == manager.active_id)

    @staticmethod
    def _agents_of(top) -> list:
        """The rows under a workspace that can be ticked."""
        rows = [top.child(i) for i in range(top.childCount())]
        return [r for r in rows
                if r.flags() & Qt.ItemFlag.ItemIsUserCheckable]

    def _show_share(self, top) -> None:
        """The workspace's tick from its agents': all, some or none. Not
        Qt's ItemIsAutoTristate, which takes the tick away altogether once
        one row under it (a stopped agent) has none."""
        rows = self._agents_of(top)
        n = sum(r.checkState(0) == Qt.CheckState.Checked for r in rows)
        top.setCheckState(0, Qt.CheckState.Unchecked if not n
                          else Qt.CheckState.Checked if n == len(rows)
                          else Qt.CheckState.PartiallyChecked)

    def _on_ticked(self, item, _column: int) -> None:
        self.targets.blockSignals(True)
        if item.parent() is not None:
            self._show_share(item.parent())
        else:
            for row in self._agents_of(item):
                row.setCheckState(0, item.checkState(0))
        self.targets.blockSignals(False)
        self.targets.viewport().update()
        self._sync()

    def _items(self) -> list:
        tops = [self.targets.topLevelItem(i)
                for i in range(self.targets.topLevelItemCount())]
        return [t.child(i) for t in tops for i in range(t.childCount())]

    def picked(self) -> list:
        """The ticked agents' ids."""
        return [i.data(0, ID) for i in self._items()
                if i.flags() & Qt.ItemFlag.ItemIsUserCheckable
                and i.checkState(0) == Qt.CheckState.Checked]

    def _sync(self) -> None:
        row, n = self.current(), len(self.picked())
        self.send_btn.setText(f"Send to {n} agents" if n > 1 else "Send")
        self.send_btn.setEnabled(
            bool(n and row is not None and row["text"].strip()))

    def send(self) -> None:
        """Send to the ticked agents. Closes when all of them took it, else
        stays and says which did not, and why."""
        row, ids = self.current(), self.picked()
        if row is None or not ids:
            return
        said = self.prompts.send(row, ids)
        if not said:
            self.accept()
            return
        names = {a.id: a.spec.name
                 for a in self.prompts.win.manager.all_agents()}
        went = len(ids) - len(said)
        lines = [f"Sent to {went} of {len(ids)} agents."] if went else []
        lines += [f"{names.get(aid, 'An agent')}: {why}"
                  for aid, why in said.items()]
        for item in self._items():      # a second click sends nothing twice
            if item.flags() & Qt.ItemFlag.ItemIsUserCheckable:
                item.setCheckState(0, Qt.CheckState.Unchecked)
        self.result.setText("\n".join(lines))
        self.result.show()

    def done(self, r: int) -> None:
        rows = self.prompts.rows
        if any(not p["text"].strip() for p in rows):
            self.prompts.rows = [p for p in rows if p["text"].strip()]
            self.prompts.changed()
        super().done(r)
