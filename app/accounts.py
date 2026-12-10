"""More than one login per AI provider: the account switcher.

Qt-free and stdlib-only. Nothing here raises to a caller except
`AccountError` from `Registry.add`, and nothing here ever reads a token
value out loud: status reads say who is signed in and on which plan.

ONE FOLDER PER ACCOUNT. Every CLI AI Hive runs keeps its login in a folder
that one environment variable moves (measured on this machine, each against
an empty folder, which reported "not signed in" while the normal one did not):

    claude 2.1.335   CLAUDE_CONFIG_DIR  .credentials.json, .claude.json, projects
                     (Anthropic documents this as "Log in with multiple
                     accounts": give each account its own config directory)
    codex 0.172      CODEX_HOME         auth.json
    grok 1.0.98      GROK_HOME          auth.json
    muse 1.4.25      XDG_CONFIG_HOME    muse/auth.json (the real muse-bin
                     ignores MUSE_AUTH_PATH; only its launcher reads that)

agy (Gemini) keeps its Google login in ONE Windows Credential Manager entry,
`gemini:antigravity` (zalando/go-keyring over wincred), and no variable moves
it. AI Hive never swaps that entry: a running agy writes its renewed token
back into the same slot and would undo the swap. Gemini is shown, never
switched (`SWITCHABLE`).

NEVER LOG OUT, NEVER COPY A LOGIN. `codex logout`, and `codex login` over an
existing login, revoke the stored refresh token on OpenAI's side first
(codex-rs/login/src/auth/manager.rs `logout_with_revoke`, cli login.rs
`clear_existing_auth_before_login`). A Codex still running on it fails its
next refresh with "you have since logged out or signed in to another
account". Refresh tokens are single use, so a copied auth.json ends in
"refresh token was already used". So AI Hive never reads a token for anything
but the usage readouts it already had, never writes, copies or deletes a login
file, and never runs a logout. Each account's own CLI signs in once, into its
own folder, in a console the user drives (`login_command`), and Sign in is
offered only to an account with no login yet.

CONVERSATIONS FOLLOW THE AGENT, NOT THE ACCOUNT. An account folder links
(directory junctions, `SHARED_DIRS`) to the main folder's conversation
folders, so switching an agent to another account resumes its conversation
(`claude --resume <id>`, `codex resume <id>`, `grok --resume <id>` look in
the linked folder), and every reader in `transcripts` that looks in the main
folder still finds what an account's agent wrote. Muse keeps its sessions in
~/.local/share/muse, which XDG_CONFIG_HOME does not move, so it needs no link.
Settings (`COPIED_FILES`) are copied once, when the account is added, so the
new login starts with the user's model, permissions and trusted folders.

A MUSE ACCOUNT MOVES ~/.config FOR EVERYTHING THE AGENT RUNS. XDG_CONFIG_HOME
also tells git where `~/.config/git` is. So the account folder links every
other folder of the real ~/.config (git, fish...) next to its own `muse`.

THE FOLDER IS NEVER DELETED. Forget drops the entry and leaves the folder,
with its login and its links, where it was. A folder holding junctions must
never go to a delete that follows them (see lanes.py: `git worktree remove`
emptied a real `.venv` through one).
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import threading
import uuid
from dataclasses import dataclass

# provider key (providers.PROVIDERS) -> the variable that moves its login
HOME_VAR = {
    "claude": "CLAUDE_CONFIG_DIR",
    "openai": "CODEX_HOME",
    "grok": "GROK_HOME",
    "muse": "XDG_CONFIG_HOME",
}
SWITCHABLE = tuple(HOME_VAR)

# folders an account links to the main folder's. `True` = a conversation
# folder, made in the main folder when it is missing, so the link exists
# before the first conversation; `False` = linked only when it exists.
SHARED_DIRS = {
    "claude": (("projects", True), ("file-history", True), ("todos", True),
               ("plans", True), ("skills", False), ("agents", False),
               ("commands", False), ("plugins", False),
               ("output-styles", False), ("hooks", False)),
    "openai": (("sessions", True), ("archived_sessions", True),
               ("rules", False), ("skills", False), ("prompts", False)),
    "grok": (("sessions", True), ("skills", False)),
    "muse": (),
}
COPIED_FILES = {
    "claude": ("settings.json", "CLAUDE.md", "keybindings.json"),
    "openai": ("config.toml", "AGENTS.md"),
    "grok": ("config.toml", "trusted_folders.toml"),
    "muse": (),
}
# muse's own files, inside <XDG_CONFIG_HOME>/muse
MUSE_COPIED = ("settings.json", "trust.json")
# Claude's global state (.claude.json) keys a new folder starts with: without
# them every launch opens the first-run theme picker, and every folder the
# user already trusted asks again.
CLAUDE_STATE_KEYS = ("hasCompletedOnboarding", "lastOnboardingVersion",
                     "theme", "bypassPermissionsModeAccepted")

REGISTRY_VERSION = 1
CREATE_NEW_CONSOLE = 0x00000010
CREATE_NO_WINDOW = 0x08000000


class AccountError(Exception):
    """An account folder could not be set up."""


@dataclass(frozen=True)
class Account:
    id: str           # "" = the provider's main login (its normal folder)
    provider: str
    label: str
    home: str         # "" for the main login

    @property
    def is_main(self) -> bool:
        return not self.id


def main_account(provider: str) -> Account:
    return Account("", provider, "Main", "")


# ----------------------------------------------------------------- paths ---

def root_dir() -> str:
    """Where AI Hive keeps the account folders and accounts.json."""
    base = (os.environ.get("LOCALAPPDATA", "").strip()
            or os.path.join(os.path.expanduser("~"), "AppData", "Local"))
    return os.path.join(base, "AIHive", "accounts")


def registry_path() -> str:
    return os.path.join(root_dir(), "accounts.json")


def main_home(provider: str) -> str:
    """The folder the CLI uses with no account picked, as the CLI itself
    resolves it from AI Hive's own environment."""
    home = os.path.expanduser("~")
    if provider == "claude":
        return (os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
                or os.path.join(home, ".claude"))
    if provider == "openai":
        return os.path.expanduser(os.environ.get("CODEX_HOME", "").strip()
                                  or os.path.join(home, ".codex"))
    if provider == "grok":
        return os.path.expanduser(os.environ.get("GROK_HOME", "").strip()
                                  or os.path.join(home, ".grok"))
    if provider == "muse":
        return (os.environ.get("XDG_CONFIG_HOME", "").strip()
                or os.path.join(home, ".config"))
    return ""


