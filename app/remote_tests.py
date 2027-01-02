"""Run a project's tests on the user's test PC: another Windows PC of theirs,
reached over SSH. `aihive-review` uses it beside the reviewers and
`aihive-test` (test_command.py) on request.

Off by default. Only the user's clicks set a test PC up, switch it on, pick
it for a workspace or change a command (widgets/test_pc.py), and no bridge op
or agent command may: it runs whatever the agents wrote on a second PC of the
user's. The commands come from the user's dialog, through the agent's
reviewers file (reviewers.write_file), never from the repository. So a
project needs no GitHub and no workflow. Why SSH and not a GitHub runner on
that PC: a runner needs GitHub, and on a public repository a stranger's pull
request could run code there.

ONE CONNECTION PER RUN. ssh starts a short bootstrap (BOOTSTRAP) as
-EncodedCommand, which has no quote or space for that PC's SSH shell to
break, whether it is cmd.exe, PowerShell or Git Bash. The bootstrap reads the
helper (remote_test_helper.ps1, its protocol in its own header) from stdin
and runs it from memory. Nothing of AI Hive's is installed there. The request
follows, then the commit if that PC lacks it, as a git bundle: a bundle
leaves the lane untouched, needs no push settings on the other side, and has
only what is new since the commits that PC has.

WHAT COULD NOT RUN IS NEVER A FAILED TEST, and never a passed one. Only an
`ended` event with this run's nonce says passed or failed. Anything else
(off, asleep, a cut cable, a full disk, Prepare failed, the time limit) is
NOT_RUN with the reason, and the user's own choice for the workspace says
what then (reviewers.main). Nothing here falls back to another place.

A RUN ENDS WITH WHOEVER ASKED FOR IT. The helper ends the tests, with every
process they started, when stdin ends or stays silent, so `stop`, a killed
review and a laptop that went to sleep all leave nothing running there.

TRUST. AI Hive has its own key pair and its own known_hosts with the one key
the user confirmed, under a fixed alias (HOST_ALIAS), and reads no other SSH
settings. ssh itself refuses a changed key. ssh.exe is Windows' own by full
path: never one from PATH, where a lane could put its own.

Stdlib only, and nothing from `app` but log_excerpt beside it, like
github_tests.py.
"""

import base64
import gzip
import hashlib
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import uuid
import zlib

if __package__:
    from . import log_excerpt
else:       # beside reviewers.py, which the shim runs as a script
    import log_excerpt

PASSED, FAILED, NOT_RUN = "passed", "failed", "not run"

HELPER = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                      "remote_test_helper.ps1")
HOST_ALIAS = "aihive-test-pc"
# in the folder AI Hive keeps for the connection (MainWindow, beside the
# session file)
KEY_FILE, KNOWN_FILE, CONFIG_FILE = "id_ed25519", "known_hosts", "config"

BEAT_S = 10.0           # the helper gives up after 90 s of silence
STOP_S = 15.0           # for the other side to end a stopped run itself
DEFAULT_LIMIT_MIN, MAX_LIMIT_MIN = 60, 24 * 60
MAX_SLOTS, DEFAULT_SLOTS = 4, 2
COMMAND_CHARS = 2000
STOP, HERE = "stop", "here"     # what to do when the tests can't run there

_HOST = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.:_-]{0,252})")
# a Windows user name: no character ssh, cmd.exe or Windows gives a meaning
_USER = re.compile(r"[\w][\w .-]{0,62}")
_CREATE_NO_WINDOW = 0x08000000

# reads "<length>\n<the helper>" and runs it on the rest of stdin
BOOTSTRAP = (
    "$ErrorActionPreference='Stop';$ProgressPreference='SilentlyContinue';"
    "$i=[Console]::OpenStandardInput();$n=0;"
    "while(($b=$i.ReadByte()) -ne 10){if($b -lt 48 -or $b -gt 57){exit 9};"
    "$n=$n*10+$b-48};"
    "$d=New-Object byte[] $n;$g=0;"
    "while($g -lt $n){$r=$i.Read($d,$g,$n-$g);if($r -le 0){exit 9};$g+=$r};"
    "& ([scriptblock]::Create([Text.Encoding]::UTF8.GetString($d))) $i")
# -InputFormat None: without it powershell.exe reads stdin itself, as text,
# and takes bytes away from the bootstrap
REMOTE_COMMAND = (
    "powershell.exe -NoProfile -NonInteractive -InputFormat None "
    "-OutputFormat Text -EncodedCommand "
    + base64.b64encode(BOOTSTRAP.encode("utf-16-le")).decode("ascii"))


