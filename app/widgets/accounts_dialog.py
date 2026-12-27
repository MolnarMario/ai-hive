"""Accounts and Integrations: every AI provider AI Hive runs, whether its CLI
is installed and signed in, and the extra logins of each (app/accounts.py).

Opened from Options > Agents. Per provider it lists the main login and the
accounts added here, each as a card: who it is signed in as, its plan, how
many agents run on it, and a meter per usage window
(widgets/usage_meter.py), read off the GUI thread. The user can:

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
  retry a review that ran out of usage on another login (on). `options()`
  -> {key: bool} and `set_option(key, on)` are the window's
  (MainWindow.account_options / set_account_option).
* Show usage left: the same switch as Options > Show usage left, both
  ways. `usage_left()` reads it and `set_usage_left(on)` flips it for the
  whole app; the window calls `show_usage_left(on)` when it flips
  elsewhere, so the meters and the pills always say the same thing.
* Token usage: the providers' token history and its API-price value
  (widgets/usage_history_dialog.py), from each section's header for that
  provider or from the bottom row for all of them.

Gemini (agy) keeps one Google login per Windows user, so its section has
one card, and no actions.

Layout: each provider is a panel (#AccountsSection) whose header carries
the provider's icon and its name in its pill ink, the same colour as its
meters, with Add account at the right. A click on a card selects it; the
other buttons act on the selected card, so the row under the cards names
that account and shows only the buttons that apply to it (`_sync_buttons`
hides the rest: a provider with only its main login shows none). A
disabled button the user can't act on read as a broken feature.

USAGE READINGS. The top bar's pills already poll the login each one shows.
The dialog starts from those readings (`known_reading(provider, account
id)`) and only asks the network for the logins no pill reads: a second
read of the same login seconds after the pill's was what the usage
endpoints answered with "asked too often" (http 429). Refresh reads every
login again, and a login whose read fails keeps the pill's reading.

LOADING. While the logins or their usage are still being read, a notice
under the intro (widgets/loading_notice.py) says so in words and that the
cards fill in by themselves: "checking..." on each card alone read as a
window with nothing in it. It waits LOADING_DELAY_MS before it shows, so a
read that answers at once (the pills' readings) never flashes it.

The dialog asks the window for everything about agents through three
callables, so tests drive it without a MainWindow: `agents(provider)` ->
[(ws_id, agent, workspace name)], `switch(ws_id, agent, account_id)` -> ""
or why not, `login(account)` -> "" or why not.

No em dash in any string below: this is all read by the user.
"""

from __future__ import annotations

import html
import re
import time

from PySide6.QtCore import QEvent, QTimer, Qt
from PySide6.QtWidgets import (QCheckBox, QDialog, QDialogButtonBox,
                               QFrame, QHBoxLayout, QInputDialog,
                               QLabel, QListWidget, QListWidgetItem,
                               QMessageBox, QPushButton, QScrollArea,
                               QSizePolicy, QVBoxLayout, QWidget)

from .. import accounts, providers, token_usage
from ..ui_theme import Palette
from .loading_notice import LoadingNotice
from .self_update_dialog import Job
from .usage_meter import (FULL_PCT, WARN_PCT, UsageMeter, countdown,
                          provider_ink)
from .window_toggle import bring_up, close_if_open
from ..perf_sections import perf_section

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
_PCT = re.compile(r"(\d+(?:\.\d+)?)%")
# how often an open dialog looks for a login that a sign-in console finished
LOGIN_POLL_MS = 2000
CHECKING = "checking..."
# a pill's reading younger than this is reused instead of read again
KNOWN_FRESH_S = 300
# how often an open dialog moves the meters' countdowns and pace marks
CLOCK_MS = 30_000
# a read still under way this long gets the loading notice (LOADING)
LOADING_DELAY_MS = 300
LOADING_TITLE = "Checking your logins and usage..."
LOADING_DETAIL = ("AI Hive is asking each provider's CLI who is signed in and "
                  "reading each login's latest usage. This takes a few "
                  "seconds, and the page fills in by itself once the "
                  "answers come back.")
USAGE_LEFT_TIP = ("The same switch as Options > Show usage left: every "
                  "meter here and every usage pill counts down what "
                  "remains instead of counting up what you used.")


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


