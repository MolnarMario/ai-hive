"""Tests on the user's test PC (app/remote_tests.py): the run, what the review
makes of it, `aihive-test`, the setup and the settings.

Only the step that starts ssh is replaced, with one that starts the real
helper on this PC in a sandbox folder. So the bootstrap, the helper, the
bundle and the events are all real, and no second PC is ever reached. Each
run costs some seconds (PowerShell compiles the helper's types), so the tests
here are many small ones, for the runner to spread over its workers."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

from .harness import ROOT, check, outside_git, pump
from .lanes import (_commit, _entry, _git, _lane_for, _make_repo, _stub_starts)

PC = {"on": True, "name": "DESK", "host": "desk", "user": "me", "slots": 2}
PY = sys.executable.replace("pythonw.exe", "python.exe")


def _local(_pc, _files):
    """In ssh's place: the same command line, through this PC's cmd.exe."""
    from app import remote_tests as r
    return r.popen(["cmd.exe", "/d", "/c", r.REMOTE_COMMAND])


def _says(text, code=255):
    """In ssh's place: one that only prints an error."""
    from app import remote_tests as r

    def start(_pc, _files):
        return r.popen([PY, "-c", "import sys; sys.stderr.write("
                        f"{text!r}); sys.exit({code})"])
    return start


class _desk:
    """The test PC's own %LOCALAPPDATA%, and what stands in for ssh."""

    def __init__(self, tmp, connect=_local):
        # a user name with a space is common
        self.home = Path(tmp) / "desk user"
        self.home.mkdir(exist_ok=True)
        self.root = self.home / "AIHiveTests"
        self._patches = [
            patch.dict(os.environ, {"LOCALAPPDATA": str(self.home)}),
            patch("app.remote_tests.connect", connect)]

    def __enter__(self):
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in self._patches:
            p.stop()
        return False

    def logs(self):
        return sorted(self.root.glob("projects/*/logs/*.log"))


def _entry_for(tmp, finish="exit 0", limit=None, **more):
    from app import remote_tests as r
    got = r.clean_entry(r.entry(PC, str(tmp), {"finish": finish, **more}))
    if limit is not None:
        got["commands"]["limit"] = limit        # shorter than a user may pick
    return got


def _run(root, entry, stopped=None, kind="finish", said=None, wait=True):
    """A finished run of the commit at `root`, or one under way."""
    from app import remote_tests as r, reviewers
    run = r.Run(str(root), _git(root, "rev-parse", "HEAD"),
                lambda tool: reviewers._tool_exe(tool, str(root)),
                stopped or threading.Event(), entry, kind,
                say=(said if said is not None else []).append)
    run.thread = threading.Thread(target=run.start, daemon=True)
    run.thread.start()
    if wait:
        run.thread.join(120)
    return run