class CantRun(Exception):
    """Why the tests can't run on the test PC, for the agent or the user."""


# ------------------------------------------------- settings, checked ---

def valid_host(text) -> bool:
    """A name or address ssh can't read as an option or a URL."""
    return isinstance(text, str) and bool(_HOST.fullmatch(text))


def valid_user(text) -> bool:
    return (isinstance(text, str) and bool(_USER.fullmatch(text))
            and text == text.strip())


def clean_pc(value) -> dict:
    """The user's test PC as the session keeps it ({"on", "name", "host",
    "user", "port", "slots"}), or {} when there is none that can be used.
    No secret is ever in it."""
    if not isinstance(value, dict):
        return {}
    host, user = value.get("host"), value.get("user")
    port, slots = value.get("port", 22), value.get("slots", DEFAULT_SLOTS)
    if (not valid_host(host) or not valid_user(user)
            or type(port) is not int or not 0 < port < 65536):
        return {}
    name = value.get("name")
    return {"on": value.get("on") is True,
            "name": (name.strip()[:40] if isinstance(name, str) else "")
            or host,
            "host": host, "user": user, "port": port,
            "slots": slots if type(slots) is int and 1 <= slots <= MAX_SLOTS
            else DEFAULT_SLOTS}


def clean_command(value) -> str:
    """One command line as the user typed it, or ""."""
    text = value.strip() if isinstance(value, str) else ""
    return "" if len(text) > COMMAND_CHARS or re.search(
        r"[\x00-\x1f]", text) else text


def clean_commands(value) -> dict:
    """A workspace's commands: {"finish", "full", "prepare", "limit" (in
    minutes), "unreachable"}, or {} without a finish check."""
    if not isinstance(value, dict):
        return {}
    finish = clean_command(value.get("finish"))
    if not finish:
        return {}
    limit = value.get("limit")
    return {"finish": finish, "full": clean_command(value.get("full")),
            "prepare": clean_command(value.get("prepare")),
            "limit": limit if type(limit) is int
            and 1 <= limit <= MAX_LIMIT_MIN else DEFAULT_LIMIT_MIN,
            "unreachable": HERE if value.get("unreachable") == HERE
            else STOP}


def clean_folder(value) -> str:
    """A folder inside the repository, "" for its root."""
    text = value.replace("\\", "/").strip("/") if isinstance(value, str) else ""
    parts = text.split("/")
    return "" if (":" in text or any(p in ("", ".", "..") for p in parts)) \
        else text


def entry(pc: dict, files: str, commands: dict, folder: str = "",
          in_review: bool = True) -> dict:
    """What an agent's reviewers file says about the test PC. `files`: the
    folder with the key, named here and never read into anything."""
    return {"place": "pc", "in_review": bool(in_review),
            "pc": clean_pc(pc), "files": files,
            "commands": clean_commands(commands),
            "folder": clean_folder(folder)}


def clean_entry(value) -> dict:
    """`entry` read back, or {} when the file names no test PC. One that
    does but can't be used keeps its place, so the run says what is wrong
    and never turns into tests somewhere else."""
    if not isinstance(value, dict) or value.get("place") != "pc":
        return {}
    files = value.get("files")
    return {"place": "pc", "in_review": value.get("in_review") is True,
            "pc": clean_pc(value.get("pc")),
            "files": files if isinstance(files, str)
            and os.path.isabs(files) else "",
            "commands": clean_commands(value.get("commands")),
            "folder": clean_folder(value.get("folder"))}


# ------------------------------------------------- the connection ---

def system_ssh(name: str = "ssh") -> str:
    """Windows' own OpenSSH program `name`, by full path."""
    return os.path.join(os.environ.get("SystemRoot") or r"C:\Windows",
                        "System32", "OpenSSH", name + ".exe")


def ssh_argv(pc: dict, files: str) -> list:
    """The one ssh command line, up to what runs on the other side."""
    if not clean_pc(pc):
        raise CantRun("no test PC is set up")

    def quoted(name):
        # ssh splits an option's value at spaces
        return '"' + os.path.join(files, name).replace("\\", "/") + '"'
    options = {
        "BatchMode": "yes", "StrictHostKeyChecking": "yes",
        "UserKnownHostsFile": quoted(KNOWN_FILE),
        "GlobalKnownHostsFile": "none", "UpdateHostKeys": "no",
        "HostKeyAlias": HOST_ALIAS, "CheckHostIP": "no",
        "IdentityFile": quoted(KEY_FILE), "IdentitiesOnly": "yes",
        "PreferredAuthentications": "publickey", "ForwardAgent": "no",
        "ClearAllForwardings": "yes", "ConnectTimeout": "10",
        "ServerAliveInterval": "15", "ServerAliveCountMax": "4",
        "LogLevel": "INFO"}   # ERROR hides "Connection refused"
    argv = [system_ssh(), "-T", "-F", os.path.join(files, CONFIG_FILE)]
    for name, value in options.items():
        argv += ["-o", f"{name}={value}"]
    return argv + ["-p", str(pc["port"]), "-l", pc["user"], pc["host"]]


