"""Updating the AI CLIs (startup gate, native install migration) and AI
Hive itself."""

import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

from .harness import ROOT, check, outside_git, pump


def _wait_until(pred, timeout_ms=5000):
    """Pump the event loop until `pred()` holds or the time is up."""
    deadline = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < deadline:
        if pred():
            return True
        pump(20)
    return pred()


_SAMPLE_LOG = ("# Changelog\n\npreamble\n\n## 0.4.0\n- four\n\n## v0.3.1 (fix)\n"
               "- three one\n\n## 0.3.0\n- three\n\n## 0.2.0\n- two\n")


def _make_repo(installed, changelog_text=_SAMPLE_LOG):
    """A temp folder shaped like an AI Hive clone at version `installed`."""
    d = Path(tempfile.mkdtemp(prefix="ai-hive-selfupd-"))
    (d / "app").mkdir()
    (d / ".git").mkdir()    # where the pending-install marker goes
    (d / "app" / "__init__.py").write_text(
        f'__version__ = "{installed}"\n', encoding="utf-8")
    (d / "CHANGELOG.md").write_text(changelog_text, encoding="utf-8")
    return d


class _FakeGit:
    """A scripted git and pip for self_update. Every call is recorded; the
    suite runs FROM this clone and must never fetch or merge into it."""

    def __init__(self, repo, remote="0.4.0", branch="main", dirty="",
                 ancestor=0, fetch=(0, ""), remote_log=_SAMPLE_LOG,
                 merge_rc=0, deps_changed=False, pip_rc=0, delay=0.0):
        self.repo, self.remote, self.branch = repo, remote, branch
        self.dirty, self.ancestor, self.fetch = dirty, ancestor, fetch
        self.remote_log, self.merge_rc = remote_log, merge_rc
        self.deps_changed, self.pip_rc = deps_changed, pip_rc
        self.delay = delay
        self.calls = []

    def __call__(self, argv, timeout=0):
        self.calls.append(list(argv))
        if self.delay:
            time.sleep(self.delay)
        if argv[0] != "git":
            return (self.pip_rc, "pip output")
        cmd = argv[3:]
        if cmd[0] == "fetch":
            return self.fetch
        if cmd[0] == "show" and cmd[1].endswith(":app/__init__.py"):
            return (0, f'__version__ = "{self.remote}"\n')
        if cmd[0] == "show" and cmd[1].endswith(":CHANGELOG.md"):
            return ((0, self.remote_log) if self.remote_log is not None
                    else (128, "fatal: path does not exist"))
        if cmd[0] == "log":
            return (0, "feat: a\nfix: b\n")
        if cmd[:2] == ["rev-parse", "--abbrev-ref"]:
            return (0, self.branch + "\n")
        if cmd[0] == "rev-parse":
            return (0, "abc123\n")
        if cmd[0] == "status":
            return (0, self.dirty)
        if cmd[0] == "merge-base":
            return (self.ancestor, "")
        if cmd[0] == "merge":
            if self.merge_rc == 0:
                (Path(self.repo) / "app" / "__init__.py").write_text(
                    f'__version__ = "{self.remote}"\n', encoding="utf-8")
                return (0, "")
            return (self.merge_rc, "error: Your local changes would be "
                                   "overwritten by merge")
        if cmd[0] == "diff":
            return (1 if self.deps_changed else 0, "")
        return (0, "")

    def writes(self):
        return [c for c in self.calls if c[0] != "git" or c[3] in (
            "merge", "reset", "stash", "checkout", "pull", "rebase",
            "clean", "switch")]


class _MovingGit(_FakeGit):
    """origin/main moves after every look, as when an agent's fetch lands
    mid-check."""
    looks = 0

    def __call__(self, argv, timeout=0):
        if argv[0] == "git" and argv[3:5] == ["rev-parse", "--verify"]:
            self.calls.append(list(argv))
            self.looks += 1
            return (0, f"sha{self.looks}\n")
        return super().__call__(argv, timeout)


def _self_update_window(prefix):
    """A shown main window on a temp session, with its install audits
    captured in the returned list."""
    from PySide6.QtWidgets import QApplication
    from app.session_store import SessionStore
    from main import create_main_window, setup_application
    app = QApplication.instance() or QApplication([])
    setup_application(app)
    tmp = Path(tempfile.mkdtemp(prefix=prefix))
    win = create_main_window(SessionStore(path=tmp / "session.json"))
    win.show()
    pump(50)
    audits = []
    win._audit_install = audits.append
    return win, audits


def _newer_than_running():
    """A version one patch above the running app, and a changelog for it."""
    from app import __version__, self_update
    major, minor, patch = self_update.version_tuple(__version__)[:3]
    newer = f"{major}.{minor}.{patch + 1}"
    return newer, f"# Changelog\n\n## {newer}\n- the shiny thing\n"


def test_self_update_changelog():
    """The repo's CHANGELOG.md and __version__ agree, and the update notes
    cover exactly the versions between installed and remote: the in-app
    updater shows them, so a stale section is what the user reads."""
    from app import __version__, self_update

    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    sections = self_update.parse_changelog(changelog)
    check("self-update: CHANGELOG.md's newest section is the current "
          "__version__ (bump both together)",
          bool(sections) and sections[0][0] == __version__,
          sections[0][0] if sections else "no sections")
    check("self-update: CHANGELOG.md sections run newest first",
          [s[0] for s in sections] == sorted(
              (s[0] for s in sections), key=self_update.version_tuple,
              reverse=True), [s[0] for s in sections])
    check("self-update: CHANGELOG.md has no em dash (the app shows it)",
          "—" not in changelog)
    check("self-update: the __version__ line parses from source",
          self_update.version_from_source(
              (ROOT / "app" / "__init__.py").read_text(encoding="utf-8"))
          == __version__)

    # --- notes_between -------------------------------------------------------
    log = _SAMPLE_LOG
    notes = self_update.notes_between(log, "0.3.0", "0.4.0")
    check("self-update: notes cover every version in (installed, remote], "
          "newest first",
          "four" in notes and "three one" in notes
          and "### v0.3.0" not in notes and "two" not in notes
          and notes.index("v0.4.0") < notes.index("v0.3.1"), notes)
    check("self-update: notes skip the preamble and accept a v prefix",
          "preamble" not in notes and "### v0.3.1" in notes)
    check("self-update: no matching section gives no notes",
          self_update.notes_between(log, "0.4.0", "0.5.0") == ""
          and self_update.notes_between("", "0.1.0", "0.2.0") == ""
          and self_update.notes_between(log, "junk", "0.4.0") == "")


def test_self_update_check():
    """self_update.check offers only a newer main, reads a pulled-but-not-
    restarted folder as restart pending, says why a fetch failed, and names
    what blocks an install (another branch, local changes, local commits).
    It never writes to the folder."""
    from app import self_update
    from app.self_update import Status

    repo = _make_repo("0.3.0")
    git = _FakeGit(str(repo))
    c = self_update.check(git, str(repo), running="0.3.0")
    check("self-update: a higher version on main is offered, with its notes",
          c.status is Status.UPDATE_AVAILABLE and c.remote == "0.4.0"
          and c.installed == "0.3.0" and "four" in c.notes and not c.blocked,
          c)
    check("self-update: checking never writes to the folder",
          git.writes() == [], git.writes())
    check("self-update: every git call is pinned to the repo folder",
          all(cl[:3] == ["git", "-C", str(repo)] for cl in git.calls))

    same = self_update.check(_FakeGit(str(repo), remote="0.3.0"), str(repo),
                             running="0.3.0")
    ahead = self_update.check(_FakeGit(str(repo), remote="0.2.0"), str(repo),
                              running="0.3.0")
    check("self-update: the same version, or a local clone ahead of main, is "
          "up to date (never an update backwards)",
          same.status is Status.UP_TO_DATE
          and ahead.status is Status.UP_TO_DATE, (same.status, ahead.status))

    def fetch_error(rc, out):
        return self_update.check(_FakeGit(str(repo), fetch=(rc, out)),
                                 str(repo), running="0.3.0")

    failed = fetch_error(128, "fatal: unable to access 'https://github.com/'")
    slow = fetch_error(self_update.RC_TIMEOUT, "")
    nogit = fetch_error(127, "")
    check("self-update: a failed fetch is an error that says why",
          failed.status is Status.ERROR and "unable to access" in failed.detail
          and "too long" in slow.detail and "Git was not found" in nogit.detail,
          (failed.detail, slow.detail, nogit.detail))

    pulled = _make_repo("0.4.0")
    offline = self_update.check(_FakeGit(str(pulled), fetch=(128, "offline")),
                                str(pulled), running="0.3.0")
    online = self_update.check(_FakeGit(str(pulled)), str(pulled),
                               running="0.3.0")
    check("self-update: files newer than the running app read as restart "
          "pending, even offline, with the notes from disk",
          offline.status is Status.RESTART_PENDING
          and online.status is Status.RESTART_PENDING
          and "four" in offline.notes and "two" not in offline.notes,
          (offline, online.status))

    fallback = self_update.check(_FakeGit(str(repo), remote_log=None),
                                 str(repo), running="0.3.0")
    check("self-update: without a changelog section the commit subjects "
          "stand in, so the notes are never blank",
          "- feat: a" in fallback.notes, fallback.notes)

    def blocked(**kw):
        return self_update.check(_FakeGit(str(repo), **kw), str(repo),
                                 running="0.3.0").blocked

    on_branch = blocked(branch="feature/x")
    dirty = blocked(dirty=" M app/widgets/main_window.py\n")
    diverged = blocked(ancestor=1)
    check("self-update: another branch, local changes and local commits "
          "each block the update, with a reason",
          "feature/x" in on_branch and "local changes" in dirty
          and "not on GitHub" in diverged, (on_branch, dirty, diverged))


def test_self_update_apply():
    """self_update.apply is one fast-forward merge of the commit the check
    read, refuses on a blocked folder, installs changed requirements with
    pip and leaves a pending-install marker when pip fails. Nothing ever
    resets, stashes or checks out."""
    from PySide6.QtWidgets import QApplication
    from app import self_update
    from app.self_update import Status
    from app.widgets.self_update_dialog import SelfUpdateDialog

    QApplication.instance() or QApplication([])
    all_calls = []
    for what, kw in (("on another branch", dict(branch="feature/x")),
                     ("with local changes", dict(dirty=" M main.py\n")),
                     ("with local commits", dict(ancestor=1))):
        g = _FakeGit(str(_make_repo("0.3.0")), **kw)
        r = self_update.apply(g, g.repo)
        all_calls += g.calls
        check(f"self-update: apply refuses and writes nothing {what}",
              not r.ok and r.detail and g.writes() == [], (r, g.writes()))

    g = _FakeGit(str(_make_repo("0.3.0")))
    r = self_update.apply(g, g.repo, python="py.exe")
    all_calls += g.calls
    merges = [c for c in g.calls if c[0] == "git" and c[3] == "merge"]
    check("self-update: apply is one fast-forward-only merge of origin/main",
          r.ok and merges == [["git", "-C", g.repo, "merge", "--ff-only",
                               "--no-overwrite-ignore", "--quiet",
                               "origin/main"]], (r, merges))
    check("self-update: apply reports the new version and asks for a restart",
          r.version == "0.4.0" and "Restart AI Hive" in r.detail
          and not r.deps_changed
          and not any(c[0] == "py.exe" for c in g.calls), r)

    g = _FakeGit(str(_make_repo("0.3.0")), deps_changed=True)
    r = self_update.apply(g, g.repo, python="py.exe")
    all_calls += g.calls
    pip = [c for c in g.calls if c[0] == "py.exe"]
    check("self-update: changed requirements are installed with pip",
          r.ok and r.deps_changed and r.deps_ok and len(pip) == 1
          and pip[0][1:4] == ["-m", "pip", "install"], pip)

    g = _FakeGit(str(_make_repo("0.3.0")), deps_changed=True, pip_rc=1)
    r = self_update.apply(g, g.repo, python="py.exe")
    all_calls += g.calls
    check("self-update: a failed pip keeps the update but says what to run",
          r.ok and not r.deps_ok
          and "pip install -r requirements.txt" in r.detail, r.detail)

    g = _FakeGit(str(_make_repo("0.3.0")), merge_rc=1)
    r = self_update.apply(g, g.repo)
    all_calls += g.calls
    check("self-update: a refused merge is reported, not retried another way",
          not r.ok and "overwritten" in r.detail, r.detail)
    risky = [c for c in all_calls if c[0] == "git" and c[3] in (
        "reset", "stash", "checkout", "clean", "switch", "rebase", "pull")]
    check("self-update: nothing ever resets, stashes or checks out",
          risky == [], risky)
    rp = _make_repo("0.3.0")
    c = self_update.check(_FakeGit(str(rp)), str(rp), running="0.3.0")
    check("self-update: audit lines name the outcome",
          self_update.audit_line(r).startswith("SELF-UPDATE apply ok=False")
          and "status=update_available" in self_update.audit_line(c))


    # --- the pending-install marker -------------------------------------
    def marked_repo():
        return _make_repo("0.3.0")

    def marker_of(d):
        return self_update.read_pending_install(str(d))

    d = marked_repo()
    g = _FakeGit(str(d), deps_changed=True, pip_rc=1)
    r = self_update.apply(g, g.repo, python="py.exe")
    merges = [c for c in g.calls if c[0] == "git" and c[3] == "merge"]
    check("pending-install: a failed pip leaves the marker on disk, naming "
          "the commits",
          r.ok and not r.deps_ok and marker_of(d).get("to") == "abc123"
          and marker_of(d).get("from") == "abc123"
          and marker_of(d).get("time")
          and (d / ".git" / self_update.PENDING_MARKER).is_file(),
          marker_of(d))
    check("pending-install: ...and the merge moved to exactly that commit",
          merges and merges[0][-1] == "abc123", merges)
    d = marked_repo()
    g = _FakeGit(str(d), deps_changed=True, pip_rc=0)
    r = self_update.apply(g, g.repo, python="py.exe")
    check("pending-install: a successful pip clears it",
          r.ok and r.deps_ok and marker_of(d) == {}, marker_of(d))
    d = marked_repo()
    g = _FakeGit(str(d), deps_changed=True, merge_rc=1)
    r = self_update.apply(g, g.repo, python="py.exe")
    check("pending-install: a refused merge leaves no marker",
          not r.ok and marker_of(d) == {}
          and not any(c[0] == "py.exe" for c in g.calls), marker_of(d))
    d = marked_repo()
    g = _FakeGit(str(d))
    r = self_update.apply(g, g.repo, python="py.exe")
    check("pending-install: an update with the same requirements writes none",
          r.ok and marker_of(d) == {}
          and not (d / ".git" / self_update.PENDING_MARKER).exists())

    # --- a file in the way of the merge -----------------------------------
    out = ("error: The following untracked working tree files would be "
           "overwritten by merge:\n\tlocal.cfg\n\ttools/x.ini\nPlease move "
           "or remove them before you merge.\nAborting\n")
    text = self_update.merge_error(1, out)
    check("self-update: a merge refused over local files names them and "
          "says what to do",
          "local.cfg" in text and "tools/x.ini" in text
          and "Move those files" in text and "update again" in text
          and "—" not in text, text)
    many = self_update.merge_error(1, "error: x would be overwritten by "
                                      "merge:\n\ta\n\tb\n\tc\n\td\n\te\n")
    check("self-update: ...a long list is shortened",
          "a, b, c and 2 more" in many, many)
    check("self-update: ...and any other refusal keeps the git message",
          "fatal: boom" in self_update.merge_error(128, "fatal: boom\n"))
    mg = _MovingGit(str(_make_repo("0.3.0")))
    found, applied = self_update.background_update(mg, mg.repo, "0.3.0")
    pinned = [cl[-1] for cl in mg.calls if cl[0] == "git" and cl[3] == "merge"]
    reads = [cl[4] for cl in mg.calls if cl[0] == "git" and cl[3] == "show"]
    deps = [cl for cl in mg.calls if cl[0] == "git" and cl[3] == "diff"]
    check("self-update: the background install merges the commit its check "
          "read, even when origin/main moves meanwhile",
          applied is not None and applied.ok and found.commit == "sha1"
          and pinned == ["sha1"] and reads
          and all(rd.startswith("sha1:") for rd in reads)
          and deps and deps[0][6] == "sha1", (pinned, reads, deps[:1]))
    check("self-update: ...and compares requirements.txt from the commit the "
          "merge moves from, not a HEAD read earlier",
          deps and deps[0][5] == "abc123", deps[:1])

    g = _FakeGit(str(_make_repo("0.3.0")), deps_changed=True)
    r = self_update.apply(g, g.repo, python="py.exe", packages=False)
    check("self-update: an install nobody watches refuses a requirements "
          "change before the merge",
          not r.ok and r.deps_changed and g.writes() == []
          and "Python packages" in r.detail, (r, g.writes()))

    class HeadMovesGit(_FakeGit):
        """HEAD moves between apply's look and its merge: the requirements
        diff says no change before the merge and a change after it."""
        diffs = 0

        def __call__(self, argv, timeout=0):
            if argv[0] == "git" and argv[3] == "diff":
                self.calls.append(list(argv))
                self.diffs += 1
                return (0 if self.diffs == 1 else 1, "")
            return super().__call__(argv, timeout)

    g = HeadMovesGit(str(_make_repo("0.3.0")))
    r = self_update.apply(g, g.repo, python="py.exe", packages=False)
    check("self-update: ...and never runs pip, even when HEAD moved under it",
          r.ok and r.deps_changed and not r.deps_ok
          and not any(c[0] == "py.exe" for c in g.calls)
          and "pip install -r requirements.txt" in r.detail, (r, g.calls))


    # the dialog installs the commit it showed, even after origin/main moved
    mg = _MovingGit(str(_make_repo("0.3.0")))
    shown = self_update.check(mg, mg.repo, running="0.3.0")
    dlg = SelfUpdateDialog(shown, runner=mg, repo=mg.repo)
    dlg.update_btn.click()
    _wait_until(lambda: dlg._result is not None)
    pinned = [cl[-1] for cl in mg.calls if cl[0] == "git" and cl[3] == "merge"]
    check("self-update: the dialog merges the commit its check showed, not "
          "where origin/main points by then",
          shown.commit == "sha1" and pinned == ["sha1"]
          and dlg._result is not None and dlg._result.ok, (pinned, shown))
    dlg.close()
    g = _FakeGit(str(_make_repo("0.3.0")))
    shown = self_update.check(g, g.repo, running="0.3.0")
    shown.commit = ""
    dlg = SelfUpdateDialog(shown, runner=g, repo=g.repo)
    g.calls.clear()
    dlg.update_btn.click()
    pump(30)
    check("self-update: ...and a check without a commit is refused with a "
          "request to check again, never merged from origin/main",
          g.calls == [] and dlg._result is not None and not dlg._result.ok
          and "check for updates again" in dlg.body_label.text(),
          (g.calls, dlg.body_label.text()))
    dlg.close()

    g = _FakeGit(str(_make_repo("0.3.0")))
    found, applied = self_update.background_update(g, g.repo, "0.3.0",
                                                   lambda: False)
    check("self-update: the background install stops before the merge once "
          "it is no longer wanted",
          found.status is Status.UPDATE_AVAILABLE and applied is None
          and g.writes() == [], (found.status, applied, g.writes()))


def test_self_update_button():
    """The version button checks GitHub off the GUI thread, opens the notes
    for an update, holds the dialog open mid-update, then asks for a
    restart. Up to date is a 4 s quiet flash; a failed or blocked check
    says why. Unarmed (every test window) it cannot reach git."""
    from PySide6.QtCore import Qt
    from app import __version__
    from app.self_update import Status

    win, audits = _self_update_window("ai-hive-selfupd-mw-")
    btn = win.top_bar.app_update_btn
    check("self-update: a check button sits beside the version badge",
          btn.isVisible() and btn.text() == ""
          and "GitHub" in btn.toolTip(), btn.text())
    bar_h = win.top_bar.height()
    check("self-update: the idle glyph is header-sized with clearance",
          bar_h - 12 <= btn.height() <= bar_h - 6
          and btn.width() >= btn.height(), (btn.size(), bar_h))
    glyph = btn.grab().toImage()
    inked = sum(1 for x in range(glyph.width()) for y in range(glyph.height())
                if glyph.pixelColor(x, y).alpha() > 0
                and glyph.pixelColor(x, y).lightness() > 80)
    check("self-update: the button paints the refresh glyph, not a font char",
          inked > 60, inked)
    ink_rows = [y for y in range(glyph.height())
                if any(glyph.pixelColor(x, y).alpha() > 0
                       and glyph.pixelColor(x, y).lightness() > 80
                       for x in range(glyph.width()))]
    ink_h = (ink_rows[-1] - ink_rows[0] + 1) if ink_rows else 0
    check("self-update: the refresh glyph is ~70% of the button, not full size",
          0 < ink_h <= 0.75 * btn.height(), (ink_h, btn.height()))
    btn.click()
    pump(50)
    check("self-update: unarmed (the suite, any test window) the button "
          "cannot reach git",
          getattr(win, "_app_update_job", None) is None
          and getattr(win, "_self_update_dialog", None) is None)

    wrepo = _make_repo(__version__)
    newer, wlog = _newer_than_running()
    git = _FakeGit(str(wrepo), remote=newer, remote_log=wlog, delay=0.05)
    win.arm_self_update(git, repo=str(wrepo))
    btn.click()
    check("self-update: the check runs off the GUI thread and says so",
          btn.text() == "Checking..." and not btn.isEnabled(), btn.text())
    _wait_until(lambda: getattr(win, "_self_update_dialog", None) is not None)
    dlg = win._self_update_dialog
    check("self-update: an update lights the button and opens the notes",
          dlg is not None and btn.property("attention") is True
          and newer in btn.text() and btn.isEnabled()
          and "the shiny thing" in dlg.notes.toPlainText()
          and dlg.update_btn.isEnabled(), btn.text())
    check("self-update: the check was audited",
          any(a.startswith("SELF-UPDATE check") for a in audits), audits)
    dlg.update_btn.click()
    check("self-update: the dialog cannot be closed mid-update",
          dlg.update_btn.text() == "Updating..."
          and not dlg.close_btn.isEnabled())
    dlg.reject()
    check("self-update: ...even by Escape", dlg.isVisible())
    _wait_until(lambda: dlg._result is not None)
    check("self-update: after updating, the user is told to restart and the "
          "window stays open",
          dlg._result is not None and dlg._result.ok
          and "Restart AI Hive" in dlg.body_label.text()
          and not dlg.update_btn.isVisible() and win.isVisible()
          and btn.text() == "Restart to update"
          and btn.property("attention") is True, dlg.body_label.text())
    dlg.reject()
    pump(30)
    check("self-update: closing the dialog forgets it",
          win._self_update_dialog is None)

    # the running process is still the old version, the files are new
    win.arm_self_update(_FakeGit(str(wrepo), remote=newer, remote_log=wlog),
                        repo=str(wrepo))
    btn.click()
    _wait_until(lambda: getattr(win, "_self_update_dialog", None) is not None)
    dlg = win._self_update_dialog
    check("self-update: checking again before a restart says restart, and "
          "offers no second update",
          dlg is not None and dlg._check.status is Status.RESTART_PENDING
          and not dlg.update_btn.isVisible()
          and btn.text() == "Restart to update", btn.text())
    if dlg is not None:
        dlg.reject()
    pump(30)

    blocked_repo = _make_repo(__version__)
    win.arm_self_update(_FakeGit(str(blocked_repo), remote=newer,
                                remote_log=wlog, branch="feature/wip"),
                        repo=str(blocked_repo))
    btn.click()
    _wait_until(lambda: getattr(win, "_self_update_dialog", None) is not None)
    dlg = win._self_update_dialog
    check("self-update: a blocked update shows why and cannot be clicked",
          dlg is not None and not dlg.update_btn.isEnabled()
          and "feature/wip" in dlg.blocked_label.text()
          and not dlg.blocked_label.isHidden())
    if dlg is not None:
        dlg.reject()
    pump(30)

    current = _make_repo(__version__)
    win.arm_self_update(_FakeGit(str(current), remote=__version__),
                        repo=str(current))
    btn.click()
    _wait_until(lambda: getattr(win, "_app_update_job", None) is None)
    flash = win._app_update_flash()
    check("self-update: up to date is a quiet flash on the button, no dialog",
          "Up to date" in btn.text() and win._self_update_dialog is None
          and flash.isActive(), btn.text())
    check("self-update: ...shown for 4 seconds",
          flash.interval() == 4000, flash.interval())
    check("self-update: ...and not interactive while it shows",
          not btn.isEnabled() and btn.toolTip() == ""
          and btn.cursor().shape() == Qt.CursorShape.ArrowCursor)
    btn.click()
    pump(30)
    check("self-update: ...a click on the notice starts no new check",
          getattr(win, "_app_update_job", None) is None
          and "Up to date" in btn.text() and flash.isActive(), btn.text())
    flash.timeout.emit()
    check("self-update: ...that returns to the clickable check glyph",
          btn.text() == "" and btn.property("attention") is False
          and btn.isEnabled() and "GitHub" in btn.toolTip()
          and btn.cursor().shape() == Qt.CursorShape.PointingHandCursor)

    win.arm_self_update(_FakeGit(str(current), remote=__version__,
                                fetch=(1, "fatal: unable to access")),
                        repo=str(current))
    btn.click()
    _wait_until(lambda: getattr(win, "_self_update_dialog", None) is not None)
    check("self-update: a failed check stays clickable (only up to date is "
          "a bare notice)",
          btn.text() == "Check failed" and btn.isEnabled()
          and flash.interval() == win.APP_UPDATE_FLASH_MS, btn.text())
    if win._self_update_dialog is not None:
        win._self_update_dialog.reject()
    pump(30)
    win.close()