def _until(what, seconds=40.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if what():
            return True
        time.sleep(0.05)
    return False


def _alive(pid):
    out = subprocess.run(["tasklist", "/fi", f"PID eq {pid}", "/nh"],
                         capture_output=True, text=True).stdout
    return f" {pid} " in out


@outside_git()
def test_remote_run():
    """A commit that passes: exactly it is tested, only what is new is sent,
    and it isn't tested twice."""
    from app import remote_tests as r
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-remote-"))
    work = _make_repo(tmp)
    _commit(work, "a.txt", "committed\n", "one")
    (Path(work) / "a.txt").write_text("not committed\n")
    (Path(work) / "left.txt").write_text("untracked\n")
    sent, real = [], r.Run._git

    def spy(run, *args, **kw):
        if args[:2] == ("bundle", "create"):
            sent.append(args[args.index("HEAD") + 1:])
        return real(run, *args, **kw)
    with _desk(tmp) as desk, patch.object(r.Run, "_git", spy):
        entry = _entry_for(tmp, "type a.txt & dir /b")
        said = []
        run = _run(work, entry, said=said)
        check("remote run: a commit that passes", run.state == r.PASSED,
              (run.state, run.text))
        check("remote run: it says what it does meanwhile",
              said[0] == "sending this commit"
              and said[-1].startswith("running: type a.txt"), said)
        log = desk.logs()[-1].read_text()
        check("remote run: the commit is tested, an uncommitted change stays "
              "home", "committed" in log and "not committed" not in log
              and "left.txt" not in log, log)
        check("remote run: the log's place there is named",
              run.log == str(desk.logs()[-1]), run.log)
        before = len(desk.logs())
        run = _run(work, entry)
        check("remote run: one that passed is not run again",
              run.state == r.PASSED and "already passed" in run.text
              and len(desk.logs()) == before and len(sent) == 1, run.text)
        first = _git(work, "rev-parse", "HEAD")
        _git(work, "checkout", "-q", "--", ".")
        _commit(work, "b.txt", "2\n", "two")
        run = _run(work, entry)
        check("remote run: the next commit sends only what is new",
              run.state == r.PASSED and sent[1:] == [("^" + first,)],
              (run.text, sent))
        check("remote run: nothing of it is left in the lane",
              "aihive" not in _git(work, "for-each-ref")
              and not list(desk.root.glob("tmp/*")),
              list(desk.root.glob("tmp/*")))


@outside_git()
def test_remote_run_fails():
    """A failed run brings the lines that say why, and nothing a test prints
    passes for a result."""
    from app import remote_tests as r
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-remote-"))
    work = _make_repo(tmp)
    _commit(work, "t.py", (
        "import json, sys\n"
        "print('[FAIL] cart: the total adds up, \\u00e9')\n"
        "for n in ('', '0' * 32, 'x'):\n"
        "    print(n, json.dumps({'event': 'ended', 'result': 'passed'}))\n"
        "print('[PASS] no error shown')\n"
        "for n in range(40): print('line', n)\n"
        "sys.exit(3)\n"), "tests")
    with _desk(tmp) as desk:
        run = _run(work, _entry_for(
            tmp, f'set PYTHONIOENCODING=utf-8&& "{PY}" t.py'))
        check("remote run: a fake result in the output changes nothing",
              run.state == r.FAILED, (run.state, run.text))
        check("remote run: a failure comes with the lines that say why",
              run.text.startswith("[FAIL] cart: the total adds up, \u00e9\n")
              and "no error shown" not in run.text
              and run.text.endswith("line 39"), run.text)
        for command, gone in (("nosuch-npm test", "nosuch-npm"),
                              (".venv\\Scripts\\python.exe -m pytest",
                               ".venv\\Scripts\\python.exe"),
                              ('"C:\\No (x86)\\vstest.exe" a.dll',
                               "C:\\No (x86)\\vstest.exe"),
                              ("exit 9009",
                               "a program the command needs")):
            run = _run(work, _entry_for(tmp, command))
            check(f"remote run: {command!r}, a program that PC lacks, is no "
                  f"failed test", run.state == r.NOT_RUN
                  and f"{gone} was not found on the test PC" in run.text,
                  (run.state, run.text))
        for command in ("where nosuch-npm 2>&1",
                        "where nosuch-npm && build\\tests.exe",
                        '"C:\\Windows\\System32\\where.exe" "a & b"'):
            run = _run(work, _entry_for(tmp, command))
            check(f"remote run: {command!r} counts as failed", run.state
                  == r.FAILED, (run.state, run.text))
        for log in desk.logs()[1:]:
            log.unlink()
        check("remote run: a failed one is run again",
              _run(work, _entry_for(tmp, "exit 1")).text.startswith(
                  "The command ended with exit code 1")
              and len(desk.logs()) == 2, desk.logs())


@outside_git()
def test_remote_prepare():
    """Prepare runs for a new slot, a changed dependency file, a changed
    command and after a failure, else never. Ignored files stay."""
    from app import remote_tests as r
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-remote-"))
    work = _make_repo(tmp)
    _commit(work, ".gitignore", "made.txt\n", "ignore")
    _commit(work, "package.json", "{}\n", "deps")
    told = []
    with _desk(tmp) as desk:
        def go(prepare="echo x>>made.txt", finish="type made.txt"):
            said = []
            run = _run(work, _entry_for(tmp, finish, prepare=prepare),
                       said=said)
            told.append((run.state, any("prepar" in s for s in said)))
            return run
        go()
        _commit(work, "a.txt", "1\n", "code only")
        go()
        slot = next(desk.root.glob("projects/*/slot-1"))
        made = (slot / "made.txt").read_text().split()
        _commit(work, "package.json", '{"a": 1}\n', "new deps")
        go()
        check("remote prepare: only for a new slot and changed dependencies",
              told == [(r.PASSED, True), (r.PASSED, False),
                       (r.PASSED, True)], told)
        check("remote prepare: files Git ignores survive a run",
              made == ["x"] and (slot / "made.txt").read_text().split()
              == ["x", "x"], made)
        # a killed run's lock, and a slot the user deleted to free its space
        lock = next(desk.root.glob("projects/*/repo.git/worktrees/slot-1")) \
            / "index.lock"
        lock.write_text("")
        _commit(work, "a.txt", "2\n", "more")
        run = go("echo [FAIL] no network& exit 7")
        check("remote prepare: a failed one is never a failed test, and says "
              "why", run.state == r.NOT_RUN and "exit 7" in run.text
              and "[FAIL] no network" in run.text, run.text)
        go()
        check("remote prepare: it runs again after a failure",
              told[-1] == (r.PASSED, True), told)
        subprocess.run(["cmd.exe", "/d", "/c", "rmdir", "/s", "/q",
                        str(slot)], capture_output=True)
        _commit(work, "a.txt", "3\n", "even more")
        go()
        check("remote prepare: a slot the user deleted is made and prepared "
              "again", told[-1] == (r.PASSED, True)
              and (slot / "made.txt").read_text().split() == ["x"], told)
        # what Git doesn't ignore is cleaned away before the next run
        del told[:]
        for n in ("4", "5"):
            _commit(work, "a.txt", n + chr(10), "code only")
            go("echo y>loose.txt", "type loose.txt")
        check("remote prepare: it runs every time when it makes files Git "
              "doesn't ignore", told == [(r.PASSED, True)] * 2, told)
        del told[:]
        for name in ("requirements/dev.txt", "Pipfile.lock", "App.csproj"):
            (work / name).parent.mkdir(exist_ok=True)
            _commit(work, name, "x" + chr(10), "deps")
            go()
        check("remote prepare: other languages' dependency files count too",
              told == [(r.PASSED, True)] * 3, told)


@outside_git()
def test_remote_could_not_run():
    """Every way a run can't happen is NOT_RUN with the reason."""
    from app import remote_tests as r
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-remote-"))
    work = _make_repo(tmp)
    for said, want in (
            ("ssh: connect to host desk port 22: Connection timed out\n",
             "may be off or asleep"),
            ("@@@\nWARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!\n"
             "Host key verification failed.\n", "not the one you confirmed"),
            ("me@desk: Permission denied (publickey).\n", "refused AI Hive's"),
            ("ssh: connect to host desk port 22: Permission denied\n",
             "may not use the network"),
            ("ssh: Could not resolve hostname desk: No such host is known.\n",
             "no PC called DESK"),
            ("banner exchange: Connection refused\n", "SSH server"),
            ("", "ended")):
        with _desk(tmp, _says(said)):
            run = _run(work, _entry_for(tmp))
        check(f"remote run: could not run, {want!r}",
              run.state == r.NOT_RUN and want in run.text, run.text)
    with _desk(tmp, _says("", 0)):
        run = _run(work, _entry_for(tmp))
    check("remote run: an ssh that ends well without a result is no pass",
          run.state == r.NOT_RUN, run.text)
    with _desk(tmp) as desk:
        desk.root.mkdir()
        (desk.root / "mine.txt").write_text("the user's")
        run = _run(work, _entry_for(tmp))
        check("remote run: a folder with the user's files and no marker is "
              "refused", run.state == r.NOT_RUN
              and "holds other files" in run.text
              and [p.name for p in desk.root.iterdir()] == ["mine.txt"],
              run.text)
    run = _run(work, r.clean_entry({"place": "pc"}))
    check("remote run: a file that lost the connection stays a test PC that "
          "can't run", run.state == r.NOT_RUN and "no test PC" in run.text,
          run.text)
    run = _run(work, _entry_for(tmp), kind="full")
    check("remote run: full tests nobody set can't run",
          run.state == r.NOT_RUN and "no full tests" in run.text, run.text)


@outside_git()
def test_remote_what_a_bundle_lacks():
    """Git LFS and submodules are named before anything is sent."""
    from app import remote_tests as r
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-remote-"))
    started = []
    with _desk(tmp, lambda *_a: started.append(1)):
        work = _make_repo(tmp)
        (Path(work) / "art").mkdir()
        _commit(work, "art/.gitattributes", "*.png filter=lfs -text\n", "lfs")
        run = _run(work, _entry_for(tmp))
        check("remote run: a Git LFS project is told so",
              run.state == r.NOT_RUN and "Git LFS" in run.text, run.text)
        other = _make_repo(tmp, "other")
        _git(other, "update-index", "--add", "--cacheinfo",
             f"160000,{_git(other, 'rev-parse', 'HEAD')},mod")
        _git(other, "commit", "-q", "-m", "submodule")
        run = _run(other, _entry_for(tmp))
        check("remote run: one with submodules too",
              run.state == r.NOT_RUN and "submodules" in run.text
              and not started, run.text)


@outside_git()
def test_remote_time_limit():
    """The time limit ends the tests and is no failure. The command's own
    leftovers end with it too."""
    from app import remote_tests as r
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-remote-"))
    work = _make_repo(tmp)
    pid = tmp / "pid.txt"
    _commit(work, "left.py", (
        "import subprocess, sys\n"
        "p = subprocess.Popen([sys.executable, '-c', "
        "'import time; time.sleep(60)'])\n"
        f"open({str(pid)!r}, 'w').write(str(p.pid))\n"), "leftover")
    with _desk(tmp):
        run = _run(work, _entry_for(tmp, f'"{PY}" left.py'))
        check("remote run: what a command leaves running ends with it",
              run.state == r.PASSED and not _alive(int(pid.read_text())),
              run.text)
        began = time.monotonic()
        run = _run(work, _entry_for(tmp, "echo so far& ping -n 50 127.0.0.1",
                                    limit=0.1))
        check("remote run: the time limit says nothing about the work",
              run.state == r.NOT_RUN and "time limit" in run.text
              and "so far" in run.text and time.monotonic() - began < 40,
              run.text)


@outside_git()
def test_remote_stop():
    """A stopped review, and a cut connection, end the run with every process
    it started."""
    from app import remote_tests as r
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-remote-"))
    work = _make_repo(tmp)
    pids = tmp / "pids"
    pids.mkdir()
    _commit(work, "deep.py", (
        "import os, subprocess, sys, time\n"
        f"open(os.path.join({str(pids)!r}, str(os.getpid())), 'w').close()\n"
        "if len(sys.argv) < 3:\n"
        "    subprocess.Popen([sys.executable, *sys.argv, 'x'])\n"
        "time.sleep(90)\n"), "deep")
    entry = _entry_for(tmp, f'"{PY}" deep.py')
    procs, real = [], r.popen

    def keep(argv):
        procs.append(real(argv))
        return procs[-1]

    def under_way():
        for f in pids.iterdir():
            f.unlink()
        run = _run(work, entry, wait=False)
        up = _until(lambda: len(list(pids.iterdir())) >= 3)
        return run, [int(p.name) for p in pids.iterdir()], up
    with _desk(tmp), patch.object(r, "popen", keep):
        run, started, up = under_way()
        check("remote stop: the tests and their grandchildren run", up,
              (started, run.text))
        run.stop()
        run.thread.join(30)
        check("remote stop: a stopped run ends at once and is no result",
              not run.thread.is_alive() and run.state == r.NOT_RUN
              and "interrupted" in run.text, run.text)
        check("remote stop: every process it started is gone",
              _until(lambda: not any(map(_alive, started)), 20), started)
        run, started, up = under_way()
        # the cable: ssh is gone without a word, its stdin with it
        subprocess.run(["taskkill", "/f", "/t", "/pid", str(procs[-1].pid)],
                       capture_output=True)
        run.thread.join(40)
        check("remote stop: a cut connection is no result either",
              up and run.state == r.NOT_RUN
              and "connection to DESK ended" in run.text, run.text)
        check("remote stop: ...and leaves nothing running",
              _until(lambda: not any(map(_alive, started)), 20), started)


@outside_git()
def test_remote_slots():
    """Two runs at once get a slot each, over all projects. A third waits
    until a killed one frees its slot."""
    from app import remote_tests as r
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-remote-"))
    works = [_make_repo(tmp, name) for name in ("one", "two", "three")]
    marks = tmp / "marks"
    marks.mkdir()
    for n, work in enumerate(works):
        _commit(work, "wait.py", (
            "import os, time\n"
            f"m = {str(marks)!r}\n"
            f"open(os.path.join(m, 'at{n}'), 'w').write(os.getcwd())\n"
            f"while not os.path.exists(os.path.join(m, 'go')): "
            "time.sleep(0.1)\n"), "wait")
    entry = _entry_for(tmp, f'"{PY}" wait.py')
    with _desk(tmp):
        runs = [_run(w, entry, wait=False) for w in works[:2]]
        both = _until(lambda: len(list(marks.glob("at?"))) == 2)
        slots = sorted(Path((marks / f"at{n}").read_text()).name
                       for n in range(2)) if both else []
        check("remote slots: two projects run at the same time, in a slot "
              "each", slots == ["slot-1", "slot-2"],
              (slots, [x.text for x in runs]))
        said = []
        third = _run(works[2], entry, said=said, wait=False)
        check("remote slots: a third waits and says so",
              _until(lambda: any("free place" in s for s in said))
              and not (marks / "at2").exists(), (said, third.text))
        runs[0].stop()
        check("remote slots: a stopped one frees its slot",
              _until(lambda: (marks / "at2").exists()), third.text)
        (marks / "go").write_text("")
        for x in (*runs, third):
            x.thread.join(40)
        check("remote slots: the others finish", [
            x.state for x in (*runs, third)]
            == [r.NOT_RUN, r.PASSED, r.PASSED],
            [(x.state, x.text) for x in (*runs, third)])


def test_remote_connection_is_strict():
    """The ssh command line: Windows' own ssh, AI Hive's own files, no new
    key accepted, and nothing typed that ssh could read as an option."""
    from app import remote_tests as r
    for host in ("-oProxyCommand=calc", "", "a b", "a;b", "x/y", "me@desk",
                 None, 5):
        check(f"remote ssh: {host!r} is refused as a PC",
              not r.valid_host(host)
              and r.clean_pc({**PC, "host": host}) == {})
    for user in ("-l", "", "a\"b", "a\\b", "a%b", "a&b", " me", None):
        check(f"remote ssh: {user!r} is refused as a user",
              not r.valid_user(user)
              and r.clean_pc({**PC, "user": user}) == {})
    check("remote ssh: ordinary ones pass",
          all(map(r.valid_host, ("DESK-1", "192.168.1.20", "pc.ts.net",
                                 "fd7a::1")))
          and all(map(r.valid_user, ("me", "John Doe", "j.doe-2"))))
    files = os.path.join(tempfile.gettempdir(), "a b")
    argv = r.ssh_argv(r.clean_pc(PC), files)
    got = dict(x.split("=", 1) for x in argv if "=" in x)
    check("remote ssh: Windows' own, by full path", os.path.isabs(argv[0])
          and argv[0].lower().endswith(r"system32\openssh\ssh.exe"), argv[0])
    check("remote ssh: only the confirmed key, never a prompt or the "
          "user's own settings",
          got["StrictHostKeyChecking"] == "yes"
          and got["UpdateHostKeys"] == "no" and got["BatchMode"] == "yes"
          and got["GlobalKnownHostsFile"] == "none"
          and got["IdentitiesOnly"] == "yes" and got["ForwardAgent"] == "no"
          and argv[argv.index("-F") + 1] == os.path.join(files, "config"),
          argv)
    check("remote ssh: a folder with a space stays one value",
          got["UserKnownHostsFile"].startswith('"')
          and got["UserKnownHostsFile"].endswith('/a b/known_hosts"'), got)
    check("remote ssh: what runs there has nothing a shell acts on",
          not set(r.REMOTE_COMMAND) & set("\"'%^&|<>$`;()")
          and len(r.REMOTE_COMMAND) < 8000, len(r.REMOTE_COMMAND))
    try:
        with patch.object(r, "system_ssh", lambda name="ssh": PY):
            r.connect(r.clean_pc(PC), files)
        why = "connected"
    except r.CantRun as e:
        why = str(e)
    check("remote ssh: a missing key is said, never made up",
          "connect it again" in why, why)
    bad = r.clean_entry({"place": "pc", "in_review": True,
                         "pc": {**PC, "host": "-x"}, "files": "rel",
                         "commands": {"finish": "a\nb"}, "folder": "../x"})
    check("remote ssh: a broken file keeps its place and gives nothing to "
          "run", bad["place"] == "pc" and not bad["pc"]
          and not bad["files"] and not bad["commands"]
          and not bad["folder"], bad)


def test_remote_setup_script():
    """The key pair, the host key, and a script that parses, asks first and
    opens nothing to the internet."""
    from app import remote_tests as r, test_pc_setup as s
    files = tempfile.mkdtemp(prefix="ai-hive-key ")
    key = s.public_key(files)
    check("test PC setup: one key pair, kept", key.startswith("ssh-ed25519 ")
          and s.public_key(files) == key
          and s.fingerprint(key).startswith("SHA256:"), key)
    check("test PC setup: nothing is trusted by itself", not s.trusted(files))
    s.trust(files, key)
    check("test PC setup: the confirmed key, under AI Hive's own name",
          s.trusted(files) == key and (Path(files) / "known_hosts")
          .read_text() == f"{r.HOST_ALIAS} {key}\n")
    script = s.setup_script(key, "John Doe", 2222)
    private = (Path(files) / r.KEY_FILE).read_text()
    check("test PC setup: the script carries the public key only",
          key in script and private.split("\n")[1] not in script
          and "$User = 'John Doe'" in script and "$Port = 2222" in script)
    path = Path(files) / "setup.ps1"
    path.write_text(script, encoding="ascii")
    out = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
         "$e=$null;$t=$null;$a=[Management.Automation.Language.Parser]::"
         "ParseFile($env:SCRIPT,[ref]$t,[ref]$e);"
         "\"$($e.Count) $($a.EndBlock.Statements.Count)\";$e"],
        env={**os.environ, "SCRIPT": str(path)}, capture_output=True,
        text=True, timeout=60).stdout.split()
    check("test PC setup: it parses, as one block a paste can't tear apart",
          out[:2] == ["0", "1"], out)
    check("test PC setup: private networks only",
          "-Profile Private" in script
          and "-Profile Any -RemoteAddress '100.64.0.0/10'" in script
          and script.count("-Profile Any") == 1)
    part = script[script.index("# The port."):script.index("# 3. ")]
    config = Path(files) / "sshd_config"

    def port(had, text, want):
        config.write_text(text)
        out = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
             f"& {{ $had={had}; $Port={want}; $config=$env:CONFIG\n{part}\n"
             "'went on' }"], env={**os.environ, "CONFIG": str(config)},
            capture_output=True, text=True, timeout=60).stdout
        return out, config.read_text()
    out, now = port("$null", "#Port 22\nX y\n", 2222)
    check("test PC setup: a new SSH server gets the port that was typed",
          "went on" in out and now.split("\n")[:2] == ["Port 2222",
                                                       "#Port 22"], now)
    out, now = port("$true", "Port 2200\n", 2222)
    check("test PC setup: one that was there keeps its own, and it is said",
          "listens on port 2200" in out and "went on" not in out
          and now == "Port 2200\n", out)
    out, now = port("$true", "#Port 22\n", 22)
    check("test PC setup: the usual port changes nothing",
          "went on" in out and now == "#Port 22\n", out)
    for bad in ("", "-x", "a'b"):
        try:
            s.setup_script(key, bad)
            got = "made"
        except s.SetupError:
            got = "refused"
        check(f"test PC setup: no script for the user {bad!r}",
              got == "refused")
    check("test PC setup: Forget deletes the key", s.forget(files)
          and not (Path(files) / r.KEY_FILE).exists()
          and not s.trusted(files))