def connect(pc: dict, files: str) -> subprocess.Popen:
    """Start the other side. The tests replace this one step with a local
    helper."""
    argv = ssh_argv(pc, files)
    if not os.path.isfile(argv[0]):
        raise CantRun("Windows' OpenSSH client is not installed on this PC "
                      "(Settings, System, Optional features)")
    for name in (KEY_FILE, KNOWN_FILE, CONFIG_FILE):
        if not os.path.isfile(os.path.join(files, name)):
            raise CantRun("AI Hive's key for the test PC is missing. The user "
                          "has to connect it again in Options, Test PC")
    return popen(argv + [REMOTE_COMMAND])


def popen(argv: list) -> subprocess.Popen:
    return subprocess.Popen(
        argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=_CREATE_NO_WINDOW if os.name == "nt" else 0)


def ssh_reason(said: str, name: str) -> str:
    """Why ssh never got through, from what it printed."""
    text = said.lower()
    if ("host key verification failed" in text
            or "identification has changed" in text):
        return (f"the key of {name} is not the one you confirmed, so AI Hive "
                f"did not connect. If that PC's Windows was installed again, "
                f"connect it again in Options, Test PC. If not, something "
                f"else answers at its address")
    if "connect to host" in text and "permission denied" in text:
        # a sandbox, not the other PC
        return ("this program may not use the network. Run the command "
                "outside the sandbox, asking for approval")
    if "permission denied" in text or "too many authentication" in text:
        return (f"{name} refused AI Hive's key. Run the setup script there "
                f"again")
    if "timed out" in text or "no route" in text or "unreachable" in text:
        return f"{name} doesn't answer. It may be off or asleep"
    if "could not resolve" in text:
        return f"no PC called {name} was found on the network"
    if "refused" in text:
        return f"{name} is on, but its SSH server doesn't run"
    return said.strip().splitlines()[-1][:300] if said.strip() else ""


class Session:
    """One conversation with the helper. `events` yields its events, and
    raises CantRun when it ends without the one asked for."""

    def __init__(self, pc: dict, files: str, stopped: threading.Event):
        self.name = pc.get("name") or "the test PC"
        self._stopped = stopped
        self._nonce = uuid.uuid4().hex
        self._lock = threading.Lock()       # one writer on stdin at a time
        self._said = bytearray()
        self._over = threading.Event()
        try:
            self._proc = connect(pc, files)
        except OSError as e:
            raise CantRun(f"ssh could not start: {e.strerror or e}")
        self._err = threading.Thread(target=self._drain, daemon=True)
        self._err.start()

    def ask(self, **request) -> None:
        with open(HELPER, "rb") as f:
            helper = f.read()
        line = json.dumps({**request, "nonce": self._nonce}) + "\n"
        self._write(str(len(helper)).encode() + b"\n" + helper
                    + line.encode("ascii"))
        threading.Thread(target=self._beat, daemon=True).start()

    def send_bundle(self, path: str) -> None:
        try:
            with self._lock, open(path, "rb") as f:
                out = self._proc.stdin
                out.write(f"B {os.path.getsize(path)}\n".encode())
                while chunk := f.read(1 << 16):
                    out.write(chunk)
                out.flush()
        except (OSError, ValueError):
            pass        # the other side is gone: `events` says why

    def events(self):
        mark = self._nonce.encode() + b" "
        for line in self._proc.stdout:
            if not line.startswith(mark):
                continue        # a banner, or a shell's own words
            try:
                got = json.loads(line[len(mark):].decode("utf-8", "replace"))
            except ValueError:
                continue
            if isinstance(got, dict):
                yield got
        if self._stopped.is_set():
            raise CantRun("interrupted")
        self._err.join(5)
        said = self._said.decode("utf-8", "replace")
        raise CantRun(ssh_reason(said, self.name)
                      or f"the connection to {self.name} ended")

    def close(self) -> None:
        """Hang up. The helper ends whatever it still runs."""
        self._over.set()
        self._hang_up()
        try:
            self._proc.wait(STOP_S)
        except subprocess.TimeoutExpired:
            self._proc.kill()
        # unblocks nothing any more, and frees the pipes
        for pipe in (self._proc.stdout, self._proc.stderr):
            try:
                pipe.close()
            except (OSError, ValueError):
                pass

    def _hang_up(self) -> None:
        # a write that hangs on a dead connection holds the lock
        if self._lock.acquire(timeout=2):
            try:
                self._proc.stdin.close()
            except (OSError, ValueError):
                pass
            finally:
                self._lock.release()
        else:
            self._proc.kill()

    def _write(self, data: bytes) -> bool:
        try:
            with self._lock:
                self._proc.stdin.write(data)
                self._proc.stdin.flush()
            return True
        except (OSError, ValueError):
            return False        # `events` says why

    def _beat(self) -> None:
        """Tell the helper this PC is still there, and hang up on a stop."""
        at = time.monotonic() + BEAT_S
        while not self._over.wait(0.2):
            if self._stopped.is_set():
                self._hang_up()
                try:
                    self._proc.wait(STOP_S)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
                return
            if time.monotonic() >= at:
                if not self._write(b".\n"):
                    return
                at = time.monotonic() + BEAT_S

    def _drain(self) -> None:
        try:
            while chunk := self._proc.stderr.read1(4096):
                if len(self._said) < 65536:
                    self._said += chunk
        except (OSError, ValueError):
            pass


