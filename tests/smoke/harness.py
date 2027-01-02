"""What every smoke test shares: the sandbox profile, check()/skip() and
their counters, the real-AI-launch guard.

Importing this module IS the sandbox setup: it points the profile env vars
at a throwaway folder, sets the offscreen Qt platform and mutes the sound. So it must be
imported before anything from `app` or PySide6, and test modules keep their
app imports inside the test functions.
"""

import contextlib
import os
import shutil
import stat
import sys
import tempfile
import time
from pathlib import Path

os.environ["QT_QPA_PLATFORM"] = "offscreen"  # must precede any Qt import
os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")

# failure DETAILS can contain terminal screen text (box drawing, prompt
# glyphs) — a cp1252 console must degrade them, never crash the suite
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
SHOTS = ROOT / "tests" / "screenshots"
SHOTS.mkdir(parents=True, exist_ok=True)

# The whole suite runs with a throwaway profile. Many app paths hang off
# USERPROFILE (~/.claude/projects, ~/.gemini, ~/.local/bin, %APPDATA%), and a
# test that forgets to redirect one of them used to write fixture transcripts
# into the user's real ~/.claude and could reach their real session file.
# Only test_lifecycle_e2e needs the real profile (a logged-in claude), and it
# borrows it through real_profile(). The provider homes that override a
# profile path go too: CODEX_HOME (process_worker, transcripts, codex_usage)
# set by the caller, as in a suite run from a Codex card, pointed the app
# away from the sandbox's ~/.codex that the fixtures write. CLAUDE_CONFIG_DIR
# and GROK_HOME (transcripts.grok_home) likewise, and GROK_AUTH_PATH
# (grok_usage.auth_path), which would hand the usage fetch the real token.
# MUSE_AUTH_PATH and XDG_CONFIG_HOME (muse_usage.auth_path) the same way.
# No other provider home variable is read by the app.
_PROFILE_VARS = ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA",
                 "CLAUDE_CONFIG_DIR", "CODEX_HOME", "GROK_HOME", "GROK_AUTH_PATH",
                 "MUSE_AUTH_PATH", "XDG_CONFIG_HOME", "TEMP", "TMP")
_REAL_PROFILE = {k: os.environ.get(k) for k in _PROFILE_VARS}
REAL_TMP = Path(tempfile.gettempdir()).resolve()
# resolved: %TEMP% can be a short 8.3 name (C:\\Users\\RUNNER~1 on a GitHub
# machine), and git answers with the long one, so no lane matched its folder
SANDBOX_HOME = Path(tempfile.mkdtemp(prefix="ai-hive-home-")).resolve()


def _set_env(values: dict) -> None:
    for k, v in values.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


_SANDBOX_PROFILE = {
    "USERPROFILE": str(SANDBOX_HOME), "HOME": str(SANDBOX_HOME),
    "APPDATA": str(SANDBOX_HOME / "AppData" / "Roaming"),
    "LOCALAPPDATA": str(SANDBOX_HOME / "AppData" / "Local"),
    "CLAUDE_CONFIG_DIR": None, "CODEX_HOME": None, "GROK_HOME": None,
    "GROK_AUTH_PATH": None, "MUSE_AUTH_PATH": None, "XDG_CONFIG_HOME": None,
    "TEMP": str(SANDBOX_HOME / "tmp"), "TMP": str(SANDBOX_HOME / "tmp"),
}
for _d in ("APPDATA", "LOCALAPPDATA", "TEMP"):
    Path(_SANDBOX_PROFILE[_d]).mkdir(parents=True, exist_ok=True)
_set_env(_SANDBOX_PROFILE)
# every test's mkdtemp lands inside the sandbox and goes with it at exit:
# before this, each run left ~40 folders in %TEMP% (4046 by 2026-09-28)
tempfile.tempdir = _SANDBOX_PROFILE["TEMP"]

# The cwd for every test agent. Never the repo: CLAUDE.md forbids test Claude
# sessions in real project folders (they pollute resume ordering), and a card
# whose cwd is the repo reads the user's LIVE transcripts, so its results
# depended on whatever conversation was running at the time.
SCRATCH_CWD = str(SANDBOX_HOME / "project")
Path(SCRATCH_CWD).mkdir()