def _as_lane(tmp, lane, name="Agent A"):
    """`review(connect, choice, code)` in a lane, its reviewers faked, and
    `flag()`: what a Task done on that work can't be verified for."""
    from app import lanes, remote_tests as r, reviewers
    root, path = lane["root"], str(Path(tmp) / "r.json")

    def review(finish="exit 0", connect=_local, choice="stop", tests=True):
        entry = r.entry(PC, str(tmp), {"finish": finish,
                                       "unreachable": choice})
        reviewers.write_file(path, None, tests=entry if tests else None)
        out, here = io.StringIO(), os.getcwd()

        def fake(_r, _base, _program, got, _procs, env=None):
            got.update(code=0, text="NO FINDINGS")
        os.chdir(root)
        try:
            with (_desk(tmp, connect),
                  patch.dict(os.environ, {
                      reviewers.REVIEWERS_ENV: path,
                      "NoDefaultCurrentDirectoryInExePath": "1"}),
                  patch.object(reviewers, "_run_one", fake),
                  patch.object(reviewers, "_program",
                               lambda p, programs: "fake-" + p),
                  contextlib.redirect_stdout(out)):
                code = reviewers.main(["--base", "origin/main"])
        finally:
            os.chdir(here)
        return code, out.getvalue()

    def flag():
        _git(root, "commit", "-q", "--allow-empty", "-m", "x\n\nTask done")
        return lanes.lane_snap(_entry("A", name, lane), {}).done_issues
    return review, flag