def hello(pc: dict, files: str) -> dict:
    """What the test PC says about itself: {"git", "free", "folder", "size",
    "computer", "admin"}. Raises CantRun."""
    talk = Session(pc, files, threading.Event())
    try:
        talk.ask(op="hello")
        for got in talk.events():
            if got.get("event") == "hello":
                return got
            if got.get("event") == "ended":
                raise CantRun(str(got.get("why") or "it gave no reason"))
    finally:
        talk.close()
    raise CantRun("it gave no answer")


# ----------------------------------------------------------- a run ---

def this_pc() -> str:
    """This PC's ID, hashed: two laptops with the same folder names must not
    share a project over there."""
    ident = os.environ.get("COMPUTERNAME", "")
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SOFTWARE\Microsoft\Cryptography", 0,
                            winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
            ident = str(winreg.QueryValueEx(key, "MachineGuid")[0])
    except (ImportError, OSError):
        pass
    return hashlib.sha256(("aihive " + ident).encode()).hexdigest()


def project_key(common_dir: str) -> str:
    """The folder a repository gets on the test PC. Short: Windows' path
    limit bites in node_modules."""
    where = os.path.normcase(os.path.realpath(common_dir))
    return hashlib.sha256(
        (this_pc() + "\n" + where).encode("utf-8", "replace")
    ).hexdigest()[:12]


def _log_text(packed: str) -> str:
    try:
        raw = gzip.decompress(base64.b64decode(packed))
    except (OSError, EOFError, ValueError, zlib.error):
        return ""
    for name in ("utf-8", "cp1252"):
        try:
            return raw.decode(name)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


