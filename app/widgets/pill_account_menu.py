"""Right-click on a usage pill: which login new agents of that provider start
on. It is the same setting as Accounts and Integrations' "Use for new
agents" (`accounts.Registry.active`), kept where the usage is.

ONLY THE DEFAULT MOVES. Running agents stay on their own logins and nothing
restarts: every agent records its own account (`AgentSpec.account`), and
`pty_worker` applies it to that agent's process alone. Moving agents that
already exist stays in Accounts and Integrations (Move agents here,
`MainWindow._switch_agent_account`).

THE PILL FOLLOWS THE PICK. A pick moves the pill to that login
(`MainWindow._follow_picked_logins`, usage_poll WHICH LOGIN), and the
reviewers of that provider and the model pickers with it, so the pill never
shows one plan while a review runs on another. What acts on the pill's
reading (Claude's plan-limit auto-continue, the review-limit clock) asks
whose it is (`UsagePoller.login`). The menu shows each login's own usage:
the pill's login's from its poller (opening the menu never asks the usage
endpoint again), the others' read off the GUI thread by MainWindow
(`accounts.fetch_usage`) and filled in with `set_usage` while the menu is
open.

A login with no login file still shows, marked "not signed in", and can be
picked: Accounts and Integrations allows it too. A Codex login kept in the
OS keyring has no file to find (`accounts.login_known` None), so its row
says nothing rather than "not signed in", and its usage isn't read (the
reader reads the file too).

Gemini (agy) keeps one login per Windows user, so its menu only says so.

Qt only, and no window: MainWindow hands in the registry, the known usage
and two callables, `pick(account_id)` and `manage()`, so tests drive the
menu directly. No em dash in any string below: this is all read by the user.
"""

from __future__ import annotations

from PySide6.QtGui import QAction, QActionGroup
from PySide6.QtWidgets import QMenu

from .. import accounts, providers

# shown for a signed-in login whose usage is still being read
READING = "reading usage..."
NOT_SIGNED_IN = "not signed in"
MANAGE = "Accounts and Integrations..."


def provider_name(key: str) -> str:
    prov = providers.get(key)
    return prov.display if prov is not None else key


def row_text(account, usage: str, signed_in) -> str:
    """'Work    5h 23%, 7d 40%': the label, then what is known about it.
    The tab puts the note in the menu's right-hand column, and a '&' in a
    label is doubled so Qt shows it instead of making a shortcut of it."""
    label = account.label.replace("&", "&&")
    note = NOT_SIGNED_IN if signed_in is False else (usage or "")
    return f"{label}\t{note}" if note else label


class PillAccountMenu(QMenu):
    """The menu for provider `key`. `usages` maps account id -> usage text
    (missing = still reading); `signed_in` maps account id -> True,
    False, or None when the files can't tell (`accounts.login_known`)."""

    def __init__(self, key: str, registry, usages: dict, signed_in: dict,
                 pick, manage, parent=None):
        super().__init__(parent)
        self.setObjectName("PillAccountMenu")
        self.key = key
        self._pick = pick
        self._signed_in = dict(signed_in)
        # account id -> its radio action
        self.rows: dict[str, QAction] = {}
        self._accounts: dict = {}
        name = provider_name(key)
        if key not in accounts.SWITCHABLE:
            note = self.addAction(f"{name} keeps one login per Windows user")
            note.setEnabled(False)
        else:
            head = self.addAction(f"New {name} agents start on")
            head.setEnabled(False)
            group = QActionGroup(self)
            group.setExclusive(True)
            active = registry.active(key)
            for acc in registry.accounts(key):
                act = QAction(self)
                act.setCheckable(True)
                act.setChecked(acc.id == active)
                act.setData(acc.id)
                group.addAction(act)
                self.addAction(act)
                self.rows[acc.id] = act
                self._accounts[acc.id] = acc
                self._set_row(acc, usages.get(acc.id, READING))
                act.triggered.connect(
                    lambda _on=False, a=acc.id: self._picked(a))
            tip = self.addAction("Running agents stay on their own login")
            tip.setEnabled(False)
        self.addSeparator()
        self.manage_action = self.addAction(MANAGE)
        self.manage_action.triggered.connect(lambda _on=False: manage())

    def _set_row(self, account, usage: str) -> None:
        act = self.rows.get(account.id)
        if act is None:
            return
        act.setText(row_text(account, usage,
                             self._signed_in.get(account.id, True)))

    def set_usage(self, account_id: str, usage: str) -> None:
        """A usage reading arrived while the menu is open."""
        acc = self._accounts.get(account_id)
        if acc is not None:
            self._set_row(acc, usage)

    def _picked(self, account_id: str) -> None:
        self._pick(account_id)
