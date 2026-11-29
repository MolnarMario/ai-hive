"""AI Hive — multi-agent control center.

Run with the project venv (or double-click "AI Hive.bat" / "AI Hive.lnk"):
    .venv\\Scripts\\python.exe main.py
"""

import datetime
import json
import os
import re
import sys
import time

_STARTED = time.perf_counter()  # PERF startup's fallback zero

_REPO_DIR = os.path.dirname(os.path.abspath(__file__))
_PIP_COMMAND = ".venv\\Scripts\\python.exe -m pip install -r requirements.txt"


def _fatal(message: str) -> None:
    """Report a startup failure even without a console (pythonw launch)."""
    print(message, file=sys.stderr)
    if sys.platform == "win32" and not os.environ.get("AI_HIVE_NO_MSGBOX"):
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, message, "AI Hive",
                                             0x10)  # MB_ICONERROR
        except Exception:
            pass
    sys.exit(1)


# ---- any startup exception gets a message ----------------------------------
# AI Hive.bat launches pythonw: an exception before the window exists would
# exit with no window and no message. Everything from the app imports to the
# event loop goes through `_startup_failed`, which names the error, the log
# file with its traceback and, for a missing package, the command that
# installs it. SystemExit passes through (only Exception is caught).

def _app_data_dir() -> str:
    """The folder SessionStore keeps session.json in (Qt's AppDataLocation
    for organization AIHive and application AI Hive), found without Qt."""
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    return os.path.join(base, "AIHive", "AI Hive")


def _is_missing_package(exc: BaseException) -> bool:
    """An import of a third-party module failed: requirements.txt is not
    (fully) installed in this interpreter."""
    if not isinstance(exc, ImportError):
        return False
    top = (exc.name or "").split(".")[0]
    return bool(top) and top not in ("app", "main") \
        and top not in sys.stdlib_module_names


def _write_startup_log(exc: BaseException, folder: str | None = None) -> str:
    """Append `exc`'s traceback to startup-error.log next to session.log.
    Returns its path, or "" when nothing could be written. Best effort."""
    import tempfile
    import traceback
    text = "".join(traceback.format_exception(exc))
    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for where in (folder or _app_data_dir, tempfile.gettempdir):
        try:
            where = where() if callable(where) else where
            path = os.path.join(where, "startup-error.log")
            os.makedirs(where, exist_ok=True)
            big = os.path.isfile(path) and os.path.getsize(path) > 256 * 1024
            with open(path, "w" if big else "a", encoding="utf-8") as f:
                f.write(f"{stamp} pid={os.getpid()}\n{text}\n")
            return path
        except (OSError, ValueError):   # gettempdir raises when none is usable
            continue
    return ""


def _startup_failure_message(exc: BaseException, log_path: str = "") -> str:
    text = f"AI Hive could not start.\n\n{type(exc).__name__}: {exc}"
    if _is_missing_package(exc):
        text += ("\n\nA Python package AI Hive needs is missing or out of "
                 "date. To install it, open a terminal in the AI Hive folder"
                 f"\n({_REPO_DIR}) and run:\n    {_PIP_COMMAND}")
    if log_path:
        text += f"\n\nThe full error is in:\n{log_path}"
    return text


def _startup_failed(exc: BaseException, log_dir: str | None = None) -> None:
    """Report a startup exception and exit (`_fatal`)."""
    _fatal(_startup_failure_message(exc, _write_startup_log(exc, log_dir)))


def _single_instance_guard(
        name: str = "Local\\ai-hive-single-instance") -> "object | None":
    """Return a held handle if we're the only instance, else None.

    A second instance would race the session file (last writer wins) and
    silently clobber agents the running instance hasn't saved yet — this is
    how workspace agents have been lost. A kernel named mutex is atomic:
    no probe timeout to race, no listen() result to forget to check, and the
    OS destroys it automatically when the owning process dies (no stale-lock
    state after a crash). Fails CLOSED: if exclusivity can't be proven, we
    refuse to run rather than risk the user's session."""
    if sys.platform != "win32":
        return object()  # non-Windows dev run; no mutex namespace
    import ctypes
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateMutexW(None, False, name)
    already = kernel32.GetLastError() == 183  # ERROR_ALREADY_EXISTS
    if not handle:
        return None  # can't verify exclusivity -> fail closed
    if already:
        kernel32.CloseHandle(handle)
        return None  # another instance holds it
    return handle  # held (never closed) for the life of this process