class Run:
    """One commit tested on the test PC. `start` in a thread, then read
    `state`, `text`, `url` (none here) and `log` (the log's path there):
    github_tests.Run's shape."""

    def __init__(self, cwd: str, head: str, exe, stopped, entry: dict,
                 command: str = "finish", say=None):
        """`exe(name)`: git's path, or "" (reviewers._tool_exe). `stopped`:
        the Event that ends the run. `entry`: clean_entry's. `command`:
        "finish" or "full". `say(text)`: one line about what it does now."""
        self.cwd, self.head, self._exe = cwd, head, exe
        self._stopped, self._entry = stopped, entry
        self._command, self._say = command, say or (lambda _text: None)
        self.state, self.text, self.url, self.log = NOT_RUN, "", "", ""
        self.name = (entry.get("pc") or {}).get("name") or "the test PC"

    def start(self) -> None:
        try:
            self._go()
        except CantRun as e:
            self.text = str(e)
        except Exception as e:      # never the review's end
            self.text = f"{type(e).__name__}: {e}"

    def stop(self) -> None:
        self._stopped.set()

    def _git(self, *args, given: str = "") -> tuple:
        """(exit code, stdout, last line of stderr)."""
        exe = self._exe("git")
        if not exe:
            return -1, "", "git was not found"
        try:
            r = subprocess.run(
                [exe, *args], cwd=self.cwd, input=given, text=True,
                capture_output=True, encoding="utf-8", errors="replace",
                timeout=600,
                creationflags=_CREATE_NO_WINDOW if os.name == "nt" else 0)
        except (OSError, subprocess.SubprocessError) as e:
            return -1, "", type(e).__name__
        said = [x for x in (r.stderr or "").splitlines() if x.strip()]
        return r.returncode, (r.stdout or "").strip(), \
            said[-1].strip()[:300] if said else ""

    def _go(self) -> None:
        pc, commands = self._entry.get("pc"), self._entry.get("commands")
        if not pc or not self._entry.get("files"):
            raise CantRun("no test PC is set up. The user does that in "
                          "Options, Test PC")
        command = (commands or {}).get(self._command)
        if not command:
            raise CantRun(f"this workspace has no {self._command} tests. The "
                          f"user sets them under Tests in its header")
        self._refuse_what_a_bundle_lacks()
        code, common, said = self._git("rev-parse", "--path-format=absolute",
                                       "--git-common-dir")
        if code != 0:
            raise CantRun(said or "this folder is not a git repository")
        if self._stopped.is_set():
            raise CantRun("interrupted")
        talk = Session(pc, self._entry["files"], self._stopped)
        packed = []
        try:
            talk.ask(op="run", sha=self.head, key=project_key(common),
                     command=command, prepare=commands["prepare"],
                     folder=self._entry.get("folder", ""),
                     limit=commands["limit"] * 60, slots=pc["slots"],
                     autocrlf=self._git("config", "core.autocrlf")[1].lower())
            queued = False
            for got in talk.events():
                event = got.get("event")
                if event == "need":
                    self._say("sending this commit")
                    self._send(talk, got.get("have"))
                elif event == "queued":
                    if not queued:
                        self._say("waiting for a free place, other tests run "
                                  "there now")
                    queued = True
                elif event == "preparing":
                    self._say("preparing: " + commands["prepare"])
                elif event == "running":
                    self._say("running: " + command)
                elif event == "log":
                    packed.append(str(got.get("data") or ""))
                elif event == "ended":
                    self._ended(got, _log_text("".join(packed)))
                    return
        finally:
            talk.close()

    def _ended(self, got: dict, log: str) -> None:
        self.log = str(got.get("log") or "")
        said = log_excerpt.excerpt(log)
        if got.get("result") == PASSED:
            self.state = PASSED
            self.text = ("It already passed there, so it did not run again."
                         if got.get("cached") else "")
        elif got.get("result") == FAILED:
            self.state = FAILED
            self.text = said or (f"The command ended with exit code "
                                 f"{got.get('code')} and printed nothing.")
        elif self._stopped.is_set():
            raise CantRun("interrupted")
        else:
            raise CantRun("\n".join(filter(None, (
                str(got.get("why") or "it gave no reason"), said))))

    def _refuse_what_a_bundle_lacks(self) -> None:
        code, tree, said = self._git("ls-tree", "-r", "--full-tree",
                                     self.head)
        if code != 0:
            raise CantRun(said or "the commit could not be read")
        if re.search(r"^160000 ", tree, re.M):
            raise CantRun("this project has Git submodules, which AI Hive "
                          "can't send to the test PC yet")
        if self._git("grep", "-q", "-e", "filter=lfs", self.head, "--",
                     ":(top,glob)**/.gitattributes")[0] == 0:
            raise CantRun("this project keeps files in Git LFS, which AI Hive "
                          "can't send to the test PC yet")

    def _send(self, talk: Session, have) -> None:
        """The commit with what it needs beyond the commits `have`."""
        shas = [s for s in (have if isinstance(have, list) else ())
                if isinstance(s, str) and re.fullmatch(r"[0-9a-f]{40,64}", s)]
        # git can't leave out a commit it doesn't know
        known = []
        if shas:
            out = self._git("cat-file", "--batch-check",
                            given="\n".join(shas) + "\n")[1]
            known = [x.split()[0] for x in out.splitlines()
                     if x.split()[1:2] == ["commit"]]
        fd, path = tempfile.mkstemp(prefix="aihive-tests-", suffix=".bundle")
        os.close(fd)
        try:
            code, _out, said = self._git("bundle", "create", "--quiet", path,
                                         "HEAD", *("^" + s for s in known))
            if code != 0:
                raise CantRun(f"the commit could not be packed: {said}")
            heads = self._git("bundle", "list-heads", path)[1].split()
            if heads != [self.head, "HEAD"]:
                raise CantRun("another commit landed in this folder meanwhile")
            talk.send_bundle(path)
        finally:
            try:
                os.remove(path)
            except OSError:
                pass