def home_of(account: Account) -> str:
    return account.home or main_home(account.provider)


def _claude_state_path(home: str, main: bool) -> str:
    """Claude's global state file: inside the config folder when
    CLAUDE_CONFIG_DIR names one, else ~/.claude.json beside ~/.claude
    (verified: an empty CLAUDE_CONFIG_DIR got its own .claude.json)."""
    if main and not os.environ.get("CLAUDE_CONFIG_DIR", "").strip():
        return os.path.join(os.path.expanduser("~"), ".claude.json")
    return os.path.join(home, ".claude.json")


def login_file(account: Account) -> str:
    """The file whose presence means this account has a login. Only its
    presence and the non-secret fields `status` names are ever read."""
    home = home_of(account)
    if account.provider == "grok" and account.is_main:
        # the main login honours GROK_AUTH_PATH, as grok itself does
        from . import grok_usage
        return str(grok_usage.auth_path())
    return {
        "claude": os.path.join(home, ".credentials.json"),
        "openai": os.path.join(home, "auth.json"),
        "grok": os.path.join(home, "auth.json"),
        "muse": os.path.join(home, "muse", "auth.json"),
    }.get(account.provider, "")


def has_login(account: Account) -> bool:
    path = login_file(account)
    return bool(path) and os.path.isfile(path)