def test_self_update_background_switch():
    """The Options switch "Update AI Hive in the background": on by default,
    an hourly check from main.py only, a code-only update installed with no
    dialog, one that needs packages waiting for a click, and nothing run
    while it is off, the dialog is open or the window closes."""
    from app import __version__, self_update
    from app.self_update import Status

    win, audits = _self_update_window("ai-hive-selfupd-bg-")
    btn = win.top_bar.app_update_btn
    flash = win._app_update_flash()
    newer, wlog = _newer_than_running()
    current = _make_repo(__version__)
    bar = win.top_bar
    tip = bar.app_auto_update_btn.toolTip()
    check("bg-switch: Options has the AI Hive background-update switch, on by "
          "default, labelled and explained",
          win._app_auto_update and bar.app_auto_update()
          and bar.app_auto_update_btn.isChecked()
          and bar.options_panel.isAncestorOf(bar.app_auto_update_btn)
          and bar.app_auto_update_label.text().strip() != ""
          and tip.strip() != "" and "—" not in tip,
          (bar.app_auto_update_label.text(), tip))
    check("bg-switch: ...saved under ui.app_auto_update",
          win._session_payload()["ui"]["app_auto_update"] is True)

    def idle():
        flash.stop()
        bar.set_app_update_state()

    def run_tick(fake, repo_dir):
        win.arm_self_update(fake, repo=str(repo_dir))
        idle()
        win._app_auto_update_tick()
        _wait_until(lambda: getattr(win, "_app_auto_job", None) is None)

    unstarted = _FakeGit(str(_make_repo(__version__)), remote=newer,
                        remote_log=wlog)
    run_tick(unstarted, unstarted.repo)
    check("bg-switch: no background check until main.py starts the schedule",
          unstarted.calls == [], unstarted.calls)

    win.start_app_update_checks()
    timer = win._app_update_timer
    check("bg-switch: the schedule repeats every hour, the first check a "
          "minute after launch",
          timer.isActive() and timer.interval() == 3_600_000
          and win.APP_UPDATE_FIRST_MS == 60_000, timer.interval())

    audits.clear()
    bg_repo = _make_repo(__version__)
    bg = _FakeGit(str(bg_repo), remote=newer, remote_log=wlog)
    run_tick(bg, bg_repo)
    merges = [c for c in bg.calls if c[0] == "git" and c[3] == "merge"]
    check("bg-switch: a code-only update installs in the background and asks "
          "for a restart, with no dialog",
          btn.text() == "Restart to update" and btn.property("attention")
          and getattr(win, "_self_update_dialog", None) is None
          and self_update.read_installed_version(str(bg_repo)) == newer
          and not any(c[0] != "git" for c in bg.calls), btn.text())
    check("bg-switch: ...merging the commit its check fetched, not whatever "
          "origin/main points at by then",
          len(merges) == 1 and merges[0][-1] == "abc123", merges)
    check("bg-switch: ...and audits both steps as background",
          any(a.startswith("SELF-UPDATE background check") for a in audits)
          and any(a.startswith("SELF-UPDATE background apply ok=True")
                  for a in audits), audits)

    pk_repo = _make_repo(__version__)
    pk = _FakeGit(str(pk_repo), remote=newer, remote_log=wlog,
                 deps_changed=True)
    run_tick(pk, pk_repo)
    check("bg-switch: an update that needs new packages lights the button "
          "and waits for a click",
          pk.writes() == [] and newer in btn.text()
          and btn.property("attention") is True
          and "Python packages" in btn.toolTip()
          and getattr(win, "_self_update_dialog", None) is None
          and self_update.read_installed_version(str(pk_repo)) == __version__,
          (btn.text(), btn.toolTip(), pk.writes()))

    bl = _FakeGit(str(_make_repo(__version__)), remote=newer, remote_log=wlog,
                 branch="feature/wip")
    run_tick(bl, bl.repo)
    check("bg-switch: a blocked folder is shown on the button, untouched",
          bl.writes() == [] and "feature/wip" in btn.toolTip()
          and newer in btn.text(), btn.toolTip())

    for what, fake in (
            ("up to date", _FakeGit(str(current), remote=__version__)),
            ("offline", _FakeGit(str(current), remote=__version__,
                                fetch=(1, "fatal: unable to access")))):
        run_tick(fake, current)
        check(f"bg-switch: {what} shows nothing at all",
              btn.text() == "" and not flash.isActive()
              and getattr(win, "_self_update_dialog", None) is None and fake.calls != [],
              btn.text())

    bar.app_auto_update_btn.click()
    off = _FakeGit(str(_make_repo(__version__)), remote=newer, remote_log=wlog)
    run_tick(off, off.repo)
    check("bg-switch: switched off, nothing runs in the background",
          not win._app_auto_update and off.calls == []
          and win._session_payload()["ui"]["app_auto_update"] is False
          and win._save_timer.isActive(), off.calls)
    audits.clear()
    on = _FakeGit(str(_make_repo(__version__)), remote=newer, remote_log=wlog,
                 delay=0.05)
    win.arm_self_update(on, repo=on.repo)
    idle()
    bar.app_auto_update_btn.click()
    check("bg-switch: switched back on, it checks at once",
          win._app_auto_update
          and getattr(win, "_app_auto_job", None) is not None)
    btn.click()
    check("bg-switch: a click during a background check waits for it "
          "instead of running git alongside",
          btn.text() == "Checking..." and not btn.isEnabled()
          and getattr(win, "_app_update_job", None) is None, btn.text())
    _wait_until(lambda: getattr(win, "_self_update_dialog", None) is not None)
    dlg = win._self_update_dialog
    check("bg-switch: ...then shows the user's check in the dialog",
          dlg is not None and dlg._check.status is Status.RESTART_PENDING,
          dlg and dlg._check.status)
    check("bg-switch: ...and the background install it waited for is still "
          "audited",
          any(a.startswith("SELF-UPDATE background apply ok=True")
              for a in audits), audits)
    late = _FakeGit(str(_make_repo(__version__)), remote=newer, remote_log=wlog)
    win.arm_self_update(late, repo=late.repo)
    win._app_auto_update_tick()
    check("bg-switch: no background check while the dialog is open",
          late.calls == [] and getattr(win, "_app_auto_job", None) is None)
    if dlg is not None:
        dlg.reject()
    pump(30)

    win._closing = True
    win._app_update_click_waiting = True
    win._on_app_auto_update_done("boom")
    closing_job = getattr(win, "_app_update_job", None)
    win._closing = False
    win._app_update_click_waiting = False
    check("bg-switch: a background check that ends while the window closes "
          "starts no new one, and is still audited",
          closing_job is None
          and any("background stopped unexpectedly" in a for a in audits),
          closing_job)

    racing = _FakeGit(str(_make_repo(__version__)), remote=newer,
                     remote_log=wlog, delay=0.05)
    win.arm_self_update(racing, repo=racing.repo)
    idle()
    win._app_auto_update_tick()
    bar.app_auto_update_btn.click()     # off, while the check runs
    _wait_until(lambda: getattr(win, "_app_auto_job", None) is None)
    check("bg-switch: turned off during a check, it stops before the merge",
          not win._app_auto_update and racing.calls != []
          and racing.writes() == []
          and self_update.read_installed_version(racing.repo) == __version__,
          racing.writes())

    win._restore_ui_state({"ui": {"app_auto_update": False}})
    off_state = (win._app_auto_update, bar.app_auto_update())
    win._restore_ui_state({"ui": {}})
    check("bg-switch: the saved choice restores, and a session without it "
          "comes back on",
          off_state == (False, False) and win._app_auto_update
          and bar.app_auto_update(), off_state)
    timer.stop()
    win.close()


class _FakeCli:
    """A recording `Runner` for the CLI-update gate. Every check below drives
    the real `run_gate` through one of these; NO test ever shells out, which is
    the same rule that keeps the suite off the network and off the user's real
    Claude account."""

    def __init__(self, versions=("2.1.224",), available="2.1.224", alive=0,
                 upgrade=(0, ""), update_out=(0, "already on the latest"),
                 timeout_on=(), paths=None, paths_rc=0):
        self.calls = []                 # every argv, in order
        self.versions = list(versions)  # one per `--version`, last repeats
        self.available = available
        self.alive = alive
        self.upgrade = upgrade
        self.update_out = update_out
        self.timeout_on = tuple(timeout_on)
        # what the path pass reports. None = every `alive` process IS the
        # target (the tests' exes are `C:\fake\<image name>`), which is the
        # shape every check written before the desktop-app collision assumed.
        self.paths = paths
        self.paths_rc = paths_rc

    def argvs(self):
        return [list(a) for a, _t in self.calls]

    def __call__(self, argv, timeout):
        argv = list(argv)
        self.calls.append((argv, timeout))
        joined = " ".join(argv).lower()
        if any(token in joined for token in self.timeout_on):
            from app import cli_update
            return cli_update.RC_TIMEOUT, ""
        if argv[0] == "tasklist":
            name = argv[2].split()[-1]
            if self.alive < 0:
                return 1, "ERROR"
            body = "\n".join(f"{name}   {1000 + i} Console  1  285,000 K"
                             for i in range(self.alive))
            return 0, body or ("INFO: No tasks are running which match the "
                               "specified criteria.")
        if argv[0] == "powershell":
            if self.paths_rc != 0:
                return self.paths_rc, "ERROR"
            name = joined.split("name='")[1].split("'")[0]
            lines = self.paths if self.paths is not None else \
                [rf"C:\fake\{name}"] * self.alive
            return 0, "\n".join(lines)
        if argv[-1] == "--version":
            out = self.versions[0]
            if len(self.versions) > 1:
                out = self.versions.pop(0)
            return 0, out
        if argv[0] == "winget" and argv[1] == "show":
            return 0, f"Found Claude Code [Anthropic.ClaudeCode]\n" \
                      f"Version: {self.available}\n"
        if argv[0] == "winget" and argv[1] == "upgrade":
            return self.upgrade
        return self.update_out          # `agy update`


def _gate_targets():
    """A WinGet-managed Claude Code, a self-updating agy and a native
    (self-updating) Claude Code, all at fake paths: no check shells out."""
    from app import cli_update
    claude = cli_update.Target(
        key="claude", label="Claude Code", exe=r"C:\fake\claude.exe",
        process_names=("claude.exe",), winget_id="Anthropic.ClaudeCode")
    agy = cli_update.Target(
        key="gemini", label="Gemini (agy)", exe=r"C:\fake\agy.exe",
        process_names=("agy.exe",), self_update=("update",))
    native_claude = cli_update.Target(
        key="claude", label="Claude Code", exe=r"C:\fake\claude.exe",
        process_names=("claude.exe",), self_update=("update",))
    return claude, agy, native_claude


def _upgrade_calls(runner):
    """Every argv that could MUTATE anything."""
    return [a for a in runner.argvs()
            if "upgrade" in a or "install" in a or "update" in a]


def test_cli_update_gate():
    """The startup CLI auto-update gate.

    Root cause it exists for: `claude.exe` is a single self-contained binary
    and Windows cannot overwrite a running one, while every AI Hive agent IS a
    claude.exe child. An upgrade run with agents up cannot replace the file,
    but winget records the new version in its database anyway, after which the
    old binary nags forever and winget insists there is nothing to do. So the
    gate runs BEFORE any window or agent exists, it decides success by reading
    `--version` off the resolved binary rather than by believing the installer,
    and it refuses to run an upgrade at all while a target process is alive.

    Everything here is driven through an injected runner: the suite must never
    upgrade the user's CLI."""
    from app import cli_update
    from app.cli_update import Status

    claude, agy, _native = _gate_targets()

    # --- parse_version reads all three real output shapes ---------------
    check("cli-update: parses the Claude CLI's own version line",
          cli_update.parse_version("2.1.224 (Claude Code)") == "2.1.224")
    check("cli-update: parses agy's bare version",
          cli_update.parse_version("1.1.11") == "1.1.11")
    check("cli-update: prefers winget's Version: line over other numbers",
          cli_update.parse_version(
              "Found Claude Code [Anthropic.ClaudeCode]\n"
              "Version: 2.1.231\nRelease Notes Url: https://x/v1.2.3")
          == "2.1.231")
    check("cli-update: garbage parses to nothing",
          cli_update.parse_version("no version here") == "")
    # ...and an unparseable version can never be the REASON to install: a parse
    # failure fails open in both directions
    check("cli-update: an unparseable version never triggers an install",
          not cli_update.needs_update("garbage", "2.1.231")
          and not cli_update.needs_update("2.1.224", "garbage")
          and cli_update.needs_update("2.1.224", "2.1.231"))
    check("cli-update: version ordering is numeric, not lexical",
          cli_update.version_tuple("2.1.99") < cli_update.version_tuple("2.1.224"))

    # --- the toggle off means the machine is never touched --------------
    runner = _FakeCli()
    outs = cli_update.run_gate([claude, agy], runner, enabled=False)
    check("cli-update: switched off, not one command is run",
          runner.calls == [] and [o.status for o in outs]
          == [Status.DISABLED, Status.DISABLED], runner.argvs())
    check("cli-update: a disabled target writes no audit line",
          cli_update.audit_lines(outs[0]) == [])

    # --- already current: the upgrade command is never issued -----------
    runner = _FakeCli(versions=("2.1.224 (Claude Code)",), available="2.1.224")
    out = cli_update.run_gate([claude], runner)[0]
    check("cli-update: installed == available is UP_TO_DATE",
          out.status is Status.UP_TO_DATE and out.before == "2.1.224", out)
    check("cli-update: nothing to do means no upgrade command at all",
          _upgrade_calls(runner) == [], runner.argvs())
    check("cli-update: the manifest is read with `winget show`, never `upgrade`",
          ["winget", "show", "--id", "Anthropic.ClaudeCode", "--exact",
           "--accept-source-agreements"] in runner.argvs(), runner.argvs())

    # --- a real update, decided by the FILE both times ------------------
    runner = _FakeCli(versions=("2.1.224 (Claude Code)", "2.1.231 (Claude Code)"),
                      available="2.1.231")
    out = cli_update.run_gate([claude], runner)[0]
    check("cli-update: a version that actually moved is UPDATED",
          out.status is Status.UPDATED and (out.before, out.after)
          == ("2.1.224", "2.1.231"), out)
    check("cli-update: the transition is audited",
          "UPDATE claude 2.1.224 -> 2.1.231" in cli_update.audit_lines(out),
          cli_update.audit_lines(out))
    check("cli-update: the check itself is audited with both versions",
          "UPDATE-CHECK claude installed=2.1.224 available=2.1.231"
          in cli_update.audit_lines(out), cli_update.audit_lines(out))
    check("cli-update: success is read back off the binary, not off winget",
          runner.argvs().count([r"C:\fake\claude.exe", "--version"]) == 2,
          runner.argvs())

    # --- THE REPORTED BUG: winget claims success, the file is unchanged --
    runner = _FakeCli(versions=("2.1.224 (Claude Code)",), available="2.1.231",
                      upgrade=(0, "Successfully installed"))
    out = cli_update.run_gate([claude], runner)[0]
    check("cli-update: an installer that reports success but changes nothing "
          "is REPORTED_BUT_UNCHANGED",
          out.status is Status.REPORTED_BUT_UNCHANGED, out)
    check("cli-update: that is audited precisely",
          any(line.startswith("UPDATE-UNCHANGED claude")
              for line in cli_update.audit_lines(out)),
          cli_update.audit_lines(out))
    check("cli-update: and it earns the pill",
          "Claude Code" in cli_update.pill_text([out]),
          cli_update.pill_text([out]))

    # --- the poisoned database, reported but never forced --------------
    runner = _FakeCli(versions=("2.1.224 (Claude Code)",), available="2.1.231",
                      upgrade=(0, "No available upgrade found."))
    out = cli_update.run_gate([claude], runner)[0]
    check("cli-update: behind the manifest but 'no upgrade found' is DB_STALE",
          out.status is Status.DB_STALE, out)
    check("cli-update: DB_STALE reports and does NOT force a reinstall",
          not any("--force" in a for a in runner.argvs()), runner.argvs())
    check("cli-update: the stale record is audited with both versions",
          any("2.1.224 < 2.1.231" in line
              for line in cli_update.audit_lines(out)),
          cli_update.audit_lines(out))
    check("cli-update: the pill carries the one command to run by hand",
          "winget install --id Anthropic.ClaudeCode --exact --force"
          in cli_update.pill_tooltip([out]), cli_update.pill_tooltip([out]))

    # --- a hung check fails OPEN to launch ------------------------------
    runner = _FakeCli(timeout_on=("winget show",), available="2.1.231")
    out = cli_update.run_gate([claude], runner)[0]
    check("cli-update: a check that outruns its budget is TIMEOUT",
          out.status is Status.TIMEOUT, out)
    check("cli-update: a timeout is audited and shows no pill (launch wins)",
          cli_update.audit_lines(out) == [
              "UPDATE-CHECK claude installed=2.1.224",
              "UPDATE-TIMEOUT claude check exceeded 5s"]
          and cli_update.pill_text([out]) == "",
          cli_update.audit_lines(out))
    check("cli-update: the check phase is bounded, so no upgrade followed",
          _upgrade_calls(runner) == [], runner.argvs())

    # --- two targets, one gate ------------------------------------------
    runner = _FakeCli(versions=("2.1.224 (Claude Code)",), available="2.1.224")
    outs = cli_update.run_gate([claude, agy], runner)
    check("cli-update: both targets are reported, in order",
          [o.target for o in outs] == ["claude", "gemini"], outs)
    # a self-updating CLI has no dry run, so `agy update` IS the check, and an
    # unchanged version afterwards means it was already current, NOT a failure
    check("cli-update: agy self-updates unconditionally (there is no dry run)",
          [r"C:\fake\agy.exe", "update"] in runner.argvs(), runner.argvs())
    check("cli-update: an unchanged agy after a clean self-update is up to date",
          outs[1].status is Status.UP_TO_DATE and cli_update.pill_text(outs) == "",
          outs[1])
    runner = _FakeCli(versions=("1.1.11", "1.2.0"), update_out=(0, "updated"))
    out = cli_update.run_gate([agy], runner)[0]
    check("cli-update: an agy version that moved is UPDATED",
          out.status is Status.UPDATED and out.after == "1.2.0", out)
    runner = _FakeCli(versions=("1.1.11",), update_out=(1, "network down"))
    out = cli_update.run_gate([agy], runner)[0]
    check("cli-update: a failed self-update is FAILED, with the rc audited",
          out.status is Status.FAILED
          and "UPDATE-FAIL gemini rc=1 network down"
          in cli_update.audit_lines(out), cli_update.audit_lines(out))

    # a target that is not installed is skipped in silence
    missing = cli_update.Target(key="claude", label="Claude Code", exe="")
    out = cli_update.run_gate([missing], _FakeCli())[0]
    check("cli-update: an uninstalled CLI is skipped without any command",
          out.status is Status.NOT_INSTALLED
          and cli_update.pill_text([out]) == "", out)


def test_cli_update_live_processes():
    """The gate never runs an upgrade while the target binary is running,
    and counts a process as the target by its PATH, not its image name: the
    Claude desktop app's Claude.exe once blocked every update. Any doubt
    (a failed or short path query) still blocks."""
    from app import cli_update
    from app.cli_update import Status

    claude, _agy, _native = _gate_targets()

    # --- THE CAUSE: a live claude.exe means no upgrade command runs -----
    runner = _FakeCli(versions=("2.1.224 (Claude Code)",), available="2.1.231",
                      alive=3)
    out = cli_update.run_gate([claude], runner)[0]
    check("cli-update: a target process alive blocks the update",
          out.status is Status.BLOCKED_PROCESSES and "3 claude.exe" in out.detail,
          out)
    check("cli-update: blocked means NO winget command at all, so its database "
          "can never be poisoned by us",
          not any(a[0] == "winget" for a in runner.argvs()), runner.argvs())
    check("cli-update: the skip names the count",
          "UPDATE-SKIP claude (3 claude.exe alive)"
          in cli_update.audit_lines(out), cli_update.audit_lines(out))
    # ...and if we cannot even ask, we still refuse (better a missed update
    # than an upgrade run against a file we cannot prove is unlocked)
    runner = _FakeCli(alive=-1, available="2.1.231")
    out = cli_update.run_gate([claude], runner)[0]
    check("cli-update: an unanswerable process check blocks too",
          out.status is Status.BLOCKED_PROCESSES
          and not any(a[0] == "winget" for a in runner.argvs()), out)

    # --- an image NAME is not an identity (live: the gate counted the
    # Claude DESKTOP app's Claude.exe as a locked CLI and skipped forever) ---
    desktop = [r"C:\Program Files\WindowsApps\Claude_1.26832.0.0_x64__p\app"
               r"\Claude.exe"] * 8
    runner = _FakeCli(versions=("2.1.224 (Claude Code)", "2.1.231 (Claude Code)"),
                      available="2.1.231", alive=8, paths=desktop)
    out = cli_update.run_gate([claude], runner)[0]
    check("cli-update: eight processes sharing the image name but NOT the "
          "path do not block the update",
          out.status is Status.UPDATED, out)
    check("cli-update: the cheap name pass runs first and the path pass only "
          "when it found something",
          [a[0] for a in runner.argvs()][:2] == ["tasklist", "powershell"],
          runner.argvs())
    # the same eight, plus one that really is ours: still blocked
    runner = _FakeCli(versions=("2.1.224 (Claude Code)",), available="2.1.231",
                      alive=9, paths=desktop + [r"C:\fake\claude.exe"])
    out = cli_update.run_gate([claude], runner)[0]
    check("cli-update: one genuine CLI among them still blocks",
          out.status is Status.BLOCKED_PROCESSES and "1 claude.exe" in out.detail,
          out)
    # nothing by that name at all: no reason to pay for the path pass
    runner = _FakeCli(versions=("2.1.224 (Claude Code)",), available="2.1.224")
    cli_update.run_gate([claude], runner)
    check("cli-update: nothing running means the path pass is never run",
          not any(a[0] == "powershell" for a in runner.argvs()),
          runner.argvs())
    # every ambiguity leans towards over-counting: a skipped update is
    # reportable, an upgrade against a locked file poisons the database
    for label, kwargs in (
            ("a path query that fails", dict(paths_rc=1)),
            ("a path that cannot be read", dict(paths=["?"] * 3)),
            ("a path pass that sees less than the name pass", dict(paths=[]))):
        runner = _FakeCli(versions=("2.1.224 (Claude Code)",),
                          available="2.1.231", alive=3, **kwargs)
        out = cli_update.run_gate([claude], runner)[0]
        check(f"cli-update: {label} still blocks",
              out.status is Status.BLOCKED_PROCESSES
              and not any(a[0] == "winget" for a in runner.argvs()), out)
    # two spellings of one file must agree: the live paths differed in case
    # alone (`claude.EXE` from the resolver, `claude.exe` from the listing)
    runner = _FakeCli(versions=("2.1.224 (Claude Code)",),
                      available="2.1.231", alive=1,
                      paths=[r"C:\FAKE\CLAUDE.EXE"])
    out = cli_update.run_gate([claude], runner)[0]
    check("cli-update: a live process whose path differs only in case is "
          "the target, and blocks",
          out.status is Status.BLOCKED_PROCESSES
          and not any(a[0] == "winget" for a in runner.argvs()), out)
    # winget also installs a symlink shim, and a session launched through it
    # reports the LINK -- a plain string compare would call it somebody else's
    tmp = tempfile.mkdtemp(prefix="aihive-cliupd-")
    real = os.path.join(tmp, "claude.exe")
    link = os.path.join(tmp, "link-claude.exe")
    with open(real, "wb") as fh:
        fh.write(b"x")
    linked = True
    try:
        os.symlink(real, link)
    except (OSError, NotImplementedError, AttributeError):
        linked = False          # Windows without developer mode / admin
    if linked:
        shim_target = cli_update.Target(
            key="claude", label="Claude Code", exe=real,
            process_names=("claude.exe",), winget_id="Anthropic.ClaudeCode")
        runner = _FakeCli(versions=("2.1.224 (Claude Code)",),
                          available="2.1.231", alive=1, paths=[link])
        out = cli_update.run_gate([shim_target], runner)[0]
        check("cli-update: a process launched through the winget shim is "
              "recognised as the same binary",
              out.status is Status.BLOCKED_PROCESSES, out)
    shutil.rmtree(tmp, ignore_errors=True)


def test_cli_update_parallel():
    """Every target is checked and installed AT ONCE (reported: startup paid
    for each CLI in turn), the report keeps the targets' order whatever order
    they finished in, and one target that blows up fails alone."""
    import threading
    from app import cli_update
    from app.cli_update import Status

    claude, agy, native = _gate_targets()
    codex = cli_update.Target(key="openai", label="Codex CLI",
                              exe=r"C:\fake\codex.exe", self_update=("update",))
    grok = cli_update.Target(key="grok", label="Grok CLI",
                             exe=r"C:\fake\grok.exe", self_update=("update",))
    targets = [native, agy, codex, grok]

    # every target's `--version` waits until all four are inside one: a gate
    # that ran them one after another would break the barrier (timeout)
    barrier = threading.Barrier(len(targets), timeout=5)
    inner = _FakeCli(versions=("1.0.0",))

    def meeting(argv, timeout):
        if list(argv)[-1] == "--version" and not barrier.broken:
            try:
                barrier.wait()
            except threading.BrokenBarrierError:
                pass
        return inner(argv, timeout)

    outs = cli_update.run_gate(targets, meeting)
    check("cli-update parallel: all four CLIs were in their checks at the "
          "same time", not barrier.broken, [o.status for o in outs])
    check("cli-update parallel: every target is reported, in the targets' "
          "order", [o.target for o in outs]
          == ["claude", "gemini", "openai", "grok"]
          and all(o.status is Status.UP_TO_DATE for o in outs), outs)
    check("cli-update parallel: Codex and Grok run their own `update`",
          [r"C:\fake\codex.exe", "update"] in inner.argvs()
          and [r"C:\fake\grok.exe", "update"] in inner.argvs(), inner.argvs())

    # the FIRST target finishing LAST still comes back first
    release = threading.Event()
    events = []
    inner = _FakeCli(versions=("1.0.0",))

    def slow_first(argv, timeout):
        if list(argv)[0] == native.exe and list(argv)[-1] == "update":
            release.wait(5)
        return inner(argv, timeout)

    def note(kind, payload):
        events.append((kind, payload))
        if kind == "outcome" and payload.target == "gemini":
            release.set()           # Claude's install ends only after agy's

    outs = cli_update.run_gate([native, agy], slow_first, on_event=note)
    done = [p.target for k, p in events if k == "outcome"]
    check("cli-update parallel: a later target can finish first ...",
          done == ["gemini", "claude"], done)
    check("cli-update parallel: ... and the report keeps the targets' order",
          [o.target for o in outs] == ["claude", "gemini"], outs)
    audit_after = [i for i, (k, p) in enumerate(events) if k == "audit"
                   and " claude " in f" {p} "]
    claude_outcome = next(i for i, (k, p) in enumerate(events)
                          if k == "outcome" and p.target == "claude")
    check("cli-update parallel: a target's audit lines follow its outcome",
          audit_after and all(i > claude_outcome for i in audit_after),
          events)

    # one runner that raises for one CLI: that CLI fails, the rest finish
    inner = _FakeCli(versions=("1.0.0",))

    def broken_grok(argv, timeout):
        if list(argv)[0] == grok.exe:
            raise RuntimeError("boom")
        return inner(argv, timeout)

    outs = cli_update.run_gate([agy, grok], broken_grok)
    check("cli-update parallel: a target that raises is FAILED, alone",
          [o.status for o in outs] == [Status.UP_TO_DATE, Status.FAILED]
          and "boom" in outs[1].detail and outs[1].label == "Grok CLI", outs)
    check("cli-update parallel: a disabled gate still runs nothing",
          [o.status for o in cli_update.run_gate(targets, inner,
                                                 enabled=False)]
          == [Status.DISABLED] * 4)