def usage_state(peak) -> str:
    """'full', 'warn' or '' for a used percent (None: no number)."""
    if peak is None:
        return ""
    if peak >= FULL_PCT:
        return "full"
    if peak >= WARN_PCT:
        return "warn"
    return ""


def limits_of(reading) -> tuple:
    """The windows of a usage reading that carry a number."""
    limits = getattr(reading, "limits", ()) or ()
    return tuple(lim for lim in limits
                 if isinstance(getattr(lim, "percent", None), (int, float)))


def provider_icon_label(key: str, parent, px: int = 18) -> QLabel:
    """The provider's mark (widgets/kind_icons.py) as a label, or an empty
    one for a provider with none."""
    from .kind_icons import kind_icon
    label = QLabel(parent)
    label.setObjectName("AccountsIcon")
    try:
        icon = kind_icon(key)
    except ValueError:
        icon = None
    if icon is not None and not icon.isNull():
        label.setPixmap(icon.pixmap(px, px))
    label.setFixedSize(px, px)
    return label


def _repolish(widget) -> None:
    style = widget.style()
    style.unpolish(widget)
    style.polish(widget)


class _ElidedLabel(QLabel):
    """Plain text that shortens to the width it gets, the whole text on
    hover. The row under the cards names the selected account: a long name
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


class AccountCard(QFrame):
    """One login: name, Default badge, plan, agent count, who it is signed
    in as, and a meter per usage window (or why there is no number). A
    click selects it."""

    def __init__(self, key: str, on_click=None, parent=None, on_step=None):
        super().__init__(parent)
        self.setObjectName("AccountCard")
        self.setProperty("selected", False)
        self.key = key
        self.account = None
        self._on_click = on_click
        # Up/Down: the card above or below takes the focus and the pick
        self._on_step = on_step
        if on_click is not None:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            # the cards replace a table: Tab reaches the selected one,
            # Up/Down move the pick (set_selected keeps one Tab stop)
            self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 8, 12, 10)
        lay.setSpacing(4)
        head = QHBoxLayout()
        head.setSpacing(8)
        self.name = _ElidedLabel(self)
        self.name.setObjectName("AccountName")
        head.addWidget(self.name)
        self.badge = QLabel("Default", self)
        self.badge.setObjectName("AccountBadge")
        self.badge.setToolTip("New Agent starts this provider's agents on "
                              "this account.")
        head.addWidget(self.badge)
        head.addStretch(1)
        self.plan = QLabel(self)
        self.plan.setObjectName("AccountPlan")
        self.plan.setTextFormat(Qt.TextFormat.PlainText)
        head.addWidget(self.plan)
        self.agents = QLabel(self)
        self.agents.setObjectName("AccountAgents")
        head.addWidget(self.agents)
        lay.addLayout(head)
        self.who = _ElidedLabel(self)
        self.who.setObjectName("AccountWho")
        self.who.setProperty("state", "")
        lay.addWidget(self.who)
        self.usage_note = QLabel(self)
        self.usage_note.setObjectName("AccountUsageNote")
        self.usage_note.setWordWrap(True)
        self.usage_note.setTextFormat(Qt.TextFormat.PlainText)
        lay.addWidget(self.usage_note)
        self._meter_box = QVBoxLayout()
        self._meter_box.setContentsMargins(0, 4, 0, 0)
        self._meter_box.setSpacing(6)
        lay.addLayout(self._meter_box)
        self.meters: list[UsageMeter] = []

    def mousePressEvent(self, event) -> None:
        if (self._on_click is not None
                and event.button() == Qt.MouseButton.LeftButton):
            self._on_click()
        super().mousePressEvent(event)

    def focusInEvent(self, event) -> None:
        super().focusInEvent(event)
        if self._on_click is not None:
            self._on_click()

    def keyPressEvent(self, event) -> None:
        key = event.key()
        if self._on_click is not None and key in (
                Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self._on_click()
            return
        if self._on_step is not None and key in (Qt.Key.Key_Up,
                                                 Qt.Key.Key_Down):
            self._on_step(-1 if key == Qt.Key.Key_Up else 1)
            return
        super().keyPressEvent(event)

    def tick(self) -> None:
        """Time passed: move the countdowns and pace marks."""
        for meter in self.meters:
            meter.tick()

    def set_selected(self, on: bool) -> None:
        if self._on_click is not None:
            # one Tab stop per list, like the table's: Tab leaves the
            # list from the picked card instead of picking the next
            self.setFocusPolicy(Qt.FocusPolicy.StrongFocus if on
                                else Qt.FocusPolicy.ClickFocus)
        if bool(self.property("selected")) != bool(on):
            self.setProperty("selected", bool(on))
            _repolish(self)

    def fill(self, acc, label: str, who: str, who_tip: str, missing: bool,
             plan: str, agents: int | None, is_default: bool,
             limits: tuple, note: str, show_left: bool) -> None:
        self.account = acc
        self.name.set_full_text(label)
        self.name.setToolTip(plain_tip(
            f"{label}\nFolder: {acc.home}" if acc is not None and acc.home
            else label))
        self.badge.setVisible(is_default)
        self.plan.setText(plan)
        self.plan.setToolTip(plain_tip(plan))
        self.plan.setVisible(bool(plan))
        if agents is None:
            self.agents.hide()
        else:
            self.agents.show()
            self.agents.setText("1 agent" if agents == 1
                                else f"{agents} agents")
            self.agents.setProperty("none", agents == 0)
            _repolish(self.agents)
        self.who.set_full_text(who)
        if who != CHECKING:
            self.who.setToolTip(plain_tip(who_tip or who))
        state = "checking" if who == CHECKING else (
            "missing" if missing else "")
        if self.who.property("state") != state:
            self.who.setProperty("state", state)
            _repolish(self.who)
        self.usage_note.setText(note)
        self.usage_note.setVisible(bool(note))
        self.usage_note.setProperty("checking", note == CHECKING)
        _repolish(self.usage_note)
        # one meter per window, reused while the count holds
        while len(self.meters) > len(limits):
            meter = self.meters.pop()
            self._meter_box.removeWidget(meter)
            meter.deleteLater()
        while len(self.meters) < len(limits):
            meter = UsageMeter(self.key, self)
            self.meters.append(meter)
            self._meter_box.addWidget(meter)
        for meter, limit in zip(self.meters, limits):
            meter.set_limit(limit)
            meter.set_show_left(show_left)

    def set_show_left(self, on: bool) -> None:
        for meter in self.meters:
            meter.set_show_left(on)


class _Section:
    """One provider's widgets."""

    def __init__(self, key: str):
        self.key = key
        self.panel: QFrame | None = None
        self.icon: QLabel | None = None
        self.title: QLabel | None = None
        self.chip: QLabel | None = None
        self.history: QPushButton | None = None
        self.list: QVBoxLayout | None = None     # the cards' layout
        self.cards: list[AccountCard] = []
        self.status: QLabel | None = None        # Gemini's one login
        self.note: QLabel | None = None
        # the row under the cards: which account the buttons act on
        self.actions: QWidget | None = None
        self.target: QLabel | None = None
        self.buttons: dict = {}
        self.rows: list = []            # accounts.Account per card
        self.selected_id: str | None = None