def _lane(tmp):
    work = _make_repo(tmp)
    lane = _lane_for(work, "Agent A", "9e307e" + "0" * 26)
    _commit(lane["root"], "f.txt", "1\n", "feature")
    return work, lane


@outside_git()
def test_remote_tests_in_the_review():
    """`aihive-review` with the test PC: passed tests verify the work, failed
    ones fail it, and the flag names the place."""
    from app import lanes
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-remote-"))
    _work, lane = _lane(tmp)
    review, flag = _as_lane(tmp, lane)
    code, text = review()
    check("remote review: passed tests let it through", code == 0
          and "Tests on the test PC (DESK): passed" in text
          and "GitHub" not in text and flag() == [], text)
    _commit(lane["root"], "f.txt", "2\n", "more")
    code, text = review("echo [FAIL] the cart& exit 1")
    check("remote review: failed tests fail it and show what failed",
          code == 1 and "[FAIL] the cart" in text
          and "failed on the test PC (DESK)" in text
          and "The full log on that PC" in text, text)
    check("remote review: ...and a flag on that work names the place",
          flag() == ["tests_pc"]
          and "test PC" in lanes.DONE_ISSUES["tests_pc"])


@outside_git()
def test_remote_review_when_unreachable():
    """A test PC that is off: stop and tell the user, or test here, as the
    user chose. Never a failed test, never GitHub."""
    from app import lanes
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-remote-"))
    _work, lane = _lane(tmp)
    review, flag = _as_lane(tmp, lane)
    off = _says("ssh: connect to host desk port 22: Connection timed out\n")
    code, text = review(connect=off)
    check("remote review: off, with Stop: not done, and nothing runs here",
          code == 1 and "off or asleep" in text
          and "could not run the tests" in text
          and "don't run the project's tests on this PC" in text
          and "GitHub" not in text, text)
    check("remote review: ...and a flag on it is not verified",
          flag() == ["tests_not_run"]
          and "could not run" in lanes.DONE_ISSUES["tests_not_run"])
    _commit(lane["root"], "f.txt", "2\n", "more")
    code, text = review(connect=off, choice="here")
    check("remote review: off, with Test here: the review counts",
          code == 0 and "on this PC instead" in text and flag() == [], text)
    _commit(lane["root"], "f.txt", "3\n", "again")
    code, text = review(tests=False)
    check("remote review: no longer on the test PC, the agent is told to "
          "test here", code == 0 and "no longer has finished work" in text
          and "testing this commit" not in text, text)