def login_known(account: Account):
    """`has_login`, or None when the files can't tell: a Codex whose
    config.toml keeps its login in the OS keyring
    (`cli_auth_credentials_store` "keyring" or "auto") writes no auth.json.
    Files only, so a menu can ask; `cli_signed_in` asks the CLI itself."""
    if has_login(account):
        return True
    if account.provider == "openai":
        import tomllib
        try:
            with open(os.path.join(home_of(account), "config.toml"),
                      "rb") as fh:
                store = tomllib.load(fh).get("cli_auth_credentials_store")
        except (OSError, ValueError):
            store = None
        if store in ("keyring", "auto"):
            return None
    return False


# -------------------------------------------------------------- registry ---

# path -> (mtime_ns, size, Registry): launches ask on every start
_CACHE: dict = {}


class Registry:
    """accounts.json: the extra accounts and, per provider, which one new
    agents start on. The main login of each provider is implicit."""

    def __init__(self, path: str = ""):
        self.path = path or registry_path()
        self._accounts: list[Account] = []
        self._active: dict[str, str] = {}

    # ---- reading
    @classmethod
    def load(cls, path: str = "") -> "Registry":
        reg = cls(path)
        try:
            with open(reg.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return reg
        if not isinstance(data, dict):
            return reg
        seen = set()
        rows = data.get("accounts")
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                continue
            acc_id, prov = row.get("id"), row.get("provider")
            label, home = row.get("label"), row.get("home")
            if (not all(isinstance(v, str) and v
                        for v in (acc_id, prov, home))
                    or prov not in SWITCHABLE or acc_id in seen):
                continue
            seen.add(acc_id)
            reg._accounts.append(Account(acc_id, prov,
                                         label if isinstance(label, str)
                                         and label.strip() else "Account",
                                         home))
        active = data.get("active")
        if isinstance(active, dict):
            for prov, acc_id in active.items():
                if (prov in SWITCHABLE and isinstance(acc_id, str)
                        and reg.find(prov, acc_id) is not None):
                    reg._active[prov] = acc_id
        return reg

    def accounts(self, provider: str) -> list[Account]:
        """The main login first, then the added ones in the order added."""
        if provider not in SWITCHABLE:
            return [main_account(provider)]
        return [main_account(provider)] + [a for a in self._accounts
                                           if a.provider == provider]

    def find(self, provider: str, account_id: str) -> Account | None:
        if not account_id:
            return main_account(provider)
        return next((a for a in self._accounts if a.provider == provider
                     and a.id == account_id), None)

    def active(self, provider: str) -> str:
        """The account new agents of `provider` start on ("" = main)."""
        return self._active.get(provider, "")

    # ---- changing (each saves)
    def _commit(self, before) -> bool:
        """Save, or put the in-memory state back as `before` (from
        `_snapshot`): a change the file did not take must not show in the
        dialog while New Agent reads the old file."""
        if self.save():
            return True
        self._accounts, self._active = before
        return False

    def _snapshot(self):
        return list(self._accounts), dict(self._active)

    def set_active(self, provider: str, account_id: str) -> bool:
        if self.find(provider, account_id) is None:
            return False
        before = self._snapshot()
        if account_id:
            self._active[provider] = account_id
        else:
            self._active.pop(provider, None)
        return self._commit(before)

    def add(self, provider: str, label: str) -> Account:
        """A new account with its folder set up, saved. Raises AccountError
        when the folder can't be set up or the file can't be written."""
        if provider not in SWITCHABLE:
            raise AccountError(f"{provider} keeps one login per Windows user")
        acc_id = uuid.uuid4().hex[:12]
        home = os.path.join(root_dir(), f"{provider}-{acc_id}")
        prepare_home(provider, home)
        account = Account(acc_id, provider, (label or "").strip()
                          or "Account", home)
        self._accounts.append(account)
        if not self.save():
            self._accounts.remove(account)
            raise AccountError(f"could not write {self.path}")
        return account

    def rename(self, provider: str, account_id: str, label: str) -> bool:
        acc = self.find(provider, account_id)
        label = (label or "").strip()
        if acc is None or acc.is_main or not label:
            return False
        before = self._snapshot()
        i = self._accounts.index(acc)
        self._accounts[i] = Account(acc.id, acc.provider, label, acc.home)
        return self._commit(before)

    def forget(self, provider: str, account_id: str) -> bool:
        """Drop the entry. The folder stays (module docstring)."""
        acc = self.find(provider, account_id)
        if acc is None or acc.is_main:
            return False
        before = self._snapshot()
        self._accounts.remove(acc)
        if self._active.get(provider) == account_id:
            self._active.pop(provider, None)
        return self._commit(before)

    def save(self) -> bool:
        data = {"version": REGISTRY_VERSION,
                "accounts": [{"id": a.id, "provider": a.provider,
                              "label": a.label, "home": a.home}
                             for a in self._accounts],
                "active": dict(self._active)}
        tmp = f"{self.path}.tmp{os.getpid()}"
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2)
            os.replace(tmp, self.path)
        except OSError:
            try:
                os.remove(tmp)
            except OSError:
                pass
            return False
        _CACHE.pop(self.path, None)
        return True


