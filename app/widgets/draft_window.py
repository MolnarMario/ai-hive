"""The draft window of a workspace's Planner: what the draft says, and what
the Collaborators said about it. Nobody needs it to get to a
finished plan, since the Planner has the draft checked by itself. It is there
to look, to retry a model that gave no answer, to go on without one, and to
start a round by hand (planning.Planning).

It reads the file when it opens and on Refresh. A file that changed since is
said, never swapped under the user: Consult sends only the revision that is on
screen. The window decides nothing: each button calls Planning, which says
back what went wrong.
"""

from __future__ import annotations

import os
import time

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QButtonGroup, QComboBox, QDialog,
                               QDialogButtonBox, QHBoxLayout,
                               QPlainTextEdit, QPushButton, QStackedWidget,
                               QVBoxLayout, QWidget)

from .. import collaborators, consult, fsopen, plan_check, plans
from ..perf_sections import perf_section
from .collaborators_dialog import receivers
from .plan_view import DiffColors, MarkdownView, diff, plan_markdown
from .plan_window import TextDialog, _text_label
from .window_toggle import close_on_keys

WATCH_MS = 2000
STATE = {consult.WAITING: "waiting", consult.ASKED: "reading the draft",
         consult.DONE: "answered", consult.FAILED: "no answer",
         consult.UNSURE: "not known"}
OVERVIEW, TEXT, ADVICE, CHANGES = "overview", "text", "advice", "changes"


def advice_page(got) -> str:
    """A round's replies as Markdown. They are shown, never acted on."""
    out = [f"# What the Collaborators said\n\nAbout revision "
           f"{got.revision[:12]}."]
    for c in got.calls:
        out.append(f"## {collaborators.label(c.row())}\n\n"
                   + (c.text or f"{STATE[c.state].capitalize()}. {c.why}"))
    return "\n\n".join(out)