# the self-update module's RESTART_FLAG. The launch must not import it (no git
# before the window, a smoke check), so the flag is spelled out here too
RESTART_FLAG = "--restarted"
RESTART_WAIT_S = 300.0  # the old window's final save, backups and teardown
RESTART_GRACE_S = 2.0   # its process gone, the mutex may lag a moment


def _restarted_from(argv: list) -> "int | None":
    """The pid after `--restarted`: the AI Hive that started this one."""
    try:
        return int(argv[argv.index(RESTART_FLAG) + 1])
    except (ValueError, IndexError):
        return None


def _process_watch(pid: "int | None"):
    """A callable that says whether process `pid` still runs. It holds the
    process handle, so a pid Windows hands out again later never looks
    alive. Without a pid, or off Windows, it always says yes and only the
    timeout ends the wait."""
    if pid is None or sys.platform != "win32":
        return lambda: True
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.WaitForSingleObject.restype = wintypes.DWORD
    handle = k32.OpenProcess(0x00100000, False, pid)   # SYNCHRONIZE
    if not handle:
        return lambda: False                           # already gone
    return lambda: k32.WaitForSingleObject(handle, 0) == 0x102  # WAIT_TIMEOUT


def _await_single_instance(old_alive=lambda: True,
                           timeout_s: float = RESTART_WAIT_S,
                           poll_s: float = 0.25) -> tuple:
    """`_single_instance_guard`, retried while the AI Hive that restarted us
    closes (`--restarted <pid>`, from the Restart to update button). Returns
    `(handle, why)`. It still fails closed: each try is the same atomic
    mutex, and only a try that owns it alone returns a handle. `why` is
    "taken" when the old process ended and another AI Hive holds the mutex
    (the user opened one by hand meanwhile), else "timeout"."""
    deadline = time.monotonic() + timeout_s
    gone = False
    while True:
        guard = _single_instance_guard()
        if guard is not None:
            return guard, ""
        if not gone and not old_alive():
            gone = True
            deadline = min(deadline, time.monotonic() + RESTART_GRACE_S)
        if time.monotonic() >= deadline:
            return None, "taken" if gone else "timeout"
        time.sleep(poll_s)


def _claim_instance(argv: list) -> "object | None":
    """The held single-instance handle. None means the user opened AI Hive
    by hand while a restart waited, so this one exits quietly. Any other
    failure to own the mutex is fatal (it fails closed)."""
    # a restart waits for the old window to finish closing: it saves the
    # session this launch is about to load
    if RESTART_FLAG in argv[1:]:
        guard, why = _await_single_instance(
            _process_watch(_restarted_from(argv)))
        if why == "taken":
            return None  # the user opened AI Hive by hand meanwhile: it runs
        if guard is None:
            _fatal("AI Hive could not restart.\n\nThe previous AI Hive "
                   f"window was still open after {int(RESTART_WAIT_S // 60)} "
                   "minutes. Close it, then open AI Hive again.")
    else:
        guard = _single_instance_guard()
    if guard is None:
        _fatal("AI Hive is already running.\n\nOnly one instance can run at a "
               "time (a second would overwrite the first's saved session). "
               "Use the window that's already open.")
    return guard


# ---- an update whose package install did not finish -------------------------
# The updater merges first and runs pip second. Before that merge it writes
# this marker into the checkout's git dir, and clears it once pip succeeds,
# so a pip that failed or was cut off is found here, BEFORE the new code is
# imported. Stdlib only, and no git (the launch runs none): HEAD is read
# from the git dir's files. The updater module spells the same name as
# PENDING_MARKER; a smoke check keeps the two equal.
_PENDING_MARKER = "aihive-update-pending.json"