def test_cli_update_codex_grok_targets():
    """Codex and Grok join the gate as self-updating targets. Their own
    installers never overwrite a running binary (Codex: a new release folder;
    Grok: renames the running file), so they count no process; an npm shim
    replaces its package folder in place, so a process running from inside
    THAT folder blocks it, and one outside does not (the Codex desktop app
    runs a codex.exe all day)."""
    from app import cli_update, providers
    from app.cli_update import Status

    tmp = Path(tempfile.mkdtemp(prefix="aihive-cliupd-cg-"))
    try:
        rel = tmp / ".codex" / "packages" / "standalone" / "releases" / \
            "0.178.0-x86_64-pc-windows-msvc" / "bin"
        rel.mkdir(parents=True)
        (rel / "codex.exe").write_bytes(b"x")
        standalone = cli_update._codex_target(str(rel / "codex.exe"))
        check("cli-update targets: a standalone Codex updates itself and "
              "counts no process",
              standalone.key == "openai" and standalone.self_update
              == ("update",) and standalone.process_names == ()
              and standalone.winget_id is None, standalone)

        npm = tmp / "npm"
        pkg = npm / "node_modules" / "@openai" / "codex"
        pkg.mkdir(parents=True)
        (npm / "codex.cmd").write_text(
            '@"%dp0%\\node_modules\\@openai\\codex\\bin\\codex.js" %*\r\n',
            encoding="utf-8")
        shim = cli_update._codex_target(str(npm / "codex.cmd"))
        check("cli-update targets: an npm Codex is locked by its package's "
              "@openai folder", shim.process_names == ("codex.exe",)
              and [cli_update._canonical(d) for d in shim.lock_dirs]
              == [cli_update._canonical(str(pkg.parent))], shim)
        desktop = (r"C:\Program Files\WindowsApps\OpenAI.Codex_26_x64__p"
                   r"\app\resources\codex.exe")
        # the platform package npm may nest inside `codex` or hoist beside it
        nested = str(pkg / "node_modules" / "@openai" / "codex-win32-x64"
                     / "vendor" / "codex.exe")
        hoisted = str(pkg.parent / "codex-win32-x64" / "vendor" / "codex.exe")
        for where, inside in (("nested", nested), ("hoisted", hoisted)):
            runner = _FakeCli(versions=("codex-cli 0.178.0",), alive=2,
                              paths=[desktop, inside])
            out = cli_update.run_gate([shim], runner)[0]
            check(f"cli-update targets: a codex.exe running from the {where} "
                  "platform package blocks the update, and only that one is "
                  "counted",
                  out.status is Status.BLOCKED_PROCESSES
                  and "1 codex.exe" in out.detail
                  and [str(npm / "codex.cmd"), "update"]
                  not in runner.argvs(), out)
        runner = _FakeCli(versions=("codex-cli 0.178.0",), alive=1,
                          paths=[desktop])
        out = cli_update.run_gate([shim], runner)[0]
        check("cli-update targets: the Codex desktop app's codex.exe does "
              "not block it",
              out.status is Status.UP_TO_DATE
              and [str(npm / "codex.cmd"), "update"] in runner.argvs(), out)
        check("cli-update targets: Codex's version line parses",
              out.before == "0.178.0", out)
        # a hand-written shim naming a package elsewhere, with an old package
        # still beside it: a codex running from EITHER one blocks the update
        far = tmp / "far" / "node_modules" / "@openai" / "codex"
        far.mkdir(parents=True)
        (npm / "custom.cmd").write_text(
            f'@ECHO off\r\nnode "{far}\\bin\\codex.js" %*\r\n',
            encoding="utf-8")
        custom = cli_update._codex_target(str(npm / "custom.cmd"))
        running = str(far.parent / "codex-win32-x64" / "vendor" / "codex.exe")
        runner = _FakeCli(versions=("codex-cli 0.178.0",), alive=1,
                          paths=[running])
        out = cli_update.run_gate([custom], runner)[0]
        check("cli-update targets: a shim's named package is locked even when "
              "another package sits beside the shim",
              out.status is Status.BLOCKED_PROCESSES
              and cli_update._canonical(str(far.parent))
              in [cli_update._canonical(d) for d in custom.lock_dirs], custom)
        other = cli_update._codex_target(r"C:\tools\codex.exe")
        check("cli-update targets: any other codex.exe is counted by its "
              "exact path", other.process_names == ("codex.exe",)
              and other.lock_dirs == (), other)

        grok = cli_update._grok_target(r"C:\Users\x\.grok\bin\grok.exe")
        check("cli-update targets: Grok updates itself and counts no process",
              grok.key == "grok" and grok.self_update == ("update",)
              and grok.process_names == (), grok)
        check("cli-update targets: Grok's version line parses",
              cli_update.parse_version("grok 1.0.106 (f5c6f2a85b5a) [stable]")
              == "1.0.106")
        grok_shim = cli_update._grok_target(str(npm / "grok.cmd"))
        check("cli-update targets: an npm Grok is locked by its folder",
              grok_shim.process_names == ("grok.exe",)
              and grok_shim.lock_dirs == (str(npm),), grok_shim)

        # default_targets offers every installed CLI, and never a guess
        saved = (providers.detected, providers.resolve_program,
                 providers.resolve_claude)
        paths = {"claude": r"C:\fake\.local\bin\claude.exe",
                 "gemini": r"C:\fake\agy\bin\agy.exe",
                 "openai": str(rel / "codex.exe"),
                 "grok": r"C:\fake\.grok\bin\grok.exe"}
        try:
            providers.detected = lambda key: key in paths
            providers.resolve_program = lambda key: paths.get(key, "")
            providers.resolve_claude = lambda: paths["claude"]
            keys = [t.key for t in cli_update.default_targets()]
            check("cli-update targets: every installed CLI is a target",
                  keys == ["claude", "gemini", "openai", "grok"], keys)
            # a winget package is winget's to update, never `codex update`
            paths["openai"] = str(tmp / "AppData" / "Local" / "Microsoft" /
                                  "WinGet" / "Packages" /
                                  "OpenAI.Codex_Microsoft.Winget.Source_x"
                                  / "codex.exe")
            paths["grok"] = str(tmp / "AppData" / "Local" / "Microsoft" /
                                "WinGet" / "Packages" / "xAI.Grok_x" /
                                "grok.exe")
            keys = [t.key for t in cli_update.default_targets()]
            check("cli-update targets: a winget Codex or Grok is no "
                  "self-update target", keys == ["claude", "gemini"], keys)
            paths["openai"], paths["grok"] = "codex", "grok"
            keys = [t.key for t in cli_update.default_targets()]
            check("cli-update targets: a bare-name fallback is no install",
                  keys == ["claude", "gemini"], keys)
            del paths["openai"], paths["grok"]
            keys = [t.key for t in cli_update.default_targets()]
            check("cli-update targets: an absent CLI gets no target",
                  keys == ["claude", "gemini"], keys)
        finally:
            (providers.detected, providers.resolve_program,
             providers.resolve_claude) = saved
        check("cli-update targets: the panel names Codex and Grok by label",
              cli_update.last_check_summary([], ("openai", "grok"))
              == "Codex CLI and Grok CLI: still updating")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_cli_update_muse():
    """Muse was missing from the startup check. It is a target now, but its
    400 MB download never holds the window: the gate reads the release file
    Muse's launcher reads and only STARTS the launcher's own updater when
    that names another version."""
    import json
    from app import cli_update, providers
    from app.cli_update import RC_TIMEOUT, Status

    old, new = "1.5.5-R11585.1", "1.6.0-R12001.1"
    exe = rf"C:\fake\muse\muse-bin-{old}.exe"
    started, forced = [], []
    saved = (providers.detected, providers.resolve_program,
             providers.start_muse_update)
    env = {k: os.environ.pop(k, None)
           for k in ("MUSE_CHANNEL", "MUSE_NO_AUTO_UPDATE")}
    try:
        providers.detected = lambda key: key == "muse"
        providers.resolve_program = lambda key: exe if key == "muse" else ""
        providers.start_muse_update = \
            lambda now=None, force=False: forced.append(force) or True
        targets = cli_update.default_targets()
        check("cli-update muse: an installed Muse is a target",
              [t.key for t in targets] == ["muse"], targets)
        target = targets[0]
        check("cli-update muse: it reads the launcher's stable channel",
              cli_update.latest_argv(target)[-1]
              == "https://api.meta.ai/muse-code/channels/muse-stable")
        check("cli-update muse: a newer version skips the hourly wait",
              target.start_update() is True and forced == [True], forced)
        os.environ["MUSE_NO_AUTO_UPDATE"] = "1"
        check("cli-update muse: Muse's own opt-out is respected",
              cli_update.default_targets() == [])
        del os.environ["MUSE_NO_AUTO_UPDATE"]
        providers.resolve_program = lambda key: r"C:\fake\muse\muse.cmd"
        check("cli-update muse: no versioned binary, no target",
              cli_update.default_targets() == [])
    finally:
        (providers.detected, providers.resolve_program,
         providers.start_muse_update) = saved
        for key, value in env.items():
            os.environ.pop(key, None)
            if value is not None:
                os.environ[key] = value

    def gate(answer, starts=True):
        started.clear()
        calls, events = [], []
        fake = cli_update.replace(
            target, start_update=lambda: started.append(True) or starts)

        def runner(argv, timeout):
            calls.append(list(argv))
            return answer
        out = cli_update.run_gate(
            [fake], runner, on_event=lambda k, p: events.append(k))[0]
        return out, calls, events

    def release(version):
        return 0, json.dumps({"channel": "muse-stable", "version": version})

    out, calls, _ = gate(release(old))
    check("cli-update muse: the same version is up to date and starts nothing",
          out.status is Status.UP_TO_DATE and not started
          and cli_update.state_text(out) == "up to date (1.5.5)", out)
    check("cli-update muse: the check is one read, never the 400 MB binary",
          len(calls) == 1 and calls[0][0].endswith("curl.exe"), calls)
    out, _, events = gate(release(new))
    check("cli-update muse: another version starts the background download",
          out.status is Status.BACKGROUND and started == [True]
          and cli_update.state_text(out) == "downloading 1.6.0 in background",
          out)
    check("cli-update muse: it is never an install, which would hold Muse "
          "agents back on Skip", "install" not in events, events)
    check("cli-update muse: the audit line names both builds",
          any(old in line and new in line
              for line in cli_update.audit_lines(out)),
          cli_update.audit_lines(out))
    out, _, _ = gate(release("1.5.5-R11600.1"))
    check("cli-update muse: a new build of the same number counts",
          out.status is Status.BACKGROUND, out)
    for what, answer, status in (
            ("offline", (6, "curl: (6) no host"), Status.UNCHECKED),
            ("a page that is not JSON", (0, "<html>"), Status.UNCHECKED),
            ("a file with no version", (0, "[]"), Status.UNCHECKED),
            ("too slow", (RC_TIMEOUT, ""), Status.TIMEOUT)):
        out, _, _ = gate(answer)
        check(f"cli-update muse: {what} is left to Muse's updater, no nag",
              out.status is status and not started
              and cli_update.state_text(out) == "left to its own updater"
              and cli_update.pill_text([out]) == "", out)
    out, _, _ = gate(release(new), starts=False)
    check("cli-update muse: an updater that would not start is reported",
          out.status is Status.FAILED
          and "Muse Code" in cli_update.pill_text([out]), out)

    # force skips the hourly stamp; without it the stamp still holds
    import subprocess
    tmp = Path(tempfile.mkdtemp(prefix="aihive-muse-upd-"))
    launches = []
    saved_env = {k: os.environ.get(k)
                 for k in ("MUSE_NO_AUTO_UPDATE",
                           "MUSE_UPDATE_INTERVAL_SECONDS")}
    which, popen = providers.shutil.which, subprocess.Popen
    try:
        for key in saved_env:
            os.environ.pop(key, None)
        (tmp / ".muse-version").write_text(old + "\n", encoding="utf-8")
        (tmp / f"muse-bin-{old}.exe").write_bytes(b"x")
        (tmp / ".muse-launcher.ps1").write_text("", encoding="utf-8")
        (tmp / ".muse-update-checked-at").write_text("1000\n",
                                                     encoding="utf-8")
        providers.shutil.which = lambda name, *a, **k: str(tmp / "muse.cmd")
        subprocess.Popen = lambda argv, **k: launches.append(argv)
        check("cli-update muse: a recent stamp holds the plain update",
              providers.start_muse_update(now=1060) is False
              and launches == [], launches)
        check("cli-update muse: force runs the launcher's updater anyway",
              providers.start_muse_update(now=1060, force=True) is True
              and len(launches) == 1
              and launches[0][-1] == str(tmp / ".muse-launcher.ps1"),
              launches)
    finally:
        providers.shutil.which, subprocess.Popen = which, popen
        for key, value in saved_env.items():
            if value is not None:
                os.environ[key] = value
        shutil.rmtree(tmp, ignore_errors=True)


def test_cli_update_pill_and_switch():
    """The pill speaks only for the four statuses the user can act on. The
    Options switch is OFF by default (it installs software), emits only on
    a click, and Manage opens the Updates panel without touching it. A
    warning behind a closed Options panel lights the Options button."""
    from PySide6.QtWidgets import QApplication
    from app import cli_update
    from app.cli_update import Status
    from app.widgets.main_window import TopBar

    QApplication.instance() or QApplication([])

    # --- the pill speaks for exactly four statuses ---------------------
    def one(status):
        return cli_update.Outcome("claude", status, before="2.1.224",
                                  after="2.1.224", available="2.1.231",
                                  detail="rc=1 boom", label="Claude Code")

    speaks = [s for s in Status if cli_update.pill_text([one(s)])]
    check("cli-update: only the four reporting statuses show the pill",
          set(speaks) == {Status.BLOCKED_PROCESSES, Status.DB_STALE,
                          Status.REPORTED_BUT_UNCHANGED, Status.FAILED},
          speaks)
    check("cli-update: a clean gate says nothing at all",
          cli_update.pill_text([one(Status.UPDATED), one(Status.UP_TO_DATE),
                                one(Status.TIMEOUT), one(Status.DISABLED),
                                one(Status.NOT_INSTALLED)]) == "")

    # --- no em dash reaches the reader (the global check covers the
    # module; these are the strings it actually composes at runtime) --------
    composed = cli_update.pill_text([one(Status.DB_STALE)]) + \
        cli_update.pill_tooltip([one(Status.DB_STALE)])
    bar = TopBar()
    bar.set_auto_update(True)
    on_tip = bar.auto_update_btn.toolTip()
    bar.set_auto_update(False)
    off_tip = bar.auto_update_btn.toolTip()
    check("cli-update: no em dash in the pill or either tooltip",
          "\u2014" not in composed + on_tip + off_tip)
    check("cli-update: the switch's tooltip explains both states",
          on_tip.strip() != "" and off_tip.strip() != ""
          and on_tip != off_tip, (on_tip, off_tip))

    # --- the switch, and Manage, the door to the Updates panel ------------
    # `open_updates_panel` drives both from the panel's own signal, so they
    # are not two controls for one setting.
    check("cli-update toggle: defaults to OFF (it installs software)",
          not bar.auto_update() and not bar.auto_update_btn.isChecked())
    emitted, opened = [], []
    bar.autoUpdateToggled.connect(emitted.append)
    bar.updatesPanelRequested.connect(lambda: opened.append(True))
    bar.auto_update_btn.click()
    check("cli-update toggle: the switch arms the gate and emits True",
          emitted == [True] and opened == [] and bar.auto_update()
          and bar.auto_update_btn.isChecked(), (emitted, opened))
    bar.updates_manage_btn.click()
    check("cli-update toggle: Manage opens the panel and changes no preference",
          opened == [True] and emitted == [True] and bar.auto_update())
    bar.set_auto_update(False)
    check("cli-update toggle: set_auto_update does not re-emit",
          emitted == [True] and not bar.auto_update()
          and not bar.auto_update_btn.isChecked())
    bar.note_update_pending("")
    check("cli-update pill: hidden when there is nothing to report",
          not bar.update_pill.isVisibleTo(bar.options_panel)
          and not bar.options_btn.property("attention"))
    bar.note_update_pending("something", "the long form")
    check("cli-update pill: shown with its tooltip when there is",
          bar.update_pill.text() == "something"
          and bar.update_pill.toolTip() == "the long form"
          and bar.update_pill.isVisibleTo(bar.options_panel))
    check("cli-update pill: it also lights the Options button, so a warning "
          "behind a closed panel is not a secret",
          bar.options_btn.property("attention") is True
          and "something" in bar.options_btn.toolTip())
    # the detected install method is on the Manage button's tooltip: as a
    # caption under the switch it cost the panel two lines on a laptop
    door_tip = bar.updates_manage_btn.toolTip()
    bar.note_install_state("Claude Code, WinGet package")
    check("cli-update: the install method is named on Manage's tooltip",
          door_tip.strip() != "" and bar.updates_manage_btn.toolTip()
          .startswith("Claude Code, WinGet package\n")
          and bar.updates_manage_btn.toolTip().endswith(door_tip),
          bar.updates_manage_btn.toolTip())
    bar.note_install_state("")
    check("cli-update: ...and an unknown method leaves just the door's tip",
          bar.updates_manage_btn.toolTip() == door_tip,
          bar.updates_manage_btn.toolTip())
    bar.deleteLater()


def test_cli_update_window():
    """The window keeps the auto-update preference (OFF by default, saved
    under ui, restored after a real close and reopen), shows the gate's
    report without dirtying the session, and building a window never runs the
    gate."""
    from PySide6.QtWidgets import QApplication
    from app import cli_update
    from app.cli_update import Status
    from app.session_store import SessionStore
    from main import create_main_window

    app = QApplication.instance() or QApplication([])

    # --- ui.auto_update round-trips, defaults False, no version bump ---
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-cliupdate-"))
    store = SessionStore(path=tmp / "session.json")
    win = create_main_window(store)
    win._save_timer.stop()
    check("cli-update: a session that predates the feature defaults it OFF",
          not win._auto_update and not win.top_bar.auto_update())
    check("cli-update: the preference is persisted under ui",
          win._session_payload()["ui"]["auto_update"] is False)
    win._on_auto_update_toggled(True)
    check("cli-update: flipping the preference marks the session dirty",
          win._save_timer.isActive() and win._auto_update)
    check("cli-update: ...and it is what gets written",
          win._session_payload()["ui"]["auto_update"] is True)
    win._restore_ui_state({"ui": {"auto_update": True}})
    check("cli-update: the preference restores onto the window and the button",
          win._auto_update and win.top_bar.auto_update())
    win._restore_ui_state({"ui": {}})
    check("cli-update: a missing key still means OFF",
          not win._auto_update and not win.top_bar.auto_update())

    # a real close/reopen, which is the only way to catch a default assigned
    # AFTER _restore_ui_state has run (that exact bug hit the taskbar toggle)
    win._auto_update = True
    win.top_bar.set_auto_update(True)
    win._save_session()
    win.close()
    app.processEvents()
    again = create_main_window(SessionStore(path=tmp / "session.json"))
    check("cli-update: ON survives a close and reopen",
          again._auto_update and again.top_bar.auto_update())

    # --- the report, and the outcomes never touching session state ---------
    again._save_timer.stop()
    blocked = cli_update.Outcome("claude", Status.BLOCKED_PROCESSES,
                                 detail="3 claude.exe alive", label="Claude Code")
    again.note_update_outcomes([blocked])
    check("cli-update: the gate's report reaches the top-bar pill",
          again.top_bar.update_pill.isVisibleTo(
              again.top_bar.options_panel)
          and "Claude Code" in again.top_bar.update_pill.text(),
          again.top_bar.update_pill.text())
    check("cli-update: reporting an outcome NEVER marks the session dirty "
          "(outcomes are transient, only the preference persists)",
          not again._save_timer.isActive())
    check("cli-update: the window keeps the outcomes so the Updates panel can "
          "show them",
          again._update_outcomes == (blocked,)
          and "Claude Code" in cli_update.last_check_summary(
              again._update_outcomes))
    check("cli-update: ...and keeping them is transient too",
          not again._save_timer.isActive()
          and "update_outcomes" not in str(again._session_payload()))
    again.note_update_outcomes([cli_update.Outcome("claude", Status.UP_TO_DATE)])
    check("cli-update: a clean gate leaves the pill hidden",
          not again.top_bar.update_pill.isVisibleTo(
              again.top_bar.options_panel))

    again.close()
    app.processEvents()

    # --- the factory the suite shares does NO update work --------------
    real_runner, real_gate = cli_update.subprocess_runner, cli_update.run_gate
    touched = []
    cli_update.subprocess_runner = lambda *a, **k: touched.append(a) or (0, "")
    cli_update.run_gate = lambda *a, **k: touched.append(a) or []
    try:
        armed = SessionStore(path=tmp / "armed.json")
        armed.save({"ui": {"auto_update": True}})
        spare = create_main_window(armed)
        spare._save_timer.stop()
        check("cli-update: building a window with the toggle ON still runs "
              "nothing (the gate is opted into from main.py alone)",
              touched == [] and spare._auto_update, touched)
        spare.close()
        app.processEvents()
    finally:
        cli_update.subprocess_runner = real_runner
        cli_update.run_gate = real_gate


def test_cli_update_self_updating_words():
    """What a skipped check means depends on who updates the binary. After
    the native migration the splash flashed "took too long, skipped" on a
    launch where nothing was wrong, and the CLI updated itself a minute
    later: a self-updating target we failed to check is a non event, the
    same status on a package-managed one is a missed update."""
    from app import cli_update
    from app.cli_update import Status

    claude, _agy, native_claude = _gate_targets()

    def outcome(status, self_updating, **kw):
        return cli_update.Outcome("claude", status, label="Claude Code",
                                  self_updating=self_updating, **kw)

    self_late = outcome(Status.TIMEOUT, True, before="2.1.228",
                        detail="check exceeded 5s")
    winget_late = outcome(Status.TIMEOUT, False, before="2.1.224",
                          detail="check exceeded 5s")
    gemini_ok = cli_update.Outcome("gemini", Status.UP_TO_DATE, before="1.1.12",
                                   label="Gemini (agy)", self_updating=True)

    check("cli-update words: a self-updating CLI we could not check is left to "
          "its own updater, not reported as skipped",
          cli_update.state_text(self_late) == "left to its own updater")
    check("cli-update words: the same status on a package managed CLI still "
          "says the update was missed (nothing else will fetch one)",
          cli_update.state_text(winget_late) == "took too long, skipped")
    check("cli-update words: the shape is stamped on the outcome by check(), "
          "so no caller has to remember to set it",
          cli_update.check(native_claude,
                           _FakeCli(timeout_on=("--version",))).self_updating
          and not cli_update.check(claude,
                                   _FakeCli(timeout_on=("--version",))
                                   ).self_updating)

    check("cli-update pill: a self-updating CLI raises no nag, because every "
          "instruction the nag carries would be unnecessary",
          cli_update.pill_text([self_late, gemini_ok]) == ""
          and cli_update.pill_tooltip([self_late]) == "")
    self_busy = outcome(Status.BLOCKED_PROCESSES, True,
                        detail="3 claude.exe alive")
    winget_busy = outcome(Status.BLOCKED_PROCESSES, False,
                          detail="3 claude.exe alive")
    check("cli-update pill: ...and that holds for a locked file too, since a "
          "self-updating CLI does not need the user to close anything",
          cli_update.pill_text([self_busy]) == ""
          and "Claude Code" in cli_update.pill_text([winget_busy]))
    check("cli-update pill: the splash and the pill can never disagree, so an "
          "outcome the splash calls a non event never raises a nag",
          all(not cli_update.needs_pill(o)
              for o in (self_late, winget_late, self_busy, winget_busy)
              if cli_update.state_text(o)
              in cli_update._SELF_UPDATING_TEXT.values())
          and cli_update.needs_pill(winget_busy))

    # the durable copy. The pill speaks only for what the user can act on, so
    # without this the others would show nowhere.
    summary = cli_update.last_check_summary([self_late, gemini_ok])
    check("cli-update panel: the last check reports EVERY outcome, including "
          "the ones the pill deliberately withholds",
          "Claude Code: left to its own updater" in summary
          and "Gemini (agy): up to date (1.1.12)" in summary, summary)
    check("cli-update panel: ...and names anything still installing",
          "Gemini (agy): still updating" in
          cli_update.last_check_summary([self_late], ("gemini",)))

    check("cli-update audit: the timeout line records which shape it describes",
          cli_update.audit_lines(self_late)[-1].endswith(
              "(self-updating, left to the CLI)")
          and cli_update.audit_lines(winget_late)[-1].endswith("exceeded 5s"),
          cli_update.audit_lines(self_late))


class _Gate:
    """A StartupUpdates whose gate thread posts only what a test says, on a
    clock the test moves."""

    def __init__(self, targets, store=None):
        import threading
        from app import cli_update
        from app.widgets.startup_updates import StartupUpdates
        self.now, self._over = 100.0, threading.Event()
        self.updates = StartupUpdates(store, targets=targets,
                                      runner=_FakeCli(),
                                      clock=lambda: self.now)
        self.updates._run = lambda put: self._over.wait(30)
        self.updates.start()
        self.updates._timer.stop()      # the test drains
        self._outcome = cli_update.Outcome

    def post(self, kind, payload):
        self.updates._events.put((kind, payload))
        self.updates.drain()

    def ends(self, key, status=None, **kw):
        from app.cli_update import Status
        self.post("outcome", self._outcome(key, status or Status.UP_TO_DATE,
                                           **kw))

    def wait(self, seconds):
        self.now += seconds
        self.updates.drain()

    def over(self):
        import time as _t
        self._over.set()
        end = _t.time() + 10
        while self.updates._events.empty() and _t.time() < end:
            _t.sleep(0.01)
        self.updates.drain()


def test_cli_update_startup():
    """The startup check runs off the GUI thread while the window opens
    (reported by PERF startup: every launch waited 4 to 15 s for its slowest
    CLI), and lets each provider's agents go as soon as its own check is
    over, never later than that because of another CLI."""
    from PySide6.QtWidgets import QApplication
    from app import cli_update
    from app.cli_update import Status
    from app.widgets.startup_updates import (OFFER_S, QUIET_S, SIDE_BY_SIDE_S,
                                             StartupUpdates)
    from dataclasses import replace

    QApplication.instance() or QApplication([])
    claude, agy, native_claude = _gate_targets()
    audits = []

    class _Audits:
        def audit(self, line):
            audits.append(line)

    # the real gate, end to end through its thread
    runner = _FakeCli(versions=("2.1.224 (Claude Code)", "2.1.231 (Claude Code)"),
                      available="2.1.231")
    updates = StartupUpdates(_Audits(), targets=[claude], runner=runner)
    events = []
    updates.released.connect(lambda key: events.append(key))
    updates.finished.connect(lambda: events.append("finished"))
    updates.start()
    check("cli-update startup: a provider waits from the start of its check",
          updates.wait_text("claude") == "checking Claude Code for updates…"
          and updates.wait_text("gemini") == ""
          and updates.unfinished() == ("claude",), updates.wait_text("claude"))
    deadline = time.time() + 10
    while "finished" not in events and time.time() < deadline:
        pump(20)
    check("cli-update startup: the gate ran off the GUI thread and reported",
          events == ["claude", "finished"]
          and [o.status for o in updates.outcomes()] == [Status.UPDATED]
          and updates.wait_text("claude") == "" and updates.unfinished() == (),
          (events, updates.outcomes()))
    check("cli-update startup: session.log has the update and how long each "
          "check took", any(x.startswith("UPDATE claude") for x in audits)
          and any(x.startswith("PERF cli_updates claude=") and " total=" in x
                  for x in audits), audits)

    # one CLI's end frees that CLI alone, and its words follow its progress
    gate = _Gate([claude, agy])
    updates, freed, said, ran = gate.updates, [], [], []
    updates.released.connect(freed.append)
    updates.progress.connect(
        lambda key: said.append((key, updates.wait_text(key))))
    updates.after("gemini", lambda: ran.append("gemini"))
    updates.after("grok", lambda: ran.append("grok"))
    check("cli-update startup: `after` runs at once for a CLI not checked",
          ran == ["grok"])
    gate.ends("gemini")
    check("cli-update startup: a finished check frees its own provider only",
          freed == ["gemini"] and updates.wait_text("claude") != ""
          and ran == ["grok", "gemini"], (freed, ran))
    gate.wait(QUIET_S)
    gate.post("found", (claude, "2.1.231"))
    check("cli-update startup: the words follow what the updater does",
          [t for k, t in said if k == "claude"]
          == ["updating Claude Code, this can take a while…",
              "installing Claude Code 2.1.231…"], said)
    check("cli-update startup: a key before the offer starts nothing",
          updates.skip("claude") is False and freed == ["gemini"])
    gate.wait(OFFER_S)
    check("cli-update startup: a CLI replaced in place is never let go by "
          "itself, but after a minute its card offers it",
          freed == ["gemini"]
          and "Press a key" in updates.wait_text("claude"),
          updates.wait_text("claude"))
    check("cli-update startup: ...and then a key starts its agents",
          updates.skip("claude") is True and freed == ["gemini", "claude"]
          and updates.unfinished() == ("claude",), freed)
    gate.over()
    check("cli-update startup: a gate that ends without an outcome leaves "
          "nothing waiting", updates.unfinished() == ()
          and freed == ["gemini", "claude"])

    # an updater that hangs must not hold agents it cannot hurt
    beside = replace(native_claude, side_by_side=True)
    gate = _Gate([beside])
    freed = []
    gate.updates.released.connect(freed.append)
    gate.wait(SIDE_BY_SIDE_S - 1)
    early = list(freed)
    gate.wait(1)
    check("cli-update startup: a CLI updated beside the running one holds its "
          "agents 15 s at most", early == [] and freed == ["claude"]
          and gate.updates.unfinished() == ("claude",), (early, freed))
    gate.ends("claude")
    check("cli-update startup: ...and is let go once", freed == ["claude"])
    gate.over()

    # a gate that crashes still lets every agent start
    updates = StartupUpdates(None, targets=[claude], runner=runner)
    freed = []
    updates.released.connect(freed.append)

    def boom(_put):
        raise SystemExit
    updates._run = boom
    updates.start()
    deadline = time.time() + 10
    while not freed and time.time() < deadline:
        pump(20)
    check("cli-update startup: a crashed gate lets every agent start",
          freed == ["claude"])
    check("cli-update startup: no em dash in any waiting line",
          "\u2014" not in "".join(t for _k, t in said))

    # the runner behind it: lines arrive while the child still runs
    script = ("import sys, time; print('one', flush=True); time.sleep(1); "
              "print('two', file=sys.stderr); sys.exit(3)")
    at = []
    rc, text = cli_update.streaming_runner(
        [sys.executable, "-c", script], 30,
        lambda line: at.append((line.strip(), time.time())))
    check("cli-update stream: each line is handed over as it is printed",
          [w for w, _ in at] == ["one", "two"] and at[1][1] - at[0][1] > 0.5
          and (rc, text) == (3, "one\ntwo\n"), (rc, text, at))
    check("cli-update stream: a command that hangs is stopped and reported",
          cli_update.streaming_runner(
              [sys.executable, "-c", "import time; time.sleep(60)"], 1,
              at.append) == (cli_update.RC_TIMEOUT, ""))