class outside_git(contextlib.ContextDecorator):
    """For a test (as a decorator) or a block that needs a folder outside
    any git repository: makes SANDBOX_HOME's parent a
    GIT_CEILING_DIRECTORIES entry, so neither git nor lanes.find_repo_root
    walks up out of the sandbox, even from the sandbox home (~) itself.
    Without it a temp root inside a checkout made every "plain" fixture
    folder part of that checkout. Repos a fixture builds under the sandbox
    are still found: a ceiling only stops the walk going up INTO it. Scoped
    to the tests that need it, never suite-wide, and restored after."""

    def __enter__(self):
        self._old = os.environ.get("GIT_CEILING_DIRECTORIES")
        os.environ["GIT_CEILING_DIRECTORIES"] = os.pathsep.join(
            [str(SANDBOX_HOME.parent)] + ([self._old] if self._old else []))
        return self

    def __exit__(self, *exc):
        _set_env({"GIT_CEILING_DIRECTORIES": self._old})
        return False


class real_profile:
    """Borrow the user's real profile for a test that must run a real,
    logged-in claude. Everything written under it must be cleaned up by the
    test itself, in a finally. Also the only place a real AI CLI may start
    (see _guard_real_ai_launches)."""

    def __enter__(self):
        global _REAL_AI_ALLOWED
        _set_env(_REAL_PROFILE)
        _REAL_AI_ALLOWED = True

    def __exit__(self, *exc):
        global _REAL_AI_ALLOWED
        _set_env(_SANDBOX_PROFILE)
        _REAL_AI_ALLOWED = False
        return False


_REAL_AI_ALLOWED = False
REAL_AI_LAUNCHES = []   # (test-visible) every blocked launch, for the report
_AI_CLI_STEMS = {"claude", "codex", "agy", "gemini", "grok", "muse"}
# Muse cards launch the versioned binary behind muse.cmd
# (providers.resolve_muse), found on the real PATH even in the sandbox
_AI_CLI_PREFIXES = ("muse-bin-",)


def _guard_real_ai_launches():
    """Refuse, and record, any worker start whose argv runs an AI CLI outside
    real_profile(). A test agent that reached a real claude used to start one
    in the repo folder (restart() from IDLE starts the worker, add_terminal
    autostarts by default), and nothing noticed. main() turns a recorded
    launch into a FAIL."""
    from app import process_worker, pty_worker

    def guarded(real_start):
        def start(self):
            argv = [self.spec.program] + list(self.spec.effective_args())[:3]
            stems = {Path(str(a)).stem.lower() for a in argv}
            if not _REAL_AI_ALLOWED and (
                    stems & _AI_CLI_STEMS
                    or any(s.startswith(_AI_CLI_PREFIXES) for s in stems)):
                REAL_AI_LAUNCHES.append(f"{self.spec.name}: {argv[0]}")
                return
            return real_start(self)
        return start

    for cls in (pty_worker.PtyWorker, process_worker.ProcessWorker):
        cls.start = guarded(cls.start)

    # the Grok usage pill's hidden `grok models` renewal (grok_usage RENEWAL)
    # starts its CLI with Popen, outside any worker
    from app import grok_usage
    real_renew = grok_usage._renew_runner

    def renew(timeout):
        if _REAL_AI_ALLOWED:
            return real_renew(timeout)
        REAL_AI_LAUNCHES.append("grok usage renewal: grok models")
        return False

    grok_usage._renew_runner = renew

    # the model pickers' `codex debug models` and `agy models` asks
    # (providers.fetch_codex_models, fetch_gemini_models) run a CLI outside
    # any worker too. Every New Agent, New Workspace (with Lanes ticked) and
    # Reviewers dialog on a machine with that CLI asks, so they are refused
    # without failing the run: it is the dialog's own traffic, not a stray
    # agent. A test of the ask stubs _run_*_models itself.
    from app import providers
    real_models = providers._run_codex_models

    def codex_models(program, env):
        if _REAL_AI_ALLOWED:
            return real_models(program, env)
        return ""

    providers._run_codex_models = codex_models
    real_gemini = providers._run_gemini_models

    def gemini_models(program):
        return real_gemini(program) if _REAL_AI_ALLOWED else ""

    providers._run_gemini_models = gemini_models


MUTED_SOUNDS = []       # (test-visible) every sound a test tried to play