def _git_dir(repo: str) -> str:
    """The checkout's own git dir, or "". A worktree's `.git` is a file."""
    dot = os.path.join(repo, ".git")
    if os.path.isdir(dot):
        return dot
    try:
        with open(dot, encoding="utf-8") as f:
            head = f.readline().strip()
    except (OSError, ValueError):   # ValueError: a pointer not in UTF-8
        return ""
    if not head.startswith("gitdir:"):
        return ""
    path = head[len("gitdir:"):].strip()
    path = path if os.path.isabs(path) else os.path.join(repo, path)
    return os.path.normpath(path) if os.path.isdir(path) else ""


def _read_text(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except (OSError, ValueError):
        return ""


_SHA_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def _resolve_head(repo: str) -> str:
    """The commit HEAD names, read from the loose ref or packed-refs, or ""
    when it cannot be told without git."""
    gd = _git_dir(repo)
    if not gd:
        return ""
    head = _read_text(os.path.join(gd, "HEAD")).strip()
    if not head.startswith("ref:"):
        return head if _SHA_RE.fullmatch(head) else ""
    ref = head[len("ref:"):].strip()
    common = _read_text(os.path.join(gd, "commondir")).strip()
    common = os.path.normpath(os.path.join(gd, common)) if common else gd
    for folder in dict.fromkeys((gd, common)):
        sha = _read_text(os.path.join(folder, *ref.split("/"))).strip()
        if _SHA_RE.fullmatch(sha):
            return sha
    for line in _read_text(os.path.join(common, "packed-refs")).splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == ref and _SHA_RE.fullmatch(parts[0]):
            return parts[0]
    return ""


def _startup_audit(message: str, folder: str | None = None) -> None:
    """One line in session.log, the format SessionStore writes. Best effort."""
    folder = folder or _app_data_dir()
    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "session.log"), "a",
                  encoding="utf-8") as f:
            f.write(f"{stamp} pid={os.getpid()} {message}\n")
    except OSError:
        pass


def _pending_install(repo: str, audit=None) -> "dict | None":
    """The marker when its install still has to run: HEAD is exactly the
    commit it moved to. A marker that does not match (the merge failed
    after it was written, HEAD moved on since, or HEAD cannot be read
    without git) is discarded with an audit line."""
    audit = audit or _startup_audit
    gd = _git_dir(repo)
    path = os.path.join(gd, _PENDING_MARKER) if gd else ""
    if not path or not os.path.isfile(path):
        return None
    try:
        marker = json.loads(_read_text(path) or "null")
    except ValueError:
        marker = None
    to = marker.get("to") if isinstance(marker, dict) else None
    # "owed": the commit an earlier, skipped install is still due for,
    # while a later update's merge has not landed yet
    owed = marker.get("owed") if isinstance(marker, dict) else None
    wanted = {c.strip().lower() for c in (to, owed) if isinstance(c, str)}
    head = _resolve_head(repo)
    if not isinstance(to, str) or not head or head not in wanted:
        audit(f"UPDATE-PENDING discard to={to!r} head={head or '?'}")
        try:
            os.remove(path)
        except OSError:
            pass
        return None
    marker["path"] = path
    return marker


def _pip_argv(repo: str) -> list:
    """The checkout's own venv python, which AI Hive.bat runs, whatever
    interpreter opened main.py (a double-click may use the system one).
    Else the console python next to this one (pythonw's output is
    invisible)."""
    venv = os.path.join(repo, ".venv", "Scripts", "python.exe")
    if os.path.isfile(venv):
        return [venv, "-m", "pip", "install", "--disable-pip-version-check",
                "-r", os.path.join(repo, "requirements.txt")]
    exe = sys.executable or "python"
    folder, name = os.path.split(exe)
    if name.lower() == "pythonw.exe" and os.path.isfile(
            os.path.join(folder, "python.exe")):
        exe = os.path.join(folder, "python.exe")
    return [exe, "-m", "pip", "install", "--disable-pip-version-check",
            "-r", os.path.join(repo, "requirements.txt")]


def _run_pip(argv: list, repo: str) -> int:
    """Run pip in a console window of its own, so its progress shows."""
    import subprocess
    flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
    try:
        return subprocess.run(argv, cwd=repo, creationflags=flags).returncode
    except (OSError, ValueError, subprocess.SubprocessError):
        return 127


