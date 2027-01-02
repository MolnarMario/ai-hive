"""The "Ship in stages" half of the Auto-ship dialog (app/staged_ship.py).

Two faces. Setting up or changing an order, the user puts lanes into stages,
by hand or from the scheduled messages, and reads below exactly what they
are about to approve. With an order on, it shows where that stands, looked
up again every second, with Pause, Edit stages and the rest.

It only asks its `desk` (staged_ships.StagedShips) and keeps the draft.
Nothing of the draft counts before `approve`.
"""

import time
from html import escape

from PySide6.QtCore import QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox,
                               QFrame, QGridLayout, QHBoxLayout, QHeaderView,
                               QLabel, QLineEdit, QMenu, QMessageBox,
                               QPushButton, QScrollArea, QTableWidget,
                               QTableWidgetItem, QTextBrowser, QVBoxLayout,
                               QWidget)

from .. import reviewers
from .. import staged_ship as ss
from .staged_ships import Checked, Draft

REFRESH_MS = 1000
ROWS_MAX_PX = 170
TABLE_PX = 150

NO_CHAIN = ("No scheduled message here waits for a merge, so there is no "
            "order to read. Add the stages yourself.")
END_NOTE = ("An open pull request, the lanes and your scheduled messages stay "
            "as they are, and those messages can still go out.")


def _list(rows) -> str:
    return "<ul>" + "".join(f"<li>{r}</li>" for r in rows) + "</ul>"


