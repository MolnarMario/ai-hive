"""The startup CLI check, running while the window opens.

The check used to hold a splash up before the window was built, and the whole
launch waited for its slowest CLI: 4.1 to 6.6 s on launches with nothing to
update (15 s on the one that installed something), because asking and
installing are one command for a self-updating CLI and that command goes
online. Only the agents of a CLI have to wait for ITS check, so now only they
do. `main.py` starts this before it builds the window, and the window, every
other agent and every other provider go on without it.

WHAT WAITS. `wait_text(provider)` is "" when a provider may run and otherwise
the line its cards show. `TerminalAgent.start` asks it, which every start
passes through, so no agent, whoever starts it, executes a file that is being
rewritten, and none of ours holds the file the check is about to replace. The
usage polls that run a CLI ask it too (`UsageSource.runs_cli`): an `agy` of
ours would read as "the CLI is in use" and skip its update on every launch.

HOW LONG. A provider is released the moment its own check ends. An updater can
hang, though, and the splash's Skip button is gone with the splash:

- a CLI whose updater never writes the file that runs
  (`cli_update.Target.side_by_side`) is released after SIDE_BY_SIDE_S, with
  its updater still working;
- for any other, after OFFER_S the card offers to start without waiting, and
  only from then on does a key do that (`skip`). Before it a key does nothing:
  people type into a card as soon as the window is up.

Nothing is ever killed: an install stopped halfway leaves a half written
binary.

THE THREAD IS MANDATORY. `gemini_usage.fetch()` on the GUI thread once froze
the whole app for about 6 s a minute. The gate runs on a `threading.Thread`
and a `QTimer` drains its `queue.Queue`, so every signal here fires on the GUI
thread. The timer needs the event loop, so what ends while the window is being
built is handed over by the first pump after it.
"""

from __future__ import annotations

import queue
import threading
import time
from collections.abc import Callable

from PySide6.QtCore import QObject, QTimer, Signal

from .. import cli_update

POLL_MS = 60
# An up-to-date CLI answers within a second or two. One still busy after this
# is probably downloading, and not every updater says so (a native Claude Code
# names the version only when it is done), so its line stops saying "checking".
QUIET_S = 5.0
SIDE_BY_SIDE_S = 15.0
OFFER_S = 60.0


class _Row:
    """One CLI still being checked."""

    def __init__(self, target, now: float):
        self.target = target
        self.since = now
        self.version = ""       # the newer version it said it is installing