def test_cli_update_agents_wait():
    """With the window open during the check, no agent may run a CLI that is
    still being checked, whoever starts it: its start waits under the card's
    loader, goes ahead by itself, and a save meanwhile keeps it running. Every
    other agent starts at once, in hidden workspaces too, and a usage poll
    that runs the CLI waits with it."""
    from PySide6.QtWidgets import QApplication
    from app.process_worker import WorkerState
    from app.pty_worker import HAS_CONPTY
    from app.session_store import SessionStore
    from main import create_main_window
    from .sessions import _saved_agent, _saved_session

    if not HAS_CONPTY:
        return
    QApplication.instance() or QApplication([])
    claude, agy, _native = _gate_targets()
    home = Path(tempfile.mkdtemp(prefix="aihive-cli-wait-"))
    store = SessionStore(path=home / "session.json")
    store.save(_saved_session(home, {
        "w1": [_saved_agent("claude", "Front C", home, running=True),
               _saved_agent("gemini", "Front G", home, running=True),
               _saved_agent("gemini", "Stopped G", home, running=False)],
        "w2": [_saved_agent("gemini", "Back G", home, running=True),
               _saved_agent("claude", "Back C", home, running=True)]}))
    gate = _Gate([claude, agy])
    win = create_main_window(store)
    win._save_timer.stop()
    spawned, polls, probes = [], [], []
    try:
        from app import cli_install
        win.claude_install_situation = lambda: probes.append(1) or \
            cli_install.detect("")
        by = {a.spec.name: a for a in win.manager.all_agents()}
        for name, agent in by.items():
            agent.worker.start = lambda a=agent: (
                spawned.append(a.spec.name),
                a.worker._set_state(WorkerState.STARTING),
                a.worker._set_state(WorkerState.RUNNING))
            agent.worker.restart = lambda a=agent: spawned.append(
                "restart " + a.spec.name)
            agent.worker.is_running = lambda a=agent: (
                a.spec.name in spawned)
            agent.prompt_ready = lambda: True
        win.arm_cli_updates(gate.updates)
        poller = win._usage_pollers["gemini"]
        poller.wanted = lambda: True
        from dataclasses import replace
        poller.source = replace(poller.source,
                                fetch=lambda: polls.append(1))
        poller.start()
        win.refresh_install_state()
        early = list(probes)
        gate.ends("claude")
        check("cli-update wait: our own claude --version waits for Claude's "
              "check, which would count it as an agent and skip the update",
              early == [] and probes == [1], (early, probes))
        win.show()
        win.autostart_active_workspace()
        pump(900)
        card = win._card_for_agent(by["Front G"].id)
        check("cli-update wait: agents of a checked CLI start, in a hidden "
              "workspace too, and none of the one still being checked",
              sorted(spawned) == ["Back C", "Front C"], spawned)
        check("cli-update wait: the waiting card shows its loader and why",
              card.boot.is_active() and not card.overlay.isVisibleTo(card)
              and card.boot._caption
              == "checking Gemini (agy) for updates…",
              card.boot._caption)
        check("cli-update wait: a save meanwhile keeps them running",
              all(win.manager._agent_dict(by[n])["running"]
                  for n in ("Front G", "Back G")))
        check("cli-update wait: a usage poll that runs that CLI waits",
              polls == [] and poller.is_running())
        card._on_key_input("x")
        by["Stopped G"].restart()
        gate.post("found", (agy, "1.6.9"))
        check("cli-update wait: a Restart waits too, and the loader's words "
              "follow the updater", "restart Stopped G" not in spawned
              and card.boot._caption == "installing Gemini (agy) 1.6.9…",
              (spawned, card.boot._caption))
        gate.ends("gemini")
        check("cli-update wait: the end of the check makes the starts asked "
              "for, a Restart as a Restart",
              "Front G" in spawned and "restart Stopped G" in spawned
              and not by["Front G"].start_coming(), spawned)
        pump(900)
        check("cli-update wait: the hidden workspace's agent follows, each "
              "agent started once", sorted(spawned)
              == ["Back C", "Back G", "Front C", "Front G",
                  "restart Stopped G"], spawned)
        check("cli-update wait: ...and the usage is read", polls == [1], polls)
    finally:
        gate.over()
        poller.stop()
        win.close()
        QApplication.processEvents()
        shutil.rmtree(home, ignore_errors=True)


class _FakeInstall:
    """A recording `Runner` for the install-method control.

    Same rule as `_FakeCli`: no check below shells out, installs anything, or
    touches the user's real `~/.claude/settings.json`. `versions` maps a
    canonical exe path to what `--version` prints; `lands` is merged in when the
    installer runs, which is how "the installer reported success but the file
    did not change" is expressed."""

    def __init__(self, versions=None, lands=None, install=(0, "installed"),
                 alive=0, paths=None, winget=(0, "")):
        from app.cli_update import _canonical
        self.calls = []
        self._canon = _canonical
        self.versions = {_canonical(k): v for k, v in (versions or {}).items()}
        self.lands = {_canonical(k): v for k, v in (lands or {}).items()}
        self.install = install
        self.alive = alive
        self.paths = paths
        self.winget = winget

    def argvs(self):
        return [list(a) for a in self.calls]

    def mutating(self):
        """Every argv that could change installed software."""
        return [a for a in self.argvs()
                if any(t in " ".join(a).lower()
                       for t in ("install", "uninstall", "upgrade", "irm "))]

    def __call__(self, argv, timeout=0):
        argv = list(argv)
        self.calls.append(argv)
        joined = " ".join(argv)
        if argv[0] == "tasklist":
            name = argv[2].split()[-1]
            body = "\n".join(f"{name}   {1000 + i} Console  1  285,000 K"
                             for i in range(max(0, self.alive)))
            return 0, body or "INFO: No tasks are running"
        if argv[0] == "powershell" and "Get-CimInstance" in joined:
            lines = self.paths if self.paths is not None else []
            return 0, "\n".join(lines)
        if argv[0] == "powershell":            # the documented installer
            self.versions.update(self.lands)
            return self.install
        if argv[-1] == "--version":
            found = self.versions.get(self._canon(argv[0]), "")
            return (0, found) if found else (1, "not found")
        if argv[0] == "winget":
            return self.winget
        return 0, ""

def _install_paths(prefix):
    """A temp folder with where a WinGet and a native Claude Code live."""
    tmp = Path(tempfile.mkdtemp(prefix=prefix))
    winget_exe = str(tmp / "Microsoft" / "WinGet" / "Packages"
                     / "Anthropic.ClaudeCode_x" / "claude.exe")
    native_exe = str(tmp / "home" / ".local" / "bin" / "claude.exe")
    return tmp, winget_exe, native_exe


def test_cli_install_detect():
    """The consented switch onto the self-updating native install.

    Root cause it exists for: a package-manager Claude Code does not update
    itself and no setting fixes that, while model aliases resolve CLIENT-SIDE
    from a table baked into the installed binary, so a stale file silently
    cannot launch newer models. The install method IS the behaviour, hence a
    migration rather than a preference.

    Everything is driven through injected runners and temporary directories:
    no check installs anything, shells out, or touches the real settings file.
    """
    import json as _json
    from app import cli_install
    from app.cli_install import InstallKind, UpdateState

    tmp, winget_exe, native_exe = _install_paths("ai-hive-migrate-")

    # --- classify_install: the PATH is the only thing that tells the two
    # installs apart (identical binary, version string and process name) ------
    check("cli-install: a WinGet-Packages path classifies as WINGET",
          cli_install.classify_install(
              r"C:\Users\x\AppData\Local\Microsoft\WinGet\Packages"
              r"\Anthropic.ClaudeCode_y\claude.exe") is InstallKind.WINGET)
    check("cli-install: a .local\\bin path classifies as NATIVE",
          cli_install.classify_install(r"C:\Users\x\.local\bin\claude.exe")
          is InstallKind.NATIVE)
    check("cli-install: an npm global path classifies as NPM",
          cli_install.classify_install(r"C:\Users\x\AppData\Roaming\npm\claude.cmd")
          is InstallKind.NPM
          and cli_install.classify_install(
              r"C:\x\node_modules\.bin\claude.exe") is InstallKind.NPM)
    check("cli-install: no binary at all is MISSING",
          cli_install.classify_install("") is InstallKind.MISSING
          and cli_install.classify_install("claude.exe") is InstallKind.MISSING)
    # case and symlink: winget also installs a Links shim, so a plain string
    # compare would read the user's own session as somebody else's program
    real = tmp / "packages" / "Microsoft" / "WinGet" / "Packages" / "A_x"
    real.mkdir(parents=True, exist_ok=True)
    (real / "claude.exe").write_text("x", encoding="utf-8")
    check("cli-install: classification ignores case",
          cli_install.classify_install(
              str(real / "claude.exe").upper()) is InstallKind.WINGET)
    link = tmp / "Links" / "claude.exe"
    link.parent.mkdir(parents=True, exist_ok=True)
    linked = True
    try:
        os.symlink(real / "claude.exe", link)
    except (OSError, NotImplementedError, AttributeError):
        linked = False       # unprivileged Windows cannot create a symlink
    check("cli-install: a symlink shim resolves to its target's install kind",
          (not linked) or cli_install.classify_install(str(link))
          is InstallKind.WINGET)

    # --- detect: one state per machine, and never a boolean --------------
    settings = tmp / "settings.json"
    settings.write_text(_json.dumps({"model": "opus", "permissions": {"a": 1}}),
                        encoding="utf-8")

    def situation(exe, policies=()):
        return cli_install.detect(exe, str(settings), policies=list(policies))

    got = situation(winget_exe)
    check("cli-install: a winget install with no policy offers the migration",
          got.state is UpdateState.MANAGED and got.actionable(), got)
    got = situation(native_exe)
    check("cli-install: a native install with no disabling key is SELF_ACTIVE",
          got.state is UpdateState.SELF_ACTIVE and got.paused_key == "", got)
    settings.write_text(_json.dumps(
        {"model": "opus", "env": {"DISABLE_AUTOUPDATER": "1"}}),
        encoding="utf-8")
    got = situation(native_exe)
    check("cli-install: DISABLE_AUTOUPDATER reads as SELF_PAUSED, and the key "
          "is named",
          got.state is UpdateState.SELF_PAUSED
          and got.paused_key == "DISABLE_AUTOUPDATER", got)
    settings.write_text(_json.dumps({"env": {"DISABLE_UPDATES": "1"}}),
                        encoding="utf-8")
    check("cli-install: DISABLE_UPDATES also reads as SELF_PAUSED",
          situation(native_exe).state is UpdateState.SELF_PAUSED
          and situation(native_exe).paused_key == "DISABLE_UPDATES")
    settings.write_text(_json.dumps({}), encoding="utf-8")
    got = situation(r"C:\Users\x\AppData\Roaming\npm\claude.cmd")
    check("cli-install: an npm install already auto-updates, so nothing is "
          "offered",
          got.state is UpdateState.NOT_APPLICABLE and not got.actionable(), got)
    got = situation(native_exe, policies=[{"autoUpdatesChannel": "stable"}])
    check("cli-install: managed settings enforcing updates lock the control, "
          "with the reason shown",
          got.state is UpdateState.LOCKED_BY_POLICY and not got.actionable()
          and "managed settings" in got.detail, got)
    check("cli-install: a policy pinning the env key locks it too",
          situation(native_exe,
                    policies=[{"env": {"DISABLE_UPDATES": "1"}}]).state
          is UpdateState.LOCKED_BY_POLICY)
    check("cli-install: the managed path read is the documented one, not a "
          "guess",
          cli_install.managed_settings_path().endswith(
              os.path.join("ClaudeCode", "managed-settings.json")),
          cli_install.managed_settings_path())


def test_cli_install_migrate():
    """The native install runs Anthropic's documented installer line and
    nothing else, and succeeds only when the file it leaves reports a
    version no older than the one the user had. A PATH fix for the user's
    own terminal is reported, and can never fail the migration."""
    from app import cli_install, cli_update

    tmp, winget_exe, native_exe = _install_paths("ai-hive-migrate-")

    # --- the installer line is the documented one, and only that ---------
    argv = cli_install.install_argv()
    check("cli-install: the installer is Anthropic's documented one",
          argv[0] == "powershell" and "irm https://claude.ai/install.ps1 | iex"
          in " ".join(argv), argv)
    check("cli-install: ...and it never runs winget",
          "winget" not in " ".join(argv).lower(), argv)
    # CLAUDE_CODE_PACKAGE_MANAGER_AUTO_UPDATE is deliberately unsupported: it
    # makes a RUNNING Claude Code invoke `winget upgrade` on itself, which is
    # the exact act that writes the false winget database record cli_update.py
    # exists to prevent. It is named in the module docstring as a decision and
    # must never become code, so this asserts the module sets no env at all.
    module_src = (ROOT / "app" / "cli_install.py").read_text(encoding="utf-8")
    panel_src = (ROOT / "app" / "widgets" / "update_panel.py").read_text(encoding="utf-8")
    check("cli-install: no code path ever sets an environment variable, so "
          "CLAUDE_CODE_PACKAGE_MANAGER_AUTO_UPDATE can never be turned on",
          "os.environ[" not in module_src and "putenv" not in module_src
          and "CLAUDE_CODE_PACKAGE_MANAGER_AUTO_UPDATE" not in panel_src)

    # --- migrate decides success by RE-READING THE FILE ------------------
    runner = _FakeInstall(lands={native_exe: "2.1.231 (Claude Code)"})
    out = cli_install.migrate(runner, launcher=native_exe, before="2.1.224")
    check("cli-install: a migration whose file really moved is ok",
          out.ok and out.after == "2.1.231", out)
    check("cli-install: the transition is audited",
          cli_install.audit_lines(out) == ["CLI-MIGRATE-OK 2.1.224 -> 2.1.231"],
          cli_install.audit_lines(out))
    runner = _FakeInstall()          # installer says rc 0, nothing landed
    out = cli_install.migrate(runner, launcher=native_exe, before="2.1.224")
    check("cli-install: an installer that reports success while the file did "
          "not change is a FAILURE",
          not out.ok and not out.after, out)
    check("cli-install: ...and the failure is audited, not the success",
          cli_install.audit_lines(out)[0].startswith("CLI-MIGRATE-FAIL"))
    runner = _FakeInstall(lands={native_exe: "2.1.200"})
    out = cli_install.migrate(runner, launcher=native_exe, before="2.1.224")
    check("cli-install: a native build OLDER than the one you had is refused",
          not out.ok and "older" in out.detail, out)
    slow = _FakeInstall(install=(cli_update.RC_TIMEOUT, ""))
    out = cli_install.migrate(slow, launcher=native_exe, before="2.1.224")
    check("cli-install: an installer that never finished claims no version",
          not out.ok and out.after == "" and out.before == "2.1.224", out)

    # --- a successful migrate fixes the USER'S OWN terminal's PATH too --
    # `path_updater` is injected exactly like `runner`: the suite must never
    # touch the real Windows User PATH registry key, so these drive FAKE
    # updaters and never call the real `ensure_native_on_path`.
    runner = _FakeInstall(lands={native_exe: "2.1.231 (Claude Code)"})
    out = cli_install.migrate(runner, launcher=native_exe, before="2.1.224")
    check("cli-install: with no path_updater given, nothing is added and "
          "nothing is audited about PATH (the default the suite exercises)",
          out.path_added is False
          and cli_install.audit_lines(out) == ["CLI-MIGRATE-OK 2.1.224 -> 2.1.231"],
          (out, cli_install.audit_lines(out)))
    runner = _FakeInstall(lands={native_exe: "2.1.231 (Claude Code)"})
    out = cli_install.migrate(runner, launcher=native_exe, before="2.1.224",
                              path_updater=lambda: True)
    check("cli-install: a path_updater that changed PATH is reflected on the "
          "result and audited",
          out.ok and out.path_added is True
          and cli_install.audit_lines(out) == [
              "CLI-MIGRATE-OK 2.1.224 -> 2.1.231",
              "CLI-MIGRATE-PATH added .local\\bin to the User PATH"],
          (out, cli_install.audit_lines(out)))
    runner = _FakeInstall(lands={native_exe: "2.1.231 (Claude Code)"})
    out = cli_install.migrate(runner, launcher=native_exe, before="2.1.224",
                              path_updater=lambda: False)
    check("cli-install: a path_updater reporting 'already there' adds nothing",
          out.ok and out.path_added is False
          and cli_install.audit_lines(out) == ["CLI-MIGRATE-OK 2.1.224 -> 2.1.231"],
          out)

    def _boom():
        raise OSError("registry is locked")

    runner = _FakeInstall(lands={native_exe: "2.1.231 (Claude Code)"})
    out = cli_install.migrate(runner, launcher=native_exe, before="2.1.224",
                              path_updater=_boom)
    check("cli-install: a PATH nicety that raises never takes the migration "
          "itself down with it",
          out.ok and out.after == "2.1.231" and out.path_added is False, out)

    # `_compute_updated_path` is the pure decision `ensure_native_on_path`
    # makes before ever touching the registry, and is tested directly for
    # that reason.
    check("cli-install: an empty PATH becomes just the target",
          cli_install._compute_updated_path("", r"C:\u\.local\bin")
          == r"C:\u\.local\bin")
    check("cli-install: the target is appended after existing entries",
          cli_install._compute_updated_path(
              r"C:\a;C:\b", r"C:\u\.local\bin")
          == r"C:\a;C:\b;C:\u\.local\bin")
    check("cli-install: an exact match already on PATH changes nothing",
          cli_install._compute_updated_path(
              r"C:\a;C:\u\.local\bin;C:\b", r"C:\u\.local\bin") is None)
    check("cli-install: matching is case- and trailing-backslash-insensitive, "
          "like Windows PATH lookups are",
          cli_install._compute_updated_path(
              r"C:\a;" + r"C:\U\.LOCAL\BIN" + "\\", r"C:\u\.local\bin") is None)


def test_cli_install_resolve_native():
    """resolve_claude prefers the native launcher (WinGet's folder is on
    PATH and .local\\bin is not, so the migration would seem to do
    nothing), but never one a migration refused: the install the user had
    keeps launching, through junctions and claude.cmd shims too, and a
    native file replaced since the refusal is a new candidate."""
    from app import cli_install, cli_update, providers

    tmp, winget_exe, native_exe = _install_paths("ai-hive-migrate-")

    # --- resolve_claude prefers the NATIVE launcher ------
    # MEASURED: the winget package directory is on PATH directly, and
    # %USERPROFILE%\.local\bin is not, so `shutil.which` would keep answering
    # with the stale copy and the migration would appear to do nothing.
    home = tmp / "home"
    (home / ".local" / "bin").mkdir(parents=True, exist_ok=True)
    Path(native_exe).write_text("native", encoding="utf-8")
    real_which, real_home = providers.shutil.which, os.environ.get("USERPROFILE")
    try:
        providers.shutil.which = lambda name: winget_exe
        providers.forget_claude()    # an earlier lookup may be cached
        os.environ["USERPROFILE"] = str(home)
        check("cli-install: resolve_claude prefers the native launcher even "
              "when PATH would answer with the winget copy",
              cli_update._canonical(providers.resolve_claude())
              == cli_update._canonical(native_exe),
              providers.resolve_claude())
        os.environ["USERPROFILE"] = str(tmp / "nowhere")
        check("cli-install: ...and falls back to PATH when there is no native "
              "install",
              providers.resolve_claude() == winget_exe)

        # --- a REFUSED migration leaves the native file on disk, and
        # resolve_claude must not launch it anyway
        os.environ["USERPROFILE"] = str(home)
        native_canon = cli_update._canonical(native_exe)
        out = cli_install.migrate(_FakeInstall(lands={native_exe: "2.1.200"}),
                                  launcher=native_exe, before="2.1.224")
        check("cli-install: after a refused (older) migration resolve_claude "
              "keeps the install you had",
              not out.ok and providers.resolve_claude() == winget_exe,
              (out, providers.resolve_claude()))
        out = cli_install.migrate(_FakeInstall(lands={native_exe: "2.1.231"}),
                                  launcher=native_exe, before="2.1.224")
        check("cli-install: a later verified migration selects the native "
              "build again",
              out.ok and cli_update._canonical(providers.resolve_claude())
              == native_canon, (out, providers.resolve_claude()))
        out = cli_install.migrate(_FakeInstall(), launcher=native_exe,
                                  before="2.1.224")
        check("cli-install: after a migration whose --version failed "
              "resolve_claude keeps the install you had",
              not out.ok and providers.resolve_claude() == winget_exe,
              (out, providers.resolve_claude()))
        # PATH lists .local\bin FIRST and the install you had after it, in a
        # folder the WinGet guess does not cover
        other_dir = tmp / "elsewhere-bin"
        other_dir.mkdir(parents=True, exist_ok=True)
        (other_dir / "claude.exe").write_text("previous", encoding="utf-8")
        real_path = os.environ.get("PATH", "")
        providers.shutil.which = real_which
        os.environ["PATH"] = os.pathsep.join(
            [str(Path(native_exe).parent), str(other_dir)])
        providers.forget_claude()
        try:
            check("cli-install: ...even when PATH names the refused native "
                  "file first, the install after it is found",
                  cli_update._canonical(providers.resolve_claude())
                  == cli_update._canonical(str(other_dir / "claude.exe")),
                  providers.resolve_claude())
            # .local\bin reached through a junction is the same refused file
            alias = tmp / "alias-bin"
            aliased = True
            try:
                import _winapi
                _winapi.CreateJunction(str(Path(native_exe).parent),
                                       str(alias))
            except (ImportError, OSError):
                aliased = False
            os.environ["PATH"] = os.pathsep.join([str(alias), str(other_dir)])
            providers.forget_claude()
            check("cli-install: ...also when PATH reaches the refused file "
                  "through a junction",
                  (not aliased)
                  or cli_update._canonical(providers.resolve_claude())
                  == cli_update._canonical(str(other_dir / "claude.exe")),
                  providers.resolve_claude())
            if aliased:
                os.rmdir(alias)          # the junction only, never its target
            os.environ["PATH"] = str(Path(native_exe).parent)
            providers.forget_claude()
            check("cli-install: ...and with no other install the refused "
                  "file is named outright, never a bare claude.exe",
                  cli_update._canonical(providers.resolve_claude())
                  == native_canon, providers.resolve_claude())
            # the install you had can be a claude.cmd beside the native .exe
            beside = Path(native_exe).parent / "claude.cmd"
            beside.write_text("@echo previous", encoding="utf-8")
            providers.forget_claude()
            check("cli-install: ...and a claude.cmd beside the refused "
                  "claude.exe is found",
                  cli_update._canonical(providers.resolve_claude())
                  == cli_update._canonical(str(beside)),
                  providers.resolve_claude())
            beside.unlink()
        finally:
            os.environ["PATH"] = real_path

        # a refusal whose record can't be written still holds in this
        # process, and the panel says a restart may not keep it
        providers.clear_rejected_native_claude()
        providers.shutil.which = lambda name: winget_exe
        providers.forget_claude()
        real_local = os.environ.get("LOCALAPPDATA")
        blocker = tmp / "not-a-folder"
        blocker.write_text("x", encoding="utf-8")
        os.environ["LOCALAPPDATA"] = str(blocker)
        try:
            out = cli_install.migrate(
                _FakeInstall(lands={native_exe: "2.1.200"}),
                launcher=native_exe, before="2.1.224")
            check("cli-install: an unsaved refusal still keeps the install "
                  "you had, and says it was not saved",
                  not out.ok and "could not save" in out.detail
                  and providers.resolve_claude() == winget_exe,
                  (out, providers.resolve_claude()))
        finally:
            if real_local is None:
                os.environ.pop("LOCALAPPDATA", None)
            else:
                os.environ["LOCALAPPDATA"] = real_local
        providers.clear_rejected_native_claude()
        providers.shutil.which = lambda name: winget_exe
        providers.forget_claude()

        # the same file verifies on a retry while the saved refusal can't be
        # deleted (Windows refuses while a handle is open): the verified
        # decision wins in this process, and the result says so
        out = cli_install.migrate(_FakeInstall(), launcher=native_exe,
                                  before="2.1.224")
        record = (Path(os.environ["LOCALAPPDATA"]) / "AIHive"
                  / "rejected_native_claude.json")
        with open(record, "r", encoding="utf-8"):
            out = cli_install.migrate(
                _FakeInstall(lands={native_exe: "2.1.231"}),
                launcher=native_exe, before="2.1.224")
            check("cli-install: a verified build overrides a refusal record "
                  "that could not be removed, and the result says so",
                  out.ok and "could not remove" in out.detail
                  and cli_update._canonical(providers.resolve_claude())
                  == native_canon
                  and any(l.startswith("CLI-MIGRATE-NOTE")
                          for l in cli_install.audit_lines(out)),
                  (out, providers.resolve_claude()))
            from app.widgets.update_panel import _result_text
            check("cli-install: ...and the panel's success message shows "
                  "that warning", "could not remove" in _result_text(out)
                  and "—" not in _result_text(out), _result_text(out))
        providers.clear_rejected_native_claude()

        # the native updater replaces the file while the probe runs: it is
        # probed again, and the verdict is recorded against what was probed
        class _SwappedOnce(_FakeInstall):
            swapped = False
            def __call__(self, argv, timeout=0):
                if argv[-1] == "--version" and not self.swapped:
                    self.swapped = True
                    Path(native_exe).write_text("native, swapped mid-probe",
                                                encoding="utf-8")
                return super().__call__(argv, timeout)
        swap = _SwappedOnce(lands={native_exe: "2.1.200"})
        out = cli_install.migrate(swap, launcher=native_exe, before="2.1.224")
        probes = [a for a in swap.argvs() if a[-1] == "--version"]
        check("cli-install: a file replaced during the probe is probed again "
              "and the refusal holds for it",
              not out.ok and len(probes) == 2
              and providers.resolve_claude() == winget_exe,
              (out, probes, providers.resolve_claude()))
        providers.clear_rejected_native_claude()

        # replaced during every probe: no answer belongs to the file on disk,
        # so an acceptable one verifies nothing, the refusal holds and PATH
        # is left alone
        cli_install.migrate(_FakeInstall(lands={native_exe: "2.1.200"}),
                            launcher=native_exe, before="2.1.224")

        class _AlwaysSwapped(_FakeInstall):
            n = 0
            def __call__(self, argv, timeout=0):
                if argv[-1] == "--version":
                    self.n += 1
                    # a new size every time: a swap inside the mtime
                    # resolution must still read as a different file
                    Path(native_exe).write_text("native, swap " + "x" * self.n,
                                                encoding="utf-8")
                return super().__call__(argv, timeout)
        path_calls = []
        providers.shutil.which = lambda name: winget_exe
        providers.forget_claude()
        out = cli_install.migrate(
            _AlwaysSwapped(lands={native_exe: "2.1.231"}), launcher=native_exe,
            before="2.1.224", path_updater=lambda: path_calls.append(1))
        record = (Path(os.environ["LOCALAPPDATA"]) / "AIHive"
                  / "rejected_native_claude.json")
        check("cli-install: a file replaced during every probe is never "
              "verified, keeps the refusal and leaves PATH alone",
              not out.ok and "kept changing" in out.detail
              and path_calls == [] and record.is_file(),
              (out, path_calls, record.is_file()))
        providers.clear_rejected_native_claude()

        out = cli_install.migrate(_FakeInstall(lands={native_exe: "2.1.200"}),
                                  launcher=native_exe, before="2.1.224")
        providers.shutil.which = lambda name: winget_exe
        providers.forget_claude()
        Path(native_exe).write_text("native, updated by its own updater",
                                    encoding="utf-8")
        check("cli-install: a native file replaced since the refusal is a new "
              "candidate",
              cli_update._canonical(providers.resolve_claude())
              == native_canon, providers.resolve_claude())
    finally:
        providers.clear_rejected_native_claude()
        providers.shutil.which = real_which
        providers.forget_claude()
        if real_home is None:
            os.environ.pop("USERPROFILE", None)
        else:
            os.environ["USERPROFILE"] = real_home