def load(path: str = "") -> Registry:
    """`Registry.load`, kept while the file is unchanged: every agent start
    asks (`launch_env`)."""
    path = path or registry_path()
    try:
        st = os.stat(path)
        stamp = (st.st_mtime_ns, st.st_size)
    except OSError:
        stamp = None
    hit = _CACHE.get(path)
    if hit is not None and hit[0] == stamp:
        return hit[1]
    reg = Registry.load(path)
    _CACHE[path] = (stamp, reg)
    return reg


def find_account(provider: str, account_id: str) -> Account | None:
    """The account an agent records, None when the registry no longer has
    it. Reads the cached registry (`load`)."""
    return load().find(provider, account_id)


def active_account(provider: str) -> Account:
    """The login new agents of `provider` start on, which is also the one
    its usage pill reads, its catalog the pickers list, and its reviewers
    run on: one pick for all four, so the pill never shows one plan while
    the reviewers run on another. The main login when nothing else is
    picked or the pick was forgotten. Reads the cached registry (`load`)."""
    if provider not in SWITCHABLE:
        return main_account(provider)
    reg = load()
    return reg.find(provider, reg.active(provider)) or main_account(provider)


def account_env(account: Account) -> dict:
    """The variables that put a CLI on `account`: its folder variable, and
    the explicit login-file variables a CLI reads before that folder, so an
    override in AI Hive's own environment (GROK_AUTH_PATH, MUSE_AUTH_PATH)
    can't leave an extra account on the main login. {} for the main login.
    One builder for the agent's launch and the sign-in console, so the two
    can never disagree about which file is the account's."""
    if account.is_main or account.provider not in SWITCHABLE:
        return {}
    env = {HOME_VAR[account.provider]: account.home}
    if account.provider == "grok":
        env["GROK_AUTH_PATH"] = os.path.join(account.home, "auth.json")
    elif account.provider == "muse":
        env["MUSE_AUTH_PATH"] = os.path.join(account.home, "muse", "auth.json")
    return env


def launch_env(provider: str, account_id: str, registry=None) -> dict:
    """The variables an agent of `provider` on `account_id` starts with:
    {} for the main login, and for an account the registry no longer has
    (the caller says so on the card, `TerminalAgent.start`)."""
    if not account_id or provider not in SWITCHABLE:
        return {}
    acc = (registry or load()).find(provider, account_id)
    if acc is None:
        return {}
    return account_env(acc)


# ----------------------------------------------------------- folder setup ---

def _make_junction(src: str, dst: str) -> None:
    from .lanes import _make_junction as make
    make(src, dst)