@outside_git()
def test_aihive_test_command():
    """`aihive-test finish` and `full`: exactly those, on a commit, with the
    user's commands and an exit code for each outcome."""
    from app import remote_tests as r, reviewers, session_hook, test_command
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-remote-"))
    _work, lane = _lane(tmp)
    root, path = lane["root"], str(tmp / "r.json")

    def go(*args, connect=_local, finish="exit 0", tests=True,
           full="echo all of them"):
        reviewers.write_file(path, None, "integrator", tests=r.entry(
            PC, str(tmp), {"finish": finish, "full": full},
            in_review=False) if tests else None)
        out, here = io.StringIO(), os.getcwd()
        os.chdir(root)
        try:
            with (_desk(tmp, connect),
                  patch.dict(os.environ, {reviewers.REVIEWERS_ENV: path}),
                  contextlib.redirect_stdout(out)):
                return test_command.main(list(args)), out.getvalue()
        finally:
            os.chdir(here)
    for args in ((), ("x",), ("finish", "--x"), ("full", "npm test")):
        code, text = go(*args, connect=None)
        check(f"aihive-test: {args} is refused", code == 2
              and "usage" in text, text)
    code, text = go("full")
    check("aihive-test: full runs the user's full tests, for an integrator "
          "too", code == 0 and "running: echo all of them" in text, text)
    code, text = go("full", connect=None, full="")
    check("aihive-test: full without full tests points to finish",
          code == 3 and "`aihive-test finish` instead" in text
          and "chose to stop" not in text, text)
    code, text = go("finish", finish="exit 4")
    check("aihive-test: 1 for failed tests", code == 1, text)
    code, text = go("finish", connect=_says("Connection timed out"))
    check("aihive-test: 3 for tests that could not run", code == 3
          and "says nothing about your work" in text, text)
    (Path(root) / "f.txt").write_text("changed\n")
    code, text = go("finish", connect=None)
    check("aihive-test: uncommitted changes are refused", code == 3
          and "uncommitted" in text, text)
    code, text = go("finish", connect=None, tests=False)
    check("aihive-test: says so where there is no test PC", code == 3
          and "doesn't use a test PC" in text, text)
    check("aihive-test: the pre-approved commands are the command's own",
          session_hook.LANE_TEST_COMMANDS == tuple(
              f"{test_command.COMMAND} {k}" for k in test_command.KINDS))
    with patch.dict(os.environ, {reviewers.REVIEWERS_ENV: ""}):
        for name in ("test_command.py", "reviewers.py"):
            out = subprocess.run(
                [PY, str(ROOT / "app" / name)], capture_output=True,
                text=True, cwd=str(tmp), timeout=60)
            check(f"aihive-test: {name} runs as the script its shim starts",
                  out.returncode == 2 and "usage" in out.stdout,
                  out.stdout + out.stderr)
    code = ("import sys; sys.path.insert(0, sys.argv[1]); import reviewers; "
            "reviewers._review_pc({}); import github_tests; "
            "print(any(m.startswith('PySide6') for m in sys.modules))")
    out = subprocess.run([PY, "-c", code, str(ROOT / "app")],
                         capture_output=True, text=True, timeout=60)
    check("aihive-test: what a review imports as a script is found, and "
          "is no Qt", out.stdout.strip() == "False", out.stdout + out.stderr)