def _ask_pending_install(message: str) -> str:
    """"install", "skip" or "quit". Without a message box to ask in (tests,
    or not Windows) nothing is installed: the marker stays, and a failed
    import names the pip command."""
    if sys.platform != "win32" or os.environ.get("AI_HIVE_NO_MSGBOX"):
        return "skip"
    try:
        import ctypes
        answer = ctypes.windll.user32.MessageBoxW(
            None, message, "AI Hive", 0x3 | 0x30)  # YESNOCANCEL, WARNING
    except Exception:
        return "skip"
    return {6: "install", 7: "skip"}.get(answer, "quit")


def _retry_pending_install(repo: str, marker: dict, audit=None,
                           ask=None, run=None) -> str:
    """Offer the package install the last update did not finish. Returns
    "installed" (marker cleared), "failed" (marker kept for the next
    launch), "skipped" or "quit"."""
    audit = audit or _startup_audit
    ask = ask or _ask_pending_install
    run = run or _run_pip
    since = marker.get("time") or "an earlier update"
    choice = ask(
        "AI Hive was updated, but installing the Python packages the new "
        f"version needs did not finish ({since}).\n\n"
        "Yes: install them now. A window shows the progress, and it can "
        "take a few minutes.\n"
        "No: start AI Hive without them. It may not start, or parts of it "
        "may not work.\n"
        "Cancel: quit.")
    audit(f"UPDATE-PENDING to={marker.get('to')} choice={choice}")
    if choice != "install":
        return choice if choice == "quit" else "skipped"
    rc = run(_pip_argv(repo), repo)
    if rc != 0:
        audit(f"UPDATE-PENDING pip failed rc={rc}")
        return "failed"
    try:
        os.remove(marker["path"])
    except (OSError, KeyError):
        pass
    audit("UPDATE-PENDING pip ok, marker cleared")
    return "installed"


def _settle_pending_install(repo: str) -> "object | None":
    """Run at launch before Qt and the app are imported. Returns the
    single-instance handle it had to claim first (pip must not replace
    packages a running AI Hive has loaded), or None when there was no
    marker."""
    gd = _git_dir(repo)
    if not gd or not os.path.isfile(os.path.join(gd, _PENDING_MARKER)):
        return None
    # claim the mutex BEFORE judging the marker: a running AI Hive writes
    # it just before its merge moves HEAD, and a second launch in between
    # would discard it as stale
    guard = _claim_instance(sys.argv)
    if guard is None:
        sys.exit(0)
    marker = _pending_install(repo)
    if marker is None:
        return guard
    outcome = _retry_pending_install(repo, marker)
    if outcome == "quit":
        sys.exit(0)
    if outcome == "failed":
        _fatal("Installing the Python packages AI Hive needs failed.\n\n"
               "Check your internet connection, then open AI Hive again, or "
               "open a terminal in the AI Hive folder\n"
               f"({repo}) and run:\n    {_PIP_COMMAND}\n\n"
               "To start AI Hive without them, open it again and choose No.")
    return guard


_EARLY_GUARD = None
if __name__ == "__main__":
    try:
        _EARLY_GUARD = _settle_pending_install(_REPO_DIR)
    except Exception as e:
        _startup_failed(e)


# Qt only now: a pending install may be the one that upgrades PySide6,
# and a Qt imported first would lock the files pip must replace
try:
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QFontDatabase, QGuiApplication
    from PySide6.QtWidgets import QApplication
except Exception as e:
    if not (isinstance(e, ModuleNotFoundError) and e.name == "PySide6"):
        # PySide6 is there but broken (a DLL that will not load, a
        # half-finished upgrade): name the error and keep the traceback
        if __name__ != "__main__":
            raise
        _startup_failed(e)
    _fatal(
        "PySide6 is not installed for this Python interpreter.\n\n"
        "This happens when main.py is opened with the system Python "
        "(e.g. by double-clicking it) instead of the project's .venv.\n\n"
        "Launch AI Hive with \"AI Hive.bat\" (or the \"AI Hive\" shortcut) "
        "in this folder, or run:\n"
        "    .venv\\Scripts\\python.exe main.py\n\n"
        "To (re)install dependencies:\n"
        "    .venv\\Scripts\\python.exe -m pip install -r requirements.txt"
        + (f"\n\nThe full error is in:\n{_log}"
           if (_log := _write_startup_log(e)) else ""))