def test_cli_install_settings():
    """Pausing and the update channel write only their own keys into
    ~/.claude/settings.json, re-read the file right before the write (every
    agent's /model writes it too), refuse a file that does not parse, and
    never write a channel without its minimumVersion floor."""
    import json as _json
    from app import cli_install

    tmp, winget_exe, native_exe = _install_paths("ai-hive-migrate-")
    settings = tmp / "settings.json"

    # --- the settings file: other writers, and they are OURS -------------
    doc = {"model": "opus", "effortLevel": "high",
           "hooks": {"Stop": [{"x": 1}]}, "somethingWeNeverHeardOf": [1, 2]}
    settings.write_text(_json.dumps(doc, indent=2), encoding="utf-8")
    out = cli_install.set_paused(str(settings), True)
    after = _json.loads(settings.read_text(encoding="utf-8"))
    check("cli-install: pausing writes exactly one key and preserves every "
          "other, including unknown ones",
          out.ok and after["env"] == {"DISABLE_AUTOUPDATER": "1"}
          and {k: after[k] for k in doc} == doc, after)
    check("cli-install: a settings write keeps one .bak generation",
          (tmp / "settings.json.bak").is_file())
    out = cli_install.set_paused(str(settings), False)
    check("cli-install: resuming restores the original document shape",
          out.ok and _json.loads(settings.read_text(encoding="utf-8")) == doc,
          settings.read_text(encoding="utf-8"))
    settings.write_text(_json.dumps({"env": {"DISABLE_UPDATES": "1",
                                             "FOO": "bar"}}), encoding="utf-8")
    cli_install.set_paused(str(settings), False)
    check("cli-install: resuming clears the STRICT key too, and leaves the "
          "user's own env alone",
          _json.loads(settings.read_text(encoding="utf-8"))
          == {"env": {"FOO": "bar"}})

    broken = tmp / "broken.json"
    broken.write_text("{ this is not json", encoding="utf-8")
    before_bytes = broken.read_bytes()
    out = cli_install.set_paused(str(broken), True)
    check("cli-install: an unparseable settings.json is REFUSED, never "
          "rewritten or repaired",
          not out.ok and broken.read_bytes() == before_bytes
          and not (tmp / "broken.json.bak").exists(), out)

    # THE LOST-UPDATE CHECK. `~/.claude/settings.json` has other writers and
    # they are ours: every agent's `/model` and `/config` writes it, and the
    # panel can sit open for a minute between the read and the write.
    settings.write_text(_json.dumps({"model": "opus"}), encoding="utf-8")
    stale, _reason = cli_install.read_settings(str(settings))
    settings.write_text(_json.dumps({"model": "opus", "savedByAnAgent": True}),
                        encoding="utf-8")
    cli_install.set_paused(str(settings), True)
    landed = _json.loads(settings.read_text(encoding="utf-8"))
    check("cli-install: write_settings RE-READS, so a key an agent saved while "
          "the panel was open survives",
          landed.get("savedByAnAgent") is True
          and landed["env"]["DISABLE_AUTOUPDATER"] == "1"
          and "savedByAnAgent" not in stale, landed)

    guard = tmp / "guard.json"
    guard.write_text(_json.dumps({"model": "opus"}), encoding="utf-8")
    real_read = cli_install.read_settings
    reads = {"n": 0}

    def racing_read(path):
        reads["n"] += 1
        if reads["n"] == 2:            # the re-read inside write_settings
            guard.write_text("{ broken now", encoding="utf-8")
        return real_read(path)

    cli_install.read_settings = racing_read
    try:
        cli_install.read_settings(str(guard))         # the caller's read
        out = cli_install.set_paused(str(guard), True)
    finally:
        cli_install.read_settings = real_read
    check("cli-install: a re-read that no longer parses ABORTS the write",
          not out.ok and guard.read_text(encoding="utf-8") == "{ broken now",
          out)

    # --- the channel is NEVER written without its floor ------------------
    settings.write_text(_json.dumps({"model": "opus"}), encoding="utf-8")
    out = cli_install.set_channel(str(settings), "stable", "2.1.226")
    doc = _json.loads(settings.read_text(encoding="utf-8"))
    check("cli-install: stable writes the channel AND a minimumVersion floor",
          out.ok and doc == {"model": "opus", "autoUpdatesChannel": "stable",
                             "minimumVersion": "2.1.226"}, doc)
    check("cli-install: the channel change is audited with its floor",
          cli_install.audit_lines(out)
          == ["CLI-MIGRATE-CHANNEL stable floor=2.1.226"])
    settings.write_text(_json.dumps({"model": "opus"}), encoding="utf-8")
    out = cli_install.set_channel(str(settings), "stable", "")
    check("cli-install: a channel with no readable floor is REFUSED and "
          "writes nothing (stable on its own can move you BACKWARDS)",
          not out.ok
          and _json.loads(settings.read_text(encoding="utf-8"))
          == {"model": "opus"}, out)
    settings.write_text(_json.dumps(
        {"autoUpdatesChannel": "stable", "minimumVersion": "2.1.226",
         "model": "opus"}), encoding="utf-8")
    out = cli_install.set_channel(str(settings), "latest", "2.1.231")
    doc = _json.loads(settings.read_text(encoding="utf-8"))
    check("cli-install: going back to latest REMOVES the floor, so the pin "
          "cannot outlive the reason for it",
          out.ok and "minimumVersion" not in doc
          and doc["autoUpdatesChannel"] == "latest", doc)
    body = (ROOT / "app" / "cli_install.py").read_text(encoding="utf-8")
    check("cli-install: requiredMinimumVersion is never WRITTEN (it stops "
          "Claude Code starting at all, and is not ours to set)",
          'doc["requiredMinimumVersion"]' not in body
          and "requiredMinimumVersion\"] =" not in body
          and all("requiredM" not in str(v)
                  for v in _json.loads(
                      settings.read_text(encoding="utf-8")).keys()))


def test_cli_install_targets():
    """The startup gate's target follows the install method (a native
    Claude Code updates itself and never touches winget). Cleanup and the
    full revert refuse while a session runs the binary they would remove,
    counted by path, and never kill one; the revert verifies WinGet is back
    before it removes the native install."""
    from app import cli_install, cli_update

    tmp, winget_exe, native_exe = _install_paths("ai-hive-migrate-")

    # --- the update TARGET follows the install method --------------------
    native_target = cli_update._claude_target(native_exe)
    winget_target = cli_update._claude_target(winget_exe)
    check("cli-install: a native Claude Code is a self-updating target",
          native_target.self_update == ("update",)
          and native_target.winget_id is None, native_target)
    check("cli-install: ...and nothing about it mentions winget",
          "winget" not in " ".join(
              cli_update.upgrade_argv(native_target)
              + cli_update.check_argv(native_target)).lower())
    check("cli-install: a winget Claude Code still goes through winget",
          winget_target.winget_id == "Anthropic.ClaudeCode"
          and winget_target.self_update is None, winget_target)
    stale_runner = _FakeCli(versions=("2.1.224 (Claude Code)",),
                            update_out=(0, "No available upgrade found"))
    out = cli_update.run_gate([native_target], stale_runner)[0]
    check("cli-install: DB_STALE is structurally unreachable on a native "
          "install (there is no package database to go stale)",
          out.status is cli_update.Status.UP_TO_DATE, out)

    # --- cleanup counts against the RECORDED WinGet path -----------------
    desktop = r"C:\Users\x\AppData\Local\AnthropicClaude\app-1.0\claude.exe"
    runner = _FakeInstall(alive=1, paths=[winget_exe])
    out = cli_install.cleanup(runner, winget_exe)
    check("cli-install: a live session on the WINGET binary blocks cleanup",
          not out.ok and "still using" in out.detail, out)
    check("cli-install: ...and no kill command is ever issued",
          not any("taskkill" in " ".join(a).lower() or "stop-process"
                  in " ".join(a).lower() for a in runner.argvs())
          and runner.mutating() == [], runner.argvs())
    runner = _FakeInstall(alive=1, paths=[desktop])
    out = cli_install.cleanup(runner, winget_exe)
    check("cli-install: the Claude DESKTOP app shares the image name but not "
          "the path, so it does not block cleanup",
          out.ok, out)
    check("cli-install: ...which is the one command that removes the package",
          runner.mutating() == [["winget", "uninstall", "--id",
                                 "Anthropic.ClaudeCode", "--exact"]],
          runner.mutating())
    runner = _FakeInstall(alive=1, paths=[native_exe])
    out = cli_install.cleanup(runner, native_exe)
    check("cli-install: cleanup counts the path it was GIVEN, so passing the "
          "resolved (native) binary is what would under-count",
          not out.ok and out.after == native_exe, out)
    check("cli-install: the cleanup line names the file it was about",
          cli_install.audit_lines(out)[0].endswith("exe=" + native_exe),
          cli_install.audit_lines(out))

    # --- the FULL revert, whose ORDER is not interchangeable ------------
    # The WinGet copy goes back and is verified FIRST, so a failed reinstall
    # leaves the user with the working native install rather than with nothing.
    rev = tmp / "revert"
    pkg = (rev / "local" / "Microsoft" / "WinGet" / "Packages"
           / "Anthropic.ClaudeCode_z")
    pkg.mkdir(parents=True, exist_ok=True)
    native_bin = rev / "home" / ".local" / "bin"
    native_bin.mkdir(parents=True, exist_ok=True)
    (native_bin / "claude.exe").write_text("native", encoding="utf-8")
    share = rev / "home" / ".local" / "share" / "claude" / "versions"
    share.mkdir(parents=True, exist_ok=True)
    (share / "2.1.231").write_text("payload", encoding="utf-8")
    real_home, real_local = (os.environ.get("USERPROFILE"),
                             os.environ.get("LOCALAPPDATA"))
    try:
        os.environ["USERPROFILE"] = str(rev / "home")
        os.environ["LOCALAPPDATA"] = str(rev / "local")
        runner = _FakeInstall(alive=1, paths=[str(native_bin / "claude.exe")])
        out = cli_install.revert(runner, home=str(rev / "home"))
        check("cli-install: a revert is refused while a native session is "
              "alive, and never kills one",
              not out.ok and runner.mutating() == []
              and (native_bin / "claude.exe").is_file(), out)
        runner = _FakeInstall(alive=0)
        out = cli_install.revert(runner, home=str(rev / "home"))
        check("cli-install: a WinGet copy that did not come back leaves the "
              "native install in place",
              not out.ok and (native_bin / "claude.exe").is_file(), out)
        (pkg / "claude.exe").write_text("winget", encoding="utf-8")
        runner = _FakeInstall(alive=0,
                              versions={str(pkg / "claude.exe"): "2.1.224"})
        out = cli_install.revert(runner, home=str(rev / "home"))
        check("cli-install: a verified revert puts WinGet back and removes the "
              "native install",
              out.ok and out.after == "2.1.224"
              and not (native_bin / "claude.exe").exists()
              and not share.parent.exists()
              and (pkg / "claude.exe").is_file(), out)
        check("cli-install: the revert is audited",
              cli_install.audit_lines(out) == ["CLI-MIGRATE-REVERT ok 2.1.224"])
    finally:
        for name, value in (("USERPROFILE", real_home),
                            ("LOCALAPPDATA", real_local)):
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def test_cli_install_window():
    """After a migration every live Claude spec points at the new binary
    without a restart or a dirty session. The Updates panel offers one
    action per state and never blocks the GUI thread; the consent dialog
    shows the exact command and both undos first. Building a window runs
    no install work."""
    import json as _json
    import threading
    from PySide6.QtWidgets import QApplication
    from app import cli_install, providers
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from app.widgets.update_panel import ConsentDialog, UpdatePanel
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    tmp, winget_exe, native_exe = _install_paths("ai-hive-migrate-")
    settings = tmp / "settings.json"
    settings.write_text(_json.dumps({"model": "opus"}), encoding="utf-8")
    Path(native_exe).parent.mkdir(parents=True, exist_ok=True)
    Path(native_exe).write_text("native", encoding="utf-8")

    def situation(exe, policies=()):
        return cli_install.detect(exe, str(settings), policies=list(policies))

    # --- the live-spec rebuild ------------------------------
    store = SessionStore(path=tmp / "session.json")
    win = create_main_window(store)
    win._save_timer.stop()
    ws = win.manager.create_workspace("Migrate", str(tmp))
    real_resolve = providers.resolve_claude
    try:
        providers.resolve_claude = lambda: winget_exe
        spec = build_spec(AgentKind.CLAUDE, "C1", cwd=str(tmp), model="opus",
                          effort="high", permission_mode="plan")
        agent = win.manager.add_terminal(ws.id, spec, autostart=False)
        check("cli-install: a spec built before the migration carries the "
              "WinGet path",
              agent.spec.program == winget_exe, agent.spec.program)
        disturbed = []
        agent.start = lambda *a, **k: disturbed.append("start")
        agent.stop = lambda *a, **k: disturbed.append("stop")
        agent.restart = lambda *a, **k: disturbed.append("restart")
        providers.resolve_claude = lambda: native_exe
        win._save_timer.stop()
        moved = win.rebind_claude_specs()
        check("cli-install: the rebuild repoints every live Claude spec at the "
              "new binary",
              moved == 1 and agent.spec.program == native_exe,
              agent.spec.program)
        check("cli-install: ...preserving everything the user chose",
              agent.spec.model == "opus" and agent.spec.effort == "high"
              and agent.spec.permission_mode == "plan"
              and "--permission-mode" in agent.spec.args
              and agent.spec.user_program == "" and agent.spec.user_args == [])
        check("cli-install: ...without stopping or restarting a running agent",
              disturbed == [], disturbed)
        check("cli-install: ...and without marking the session dirty "
              "(program/args are derived, never persisted)",
              not win._save_timer.isActive()
              and "program" not in agent.spec.to_dict())
        check("cli-install: the rebuild is idempotent, so a second migration "
              "attempt is harmless",
              win.rebind_claude_specs() == 0)
    finally:
        providers.resolve_claude = real_resolve

    # --- the panel: state in, one action out ----------------------------
    panel = UpdatePanel(situation(winget_exe), auto_update=False, runner=None,
                        winget_exe=winget_exe, settings_file=str(settings),
                        parent=win)
    check("cli-install panel: a winget machine is offered the migration, and "
          "the cleanup/revert controls that belong to a native install are "
          "not shown",
          panel.action_btn.text() == "Enable automatic updates"
          and not panel.revert_btn.isVisibleTo(panel)
          and not panel.cleanup_btn.isVisibleTo(panel))
    check("cli-install panel: with no runner armed it can show but not act",
          not panel.action_btn.isEnabled())
    check("cli-install panel: with no gate report it claims no check happened",
          not panel.last_check_label.isVisibleTo(panel)
          and panel.last_check_label.text() == "")
    strings = _dialog_strings(panel)
    panel.close()
    panel.deleteLater()

    # the splash is the most fleeting surface in the app: it closes itself and
    # leaves nothing behind, so this is the one place an outcome can be read
    # again afterwards
    reported = UpdatePanel(situation(winget_exe), runner=None,
                           winget_exe=winget_exe, settings_file=str(settings),
                           last_check="Claude Code: left to its own updater",
                           parent=win)
    check("cli-install panel: the startup gate's report is readable here long "
          "after the splash has gone",
          reported.last_check_label.isVisibleTo(reported)
          and "left to its own updater" in reported.last_check_label.text())
    reported.close()
    reported.deleteLater()

    blocker = threading.Event()
    released = []

    def never_returns(argv, timeout=0):
        released.append(list(argv))
        blocker.wait(10)
        return 0, ""

    native_panel = UpdatePanel(situation(native_exe), runner=never_returns,
                               winget_exe=winget_exe,
                               settings_file=str(settings), parent=win)
    check("cli-install panel: a native machine is offered pause, not another "
          "install, plus the two acts about the OLD copy",
          native_panel.action_btn.text() == "Pause automatic updates"
          and native_panel.revert_btn.isVisibleTo(native_panel)
          and native_panel.cleanup_btn.isVisibleTo(native_panel))
    # the install NEVER runs on the GUI thread: CLAUDE.md records what an
    # inline ~3.0s subprocess did to this app, and an install can run minutes
    started = time.time()
    native_panel._on_cleanup()
    check("cli-install panel: a command that never returns does not block the "
          "GUI thread, and the panel says so by disabling its actions",
          # the runner blocks 10 s: anything well under that was not inline
          time.time() - started < 5.0 and not native_panel.action_btn.isEnabled()
          and not native_panel.cleanup_btn.isEnabled())
    native_panel.close()      # Cancel/Close is the escape hatch, never a kill
    check("cli-install panel: closing mid-command stops the poll and claims "
          "no outcome",
          not native_panel._poll.isActive()
          and not native_panel.log.toPlainText().strip().endswith("removed."))
    blocker.set()
    native_panel.deleteLater()

    locked = UpdatePanel(situation(native_exe,
                                   policies=[{"requiredMinimumVersion": "1"}]),
                         runner=None, settings_file=str(settings), parent=win)
    check("cli-install panel: a policy-locked machine is offered nothing, "
          "with the reason shown",
          not locked.action_btn.isVisibleTo(locked)
          and "managed settings" in locked.state_label.text())
    locked.close()
    locked.deleteLater()

    consent = ConsentDialog(winget_exe, win)
    check("cli-install consent: the action is unavailable until the checkbox "
          "is ticked",
          not consent.action_btn.isEnabled())
    consent.agree.setChecked(True)
    check("cli-install consent: ticking it enables the action",
          consent.action_btn.isEnabled())
    check("cli-install consent: the exact command is shown, and both levels "
          "of undo are stated BEFORE agreeing",
          any("irm https://claude.ai/install.ps1 | iex" in s
              for s in _dialog_strings(consent))
          and any("Full revert" in s for s in _dialog_strings(consent))
          and any("rollback" in s for s in _dialog_strings(consent)))
    strings += _dialog_strings(consent)
    check("cli-install: no em dash in any panel or modal string",
          not any("\u2014" in s for s in strings),
          [s for s in strings if "\u2014" in s])
    consent.close()
    consent.deleteLater()
    check("cli-install: the panel writes nothing to session.json",
          "auto_update" in win._session_payload()["ui"]
          and not any(k.startswith("install") or k.startswith("cli_")
                      for k in win._session_payload()["ui"]),
          list(win._session_payload()["ui"]))
    win.close()
    app.processEvents()

    # --- the factory the suite shares does none of this -----------------
    import inspect
    import main as main_module
    src = inspect.getsource(main_module.create_main_window)
    check("cli-install: create_main_window contains no install work at all",
          "cli_install" not in src and "arm_cli_install" not in src)
    check("cli-install: ...and the real runner is armed from main.py alone",
          "arm_cli_install" in inspect.getsource(main_module.main))


def test_claude_lookup_cached():
    """resolve_claude keeps its PATH lookup for the launch. Each lookup is a
    `shutil.which` of about 5 ms, and loading a session ran one per Claude
    agent (80 ms for 14). Every install and update step drops the kept
    answer, so the next call finds what that step left behind."""
    from PySide6.QtWidgets import QApplication
    from app import cli_install, cli_update, providers
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from main import create_main_window

    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-claude-lookup-"))
    first, second = tmp / "a" / "claude.exe", tmp / "b" / "claude.exe"
    for exe in (first, second):
        exe.parent.mkdir(parents=True)
        exe.write_text("fake", encoding="utf-8")
    answer = [str(first)]
    calls = []
    real_which = providers.shutil.which

    def fake_which(name, *args, **kwargs):
        if name != "claude":    # the shutil module is shared: pwsh, cmd...
            return real_which(name, *args, **kwargs)
        calls.append(name)
        return answer[0]

    def primed() -> bool:
        """Cache `first`, then point PATH's answer at `second`."""
        providers.forget_claude()
        answer[0] = str(first)
        got = providers.resolve_claude()
        answer[0] = str(second)
        return got == str(first) and providers.resolve_claude() == str(first)

    saved = {k: os.environ.get(k) for k in ("USERPROFILE", "PATH")}
    try:
        providers.shutil.which = fake_which
        os.environ["USERPROFILE"] = str(tmp / "home")   # no native launcher
        providers.forget_claude()

        store = SessionStore(path=tmp / "session.json")
        win = create_main_window(store)
        win._save_timer.stop()
        ws = win.manager.create_workspace("Lookup", str(tmp))
        for i in range(5):
            win.manager.add_terminal(
                ws.id, build_spec(AgentKind.CLAUDE, f"C{i}", cwd=str(tmp),
                                  pty=True), autostart=False)
        win._save_session()
        win.close()
        app.processEvents()

        providers.forget_claude()
        calls.clear()
        win = create_main_window(store)
        win._save_timer.stop()
        loaded = [a for a in win.manager.all_agents()
                  if a.spec.provider == "claude"]
        check("claude lookup: loading 5 Claude agents runs shutil.which once",
              len(loaded) == 5 and calls == ["claude"], (len(loaded), calls))
        check("claude lookup: ...and every one launches the file it found",
              all(a.spec.program == str(first) for a in loaded),
              [a.spec.program for a in loaded])
        win.close()
        app.processEvents()

        calls.clear()
        check("claude lookup: detected() asks no second lookup",
              providers.detected("claude") and calls == [], calls)

        # each step that installs, upgrades or removes a binary drops the
        # kept answer. The fakes change no file, so only the drop can explain
        # the new answer.
        steps = (
            ("the native migration", lambda: cli_install.migrate(
                _FakeInstall(), launcher=str(tmp / "nowhere.exe"))),
            ("the revert to WinGet", lambda: cli_install.revert(
                _FakeInstall(), home=str(tmp / "home"))),
            ("the WinGet cleanup", lambda: cli_install.cleanup(
                _FakeInstall(), str(first))),
            ("the startup update gate's install", lambda: cli_update.apply(
                cli_update._claude_target(str(first)),
                cli_update.Outcome("claude", cli_update.Status.UP_TO_DATE,
                                   before="2.1.224"),
                _FakeInstall())),
        )
        for label, step in steps:
            check(f"claude lookup: before {label}, the kept answer holds",
                  primed())
            step()
            check(f"claude lookup: after {label}, the next call finds the "
                  "new binary", providers.resolve_claude() == str(second),
                  providers.resolve_claude())

        check("claude lookup: primed before the kept binary disappears",
              primed())
        first.unlink()
        check("claude lookup: a binary that disappears is looked up again",
              providers.resolve_claude() == str(second))
        first.write_text("fake", encoding="utf-8")

        check("claude lookup: primed before PATH changes", primed())
        os.environ["PATH"] = (saved["PATH"] or "") + os.pathsep + str(tmp)
        check("claude lookup: a changed PATH is searched again",
              providers.resolve_claude() == str(second))

        providers.forget_claude()
        answer[0] = None
        calls.clear()
        providers.resolve_claude()
        answer[0] = str(second)
        check("claude lookup: a miss is never kept, so a CLI installed while "
              "AI Hive runs is still found",
              providers.resolve_claude() == str(second)
              and calls == ["claude", "claude"], calls)
    finally:
        providers.shutil.which = real_which
        providers.forget_claude()
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(tmp, ignore_errors=True)


def _dialog_strings(widget) -> list:
    """Every user-visible string a dialog composes at runtime."""
    out = []
    for child in widget.findChildren(object):
        for attr in ("text", "toolTip"):
            fn = getattr(child, attr, None)
            if callable(fn):
                try:
                    out.append(str(fn()))
                except TypeError:
                    pass
    return out

def _bg_fixture(prefix):
    """Real git against temp repos, never this clone. `setup(name)` makes an
    origin at 0.1.0, the user's clone of it and a dev clone;
    `merge_new_version(dev)` lands 0.1.1 on origin's main."""
    import subprocess
    root = Path(tempfile.mkdtemp(prefix=prefix))

    def git(cwd, *args):
        res = subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t",
             "-c", "init.defaultBranch=main", "-c", "advice.detachedHead=0",
             *args], cwd=cwd, capture_output=True, text=True, check=True)
        return res.stdout.strip()

    def write(cwd, rel, text):
        p = Path(cwd) / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    def commit(cwd, rel, text, msg):
        write(cwd, rel, text)
        git(cwd, "add", "-A")
        git(cwd, "commit", "-q", "-m", msg)

    # Build the common starting point once. The clone's relative remote
    # follows each copy, so even a push can only change that case's origin.
    seed = root / "seed"
    git(root, "init", "-q", "--template=", "-b", "main", "seed")
    write(seed, "app/__init__.py", '__version__ = "0.1.0"\n')
    write(seed, "requirements.txt", "pyte>=0.8\n")
    commit(seed, "notes.txt", "a\n", "0.1.0")
    git(root, "clone", "-q", "--template=", "--bare", "seed", "origin.git")
    git(root, "clone", "-q", "--template=", "origin.git", "clone")
    git(root / "clone", "remote", "set-url", "origin", "../origin.git")

    def setup(name):
        base = root / name
        origin = shutil.copytree(root / "origin.git", base / "origin.git")
        user = shutil.copytree(root / "clone", base / "user")
        dev = shutil.copytree(root / "clone", base / "dev")
        return origin, user, dev

    def merge_new_version(dev):
        commit(dev, "app/__init__.py", '__version__ = "0.1.1"\n', "0.1.1")
        git(dev, "push", "-q", "origin", "main")

    return root, git, write, commit, setup, merge_new_version