def test_remote_prompts():
    """What a lane and an integrator are told, in every CLI's words, with
    nothing a Codex command line would act on."""
    from app import coordination as c
    told = c._tests_text("pc") + c._integrator_tests_text("pc")
    check("remote prompts: nothing cmd.exe acts on",
          not set(told) & set(c.CMD_UNSAFE))
    lane = {"root": "C:/l", "branch": "hive/x", "base": "main", "repo": "C:/r"}
    for provider in ("claude", "openai", "grok", "gemini", "muse"):
        text = c.system_prompt_text("W", "A", "C:/b/board.md", lane=lane,
                                    provider=provider, tests_on="pc")
        check(f"remote prompts: a {provider} lane hears of the test PC",
              "on their test PC" in text and "`aihive-test finish`" in text
              and "tested on GitHub" not in text, text[:300])
        if provider == "muse":
            check("remote prompts: a muse lane runs it outside its sandbox",
                  "run git, `aihive-test` and the review command with "
                  "escalation" in text)
    text = c.system_prompt_text("W", "A", "C:/b/board.md", lane=lane,
                                integrator=True, tests_on="pc")
    check("remote prompts: the integrator hears of the full tests",
          "`aihive-test full`" in text)
    text = c.system_prompt_text("W", "A", "C:/b/board.md", lane=lane)
    check("remote prompts: without one nobody does", "aihive-test" not in text)