# The launch runs no git: AI Hive updates itself in the background once the
# window is up (MainWindow.start_app_update_checks). The imports' time waits
# for the session store in main(), for the PERF startup line.
_t = time.perf_counter()
try:
    from app import custom_fonts
    from app import perf_audit
    from app import ui_theme
    from app.process_worker import AgentKind, build_spec
    from app.pty_worker import HAS_CONPTY, ensure_windowless_console
    from app.session_store import SessionStore
    from app.ui_theme import build_qss
    from app.widgets.main_window import MainWindow
    from app.workspace_manager import WorkspaceManager
except Exception as e:
    if __name__ != "__main__":
        raise       # imported (the suite): the caller reports it
    _startup_failed(e)
_STARTUP_IMPORTS_S = time.perf_counter() - _t
del _t


def _app_icon():
    """Window/taskbar icon: the bundled multi-resolution .ico (baked from
    app/assets/icons/app_logo.png by generate_app_icon.py) so the SAME
    artwork appears in the title bar, the taskbar while running, and — once
    the shortcut's IconLocation points at it too — the pinned taskbar slot.
    Falls back to the raw source PNG, then a runtime-painted placeholder, if
    the .ico asset hasn't been (re)generated yet."""
    from PySide6.QtGui import QIcon

    base_dir = os.path.dirname(os.path.abspath(__file__))
    ico_path = os.path.join(base_dir, "app", "assets", "icons", "app_icon.ico")
    if os.path.isfile(ico_path):
        return QIcon(ico_path)

    logo_path = os.path.join(base_dir, "app", "assets", "icons", "app_logo.png")
    if os.path.isfile(logo_path):
        return QIcon(logo_path)

    from PySide6.QtCore import QRectF
    from PySide6.QtGui import QColor, QFont, QPainter, QPixmap

    from app.ui_theme import Palette

    pixmap = QPixmap(64, 64)
    pixmap.fill(QColor("transparent"))
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setBrush(QColor(Palette.BG_PANEL))
    painter.setPen(QColor(Palette.BORDER))
    painter.drawRoundedRect(QRectF(1, 1, 62, 62), 12, 12)
    painter.setPen(QColor(Palette.ACCENT_ORANGE))
    painter.setFont(QFont("Segoe UI Symbol", 34, 700))
    painter.drawText(pixmap.rect(), 0x84, "⬡")  # AlignCenter
    painter.end()
    return QIcon(pixmap)


def _load_bundled_fonts() -> None:
    """Register the bundled fonts: the manuscript ones (Cinzel/EB Garamond/
    Spectral) so themes that name them resolve exactly instead of falling
    back to a system serif, and the mono families Options > Terminal font
    offers (ui_theme.TERMINAL_FONTS). Best-effort: missing files just mean
    the fallback chain kicks in. Their licenses are in fonts/licenses."""
    from PySide6.QtGui import QFontDatabase
    fonts_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "app", "assets", "fonts")
    if not os.path.isdir(fonts_dir):
        return
    for name in os.listdir(fonts_dir):
        if name.lower().endswith((".ttf", ".otf")):
            QFontDatabase.addApplicationFont(os.path.join(fonts_dir, name))


def _name_application(app: QApplication) -> None:
    # SessionStore() finds its folder by these names
    app.setOrganizationName("AIHive")
    app.setApplicationName("AI Hive")


def _instant_popups() -> None:
    """Menus and combo lists appear in one frame. Qt fades a QMenu in and
    scrolls a QComboBox list down for about 140 ms (sampled off the screen
    with the effects on and off); neither animates on close, so the open is
    the only part to cut. The effects are process-wide flags and the style
    does not matter: Fusion honours them like any other."""
    for effect in (Qt.UIEffect.UI_AnimateMenu, Qt.UIEffect.UI_FadeMenu,
                   Qt.UIEffect.UI_AnimateCombo):
        QApplication.setEffectEnabled(effect, False)