def prepare_home(provider: str, home: str, source: str = "") -> None:
    """Set up a new account folder: links to the main folder's shared
    folders, a copy of its settings. Never touches a login file. Raises
    AccountError on a link that could not be made."""
    source = source or main_home(provider)
    try:
        os.makedirs(home, exist_ok=True)
    except OSError as exc:
        raise AccountError(f"could not create {home}: {exc}") from exc
    if provider == "muse":
        _prepare_muse(home, source)
        return
    for name, conversation in SHARED_DIRS.get(provider, ()):
        src, dst = os.path.join(source, name), os.path.join(home, name)
        if os.path.lexists(dst):
            continue
        if not os.path.isdir(src):
            if not conversation:
                continue
            try:
                os.makedirs(src, exist_ok=True)
            except OSError as exc:
                raise AccountError(f"could not create {src}: {exc}") from exc
        try:
            _make_junction(src, dst)
        except OSError as exc:
            raise AccountError(f"could not link {dst}: {exc}") from exc
    for name in COPIED_FILES.get(provider, ()):
        _copy_once(os.path.join(source, name), os.path.join(home, name))
    if provider == "claude":
        _seed_claude_state(home, source)


def _copy_once(src: str, dst: str) -> None:
    if os.path.isfile(src) and not os.path.exists(dst):
        try:
            shutil.copyfile(src, dst)
        except OSError:
            pass        # a missing copy only means the CLI's own defaults


def _prepare_muse(home: str, config: str) -> None:
    own = os.path.join(home, "muse")
    os.makedirs(own, exist_ok=True)
    for name in MUSE_COPIED:
        _copy_once(os.path.join(config, "muse", name), os.path.join(own, name))
    try:
        entries = list(os.scandir(config))
    except OSError:
        entries = []
    for entry in entries:
        if entry.name.lower() == "muse" or not entry.is_dir():
            continue
        dst = os.path.join(home, entry.name)
        if os.path.lexists(dst):
            continue
        try:
            _make_junction(entry.path, dst)
        except OSError as exc:
            raise AccountError(f"could not link {dst}: {exc}") from exc


def _seed_claude_state(home: str, source: str) -> None:
    """A new folder's .claude.json, written once BEFORE its first login so
    the login merges into it: onboarding done, the theme, and the folders the
    user already trusted. Nothing about the account itself."""
    dst = os.path.join(home, ".claude.json")
    if os.path.exists(dst):
        return
    main = os.path.normcase(os.path.normpath(source)) == os.path.normcase(
        os.path.normpath(main_home("claude")))
    try:
        with open(_claude_state_path(source, main), "r",
                  encoding="utf-8") as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        return
    if not isinstance(state, dict):
        return
    seed = {k: state[k] for k in CLAUDE_STATE_KEYS if k in state}
    projects = state.get("projects")
    if isinstance(projects, dict):
        trusted = {path: {"hasTrustDialogAccepted": True}
                   for path, row in projects.items()
                   if isinstance(row, dict)
                   and row.get("hasTrustDialogAccepted") is True}
        if trusted:
            seed["projects"] = trusted
    if not seed:
        return
    try:
        with open(dst, "w", encoding="utf-8") as fh:
            json.dump(seed, fh, indent=2)
    except OSError:
        pass


# ----------------------------------------------------------------- status ---

@dataclass(frozen=True)
class Status:
    signed_in: bool
    who: str = ""       # e-mail address, when the CLI keeps one
    plan: str = ""      # "pro", "plus", "go"...
    note: str = ""      # why it reads as it does, for a tooltip


def _json(path: str):
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _jwt_claims(token) -> dict:
    """The payload of a JWT (an id token, never sent anywhere), {} on any
    failure. Signature not checked: it only labels the account."""
    if not isinstance(token, str) or token.count(".") < 2:
        return {}
    part = token.split(".")[1]
    try:
        data = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part)
                                                                % 4)))
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def status(account: Account, runner=None) -> Status:
    """Who `account` is signed in as, from the CLI's own files (no network,
    no CLI started, except Gemini's credential-entry lookup). Never raises."""
    try:
        return _status(account, runner)
    except Exception as exc:  # noqa: BLE001 - a status read is data
        return Status(False, note=f"could not read ({type(exc).__name__})")


