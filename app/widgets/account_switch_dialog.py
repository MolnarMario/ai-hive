"""The offer to move an agent that ran out of usage onto another login of
its provider (app/account_fallback.py has the rules).

With the automatic move off (Accounts and Integrations), MainWindow opens
one, non-modal, per agent, once it has read the usage of the provider's
other logins and at least one has room. With it on, the agent moves with
this dialog's first picks and no dialog (`MainWindow._auto_move`). It lists those
logins with their usage, most room first, and the model the agent would
run there: the same one when that login can run it, else the strongest the
login offers (`account_fallback.fallback_model`), with a line saying so.
The user can pick another login or model, and whether to move the agent
back once its own login's limit resets.

Nothing happens until Switch and continue. The dialog then calls
`switch(account_id, model, switch_back)`, which answers "" or why not; a
refusal stays on screen so the user can act on it (finish a draft, say)
and press again. Not now just closes it.

No em dash in any string below: this is all read by the user.
"""

from __future__ import annotations

from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog,
                               QDialogButtonBox, QFormLayout, QLabel,
                               QPushButton, QVBoxLayout)

from .. import account_fallback
from ..perf_sections import perf_section


class AccountSwitchDialog(QDialog):
    @perf_section("dialog")
    def __init__(self, agent_name: str, provider: str, provider_name: str,
                 from_label: str, reset_text: str, current_model: str,
                 candidates: list, switch, switch_back_default: bool = False,
                 catalog_of=None, parent=None):
        super().__init__(parent)
        self.setObjectName("AccountSwitchDialog")
        self.setWindowTitle(f"{agent_name}: out of usage")
        self.setMinimumWidth(460)
        self._provider = provider
        self._current = current_model
        self._candidates = list(candidates)
        self._switch = switch
        self._catalog_of = catalog_of or (
            lambda acc: account_fallback.model_catalog(provider, acc))
        self.catalog: tuple = ()
        self._suggested, self._same = current_model, True

        lay = QVBoxLayout(self)
        when = f" It resets {reset_text}." if reset_text else ""
        intro = QLabel(
            f"{agent_name} stopped: the {provider_name} account "
            f"{from_label} is out of usage.{when} Another of your "
            f"{provider_name} accounts still has room. Switching restarts "
            f"the agent there in its own conversation and asks it to carry "
            f"on.", self)
        intro.setWordWrap(True)
        intro.setObjectName("AccountSwitchIntro")
        lay.addWidget(intro)

        form = QFormLayout()
        self.account_box = QComboBox(self)
        self.account_box.setObjectName("AccountSwitchAccount")
        for cand in self._candidates:
            text = cand.account.label
            if cand.usage_text:
                text += f"  ({cand.usage_text})"
            self.account_box.addItem(text)
        form.addRow("Account", self.account_box)
        self.model_box = QComboBox(self)
        self.model_box.setObjectName("AccountSwitchModel")
        form.addRow("Model", self.model_box)
        lay.addLayout(form)

        self.model_note = QLabel(self)
        self.model_note.setObjectName("AccountSwitchNote")
        self.model_note.setWordWrap(True)
        lay.addWidget(self.model_note)

        self.back_box = QCheckBox(
            f"Move it back to {from_label} when that account's limit "
            f"resets", self)
        self.back_box.setObjectName("AccountSwitchBack")
        self.back_box.setToolTip(
            "Once the limit resets and the agent is idle, AI Hive restarts "
            "it on this account again, with the model it has now. Needs "
            "Move agents back when their limit resets on in Accounts and "
            "Integrations.")
        self.back_box.setChecked(bool(switch_back_default))
        lay.addWidget(self.back_box)

        self.error = QLabel(self)
        self.error.setObjectName("AccountSwitchError")
        self.error.setWordWrap(True)
        self.error.hide()
        lay.addWidget(self.error)

        buttons = QDialogButtonBox(self)
        self.switch_btn = QPushButton("Switch and continue", self)
        self.switch_btn.setDefault(True)
        buttons.addButton(self.switch_btn,
                          QDialogButtonBox.ButtonRole.AcceptRole)
        later = buttons.addButton("Not now",
                                  QDialogButtonBox.ButtonRole.RejectRole)
        later.setToolTip("Leave the agent where it is. With Resume on usage "
                         "reset on, it carries on when its limit resets.")
        self.switch_btn.clicked.connect(self._on_switch)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)

        self.account_box.currentIndexChanged.connect(self._fill_models)
        self.model_box.currentIndexChanged.connect(self._note_model)
        self._fill_models()

    # ------------------------------------------------------------ state

    def candidate(self):
        i = self.account_box.currentIndex()
        return self._candidates[i] if 0 <= i < len(self._candidates) else None

    def model(self) -> str:
        data = self.model_box.currentData()
        return data if isinstance(data, str) else ""

    def _fill_models(self) -> None:
        cand = self.candidate()
        self.model_box.blockSignals(True)
        self.model_box.clear()
        if cand is None:
            self.model_box.blockSignals(False)
            return
        self.catalog = tuple(self._catalog_of(cand.account))
        unavailable = account_fallback.unavailable_models(self._provider,
                                                          cand.usage)
        pick, self._same = account_fallback.fallback_model(
            self._provider, self._current, self.catalog, unavailable)
        self._suggested = pick
        values = [v for _l, v in self.catalog]
        for label, value in self.catalog:
            self.model_box.addItem(label, value)
            if value and account_fallback.model_blocked(value, unavailable):
                # that login's reading says it can't run this model now
                item = self.model_box.model().item(self.model_box.count() - 1)
                item.setEnabled(False)
        if pick not in values:
            # a model the CLI takes but the menu doesn't list
            self.model_box.addItem(pick or "Default", pick)
        self.model_box.setCurrentIndex(self.model_box.findData(pick))
        self.model_box.blockSignals(False)
        self._note_model()

    def _note_model(self) -> None:
        cand = self.candidate()
        if cand is None:
            self.model_note.setText("")
            return
        now = self.model()
        if now == self._current:
            text = "The agent keeps its model and effort."
        elif now == self._suggested and not self._same:
            was = account_fallback.model_label(self.catalog, self._current)
            text = (f"{cand.account.label} can't run {was} now, so the "
                    f"strongest model it offers is picked. The effort stays "
                    f"the same.")
        else:
            text = "The effort stays the same."
        self.model_note.setText(text)

    # ----------------------------------------------------------- action

    def _on_switch(self) -> None:
        cand = self.candidate()
        if cand is None:
            return
        why = self._switch(cand.account.id, self.model(),
                           self.back_box.isChecked())
        if why:
            self.error.setText(why)
            self.error.show()
            return
        self.accept()