def setup_application(app: QApplication, ui: dict | None = None,
                      fonts_dir: str | None = None) -> None:
    """`ui` is the saved session's "ui" dict. Its theme and console font
    (size, terminal font, letter spacing) go live here, before any widget
    exists, so the window is built in them and this is the launch's only
    app stylesheet. Applied after the window was built, theme and font size
    cost 4.5 s of restyling and a full replay per card, and
    MainWindow._restore_ui_state still does that for a session whose values
    aren't active yet (the suite's path). `fonts_dir` holds the fonts the
    user loaded (app/custom_fonts.py), registered before the saved terminal
    font is read so a custom pick resolves."""
    _name_application(app)
    app.setStyle("Fusion")  # stable base for QSS on Windows
    _instant_popups()
    app.setWindowIcon(_app_icon())
    _load_bundled_fonts()
    if fonts_dir:
        custom_fonts.load_dir(fonts_dir)
    chrome = "Inter" if "Inter" in QFontDatabase.families() else "Segoe UI"
    app.setProperty("chromeFamily", chrome)  # reused by live font rescaling
    if ui:
        # the saved_* readers turn a hand-edited value into the default
        tid = ui_theme.saved_theme_id(ui)
        if tid:
            ui_theme.apply_theme(tid)
        px = ui_theme.saved_console_px(ui)
        if px:
            ui_theme.CONSOLE_FONT_PX = px
        # Options > Terminal font and Letter spacing: every card is then
        # built and replayed once, with the cell these give
        ui_theme.TERMINAL_FONT = ui_theme.saved_terminal_font(ui)
        ui_theme.TERMINAL_LETTER_PX = ui_theme.saved_letter_px(ui)
    app.setStyleSheet(build_qss(chrome))


def create_main_window(store: SessionStore | None = None,
                       session: dict | None = None) -> MainWindow:
    """Factory used by both __main__ and the offscreen smoke test. `session`
    is what main() already loaded from `store`; without it the factory loads
    it itself."""
    store = store or SessionStore()
    manager = WorkspaceManager()
    if session is None:
        session = store.load()
    manager.load_session_dict(session)

    # snapshot every pinned conversation BEFORE any agent launches: whatever
    # a resume might do to Claude's one-and-only transcript file, the copy
    # taken here survives it (a concurrent resume once truncated one). It
    # copies on a worker while the window builds, from pins read here, and
    # TerminalAgent.start() waits for it, so no start can come first.
    from app import transcripts
    transcripts.start_backup(transcripts.backup_entries(manager.all_agents()),
                             str(store.path.parent / "transcripts"))

    # ...and give every restored pty agent back the screen it had at close,
    # BEFORE the window builds its cards: TerminalCard replays pty_replay()
    # in its constructor, so seeding after this point would leave the launch
    # cards blank and only paint on a later retile. An agent about to
    # autostart is seeded too — its conversation is on screen from the first
    # frame instead of after the TUI finishes drawing.
    from app import screen_snapshot
    for agent in manager.all_agents():
        if getattr(agent, "is_pty", False):
            agent.seed_pty_replay(screen_snapshot.load(
                str(store.path.parent), agent.spec.cwd, agent.spec.session_id))

    first_run = not manager.workspaces
    if first_run:
        ws = manager.create_workspace("Workspace 1")
        manager.set_active(ws.id)

    window = MainWindow(manager, store, session=session)

    if first_run:
        agent = manager.add_terminal(
            ws.id, build_spec(AgentKind.POWERSHELL, "Agent 1",
                              cwd=ws.project_path, pty=HAS_CONPTY),
            autostart=False)
        agent.autostart_on_restore = True
    else:
        from app.providers import RESUME_PROVIDERS
        for ws in manager.workspaces:
            for agent in ws.agents:
                # everything that was running comes back in EVERY workspace,
                # and every restored Claude/Gemini agent reclaims its prior
                # conversation (--resume <id>) on its NEXT start — whether that
                # is the launch autostart or a later press-any-key wake.
                # resume is one-shot: consumed at first start, so a manual
                # restart after that is a deliberate fresh session. A laned
                # agent with no pin is the exception: it was moved into its
                # lane (Restart in own lane) and closed before its first
                # start there, so it has no conversation of its own and
                # starts fresh rather than trying `--continue`.
                if (agent.spec.provider in RESUME_PROVIDERS
                        and not (agent.spec.lane and not agent.spec.session_id)):
                    agent.spec.resume = True
                    # this resume is a RESTORE: verify the pinned conversation
                    # still exists, and start fresh when the agent was closed
                    # before Claude wrote one (--resume would print "No
                    # conversation found")
                    agent._verify_resume_target = True
                if agent.autostart_on_restore:
                    agent.notice("[resuming previous session…]")
                else:
                    agent.notice("[session restored; press any key to start]")
    return window