def _status(account: Account, runner) -> Status:
    prov = account.provider
    if prov == "gemini":
        return gemini_status(runner)
    home = home_of(account)
    if not has_login(account):
        return Status(False, note="not signed in")
    if prov == "claude":
        creds = _json(login_file(account)) or {}
        oauth = creds.get("claudeAiOauth") if isinstance(creds, dict) else None
        if not isinstance(oauth, dict):
            return Status(False, note="no Claude subscription login here")
        state = _json(_claude_state_path(home, account.is_main)) or {}
        acct = state.get("oauthAccount") if isinstance(state, dict) else None
        who = acct.get("emailAddress", "") if isinstance(acct, dict) else ""
        return Status(True, who=str(who or ""),
                      plan=str(oauth.get("subscriptionType") or ""))
    if prov == "openai":
        auth = _json(login_file(account)) or {}
        tokens = auth.get("tokens") if isinstance(auth, dict) else None
        if not isinstance(tokens, dict):
            if isinstance(auth, dict) and auth.get("OPENAI_API_KEY"):
                return Status(True, plan="API key")
            return Status(False, note="not signed in")
        claims = _jwt_claims(tokens.get("id_token"))
        info = claims.get("https://api.openai.com/auth")
        plan = (info.get("chatgpt_plan_type", "")
                if isinstance(info, dict) else "")
        return Status(True, who=str(claims.get("email") or ""),
                      plan=str(plan or ""))
    if prov == "grok":
        auth = _json(login_file(account)) or {}
        rows = [v for v in (auth.values() if isinstance(auth, dict) else ())
                if isinstance(v, dict) and v.get("key")]
        if not rows:
            return Status(False, note="not signed in")
        return Status(True, who=str(rows[0].get("email") or ""))
    if prov == "muse":
        auth = _json(login_file(account)) or {}
        meta = (auth.get("providers") or {}).get("meta") \
            if isinstance(auth, dict) else None
        if not isinstance(meta, dict):
            return Status(False, note="not signed in")
        return Status(True, who=str(meta.get("user_email") or ""),
                      note="" if meta.get("subs_active", True)
                      else "no active subscription")
    return Status(False)


def claude_extra_usage(account: Account) -> bool:
    """Whether a Claude login has extra usage turned on (its global state's
    oauthAccount.hasExtraUsageEnabled, which the CLI refreshes from the
    profile). False when unknown. Never raises."""
    if account.provider != "claude":
        return False
    state = _json(_claude_state_path(home_of(account), account.is_main))
    acct = state.get("oauthAccount") if isinstance(state, dict) else None
    return isinstance(acct, dict) and acct.get("hasExtraUsageEnabled") is True


GEMINI_CREDENTIAL = "gemini:antigravity"


def _run(argv: list, timeout: float = 10.0) -> tuple[int, str]:
    try:
        res = subprocess.run(argv, capture_output=True, text=True,
                             errors="replace", stdin=subprocess.DEVNULL,
                             timeout=timeout,
                             creationflags=CREATE_NO_WINDOW
                             if os.name == "nt" else 0)
    except (OSError, subprocess.SubprocessError):
        return -1, ""
    return res.returncode, res.stdout or ""


def gemini_status(runner=None) -> Status:
    """Whether agy has its Google login: the Credential Manager entry's
    NAME only (`cmdkey /list:<target>` never prints the secret)."""
    code, out = (runner or _run)(["cmdkey", f"/list:{GEMINI_CREDENTIAL}"])
    if code != 0 and not out:
        return Status(False, note="could not ask Windows Credential Manager")
    signed = GEMINI_CREDENTIAL.lower() in out.lower()
    return Status(signed, note="" if signed else "not signed in")