def _mute_sounds():
    """No test may reach the speakers. A test window starts with the question
    chime on, so a test agent that raised "?" rang the real chime, and the
    user went looking for an agent with a question. Runs on import, so a
    script that borrows the harness is quiet too. winsound itself is patched,
    not chime.play, so the app's own playback code still runs. MCI (the MP3
    player) loses only its `play`: chime.validate still probes real files."""
    from app import chime

    real_mci = chime._mci

    def mci(command):
        if command.split(" ", 1)[0].lower() == "play":
            MUTED_SOUNDS.append(command)
            return 0, ""
        return real_mci(command)

    chime._mci = mci
    if chime.winsound is not None:
        chime.winsound.PlaySound = (
            lambda sound, flags: MUTED_SOUNDS.append(sound))
        chime.winsound.MessageBeep = (
            lambda kind=0: MUTED_SOUNDS.append("beep"))


_mute_sounds()


POWER_ACTIONS = []      # (test-visible) what would have hit this PC


def _guard_power():
    """No test may put this PC to sleep or end the user's session."""
    from app import power_actions

    def perform(what, hwnd=0):
        POWER_ACTIONS.append(what)
        return ""
    power_actions.perform = perform


_guard_power()


PASS = 0
FAIL = 0
SKIP = 0


def skip(name, reason):
    """A check that could not run here. Counted apart from PASS, so a machine
    that skips everything never reads as green."""
    global SKIP
    print(f"[SKIP] {name} :: {reason}", flush=True)
    SKIP += 1


def check(name, cond, detail=""):
    global PASS, FAIL
    cond = bool(cond)
    line = ("[PASS] " if cond else "[FAIL] ") + name
    if detail and not cond:
        line += " :: " + str(detail)
    print(line, flush=True)
    PASS += cond
    FAIL += not cond


def run_stubbed_review(path, run_one):
    """Run the account and limit fixtures against a fixed Git snapshot.

    Probing the checkout for each fake review cost dozens of git launches,
    failed in read-only lanes and could record a fake review in a real lane.
    Keep the receipt on disk beside the fixture. The lane tests exercise
    snapshot discovery and moving refs in real temporary repositories.
    """
    from unittest.mock import patch
    from app import reviewers

    git_dir = Path(path).parent
    assert git_dir.resolve().is_relative_to(SANDBOX_HOME.resolve())

    def git_out(args, cwd):
        assert args[0] == "rev-parse"
        return {
            "--absolute-git-dir": str(git_dir),
            "HEAD": "a" * 40,
            "HEAD^{tree}": "b" * 40,
            "origin/main^{commit}": "c" * 40,
        }[args[-1]]

    saved = {k: os.environ.get(k) for k in
             (reviewers.REVIEWERS_ENV, "NoDefaultCurrentDirectoryInExePath")}
    try:
        os.environ[reviewers.REVIEWERS_ENV] = path
        with (patch.object(reviewers, "_git_out", git_out),
              patch.object(reviewers, "_run_one", run_one),
              patch.object(reviewers, "_program", lambda p, programs: "fake-" + p)):
            return reviewers.main(["--base", "origin/main"])
    finally:
        _set_env(saved)


def pump(ms):
    """Run the Qt event loop for `ms` milliseconds: timers fire, queued
    signals arrive, deferred deletes happen."""
    from PySide6.QtCore import QEventLoop, QTimer
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def resume_list_loaded(dlg, timeout_s=10.0):
    """Pump events until a New Agent dialog's resume list has arrived. The
    dialog reads it on a worker thread, so a test that reads the picker
    right after building the dialog waits here first. True when it came."""
    from PySide6.QtWidgets import QApplication
    deadline = time.monotonic() + timeout_s
    while dlg.resume_pending():
        if time.monotonic() > deadline:
            return False
        QApplication.processEvents()
        time.sleep(0.005)
    return True


def drop_windows():
    """Delete every top-level widget a test left behind. Tests show windows
    and cards and never delete them, and every app-wide restyle (a theme or
    font change, setup_application) sends events to each live widget. By
    the window tests a serial run held thousands, and test_themes took 22 s
    against 0.2 s in a fresh process. Hidden and deleted, never close()d: a
    closeEvent could open a dialog that nobody answers."""
    if "PySide6.QtWidgets" not in sys.modules:
        return
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance()
    if app is None:
        return
    for widget in app.topLevelWidgets():
        widget.hide()
        widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)