def test_background_update():
    """The Options switch's check (self_update.background_update) installs
    what merged on GitHub while the app runs: only a clean main, never a
    switch of branch, never over local changes or an ignored file, and the
    exact commit the check read. The launch runs no git at all."""
    from app import self_update
    from app.self_update import Status

    root, git, write, commit, setup, merge_new_version = _bg_fixture(
        "ai-hive-bgupd-")
    run = self_update.subprocess_runner

    def version(cwd):
        return self_update.read_installed_version(str(cwd))

    def branch(cwd):
        return git(cwd, "rev-parse", "--abbrev-ref", "HEAD")

    _, user, dev = setup("plain")
    merge_new_version(dev)
    found, applied = self_update.background_update(run, str(user), "0.1.0")
    check("bg-update: a clean main installs what merged",
          found.status is Status.UPDATE_AVAILABLE and applied is not None
          and applied.ok and version(user) == "0.1.1"
          and branch(user) == "main" and not applied.deps_changed,
          (found, applied, version(user)))
    found, applied = self_update.background_update(run, str(user), "0.1.0")
    check("bg-update: the next check before a restart installs nothing more",
          found.status is Status.RESTART_PENDING and applied is None,
          (found.status, applied))
    found, applied = self_update.background_update(run, str(user), "0.1.1")
    check("bg-update: a folder already current does nothing",
          found.status is Status.UP_TO_DATE and applied is None, found.status)

    _, user, dev = setup("packages")
    commit(dev, "requirements.txt", "pyte>=0.8\nnewdep>=1\n", "deps: newdep")
    merge_new_version(dev)
    head = git(user, "rev-parse", "HEAD")
    found, applied = self_update.background_update(run, str(user), "0.1.0")
    check("bg-update: an update that changes requirements.txt waits for the "
          "user's click",
          found.status is Status.UPDATE_AVAILABLE and found.needs_packages
          and applied is None and version(user) == "0.1.0"
          and git(user, "rev-parse", "HEAD") == head,
          (found, applied))
    check("bg-update: ...and the audit line says why",
          "needs_packages=True" in self_update.audit_line(found, "background")
          and self_update.audit_line(found, "background").startswith(
              "SELF-UPDATE background check"))

    # a session left the folder on a branch whose commits all reached main:
    # the launch used to switch back, the background never does, because an
    # agent may be committing on that branch right now
    _, user, dev = setup("merged-branch")
    git(user, "switch", "-q", "-c", "fix/tray")
    commit(user, "notes.txt", "a\nfix\n", "fix: tray")
    commit(dev, "notes.txt", "a\nfix\n", "fix: tray")
    merge_new_version(dev)
    found, applied = self_update.background_update(run, str(user), "0.1.0")
    check("bg-update: a folder on another branch is reported, never switched",
          found.status is Status.UPDATE_AVAILABLE and "fix/tray" in found.blocked
          and applied is None and branch(user) == "fix/tray"
          and version(user) == "0.1.0", (found, branch(user)))

    _, user, dev = setup("dirty-main")
    merge_new_version(dev)
    write(user, "notes.txt", "a\nunsaved\n")
    found, applied = self_update.background_update(run, str(user), "0.1.0")
    check("bg-update: local changes block the install and stay untouched",
          "local changes" in found.blocked and applied is None
          and version(user) == "0.1.0"
          and "unsaved" in (user / "notes.txt").read_text(encoding="utf-8"),
          found)

    origin, user, dev = setup("offline")
    merge_new_version(dev)
    git(user, "remote", "set-url", "origin", str(origin) + "-gone")
    found, applied = self_update.background_update(run, str(user), "0.1.0")
    check("bg-update: an unreachable GitHub is an error and changes nothing",
          found.status is Status.ERROR and "Checking GitHub" in found.detail
          and applied is None and version(user) == "0.1.0", found)

    # a gitignored local file that the update starts tracking is refused,
    # not overwritten (plain --ff-only replaces it)
    _, user, dev = setup("ignored")
    commit(dev, ".gitignore", "local.cfg\n", "ignore local.cfg")
    git(dev, "push", "-q", "origin", "main")
    git(user, "pull", "-q", "--ff-only")
    write(user, "local.cfg", "mine\n")
    write(dev, "local.cfg", "theirs\n")
    git(dev, "add", "-f", "local.cfg")
    git(dev, "commit", "-q", "-m", "track local.cfg")
    merge_new_version(dev)
    found, applied = self_update.background_update(run, str(user), "0.1.0")
    check("bg-update: an update that would replace an ignored local file is "
          "refused, names it, and the file is untouched",
          applied is not None and not applied.ok
          and "local.cfg" in applied.detail and "Move" in applied.detail
          and (user / "local.cfg").read_text(encoding="utf-8") == "mine\n"
          and version(user) == "0.1.0", applied)

    # the commit the dialog showed is the commit installed, even when an
    # agent's fetch moved origin/main in between
    _, user, dev = setup("moved")
    merge_new_version(dev)
    shown = self_update.check(run, str(user), "0.1.0")
    commit(dev, "notes.txt", "a\nlater\n", "later")
    git(dev, "push", "-q", "origin", "main")
    git(user, "fetch", "-q", "origin", "main")
    applied = self_update.apply(run, str(user), target=shown.commit)
    check("bg-update: apply with the checked commit installs exactly it",
          applied.ok and shown.commit
          and git(user, "rev-parse", "HEAD") == shown.commit
          and git(user, "rev-parse", "origin/main") != shown.commit,
          (applied, shown.commit))
    shutil.rmtree(root, ignore_errors=True)

    src = (ROOT / "main.py").read_text(encoding="utf-8")
    top, body = src.split("\ndef main() -> int:", 1)
    before_show = body.split("window.show()")[0]
    check("bg-update: the launch runs no git before the window",
          "self_update" not in top
          and "self_update." not in before_show
          and "subprocess_runner" not in before_show,
          [w for w in ("self_update", "subprocess_runner")
           if w in top or w + "." in before_show])
    after = body.find("window.start_app_update_checks()")
    check("bg-update: main.py starts the background check last, after the "
          "launch",
          0 < body.find("window.recover_blocked_at_startup()") < after
          and body.find("phases.write(store)") < after, after)
    factory = src.split("def create_main_window(", 1)[1].split("\ndef ")[0]
    check("bg-update: the factory the suite shares never starts it",
          "start_app_update_checks" not in factory)


def test_pending_install():
    """A pip install that fails after the merge leaves a marker in .git
    naming the new HEAD. The next launch, once it owns the mutex, retries
    pip (asked, never unasked), keeps the marker until pip succeeds, and
    drops a marker whose commit is no longer HEAD. main.py reads HEAD
    without git, packed refs included, before it imports Qt."""
    import main as main_mod
    from app import self_update

    root, git, write, commit, setup, merge_new_version = _bg_fixture(
        "ai-hive-bgupd-")
    run = self_update.subprocess_runner

    def version(cwd):
        return self_update.read_installed_version(str(cwd))

    check("pending-install: main.py and the updater name the same marker",
          main_mod._PENDING_MARKER == self_update.PENDING_MARKER)
    pips = []

    def pip_rc(rc):
        def runner(argv, timeout=0):
            if argv[0] != "git":
                pips.append(list(argv))
                return rc, "pip says no"
            return run(argv, timeout)
        return runner

    _, user, dev = setup("pip-fails")
    commit(dev, "requirements.txt", "pyte>=0.8\nnewdep>=1\n", "deps: newdep")
    merge_new_version(dev)
    failing = pip_rc(1)
    shown = self_update.check(failing, str(user), "0.1.0")
    applied = self_update.apply(failing, str(user), python="py.exe",
                                target=shown.commit)
    head = git(user, "rev-parse", "HEAD")
    marker = self_update.read_pending_install(str(user))
    check("pending-install: a failed pip after a real merge leaves the "
          "marker in .git, pointing at the new HEAD",
          applied.ok and not applied.deps_ok and pips
          and marker.get("to") == head == shown.commit
          and (user / ".git" / self_update.PENDING_MARKER).is_file()
          and git(user, "status", "--porcelain") == "", (applied, marker))
    check("pending-install: main.py reads HEAD without git, the same commit",
          main_mod._resolve_head(str(user)) == head
          and main_mod._git_dir(str(user)) == self_update.git_dir(str(user)))
    git(user, "pack-refs", "--all")
    check("pending-install: ...also from packed-refs",
          not (user / ".git" / "refs" / "heads" / "main").exists()
          and main_mod._resolve_head(str(user)) == head)
    audits = []
    found_marker = main_mod._pending_install(str(user), audits.append)
    check("pending-install: the next launch finds it",
          found_marker is not None and found_marker.get("to") == head,
          found_marker)
    ran = []
    outcome = main_mod._retry_pending_install(
        str(user), found_marker, audits.append, ask=lambda text: "install",
        run=lambda argv, repo: ran.append(argv) or 1)
    check("pending-install: a retry that fails keeps the marker",
          outcome == "failed" and ran and ran[0][1:4] == ["-m", "pip",
                                                         "install"]
          and ran[0][-1] == os.path.join(str(user), "requirements.txt")
          and self_update.read_pending_install(str(user)), (outcome, ran))
    outcome = main_mod._retry_pending_install(
        str(user), found_marker, audits.append, ask=lambda text: "skip",
        run=lambda argv, repo: ran.append(argv) or 0)
    check("pending-install: choosing No starts without pip and keeps it",
          outcome == "skipped" and len(ran) == 1
          and self_update.read_pending_install(str(user)), outcome)
    outcome = main_mod._retry_pending_install(
        str(user), found_marker, audits.append, ask=lambda text: "install",
        run=lambda argv, repo: 0)
    check("pending-install: a later successful pip clears the marker",
          outcome == "installed"
          and self_update.read_pending_install(str(user)) == {}
          and main_mod._pending_install(str(user), audits.append) is None
          and any("pip ok" in a for a in audits), (outcome, audits))

    self_update.write_pending_install(str(user), head, "0" * 40)
    stale_runs = []
    stale = main_mod._pending_install(str(user), audits.append)
    check("pending-install: a marker whose commit is not HEAD is discarded "
          "at launch, with an audit line and no pip",
          stale is None and stale_runs == []
          and not (user / ".git" / self_update.PENDING_MARKER).exists()
          and any(a.startswith("UPDATE-PENDING discard") for a in audits),
          audits)
    venv_py = user / ".venv" / "Scripts" / "python.exe"
    venv_py.parent.mkdir(parents=True)
    venv_py.write_bytes(b"")
    check("pending-install: pip runs in the checkout's own venv, whatever "
          "python opened main.py",
          main_mod._pip_argv(str(user))[0] == str(venv_py))
    (user / ".git" / self_update.PENDING_MARKER).write_text(
        "{not json", encoding="utf-8")
    check("pending-install: ...and so is an unreadable one",
          main_mod._pending_install(str(user), audits.append) is None
          and not (user / ".git" / self_update.PENDING_MARKER).exists())

    # the launch judges a marker only once it owns the mutex: a running AI
    # Hive writes it just before its merge moves HEAD
    seen = []
    real_claim, real_audit = main_mod._claim_instance, main_mod._startup_audit
    main_mod._claim_instance = lambda argv: seen.append(
        self_update.read_pending_install(str(user)).get("to")) or "held"
    main_mod._startup_audit = audits.append
    try:
        nothing = main_mod._settle_pending_install(str(user))
        self_update.write_pending_install(str(user), head, "1" * 40)
        held = main_mod._settle_pending_install(str(user))
    finally:
        main_mod._claim_instance = real_claim
        main_mod._startup_audit = real_audit
    check("pending-install: with no marker the launch claims nothing early; "
          "with one it claims the mutex before it discards a stale marker",
          nothing is None and held == "held" and seen == ["1" * 40]
          and self_update.read_pending_install(str(user)) == {},
          (nothing, held, seen))
    src = (ROOT / "main.py").read_text(encoding="utf-8")
    check("pending-install: main.py settles it before importing Qt or the "
          "app",
          0 < src.index("_EARLY_GUARD = _settle_pending_install(")
          < src.index("from PySide6.QtCore import Qt")
          < src.index("from app import custom_fonts"))

    _, user, dev = setup("pip-refused-merge")
    commit(dev, "requirements.txt", "pyte>=0.8\nnewdep>=1\n", "deps: newdep")
    commit(dev, "extra.txt", "theirs\n", "extra")
    merge_new_version(dev)
    write(user, "extra.txt", "mine\n")
    shown = self_update.check(failing, str(user), "0.1.0")
    pips.clear()
    applied = self_update.apply(failing, str(user), python="py.exe",
                                target=shown.commit)
    check("pending-install: a refused merge leaves no marker and runs no pip",
          not applied.ok and "extra.txt" in applied.detail and pips == []
          and self_update.read_pending_install(str(user)) == {}
          and version(user) == "0.1.0", applied)
    shutil.rmtree(root, ignore_errors=True)


def test_startup_guard():
    """Any exception while AI Hive starts shows a message (it runs under
    pythonw, where an uncaught one exits with no window and no trace). The
    message builder and the failure path are tested directly: launching
    main.py would take the single-instance mutex and start the real app."""
    import contextlib
    import io
    import main as main_mod

    missing = ModuleNotFoundError("No module named 'tzdata'", name="tzdata")
    check("startup-guard: a third-party import failure reads as a missing "
          "package, an app or stdlib one does not",
          main_mod._is_missing_package(missing)
          and main_mod._is_missing_package(
              ImportError("cannot import name 'X'", name="PySide6.QtCore"))
          and not main_mod._is_missing_package(
              ModuleNotFoundError("x", name="app.widgets.gone"))
          and not main_mod._is_missing_package(
              ModuleNotFoundError("x", name="json"))
          and not main_mod._is_missing_package(ValueError("x")))
    text = main_mod._startup_failure_message(missing, r"C:\logs\startup.log")
    check("startup-guard: the message names the error, the exact pip "
          "command and the log file",
          "ModuleNotFoundError: No module named 'tzdata'" in text
          and ".venv\\Scripts\\python.exe -m pip install -r requirements.txt"
          in text and r"C:\logs\startup.log" in text
          and "\u2014" not in text, text)
    other = main_mod._startup_failure_message(KeyError("ui"), "")
    check("startup-guard: any other error names itself, without the pip "
          "advice", "KeyError" in other and "pip" not in other, other)

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-startup-guard-"))
    try:
        raise RuntimeError("boom at startup")
    except RuntimeError as e:
        exc = e
    old = os.environ.get("AI_HIVE_NO_MSGBOX")
    os.environ["AI_HIVE_NO_MSGBOX"] = "1"    # no message box in the suite
    err = io.StringIO()
    code = None
    try:
        try:
            with contextlib.redirect_stderr(err):
                main_mod._startup_failed(exc, str(tmp))
        except SystemExit as e:
            code = e.code
        unasked = main_mod._ask_pending_install("install?")
    finally:
        if old is None:
            os.environ.pop("AI_HIVE_NO_MSGBOX", None)
        else:
            os.environ["AI_HIVE_NO_MSGBOX"] = old
    check("startup-guard: with no prompt to ask in, a pending install is "
          "never run unasked", unasked == "skip", unasked)
    log = tmp / "startup-error.log"
    body = log.read_text(encoding="utf-8") if log.is_file() else ""
    check("startup-guard: a failure exits 1 with the message and writes the "
          "traceback to the log it names",
          code == 1 and "RuntimeError: boom at startup" in err.getvalue()
          and str(log) in err.getvalue() and "Traceback" in body
          and "boom at startup" in body, (code, err.getvalue(), body))

    src = (ROOT / "main.py").read_text(encoding="utf-8")
    body_src = src.split("\ndef main() -> int:", 1)[1].split("\ndef ", 1)[0]
    imports = src.split("from app import custom_fonts", 1)
    check("startup-guard: main() and the app imports report through "
          "_startup_failed, catching Exception (SystemExit passes)",
          body_src.lstrip().splitlines()[1].strip() == "try:"
          and "except Exception as e:\n        _startup_failed(e)" in body_src
          and imports[0].rstrip().endswith("try:")
          and "_startup_failed(e)" in imports[1].split("_STARTUP_IMPORTS_S")[0]
          and "except BaseException" not in src)
    qt = src.split("from PySide6.QtCore import Qt", 1)[1].split("\ndef ")[0]
    check("startup-guard: a broken (not missing) PySide6 is reported with "
          "its error and traceback too",
          "except Exception as e:" in qt and "_startup_failed(e)" in qt
          and "ModuleNotFoundError" in qt and "is not installed" in qt)
    shutil.rmtree(tmp, ignore_errors=True)


def test_restart_relaunch():
    """The restart starts main.py with the restart flag and this pid, never
    inside a kill-on-close job that would take the copy down with us, and
    the new process waits for the old one's mutex: it takes it once freed,
    fails closed on a timeout, and stops waiting as soon as the old process
    is gone and someone else holds it. The relaunch is a stub: the suite
    must never start a second app."""
    import main as main_mod
    from app import self_update

    argv = self_update.relaunch_argv(str(ROOT))
    check("restart: the relaunch starts main.py with the restart flag and "
          "this process's pid",
          argv[1:] == [str(ROOT / "main.py"), self_update.RESTART_FLAG,
                       str(os.getpid())]
          and main_mod.RESTART_FLAG == self_update.RESTART_FLAG
          and main_mod._restarted_from(argv) == os.getpid(), argv)
    check("restart: a flag without a pid waits on the timeout alone",
          main_mod._restarted_from(["main.py", "--restarted"]) is None
          and main_mod._restarted_from(["main.py", "--restarted", "x"])
          is None)
    # breakaway refused: retry inside the job only when it won't kill us
    real_probe = self_update.job_kills_on_close
    starts = []

    def fake_popen(argv, **kw):
        starts.append(kw.get("creationflags", 0))
        if kw.get("creationflags", 0) & self_update.CREATE_BREAKAWAY_FROM_JOB:
            raise PermissionError("Access is denied")
        return None

    try:
        self_update.job_kills_on_close = lambda: True
        why = self_update.relaunch(str(ROOT), popen=fake_popen)
        check("restart: inside a kill-on-close job that forbids breakaway, "
              "the relaunch refuses instead of starting a doomed copy",
              os.name != "nt" or ("job" in why and len(starts) == 1),
              (why, starts))
        starts.clear()
        self_update.job_kills_on_close = lambda: False
        why = self_update.relaunch(str(ROOT), popen=fake_popen)
        check("restart: ...and starts inside a job that outlives us",
              why == "" and len(starts) == (2 if os.name == "nt" else 1),
              (why, starts))
    finally:
        self_update.job_kills_on_close = real_probe
    check("restart: the job probe answers without raising here",
          isinstance(self_update.job_kills_on_close(), bool))

    factory = (ROOT / "main.py").read_text(encoding="utf-8").split(
        "def create_main_window(", 1)[1].split("\ndef ")[0]
    check("restart: the factory the suite shares never arms the relaunch",
          "arm_app_restart" not in factory)

    real_guard = main_mod._single_instance_guard
    answers = [None, None, "held"]
    main_mod._single_instance_guard = lambda: answers.pop(0)
    real_grace = main_mod.RESTART_GRACE_S
    try:
        got = main_mod._await_single_instance(timeout_s=5, poll_s=0.01)
        check("restart: the new process takes the mutex once the old one "
              "lets go", got == ("held", "") and answers == [],
              (got, answers))
        main_mod._single_instance_guard = lambda: None
        t0 = time.monotonic()
        got = main_mod._await_single_instance(timeout_s=0.2, poll_s=0.01)
        check("restart: ...and still fails closed if it never does",
              got == (None, "timeout") and time.monotonic() - t0 < 2, got)
        # the old AI Hive gone and the mutex still held: the user opened one
        # by hand. That one runs, and no error box covers it
        main_mod.RESTART_GRACE_S = 0.1
        t0 = time.monotonic()
        got = main_mod._await_single_instance(lambda: False, timeout_s=30,
                                              poll_s=0.01)
        check("restart: once the old process is gone, a mutex someone else "
              "holds ends the wait as taken, not after the timeout",
              got == (None, "taken") and time.monotonic() - t0 < 5, got)
        answers[:] = [None, None, "held"]
        main_mod._single_instance_guard = lambda: answers.pop(0)
        got = main_mod._await_single_instance(lambda: False, timeout_s=30,
                                              poll_s=0.01)
        check("restart: ...but a mutex freed just after the process ended "
              "is still taken", got == ("held", ""), got)
    finally:
        main_mod._single_instance_guard = real_guard
        main_mod.RESTART_GRACE_S = real_grace
    check("restart: the process watch sees this process running",
          main_mod._process_watch(os.getpid())() is True
          and main_mod._process_watch(None)() is True)
    if os.name == "nt":
        import subprocess
        import sys
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        watch = main_mod._process_watch(child.pid)
        child.wait(timeout=30)
        check("restart: ...and a process that ended as gone",
              watch() is False)


def test_restart_to_update():
    """Restart to update restarts AI Hive (MainWindow.request_app_restart).
    With nothing working it restarts at once. Otherwise it names every agent
    the restart would interrupt, by workspace, and the user restarts anyway
    or waits while the button counts down. It waits for a background merge
    in flight and never offers a restart while new packages are missing.
    The relaunch is a stub: the suite must never start a second app."""
    from PySide6.QtWidgets import QApplication
    from app import __version__, self_update
    from app.process_worker import AgentKind, build_spec
    from app.self_update import Status
    from app.session_store import SessionStore
    from app.widgets import main_window as mw_mod
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-restart-"))
    store = SessionStore(path=tmp / "session.json")
    win = create_main_window(store)
    win.show()
    pump(50)
    btn = win.top_bar.app_update_btn
    audits = []
    win._audit_install = audits.append
    mgr = win.manager

    win._note_app_restart_pending("9.9.9")
    check("restart: unarmed (the suite) the button keeps saying close and "
          "reopen", not win._app_can_restart()
          and btn.text() == "Restart to update"
          and "Close the window" in btn.toolTip(), btn.toolTip())

    launches, closes = [], []
    outcome = [""]

    def relauncher():
        launches.append(1)
        return outcome[0]

    win.arm_app_restart(relauncher)
    win.close = lambda: closes.append(1)
    win._note_app_restart_pending("9.9.9")
    check("restart: armed, the button says a click restarts",
          win._app_can_restart() and btn.text() == "Restart to update"
          and btn.property("attention") is True
          and "Click to restart AI Hive" in btn.toolTip(), btn.toolTip())

    btn.click()
    check("restart: with nothing working one click relaunches and closes",
          launches == [1] and closes == [1]
          and getattr(win, "_app_restart_box", None) is None
          and any(a.startswith("SELF-UPDATE restart interrupting=0")
                  for a in audits), (launches, closes, audits))
    btn.click()
    check("restart: ...once", launches == [1] and closes == [1])
    win._app_restarting = False
    launches.clear()
    closes.clear()

    alpha = mgr.create_workspace("Alpha", str(tmp))
    beta = mgr.create_workspace("Beta", str(tmp))
    a1 = mgr.add_terminal(alpha.id, build_spec(AgentKind.CLAUDE, "A1",
                                               cwd=str(tmp)), autostart=False)
    s1 = mgr.add_terminal(alpha.id, build_spec(AgentKind.POWERSHELL, "S1",
                                               cwd=str(tmp)), autostart=False)
    b1 = mgr.add_terminal(beta.id, build_spec(AgentKind.CLAUDE, "B1",
                                              cwd=str(tmp)), autostart=False)
    mgr.add_terminal(beta.id, build_spec(AgentKind.CLAUDE, "B2",
                                         cwd=str(tmp)), autostart=False)
    a1._busy = True
    s1._bg_shell = True
    b1._waiting = True

    btn.click()
    box = getattr(win, "_app_restart_box", None)
    text = box.text() if box is not None else ""
    check("restart: busy agents get a question first, not a restart",
          box is not None and launches == [] and closes == [], text)
    check("restart: ...naming each agent and what it is doing, under its "
          "workspace",
          "Alpha\n    A1, working\n    S1, running a command\n" in text
          and "Beta\n    B1, waiting for your answer" in text
          and "B2" not in text and "—" not in text, text)
    btn.click()
    check("restart: a second click raises the same question",
          win._app_restart_box is box and launches == [])

    def press(label):
        hit = [b for b in box.buttons() if b.text() == label]
        if hit:
            hit[0].click()
        pump(20)
        return bool(hit)

    check("restart: ...and Wait closes it without restarting",
          press("Wait until they finish")
          and getattr(win, "_app_restart_box", None) is None
          and launches == [] and closes == [])
    check("restart: waiting, the button counts what is left and is not lit",
          btn.text() == "Restart waits on 3"
          and btn.property("attention") is False
          and "A1, working" in btn.toolTip() and btn.isEnabled(),
          (btn.text(), btn.toolTip()))

    a1._busy = False
    mgr._recompute(alpha.id)
    check("restart: ...counting down as agents finish",
          btn.text() == "Restart waits on 2", btn.text())
    s1._bg_shell = False
    b1._waiting = False
    mgr._recompute(alpha.id)
    mgr._recompute(beta.id)
    check("restart: ...and lights up once it is safe",
          btn.text() == "Restart to update"
          and btn.property("attention") is True
          and "safe to restart" in btn.toolTip() and launches == [],
          (btn.text(), btn.toolTip()))

    a1._busy = True
    mgr._recompute(alpha.id)
    check("restart: new work while waiting shows on the count again",
          btn.text() == "Restart waits on 1", btn.text())
    btn.click()
    box = getattr(win, "_app_restart_box", None)
    check("restart: clicking while waiting asks again, and Restart now "
          "restarts anyway",
          box is not None and press("Restart now")
          and launches == [1] and closes == [1]
          and any(a.startswith("SELF-UPDATE restart interrupting=1")
                  for a in audits), (launches, closes))
    win._app_restarting = False
    launches.clear()
    closes.clear()
    a1._busy = False

    # an agent that starts while the question is up is asked about too
    a1._busy = True
    btn.click()
    box = getattr(win, "_app_restart_box", None)
    first = box
    b1._waiting = True
    pressed = box is not None and press("Restart now")
    box = getattr(win, "_app_restart_box", None)
    check("restart: an agent that started while the question was up is "
          "asked about, not interrupted",
          pressed and launches == [] and closes == [] and box is not None
          and box is not first and "B1, waiting" in box.text(),
          (launches, box.text() if box is not None else None))
    check("restart: ...and Restart now on that question restarts",
          box is not None and press("Restart now")
          and launches == [1] and closes == [1], (launches, closes))
    win._app_restarting = False
    launches.clear()
    closes.clear()
    a1._busy = False
    b1._waiting = False

    # a failed relaunch keeps the window and says so
    warned = []
    real_warning = mw_mod.QMessageBox.warning
    mw_mod.QMessageBox.warning = staticmethod(
        lambda *a, **k: warned.append(a[2] if len(a) > 2 else ""))
    outcome[0] = "no python"
    try:
        win._restart_app()
    finally:
        mw_mod.QMessageBox.warning = real_warning
        outcome[0] = ""
    check("restart: a relaunch that fails keeps the window open and says why",
          launches == [1] and closes == [] and warned
          and "no python" in warned[0]
          and any("restart failed: no python" in a for a in audits)
          and btn.text().startswith("Restart"), (warned, btn.text()))
    launches.clear()

    # a background merge in flight: restart after it, never mid-merge
    win._app_restart_waiting = False
    win._note_app_restart_pending("9.9.9")
    win._app_auto_job = object()
    btn.click()
    check("restart: a background update in flight holds the restart",
          launches == [] and closes == [] and btn.text() == "Restarting..."
          and win._app_restart_queued, btn.text())
    win._on_app_auto_update_done(
        (self_update.Check(Status.RESTART_PENDING, running=__version__,
                           installed="9.9.9"), None))
    check("restart: ...and restarts once it ends",
          launches == [1] and closes == [1]
          and not win._app_restart_queued, (launches, closes))
    win._app_restarting = False
    launches.clear()
    closes.clear()

    # waiting, a held restart keeps its paint, and an agent that started
    # meanwhile is asked about before the held restart goes ahead
    win._app_restart_waiting = True
    win._note_app_restart_pending("9.9.9")
    win._app_auto_job = object()
    btn.click()
    a1._busy = True
    mgr._recompute(alpha.id)
    check("restart: a stats change while a restart is held keeps "
          "Restarting...", btn.text() == "Restarting..."
          and not btn.isEnabled() and launches == [], btn.text())
    win._on_app_auto_update_done(
        (self_update.Check(Status.RESTART_PENDING, running=__version__,
                           installed="9.9.9"), None))
    box = getattr(win, "_app_restart_box", None)
    check("restart: an agent that started while the restart was held is "
          "asked about first", launches == [] and closes == []
          and box is not None and "A1, working" in box.text(),
          (launches, closes))
    if box is not None:
        press("Wait until they finish")
    win.top_bar.set_app_update_state("⬆ v9.9.10", "newer", attention=True)
    a1._busy = False
    mgr._recompute(alpha.id)
    check("restart: ...and a stats change while waiting never paints over a "
          "newer update", btn.text() == "⬆ v9.9.10", btn.text())
    win._app_restart_waiting = False

    # a newer update shown on the button is not a restart button
    win.top_bar.set_app_update_state("⬆ v9.9.10", "newer", attention=True)
    btn.click()
    pump(20)
    check("restart: a newer update on the button opens no restart",
          launches == [] and getattr(win, "_app_restart_box", None) is None)

    # the dialog's Restart now (a runner that fails every call: the
    # dialog must not need git to restart)
    win.arm_self_update(lambda argv, timeout=0: (1, ""), repo=str(tmp))
    win._open_self_update_dialog(self_update.Check(
        Status.RESTART_PENDING, running=__version__, installed="9.9.9"))
    dlg = win._self_update_dialog
    check("restart: the update dialog offers Restart now once installed",
          dlg is not None and dlg.restart_btn.isVisibleTo(dlg)
          and "close the window" not in dlg.body_label.text())
    if dlg is not None:
        dlg.restart_btn.click()
    pump(30)
    check("restart: ...which closes the dialog and restarts",
          win._self_update_dialog is None and launches == [1]
          and closes == [1], (launches, closes))
    win._app_restarting = False
    launches.clear()
    closes.clear()

    # a held restart whose background merge left packages uninstalled (the
    # race apply() reports as ok with deps_ok False) does not restart
    win._note_app_restart_pending("9.9.9")
    win._app_auto_job = object()
    btn.click()
    win._on_app_auto_update_done(
        (self_update.Check(Status.UPDATE_AVAILABLE, running=__version__,
                           installed="9.9.9", remote="9.9.10"),
         self_update.Applied(True, version="9.9.10", deps_changed=True,
                             deps_ok=False)))
    check("restart: a held restart whose merge left packages missing does "
          "not restart", launches == [] and closes == []
          and not win._app_can_restart()
          and "Close the window" in btn.toolTip(), (launches, btn.toolTip()))

    # a package install that failed: the new code would die on import
    win._on_app_update_applied(self_update.Applied(
        True, version="9.9.9", deps_changed=True, deps_ok=False))
    tip = btn.toolTip()
    btn.click()
    pump(20)
    check("restart: after a failed package install the button only says "
          "close and reopen", not win._app_can_restart() and launches == []
          and "Close the window" in tip, tip)
    if getattr(win, "_app_update_job", None) is not None:
        deadline = time.monotonic() + 5
        while win._app_update_job is not None and time.monotonic() < deadline:
            pump(20)
    if win._self_update_dialog is not None:
        win._self_update_dialog.reject()
        pump(20)
    win._open_self_update_dialog(self_update.Check(
        Status.RESTART_PENDING, running=__version__, installed="9.9.9"))
    dlg = win._self_update_dialog
    check("restart: ...and a later check's dialog offers no Restart now "
          "either", dlg is not None and not dlg.restart_btn.isVisibleTo(dlg)
          and "close the window" in dlg.body_label.text())
    if dlg is not None:
        dlg.reject()
        pump(20)

    win._on_app_update_applied(self_update.Applied(True, version="9.9.11"))
    check("restart: a later update that changes no packages keeps the "
          "close and reopen", not win._app_can_restart())
    win._open_self_update_dialog(self_update.Check(
        Status.UPDATE_AVAILABLE, running=__version__, installed="9.9.11",
        remote="9.9.12"))
    dlg = win._self_update_dialog
    hidden = dlg is not None and not dlg.restart_btn.isVisibleTo(dlg)
    if dlg is not None:
        dlg._on_applied(self_update.Applied(
            True, version="9.9.12", deps_changed=True, deps_ok=True))
    check("restart: a package install that succeeds in the dialog brings "
          "its Restart now back", hidden and dlg.restart_btn.isVisibleTo(dlg)
          and "close the window" not in dlg.body_label.text()
          and win._app_can_restart(),
          dlg.body_label.text() if dlg is not None else None)
    if dlg is not None:
        dlg.reject()
        pump(20)
    win._on_app_update_applied(self_update.Applied(
        True, version="9.9.12", deps_changed=True, deps_ok=True))
    check("restart: ...and one whose pip install succeeds brings the restart "
          "back", win._app_can_restart()
          and "Click to restart AI Hive" in btn.toolTip(), btn.toolTip())

    del win.close
    win.close()
    win.deleteLater()
    pump(20)
    shutil.rmtree(tmp, ignore_errors=True)