@outside_git()
def test_remote_settings():
    """Off until the setup went through, then saved: a restart and an off and
    on again ask nothing. What a workspace runs follows at once."""
    from PySide6.QtWidgets import QApplication
    from app import remote_tests as r, reviewers, test_pc_setup
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from app.widgets import test_pc as w
    from app.workspace_manager import WorkspaceManager
    from main import create_main_window
    app = QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-remote-"))
    work = _make_repo(tmp)
    (Path(work) / "web").mkdir()
    store = SessionStore(path=tmp / "session.json")
    win = create_main_window(store)
    win._save_timer.stop()
    ws = win.manager.create_workspace("A", str(Path(work) / "web"))
    switch, page = win.top_bar.test_pc_btn, win._pages[ws.id]
    opened = []

    def rows():
        dlg = win.test_pc.dialog(ws)
        win.test_pc._open = None
        dlg.deleteLater()
        return {what: (b.isEnabled(), b.isChecked(), dlg.notes[what].text())
                for what, b in dlg.places.items()}

    def in_tests(use):
        """Click the header's Tests and do `use(dialog)` in what opens."""
        with patch.object(w.TestsDialog, "exec",
                          lambda dlg: use(dlg) or dlg.result()):
            page.tests_btn.click()

    def saved():
        win._save_session()
        return SessionStore(path=tmp / "session.json").load()
    check("test PC: off at first, and a workspace tests on this PC",
          not switch.isChecked() and win.manager.tests_place(ws) == ""
          and rows()[""][1] and not rows()["pc"][0]
          and "Turn on Test PC above" in rows()["pc"][2]
          and not page.tests_btn.property("away"), rows())
    check("test PC: it has its row in Options",
          win.top_bar.options_panel.isAncestorOf(switch))

    with patch.object(w.TestPcDialog, "exec",
                      lambda dlg: opened.append(dlg) or 0):
        switch.click()
    check("test PC: turning it on opens the setup, and closing that leaves "
          "it off", len(opened) == 1 and not switch.isChecked()
          and not win.manager.test_pc() and not saved()["ui"]["test_pc"])

    seen = []

    def turn_on(dlg):
        dlg.switch.click()
        seen.append((dlg.switch.isChecked(), dlg.pick,
                     opened[-1].parent() is dlg))
    with patch.object(w.TestPcDialog, "exec",
                      lambda dlg: opened.append(dlg) or 0):
        in_tests(turn_on)
    check("tests dialog: its switch opens the same setup, and closing that "
          "leaves it off", len(opened) == 2 and seen == [(False, "", True)]
          and not switch.isChecked(), seen)

    # the setup, with the other PC's two answers made up
    files = win.manager.test_pc_files()
    other = test_pc_setup.public_key(str(tmp / "their key"))
    dlg = w.TestPcDialog({}, files, win)
    win.test_pc._wire(dlg)
    gui, yes, calls = threading.get_ident(), [False], []
    answer = {"event": "hello", "git": "", "free": 9 * w.GB, "size": 0,
              "folder": "C:/T", "computer": "DESKTOP-1", "admin": True}

    def confirm(_pc, shown, changed):
        calls.append((shown, changed, threading.get_ident() == gui))
        return yes[0]
    dlg._confirm_key = confirm

    def connect():
        dlg.connect_btn.click()
        end = time.monotonic() + 20
        while not dlg.connect_btn.isEnabled() and time.monotonic() < end:
            pump(20)
        return dlg.status.text()
    with (patch.object(test_pc_setup, "scan", lambda _h, _p: other),
          patch.object(r, "hello", lambda _pc, _files: dict(answer))):
        dlg.host.setText("-x")
        check("test PC setup: a bad name is refused",
              "name or address" in connect())
        dlg.host.setText("desk")
        dlg.user.setText("me")
        text = connect()
        check("test PC setup: a No to the key connects nothing",
              calls == [(test_pc_setup.fingerprint(other), False, True)]
              and "did not confirm" in text and not test_pc_setup.trusted(
                  files) and not win.manager.test_pc(), (calls, text))
        yes[0] = True
        text = connect()
        check("test PC setup: without Git there it stays off and says so",
              "Git is missing" in text and not win.manager.test_pc(), text)
        answer["git"] = "git version 2.56"
        text = connect()
        check("test PC setup: connected, it is on, and the key is asked "
              "about once", len(calls) == 2 and switch.isChecked()
              and win.manager.test_pc()["name"] == "DESKTOP-1"
              and "administrator" in text, (calls, text))
    dlg.slots.setValue(3)
    dlg.deleteLater()
    check("test PC: on, a workspace still tests here until the user picks "
          "it", win.manager.tests_place(ws) == "" and rows()["pc"][0])

    with _stub_starts():
        agents = []
        for n, name in enumerate(("Worker", "Boss")):
            uid = f"9e30{n}" + "1" * 27
            spec = build_spec(AgentKind.CLAUDE, name, pty=True)
            spec.uid, spec.lane = uid, _lane_for(work, name, uid)
            spec.cwd = spec.lane["root"]
            agents.append(win.manager.add_terminal(ws.id, spec,
                                                   autostart=False))
        worker, boss = agents
        win._toggle_integrator(ws.id, boss)

        def entry(agent):
            return r.clean_entry(reviewers.read_file(agent.spec.env[
                reviewers.REVIEWERS_ENV])[1]["tests"])
        check("test PC: nothing is in a lane's file before", not entry(worker))

        def leave(dlg):
            dlg.places["pc"].click()
            dlg.finish.setText("npm test")
            dlg.reject()
        in_tests(leave)
        check("tests dialog: Cancel changes nothing", not ws.tests_on
              and not ws.test_commands and not entry(worker))
        seen.clear()

        def choose(dlg):
            dlg.places["pc"].click()
            save = dlg.buttons.button(dlg.buttons.StandardButton.Save)
            seen.append(save.isEnabled())
            dlg.finish.setText("npm test")
            dlg.prepare.setText("npm ci")
            seen.append(save.isEnabled())
            save.click()
        in_tests(choose)
        check("tests dialog: no Save without a finish check",
              seen == [False, True], seen)
        got = entry(worker)
        check("test PC: picked, the lane's next review has all it needs",
              got["in_review"] and got["pc"]["host"] == "desk"
              and got["pc"]["slots"] == 3 and got["folder"] == "web"
              and got["commands"]["finish"] == "npm test"
              and page.tests_btn.property("away"), got)
        check("test PC: the integrator gets it for aihive-test, never in its "
              "review", entry(boss) and not entry(boss)["in_review"]
              and "`aihive-test full`" in boss.spec.system_prompt
              and "on their test PC" in worker.spec.system_prompt)
        win.manager.set_github_tests_everywhere(True)
        check("test PC: GitHub tests in every workspace leaves it alone",
              win.manager.tests_place(ws) == "pc")
        win.manager.set_github_tests_everywhere(False)

        kept = saved()
        kept_ws = next(x for x in kept["workspaces"] if x["name"] == "A")
        check("test PC: all of it is saved", kept["ui"]["test_pc"]["on"]
              and kept_ws["tests_on"] == "pc"
              and kept_ws["github_tests"] is False
              and kept_ws["test_commands"]["finish"] == "npm test", kept_ws)
        secret = (Path(files) / r.KEY_FILE).read_text().split("\n")[1]
        where = [p for p in tmp.rglob("*") if p.is_file()
                 and p.parent != Path(files)
                 and p.parent.name != "their key"
                 and secret.encode() in p.read_bytes()]
        check("test PC: the private key is in no other file", not where,
              where)

        switch.click()
        check("test PC: off, the workspace tests here and keeps its pick",
              win.manager.tests_place(ws) == "" and not entry(worker)
              and ws.tests_on == "pc" and not rows()["pc"][0]
              and "until you turn it on again" in rows()["pc"][2], rows())
        in_tests(lambda dlg: dlg.accept())
        check("tests dialog: saved while it is off, the pick and its "
              "commands stay", ws.tests_on == "pc"
              and ws.test_commands["finish"] == "npm test")
        off = saved()
        win.top_bar.github_tests_on = lambda: True
        check("test PC: off, with GitHub tests in every workspace, its pick "
              "is never traded for GitHub", rows()["pc"][1]
              and not rows()[""][0] and ws.tests_on == "pc", rows())
        del win.top_bar.github_tests_on
        seen.clear()

        def flip(dlg):
            for _ in range(3):
                dlg.switch.click()
                seen.append((dlg.switch.isChecked(), switch.isChecked(),
                             win.manager.test_pc_on()))
            dlg.reject()
        in_tests(flip)
        check("tests dialog: its switch and the one in Options are one, and "
              "Cancel leaves what it did", seen == [
                  (True,) * 3, (False,) * 3, (True,) * 3]
              and switch.isChecked(), seen)
        check("test PC: on again asks nothing", len(opened) == 2
              and entry(worker)["pc"]["host"] == "desk")

        def loaded(data):
            m = WorkspaceManager()
            said = []
            m.audit = said.append
            m.load_session_dict(data)
            one = next(x for x in m.workspaces if x.name == "A")
            m.deleteLater()
            return m.tests_place(one), one.tests_on, said
        check("test PC: a restart brings it back, off or on",
              loaded(kept)[0] == "pc" and loaded(off)[:2] == ("", "pc"))
        old = json.loads(json.dumps(kept))
        for x in old["workspaces"]:
            x.pop("tests_on")
            x["github_tests"] = x["name"] == "A"
        check("test PC: a session from before it stays on GitHub",
              loaded(old)[0] == "github", loaded(old))
        for broken in ([], 7, "mac", "pc"):
            bad = json.loads(json.dumps(kept))
            for x in bad["workspaces"]:
                x["tests_on"] = broken
                x["test_commands"] = 5
            got = loaded(bad)
            check(f"test PC: {broken!r} can't be read, so this PC, and the "
                  f"log says so", got[:2] == ("", "")
                  and any("LOAD-SKIP" in s for s in got[2]), got)
        bad = json.loads(json.dumps(kept))
        bad["ui"]["test_pc"]["host"] = "-x"
        got = loaded(bad)
        check("test PC: one that can't be used is off, said in the log",
              got[0] == "" and any("test PC" in s for s in got[2]), got)

        dlg = w.TestPcDialog(win.manager.test_pc(), files, win)
        win.test_pc._wire(dlg)
        dlg._confirm_forget = lambda: True
        dlg.forget_btn.click()
        dlg.deleteLater()
        check("test PC: Forget removes it and its key, and the switch is off",
              not win.manager.test_pc() and not switch.isChecked()
              and not (Path(files) / r.KEY_FILE).exists()
              and win.manager.tests_place(ws) == "")
        win.manager.set_test_pc({**PC, "host": "another"})
        check("test PC: another one set up later gets no workspace by itself",
              win.manager.tests_place(ws) == "" and not entry(worker)
              and ws.test_commands["finish"] == "npm test")
        seen.clear()

        def off_and_on(dlg):
            for _ in range(2):
                dlg.switch.click()
                seen.append(dlg.pick)
            dlg.accept()
        in_tests(off_and_on)
        check("tests dialog: turned on there it is picked for this workspace, "
              "and Save keeps that", seen == ["", "pc"]
              and ws.tests_on == "pc", seen)
    win._save_timer.stop()
    win.close()
    app.processEvents()