def _rmtree(path):
    """shutil.rmtree that also deletes read-only files. Git writes its
    objects read-only, and rmtree(ignore_errors=True) silently left every
    sandbox that held a repo: that is how 4150 test folders piled up in
    %TEMP%."""
    def clear_and_retry(func, failed, _exc):
        try:
            os.chmod(failed, stat.S_IWRITE)
            func(failed)
        except OSError:
            pass   # still in use: the next sweep_stale_temp gets it
    shutil.rmtree(path, onerror=clear_and_retry)


def remove_sandbox(home, wait_s=0.0):
    """Delete a throwaway profile, retrying for up to wait_s while the
    processes that had it as their cwd finish dying. Refuses anything that
    is not a direct child of the temp dir named like one, so a bad path can
    never aim this at a real folder."""
    home = Path(home).resolve()
    if home.parent != REAL_TMP or not home.name.startswith("ai-hive-home-"):
        return False
    deadline = time.monotonic() + wait_s
    while True:
        _rmtree(home)
        if not home.exists() or time.monotonic() >= deadline:
            return not home.exists()
        time.sleep(0.25)


def _remove_sandbox_home():
    """Delete this run's throwaway profile. Whatever this process's own
    agents still hold stays until the next run's sweep_stale_temp."""
    remove_sandbox(SANDBOX_HOME)


# Every folder the suite makes in the real temp dir starts with this: the
# sandboxes, and the mkdtemp folders from before the sandbox existed. The app
# names its own temp folders "aihive-...", so this never matches them.
_TEST_TEMP_PREFIX = "ai-hive-"
# No run lasts this long, so an older folder belongs to a killed or
# crashed run, never to one in progress in another lane.
STALE_TEMP_AGE_S = 6 * 3600


def sweep_stale_temp(root=None):
    """Delete test folders that runs left in the real temp dir: a killed
    run never reaches its cleanup, and a serial run can't remove a sandbox
    its own agents still use as their cwd. 4150 had piled up by
    2026-10-07. Returns how many it removed."""
    root = Path(root).resolve() if root else REAL_TMP
    cutoff = time.time() - STALE_TEMP_AGE_S
    removed = 0
    try:
        entries = list(os.scandir(root))
    except OSError:
        return 0
    for entry in entries:
        try:
            if (entry.name.startswith(_TEST_TEMP_PREFIX)
                    and entry.is_dir(follow_symlinks=False)
                    and entry.stat(follow_symlinks=False).st_mtime < cutoff
                    and Path(entry.path).resolve().parent == root):
                _rmtree(entry.path)
                removed += not os.path.exists(entry.path)
        except OSError:
            continue
    return removed


def _remove_fixture_transcripts(root=None):
    """Delete the conversation folders the suite left in the REAL
    ~/.claude/projects. test_lifecycle_e2e cleans its own in a finally; this
    sweeps what a killed run left behind, and what runs from before the
    sandbox profile wrote there (105 folders by 2026-09-24, all showing in
    Claude's /resume picker). Every such folder is named after a
    `tempfile.mkdtemp(prefix="ai-hive-...")` cwd, so it starts with the
    encoded temp dir plus "-ai-hive-", and nothing else does.

    Only folders older than STALE_TEMP_AGE_S go, like sweep_stale_temp: a
    run in another lane ending mid-e2e deleted that e2e's live transcript,
    so its reopen found no conversation and started fresh (both e2e resume
    checks failed). Returns how many it removed."""
    from app import transcripts
    if root is None:
        with real_profile():
            root = transcripts.projects_root()
    root = Path(root)
    # the REAL temp dir: mkdtemp now lands in the sandbox, whose folders all
    # sit under REAL_TMP\ai-hive-home-..., so this one prefix covers both
    prefix = transcripts.encode_project_dir(str(REAL_TMP)) + "-ai-hive-"
    cutoff = time.time() - STALE_TEMP_AGE_S
    removed = 0
    try:
        entries = list(os.scandir(root))
    except OSError:
        return 0
    for entry in entries:
        try:
            if (entry.name.startswith(prefix)
                    and entry.is_dir(follow_symlinks=False)
                    and entry.stat(follow_symlinks=False).st_mtime < cutoff):
                shutil.rmtree(entry.path, ignore_errors=True)
                removed += not os.path.exists(entry.path)
        except OSError:
            continue
    return removed