def _set_app_user_model_id() -> None:
    """Give the process its own AppUserModelID (AUMID) instead of inheriting
    the shared 'python'/'pythonw' one. Windows taskbar pinning/grouping keys
    off this id: without an explicit one, a pinned shortcut and the running
    process don't reliably match, so launching opens a SEPARATE unmerged
    taskbar icon (to the left of the pinned one) instead of attaching to the
    pinned slot the way Chrome/Claude do (they set this at install time).
    Must run before any window is created — first thing in main()."""
    if sys.platform != "win32":
        return
    import ctypes
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            "AIHive.DesktopApp")
    except Exception:
        pass


def _register_relaunch_properties(hwnd: int) -> None:
    """Stamp the main window with its own relaunch command/icon/name via the
    Windows property store, so ANY future 'Pin to taskbar' — including one
    done by right-clicking the running window, which is how a user actually
    pins it — captures the right thing.

    Without this, Windows builds a pin by inspecting the OWNING PROCESS
    image directly. Since Python 3.13's venv `pythonw.exe` is a lightweight
    redirector that re-execs the base interpreter as a CHILD process, the
    window's owning process is the BASE interpreter with no arguments —
    Windows pinned a shortcut straight to `pythonw.exe` with no `main.py`
    argument and no icon (verified live: it produced a 'Python.lnk' pin that
    doesn't even relaunch AI Hive, and periodically got shown INSTEAD of the
    live window's icon, which is what made the taskbar icon appear to
    randomly revert to the generic Python icon mid-session even though the
    live window's own HICON never changed). Setting these RelaunchCommand/
    RelaunchIconResource/RelaunchDisplayNameResource properties gives
    Windows an explicit answer instead of guessing from process ancestry —
    the same mechanism installed apps like Chrome set up at install time.
    Best-effort: requires pywin32 and Vista+ shell APIs, never fatal."""
    if sys.platform != "win32":
        return
    try:
        from win32com.propsys import propsys

        base_dir = os.path.dirname(os.path.abspath(__file__))
        venv_pythonw = os.path.join(base_dir, ".venv", "Scripts", "pythonw.exe")
        icon_path = os.path.join(base_dir, "app", "assets", "icons",
                                 "app_icon.ico")
        if not os.path.isfile(venv_pythonw):
            return  # not the documented launch layout; nothing safe to set

        main_py = os.path.join(base_dir, "main.py")
        relaunch_command = f'"{venv_pythonw}" "{main_py}"'
        relaunch_icon = f"{icon_path},0" if os.path.isfile(icon_path) else \
            f"{venv_pythonw},0"

        store = propsys.SHGetPropertyStoreForWindow(hwnd)
        for name, value in (
            ("System.AppUserModel.ID", "AIHive.DesktopApp"),
            ("System.AppUserModel.RelaunchCommand", relaunch_command),
            ("System.AppUserModel.RelaunchDisplayNameResource", "AI Hive"),
            ("System.AppUserModel.RelaunchIconResource", relaunch_icon),
        ):
            key = propsys.PSGetPropertyKeyFromName(name)
            store.SetValue(key, propsys.PROPVARIANTType(value))
        store.Commit()
    except Exception:
        pass


def _show_session_notice(window, text: str) -> None:
    """Tell the user once, over the window, that the saved session could not
    be read (SessionStore.load_notice). Not modal: the launch goes on."""
    from PySide6.QtWidgets import QMessageBox
    box = QMessageBox(QMessageBox.Icon.Warning, "Saved session",
                      text, QMessageBox.StandardButton.Ok, window)
    box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    box.open()