class AccountsDialog(QDialog):
    @perf_section("dialog")
    def __init__(self, agents, switch, login, parent=None, registry=None,
                 status_reader=None, usage_reader=None, detected=None,
                 on_login=None, options=None, set_option=None,
                 on_change=None, usage_left=None, set_usage_left=None,
                 known_reading=None, history_reader=None):
        super().__init__(parent)
        self.setObjectName("AccountsDialog")
        self.setWindowTitle("Accounts and Integrations")
        self.setMinimumSize(760, 520)
        self.resize(860, 860)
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
        # the pills' latest reading of a login, or None (USAGE READINGS)
        self._known_reading = known_reading
        self._history_reader = history_reader
        self._set_usage_left = set_usage_left
        self.show_left = bool(usage_left()) if usage_left is not None \
            else False
        self._installed: dict = {}
        # (provider, account id) -> accounts.Status / usage text / reading
        self.statuses: dict = {}
        self.usages: dict = {}
        self.readings: dict = {}
        self._status_job = None
        self._usage_job = None
        self._history = None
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
        self.loading = LoadingNotice(LOADING_TITLE, LOADING_DETAIL, self,
                                     compact=True)
        self.loading.hide()
        lay.addWidget(self.loading)
        self._loading_delay = QTimer(self)
        self._loading_delay.setSingleShot(True)
        self._loading_delay.setInterval(LOADING_DELAY_MS)
        self._loading_delay.timeout.connect(self._show_loading)

        scroll = QScrollArea(self)
        self._scroll = scroll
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

        bottom = QHBoxLayout()
        self.usage_left_box = QCheckBox("Show usage left", self)
        self.usage_left_box.setObjectName("AccountsUsageLeft")
        self.usage_left_box.setToolTip(USAGE_LEFT_TIP)
        self.usage_left_box.setChecked(self.show_left)
        self.usage_left_box.toggled.connect(self._usage_left_toggled)
        bottom.addWidget(self.usage_left_box)
        bottom.addStretch(1)
        self.history_btn = QPushButton("Token usage...", self)
        self.history_btn.setToolTip(
            "Tokens your agents used per day, model and effort, and what "
            "they would cost at API prices, from the CLIs' own transcripts.")
        self.history_btn.setAutoDefault(False)
        self.history_btn.clicked.connect(lambda: self.open_history(None))
        bottom.addWidget(self.history_btn)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        self.refresh_btn = buttons.addButton(
            "Refresh", QDialogButtonBox.ButtonRole.ActionRole)
        self.refresh_btn.setToolTip("Read every login and its usage again")
        self.refresh_btn.clicked.connect(lambda: self.refresh(force=True))
        buttons.rejected.connect(self.reject)
        bottom.addWidget(buttons)
        lay.addLayout(bottom)

        self._login_seen: dict = {}
        # (provider, account id) -> plan named by its usage reading, for a
        # CLI whose files don't keep one (Grok)
        self.usage_plans: dict = {}
        self._poll = QTimer(self)
        self._poll.setInterval(LOGIN_POLL_MS)
        self._poll.timeout.connect(self._poll_logins)
        self._clock = QTimer(self)
        self._clock.setInterval(CLOCK_MS)
        self._clock.timeout.connect(self._tick)
        self._clock.start()
        # (provider, account id) -> when the pill reading shown in place of
        # a failed read was taken
        self.stale_at: dict = {}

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
        sec.panel = panel
        head = QHBoxLayout()
        head.setSpacing(8)
        sec.icon = provider_icon_label(key, panel)
        head.addWidget(sec.icon)
        sec.title = QLabel(provider_name(key), panel)
        sec.title.setObjectName("AccountsProvider")
        head.addWidget(sec.title)
        sec.chip = QLabel(panel)
        sec.chip.setObjectName("AccountsChip")
        head.addWidget(sec.chip)
        head.addStretch(1)
        if key in token_usage.PROVIDERS:
            sec.history = QPushButton("Token usage...", panel)
            sec.history.setObjectName("AccountsHistory")
            sec.history.setAutoDefault(False)
            sec.history.setToolTip(
                f"Tokens your {provider_name(key)} agents used per day, "
                f"model and effort, and what they would cost at API prices.")
            sec.history.clicked.connect(
                lambda _c=False, k=key: self.open_history(k))
            head.addWidget(sec.history)
        box.addLayout(head)
        self._paint_title(sec)
        sec.list = QVBoxLayout()
        sec.list.setSpacing(8)
        box.addLayout(sec.list)
        if key not in accounts.SWITCHABLE:
            card = AccountCard(key, None, panel)
            sec.cards.append(card)
            sec.list.addWidget(card)
            sec.status = card.who
            sec.note = QLabel(
                "agy keeps one Google login per Windows user, so AI Hive "
                "can't hold a second one for it. To use another Google "
                "account, sign out and in again inside agy, with no Gemini "
                "agent running.", panel)
            sec.note.setObjectName("AccountsNote")
            sec.note.setWordWrap(True)
            box.addWidget(sec.note)
            return

        add = QPushButton("Add account...", panel)
        add.setObjectName("AccountsAdd")
        add.setAutoDefault(False)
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

    @staticmethod
    def _paint_title(sec: _Section) -> None:
        """The provider's name in its pill ink: the section, its meters and
        its pill read as one provider."""
        sec.title.setStyleSheet(f"color: {provider_ink(sec.key)};")

    def _card_texts(self, key: str, acc) -> tuple:
        """(who, who tooltip, missing login, plan, usage note, limits)."""
        st = self.statuses.get((key, acc.id))
        reading = self.readings.get((key, acc.id))
        limits = limits_of(reading)
        if st is None:
            return CHECKING, "", False, "", "", limits
        if st.signed_in:
            who = st.who or "signed in"
            plan = st.plan or self.usage_plans.get((key, acc.id), "")
        else:
            who, plan = st.note or "not signed in", ""
        tip = "\n".join(t for t in dict.fromkeys((who, st.note)) if t)
        usage = self.usages.get((key, acc.id), CHECKING if st.signed_in
                                else "")
        note = "" if limits else usage
        if note and note != CHECKING and not limits:
            note = f"Usage: {note}"
        stale = self.stale_at.get((key, acc.id))
        if limits and stale:
            note = self._stale_note(stale)
        return who, tip, not st.signed_in, plan, note, limits

    @staticmethod
    def _stale_note(at: float) -> str:
        ago = countdown(time.time() - at)
        return (f"Last read {ago} ago" if ago not in ("now", "<1m") else
                "Last read just now") + (
            "; reading it again failed. Refresh to try again.")

    def _fill_tables(self) -> None:
        """Cards from the registry, with whatever status and usage is
        known."""
        for key, sec in self.sections.items():
            installed = self._is_installed(key)
            # installed is the normal case: only a missing CLI gets a chip
            sec.chip.setText("" if installed else "not installed")
            sec.chip.setVisible(not installed)
            self._paint_title(sec)
            if key not in accounts.SWITCHABLE:
                self._fill_gemini(sec)
                continue
            selected = self._selected(key)
            sec.rows = self.registry.accounts(key)
            while len(sec.cards) > len(sec.rows):
                card = sec.cards.pop()
                sec.list.removeWidget(card)
                card.deleteLater()
            while len(sec.cards) < len(sec.rows):
                i = len(sec.cards)
                card = AccountCard(key, lambda k=key, i=i: self._click(k, i),
                                   sec.panel,
                                   on_step=lambda d, k=key, i=i:
                                   self._step(k, i, d))
                sec.cards.append(card)
                sec.list.addWidget(card)
            active = self.registry.active(key)
            counts = self._agent_counts(key)
            for card, acc in zip(sec.cards, sec.rows):
                who, tip, missing, plan, note, limits = self._card_texts(
                    key, acc)
                card.fill(acc, acc.label, who, tip, missing, plan,
                          counts.get(acc.id, 0), acc.id == active, limits,
                          note, self.show_left)
            keep = selected.id if selected is not None else None
            if keep is None or not any(a.id == keep for a in sec.rows):
                keep = sec.rows[0].id if sec.rows else None
            self._set_selected(key, keep)

    def _fill_gemini(self, sec: _Section) -> None:
        acc = accounts.main_account(sec.key)
        st = self.statuses.get((sec.key, ""))
        reading = self.readings.get((sec.key, ""))
        limits = limits_of(reading)
        usage = self.usages.get((sec.key, ""), "")
        if st is None:
            text = CHECKING
        elif st.signed_in:
            text = "Signed in"
        else:
            text = st.note or "Not signed in"
        note = "" if limits or not usage else f"Usage: {usage}"
        if limits and self.stale_at.get((sec.key, "")):
            note = self._stale_note(self.stale_at[(sec.key, "")])
        sec.cards[0].fill(acc, "Main", text, "", st is not None
                          and not st.signed_in, "", None, False, limits,
                          note, self.show_left)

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
        if sec is None or key not in accounts.SWITCHABLE:
            return None
        return next((a for a in sec.rows if a.id == sec.selected_id), None)

    def _click(self, key: str, index: int) -> None:
        sec = self.sections[key]
        if index < len(sec.rows):
            self._set_selected(key, sec.rows[index].id)

    def _step(self, key: str, index: int, delta: int) -> None:
        """Up/Down on a card: the next card takes the focus, and with it
        the selection."""
        sec = self.sections[key]
        to = index + delta
        if 0 <= to < len(sec.cards) and to < len(sec.rows):
            self._set_selected(key, sec.rows[to].id)
            sec.cards[to].setFocus(Qt.FocusReason.TabFocusReason)
            self._scroll.ensureWidgetVisible(sec.cards[to])

    def _tick(self) -> None:
        if self.stale_at:
            self._fill_tables()     # the "Last read" notes age too
        for sec in self.sections.values():
            for card in sec.cards:
                card.tick()

    def _set_selected(self, key: str, account_id) -> None:
        sec = self.sections[key]
        sec.selected_id = account_id
        for card, acc in zip(sec.cards, sec.rows):
            card.set_selected(acc.id == account_id)
        self._sync_buttons(key)

    def reload_registry(self) -> None:
        """accounts.json changed outside the dialog (a usage pill's
        right-click picked the default for new agents): read it again, or
        the dialog's next save would write its old copy back."""
        self.registry = accounts.Registry.load(self.registry.path)
        self._fill_tables()

    def select(self, key: str, account_id: str) -> None:
        sec = self.sections[key]
        if any(acc.id == account_id for acc in sec.rows):
            self._set_selected(key, account_id)

    def card(self, key: str, account_id: str):
        """The card of one login, or None."""
        sec = self.sections[key]
        if key not in accounts.SWITCHABLE:
            return sec.cards[0] if account_id == "" else None
        return next((c for c, a in zip(sec.cards, sec.rows)
                     if a.id == account_id), None)

    def _sync_buttons(self, key: str) -> None:
        sec = self.sections[key]
        if sec.actions is None:
            return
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

    # --------------------------------------------------- show usage left

    def _usage_left_toggled(self, on: bool) -> None:
        self.show_usage_left(on)
        if self._set_usage_left is not None:
            self._set_usage_left(bool(on))

    def show_usage_left(self, on: bool) -> None:
        """The switch flipped, here or in Options: every meter follows."""
        self.show_left = bool(on)
        if self.usage_left_box.isChecked() != self.show_left:
            self.usage_left_box.blockSignals(True)
            self.usage_left_box.setChecked(self.show_left)
            self.usage_left_box.blockSignals(False)
        for sec in self.sections.values():
            for card in sec.cards:
                card.set_show_left(self.show_left)

    # ------------------------------------------------------ token usage

    def open_history(self, provider: str | None) -> None:
        """The token history, for one provider or (None) all of them. One
        window at a time: a click for another provider shows that one in it,
        and a click for the one it shows closes it."""
        from .usage_history_dialog import UsageHistoryDialog
        dlg = self._history
        if dlg is not None:
            try:
                if dlg.provider == provider and close_if_open(dlg):
                    return
                dlg.set_provider(provider)
                bring_up(dlg)
                return
            except RuntimeError:        # closed: WA_DeleteOnClose freed it
                self._history = None
        dlg = UsageHistoryDialog(provider, self,
                                 reader=self._history_reader)
        dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dlg.destroyed.connect(lambda *_a: setattr(self, "_history", None))
        self._history = dlg
        dlg.show()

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

    def _known(self, key: str, acc_id: str):
        """The pills' reading of a login, when it has a number."""
        if self._known_reading is None:
            return None
        try:
            reading = self._known_reading(key, acc_id)
        except Exception:  # noqa: BLE001 - a pill's state is a hint only
            return None
        return reading if limits_of(reading) else None

    @staticmethod
    def is_fresh(reading, now: float | None = None) -> bool:
        """A pill's reading recent enough to show without reading again: a
        poller keeps its last good number through failures and while its
        pills are closed, and a window that reset since says nothing."""
        now = time.time() if now is None else now
        at = getattr(reading, "fetched_at", 0.0) or 0.0
        if now - at > KNOWN_FRESH_S:
            return False
        return not any((r := getattr(lim, "resets_at", None)) and r <= now
                       for lim in limits_of(reading))

    def refresh(self, force: bool = False) -> None:
        """Read every login (fast, files) and then every usage (network),
        both off the GUI thread. `force` (the Refresh button) reads the
        logins a pill already reads as well."""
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
        job.finished.connect(
            lambda r, g=gen, f=force: self._on_statuses(r, g, f))
        self._status_job = job.start()
        self._sync_loading()

    def is_loading(self) -> bool:
        """A read of the logins or of their usage is under way."""
        return self._status_job is not None or self._usage_job is not None

    def _sync_loading(self) -> None:
        """The loading notice follows the reads (LOADING)."""
        if not self.is_loading():
            self._loading_delay.stop()
            self.loading.hide()
        elif self.loading.isHidden() and not self._loading_delay.isActive():
            self._loading_delay.start()

    def _show_loading(self) -> None:
        if self.is_loading():
            self.loading.show()

    def _on_statuses(self, result, gen=None, force: bool = False) -> None:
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
                self.readings.pop((key, acc_id), None)
        if isinstance(seen, dict):
            self._login_seen = seen
        self._fill_tables()
        self._read_usages(gen, force)

    def _read_usages(self, gen=None, force: bool = False) -> None:
        signed = [(key, acc) for key in self.sections
                  for acc in self.registry.accounts(key)
                  if (st := self.statuses.get((key, acc.id))) is not None
                  and st.signed_in]
        known = {(key, acc.id): r for key, acc in signed
                 if (r := self._known(key, acc.id)) is not None}
        # what a failed read falls back to: the newest number shown yet,
        # the pill's or an earlier read of this dialog's
        newest = {}
        for key, acc in signed:
            k = (key, acc.id)
            options = [r for r in (known.get(k), self.readings.get(k))
                       if limits_of(r)]
            if options:
                newest[k] = max(options, key=lambda r: getattr(
                    r, "fetched_at", 0.0) or 0.0)
        fresh = {k for k, r in known.items() if self.is_fresh(r)}
        # the pills' fresh readings show at once (or a newer read of this
        # dialog's, so a number never moves back); only the rest go out
        if fresh:
            self._on_usages({k: (accounts.usage_text(newest[k]),
                                 str(getattr(newest[k], "plan", "") or ""),
                                 newest[k]) for k in fresh}, None)
        targets = [(key, acc) for key, acc in signed
                   if force or (key, acc.id) not in fresh]
        read_usage = self._read_usage

        def usages():
            out = {}
            for key, acc in targets:
                reading = read_usage(acc)
                fallback = newest.get((key, acc.id))
                stale = 0.0
                if not limits_of(reading) and fallback is not None:
                    reading = fallback   # the pill's number beats an error
                    stale = getattr(fallback, "fetched_at", 0.0) or 0.0
                out[(key, acc.id)] = (accounts.usage_text(reading),
                                      str(getattr(reading, "plan", "") or ""),
                                      reading, stale)
            return out
        if not targets:
            self._usage_job = None
            self._sync_loading()
            return
        job = Job(usages, self, name="ai-hive-accounts-usage")
        job.finished.connect(lambda r, g=gen: self._on_usages(r, g))
        self._usage_job = job.start()
        self._sync_loading()

    def _on_usages(self, result, gen=None) -> None:
        if gen is not None and gen != self._gen:
            return
        if gen is not None:
            self._usage_job = None
        if isinstance(result, dict):
            for k, value in result.items():
                text, plan = value[0], value[1]
                reading = value[2] if len(value) > 2 else None
                if len(value) > 3 and value[3]:
                    self.stale_at[k] = value[3]
                else:
                    self.stale_at.pop(k, None)
                self.usages[k] = text
                self.readings[k] = reading
                if plan:
                    self.usage_plans[k] = plan
        self._fill_tables()
        # the pills' readings (gen None) land between the status read and
        # the usage read: _read_usages syncs once it knows which comes
        # next, or a notice already up blinks out with the reads not done
        if gen is not None:
            self._sync_loading()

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
        """A theme switch while the dialog is open: the titles and meters
        take their colours from the old Palette, so paint them again."""
        super().changeEvent(event)
        if event.type() == QEvent.Type.StyleChange and getattr(
                self, "sections", None) and getattr(self, "_poll", None):
            self._fill_tables()

    def done(self, r: int) -> None:
        self._poll.stop()
        self._clock.stop()
        self._loading_delay.stop()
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