def _sync_git(cwd, *args) -> str:
    import subprocess
    r = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t",
                        *args], cwd=str(cwd), capture_output=True, text=True,
                       creationflags=0x08000000)
    if r.returncode != 0:
        raise RuntimeError(f"git {args}: {r.stderr.strip()}")
    return r.stdout.strip()

def _sync_fixture(prefix):
    """Real git against temp repos: an origin, the workspace clone `here`
    and a second clone standing in for the other computer, which `push`es.
    `one(folder)` syncs one folder and returns its result."""
    from app import workspace_sync
    run = workspace_sync.sync_runner
    tmp = Path(tempfile.mkdtemp(prefix=prefix))
    seed = tmp / "seed"
    seed.mkdir()
    _sync_git(seed, "init", "-q", "-b", "main")
    (seed / "a.txt").write_text("a\n")
    (seed / "b.txt").write_text("b\n")
    (seed / "requirements.txt").write_text("PySide6\n")
    _sync_git(seed, "add", ".")
    _sync_git(seed, "commit", "-q", "-m", "init")
    origin = tmp / "origin.git"
    _sync_git(tmp, "clone", "-q", "--bare", str(seed), str(origin))
    here, other = tmp / "here", tmp / "other"
    _sync_git(tmp, "clone", "-q", str(origin), str(here))
    _sync_git(tmp, "clone", "-q", str(origin), str(other))

    def push(name, text, msg="change"):
        _sync_git(other, "pull", "-q", "--ff-only")
        (other / name).write_text(text)
        _sync_git(other, "commit", "-q", "-am", msg)
        _sync_git(other, "push", "-q", "origin", "main")

    def head(repo=here):
        return _sync_git(repo, "rev-parse", "HEAD")

    def one(folder=here, app_repo=""):
        res = workspace_sync.sync_all(run, [("w", "W", str(folder))],
                                      app_repo)
        return res[0] if len(res) == 1 else res

    return tmp, origin, here, other, push, head, one


def _sync_window(tmp, folder):
    """A shown window whose one workspace, "Synced", is `folder`."""
    from PySide6.QtWidgets import QApplication
    from app.session_store import SessionStore
    from main import create_main_window, setup_application
    app = QApplication.instance() or QApplication([])
    setup_application(app)
    store = SessionStore(path=tmp / "session.json")
    win = create_main_window(store)
    win.show()
    pump(100)
    mgr = win.manager
    # the window keeps one workspace: it becomes the synced one
    ws = mgr.workspaces[0]
    for old in mgr.workspaces[1:]:
        mgr.remove_workspace(old.id)
    mgr.set_workspace_path(ws.id, str(folder))
    mgr.rename_workspace(ws.id, "Synced")
    mgr.set_active(ws.id)
    pump(60)
    page = win._pages[ws.id]
    return win, mgr, ws, page


@outside_git()
def test_workspace_sync_runner():
    """The sync's runner answers for a process nobody watches: it returns
    the exit code and output, ends the whole process tree on a timeout at
    once (a grandchild holding the output pipe once outlived the timeout),
    and reads a missing program as rc 127."""
    import sys as _sys
    from app import workspace_sync
    from app.cli_update import RC_TIMEOUT
    run = workspace_sync.sync_runner
    rc, out = run([_sys.executable, "-c", "print('hi')"], 10)
    check("ws-sync runner: returns the exit code and the output",
          rc == 0 and out.strip() == "hi", (rc, out))
    # a child that hands its output handle to a grandchild and both sleep:
    # with pipes, the wait outlived the timeout until the grandchild ended
    sleeper = ("import subprocess, sys, time; "
               "subprocess.Popen([sys.executable, '-c', "
               "'import time; time.sleep(30)']); time.sleep(30)")
    began = time.monotonic()
    rc, _out = run([_sys.executable, "-c", sleeper], 1.0)
    took = time.monotonic() - began
    check("ws-sync runner: a timeout ends the whole process tree and returns "
          "at once, even with a grandchild holding the output",
          rc == RC_TIMEOUT and took < 12, (rc, round(took, 1)))
    rc, _out = run(["git-that-does-not-exist-xyz"], 5)
    check("ws-sync runner: a missing program is rc 127", rc == 127, rc)


@outside_git()
def test_workspace_sync():
    """The sidebar's sync (app/workspace_sync.py) fetches each workspace's
    folder and fast-forwards it from the branch it tracks, and never loses
    anything local: changes to other files ride along, a clash, a
    divergence, a detached HEAD or an untracked branch is skipped with the
    reason, a lane worktree is never moved, and AI Hive's own folder follows
    the version button's rules. Progress events name the workspaces."""
    from app import workspace_sync
    from app.workspace_sync import Outcome

    run = workspace_sync.sync_runner
    tmp, origin, here, other, push, head, one = _sync_fixture(
        "ai-hive-wssync-")

    r = one()
    check("ws-sync: a clone level with GitHub is up to date",
          r.outcome is Outcome.UP_TO_DATE and r.names == ["W"]
          and r.branch == "main", vars(r))

    push("a.txt", "a2\n")
    push("a.txt", "a3\n")
    r = one()
    check("ws-sync: commits pushed from another computer are pulled",
          r.outcome is Outcome.UPDATED and r.pulled == 2
          and (here / "a.txt").read_text() == "a3\n"
          and head() == head(other) and "2 commits" in r.detail, vars(r))

    (here / "b.txt").write_text("local b\n")
    (here / "scratch.txt").write_text("untracked\n")
    push("a.txt", "a4\n")
    r = one()
    check("ws-sync: local changes to other files ride along a pull",
          r.outcome is Outcome.UPDATED
          and (here / "a.txt").read_text() == "a4\n"
          and (here / "b.txt").read_text() == "local b\n"
          and (here / "scratch.txt").exists(), vars(r))

    before = head()
    push("b.txt", "github b\n")
    r = one()
    check("ws-sync: a local change to a file GitHub also changed stops the "
          "pull, and the change is kept",
          r.outcome is Outcome.SKIPPED and head() == before
          and (here / "b.txt").read_text() == "local b\n"
          and "local changes" in r.detail, vars(r))
    _sync_git(here, "checkout", "--", "b.txt")
    check("ws-sync: once the change is gone the pull goes through",
          one().outcome is Outcome.UPDATED
          and (here / "b.txt").read_text() == "github b\n")

    (here / "a.txt").write_text("mine\n")
    _sync_git(here, "commit", "-q", "-am", "local work")
    mine = head()
    r = one()
    check("ws-sync: a local commit not on GitHub is up to date, and said",
          r.outcome is Outcome.UP_TO_DATE and "not pushed" in r.detail
          and head() == mine, vars(r))
    push("b.txt", "github b2\n")
    r = one()
    check("ws-sync: a branch that diverged from GitHub is left alone",
          r.outcome is Outcome.SKIPPED and head() == mine
          and "by hand" in r.detail, vars(r))
    _sync_git(here, "reset", "-q", "--hard", "origin/main")

    _sync_git(here, "switch", "-q", "-c", "local-only")
    r = one()
    check("ws-sync: a branch with no upstream is skipped",
          r.outcome is Outcome.SKIPPED and "does not track" in r.detail,
          vars(r))
    _sync_git(here, "switch", "-q", "--detach")
    r = one()
    check("ws-sync: a detached HEAD is skipped",
          r.outcome is Outcome.SKIPPED and "detached" in r.detail, vars(r))
    _sync_git(here, "switch", "-q", "main")

    plain = tmp / "plain"
    plain.mkdir()
    rs = workspace_sync.sync_all(run, [("p", "P", str(plain)),
                                       ("g", "Gone", str(tmp / "nope"))])
    check("ws-sync: a folder that is not a repo is not connected, and a "
          "missing one is skipped with the reason",
          [r.outcome for r in rs] == [Outcome.NOT_CONNECTED, Outcome.SKIPPED]
          and "Not a git repository" in rs[0].detail
          and "missing" in rs[1].detail, [vars(r) for r in rs])

    # a lane: a worktree of the same repo on a branch with no upstream,
    # synced alongside its main checkout (same git dir, one after the other)
    lane = tmp / "lane"
    _sync_git(here, "worktree", "add", "-q", "--no-track", "-b",
              "hive/agent-x", str(lane), "main")
    (here / "sub").mkdir()
    lane_head = head(lane)
    push("a.txt", "a5\n")
    rs = workspace_sync.sync_all(run, [("m", "Main", str(here)),
                                       ("s", "Sub", str(here / "sub")),
                                       ("l", "Lane", str(lane))])
    check("ws-sync: two workspaces in one checkout sync once, named "
          "together, and a lane worktree is never moved",
          len(rs) == 2 and rs[0].names == ["Main", "Sub"]
          and rs[0].ids == ["m", "s"]
          and rs[0].outcome is Outcome.UPDATED
          and rs[1].names == ["Lane"] and rs[1].outcome is Outcome.SKIPPED
          and head(lane) == lane_head, [vars(r) for r in rs])

    push("requirements.txt", "PySide6\nrequests\n")
    r = one(app_repo=str(here))
    check("ws-sync: AI Hive's own folder leaves an update that needs new "
          "packages to the version button",
          r.outcome is Outcome.SKIPPED and "packages" in r.detail, vars(r))
    r = one()
    check("ws-sync: ...which any other folder just pulls",
          r.outcome is Outcome.UPDATED, vars(r))

    _sync_git(here, "remote", "set-url", "origin", str(tmp / "gone.git"))
    r = one()
    check("ws-sync: a fetch that fails is reported as failed",
          r.outcome is Outcome.FAILED and r.detail.startswith("Fetching"),
          vars(r))
    _sync_git(here, "remote", "set-url", "origin", str(origin))

    # AI Hive's own folder follows the version button's rules
    one()
    push("a.txt", "app1\n")
    (here / "b.txt").write_text("edited by an agent\n")
    r = one(app_repo=str(here))
    check("ws-sync: AI Hive's own folder is not moved under local changes "
          "to its files, though any other folder would be",
          r.outcome is Outcome.SKIPPED and "local changes" in r.detail
          and r.behind == 1
          and (here / "a.txt").read_text() != "app1\n", vars(r))
    _sync_git(here, "checkout", "--", "b.txt")
    busy_rs = workspace_sync.sync_all(run, [("w", "W", str(here))],
                                 str(here), app_busy=True)
    check("ws-sync: AI Hive's own folder is skipped while AI Hive updates "
          "itself", busy_rs[0].outcome is Outcome.SKIPPED
          and "updating itself" in busy_rs[0].detail, vars(busy_rs[0]))
    r = one(app_repo=str(here))
    check("ws-sync: ...and moves on a clean main",
          r.outcome is Outcome.UPDATED
          and (here / "a.txt").read_text() == "app1\n", vars(r))
    check("ws-sync: the summary counts each outcome",
          workspace_sync.summary(rs) == "1 updated, 1 skipped",
          workspace_sync.summary(rs))

    # --- progress events ----------------------------------------------------
    events = []
    push("a.txt", "a5b\n")
    rs = workspace_sync.sync_all(
        run, [("id1", "Main", str(here)), ("id2", "Plain", str(plain))],
        progress=lambda ev, res: events.append((ev, list(res.ids),
                                                res.outcome)))
    check("ws-sync: progress says checking, updating and done per folder, "
          "with the workspace ids",
          ("checking", ["id1"], Outcome.SKIPPED) in events
          and ("updating", ["id1"], Outcome.SKIPPED) in events
          and ("done", ["id1"], Outcome.UPDATED) in events
          and ("done", ["id2"], Outcome.NOT_CONNECTED) in events
          and not any(ev == "checking" and ids == ["id2"]
                      for ev, ids, _o in events)
          and not any(ev == "updating" and ids == ["id2"]
                      for ev, ids, _o in events)
          and rs[0].ids == ["id1"], events)
    check("ws-sync: only a folder GitHub is ahead of, or a failure, needs "
          "attention",
          not workspace_sync.needs_attention(rs[1])
          and workspace_sync.needs_attention(workspace_sync.Result(
              "x", Outcome.SKIPPED, behind=2))
          and workspace_sync.needs_attention(workspace_sync.Result(
              "x", Outcome.FAILED)))
    _sync_git(here, "worktree", "remove", str(lane))
    shutil.rmtree(tmp, ignore_errors=True)


@outside_git()
def test_workspace_sync_notice():
    """The notice over a workspace holds its busy text at least
    SYNC_BUSY_MIN_MS before it turns green, floats centered under the
    header, and fades on time, also on a workspace that is not on screen."""
    from app.widgets import workspace_page
    from app.widgets.workspace_page import SyncNotice

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-wsnotice-"))
    here, plain = tmp / "here", tmp / "plain"
    here.mkdir()
    plain.mkdir()
    win, mgr, ws, page = _sync_window(tmp, here)
    page.show_sync_notice("busy", "Updating code from origin/main")
    notice = page.sync_notice
    busy_text = notice.label.text()
    page.show_sync_notice("ok", "done", 0)
    held = notice.state()
    pump(workspace_page.SYNC_BUSY_MIN_MS + 200)
    check("ws-sync notice: busy text shows at least SYNC_BUSY_MIN_MS before "
          "it turns green",
          isinstance(notice, SyncNotice)
          and busy_text.startswith("Updating code from origin/main")
          and held == "busy" and notice.state() == "ok"
          and notice.text() == "done", (busy_text, held, notice.state()))
    hdr = page.header.geometry().bottom()
    check("ws-sync notice: it floats under the header, centered, inside "
          "the page",
          notice.y() > hdr and notice.x() >= 0
          and notice.geometry().right() <= page.width()
          and abs(notice.x() + notice.width() // 2 - page.width() // 2) <= 2,
          (notice.geometry().getRect(), page.width(), hdr))
    notice.show_state("ok", "bye", 50)
    pump(80 + workspace_page.SYNC_FADE_MS + 200)
    check("ws-sync notice: it fades away after its time",
          not notice.isVisible())

    hidden_ws = mgr.create_workspace("Hidden", str(plain))
    pump(60)
    hidden_page = win._pages[hidden_ws.id]
    hidden_page.show_sync_notice("busy", "Updating code from origin/main")
    hidden_page.show_sync_notice("ok", "done", 0)
    held = hidden_page.sync_notice.state()
    pump(workspace_page.SYNC_BUSY_MIN_MS + 200)
    hidden_page.sync_notice.show_state("ok", "bye", 50)
    pump(80 + workspace_page.SYNC_FADE_MS + 200)
    check("ws-sync notice: on a workspace that is not on screen it still "
          "holds the busy text, then fades away on time",
          not hidden_page.isVisible() and held == "busy"
          and hidden_page.sync_notice.isHidden(), held)
    mgr.remove_workspace(hidden_ws.id)
    pump(60)
    win.close()
    win.deleteLater()
    pump(20)
    shutil.rmtree(tmp, ignore_errors=True)


@outside_git()
def test_workspace_sync_window():
    """The sidebar button syncs every workspace once, unarmed it runs no
    git, it waits for a lane operation holding the repository, and a folder
    that is not connected opens the results window. The launch sync (the
    Options switch, OFF by default) waits for the launch to settle and shows
    only quiet notices. No sync ever runs git in AI Hive's own clone."""
    from app import self_update, workspace_sync
    from app.session_store import SessionStore
    from app.workspace_sync import Outcome
    from main import create_main_window

    run = workspace_sync.sync_runner
    tmp, origin, here, other, push, head, one = _sync_fixture(
        "ai-hive-wswin-")
    plain = tmp / "plain"
    plain.mkdir()
    win, mgr, ws, page = _sync_window(tmp, here)

    push("a.txt", "a6\n")
    calls = []

    def counting(argv, timeout=None):
        calls.append(list(argv))
        return run(argv, timeout)

    seen = []
    orig_show = page.show_sync_notice

    def spy(state, text, hide_after_ms=0):
        seen.append((state, text))
        orig_show(state, text, hide_after_ms)

    page.show_sync_notice = spy

    def wait_sync():
        deadline = time.monotonic() + 30
        while (win._workspace_sync_job is not None
               and time.monotonic() < deadline):
            pump(30)
        pump(60)        # the last queued progress events

    win.sidebar.sync_btn.click()
    pump(50)
    check("ws-sync: unarmed (main.py arms it, the suite never), the button "
          "runs no git",
          calls == [] and win.sync_all_workspaces() is False
          and win.sidebar.sync_btn.isEnabled())
    win.arm_workspace_sync(counting)
    win.sidebar.sync_btn.click()
    busy = not win.sidebar.sync_btn.isEnabled()
    again = win.sync_all_workspaces()
    wait_sync()
    results = getattr(win, "_last_workspace_sync", None) or []
    check("ws-sync: the sidebar button syncs every workspace once, busy "
          "meanwhile",
          busy and again is False and win.sidebar.sync_btn.isEnabled()
          and len(results) == 1 and results[0].outcome is Outcome.UPDATED
          and results[0].ids == [ws.id]
          and (here / "a.txt").read_text() == "a6\n",
          [vars(r) for r in results])
    check("ws-sync: the workspace's notice goes checking, updating, then "
          "green with what it pulled",
          [s for s, _t in seen] == ["busy", "busy", "ok"]
          and seen[0][1].startswith("Checking GitHub")
          and seen[1][1] == "Updating code from origin/main"
          and seen[2][1] == ("✓ Code updated: pulled 1 commit from "
                             "origin/main"), seen)
    check("ws-sync: a clicked sync where every folder is fine opens no "
          "dialog", getattr(win, "_workspace_sync_box", None) is None)

    # the fast-forward holds the repo's lane lock, like a lane create
    push("a.txt", "a6b\n")
    lane_lock = win.lane_ops.lock_for(str(here))
    lane_lock.acquire()
    try:
        win.sync_all_workspaces()
        pump(2500)
        waiting = (win._workspace_sync_job is not None
                   and (here / "a.txt").read_text() == "a6\n")
    finally:
        lane_lock.release()
    wait_sync()
    check("ws-sync: the fast-forward waits while a lane operation holds the "
          "repository, then goes through",
          waiting and (here / "a.txt").read_text() == "a6b\n"
          and win._last_workspace_sync[0].outcome is Outcome.UPDATED,
          [vars(r) for r in win._last_workspace_sync or []])

    seen.clear()
    plain_ws = mgr.create_workspace("Plain", str(plain))
    win.sync_all_workspaces()
    wait_sync()
    box = win._workspace_sync_box
    check("ws-sync: a clicked sync with a folder that is not connected "
          "lists every workspace in a dialog, that one under Not connected",
          box is not None and box.isVisible()
          and "Synced: Up to date." in box.plain_text()
          and "Not connected (1)\n  Plain: Not a git repository yet."
          in box.plain_text(),
          box.plain_text() if box is not None else None)
    check("ws-sync: ...and an up-to-date workspace shows a short green "
          "notice", seen[-1] == ("ok", "✓ Up to date with origin/main"),
          seen)
    if box is not None:
        box.close()
        pump(20)

    # --- the launch sync ----------------------------------------------------
    bar = win.top_bar
    tip = bar.workspace_auto_sync_btn.toolTip()
    check("ws-sync switch: OFF by default, in Options, saved under "
          "ui.workspace_auto_sync",
          not win._workspace_auto_sync and not bar.workspace_auto_sync()
          and not bar.workspace_auto_sync_btn.isChecked()
          and bar.options_panel.isAncestorOf(bar.workspace_auto_sync_btn)
          and bar.workspace_auto_sync_label.text().strip() != ""
          and win._session_payload()["ui"]["workspace_auto_sync"] is False
          and "—" not in tip, (bar.workspace_auto_sync_label.text(), tip))
    seen.clear()
    calls.clear()
    bar.workspace_auto_sync_btn.click()
    pump(50)
    check("ws-sync switch: turned on, it is saved, and in the suite (never "
          "armed by main.py) it runs no git",
          win._workspace_auto_sync
          and win._session_payload()["ui"]["workspace_auto_sync"] is True
          and calls == [] and win._workspace_sync_job is None
          and bar.workspace_auto_sync_btn.toolTip() not in ("", tip))
    win2_store = SessionStore(path=tmp / "session2.json")
    payload = win._session_payload()
    win2_store.save(payload)
    win2 = create_main_window(win2_store)
    check("ws-sync switch: a reopened window restores it",
          win2._workspace_auto_sync and win2.top_bar.workspace_auto_sync())
    win2.close()
    win2.deleteLater()
    pump(20)

    win._app_auto_job = object()
    updating = win._app_updating()
    win._app_auto_job = None
    check("ws-sync: AI Hive updating itself is seen, so the sync leaves its "
          "folder alone meanwhile", updating and not win._app_updating())

    win._launch_queue.append(("x", "y"))
    queued = win._launch_settled()
    win._launch_queue.clear()
    win._startup_scan = object()
    scanning = win._launch_settled()
    win._startup_scan = None
    check("ws-sync launch: the launch is not settled while agents wait to "
          "start or the startup scan runs, and is once they are done",
          queued is False and scanning is False and win._launch_settled())

    mgr.remove_workspace(plain_ws.id)
    push("a.txt", "a7\n")
    win.WS_SYNC_LAUNCH_MIN_MS = 200
    win.WS_SYNC_LAUNCH_POLL_MS = 50
    win._launch_queue.append(("x", "y"))      # the launch is still going
    win.start_workspace_sync_at_launch()
    pump(600)
    early = list(calls)
    win._launch_queue.clear()
    deadline = time.monotonic() + 30
    while ((win._ws_sync_launch_timer.isActive()
            or win._workspace_sync_job is not None)
           and time.monotonic() < deadline):
        pump(30)
    pump(60)
    results = win._last_workspace_sync or []
    check("ws-sync launch: it waits for the launch to settle, then syncs "
          "once with the switch on",
          early == [] and not win._ws_sync_launch_timer.isActive()
          and len(results) == 1 and results[0].outcome is Outcome.UPDATED
          and (here / "a.txt").read_text() == "a7\n",
          (early[:2], [vars(r) for r in results]))
    check("ws-sync launch: quiet notices (updating, then green) and no "
          "dialog",
          [s for s, _t in seen] == ["busy", "ok"]
          and seen[0][1] == "Updating code from origin/main"
          and getattr(win, "_workspace_sync_box", None) is None, seen)

    seen.clear()
    win.sync_all_workspaces(auto=True)
    wait_sync()
    check("ws-sync launch: a folder already up to date gets no notice",
          seen == [] and win._last_workspace_sync[0].outcome
          is Outcome.UP_TO_DATE, seen)

    (here / "a.txt").write_text("local\n")
    push("a.txt", "a8\n")
    win.sync_all_workspaces(auto=True)
    wait_sync()
    check("ws-sync launch: GitHub ahead but blocked by a local change shows "
          "an amber notice",
          [s for s, _t in seen] == ["busy", "warn"] if len(seen) == 2
          else [s for s, _t in seen] == ["warn"], seen)
    _sync_git(here, "checkout", "--", "a.txt")

    repo_dir = os.path.normcase(os.path.realpath(self_update.REPO_DIR))
    check("ws-sync: the suite's sync never ran git in AI Hive's own clone",
          not any(os.path.normcase(os.path.realpath(c[2])) == repo_dir
                  for c in calls if len(c) > 2 and c[1] == "-C"))
    win.close()
    win.deleteLater()
    pump(20)
    shutil.rmtree(tmp, ignore_errors=True)

def _two_commit_origin(prefix):
    """A temp folder holding a bare origin with two commits on main."""
    tmp = Path(tempfile.mkdtemp(prefix=prefix))
    seed = tmp / "seed"
    seed.mkdir()
    _sync_git(seed, "init", "-q", "-b", "main")
    (seed / "a.txt").write_text("a\n")
    _sync_git(seed, "add", ".")
    _sync_git(seed, "commit", "-q", "-m", "one")
    (seed / "b.txt").write_text("b\n")
    _sync_git(seed, "add", ".")
    _sync_git(seed, "commit", "-q", "-m", "two")
    origin = tmp / "origin.git"
    _sync_git(tmp, "clone", "-q", "--bare", str(seed), str(origin))
    return tmp, origin


@outside_git()
def test_workspace_sync_link_upstream():
    """Connecting a folder (workspace_sync.sync_all with link=True) ties its
    branch to the remote's: an empty folder brings down the default branch
    and keeps its own files, a custom fetch refspec is honored, a branch
    with commits is tied and fast-forwarded with one fetch. It never writes
    over a file of the same name, never pushes a branch the remote lacks,
    and a repository git refuses to read gets git's reason, not Connect."""
    from app import workspace_sync
    from app.workspace_sync import Outcome

    run = workspace_sync.sync_runner
    tmp, origin = _two_commit_origin("ai-hive-wslink-")

    def linked(folder):
        return workspace_sync.sync_all(run, [("w", "W", str(folder))],
                                       link=True)[0]

    fresh = tmp / "fresh"
    fresh.mkdir()
    (fresh / "notes.md").write_text("mine\n")
    _sync_git(fresh, "init", "-q", "-b", "master")
    r = workspace_sync.sync_all(run, [("w", "W", str(fresh))])[0]
    check("ws-connect: a repository with no remote is not connected, and "
          "is never fetched", r.outcome is Outcome.NOT_CONNECTED
          and r.detail == workspace_sync.NO_REMOTE_TEXT, vars(r))
    _sync_git(fresh, "remote", "add", "origin", str(origin))
    r = linked(fresh)
    check("ws-connect: a folder with no commits brings down the remote's "
          "default branch, tracking it, and keeps its own files",
          r.outcome is Outcome.UPDATED and r.pulled == 2
          and r.branch == "main" and "Brought down 'main'" in r.detail
          and (fresh / "b.txt").read_text() == "b\n"
          and (fresh / "notes.md").read_text() == "mine\n"
          and _sync_git(fresh, "rev-parse", "--abbrev-ref", "@{upstream}")
          == "origin/main", vars(r))

    same = tmp / "same"
    same.mkdir()
    _sync_git(same, "init", "-q", "-b", "main")
    _sync_git(same, "remote", "add", "origin", str(origin))
    r = linked(same)
    check("ws-connect: ...also when the folder's branch with no commits has "
          "the remote's name (an unborn branch has no ref to clash with)",
          r.outcome is Outcome.UPDATED and r.pulled == 2
          and _sync_git(same, "rev-parse", "--abbrev-ref", "@{upstream}")
          == "origin/main", vars(r))

    # a custom fetch refspec: bare --track would name the branch 'main'
    # (from the remote's ref), not the 'vendor/main' it was told to check out
    vendored = tmp / "vendored"
    vendored.mkdir()
    _sync_git(vendored, "init", "-q", "-b", "vendor/main")
    _sync_git(vendored, "remote", "add", "origin", str(origin))
    _sync_git(vendored, "config", "remote.origin.fetch",
              "+refs/heads/*:refs/remotes/origin/vendor/*")
    r = linked(vendored)
    check("ws-connect: a custom fetch refspec checks out the branch it "
          "named and reports it brought down",
          r.outcome is Outcome.UPDATED and r.pulled == 2
          and _sync_git(vendored, "symbolic-ref", "--short", "HEAD")
          == "vendor/main"
          and _sync_git(vendored, "rev-parse", "--abbrev-ref", "@{upstream}")
          == "origin/vendor/main", vars(r))

    clash = tmp / "clash"
    clash.mkdir()
    (clash / "a.txt").write_text("my own a\n")
    _sync_git(clash, "init", "-q")
    _sync_git(clash, "remote", "add", "origin", str(origin))
    r = linked(clash)
    check("ws-connect: a file of the same name already there stops the "
          "checkout before it writes anything",
          r.outcome is Outcome.SKIPPED and "same names" in r.detail
          and workspace_sync.needs_attention(r)
          and (clash / "a.txt").read_text() == "my own a\n", vars(r))

    behind = tmp / "behind"
    _sync_git(tmp, "clone", "-q", str(origin), str(behind))
    _sync_git(behind, "reset", "-q", "--hard", "HEAD~1")
    _sync_git(behind, "branch", "--unset-upstream")
    r = workspace_sync.sync_all(run, [("w", "W", str(behind))])[0]
    check("ws-connect: a plain sync leaves a branch that tracks nothing "
          "alone", r.outcome is Outcome.SKIPPED
          and "does not track" in r.detail, vars(r))
    fetches = []

    def counting(argv, timeout=None):
        if "fetch" in argv:
            fetches.append(argv)
        return run(argv, timeout)

    r = workspace_sync.sync_all(counting, [("w", "W", str(behind))],
                                link=True)[0]
    check("ws-connect: a branch with commits is tied to the remote's branch "
          "of the same name, then fast-forwarded",
          r.outcome is Outcome.UPDATED and r.pulled == 1
          and _sync_git(behind, "rev-parse", "--abbrev-ref", "@{upstream}")
          == "origin/main", vars(r))
    check("ws-connect: ...with one fetch, not a second one in the sync",
          len(fetches) == 1, fetches)

    refused = tmp / "refused"
    refused.mkdir()
    _sync_git(refused, "init", "-q")

    def dubious(argv, timeout=None):
        if "rev-parse" in argv:
            return 128, ("fatal: detected dubious ownership in repository "
                         f"at '{refused}'")
        return run(argv, timeout)

    top, _common, why, linked_ok = workspace_sync.connection(
        dubious, str(refused))
    check("ws-connect: a repository git refuses to read says git's reason "
          "and offers no Connect (Connect cannot fix it)",
          linked_ok and "dubious ownership" in why
          and why != workspace_sync.NOT_A_REPO_TEXT, (top, why, linked_ok))
    _sync_git(behind, "switch", "-q", "-c", "feature")
    r = linked(behind)
    check("ws-connect: a branch the remote lacks is reported, never pushed",
          r.outcome is Outcome.SKIPPED and "no branch 'feature'" in r.detail
          and _sync_git(origin, "branch", "--list", "feature") == "",
          vars(r))
    empty = tmp / "empty.git"
    _sync_git(tmp, "init", "-q", "--bare", str(empty))
    blank = tmp / "blank"
    blank.mkdir()
    _sync_git(blank, "init", "-q")
    _sync_git(blank, "remote", "add", "origin", str(empty))
    r = linked(blank)
    check("ws-connect: an empty remote is reported",
          r.outcome is Outcome.SKIPPED and "empty" in r.detail, vars(r))
    shutil.rmtree(tmp, ignore_errors=True)


@outside_git()
def test_workspace_sync_connect():
    """The sidebar sync checks only the workspaces connected to a
    repository; the results window connects the others (Connect to repo)
    and syncs each one alone, replacing its row in place. The GitHub URL
    the stand-in dialog gives is rewritten to a local bare repo by the
    runner, so nothing reaches the network."""
    from PySide6.QtWidgets import QApplication, QDialog
    from app import workspace_sync
    from app.session_store import SessionStore
    from app.widgets import main_window as mw_mod
    from app.workspace_sync import Outcome
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)
    run = workspace_sync.sync_runner
    tmp, origin = _two_commit_origin("ai-hive-wsconn-")

    here = tmp / "here"
    _sync_git(tmp, "clone", "-q", str(origin), str(here))
    plain = tmp / "plain"
    plain.mkdir()
    (plain / "todo.md").write_text("x\n")
    norem = tmp / "norem"
    norem.mkdir()
    _sync_git(norem, "init", "-q")
    win = create_main_window(SessionStore(path=tmp / "session.json"))
    mgr = win.manager
    ws_here = mgr.create_workspace("Here", str(here))
    ws_plain = mgr.create_workspace("Plain", str(plain))
    ws_norem = mgr.create_workspace("Norem", str(norem))
    pump(50)
    url = "https://github.com/o/new.git"
    calls = []

    def runner(argv, timeout=None):
        argv = [str(origin) if a == url else a for a in argv]
        calls.append(argv)
        return run(argv, timeout)

    win.arm_workspace_sync(runner)
    win._repo_connect_runner = runner
    notices = []
    for ws in (ws_plain, ws_norem):
        page = win._pages[ws.id]
        page.show_sync_notice = (lambda *a, i=ws.id:
                                 notices.append((i,) + a))

    def wait():
        deadline = time.monotonic() + 30
        while ((win._workspace_sync_job is not None
                or win._connect_progress is not None
                or win._ws_sync_pending)
               and time.monotonic() < deadline):
            pump(30)
        pump(80)

    win.sync_all_workspaces()
    wait()
    box = win._workspace_sync_box
    fetched = [c for c in calls if "fetch" in c]
    check("ws-connect: the sidebar sync fetches only the connected folder; "
          "the others get no notice",
          len(fetched) == 1 and str(here) in fetched[0] and notices == [],
          (fetched, notices))
    check("ws-connect: ...and its window lists the others to connect",
          box is not None and box.isVisible()
          and ws_plain.id in box.connect_buttons
          and ws_norem.id in box.connect_buttons
          and "  Plain: Not a git repository yet." in box.plain_text()
          and ("  Norem: " + workspace_sync.NO_REMOTE_TEXT)
          in box.plain_text(),
          box.plain_text() if box is not None else None)

    answers = []

    class FakeDialog:
        def __init__(self, folder, url_="", parent=None):
            pass

        def exec(self):
            return (QDialog.DialogCode.Accepted if answers.pop(0)
                    else QDialog.DialogCode.Rejected)

        def url(self):
            return url

    real_dialog = mw_mod.ConnectRepoDialog
    mw_mod.ConnectRepoDialog = FakeDialog
    try:
        answers[:] = [False]
        box.connect_buttons[ws_norem.id].click()
        pump(50)
        btn = box.connect_buttons[ws_norem.id]
        check("ws-connect: a Connect the user cancels leaves the row as it "
              "was", btn.isEnabled() and btn.text() == "Connect"
              and not win._connect_then_sync)

        answers[:] = [True]
        box.connect_buttons[ws_plain.id].click()
        btn = box.connect_buttons[ws_plain.id]
        connecting = (not btn.isEnabled(), btn.text())
        wait()
    finally:
        mw_mod.ConnectRepoDialog = real_dialog
    got = {r.ids[0]: r for r in box.results()}
    plain_res = got.get(ws_plain.id)
    check("ws-connect: the row says Connecting while it connects",
          connecting == (True, "Connecting\u2026"), connecting)
    check("ws-connect: Connect adds the remote, then syncs that folder "
          "alone and brings its code down",
          plain_res is not None and plain_res.outcome is Outcome.UPDATED
          and (plain / "a.txt").read_text() == "a\n"
          and (plain / "todo.md").read_text() == "x\n"
          and _sync_git(plain, "rev-parse", "--abbrev-ref", "@{upstream}")
          == "origin/main",
          vars(plain_res) if plain_res is not None else box.plain_text())
    check("ws-connect: ...the result replaces its row in the same window, "
          "the others stay",
          win._workspace_sync_box is box and ws_plain.id
          not in box.connect_buttons and ws_norem.id in box.connect_buttons
          and got.get(ws_here.id) is not None
          and "Updated (1)" in box.plain_text()
          and "  Norem: " in box.plain_text()
          and "  Plain: Not a git" not in box.plain_text()
          and win._last_workspace_sync == box.results(), box.plain_text())
    check("ws-connect: ...and the workspace's notice says what it pulled",
          any(n[0] == ws_plain.id and n[1] == "ok" for n in notices),
          notices)
    box.close()
    pump(20)
    win.close()
    win.deleteLater()
    pump(20)
    shutil.rmtree(tmp, ignore_errors=True)