# ------------------------------------------------------------------ login ---

LOGIN_ARGS = {
    "claude": ["auth", "login"],
    "openai": ["login"],
    "grok": ["login"],
    "muse": ["login"],
}


def login_command(account: Account, program: str) -> str:
    """The console command line that signs `account` in: `cmd /k` keeps the
    window open on the CLI's last words. The extra outer quotes are cmd's
    own rule: with /k it strips the first and the last quote of the line,
    so a program path with a space stays whole."""
    inner = subprocess.list2cmdline([program] + LOGIN_ARGS[account.provider])
    return f'cmd.exe /k "{inner}"'


def login_env(account: Account, base_env: dict) -> dict:
    """`base_env` (the caller's agent environment, nested-session markers
    already stripped) with the account's folder variable set."""
    env = dict(base_env)
    env.update(account_env(account))
    return env


# (provider, account id) -> the sign-in console AI Hive opened, kept for
# the whole run (not per dialog): a second console for the same account
# would sign in over the first. `_RESERVED` while one is being checked and
# opened (off the GUI thread, from any dialog), under `_LOGIN_LOCK`.
_LOGIN_PROCS: dict = {}
_RESERVED = object()
_LOGIN_LOCK = threading.Lock()

# what `codex login status` / `claude auth status` print when there is no
# login (codex 0.172, claude 2.1.335)
_CODEX_SIGNED_OUT = "not logged in"


def login_open(account: Account) -> bool:
    """A sign-in console AI Hive opened for `account` is still open."""
    proc = _LOGIN_PROCS.get((account.provider, account.id))
    if proc is None:
        return False
    if proc is _RESERVED:
        return True
    try:
        running = proc.poll() is None
    except Exception:  # noqa: BLE001 - a dead handle is a closed console
        running = False
    if not running:
        _LOGIN_PROCS.pop((account.provider, account.id), None)
    return running


def cli_signed_in(account: Account, program: str, base_env: dict,
                  runner=None):
    """Ask the CLI itself, with the account's variables, whether it has a
    login: True, False, or None when it can't tell. The files `has_login`
    reads are not the whole story (Codex can keep its login in the OS
    keyring, `cli_auth_credentials_store`). Claude and Codex only; the
    others keep theirs in the file `account_env` pins."""
    env = login_env(account, base_env)
    if account.provider == "openai":
        code, out = (runner or _run_env)([program, "login", "status"], env)
        text = out.lower()
        if _CODEX_SIGNED_OUT in text:
            return False
        return True if code == 0 and "logged in" in text else None
    if account.provider == "claude":
        code, out = (runner or _run_env)([program, "auth", "status"], env)
        try:
            data = json.loads(out)
        except ValueError:
            return None
        if isinstance(data, dict) and isinstance(data.get("loggedIn"), bool):
            return data["loggedIn"]
        return None
    return None


def _run_env(argv: list, env: dict, timeout: float = 20.0) -> tuple[int, str]:
    try:
        res = subprocess.run(argv, capture_output=True, text=True,
                             errors="replace", stdin=subprocess.DEVNULL,
                             timeout=timeout, env=env,
                             creationflags=CREATE_NO_WINDOW
                             if os.name == "nt" else 0)
    except (OSError, subprocess.SubprocessError):
        return -1, ""
    return res.returncode, (res.stdout or "") + (res.stderr or "")