def main() -> int:
    # every startup step reports an exception (`_startup_failed`)
    try:
        _set_app_user_model_id()
        QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
            Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
        app = QApplication(sys.argv)
        # held until process exit (a pending package install may have
        # claimed it already, before the app imports)
        guard = (_EARLY_GUARD if _EARLY_GUARD is not None
                 else _claim_instance(sys.argv))
        if guard is None:
            return 0    # the user opened AI Hive by hand meanwhile: it runs
        # before the update splash or the main window: the first agent spawn
        # would otherwise allocate a console that takes the keyboard from AI Hive
        ensure_windowless_console()
        phases = perf_audit.StartupPhases(_STARTED, imports=_STARTUP_IMPORTS_S)
        _name_application(app)
        store = SessionStore()
        session = store.load()   # never raises, and normalizes the shape
        ui = session.get("ui")
        ui = ui if isinstance(ui, dict) else {}
        with phases.measure("setup"):
            setup_application(app, ui,
                              custom_fonts.fonts_dir(store.path.parent))
        # ---- CLI auto-update gate (opt-in, before anything else exists) --------
        # Windows cannot overwrite a running .exe, and every agent IS a claude.exe
        # child held alive by the Job Object, so THIS is the only moment those
        # binaries are unlocked: above create_main_window, and far above
        # autostart_active_workspace. Opting in here rather than in the factory is
        # the same rule as start_usage_polling / recover_blocked_at_startup: the
        # offscreen suite shares the factory and must never shell out.
        gate = None
        if ui.get("auto_update", False):
            from app.widgets.update_splash import run_update_gate
            with phases.measure("cli_gate"):
                gate = run_update_gate(store)
        with phases.measure("window"):
            window = create_main_window(store, session)
        window.quit_on_close = True  # closed window == dead process, always
        # opt in to the plan-usage readout here, not in the factory: the smoke
        # suite shares create_main_window and must never hit the network
        window.start_usage_polling()
        # ...and to the Updates panel being able to ACT. Same opt-in rule again:
        # this one installs software and rewrites the user's own
        # ~/.claude/settings.json, so the runner is armed here and nowhere else.
        window.arm_cli_install()
        # ...and to the version button fetching from GitHub and fast-forwarding
        # this clone. The suite runs FROM this clone, so it must never be armed
        # there.
        window.arm_self_update()
        # ...and Restart to update starting a new AI Hive. The suite opens and
        # closes many windows in one process and must never launch an app.
        window.arm_app_restart()
        # ...and the sidebar's sync button and the launch sync fetching and
        # fast-forwarding the user's workspace folders. Never in the suite.
        window.arm_workspace_sync()
        window.refresh_install_state()
        if gate is not None:
            window.note_update_outcomes(gate.outcomes, gate.installing)
        with phases.measure("show"):
            window.show()
        _register_relaunch_properties(int(window.winId()))
        if store.load_notice:
            _show_session_notice(window, store.load_notice)
        with phases.measure("autostart"):
            window.autostart_active_workspace()
        # ...then look for agents a spent plan limit stopped BEFORE this run and
        # arm them to be resumed. Follows the autostart so the ordinary restore
        # happens first and this only has to start the stragglers — an agent the
        # LIMIT stopped is started here even if the user's card was left stopped,
        # since it was not the user who stopped it. Reads the user's real
        # transcripts and types into real agents, so like the usage poll it is
        # opted into here rather than in the factory the smoke suite shares. The
        # reads run on a worker, and the arming lands once the event loop runs.
        with phases.measure("recovery"):
            window.recover_blocked_at_startup()
        # the launch ends here, and the stall probe takes over from the first
        # turn of the event loop. The suite shares the factory, so like the usage
        # poll both are opted into here.
        phases.write(store)
        window.arm_stall_probe()
        # last: fill the Open repo dropdowns from GitHub in the background, a few
        # seconds from now, so a click shows the list at once. Network, so it is
        # opted into here like the usage poll.
        window.start_repo_activity_prefetch()
        # ...and the AI Hive update check behind the Options switch, a minute
        # from now and then hourly. It fetches and fast-forwards this clone, so
        # like the version button it is armed here and never in the suite.
        window.start_app_update_checks()
        # ...and, behind its own Options switch (default off), one sync of every
        # workspace's folder with GitHub once the launch has settled. It moves
        # the user's project folders, so it is armed here and never in the suite.
        window.start_workspace_sync_at_launch()
    except Exception as e:
        _startup_failed(e)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