class ShipStagesPanel(QWidget):
    changed = Signal()

    def __init__(self, desk, ws_id: str, parent=None):
        super().__init__(parent)
        self.desk, self.ws_id = desk, ws_id
        self.checked = Checked()
        self.reasons: list = []         # what Build found
        self.said = ("The saved stages could not be read, so nothing ships. "
                     "Set them up again." if desk.unreadable(ws_id) else "")
        self.state = desk.state(ws_id)
        self.draft = Draft() if self.state is None else None
        self.rows: dict = {}            # lane key -> (box, task menu)
        self._shape = None
        self._options: list = []

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 0, 12, 0)    # right: the scroll bar
        lay.setSpacing(6)
        self.banner = QLabel("", self)
        self.banner.setObjectName("EventProgress")
        self.banner.setWordWrap(True)
        lay.addWidget(self.banner)

        acts = QHBoxLayout()
        self.pause_btn = self._button("Pause", acts, self._pause)
        self.resume_btn = self._button("Resume", acts, self._resume)
        self.edit_btn = self._button("Edit stages", acts, self.edit)
        self.asked_btn = self._button("It was asked", acts, self._was_asked)
        self.asked_btn.setToolTip("You looked: the request is in the "
                                  "integrator's conversation.")
        self.again_btn = self._button("Ask again", acts, self._ask_again)
        self.again_btn.setToolTip("Ask the integrator for this stage once "
                                  "more. The lanes are checked again first.")
        self.end_btn = self._button("End stages", acts, self._end)
        self.end_btn.setToolTip(END_NOTE)
        acts.addStretch(1)
        lay.addLayout(acts)

        # named before it has columns: they make Qt style the header, and a
        # header styled before the name stays white in every theme
        self.table = QTableWidget(self)
        self.table.setObjectName("ShipStages")
        self.table.setColumnCount(3)
        self.table.setHorizontalHeaderLabels(["Stage", "Lanes", "Progress"])
        self.table.verticalHeader().hide()
        self.table.setShowGrid(False)
        self.table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers)
        head = self.table.horizontalHeader()
        head.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        head.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        head.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.table.setFixedHeight(TABLE_PX)
        self.table.itemSelectionChanged.connect(self._picked_stage)
        lay.addWidget(self.table)

        edits = QHBoxLayout()
        self.add_btn = self._button("+ Add stage", edits, self.add_stage)
        self.up_btn = self._button("Move up", edits, lambda: self._move(-1))
        self.down_btn = self._button("Move down", edits, lambda: self._move(1))
        self.remove_btn = self._button("Remove", edits, self._remove)
        edits.addStretch(1)
        self.build_btn = self._button("Build from scheduled messages", edits,
                                      self.build)
        self.build_btn.setToolTip(
            "Reads which merges your scheduled messages wait for and proposes "
            "the stages. It changes no message.")
        lay.addLayout(edits)

        self.editor = QFrame(self)
        self.editor.setObjectName("EventPreview")
        ed = QVBoxLayout(self.editor)
        ed.setContentsMargins(10, 8, 10, 8)
        top = QHBoxLayout()
        self.editor_label = QLabel("", self.editor)
        top.addWidget(self.editor_label)
        self.name_edit = QLineEdit(self.editor)
        self.name_edit.setMaxLength(ss.MAX_NAME)
        self.name_edit.setPlaceholderText("Name (optional)")
        self.name_edit.textEdited.connect(self._rename)
        top.addWidget(self.name_edit, 1)
        ed.addLayout(top)
        self.scroll = QScrollArea(self.editor)
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        ed.addWidget(self.scroll)
        lay.addWidget(self.editor)

        self.footer = QLabel("", self)
        self.footer.setObjectName("EventStatus")
        self.footer.setWordWrap(True)
        lay.addWidget(self.footer)
        self.problem_label = QLabel("", self)
        self.problem_label.setObjectName("EventProblem")
        self.problem_label.setWordWrap(True)
        lay.addWidget(self.problem_label)
        self.details = QTextBrowser(self)
        self.details.setOpenExternalLinks(True)
        self.details.setMinimumHeight(150)
        lay.addWidget(self.details, 1)

        self._timer = QTimer(self)
        self._timer.setInterval(REFRESH_MS)
        self._timer.timeout.connect(self._tick)
        self._timer.start()
        self.refresh()

    def _button(self, text: str, row, run) -> QPushButton:
        btn = QPushButton(text, self)
        btn.setAutoDefault(False)
        btn.clicked.connect(lambda _c=False: run())
        row.addWidget(btn)
        return btn

    def _tick(self) -> None:
        if self.isVisible():
            self.refresh()

    # ------------------------------------------------------------- state ---

    def editing(self) -> bool:
        return self.draft is not None

    def can_approve(self) -> bool:
        return self.editing() and not self.checked.problem

    def locked(self) -> list:
        """The stages that can't change any more."""
        return (self.state.seq.stages[:self.state.seq.locked()]
                if self.state is not None else [])

    def refresh(self) -> None:
        """Look at the lanes again and repaint."""
        had = self.state is not None
        self.state = self.desk.state(self.ws_id)
        if self.state is None and self.draft is None:
            self.draft = Draft()
            self.said = ("The stages are over. Auto-ship is off." if had
                         else "")
        self._options = self.desk.options(self.ws_id)
        if self.editing():
            self.checked = self.desk.check_draft(self.ws_id, self.draft)
        self._paint()
        self.changed.emit()

    # ------------------------------------------------------------ clicks ---

    def edit(self) -> None:
        """Change the stages that are not merged or asked for yet. The order
        that is on goes on until the new one is approved."""
        self.draft, self.said = self.desk.drafted(self.ws_id), ""
        self.reasons = []
        self.refresh()

    def _pause(self) -> None:
        self.desk.pause(self.ws_id)
        self.refresh()

    def _resume(self) -> None:
        self.said = self.desk.resume(self.ws_id)
        self.refresh()

    def _ask_again(self) -> None:
        self.desk.ask_again(self.ws_id)
        self.refresh()

    def _was_asked(self) -> None:
        self.desk.confirm_asked(self.ws_id)
        self.refresh()

    def _end(self) -> None:
        if self._confirm_end():
            self.desk.end(self.ws_id)
            self.draft = None
            self.refresh()

    def _confirm_end(self) -> bool:
        return QMessageBox.question(
            self, "End the stages",
            f"The integrator is not asked for the stages that are left. "
            f"{END_NOTE}") == QMessageBox.StandardButton.Yes

    def index(self) -> int:
        """The selected stage's place in the draft, -1 for none."""
        n = self.table.currentRow() - len(self.locked())
        return n if self.editing() and 0 <= n < len(self.draft.stages) else -1

    def _select(self, n: int) -> None:
        self._paint_table()
        self.table.selectRow(len(self.locked()) + n)

    def add_stage(self) -> None:
        self.draft.stages.append({"name": "", "lanes": {}})
        self._select(len(self.draft.stages) - 1)
        self.refresh()

    def _move(self, by: int) -> None:
        n, rows = self.index(), self.draft.stages
        if n >= 0 and 0 <= n + by < len(rows):
            rows[n], rows[n + by] = rows[n + by], rows[n]
            self._select(n + by)
            self.refresh()

    def _remove(self) -> None:
        n = self.index()
        if n >= 0:
            del self.draft.stages[n]
            self._select(min(n, len(self.draft.stages) - 1))
            self.refresh()

    def _rename(self, text: str) -> None:
        n = self.index()
        if n >= 0:
            self.draft.stages[n]["name"] = text
            self._paint_table()
            self._paint_details()

    def _toggle(self, key: str, on: bool) -> None:
        n = self.index()
        if n < 0:
            return
        lanes = self.draft.stages[n]["lanes"]
        if on:
            opt = next((o for o in self._options if o.key == key), None)
            lanes[key] = opt.default() if opt is not None else ""
        else:
            lanes.pop(key, None)
        self.refresh()

    def _task(self, key: str, choice: str) -> None:
        n = self.index()
        if n >= 0 and key in self.draft.stages[n]["lanes"]:
            self.draft.stages[n]["lanes"][key] = choice
            self.refresh()

    def build(self) -> None:
        """Propose the stages from the scheduled messages."""
        chains, notes = self.desk.propose(self.ws_id)
        names = {o.key: o.name for o in self._options}
        if not chains:
            self.reasons, self.said = notes, NO_CHAIN
            self.refresh()
        elif len(chains) == 1:
            self.take(chains[0], notes)
        else:
            menu = QMenu(self)
            for c in chains:
                text = ", then ".join(" + ".join(names[k] for k in s)
                                      for s in c.stages) or c.problem
                menu.addAction(text, lambda c=c: self.take(c, notes))
            menu.exec(self.build_btn.mapToGlobal(
                self.build_btn.rect().bottomLeft()))
            menu.deleteLater()

    def take(self, chain, notes=()) -> None:
        """Put a proposal into the draft, in place of what was there."""
        self.reasons = [*chain.why, *notes]
        self.said = chain.problem
        if chain.stages:
            fixed = {m.key for s in self.locked() for m in s.members}
            offers = {o.key: o for o in self._options}
            rows = [{k: offers[k].default() for k in s if k not in fixed}
                    for s in chain.stages]
            self.draft.stages = [{"name": "", "lanes": r} for r in rows if r]
            self._select(0)
        self.refresh()

    def approve(self) -> str:
        """"" when the drafted stages are on now, else why not."""
        why = self.desk.approve(self.ws_id, self.draft)
        if why:
            self.said = why
            self.refresh()
        return why

    # ---------------------------------------------------------- painting ---

    def _paint(self) -> None:
        editing, st = self.editing(), self.state
        said = self.said or (st.note if st is not None and not editing else
                             "The stages that are on go on until you approve "
                             "these." if st is not None else "")
        self.banner.setText(said)
        self.banner.setVisible(bool(said))
        live = st is not None and not editing
        paused = live and st.seq.status == ss.PAUSED
        request = st.seq.current().request if live else None
        for btn, on in (
                (self.pause_btn, live and not paused),
                (self.resume_btn, paused), (self.edit_btn, live),
                (self.asked_btn, request is not None
                 and request.state == ss.UNSURE),
                (self.again_btn, live
                 and self.desk.can_ask_again(self.ws_id)),
                (self.end_btn, live)):
            btn.setVisible(bool(on))
        for w in (self.add_btn, self.up_btn, self.down_btn, self.remove_btn,
                  self.build_btn):
            w.setVisible(editing)
        self._paint_table()
        self._paint_editor()
        problem = self.checked.problem if editing else ""
        # an empty draft is no mistake yet
        self.problem_label.setText(problem)
        self.problem_label.setVisible(bool(
            problem and self.draft is not None and self.draft.stages))
        self._paint_details()

    def _table_rows(self) -> list:
        """(stage, lanes, progress) texts."""
        names = {o.key: o.name for o in self._options}
        out = []
        kept = self.locked() if self.editing() else (
            self.state.seq.stages if self.state is not None else [])
        for i, s in enumerate(kept):
            out.append((s.name, ", ".join(m.name for m in s.members),
                        self.state.lines[i]))
        for row in (self.draft.stages if self.editing() else ()):
            lanes = [names.get(k, "a closed lane") for k in row["lanes"]]
            out.append((row["name"], ", ".join(lanes), "Not approved yet"))
        return [(f"{i}  {name}".rstrip(), lanes, line)
                for i, (name, lanes, line) in enumerate(out, 1)]

    def _paint_table(self) -> None:
        rows, at = self._table_rows(), self.table.currentRow()
        with QSignalBlocker(self.table):
            self.table.setRowCount(len(rows))
            for i, texts in enumerate(rows):
                for j, text in enumerate(texts):
                    item = self.table.item(i, j)
                    if item is None:
                        self.table.setItem(i, j, QTableWidgetItem(text))
                    elif item.text() != text:
                        item.setText(text)
                    self.table.item(i, j).setToolTip(text)
            if self.editing() and rows and not 0 <= at < len(rows):
                self.table.selectRow(len(rows) - 1)
        n = self.index()
        count = len(self.draft.stages) if self.editing() else 0
        self.up_btn.setEnabled(n > 0)
        self.down_btn.setEnabled(0 <= n < count - 1)
        self.remove_btn.setEnabled(n >= 0)

    def _picked_stage(self) -> None:
        self._paint_table()
        self._paint_editor()

    def _paint_editor(self) -> None:
        """The selected stage's lanes. Rebuilt only when something in it
        changed, so an open task menu is left alone."""
        n = self.index()
        self.editor.setVisible(n >= 0)
        if n < 0:
            self._shape = None
            return
        first = len(self.locked()) + 1
        row = self.draft.stages[n]
        elsewhere = {m.key: i for i, s in enumerate(self.locked(), 1)
                     for m in s.members}
        elsewhere.update({k: first + i for i, s in enumerate(self.draft.stages)
                          if i != n for k in s["lanes"]})
        lines = []
        for o in self._options:
            status = o.opt.reason or (
                f"in stage {elsewhere[o.key]}" if o.key in elsewhere
                else o.opt.status)
            free = bool(o.key) and not o.opt.reason \
                and o.key not in elsewhere
            lines.append((o.key, o.name, status,
                          free or o.key in row["lanes"],
                          tuple((c.key, c.label) for c in o.choices),
                          row["lanes"].get(o.key)))
        known = {o.key for o in self._options}
        lines += [(k, "A closed lane", "its card is closed", True, (), c)
                  for k, c in row["lanes"].items() if k not in known]
        shape = (n, first, lines)
        if shape == self._shape:
            return
        self._shape = shape
        self.editor_label.setText(f"Lanes of stage {first + n}")
        if self.name_edit.text() != row["name"]:
            self.name_edit.setText(row["name"])
        body = QWidget(self.scroll)
        body.setObjectName("EventSources")
        grid = QGridLayout(body)
        grid.setContentsMargins(0, 0, 6, 0)
        grid.setColumnStretch(2, 1)
        self.rows = {}
        for i, (key, name, status, usable, offers, picked) in enumerate(lines):
            box = QCheckBox(name, body)
            box.setChecked(picked is not None)
            box.setEnabled(usable)
            box.toggled.connect(lambda on, k=key: self._toggle(k, on))
            grid.addWidget(box, i, 0)
            menu = QComboBox(body)
            menu.setObjectName("EventTask")
            menu.setPlaceholderText("Pick the task that ships")
            for ckey, label in offers:
                menu.addItem(label, ckey)
            menu.setCurrentIndex(menu.findData(picked) if picked else -1)
            menu.activated.connect(lambda _i, k=key, m=menu: self._task(
                k, m.currentData()))
            menu.setVisible(picked is not None)
            grid.addWidget(menu, i, 1)
            label = QLabel(status, body)
            label.setObjectName("EventStatus")
            label.setAlignment(Qt.AlignmentFlag.AlignRight
                               | Qt.AlignmentFlag.AlignVCenter)
            grid.addWidget(label, i, 2)
            self.rows[key or name] = (box, menu)
        if not lines:
            grid.addWidget(QLabel("No other agent has a lane yet.", body))
        # setWidget deletes the old rows at once, and one of them may be the
        # box whose click brought us here: Qt still uses it, and AI Hive
        # crashed. Its new parent keeps Python from deleting it as well
        old = self.scroll.takeWidget()
        if old is not None:
            old.setParent(self)
            old.deleteLater()
        self.scroll.setWidget(body)
        self.scroll.setFixedHeight(min(ROWS_MAX_PX,
                                       body.sizeHint().height() + 4))

    def _paint_details(self) -> None:
        target = (self.state.seq.target if self.state is not None
                  and not self.editing() else self.desk.target(self.ws_id))
        total = len(self.table_stages())
        left = total - sum(bool(s.merged_at) for s in self.locked())
        foot = [f"Target {target}",
                f"{left} shipment{'' if left == 1 else 's'} left"]
        if self.editing() and self.checked.excluded and self.draft.stages:
            foot.append(f"Excluded: {', '.join(self.checked.excluded)}")
        text = " · ".join(foot)
        if total:
            text += f"\nStops automatically after stage {total}"
        self.footer.setText(text)
        html = self._approval_html() if self.editing() else self._live_html()
        if html != self.details.property("shown"):
            self.details.setProperty("shown", html)
            at = self.details.verticalScrollBar().value()
            self.details.setHtml(html)
            self.details.verticalScrollBar().setValue(at)
        self.details.setVisible(bool(html))

    def table_stages(self) -> list:
        """Every stage shown, merged ones included."""
        if self.editing():
            return [*self.locked(), *self.draft.stages]
        return self.state.seq.stages if self.state is not None else []

    def _approval_html(self) -> str:
        """Exactly what Approve stages approves."""
        out, first = [], len(self.locked()) + 1
        got = self.checked
        if self.draft.stages:
            out.append("<b>What you approve</b>")
            for i, (row, picks) in enumerate(zip(self.draft.stages,
                                                 got.stages), first):
                name = f": {escape(row['name'])}" if row["name"] else ""
                out.append(f"<p>Stage {i}{name}</p>" + _list(
                    f"{escape(p.name)}: {escape(p.choice.label)}. "
                    + (f"Reviewed by {escape(p.option.reviewers)}."
                       if p.option.reviewers else "") for p in picks))
            win, ws = self.desk.win, self.desk.win.manager.workspace(
                self.ws_id)
            lead = win.manager.integrator(self.ws_id)
            if lead is not None:
                who = reviewers.summary(
                    win.manager.effective_reviewers(ws, lead))
                out.append(f"<p>{escape(lead.spec.name)} ships each stage as "
                           "one pull request once the stage before it is "
                           "merged and all its lanes are done. Its reviewers: "
                           f"{escape(who)}. You are not asked again.</p>")
        if got.warnings:
            out.append("<b>Good to know</b>" + _list(map(escape,
                                                         got.warnings)))
        if self.state is not None and not got.problem:
            said = ss.changes(self.state.seq, self.desk.drafted_stages(
                self.ws_id, self.draft, got, time.time()))
            out.append("<b>Changes</b>" + _list(map(
                escape, said or ["None. Approving starts them again."])))
        if self.reasons:
            out.append("<b>What your scheduled messages wait for</b>"
                       + _list(map(escape, self.reasons)))
        return "".join(out)

    def _live_html(self) -> str:
        if self.state is None:
            return ""
        out, seq = [], self.state.seq
        if self.state.problems:
            out.append("<b>Needs you</b>" + _list(map(
                escape, self.state.problems)))
        for i, s in enumerate(seq.stages, 1):
            name = f": {escape(s.name)}" if s.name else ""
            links = ", ".join(
                f'<a href="{escape(url)}">pull request #{n}</a>' if url
                else f"pull request #{n}" for n, url in s.pulls)
            rows = []
            for m in s.members:
                sha = m.source.met or s.asked(m)
                word = "merged at" if m.merged else "asked for at"
                rows.append(f"{escape(m.name)}: {escape(m.about)}"
                            + (f", {word} {sha[:7]}" if sha else ""))
            out.append(f"<p><b>Stage {i}{name}</b>"
                       + (f" ({links})" if links else "") + "</p>"
                       + _list(rows))
        if self.state.pulls:
            out.append("<b>Open pull requests</b>" + _list(
                f'<a href="{escape(url)}">#{n} {escape(title)}</a>'
                for n, title, url in self.state.pulls))
        return "".join(out)