def start_login(account: Account, program: str, base_env: dict,
                popen=None, runner=None) -> str:
    """Open a console window running the account's own sign-in. Returns ""
    or why not. AI Hive does not watch it: the dashboard reads the login
    file again. Whether there is a login is asked HERE, right before the
    launch, of the file and of the CLI itself, never trusted from a status
    read seconds old: a sign-in over a login revokes it (Codex), and every
    agent on it fails its next refresh. Only an account added here: the
    main login belongs to the CLI, whose own settings AI Hive can't fully
    see, so it is signed in from the CLI itself."""
    if account.provider not in LOGIN_ARGS:
        return "this provider signs in inside its own CLI"
    if account.is_main:
        return "sign the main login in from the CLI itself"
    if not program:
        return "its CLI was not found"
    key = (account.provider, account.id)
    with _LOGIN_LOCK:
        if login_open(account):
            return ("its sign-in window is still open: finish it there, or "
                    "close it to start another")
        _LOGIN_PROCS[key] = _RESERVED
    proc = None
    try:
        why, proc = _start_login(account, program, base_env, popen, runner)
    finally:
        with _LOGIN_LOCK:
            if proc is not None and hasattr(proc, "poll"):
                _LOGIN_PROCS[key] = proc
            else:
                _LOGIN_PROCS.pop(key, None)
    return why


def _start_login(account, program, base_env, popen, runner):
    """`start_login` past its reservation: ("" or why, console or None)."""
    if has_login(account):
        return "it is signed in already", None
    cli = cli_signed_in(account, program, base_env, runner)
    if cli is True:
        return "it is signed in already", None
    if cli is None and account.provider in ("claude", "openai"):
        return "AI Hive could not tell whether it is signed in", None
    home = home_of(account)
    # a CLI installed but never run has no folder yet: the console starts
    # in the profile folder and the CLI makes its own
    cwd = home if os.path.isdir(home) else os.path.expanduser("~")
    try:
        proc = (popen or subprocess.Popen)(
            login_command(account, program),
            env=login_env(account, base_env), cwd=cwd,
            creationflags=CREATE_NEW_CONSOLE if os.name == "nt" else 0)
    except OSError as exc:
        return f"it could not start ({exc})", None
    return "", proc


# ------------------------------------------------------------------ usage ---

def fetch_usage(account: Account):
    """The account's plan usage, from the same readers as the top bar's
    pills, pointed at the account's folder. Network: call off the GUI
    thread. Never raises."""
    home = account.home
    try:
        if account.provider == "claude":
            from . import claude_usage
            return claude_usage.fetch(config_dir=home)
        if account.provider == "openai":
            from . import codex_usage
            return codex_usage.fetch(home=home)
        if account.provider == "grok":
            from . import grok_usage
            return (grok_usage.fetch_account(home) if home
                    else grok_usage.fetch())
        if account.provider == "muse":
            from . import muse_usage
            return muse_usage.fetch(config_home=home)
        if account.provider == "gemini":
            from . import gemini_usage
            return gemini_usage.fetch()
    except Exception:  # noqa: BLE001 - a usage read is data
        return None
    return None


USAGE_ERRORS = {
    "no-auth": "not signed in",
    "expired": "login idle; it renews when an agent uses it",
    "no-limits": "no limits reported",
    # the provider's rate limit on the usage endpoint itself: the top bar's
    # pills read the picked logins on their own timer
    "http 429": "asked too often; Refresh in a minute",
}


def usage_text(usage) -> str:
    """'5h 23%, 7d 40%', or why there is no number."""
    if usage is None:
        return ""
    limits = getattr(usage, "limits", ()) or ()
    parts = []
    for limit in limits:
        name = getattr(limit, "short", "")
        if not name and hasattr(limit, "window_labels"):
            try:
                name = limit.window_labels()[0]
            except Exception:  # noqa: BLE001
                name = ""
        name = name or getattr(limit, "kind", "") or ""
        pct = getattr(limit, "percent", None)
        if isinstance(pct, (int, float)):
            # Muse's weekly number carried from an earlier reading
            # (muse_usage THE QUIET WINDOW): say so, it is not this poll's
            last = " last known" if getattr(limit, "as_of", None) else ""
            parts.append(f"{name} {pct:.0f}%{last}".strip())
    if parts:
        return ", ".join(parts)
    err = getattr(usage, "error", "") or ""
    return USAGE_ERRORS.get(err, f"can't read ({err})" if err else "")