def test_workspace_sync_keeps_ignored_files_and_branch():
    """A sync never replaces an ignored file the incoming commits start
    tracking, and names the file that blocked it: git's default merge and
    checkout replace it silently (a global `.vscode/` ignore, then a repo
    that commits .vscode/settings.json). A sync only moves the branch it
    read: a switch during the fetch skips it, and a switch it could not stop
    is reported as what it moved. Real git against temp repos."""
    from app import workspace_sync
    from app.workspace_sync import Outcome

    run = workspace_sync.sync_runner
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-wsign-"))
    seed = tmp / "seed"
    seed.mkdir()
    _sync_git(seed, "init", "-q", "-b", "main")
    (seed / "a.txt").write_text("a\n")
    _sync_git(seed, "add", ".")
    _sync_git(seed, "commit", "-q", "-m", "init")
    origin = tmp / "origin.git"
    _sync_git(tmp, "clone", "-q", "--bare", str(seed), str(origin))
    here, other = tmp / "here", tmp / "other"
    _sync_git(tmp, "clone", "-q", str(origin), str(here))
    _sync_git(tmp, "clone", "-q", str(origin), str(other))

    def one(folder, runner=run, link=False):
        return workspace_sync.sync_all(runner, [("w", "W", str(folder))],
                                       link=link)[0]

    def head(repo, ref="HEAD"):
        return _sync_git(repo, "rev-parse", ref)

    # --- an ignored local file the new commits start tracking ---------------
    with open(here / ".git" / "info" / "exclude", "a") as fh:
        fh.write(".vscode/\n")
    (here / ".vscode").mkdir()
    (here / ".vscode" / "settings.json").write_text("mine\n")
    (other / ".vscode").mkdir()
    (other / ".vscode" / "settings.json").write_text("theirs\n")
    _sync_git(other, "add", "-f", ".vscode/settings.json")
    _sync_git(other, "commit", "-q", "-m", "editor settings")
    _sync_git(other, "push", "-q", "origin", "main")
    before = head(here)
    r = one(here)
    check("ws-ignored: a pull that would replace an ignored file is skipped, "
          "naming the file",
          r.outcome is Outcome.SKIPPED and head(here) == before
          and ".vscode/settings.json" in r.detail
          and "ignores" in r.detail and "Move them aside" in r.detail
          and workspace_sync.needs_attention(r), vars(r))
    check("ws-ignored: ...and the ignored file is unchanged",
          (here / ".vscode" / "settings.json").read_text() == "mine\n")
    os.remove(here / ".vscode" / "settings.json")
    r = one(here)
    check("ws-ignored: once it is moved aside the pull goes through",
          r.outcome is Outcome.UPDATED
          and (here / ".vscode" / "settings.json").read_text()
          == "theirs\n", vars(r))

    fresh = tmp / "fresh"
    fresh.mkdir()
    _sync_git(fresh, "init", "-q", "-b", "main")
    _sync_git(fresh, "remote", "add", "origin", str(origin))
    with open(fresh / ".git" / "info" / "exclude", "a") as fh:
        fh.write(".vscode/\n")
    (fresh / ".vscode").mkdir()
    (fresh / ".vscode" / "settings.json").write_text("mine\n")
    r = one(fresh, link=True)
    check("ws-ignored: the first checkout of a connected folder never "
          "replaces an ignored file, and names it",
          r.outcome is Outcome.SKIPPED and "same names" in r.detail
          and ".vscode/settings.json" in r.detail
          and (fresh / ".vscode" / "settings.json").read_text() == "mine\n",
          vars(r))

    # one refusal can name both kinds, each with its own advice, and a
    # directory the commits replace while it holds untracked files counts
    both = ("error: Your local changes to the following files would be "
            "overwritten by merge:\n\tsrc/app.py\nPlease commit your changes "
            "or stash them before you merge.\nerror: The following untracked "
            "working tree files would be overwritten by merge:\n\t.env\n"
            "Please move or remove them before you merge.\nAborting")
    text = workspace_sync._overwrite_text(both, "GitHub has 1 commit")
    check("ws-ignored: tracked changes and untracked files in one refusal "
          "each get their own advice",
          "local changes here (for example src/app.py)" in text
          and "not track or ignores (for example .env)" in text
          and "move the other files aside" in text, text)
    gone = ("error: Updating the following directories would lose untracked "
            "files in them:\n\tcache\n\nAborting")
    text = workspace_sync._overwrite_text(gone, "GitHub has 1 commit")
    check("ws-ignored: a directory that would lose untracked files is named",
          "(for example cache)" in text and "Move them aside" in text, text)
    odd = ("error: The following untracked working tree files would be "
           "overwritten by merge:\n\tlocal changes would be overwritten.txt\n"
           "Please move or remove them before you merge.\nAborting")
    text = workspace_sync._overwrite_text(odd, "GitHub has 1 commit")
    check("ws-ignored: a file NAMED like git's header is still a path",
          "(for example local changes would be overwritten.txt)" in text
          and "Move them aside" in text, text)
    spaced = ("error: The following untracked working tree files would be "
              "overwritten by merge:\n\t settings.json\nAborting")
    text = workspace_sync._overwrite_text(spaced, "GitHub has 1 commit")
    check("ws-ignored: a name with a leading space keeps it, quoted",
          '(for example " settings.json")' in text, text)

    # a tag named like the branch: `symbolic-ref --short` says heads/main
    tagged = tmp / "tagged.git"
    _sync_git(tmp, "clone", "-q", "--bare", str(origin), str(tagged))
    _sync_git(tagged, "tag", "main", "HEAD")
    fresh2 = tmp / "fresh2"
    fresh2.mkdir()
    _sync_git(fresh2, "init", "-q", "-b", "main")
    _sync_git(fresh2, "remote", "add", "origin", str(tagged))
    r = one(fresh2, link=True)
    check("ws-ignored: a remote with a tag named like its branch still "
          "connects as a plain checkout of that branch",
          r.outcome is Outcome.UPDATED and "Brought down 'main'" in r.detail,
          vars(r))

    # --- a branch switch during the sync ------------------------------------
    _sync_git(here, "reset", "-q", "--hard", "HEAD~1")
    _sync_git(here, "branch", "-q", "side")       # same commit as main
    start = head(here)

    def switching(on):
        def runner(argv, timeout=None):
            if on in argv and "checkout" not in argv:
                if on == "merge":
                    _sync_git(here, "checkout", "-q", "side")
                    return run(argv, timeout)
                rc, out = run(argv, timeout)
                _sync_git(here, "checkout", "-q", "side")
                return rc, out
            return run(argv, timeout)
        return runner

    r = one(here, switching("fetch"))
    check("ws-switch: a switch to another branch during the fetch skips the "
          "sync, saying so",
          r.outcome is Outcome.SKIPPED and "switched to 'side'" in r.detail
          and r.branch == "main", vars(r))
    check("ws-switch: ...with GitHub's commits counted, so a launch sync "
          "still tells the user (needs_attention)",
          r.behind == 1 and workspace_sync.needs_attention(r), vars(r))
    check("ws-switch: ...and neither branch moved",
          head(here, "refs/heads/main") == start
          and head(here, "refs/heads/side") == start)

    # main up to date, the switch goes to a branch that is behind: the
    # answer must not be main's "up to date"
    _sync_git(here, "checkout", "-q", "main")
    _sync_git(here, "merge", "-q", "--ff-only", "origin/main")
    r = one(here, switching("fetch"))
    check("ws-switch: a switch during the fetch is never answered with the "
          "left branch's up to date",
          r.outcome is Outcome.SKIPPED and "switched to 'side'" in r.detail,
          vars(r))
    _sync_git(here, "checkout", "-q", "main")
    _sync_git(here, "reset", "-q", "--hard", start)
    r = one(here, switching("merge"))
    check("ws-switch: a switch the check could not stop is never reported "
          "as a pull into the branch read: it says that one did not move "
          "and where the folder is now",
          r.outcome is Outcome.FAILED and "now on 'side'" in r.detail
          and "'main' did not move" in r.detail
          and head(here, "refs/heads/main") == start
          and head(here, "refs/heads/side") == head(here, "origin/main"),
          vars(r))
    _sync_git(here, "checkout", "-q", "main")

    def committing(argv, timeout=None):
        rc, out = run(argv, timeout)
        if "merge" in argv and rc == 0:     # a post-merge hook, say
            _sync_git(here, "commit", "-q", "--allow-empty", "-m", "hook")
        return rc, out
    _sync_git(here, "branch", "-q", "-f", "side", "main")
    r = one(here, committing)
    check("ws-switch: a commit landing on the branch right after the merge "
          "is reported as where the branch is, not as 'did not move'",
          r.outcome is Outcome.FAILED and "'main' changed" in r.detail
          and "did not move" not in r.detail
          and head(here)[:7] in r.detail, vars(r))
    _sync_git(here, "reset", "-q", "--hard", start)
    r = one(here)
    check("ws-switch: back on its branch, the sync pulls as usual",
          r.outcome is Outcome.UPDATED
          and head(here) == head(here, "origin/main"), vars(r))
    shutil.rmtree(tmp, ignore_errors=True)


def test_workspace_sync_results_dialog():
    """The window a clicked sync opens (app/widgets/sync_results.py): the
    results sorted into sections worst first, each its own color, so the
    folder that needs the user does not hide among the ones that are
    fine."""
    from PySide6.QtWidgets import QApplication, QFrame, QLabel
    from app import ui_theme, workspace_sync
    from app.ui_theme import Palette
    from app.widgets import sync_results
    from app.widgets.sync_results import SyncResultsDialog
    from app.workspace_sync import Outcome, Result

    app = QApplication.instance() or QApplication([])

    def res(name, outcome, detail, **kw):
        return Result(folder=f"C:/code/{name}", outcome=outcome,
                      detail=detail, names=[name], **kw)

    results = [
        res("Proverbs", Outcome.SKIPPED,
            "The branch 'fix/gap' does not track a branch on GitHub.",
            branch="fix/gap"),
        res("Chess", Outcome.UP_TO_DATE, "Up to date."),
        res("Hive", Outcome.UPDATED, "Pulled 3 commits into 'main'.",
            branch="main"),
        res("Lift", Outcome.SKIPPED, "GitHub has 2 commits, but they "
            "change files with local changes here.", behind=2),
        res("CV", Outcome.UP_TO_DATE,
            "Up to date. 1 commit on 'main' not pushed yet.", ahead=1,
            branch="main"),
        res("Scraper", Outcome.FAILED, "Fetching from origin failed."),
        res("Rent", Outcome.UP_TO_DATE, "Up to date."),
    ]
    groups = sync_results.group(results)
    check("ws-sync dialog: results sort into attention (failed, or GitHub "
          "commits it could not take), updated, not synced, up to date",
          [[r.names[0] for r in groups[k]] for k, _h, _g
           in sync_results.SECTIONS]
          == [["Lift", "Scraper"], ["Hive"], [], ["Proverbs"],
              ["Chess", "CV", "Rent"]], groups)
    text = sync_results.plain_text(results)
    check("ws-sync dialog: the report text leads with what needs the user, "
          "its counts are the sections' own, worst section first",
          text.startswith("2 workspaces need your attention\n2 need "
                          "attention, 1 updated, 1 not synced, 3 up to "
                          "date\n")
          and text.index("Needs attention (2)") < text.index("Updated (1)")
          < text.index("Not synced (1)") < text.index("Up to date (3)")
          and "  Lift: GitHub has 2 commits" in text, text)
    check("ws-sync dialog: one folder to fix says so in the singular, none "
          "says the sync finished",
          sync_results.headline(sync_results.group(results[:4]))
          == "1 workspace needs your attention"
          and sync_results.headline(sync_results.group(results[:3]))
          == "Sync finished"
          and sync_results.headline(None)
          == "The sync stopped unexpectedly.")

    # sync_folder records what the folder has that GitHub lacks: the dialog
    # tells a plain up-to-date folder from one with news by that, never by
    # the wording of its reason
    def fake(args, _timeout):
        sub = args[3]       # git -C <folder> <subcommand>
        if sub == "symbolic-ref":     # sync_folder reads the full ref
            return 0, "refs/heads/main\n"
        if sub == "config":
            return 0, "origin\n"
        if sub == "rev-parse" and "--abbrev-ref" in args:
            return 0, "origin/main\n"
        if sub == "rev-parse":
            return 0, "a" * 40 + "\n" + "b" * 40 + "\n"
        if sub == "rev-list":
            return 0, "2\t0\n"
        return 0, ""
    got = workspace_sync.sync_folder(fake, "C:/code/x")
    check("ws-sync dialog: sync_folder keeps the commits GitHub lacks on the "
          "result", got.outcome is Outcome.UP_TO_DATE and got.ahead == 2
          and got.behind == 0, vars(got))

    box = SyncResultsDialog(results)
    box.show()
    app.processEvents()
    rows = box.findChildren(QFrame, "SyncRow")
    names = box.findChildren(QLabel, "SyncNames")
    row_names = [r.findChild(QLabel, "SyncRowName").text() for r in rows]
    check("ws-sync dialog: one row per folder with news, plain up-to-date "
          "folders share one line of names",
          row_names == ["Lift", "Scraper", "Hive", "Proverbs", "CV"]
          and len(names) == 1 and "Chess" in names[0].text()
          and "Rent" in names[0].text()
          and rows[0].toolTip() == "C:/code/Lift",
          (row_names, [n.text() for n in names]))
    titles = box.findChildren(QLabel, "SyncSectionTitle")
    qss = ui_theme.build_qss()
    check("ws-sync dialog: each section's color comes from the app QSS by "
          "its section property (so a skin change recolors it), attention "
          "red and updated green",
          [t.property("section") for t in titles]
          == ["attention", "updated", "skipped", "current"]
          and not box.connect_buttons
          and titles[0].text().startswith("NEEDS ATTENTION")
          and (f'QLabel#SyncSectionTitle[section="attention"] {{ color: '
               f'{Palette.RED}; }}') in qss
          and (f'QLabel#SyncSectionTitle[section="updated"] {{ color: '
               f'{Palette.GREEN}; }}') in qss
          and not any(w.styleSheet() for w in box.findChildren(QLabel)),
          [(t.text(), t.property("section")) for t in titles])
    check("ws-sync dialog: the window fits its list on show but can still "
          "be made smaller", box._scroll.minimumHeight() < 100
          and box._scroll.height() > 100,
          (box._scroll.minimumHeight(), box._scroll.height()))
    detail = rows[3].findChildren(QLabel, "SyncRowDetail")[0].text()
    check("ws-sync dialog: the result's branch is set apart in the console "
          "font", "monospace" in detail and ">fix/gap<" in detail
          and "'fix/gap'" not in detail, detail)
    box.copy_btn.click()
    check("ws-sync dialog: Copy puts the report on the clipboard",
          QApplication.clipboard().text() == text
          and box.copy_btn.text() == "Copied")
    visible = [w.text() for w in box.findChildren(QLabel)] + [text]
    check("ws-sync dialog: no em dash in anything it shows",
          not any("\u2014" in t for t in visible))
    box.close()
    app.processEvents()

    odd = res("<b>Tools</b>", Outcome.SKIPPED,
              "The branch 'mario's-fix' does not track a branch on GitHub.",
              branch="mario's-fix")
    html_out = sync_results.detail_html(odd)
    check("ws-sync dialog: a branch with an apostrophe is matched whole, "
          "the rest escaped",
          ">mario&#x27;s-fix</span> does not track" in html_out
          and html_out.startswith("The branch <span"), html_out)
    weird = SyncResultsDialog([odd])
    weird.show()
    app.processEvents()
    name = weird.findChild(QLabel, "SyncRowName")
    check("ws-sync dialog: a workspace name that looks like HTML shows as "
          "typed", name.text() == "<b>Tools</b>"
          and name.textFormat().name == "PlainText")
    weird.close()
    app.processEvents()

    # folders with no repository: their own section, a Connect each
    lone = [res("Notes", Outcome.NOT_CONNECTED,
                workspace_sync.NOT_A_REPO_TEXT, ids=["n1", "n2"]),
            res("Draft", Outcome.NOT_CONNECTED,
                workspace_sync.NO_REMOTE_TEXT, ids=["d1"])]
    lone[0].names = ["Notes", "Notes 2"]
    check("ws-sync dialog: with nothing connected the headline says so",
          sync_results.headline(sync_results.group(lone))
          == "No workspace is connected to GitHub yet"
          and sync_results.headline(sync_results.group(lone + results[1:3]))
          == "Sync finished")
    conn = SyncResultsDialog(lone + [results[2]])
    conn.show()
    app.processEvents()
    asked = []
    conn.connectRequested.connect(asked.append)
    btn = conn.connect_buttons.get("n1")
    sections = [t.property("section")
                for t in conn.findChildren(QLabel, "SyncSectionTitle")]
    check("ws-sync dialog: not connected folders get their own section, "
          "after updated, with a Connect button per folder",
          sections == ["updated", "unconnected"]
          and btn is not None and btn is conn.connect_buttons.get("n2")
          and btn.text() == "Connect" and btn.isEnabled()
          and conn.connect_buttons.get("d1") not in (None, btn)
          and "Not connected (2)" in conn.plain_text()
          and ('QLabel#SyncSectionTitle[section="unconnected"]' in qss),
          sections)
    btn.click()
    check("ws-sync dialog: Connect asks for every workspace on that folder",
          asked == [["n1", "n2"]], asked)
    conn.set_row_busy(["n2"], "Connecting\u2026")
    busy_btn = conn.connect_buttons["n1"]
    check("ws-sync dialog: a row connecting is greyed and says so",
          not busy_btn.isEnabled() and busy_btn.text() == "Connecting\u2026")
    conn.replace_results([res("Draft", Outcome.UPDATED,
                              "Brought down 'main' from GitHub (2 commits).",
                              ids=["d1"], branch="main")])
    app.processEvents()
    rows = conn.findChildren(QFrame, "SyncRow")
    still = conn.connect_buttons.get("n1")
    check("ws-sync dialog: a folder's new result replaces its row in "
          "place, and another row still connecting keeps saying so",
          [r.names[0] for r in conn.results()] == ["Notes", "Draft", "Hive"]
          and conn.results()[1].outcome is Outcome.UPDATED
          and "d1" not in conn.connect_buttons
          and still is not None and not still.isEnabled()
          and still.text() == "Connecting\u2026"
          and "Updated (2)" in conn.plain_text()
          and len([r for r in rows if r.isVisible()]) == 3,
          conn.plain_text())
    conn.set_row_busy(["n1"], "")
    check("ws-sync dialog: ...and gets its button back when that ends",
          still.isEnabled() and still.text() == "Connect")
    conn.close()
    app.processEvents()

    stopped = SyncResultsDialog(None)
    stopped.show()
    app.processEvents()
    check("ws-sync dialog: a sync that stopped says so and lists nothing",
          stopped.headline_label.text() == "The sync stopped unexpectedly."
          and not stopped.findChildren(QFrame, "SyncRow"))
    stopped.close()
    app.processEvents()
