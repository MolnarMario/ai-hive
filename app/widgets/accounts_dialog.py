"""Accounts and integrations: every AI provider AI Hive runs, whether its CLI
is installed and signed in, and the extra logins of each (app/accounts.py).

Opened from Options > Agents. Per provider it lists the main login and the
accounts added here, with who each is signed in as, its plan and its usage,
read off the GUI thread. The user can:

* Add account: a new folder (accounts.Registry.add), then a console window
  with that CLI's own sign-in, which the user drives. AI Hive never sees or
  handles the login.
* Sign in: the same console, offered only to an added account with no
  login yet, and refused while its console is open (accounts.start_login
  asks the CLI itself first). Signing in over a login revokes it on the
  provider's side (Codex), and a running agent on it would fail its next
  refresh. A main login is signed in from its own CLI.
* Use for new agents: where New Agent's Account picker starts. A usage
  pill's right-click sets the same thing (widgets/pill_account_menu.py),
  and `reload_registry` picks that up while the dialog is open.
* Move agents here: picked agents of that provider stop and start again on
  this account, resuming their own conversations
  (MainWindow._switch_agent_account). A working agent can't be picked.
* Rename, Forget. Forget keeps the folder and its login on disk, and is
  refused while an agent still runs on the account.
* When an agent runs out of usage (app/account_fallback.py): move it to
  another login with room by itself (on by default; off, AI Hive offers the
  move instead), move it back once its own login's limit resets (off), and
  retry a review that ran out of usage on another login (on). `options()` -> {key: bool} and `set_option(key,
  on)` are the window's (MainWindow.account_options / set_account_option).

Gemini (agy) keeps one Google login per Windows user, so its section only
says whether agy is signed in.

Layout: each provider is a panel (#AccountsSection) with Add account in its
header. The other buttons act on the selected row, so the row under the
table names that account and shows only the buttons that apply to it
(`_sync_buttons` hides the rest: a provider with only its main login shows
none). A disabled button the user can't act on read as a broken feature.
Usage turns yellow from WARN_PCT and red from FULL_PCT, so a nearly spent
login stands out before an agent hits it.

The dialog asks the window for everything about agents through three
callables, so tests drive it without a MainWindow: `agents(provider)` ->
[(ws_id, agent, workspace name)], `switch(ws_id, agent, account_id)` -> ""
or why not, `login(account)` -> "" or why not.

No em dash in any string below: this is all read by the user.
"""

from __future__ import annotations

import html
import re

from PySide6.QtCore import QEvent, QTimer, Qt
from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QDialog,
                               QDialogButtonBox,
                               QFrame, QHBoxLayout, QHeaderView, QInputDialog,
                               QLabel, QListWidget, QListWidgetItem,
                               QMessageBox, QPushButton, QScrollArea,
                               QSizePolicy, QStyledItemDelegate, QTableWidget,
                               QTableWidgetItem, QVBoxLayout, QWidget)

from .. import accounts, providers
from ..ui_theme import Palette
from .self_update_dialog import Job
from ..perf_sections import perf_section

COLUMNS = ("Account", "Signed in as", "Plan", "Usage", "Agents", "New agents")
# (key, text, tooltip) of the account fallback switches
FALLBACK_OPTIONS = (
    ("account_auto_move", "Move an agent that runs out of usage to "
     "another account with room",
     "When an agent's account runs out of usage and another of your "
     "accounts for that provider still has room, AI Hive restarts the "
     "agent there in its own conversation and asks it to carry on: the "
     "same model when that account offers it, else the strongest it offers, "
     "at the same effort. The card says where it went and why. Never while "
     "you are typing in the card. Off, AI Hive asks first."),
    ("account_switch_back", "Move agents back when their own account's "
     "limit resets",
     "An agent you moved off a spent account goes back to it, with the "
     "model it had, once that account's limit resets and the agent is "
     "idle. Each move asks whether to do this; this switch is its default "
     "and turns it on or off for all of them."),
    ("review_account_fallback", "Retry a review on another account when "
     "the reviewer runs out of usage",
     "aihive-review runs a reviewer that ran out of usage again on your "
     "other accounts for that provider, the same model when that account "
     "offers it, else the strongest it offers, at the same effort. The "
     "review output says which account and model reviewed."),
)
COL_USAGE, COL_AGENTS, COL_ACTIVE = 3, 4, 5
# usage at or above these percents reads yellow, then red
WARN_PCT, FULL_PCT = 75, 90
# the widest the Account, Plan and Usage columns grow, so a long name,
# plan or four usage windows leave room for the login (each elides, full
# text on hover)
COL_CAP_PX = {0: 180, 2: 160, COL_USAGE: 180}
_PCT = re.compile(r"(\d+(?:\.\d+)?)%")
# how often an open dialog looks for a login that a sign-in console finished
LOGIN_POLL_MS = 2000
CHECKING = "checking..."