class StartupUpdates(QObject):
    """Runs the gate once and says, per provider, when its agents may start.

    `store` only receives audit lines, written from the GUI thread: there is
    no reason to make session.log concurrent for a handful of them."""

    released = Signal(str)      # this provider's agents may start
    progress = Signal(str)      # its wait_text changed
    finished = Signal()         # every outcome is in

    def __init__(self, store=None, targets=None, runner=None, stream=None,
                 budget: float = cli_update.CHECK_TIMEOUT_S,
                 install_timeout: float = cli_update.INSTALL_TIMEOUT_S,
                 clock: Callable[[], float] = time.monotonic, parent=None):
        super().__init__(parent)
        self._store = store
        self._clock = clock
        self._targets = (list(targets) if targets is not None
                         else cli_update.default_targets())
        if runner is None:
            runner = cli_update.subprocess_runner
            stream = stream or cli_update.streaming_runner
        self._run = lambda put: cli_update.run_gate(
            self._targets, runner, enabled=True, on_event=put,
            budget=budget, install_timeout=install_timeout, stream=stream)
        self._events: queue.Queue = queue.Queue()
        self._rows: dict[str, _Row] = {}        # not released yet
        self._unfinished: dict[str, _Row] = {}  # no outcome yet
        self._said: dict[str, str] = {}
        self._after: dict[str, list] = {}
        self._took: list[str] = []
        self._outcomes: list = []
        self._started = 0.0
        self._timer = QTimer(self)
        self._timer.setInterval(POLL_MS)
        self._timer.timeout.connect(self.drain)

    # ------------------------------------------------------------ control ---

    def start(self) -> None:
        if not self._targets:
            return
        self._started = now = self._clock()
        for target in self._targets:
            self._rows[target.key] = _Row(target, now)
        self._unfinished = dict(self._rows)
        self._said = {key: self.wait_text(key) for key in self._rows}
        events, run = self._events, self._run

        def work():
            try:
                run(lambda kind, payload: events.put((kind, payload)))
            finally:
                # a crashed gate must still let every agent start
                events.put(("done", None))

        threading.Thread(target=work, name="ai-hive-cli-update",
                         daemon=True).start()
        self._timer.start()

    def stop(self) -> None:
        """The window is closing. An updater still running carries on."""
        self._timer.stop()

    # -------------------------------------------------------------- state ---

    def outcomes(self) -> tuple:
        return tuple(self._outcomes)

    def unfinished(self) -> tuple:
        """The providers whose updater has not ended, released or not."""
        return tuple(sorted(self._unfinished))

    def wait_text(self, provider: str) -> str:
        """Why this provider's agents may not start yet, for their cards.
        "" when they may."""
        row = self._rows.get(provider)
        if row is None:
            return ""
        label, busy = row.target.label, self._clock() - row.since
        if busy >= OFFER_S:
            return (f"still updating {label}. Press a key to start "
                    "without waiting")
        if row.version:
            return f"installing {label} {row.version}…"
        if busy >= QUIET_S:
            return f"updating {label}, this can take a while…"
        return f"checking {label} for updates…"

    def skip(self, provider: str) -> bool:
        """The user pressed a key on a waiting card. Starts that provider's
        agents once the card has offered it, and does nothing before."""
        row = self._rows.get(provider)
        if row is None or self._clock() - row.since < OFFER_S:
            return False
        self._audit(f"UPDATE-WAIT-SKIPPED {provider} by the user")
        self._release(provider)
        return True

    def after(self, provider: str, run: Callable[[], object]) -> None:
        """Call `run` once this provider's check is over, now if it is."""
        if provider in self._rows:
            self._after.setdefault(provider, []).append(run)
        else:
            self._call(run)

    def _call(self, run) -> None:
        try:
            run()
        except Exception as e:  # noqa: BLE001 - never worth a launch
            self._audit(f"UPDATE-AFTER failed: {type(e).__name__}: {e}")

    # ------------------------------------------------------------- events ---

    def drain(self) -> None:
        """Take what the gate posted, then act on the time that passed."""
        done = False
        while True:
            try:
                kind, payload = self._events.get_nowait()
            except queue.Empty:
                break
            if kind == "found":
                target, version = payload
                if target.key in self._rows:
                    self._rows[target.key].version = version
            elif kind == "outcome":
                self._outcomes.append(payload)
                self._unfinished.pop(payload.target, None)
                self._took.append(f"{payload.target}={self._ms()}")
                self._release(payload.target)
            elif kind == "audit":
                self._audit(payload)
            elif kind == "done":
                done = True
        if done:
            self._timer.stop()
            self._unfinished.clear()
            for key in list(self._rows):
                self._release(key)
            # when each CLI's check ended, counted from the check's start:
            # what the launch used to wait for (the largest)
            self._audit(f"PERF cli_updates {' '.join(self._took)} "
                        f"total={self._ms()}")
            self.finished.emit()
            return
        for key, row in list(self._rows.items()):
            if (row.target.side_by_side
                    and self._clock() - row.since >= SIDE_BY_SIDE_S):
                self._audit(f"UPDATE-WAIT-OVER {key} after "
                            f"{SIDE_BY_SIDE_S:g}s (its updater goes on)")
                self._release(key)
                continue
            text = self.wait_text(key)
            if text != self._said.get(key):
                self._said[key] = text
                self.progress.emit(key)

    def _release(self, key: str) -> None:
        if self._rows.pop(key, None) is None:
            return
        self.released.emit(key)
        for run in self._after.pop(key, ()):
            self._call(run)

    def _ms(self) -> int:
        return round((self._clock() - self._started) * 1000)

    def _audit(self, line: str) -> None:
        if self._store is None:
            return
        try:
            self._store.audit(line)
        except Exception:  # noqa: BLE001 - forensics, never fatal
            pass