class StaleDialog(QDialog):
    """The draft is not the one the models read: how it changed."""

    @perf_section("dialog")
    def __init__(self, read: str, now: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("The draft changed")
        self.resize(760, 560)
        box = QVBoxLayout(self)
        box.addWidget(_text_label(
            "The advice is about revision "
            f"{consult.revision(read)[:12]}. The draft is now at "
            f"{consult.revision(now)[:12]}. This is what changed in between. "
            "The Planner is told to check each point against the draft as it "
            "is now. No model is asked again.", self))
        self.text = QPlainTextEdit(self)
        self.text.setReadOnly(True)
        self._colors = DiffColors(self.text.document())
        self.text.setPlainText(diff(read, now))
        box.addWidget(self.text, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel,
                                   parent=self)
        send = buttons.addButton("Send the advice",
                                 QDialogButtonBox.ButtonRole.AcceptRole)
        send.setAutoDefault(False)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        box.addWidget(buttons)


class DraftWindow(QWidget):

    def __init__(self, planning, ws_id: str, parent=None):
        super().__init__(parent, Qt.WindowType.Window)
        self.planning, self.ws_id = planning, ws_id
        self.draft = None
        self.source = None          # the file as it is on screen
        self.view = OVERVIEW
        self.setObjectName("PlanWindow")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.resize(960, 760)
        box = QVBoxLayout(self)
        box.setContentsMargins(18, 14, 18, 14)
        box.setSpacing(8)

        def button(text, tip, run, row):
            b = QPushButton(text, self)
            b.setToolTip(tip)
            b.setAutoDefault(False)
            b.clicked.connect(lambda _on=False: run())
            row.addWidget(b)
            return b
        top = QHBoxLayout()
        top.setSpacing(8)
        box.addLayout(top)
        self.pick = QComboBox(self)
        self.pick.setAccessibleName("Draft")
        self.pick.activated.connect(self._picked)
        top.addWidget(self.pick, 1)
        self.choose_btn = button(
            "Choose draft…", "Open a plan file the Planner wrote elsewhere",
            self._choose, top)
        self.folder_btn = button(
            "Open folder", "The folder of this plan's files", self._folder,
            top)
        self.refresh_btn = button(
            "Refresh", "Read the file again", self.look, top)
        self.head = _text_label("", self)
        self.head.setObjectName("PlanIntro")
        box.addWidget(self.head)
        self.note = _text_label("", self)
        self.note.setObjectName("PlanNote")
        box.addWidget(self.note)

        tabs = QHBoxLayout()
        tabs.setSpacing(6)
        box.addLayout(tabs)
        self.tabs = {}
        group = QButtonGroup(self)
        for key, text, tip in (
                (OVERVIEW, "Overview", "What the plan says"),
                (TEXT, "As a file", "The file as the models get it"),
                (ADVICE, "Advice", "What the models said"),
                (CHANGES, "Changes since the advice",
                 "What changed after the models read it")):
            b = button(text, tip, lambda k=key: self._show(k), tabs)
            b.setCheckable(True)
            group.addButton(b)
            self.tabs[key] = b
        tabs.addStretch(1)
        self.pages = QStackedWidget(self)
        box.addWidget(self.pages, 1)
        self.page = MarkdownView(self)
        self.page.setAccessibleName("Draft plan")
        self.pages.addWidget(self.page)
        self.text = QPlainTextEdit(self)
        self.text.setReadOnly(True)
        self.text.setAccessibleName("Draft plan as text")
        self._colors = DiffColors(self.text.document())
        self._colors.on = False
        self.pages.addWidget(self.text)
        self.models = _text_label("", self)
        self.models.setAccessibleName("Collaborators")
        box.addWidget(self.models)

        row = QHBoxLayout()
        row.setSpacing(8)
        box.addLayout(row)
        self.validate_btn = button(
            "Validate plan", "Check the format, what is open, and what would "
            "keep it from starting. Changes nothing.", self._validate, row)
        self.collab_btn = button(
            "Collaborators…", "Pick the models that advise on this draft",
            lambda: planning.edit_collaborators(ws_id, self, self.draft), row)
        row.addStretch(1)
        self.skip_btn = button(
            "Continue without consultation", "Recorded as skipped by you",
            lambda: self._run(planning.skip(ws_id, self.draft)), row)
        self.stop_btn = button(
            "Stop", "Stop the models that are still reading",
            lambda: planning.stop(self.draft), row)
        self.retry_btn = button(
            "Retry missing only", "Ask the models without an answer again. "
            "The answers you have stay.",
            lambda: self._run(planning.retry(ws_id, self.draft)), row)
        self.go_on_btn = button(
            "Continue with available advice", "Go on without the missing "
            "answers", lambda: planning.go_on(ws_id, self.draft), row)
        self.consult_btn = button("Consult…", "", self._consult, row)
        self.send_btn = button(
            "Send advice to Planner", "Writes advice.md and tells the Planner "
            "to read it", lambda: self._run(
                planning.send_advice(ws_id, self.draft, self)), row)
        self.open_btn = button(
            "Open in Plans", "The final plan, where you confirm and start "
            "it", lambda: self._run(
                planning.open_final(ws_id, self.draft, self)), row)
        close_on_keys(self, "Esc")
        self._watch = QTimer(self)
        self._watch.setInterval(WATCH_MS)
        self._watch.timeout.connect(self._look_again)
        planning.changed.connect(self._changed)

    # ------------------------------------------------------------- events ---

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._watch.start()

    def hideEvent(self, event) -> None:
        self._watch.stop()
        super().hideEvent(event)

    def _changed(self, ws_id: str) -> None:
        if ws_id == self.ws_id and self.isVisible():
            self.refresh()

    def _look_again(self) -> None:
        if (self.draft is not None and not self.note.text()
                and self.draft.read() != self.source):
            self.say("The file changed since you opened it. Refresh to see "
                     "it.")
        self._sync_open()

    # -------------------------------------------------------------- state ---

    def say(self, text: str) -> None:
        self.note.setText(text)
        self.note.setVisible(bool(text))

    def _run(self, problem: str) -> None:
        self.say(problem)
        self.refresh()

    def look(self, draft=None) -> None:
        """Read the file again, or show another draft."""
        ws = self.planning._ws(self.ws_id)
        if ws is None:
            return
        if draft is not None or self.draft not in ws.drafts:
            self.draft = draft or (ws.drafts[-1] if ws.drafts else None)
            self.view = OVERVIEW
        self.source = self.draft.read() if self.draft else None
        self.say("")
        self.refresh()

    def refresh(self) -> None:
        ws = self.planning._ws(self.ws_id)
        if ws is None:
            return
        d = self.draft
        if d is not None and d not in ws.drafts:
            self.look()
            return
        self.pick.clear()
        for item in reversed(ws.drafts):
            name = " ".join(self._name(item).split())[:70] or "Untitled plan"
            self.pick.addItem(f"{name}  ({os.path.basename(item.folder)})",
                              item.id)
        self.pick.setVisible(bool(ws.drafts))
        if d is not None:
            self.pick.setCurrentIndex(self.pick.findData(d.id))
        self.folder_btn.setVisible(d is not None)
        self.refresh_btn.setVisible(d is not None)
        self._parsed = plans.parse(self.source) if self.source else None
        self.head.setText(self._headline())
        self._sync_buttons(ws)
        self._show(self.view)

    @staticmethod
    def _name(draft) -> str:
        """The goal typed in New plan, or the title of a plan begun in chat."""
        if draft.goal:
            return draft.goal
        plan = plans.parse(draft.read() or "").plan
        return plan.title if plan is not None else ""

    def _headline(self) -> str:
        if self.draft is None:
            return ("No draft yet. Tell the Planner in its chat what you want "
                    "built. To look at a file it wrote elsewhere, choose it.")
        if self.source is None:
            return ("The Planner has not written the draft yet. It goes to:\n"
                    f"{self.draft.path}")
        at = f"revision {consult.revision(self.source)[:12]}"
        plan = self._parsed.plan if self._parsed else None
        if plan is None:
            return f"Format problems, {at}"

        def n(count, one):
            return f"{count} {one}{'' if count == 1 else 's'}"
        left = len(plan.unresolved())
        return (f"{plan.title}\n{plan.state.capitalize()}, {at}: "
                f"{n(len(plan.stages), 'stage')}, "
                f"{n(len(plan.tasks), 'task')}, "
                + (f"{n(left, 'open item')}" if left else "nothing open"))

    def _sync_buttons(self, ws) -> None:
        d, last = self.draft, self.draft.last if self.draft else None
        there = self.source is not None
        running = last is not None and last.running()
        rows = self.planning.rows(ws, d) if d else []
        missing = bool(last and not running and last.missing()
                       and not last.closed)
        replies = bool(last and last.replies())
        skipped = bool(d and d.skipped)
        self.validate_btn.setVisible(there)
        self.collab_btn.setVisible(d is not None)
        self.collab_btn.setEnabled(not running)
        self.skip_btn.setVisible(there and not running and not replies
                                 and not skipped)
        self.stop_btn.setVisible(running)
        self.retry_btn.setVisible(missing)
        self.go_on_btn.setVisible(missing and replies)
        self.consult_btn.setVisible(there and not running)
        self.consult_btn.setText(
            "Consult again…" if last is not None else
            "Consult…" if not rows else
            f"Consult {len(rows)} model{'' if len(rows) == 1 else 's'} now")
        self.consult_btn.setToolTip(
            "Pick the models first" if not rows else
            f"Sends this draft to {receivers(rows)}, once each")
        self.send_btn.setVisible(bool(last and last.ready()))
        self.send_btn.setText("Send advice again…" if last and last.sent
                              else "Send advice to Planner")
        self.models.setText(self._model_lines(rows, last, skipped))
        self.models.setVisible(bool(self.models.text()))
        self.tabs[ADVICE].setVisible(replies)
        self.tabs[CHANGES].setVisible(bool(d and d.stale(self.source)))
        self._sync_open()

    def _sync_open(self) -> None:
        self.open_btn.setVisible(bool(self.draft and os.path.isfile(
            self.draft.file(consult.FINAL_FILE))))

    def _model_lines(self, rows, last, skipped: bool) -> str:
        if self.draft is None:
            return ""
        if last is not None:
            out = [f"Round {len(self.draft.consultations)}, on revision "
                   f"{last.revision[:12]}"
                   + (", which is not the draft shown"
                      if self.draft.stale(self.source) else "")
                   + (f". Sent to the Planner at "
                      f"{time.strftime('%H:%M', time.localtime(last.sent))}"
                      if last.sent else "")]
            for c in last.calls:
                out.append(f"{collaborators.label(c.row())}: "
                           f"{STATE[c.state]}"
                           + (f". {c.why}" if c.why else ""))
            return "\n".join(out)
        if skipped:
            return "Consultation: skipped by user."
        if not rows:
            return ("No Collaborators picked, and the usual one is not "
                    "available here. Pick who checks this draft.")
        return ("Once you confirm the draft in the Planner's chat, it goes "
                "to: " + collaborators.summary(rows))

    # -------------------------------------------------------------- views ---

    def _show(self, view: str) -> None:
        if self.tabs[view].isHidden():
            view = OVERVIEW
        self.view = view
        for key, b in self.tabs.items():
            b.setChecked(key == view)
        plan = self._parsed.plan if self._parsed is not None else None
        if view == ADVICE or (view == OVERVIEW and plan is not None):
            self.page.show_markdown(
                advice_page(self.draft.last) if view == ADVICE
                else plan_markdown(plan))
            self.pages.setCurrentWidget(self.page)
            return
        self.pages.setCurrentWidget(self.text)
        self._colors.on = view == CHANGES
        text = self.source or ""
        if view == OVERVIEW and self._parsed is not None:
            text = "\n".join(map(str, self._parsed.errors))
        elif view == CHANGES:
            text = diff(self.draft.last.source, self.source)
        if text != self.text.toPlainText():
            self.text.setPlainText(text)
        else:
            self._colors.rehighlight()

    # ------------------------------------------------------------- clicks ---

    def _picked(self, _index: int) -> None:
        ws = self.planning._ws(self.ws_id)
        want = self.pick.currentData()
        self.look(next((d for d in ws.drafts if d.id == want), None))

    def _choose(self) -> None:
        got = self.planning.choose(self.ws_id, self)
        if got is not None:
            self.look(got)

    def _folder(self) -> None:
        if os.path.isdir(self.draft.folder):
            fsopen.open_path(self.draft.folder)

    def _consult(self) -> None:
        self._run(self.planning.consult(self.ws_id, self.draft, self.source,
                                        self))

    def _validate(self) -> None:
        TextDialog("Validate plan",
                   "This reads the file and changes nothing.",
                   plan_check.report(plan_check.check(self.source or ""),
                                     os.path.basename(self.draft.path)),
                   self).exec()