def provider_name(key: str) -> str:
    prov = providers.get(key)
    return prov.display if prov is not None else key


def plain_tip(text: str) -> str:
    """A tooltip that shows `text` literally: Qt renders a tooltip that
    looks like markup as rich text, so a name like <b>x</b> came out bold."""
    # pre: rich text collapses runs of spaces, and a folder path keeps them
    return ("<p style='white-space:pre'>" + html.escape(text) + "</p>"
            if text else "")


def usage_peak(text: str):
    """The highest percent in a usage text ('5h 87%, 7d 16%' -> 87.0), or
    None when it names none."""
    found = [float(m) for m in _PCT.findall(text or "")]
    return max(found) if found else None


class _ElidedLabel(QLabel):
    """Plain text that shortens to the width it gets, the whole text on
    hover. The row under a table names the selected account: a long name
    widened the panel and pushed the buttons out of the window (the scroll
    area has no horizontal bar), and a name like <b>x</b> rendered as
    markup."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._full = ""
        self.setTextFormat(Qt.TextFormat.PlainText)
        # Preferred: the whole text when the row has room, shrinking
        # toward minimumSizeHint only when the buttons need the space
        self.setSizePolicy(QSizePolicy.Policy.Preferred,
                           QSizePolicy.Policy.Preferred)

    def set_full_text(self, text: str) -> None:
        self._full = text
        self.setToolTip(plain_tip(text))
        self.updateGeometry()
        self._elide()

    def full_text(self) -> str:
        return self._full

    def sizeHint(self):
        hint = super().sizeHint()
        hint.setWidth(self.fontMetrics().horizontalAdvance(self._full) + 8)
        return hint

    def minimumSizeHint(self):
        hint = super().minimumSizeHint()
        hint.setWidth(min(self.fontMetrics().horizontalAdvance(self._full),
                          60))
        return hint

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._elide()

    def _elide(self) -> None:
        self.setText(self.fontMetrics().elidedText(
            self._full, Qt.TextElideMode.ElideRight,
            max(0, self.contentsRect().width())))


class _KeepColorDelegate(QStyledItemDelegate):
    """A selected row keeps each cell's own text color. Qt paints selected
    text in the selection color, which hid a red usage on the row that is
    selected by default."""

    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        fg = index.data(Qt.ItemDataRole.ForegroundRole)
        if fg is not None:
            option.palette.setBrush(QPalette.ColorRole.HighlightedText, fg)


class _Section:
    """One provider's widgets."""

    def __init__(self, key: str):
        self.key = key
        self.title: QLabel | None = None
        self.chip: QLabel | None = None
        self.table: QTableWidget | None = None
        self.status: QLabel | None = None
        self.note: QLabel | None = None
        # the row under the table: which account the buttons act on
        self.actions: QWidget | None = None
        self.target: QLabel | None = None
        self.buttons: dict = {}
        self.rows: list = []            # accounts.Account per table row