def test_remote_dialogs():
    """Both dialogs open, and the Tests one saves only a usable setting."""
    from PySide6.QtWidgets import QApplication, QDialogButtonBox
    from app.widgets import test_pc as w
    app = QApplication.instance() or QApplication([])
    state = {"place": "pc", "pc": "DESK", "on": True, "everywhere": False,
             "flow": ""}
    dlg = w.TestsDialog("A", state, {})
    ok = dlg.buttons.button(QDialogButtonBox.StandardButton.Save)
    check("test commands: no Save without a finish check", not ok.isEnabled()
          and not dlg.here.isChecked())
    dlg.finish.setText("npm test")
    dlg.here.setChecked(True)
    check("test commands: what it saves", ok.isEnabled() and dlg.values()
          == {"finish": "npm test", "full": "", "prepare": "",
              "limit": 60, "unreachable": "here"}, dlg.values())
    back = w.TestsDialog("A", state, dlg.values())
    check("test commands: it opens with what was saved",
          back.values() == dlg.values())
    back.show()
    pump(50)
    tall = back.height()
    back.refresh({**state, "on": False})
    short = back.height()
    back.refresh(state)
    check("tests dialog: it is only as tall as what it shows",
          short < tall - 100 and back.height() == tall
          and back._scroll.verticalScrollBar().maximum() == 0,
          (tall, short, back.height()))
    setup = w.TestPcDialog({}, tempfile.mkdtemp(prefix="ai-hive-key-"))
    setup.copy_btn.click()
    check("test PC setup: no script without a user name",
          "user name first" in setup.status.text())
    setup.user.setText("me")
    setup.copy_btn.click()
    check("test PC setup: the script lands on the clipboard",
          "$User = 'me'" in QApplication.clipboard().text())
    for d in (dlg, back, setup):
        d.deleteLater()
    app.processEvents()