class AccountsDialog(QDialog):
    @perf_section("dialog")
    def __init__(self, agents, switch, login, parent=None, registry=None,
                 status_reader=None, usage_reader=None, detected=None,
                 on_login=None, options=None, set_option=None,
                 on_change=None):
        super().__init__(parent)
        self.setObjectName("AccountsDialog")
        self.setWindowTitle("Accounts and integrations")
        self.setMinimumSize(760, 520)
        self.resize(840, 820)
        screen = ((parent.screen() if parent is not None else None)
                  or self.screen())
        if screen is not None:
            # leave room for the frame: Qt moves a dialog onto the screen
            # but never shrinks it, so Close could open below a 768p one
            room = screen.availableGeometry()
            self.resize(min(self.width(), room.width() - 40),
                        min(self.height(), room.height() - 80))
        self._agents = agents
        self._switch = switch
        self._login = login
        # GUI-thread report of a sign-in attempt: (account, "" or why)
        self._on_login = on_login
        # called once an account is forgotten: a review must not retry on it
        self._on_change = on_change
        self._login_job = None
        # a Refresh started later wins: results of an older one are dropped
        self._gen = 0
        self.registry = registry or accounts.Registry.load()
        self._read_status = status_reader or accounts.status
        self._read_usage = usage_reader or accounts.fetch_usage
        self._detected = detected or providers.detected
        self._installed: dict = {}
        # (provider, account id) -> accounts.Status / usage text
        self.statuses: dict = {}
        self.usages: dict = {}
        self._status_job = None
        self._usage_job = None
        self.sections: dict[str, _Section] = {}

        lay = QVBoxLayout(self)
        intro = QLabel(
            "Each provider's main login is the one its CLI uses on its own. "
            "Add an account to give a provider a second login in a folder "
            "of its own: nothing is logged out, and running agents keep "
            "theirs. Check each provider's terms before you spread one "
            "workload over several accounts.", self)
        intro.setWordWrap(True)
        intro.setObjectName("AccountsIntro")
        lay.addWidget(intro)

        scroll = QScrollArea(self)
        scroll.setObjectName("AccountsScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.viewport().setAutoFillBackground(False)
        body = QWidget()
        body.setObjectName("AccountsBody")
        self._body_lay = QVBoxLayout(body)
        self._body_lay.setContentsMargins(0, 0, 0, 0)
        self._body_lay.setSpacing(12)
        self.option_boxes: dict = {}
        if options is not None and set_option is not None:
            self._build_options(body, options(), set_option)
        for key in providers.AI_PROVIDER_KEYS:
            self._build_section(key, body)
        self._body_lay.addStretch(1)
        scroll.setWidget(body)
        lay.addWidget(scroll, 1)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        self.refresh_btn = buttons.addButton(
            "Refresh", QDialogButtonBox.ButtonRole.ActionRole)
        self.refresh_btn.setToolTip("Read every login and its usage again")
        self.refresh_btn.clicked.connect(self.refresh)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)

        self._login_seen: dict = {}
        # (provider, account id) -> plan named by its usage reading, for a
        # CLI whose files don't keep one (Grok)
        self.usage_plans: dict = {}
        self._poll = QTimer(self)
        self._poll.setInterval(LOGIN_POLL_MS)
        self._poll.timeout.connect(self._poll_logins)

        self._fill_tables()
        self.refresh()

    # ------------------------------------------------------------ building

    def _panel(self, parent) -> tuple:
        """A section's panel and its layout, added to the body."""
        panel = QFrame(parent)
        panel.setObjectName("AccountsSection")
        box = QVBoxLayout(panel)
        box.setContentsMargins(14, 10, 14, 12)
        box.setSpacing(8)
        self._body_lay.addWidget(panel)
        return panel, box

    def _build_options(self, parent, values: dict, set_option) -> None:
        panel, box = self._panel(parent)
        title = QLabel("When an agent runs out of usage", panel)
        title.setObjectName("AccountsProvider")
        box.addWidget(title)
        for key, text, tip in FALLBACK_OPTIONS:
            box_ = QCheckBox(text, panel)
            box_.setObjectName("AccountsOption")
            box_.setToolTip(tip)
            box_.setChecked(bool(values.get(key)))
            box_.toggled.connect(lambda on, k=key: set_option(k, on))
            self.option_boxes[key] = box_
            box.addWidget(box_)

    def _build_section(self, key: str, parent) -> None:
        sec = _Section(key)
        self.sections[key] = sec
        panel, box = self._panel(parent)
        head = QHBoxLayout()
        head.setSpacing(8)
        sec.title = QLabel(provider_name(key), panel)
        sec.title.setObjectName("AccountsProvider")
        head.addWidget(sec.title)
        sec.chip = QLabel(panel)
        sec.chip.setObjectName("AccountsChip")
        head.addWidget(sec.chip)
        head.addStretch(1)
        box.addLayout(head)
        if key not in accounts.SWITCHABLE:
            sec.status = QLabel(panel)
            sec.status.setObjectName("AccountsStatus")
            sec.status.setWordWrap(True)
            box.addWidget(sec.status)
            sec.note = QLabel(
                "agy keeps one Google login per Windows user, so AI Hive "
                "can't hold a second one for it. To use another Google "
                "account, sign out and in again inside agy, with no Gemini "
                "agent running.", panel)
            sec.note.setObjectName("AccountsNote")
            sec.note.setWordWrap(True)
            box.addWidget(sec.note)
            return
        table = QTableWidget(0, len(COLUMNS), panel)
        table.setObjectName("AccountsTable")
        table.setHorizontalHeaderLabels(list(COLUMNS))
        table.horizontalHeaderItem(COL_ACTIVE).setToolTip(
            "The account New Agent starts this provider's agents on.")
        table.verticalHeader().setVisible(False)
        table.verticalHeader().setDefaultSectionSize(30)
        table.setShowGrid(False)
        table.setWordWrap(False)
        # an email squeezed by a wide Usage column keeps both its ends
        table.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        table.setItemDelegate(_KeepColorDelegate(table))
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        head_view = table.horizontalHeader()
        head_view.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft
                                      | Qt.AlignmentFlag.AlignVCenter)
        head_view.setHighlightSections(False)
        head_view.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        head_view.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        # sized in _fill_tables, capped so they leave room for the login
        for col in COL_CAP_PX:
            head_view.setSectionResizeMode(
                col, QHeaderView.ResizeMode.Interactive)
        table.itemSelectionChanged.connect(lambda k=key: self._sync_buttons(k))
        sec.table = table
        box.addWidget(table)

        add = QPushButton("Add account...", panel)
        add.setObjectName("AccountsAdd")
        add.setToolTip("A new login for this provider, in a folder of its "
                       "own. A console window opens for you to sign in.")
        add.clicked.connect(lambda _c=False, k=key: self._action(k, "add"))
        sec.buttons["add"] = add
        head.addWidget(add)

        sec.actions = QWidget(panel)
        row = QHBoxLayout(sec.actions)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        sec.target = _ElidedLabel(sec.actions)
        sec.target.setObjectName("AccountsTarget")
        row.addWidget(sec.target)
        specs = (
            ("login", "Sign in", "Open this account's sign-in in a console "
             "window. Only for an account that is not signed in: signing in "
             "over a login can cut off the agents running on it."),
            ("active", "Use for new agents", "New Agent starts this "
             "provider's agents on this account."),
            ("move", "Move agents here...", "Pick agents to restart on this "
             "account. Each resumes its own conversation."),
            ("rename", "Rename...", "Change the name AI Hive shows for this "
             "account."),
            ("forget", "Forget", "Remove this account from AI Hive. Its folder "
             "and login stay on disk."),
        )
        for name, text, tip in specs:
            btn = QPushButton(text, sec.actions)
            btn.setToolTip(tip)
            btn.clicked.connect(
                lambda _c=False, k=key, n=name: self._action(k, n))
            sec.buttons[name] = btn
            row.addWidget(btn)
        row.addStretch(1)
        box.addWidget(sec.actions)

    def _fill_tables(self) -> None:
        """Rows from the registry, with whatever status and usage is known."""
        for key, sec in self.sections.items():
            installed = self._is_installed(key)
            # installed is the normal case: only a missing CLI gets a chip
            sec.chip.setText("" if installed else "not installed")
            sec.chip.setVisible(not installed)
            if sec.table is None:
                self._fill_gemini(sec)
                continue
            selected = self._selected(key)
            sec.rows = self.registry.accounts(key)
            table = sec.table
            table.setRowCount(len(sec.rows))
            active = self.registry.active(key)
            counts = self._agent_counts(key)
            for r, acc in enumerate(sec.rows):
                st = self.statuses.get((key, acc.id))
                if st is None:
                    who, plan = CHECKING, ""
                elif st.signed_in:
                    who = st.who or "signed in"
                    plan = st.plan or self.usage_plans.get((key, acc.id), "")
                else:
                    who, plan = st.note or "not signed in", ""
                usage = self.usages.get((key, acc.id), CHECKING
                                        if st is None or st.signed_in else "")
                cells = (acc.label, who, plan, usage,
                         str(counts.get(acc.id, 0)),
                         "Default" if acc.id == active else "")
                for c, text in enumerate(cells):
                    item = QTableWidgetItem(text)
                    if c == 0:
                        item.setToolTip(plain_tip(
                            f"{acc.label}\nFolder: {acc.home}"
                            if acc.home else acc.label))
                    elif c == 1 and text != CHECKING:
                        # the full login (it may be elided) and any note
                        note = st.note if st is not None else ""
                        item.setToolTip(plain_tip("\n".join(
                            t for t in dict.fromkeys((text, note)) if t)))
                    elif c in (2, COL_USAGE) and text != CHECKING:
                        item.setToolTip(plain_tip(text))
                    self._style_cell(item, c, text, st)
                    table.setItem(r, c, item)
            for col, cap in COL_CAP_PX.items():
                table.resizeColumnToContents(col)
                table.setColumnWidth(col, min(table.columnWidth(col), cap))
            table.setFixedHeight(table.horizontalHeader().height()
                                 + table.rowHeight(0) * max(1, len(sec.rows))
                                 + 2 * table.frameWidth() + 2)
            index = next((i for i, a in enumerate(sec.rows)
                          if selected is not None and a.id == selected.id), 0)
            table.selectRow(index)
            self._sync_buttons(key)

    @staticmethod
    def _style_cell(item, col: int, text: str, st) -> None:
        """Color carries the state: a reading still pending is faint, a
        login that is missing or a usage nearly spent is yellow or red, the
        default account is bold."""
        color = None
        if text == CHECKING:
            color = Palette.TEXT_FAINT
            font = item.font()
            font.setItalic(True)
            item.setFont(font)
        elif col == 1 and st is not None and not st.signed_in:
            color = Palette.YELLOW
        elif col == COL_USAGE:
            peak = usage_peak(text)
            if peak is None and text:
                color = Palette.TEXT_DIM        # why there is no number
            elif peak is not None and peak >= FULL_PCT:
                color = Palette.RED
            elif peak is not None and peak >= WARN_PCT:
                color = Palette.YELLOW
        elif col == COL_AGENTS:
            item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            if text == "0":
                color = Palette.TEXT_FAINT
        elif col == COL_ACTIVE and text:
            # bold text color: the gold accent read at 2.4:1 on the light
            # skin's selected row
            color = Palette.TEXT
            font = item.font()
            font.setWeight(QFont.Weight.DemiBold)
            item.setFont(font)
        if color:
            item.setForeground(QColor(color))

    def _fill_gemini(self, sec: _Section) -> None:
        st = self.statuses.get((sec.key, ""))
        usage = self.usages.get((sec.key, ""), "")
        if st is None:
            text = CHECKING
        elif st.signed_in:
            text = "Signed in."
        else:
            text = (st.note or "Not signed in") + "."
        if usage:
            text += f" Usage: {usage}."
        sec.status.setText(text)

    def _is_installed(self, key: str) -> bool:
        """`providers.detected`, asked once per Refresh (a PATH walk)."""
        if key not in self._installed:
            self._installed[key] = bool(self._detected(key))
        return self._installed[key]

    def _agent_counts(self, key: str) -> dict:
        counts: dict = {}
        for _ws, agent, _name in self._agents(key):
            counts[agent.spec.account] = counts.get(agent.spec.account, 0) + 1
        return counts

    # ---------------------------------------------------------- selection

    def _selected(self, key: str):
        sec = self.sections.get(key)
        if sec is None or sec.table is None:
            return None
        rows = sec.table.selectionModel().selectedRows() \
            if sec.table.selectionModel() else []
        if not rows or rows[0].row() >= len(sec.rows):
            return None
        return sec.rows[rows[0].row()]

    def reload_registry(self) -> None:
        """accounts.json changed outside the dialog (a usage pill's
        right-click picked the default for new agents): read it again, or
        the dialog's next save would write its old copy back."""
        self.registry = accounts.Registry.load(self.registry.path)
        self._fill_tables()

    def select(self, key: str, account_id: str) -> None:
        sec = self.sections[key]
        for i, acc in enumerate(sec.rows):
            if acc.id == account_id:
                sec.table.selectRow(i)

    def _sync_buttons(self, key: str) -> None:
        sec = self.sections[key]
        acc = self._selected(key)
        st = self.statuses.get((key, acc.id)) if acc is not None else None
        installed = self._is_installed(key)
        signed = st is not None and st.signed_in
        b = sec.buttons
        b["add"].setEnabled(installed)
        added = acc is not None and not acc.is_main
        # Sign in shows on an added account the check found without a
        # login, and stays disabled while a sign-in runs
        b["login"].setVisible(added and st is not None and not signed)
        b["login"].setEnabled(added and self._login_job is None
                              and installed and st is not None
                              and not signed)
        is_default = acc is not None and acc.id == self.registry.active(key)
        b["active"].setVisible(acc is not None and not is_default)
        b["active"].setEnabled(acc is not None and not is_default)
        # moving needs somewhere to move from: another account, or an
        # agent left on a forgotten one
        others = len(sec.rows) > 1 or (
            acc is not None and any(n for a_id, n in
                                    self._agent_counts(key).items()
                                    if a_id != acc.id))
        b["move"].setVisible(acc is not None and others)
        b["move"].setEnabled(acc is not None and signed and others)
        b["rename"].setVisible(added)
        b["rename"].setEnabled(added)
        b["forget"].setVisible(added)
        b["forget"].setEnabled(added)
        shown = any(not b[n].isHidden() for n in
                    ("login", "active", "move", "rename", "forget"))
        sec.target.set_full_text(f"Selected: {acc.label}"
                                 if acc is not None else "")
        sec.actions.setVisible(shown)

    # ------------------------------------------------------------ actions

    def _action(self, key: str, name: str) -> None:
        acc = self._selected(key)
        if name == "add":
            self.add_account(key)
        elif acc is None:
            return
        elif name == "login":
            self.sign_in(acc)
        elif name == "active":
            if not self.registry.set_active(key, acc.id):
                self._message("Not changed",
                              f"AI Hive could not write {self.registry.path}.")
            self._fill_tables()
        elif name == "move":
            self.move_agents(acc)
        elif name == "rename":
            label = self._ask_label("Rename account", acc.label)
            if label and not self.registry.rename(key, acc.id, label):
                self._message("Not renamed",
                              f"AI Hive could not write {self.registry.path}.")
            self._fill_tables()
        elif name == "forget":
            self.forget(acc)

    def add_account(self, key: str):
        label = self._ask_label(f"Add a {provider_name(key)} account",
                                f"Account {len(self.registry.accounts(key))}")
        if not label:
            return None
        try:
            acc = self.registry.add(key, label)
        except accounts.AccountError as exc:
            self._message("Account not added", str(exc))
            return None
        self.statuses[(key, acc.id)] = accounts.Status(False,
                                                       note="not signed in")
        self._fill_tables()
        self.select(key, acc.id)
        self.sign_in(acc)
        return acc

    def sign_in(self, acc) -> bool:
        """Start the sign-in off the GUI thread: it first asks the CLI
        whether the account has a login, which can take seconds. One at a
        time, and Sign in stays off meanwhile."""
        if self._login_job is not None:
            return False
        login = self._login
        job = Job(lambda: login(acc), self, name="ai-hive-accounts-login")
        job.finished.connect(lambda why, a=acc: self._signed_in(a, why))
        self._login_job = job.start()
        self._sync_buttons(acc.provider)
        return True

    def _signed_in(self, acc, why) -> None:
        self._login_job = None
        why = why if isinstance(why, str) else "the sign-in check failed"
        if self._on_login is not None:
            self._on_login(acc, why)
        self._sync_buttons(acc.provider)
        ok = not why
        if ok:
            self._message(
                "Sign in",
                f"A console window opened with the {provider_name(acc.provider)}"
                f" sign-in for \"{acc.label}\". Finish it there (it may open "
                f"your browser), then close that window. This list updates on "
                f"its own.", info=True)
            self._poll.start()
        else:
            self._message("Sign in",
                          f"Not signed in: {why}.")
            self.refresh()

    def forget(self, acc) -> bool:
        users = [a for _ws, a, _n in self._agents(acc.provider)
                 if a.spec.account == acc.id]
        if users:
            self._message(
                "Not forgotten",
                f"{len(users)} agent(s) run on \"{acc.label}\". Move them to "
                f"another account first.")
            return False
        if not self._confirm(
                "Forget account",
                f"AI Hive forgets \"{acc.label}\". Its folder stays on disk "
                f"with its login:\n{acc.home}"):
            return False
        ok = self.registry.forget(acc.provider, acc.id)
        if not ok:
            self._message("Not forgotten",
                          f"AI Hive could not write {self.registry.path}.")
        elif self._on_change is not None:
            self._on_change()
        self._fill_tables()
        return ok

    def move_agents(self, acc) -> list:
        """Ask which agents move, then move them. Returns the reasons the
        ones that could not move gave."""
        rows = self._agents(acc.provider)
        picked = self._pick_agents(acc, rows)
        problems = []
        for ws_id, agent in picked:
            why = self._switch(ws_id, agent, acc.id)
            if why:
                problems.append(f"{agent.spec.name}: {why}")
        if problems:
            self._message("Some agents did not move", "\n".join(problems))
        self._fill_tables()
        return problems

    # ------------------------------------------- prompts (tests replace)

    def _ask_label(self, title: str, current: str) -> str:
        text, ok = QInputDialog.getText(self, title, "Name:", text=current)
        return text.strip() if ok else ""

    def _confirm(self, title: str, text: str) -> bool:
        answer = QMessageBox.question(
            self, title, text,
            QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel)
        return answer == QMessageBox.StandardButton.Ok

    def _message(self, title: str, text: str, info: bool = False) -> None:
        (QMessageBox.information if info else QMessageBox.warning)(
            self, title, text)

    def _pick_agents(self, acc, rows) -> list:
        dlg = MoveAgentsDialog(acc, rows, self.registry, self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return []
        return dlg.picked()

    # ------------------------------------------------------------ reading

    def refresh(self) -> None:
        """Read every login (fast, files) and then every usage (network),
        both off the GUI thread."""
        self._installed.clear()
        self._gen += 1
        gen = self._gen
        targets = [(key, acc) for key in self.sections
                   for acc in self.registry.accounts(key)]
        read_status = self._read_status

        def statuses():
            # the login files as they were when read, so a sign-in that
            # lands while this runs still reads as a change afterwards
            seen = {(acc.provider, acc.id): accounts.has_login(acc)
                    for key, acc in targets if key in accounts.SWITCHABLE}
            return ({(key, acc.id): read_status(acc) for key, acc in targets},
                    seen)
        job = Job(statuses, self, name="ai-hive-accounts-status")
        job.finished.connect(lambda r, g=gen: self._on_statuses(r, g))
        self._status_job = job.start()

    def _on_statuses(self, result, gen=None) -> None:
        if gen is not None and gen != self._gen:
            return
        self._status_job = None
        seen = None
        if isinstance(result, tuple) and len(result) == 2:
            result, seen = result
        if isinstance(result, dict):
            self.statuses.update(result)
        for key, acc_id in list(self.usages):
            st = self.statuses.get((key, acc_id))
            if st is not None and not st.signed_in:
                self.usages.pop((key, acc_id), None)
        if isinstance(seen, dict):
            self._login_seen = seen
        self._fill_tables()
        self._read_usages(gen)

    def _read_usages(self, gen=None) -> None:
        targets = [(key, acc) for key in self.sections
                   for acc in self.registry.accounts(key)
                   if (st := self.statuses.get((key, acc.id))) is not None
                   and st.signed_in]
        read_usage = self._read_usage

        def usages():
            out = {}
            for key, acc in targets:
                reading = read_usage(acc)
                out[(key, acc.id)] = (accounts.usage_text(reading),
                                      str(getattr(reading, "plan", "") or ""))
            return out
        job = Job(usages, self, name="ai-hive-accounts-usage")
        job.finished.connect(lambda r, g=gen: self._on_usages(r, g))
        self._usage_job = job.start()

    def _on_usages(self, result, gen=None) -> None:
        if gen is not None and gen != self._gen:
            return
        self._usage_job = None
        if isinstance(result, dict):
            for k, (text, plan) in result.items():
                self.usages[k] = text
                if plan:
                    self.usage_plans[k] = plan
        self._fill_tables()

    def _poll_logins(self) -> None:
        """A sign-in console finished: its account has a login file now."""
        now = {(acc.provider, acc.id): accounts.has_login(acc)
               for key in self.sections if key in accounts.SWITCHABLE
               for acc in self.registry.accounts(key)}
        if now != self._login_seen and self._status_job is None:
            self._login_seen = now
            self.refresh()
        if all(now.values()):
            self._poll.stop()

    def changeEvent(self, event) -> None:
        """A theme switch while the dialog is open: the cells' state colors
        are brushes taken from the old Palette, so paint them again."""
        super().changeEvent(event)
        if event.type() == QEvent.Type.StyleChange and getattr(
                self, "sections", None) and getattr(self, "_poll", None):
            self._fill_tables()

    def done(self, r: int) -> None:
        self._poll.stop()
        super().done(r)


class MoveAgentsDialog(QDialog):
    """Tick the agents that move to `acc`. A working agent is listed but
    can't be ticked: stopping it would cut its turn off."""

    def __init__(self, acc, rows, registry, parent=None):
        super().__init__(parent)
        self.setObjectName("MoveAgentsDialog")
        self.setWindowTitle(f"Move agents to {acc.label}")
        self._acc = acc
        lay = QVBoxLayout(self)
        note = QLabel(
            f"Ticked agents stop and start again on \"{acc.label}\", each "
            f"in its own conversation. A stopped agent uses it from its next "
            f"start.", self)
        note.setWordWrap(True)
        lay.addWidget(note)
        self.list = QListWidget(self)
        self._rows = []
        for ws_id, agent, ws_name in rows:
            now = registry.find(acc.provider, agent.spec.account)
            where = now.label if now is not None else "a forgotten account"
            # an agent parked on its plan limit's menu reads as waiting, and
            # is the one most worth moving
            busy = agent.is_busy() or (agent.is_waiting()
                                       and not agent.is_limit_blocked())
            text = f"{agent.spec.name}  ({ws_name}, on {where})"
            if busy:
                text += "  working"
            item = QListWidgetItem(text, self.list)
            here = agent.spec.account == acc.id
            flags = item.flags() | Qt.ItemFlag.ItemIsUserCheckable
            if busy or here:
                flags &= ~Qt.ItemFlag.ItemIsEnabled
                item.setToolTip("Already on this account." if here else
                                "Wait until this agent has finished its turn "
                                "and answered you.")
            item.setFlags(flags)
            item.setCheckState(Qt.CheckState.Checked if not busy and not here
                               else Qt.CheckState.Unchecked)
            self._rows.append((ws_id, agent, item))
        if not rows:
            QListWidgetItem("No agents of this provider are open.", self.list)
        lay.addWidget(self.list)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                                   | QDialogButtonBox.StandardButton.Cancel,
                                   self)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)

    def picked(self) -> list:
        return [(ws_id, agent) for ws_id, agent, item in self._rows
                if item.checkState() == Qt.CheckState.Checked
                and item.flags() & Qt.ItemFlag.ItemIsEnabled]
