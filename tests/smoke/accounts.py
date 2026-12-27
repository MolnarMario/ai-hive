"""Accounts and Integrations (app/accounts.py): more than one login per AI
provider, each in a folder of its own, and switching agents between them."""

import base64
import json
import os
import tempfile
import time
from pathlib import Path

from .harness import SCRATCH_CWD, check, run_stubbed_review


def _clear_registry():
    """Every test here writes the sandbox's accounts.json; none may leave it
    for a later test in the same process (New Agent would grow a picker)."""
    from app import accounts
    try:
        os.remove(accounts.registry_path())
    except OSError:
        pass
    accounts._CACHE.clear()


def _jwt(claims: dict) -> str:
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode()
    return "e30." + body.rstrip("=") + ".sig"


def _fixture_mains(home: Path) -> dict:
    """Main folders for every provider, with a login and settings in each.
    Returns the secret strings, which must never be copied or shown."""
    secrets = {"claude": "sk-ant-oat-SECRET-CLAUDE",
               "codex": "SECRET-CODEX-ACCESS",
               "grok": "SECRET-GROK-KEY",
               "muse": "SECRET-MUSE-TOKEN"}
    claude = home / ".claude"
    (claude / "projects" / "C--x").mkdir(parents=True, exist_ok=True)
    (claude / "projects" / "C--x" / "abc.jsonl").write_text("{}\n")
    (claude / "skills").mkdir(exist_ok=True)
    (claude / "settings.json").write_text('{"model": "opus"}')
    (claude / ".credentials.json").write_text(json.dumps(
        {"claudeAiOauth": {"accessToken": secrets["claude"],
                           "refreshToken": "r", "subscriptionType": "pro"}}))
    (home / ".claude.json").write_text(json.dumps({
        "hasCompletedOnboarding": True, "theme": "dark",
        "oauthAccount": {"emailAddress": "main@example.com"},
        "userID": "secret-user-id",
        "projects": {"C:/trusted": {"hasTrustDialogAccepted": True,
                                    "allowedTools": ["Bash"]},
                     "C:/untrusted": {"hasTrustDialogAccepted": False}}}))
    codex = home / ".codex"
    codex.mkdir(exist_ok=True)
    (codex / "config.toml").write_text('model = "gpt-6"\n')
    (codex / "auth.json").write_text(json.dumps(
        {"auth_mode": "chatgpt", "tokens": {
            "access_token": secrets["codex"], "refresh_token": "rt",
            "id_token": _jwt({"email": "main@example.com",
                              "https://api.openai.com/auth":
                                  {"chatgpt_plan_type": "plus"}})}}))
    grok = home / ".grok"
    grok.mkdir(exist_ok=True)
    (grok / "config.toml").write_text("x = 1\n")
    (grok / "auth.json").write_text(json.dumps(
        {"https://auth.x.ai::c": {"key": secrets["grok"],
                                  "email": "grok@example.com"}}))
    config = home / ".config"
    (config / "muse").mkdir(parents=True, exist_ok=True)
    (config / "git").mkdir(exist_ok=True)
    (config / "git" / "ignore").write_text("*.log\n")
    (config / "muse" / "settings.json").write_text("{}")
    (config / "muse" / "auth.json").write_text(json.dumps(
        {"providers": {"meta": {"access_token": secrets["muse"],
                                "user_email": "muse@example.com",
                                "subs_active": True}}}))
    return secrets


def test_account_folders_share_conversations_not_logins():
    """An added account's folder links the main folder's conversation
    folders, copies its settings once, seeds Claude's onboarding and trusted
    folders, and never holds a copy of the main login."""
    from app import accounts, lanes

    _clear_registry()
    home = Path(os.path.expanduser("~"))
    secrets = _fixture_mains(home)
    try:
        reg = accounts.Registry.load()
        a = reg.add("claude", "Work")
        root = Path(a.home)
        check("accounts: claude folder made under LOCALAPPDATA\\AIHive",
              root.is_dir() and str(root).startswith(accounts.root_dir()))
        check("accounts: claude projects is a junction to the main one",
              lanes.is_junction(str(root / "projects"))
              and (root / "projects" / "C--x" / "abc.jsonl").is_file())
        check("accounts: claude skills linked when it exists",
              lanes.is_junction(str(root / "skills")))
        check("accounts: claude conversation folders made in main first",
              (home / ".claude" / "file-history").is_dir()
              and lanes.is_junction(str(root / "file-history")))
        check("accounts: claude settings copied",
              (root / "settings.json").read_text() == '{"model": "opus"}')
        check("accounts: claude login NOT copied",
              not (root / ".credentials.json").exists())
        seed = json.loads((root / ".claude.json").read_text())
        check("accounts: claude state seeded with onboarding and theme",
              seed.get("hasCompletedOnboarding") is True
              and seed.get("theme") == "dark")
        check("accounts: only trusted folders carried, trust only",
              seed.get("projects") == {"C:/trusted":
                                       {"hasTrustDialogAccepted": True}})
        check("accounts: no account identity in the seed",
              "oauthAccount" not in seed and "userID" not in seed)

        c = reg.add("openai", "Go")
        croot = Path(c.home)
        check("accounts: codex sessions linked, config copied, no auth",
              lanes.is_junction(str(croot / "sessions"))
              and (croot / "config.toml").is_file()
              and not (croot / "auth.json").exists())
        g = reg.add("grok", "Second")
        groot = Path(g.home)
        check("accounts: grok sessions linked, config copied, no auth",
              lanes.is_junction(str(groot / "sessions"))
              and (groot / "config.toml").is_file()
              and not (groot / "auth.json").exists())
        m = reg.add("muse", "Two")
        mroot = Path(m.home)
        check("accounts: muse gets its own muse folder with settings",
              (mroot / "muse" / "settings.json").is_file()
              and not (mroot / "muse" / "auth.json").exists())
        check("accounts: muse folder links the rest of ~/.config (git)",
              lanes.is_junction(str(mroot / "git"))
              and (mroot / "git" / "ignore").read_text() == "*.log\n")
        try:
            reg.add("gemini", "x")
            ok = False
        except accounts.AccountError:
            ok = True
        check("accounts: gemini can't get a second account", ok)

        every = "".join(p.read_text(errors="ignore")
                        for r in (root, croot, groot, mroot)
                        for p in r.rglob("*")
                        if p.is_file() and not any(
                            lanes.is_junction(str(q)) for q in p.parents
                            if str(q).startswith(str(r))))
        check("accounts: no secret from a main login in any account folder",
              not any(s in every for s in secrets.values()))

        # forget keeps the folder; the main login can't be forgotten
        check("accounts: forget drops the entry",
              reg.forget("grok", g.id) and reg.find("grok", g.id) is None)
        check("accounts: forget keeps the folder and its links",
              groot.is_dir() and lanes.is_junction(str(groot / "sessions")))
        check("accounts: the main login can't be forgotten or renamed",
              not reg.forget("claude", "") and not reg.rename("claude", "",
                                                              "x"))
    finally:
        _clear_registry()


def test_account_registry_and_launch_env():
    """accounts.json round-trips, skips malformed rows, and gives an agent
    only its account's folder variable."""
    from app import accounts

    _clear_registry()
    try:
        path = accounts.registry_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "accounts": [
                {"id": "a1", "provider": "openai", "label": "Go",
                 "home": "C:/acc/a1"},
                {"id": "a1", "provider": "openai", "label": "dup",
                 "home": "C:/acc/dup"},
                {"id": "b2", "provider": "gemini", "label": "no",
                 "home": "C:/acc/b2"},
                {"id": 5, "provider": "claude", "home": "x"},
                "junk",
                {"id": "c3", "provider": "claude", "label": "  ",
                 "home": "C:/acc/c3"}],
                "active": {"openai": "a1", "claude": "gone",
                           "grok": 3}}, fh)
        reg = accounts.load()
        check("registry: valid rows only, duplicates dropped",
              [a.id for a in reg.accounts("openai")] == ["", "a1"]
              and [a.id for a in reg.accounts("claude")] == ["", "c3"]
              and reg.accounts("gemini") == [accounts.main_account("gemini")])
        check("registry: a blank label reads as Account",
              reg.find("claude", "c3").label == "Account")
        check("registry: active only for a known account",
              reg.active("openai") == "a1" and reg.active("claude") == ""
              and reg.active("grok") == "")
        check("registry: launch_env main login is empty",
              accounts.launch_env("openai", "") == {})
        check("registry: launch_env sets only the folder variable",
              accounts.launch_env("openai", "a1")
              == {"CODEX_HOME": "C:/acc/a1"}
              and accounts.launch_env("claude", "c3")
              == {"CLAUDE_CONFIG_DIR": "C:/acc/c3"})
        check("registry: a forgotten account launches on the main login",
              accounts.launch_env("openai", "zz") == {}
              and accounts.find_account("openai", "zz") is None)
        check("registry: a provider with no accounts gets nothing",
              accounts.launch_env("gemini", "b2") == {})
        check("registry: muse moves XDG_CONFIG_HOME",
              accounts.HOME_VAR["muse"] == "XDG_CONFIG_HOME")
        g = accounts.Account("g", "grok", "G", "C:/acc/g")
        check("registry: grok pins GROK_AUTH_PATH beside GROK_HOME",
              accounts.account_env(g) == {
                  "GROK_HOME": "C:/acc/g",
                  "GROK_AUTH_PATH": os.path.join("C:/acc/g", "auth.json")})
        check("registry: set_active saves",
              reg.set_active("claude", "c3")
              and accounts.Registry.load().active("claude") == "c3")
        check("registry: rename saves",
              reg.rename("openai", "a1", "Codex Go")
              and accounts.load().find("openai", "a1").label == "Codex Go")
        check("registry: load caches until the file changes",
              accounts.load() is accounts.load())
        real_save = reg.save
        reg.save = lambda: False
        try:
            moved = reg.set_active("openai", "")
            renamed = reg.rename("openai", "a1", "Other")
            forgot = reg.forget("openai", "a1")
        finally:
            reg.save = real_save
        check("registry: a change the file did not take is rolled back",
              not moved and not renamed and not forgot
              and reg.active("openai") == "a1"
              and reg.find("openai", "a1").label == "Codex Go")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write('{"accounts": 5, "active": {}}')
        accounts._CACHE.clear()
        check("registry: an accounts field that is not a list is no accounts",
              accounts.load().accounts("openai") == [
                  accounts.main_account("openai")])
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("{broken")
        accounts._CACHE.clear()
        check("registry: an unreadable file is just no accounts",
              accounts.load().accounts("openai") == [
                  accounts.main_account("openai")])
    finally:
        _clear_registry()


def test_account_status_reads_never_show_tokens():
    """Status says who and which plan from the CLIs' own files, never a
    token; Gemini asks only for the credential entry's name."""
    from app import accounts

    _clear_registry()
    home = Path(os.path.expanduser("~"))
    secrets = _fixture_mains(home)
    try:
        sts = {p: accounts.status(accounts.main_account(p))
               for p in accounts.SWITCHABLE}
        check("status: claude main login, e-mail and plan",
              sts["claude"].signed_in and sts["claude"].who
              == "main@example.com" and sts["claude"].plan == "pro")
        check("status: codex plan read from the id token",
              sts["openai"].signed_in and sts["openai"].plan == "plus"
              and sts["openai"].who == "main@example.com")
        check("status: grok and muse e-mails",
              sts["grok"].who == "grok@example.com"
              and sts["muse"].who == "muse@example.com")
        check("status: no token in any status",
              not any(s in repr(sts) for s in secrets.values()))
        reg = accounts.Registry.load()
        acc = reg.add("openai", "Empty")
        st = accounts.status(acc)
        check("status: a new account is not signed in",
              not st.signed_in and not accounts.has_login(acc))
        calls = []

        def runner(argv):
            calls.append(argv)
            return 0, "Target: LegacyGeneric:target=gemini:antigravity\n"
        g = accounts.status(accounts.main_account("gemini"), runner)
        check("status: gemini signed in from the entry name",
              g.signed_in and calls == [["cmdkey",
                                         "/list:gemini:antigravity"]])
        g2 = accounts.status(accounts.main_account("gemini"),
                             lambda argv: (1, "* NONE *"))
        check("status: gemini not signed in without the entry",
              not g2.signed_in)

        class Usage:
            limits = ()
            error = "expired"
        check("usage text: an idle login explained",
              "renews" in accounts.usage_text(Usage()))

        class L:
            short = "5h"
            percent = 23.4
        class U2:
            limits = (L(),)
            error = ""
        check("usage text: limits listed", accounts.usage_text(U2())
              == "5h 23%")
    finally:
        _clear_registry()


def test_account_usage_readers_take_a_folder():
    """Each usage reader reads an account's own folder when given one, and
    no GROK_AUTH_PATH of AI Hive's own may redirect it."""
    from app import claude_usage, codex_usage, grok_usage, muse_usage

    tmp = tempfile.mkdtemp(prefix="ai-hive-acc-usage-")
    check("usage: claude credentials in the given folder",
          claude_usage.credentials_path(tmp) == Path(tmp)
          / ".credentials.json")
    check("usage: codex auth in the given folder",
          codex_usage.auth_path(tmp) == Path(tmp) / "auth.json")
    was = os.environ.get("GROK_AUTH_PATH")
    os.environ["GROK_AUTH_PATH"] = os.path.join(tmp, "elsewhere.json")
    try:
        check("usage: grok auth in the given folder, env ignored",
              grok_usage.auth_path(tmp) == Path(tmp) / "auth.json")
    finally:
        if was is None:
            os.environ.pop("GROK_AUTH_PATH", None)
        else:
            os.environ["GROK_AUTH_PATH"] = was
    check("usage: muse auth under the given config home",
          muse_usage.auth_path(tmp) == os.path.join(tmp, "muse", "auth.json"))
    # no login in the folder: no request is sent, the reading says why
    check("usage: empty folders read as no login without a request",
          claude_usage.fetch(config_dir=tmp).error == "no-auth"
          and codex_usage.fetch(home=tmp).error == "no-auth"
          and grok_usage.fetch_account(tmp).error == "no-auth"
          and muse_usage.fetch(config_home=tmp).error == "no-auth")


def test_account_login_console():
    """Sign in runs the CLI's own login in a new console, with the account's
    folder variable and cmd's quoting for a path with a space, and never
    over a login that is already there."""
    from app import accounts

    acc = accounts.Account("x1", "openai", "Go", r"C:\acc\x1")
    cmd = accounts.login_command(acc, r"C:\Program Files\codex\codex.exe")
    check("login: cmd /k with outer quotes around a quoted program",
          cmd == 'cmd.exe /k ""C:\\Program Files\\codex\\codex.exe" login"',
          cmd)
    seen = {}

    class Proc:
        running = True

        def poll(self):
            return None if self.running else 0

    def popen(line, **kw):
        seen.update(kw)
        seen["line"] = line
        seen["proc"] = Proc()
        return seen["proc"]

    asked = []
    cli = {"out": (0, "Not logged in")}

    def runner(argv, env):
        asked.append((argv, env))
        return cli["out"]
    tmp = tempfile.mkdtemp(prefix="ai-hive-acc-login-")
    acc = accounts.Account("x1", "openai", "Go", tmp)
    why = accounts.start_login(acc, "codex.exe", {"PATH": "p"}, popen=popen,
                               runner=runner)
    proc = seen.pop("proc", None)
    check("login: new console, own folder variable, base env kept",
          why == "" and seen["env"] == {"PATH": "p", "CODEX_HOME": tmp}
          and seen["creationflags"] == accounts.CREATE_NEW_CONSOLE
          and seen["cwd"] == tmp)
    check("login: the CLI itself is asked first, on the account's folder",
          asked and asked[0][0] == ["codex.exe", "login", "status"]
          and asked[0][1].get("CODEX_HOME") == tmp)
    seen.clear()
    why = accounts.start_login(acc, "codex.exe", {}, popen=popen,
                               runner=runner)
    key = (acc.provider, acc.id)
    accounts._LOGIN_PROCS[key] = accounts._RESERVED
    held = accounts.start_login(acc, "codex.exe", {}, popen=popen,
                                runner=runner)
    accounts._LOGIN_PROCS[key] = proc
    check("login: refused while another dialog's check holds the account",
          held and not seen)
    check("login: no second console while the first is open",
          why and not seen and accounts.login_open(acc))
    proc.running = False
    check("login: a closed console frees the account",
          not accounts.login_open(acc))
    cli["out"] = (0, "Logged in using ChatGPT")
    why = accounts.start_login(acc, "codex.exe", {}, popen=popen,
                               runner=runner)
    check("login: refused when the CLI says it is signed in (keyring)",
          why and not seen)
    cli["out"] = (-1, "")
    why = accounts.start_login(acc, "codex.exe", {}, popen=popen,
                               runner=runner)
    check("login: refused when the CLI can't say", why and not seen)
    cli["out"] = (0, "Not logged in")
    Path(tmp, "auth.json").write_text("{}")
    why = accounts.start_login(acc, "codex.exe", {}, popen=popen,
                               runner=runner)
    check("login: refused over an existing login, looked at right before",
          why and not seen)
    c = accounts.Account("c1", "claude", "C", tmp)
    check("login: claude's auth status JSON is read",
          accounts.cli_signed_in(c, "claude.exe", {}, runner=lambda a, e:
                                 (0, '{"loggedIn": true}')) is True
          and accounts.cli_signed_in(c, "claude.exe", {}, runner=lambda a, e:
                                     (1, '{"loggedIn": false}')) is False
          and accounts.cli_signed_in(c, "claude.exe", {}, runner=lambda a, e:
                                     (0, "garbage")) is None)
    gone = accounts.Account("x2", "grok", "G", os.path.join(tmp, "missing"))
    accounts.start_login(gone, "grok.exe", {}, popen=popen, runner=runner)
    check("login: a missing folder starts the console in the profile",
          seen.get("cwd") == os.path.expanduser("~"))
    check("login: grok pins its auth file over an inherited override",
          seen["env"].get("GROK_AUTH_PATH") == os.path.join(
              gone.home, "auth.json")
          and seen["env"].get("GROK_HOME") == gone.home)
    check("login: launch and sign-in build the same variables",
          accounts.login_env(gone, {}) == accounts.account_env(gone))
    seen.clear()
    check("login: the main login is signed in from its own CLI",
          accounts.start_login(accounts.main_account("muse"), "muse.exe",
                               {}, popen=popen, runner=runner) != ""
          and not seen)
    check("login: the main login sets no folder variable",
          accounts.login_env(accounts.main_account("muse"), {"A": "1"})
          == {"A": "1"})
    check("login: gemini has no sign-in here",
          accounts.start_login(accounts.main_account("gemini"), "agy",
                               {}, popen=popen) != "")


def test_agent_account_saved_and_launched():
    """The agent's account survives the session file, the degraded save
    record and Ctrl+Shift+T, and the launch env carries its folder."""
    from PySide6.QtWidgets import QApplication
    from app import accounts, pty_worker
    from app.process_worker import (AgentKind, AgentSpec, build_spec,
                                    setup_template, spec_from_template)
    from app.workspace_manager import WorkspaceManager

    QApplication.instance() or QApplication([])
    _clear_registry()
    try:
        reg = accounts.Registry.load()
        acc = reg.add("claude", "Work")
        spec = build_spec(AgentKind.CLAUDE, "A", cwd=SCRATCH_CWD)
        spec.account = acc.id
        back = AgentSpec.from_dict(spec.to_dict())
        check("agent account: to_dict/from_dict round trip",
              back.account == acc.id)
        bad = dict(spec.to_dict(), account=["x"])
        check("agent account: a non-string reads as the main login",
              AgentSpec.from_dict(bad).account == "")
        old = {k: v for k, v in spec.to_dict().items() if k != "account"}
        check("agent account: a file from before reads as the main login",
              AgentSpec.from_dict(old).account == "")
        tmpl = setup_template(spec)
        again = spec_from_template(tmpl, "B", SCRATCH_CWD)
        check("agent account: Ctrl+Shift+T repeats the account",
              again is not None and again.account == acc.id)

        mgr = WorkspaceManager()
        ws = mgr.create_workspace("Acc", SCRATCH_CWD)
        agent = mgr.add_terminal(ws.id, spec, autostart=False)
        dirty = []
        mgr.dirty.connect(lambda: dirty.append(1))
        check("agent account: set_agent_account marks the session dirty",
              mgr.set_agent_account(ws.id, agent.id, "") and dirty
              and agent.spec.account == "")
        mgr.set_agent_account(ws.id, agent.id, acc.id)
        saved = mgr._agent_dict(agent)
        check("agent account: saved with the agent",
              saved.get("account") == acc.id)
        real = agent.spec.to_dict

        def boom():
            raise TypeError("x")
        agent.spec.to_dict = boom
        try:
            degraded = mgr._agent_dict_safe(agent)
        finally:
            agent.spec.to_dict = real
        check("agent account: kept by the degraded save record",
              degraded is not None and degraded.get("account") == acc.id)

        # the spawn's env: capture what PtyProcess.spawn is handed
        captured = {}

        class FakePty:
            @staticmethod
            def spawn(cmd, dimensions=None, cwd=None, env=None):
                captured["env"] = env
                raise OSError("not in tests")
        real_pty = getattr(pty_worker, "PtyProcess", None)
        real_conpty = pty_worker.HAS_CONPTY
        pty_worker.PtyProcess = FakePty
        pty_worker.HAS_CONPTY = True
        try:
            s2 = build_spec(AgentKind.CLAUDE, "C", cwd=SCRATCH_CWD)
            s2.account = acc.id
            s2.program = "cmd.exe"        # never a real AI CLI in the suite
            worker = pty_worker.PtyWorker(s2)
            worker.start()
        finally:
            pty_worker.PtyProcess = real_pty
            pty_worker.HAS_CONPTY = real_conpty
        env = captured.get("env") or {}
        check("agent account: the child starts with the account's folder",
              env.get("CLAUDE_CONFIG_DIR") == acc.home)
        check("agent account: nested-session markers still stripped",
              not any(k.upper().startswith("CLAUDECODE") for k in env))
        mgr.remove_terminal(ws.id, agent.id)
    finally:
        _clear_registry()


def test_switch_agent_account_flow():
    """Move agents here: a stopped agent just records the account; a
    running one is held, stopped, and started again resuming its own
    conversation; a working one, or an unknown account, is refused."""
    import time
    from PySide6.QtWidgets import QApplication
    from app import accounts
    from app.session_store import SessionStore
    from app.terminal_agent import AgentStatus
    from app.process_worker import AgentKind, build_spec
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)
    _clear_registry()
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-acc-switch-"))
    win = create_main_window(SessionStore(path=tmp / "s.json"))
    try:
        reg = accounts.Registry.load()
        acc = reg.add("claude", "Work")
        ws = win.manager.create_workspace("Acc", SCRATCH_CWD)
        spec = build_spec(AgentKind.CLAUDE, "A", cwd=SCRATCH_CWD)
        agent = win.manager.add_terminal(ws.id, spec, autostart=False)

        check("switch: an unknown account is refused",
              win._switch_agent_account(ws.id, agent, "nope") != "")
        agent.spec.session_id = "aaaaaaaa-2222-3333-4444-555555555555"
        agent.spec.resume = False
        why = win._switch_agent_account(ws.id, agent, acc.id)
        check("switch: a stopped agent just records the account",
              why == "" and agent.spec.account == acc.id
              and not win._account_switching)
        check("switch: a stopped agent resumes its conversation next start",
              agent.spec.resume is True)
        agent.status = AgentStatus.STOPPING
        check("switch: refused while a restart is stopping the agent",
              win._switch_agent_account(ws.id, agent, "") != ""
              and agent.spec.account == acc.id)
        spent = {"claude": 5.0, "openai": 6.0}
        check("switch: a reviewer on the agent's account ignores the main "
              "login's reading",
              win._review_spent_for(agent, spent) == {"openai": 6.0})

        # a running agent: stubs stand in for the child
        state = {"running": True}
        agent.is_running = lambda: state["running"]
        agent.status = AgentStatus.RUNNING
        released, stops = [], []

        def fake_stop():
            stops.append(1)
            state["running"] = False
            agent._set_status(AgentStatus.EXITED_OK)
        agent.stop = fake_stop
        agent.release_start = lambda run=False: released.append(run)
        agent.spec.session_id = "11111111-2222-3333-4444-555555555555"
        agent.is_busy = lambda: True
        check("switch: a working agent is refused",
              win._switch_agent_account(ws.id, agent, "") != ""
              and agent.spec.account == acc.id)
        agent.is_busy = lambda: False
        agent.is_waiting = lambda: True
        agent.is_limit_blocked = lambda: False
        check("switch: an agent asking the user something is refused",
              win._switch_agent_account(ws.id, agent, "") != "")
        # parked on its plan limit's menu: the one most worth moving
        agent.is_limit_blocked = lambda: True
        agent.stop_would_lose = lambda: "commands: ['npm test']"
        check("switch: refused while a command runs in the agent",
              win._switch_agent_account(ws.id, agent, "") != ""
              and not stops)
        agent.stop_would_lose = lambda: ""
        card = win._card_for_agent(agent.id)
        check("switch: the agent has a card", card is not None)
        if card is not None:
            real_draft = card.has_draft
            card.has_draft = lambda: True
            check("switch: refused while a prompt is typed but not sent",
                  win._switch_agent_account(ws.id, agent, "") != ""
                  and not stops)
            card.has_draft = real_draft
        agent.spec.resume = False
        before = time.time()
        why = win._switch_agent_account(ws.id, agent, "")
        check("switch: a running agent stops, then starts again",
              why == "" and stops == [1] and released == [True]
              and agent.spec.account == "")
        check("switch: it resumes its own conversation",
              agent.spec.resume is True)
        check("switch: nothing left waiting", not win._account_switching)
        check("switch: the window lists the provider's agents",
              any(a is agent for _w, a, _n in
                  win._account_agents(agent.spec.provider)))
        win.open_accounts()
        dlg = win._accounts_dialog
        check("accounts dialog: opens from the window",
              dlg is not None and dlg.isVisible())
        if dlg is not None:
            deadline = time.monotonic() + 10
            while ((dlg._status_job is not None or dlg._usage_job is not None)
                   and time.monotonic() < deadline):
                app.processEvents()
                time.sleep(0.01)
            win.top_bar.set_usage_left(True)
            win.top_bar.usageLeftToggled.emit(True)
            check("accounts dialog: Options' Show usage left moves its meters",
                  dlg.show_left and dlg.usage_left_box.isChecked())
            dlg.usage_left_box.setChecked(False)
            check("accounts dialog: its Show usage left is the Options one",
                  not win._usage_left and not win.top_bar._usage_left)
            from app.claude_usage import Limit, Usage
            pill = Usage(limits=(Limit("five_hour", "x", "5h", 12.0, None),))
            poller = win._usage_pollers["claude"]
            real_reading = poller.reading
            poller.reading = lambda: pill
            check("accounts dialog: it can start from the pill's reading",
                  win._pill_reading_of("claude", poller.login()) is pill
                  and win._pill_reading_of("claude", "elsewhere") is None)
            poller.reading = real_reading
            dlg.close()
            app.processEvents()
        check("switch: the old login's cut-off is not swept back on",
              win._account_switched_at.get(agent.spec.uid, 0) >= before)
    finally:
        _clear_registry()
        win.close()


def test_new_agent_account_picker():
    """New Agent shows Account only for a provider with an added account,
    starts on the one picked for new agents, and the spec carries it."""
    from PySide6.QtWidgets import QApplication
    from app import accounts
    from app.process_worker import AgentKind
    from app.widgets.main_window import AddTerminalDialog
    from .harness import resume_list_loaded

    QApplication.instance() or QApplication([])
    _clear_registry()
    try:
        dlg = AddTerminalDialog("Agent 1", cwd=SCRATCH_CWD)
        resume_list_loaded(dlg)
        check("picker: hidden with no accounts added",
              dlg.account_combo.isHidden())
        dlg.close()

        reg = accounts.Registry.load()
        a = reg.add("claude", "Work")
        reg.set_active("claude", a.id)
        dlg = AddTerminalDialog("Agent 1", cwd=SCRATCH_CWD)
        resume_list_loaded(dlg)
        dlg.kind_combo.setCurrentIndex(dlg.kind_combo.findData(
            AgentKind.CLAUDE))
        dlg._on_kind_changed(dlg.kind_combo.currentIndex())
        check("picker: shown for Claude with an account",
              not dlg.account_combo.isHidden()
              and dlg.account_combo.count() == 2)
        check("picker: starts on the account for new agents",
              dlg.account_combo.currentData() == a.id)
        check("picker: marks an account with no login",
              "not signed in" in dlg.account_combo.currentText())
        check("picker: the spec carries the account",
              dlg.result_spec(SCRATCH_CWD).account == a.id)
        dlg.account_combo.setCurrentIndex(0)
        check("picker: Main leaves the main login",
              dlg.result_spec(SCRATCH_CWD).account == "")
        dlg.kind_combo.setCurrentIndex(dlg.kind_combo.findData(
            AgentKind.OPENAI))
        check("picker: hidden for a provider with no account",
              dlg.kind_combo.currentData() == AgentKind.OPENAI
              and dlg.account_combo.isHidden()
              and dlg.result_spec(SCRATCH_CWD).account == "")
        dlg.close()
    finally:
        _clear_registry()


def test_usage_meter_windows_pace_and_colors():
    """Every provider's window gets a name and, where its length is known,
    a pace mark; the number follows "Show usage left". A nearly spent login
    reads yellow, then red; the rest wear the provider's pill ink."""
    from PySide6.QtGui import QTextDocument
    from PySide6.QtWidgets import QApplication
    from app import ui_theme
    from app.claude_usage import Limit
    from app.codex_usage import CodexLimit
    from app.grok_usage import GrokLimit
    from app.muse_usage import MuseLimit
    from app.ui_theme import Palette
    from app.widgets import accounts_dialog as ad
    from app.widgets import usage_meter as um

    QApplication.instance() or QApplication([])
    check("usage peak: highest percent of several",
          ad.usage_peak("5h 87%, 7d 16%") == 87.0)
    check("usage peak: none when there is no number",
          ad.usage_peak("can't read (auth)") is None
          and ad.usage_peak("") is None)
    check("usage colors: low usage keeps the provider's ink",
          um.state_color(20) is None and ad.usage_state(20) == "")
    check("usage colors: warn and full",
          um.state_color(80) == Palette.YELLOW
          and um.state_color(96) == Palette.RED
          and ad.usage_state(80) == "warn" and ad.usage_state(96) == "full")
    check("usage colors: a meter wears its provider's pill ink",
          um.provider_ink("claude") == ui_theme.usage_pill_ink("claude")
          and um.provider_ink("openai") == ui_theme.usage_pill_ink("codex"))
    doc = QTextDocument()
    doc.setHtml(ad.plain_tip("<b>Work</b>" + chr(10) + "C:/Foo  Bar"))
    check("tooltips: names, line breaks and double spaces show literally",
          doc.toPlainText() == "<b>Work</b>" + chr(10) + "C:/Foo  Bar")

    now = 1_000_000.0
    check("meter: claude's 5h window",
          um.window_meta(Limit("five_hour", "x", "5h", 1, None))
          == ("Session (5h)", 5 * 3600))
    check("meter: codex's weekly and monthly windows",
          um.window_meta(CodexLimit(1, None, 7 * 86400))[0] == "Weekly"
          and um.window_meta(CodexLimit(1, None, 30 * 86400))
          == ("Monthly", 30 * 86400))
    check("meter: grok's monthly has no known length, even guessed",
          um.window_meta(GrokLimit(1, None, "monthly")) == ("Monthly", None)
          and um.window_meta(GrokLimit(1, None, "monthly", 30 * 86400))
          == ("Monthly", None))
    check("meter: muse's short window",
          um.window_meta(MuseLimit(1, None, "window"))[0] == "Short window")
    check("meter: pace is the share of the window gone",
          um.pace_pct(now + 3600, 4 * 3600, now) == 75.0
          and um.pace_pct(None, 3600, now) is None
          and um.pace_pct(now + 60, None, now) is None)
    check("meter: countdowns",
          um.countdown(3 * 3600 + 53 * 60) == "3h 53m"
          and um.countdown(3 * 86400 + 4 * 3600) == "3d 4h"
          and um.countdown(45 * 60) == "45m" and um.countdown(0) == "now")
    meter = um.UsageMeter("claude", clock=lambda: now)
    meter.set_limit(Limit("five_hour", "x", "5h", 30, now + 2.5 * 3600))
    check("meter: used by default",
          meter.shown_pct() == 30 and meter.pace() == 50.0
          and "points under it" in meter.tip())
    meter.set_show_left(True)
    check("meter: left with the switch on", meter.shown_pct() == 70)
    meter.resize(520, 48)
    meter.grab()      # paints without raising
    meter.set_limit(Limit("five_hour", "x", "5h", 30, now - 10))
    check("meter: a window that reset since is marked, with no pace",
          meter.expired() and meter.pace() is None
          and "has reset since" in meter.tip())
    meter.grab()
    meter.set_limit(MuseLimit(14, None, "weekly", as_of=now - 60))
    check("meter: a carried weekly number says it is the last known",
          meter.last_known and "last known" in meter.tip())


def test_accounts_dialog_says_it_is_loading():
    """While the logins and their usage are still being read, Accounts and
    Integrations says so in words instead of only "checking..." on each
    card, and the notice goes once the reads are done. A read that answers
    at once never flashes it."""
    import threading
    from PySide6.QtWidgets import QApplication
    from app import accounts
    from app.widgets import accounts_dialog as ad

    app = QApplication.instance() or QApplication([])
    _clear_registry()
    gate = threading.Event()
    status_gate = threading.Event()

    def status(acc):
        return accounts.Status(True, who="me@example.com")

    def usage(acc):
        gate.wait(10)       # a slow usage endpoint
        return None

    def wait_until(cond, secs=10):
        deadline = time.monotonic() + secs
        while not cond() and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.01)
        return cond()

    try:
        dlg = ad.AccountsDialog(lambda p: [], lambda *a: "", lambda a: "",
                                registry=accounts.Registry.load(),
                                status_reader=status, usage_reader=usage,
                                detected=lambda k: True)
        dlg.show()
        check("accounts loading: the title capitalizes Integrations",
              dlg.windowTitle() == "Accounts and Integrations")
        check("accounts loading: no notice before the delay",
              dlg.is_loading() and dlg.loading.isHidden())
        shown = wait_until(lambda: not dlg.loading.isHidden())
        check("accounts loading: a slow read shows the notice in words",
              shown and dlg.loading.title.text() == ad.LOADING_TITLE
              and "fills in by itself" in dlg.loading.detail.text()
              and dlg.loading.bar.running())
        gate.set()
        check("accounts loading: the notice goes once the reads are done",
              wait_until(lambda: not dlg.is_loading())
              and dlg.loading.isHidden()
              and not dlg._loading_delay.isActive())
        dlg.close()

        quick = ad.AccountsDialog(lambda p: [], lambda *a: "", lambda a: "",
                                  registry=accounts.Registry.load(),
                                  status_reader=status,
                                  usage_reader=lambda acc: None,
                                  detected=lambda k: True)
        quick.show()
        done = wait_until(lambda: not quick.is_loading())
        time.sleep(ad.LOADING_DELAY_MS / 1000 + 0.1)
        app.processEvents()
        check("accounts loading: a read that answers at once never shows it",
              done and quick.loading.isHidden())
        quick.close()
        app.processEvents()

        # a pill's fresh reading lands between the status read and the
        # usage read of the other logins: the notice already up stays up
        from app.claude_usage import Limit, Usage
        pill = Usage(limits=(Limit("five_hour", "x", "5h", 12.0, None),),
                     fetched_at=time.time())
        gate.clear()

        def slow_status(acc):
            status_gate.wait(10)
            return accounts.Status(True, who="me@example.com")

        mixed = ad.AccountsDialog(
            lambda p: [], lambda *a: "", lambda a: "",
            registry=accounts.Registry.load(), status_reader=slow_status,
            usage_reader=usage, detected=lambda k: True,
            known_reading=lambda p, a: pill if (p, a) == ("claude", "")
            else None)
        blinked = []
        real_hide = mixed.loading.hide

        def hide():
            blinked.append(1)
            real_hide()
        mixed.loading.hide = hide
        mixed.show()
        up = wait_until(lambda: not mixed.loading.isHidden())
        blinked.clear()
        status_gate.set()
        wait_until(lambda: mixed._status_job is None
                   and mixed._usage_job is not None)
        app.processEvents()
        check("accounts loading: a pill's reading in between keeps it up",
              up and not blinked and not mixed.loading.isHidden())
        gate.set()
        check("accounts loading: ...and it goes once the usage read is done",
              wait_until(lambda: not mixed.is_loading())
              and mixed.loading.isHidden())
        mixed.close()
        app.processEvents()
    finally:
        status_gate.set()
        gate.set()
        _clear_registry()


def test_accounts_dialog():
    """The dashboard lists every provider, adds an account and opens its
    sign-in, moves agents, refuses to forget an account in use, and leaves
    Gemini at one login."""
    import time
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    from app import accounts
    from app.widgets.accounts_dialog import AccountsDialog

    app = QApplication.instance() or QApplication([])
    _clear_registry()

    class Spec:
        def __init__(self, name, account=""):
            self.name, self.account = name, account

    class FakeAgent:
        def __init__(self, name, account="", busy=False):
            self.spec = Spec(name, account)
            self._busy = busy

        def is_busy(self):
            return self._busy

        def is_waiting(self):
            return False

        def is_limit_blocked(self):
            return False

    try:
        reg = accounts.Registry.load()
        agents = {"claude": [("w1", FakeAgent("A1")),
                             ("w1", FakeAgent("A2", busy=True))]}
        logins, switches = [], []

        def status(acc):
            if acc.provider == "gemini":
                return accounts.Status(True)
            return accounts.Status(acc.is_main, who="me@example.com"
                                   if acc.is_main else "",
                                   plan="" if acc.provider == "grok"
                                   else "pro")

        def usage(acc):
            if acc.provider == "grok":
                from app import grok_usage
                return grok_usage.GrokUsage(fetched_at=0.0, plan="SuperGrok",
                                            error="no-limits")
            return None

        dlg = AccountsDialog(
            lambda p: [(w, a, "WS") for w, a in agents.get(p, [])],
            lambda ws, a, acc_id: switches.append((a.spec.name, acc_id))
            or "", lambda acc: logins.append(acc.id) or "",
            registry=reg, status_reader=status,
            usage_reader=usage, detected=lambda k: True)
        dlg._message = lambda *a, **k: None
        deadline = time.monotonic() + 10
        while (dlg._status_job is not None or dlg._usage_job is not None) \
                and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.01)
        check("dashboard: a section per provider",
              set(dlg.sections) == {"claude", "openai", "gemini", "grok",
                                    "muse"})
        cards = dlg.sections["claude"].cards
        main = dlg.card("claude", "")
        check("dashboard: main login card with who and plan",
              len(cards) == 1 and main.who.full_text() == "me@example.com"
              and main.plan.text() == "pro" and not main.badge.isHidden())
        check("dashboard: agent count shown", main.agents.text() == "2 agents")
        check("dashboard: grok's plan comes from its usage reading",
              dlg.card("grok", "").plan.text() == "SuperGrok")
        dlg.select("claude", "")
        check("dashboard: the main login is not signed in from here "
              "(sign in is off)",
              not dlg.sections["claude"].buttons["login"].isEnabled())
        check("dashboard: gemini says one login per Windows user",
              dlg.sections["gemini"].actions is None
              and len(dlg.sections["gemini"].cards) == 1
              and "one Google login" in dlg.sections["gemini"].note.text())
        check("dashboard: an installed CLI gets no chip",
              dlg.sections["claude"].chip.isHidden())
        check("dashboard: one login and no agent elsewhere shows no actions",
              dlg.sections["claude"].actions.isHidden())

        dlg._ask_label = lambda title, current: "Work"
        acc = dlg.add_account("claude")
        check("dashboard: sign in is off while its check runs",
              dlg._login_job is None
              or not dlg.sections["claude"].buttons["login"].isEnabled())
        deadline = time.monotonic() + 10
        while dlg._login_job is not None and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.01)
        check("dashboard: add makes the account and opens its sign-in",
              acc is not None and reg.find("claude", acc.id) is not None
              and logins == [acc.id] and len(cards) == 2)
        check("dashboard: the new account is not signed in yet",
              dlg.sections["claude"].buttons["login"].isEnabled())
        b = dlg.sections["claude"].buttons
        check("dashboard: an added account shows its own actions",
              not dlg.sections["claude"].actions.isHidden()
              and not b["login"].isHidden() and not b["rename"].isHidden()
              and not b["forget"].isHidden()
              and "Work" in dlg.sections["claude"].target.full_text())
        dlg.select("claude", "")
        check("dashboard: the main login hides rename, forget and sign in",
              b["rename"].isHidden() and b["forget"].isHidden()
              and b["login"].isHidden() and not b["move"].isHidden())
        from PySide6.QtTest import QTest
        QTest.mouseClick(dlg.card("claude", acc.id), Qt.MouseButton.LeftButton)
        check("dashboard: a click on a card selects that account",
              dlg._selected("claude").id == acc.id
              and dlg.card("claude", acc.id).property("selected")
              and not dlg.card("claude", "").property("selected")
              and "Work" in dlg.sections["claude"].target.full_text())
        QTest.keyClick(dlg.card("claude", acc.id), Qt.Key.Key_Up)
        check("dashboard: Up on a card selects the one above",
              dlg._selected("claude").id == ""
              and dlg.card("claude", "").property("selected"))
        QTest.keyClick(dlg.card("claude", ""), Qt.Key.Key_Down)
        check("dashboard: Down selects the one below",
              dlg._selected("claude").id == acc.id)
        check("dashboard: the cards are one Tab stop, the picked one",
              dlg.card("claude", acc.id).focusPolicy()
              == Qt.FocusPolicy.StrongFocus
              and dlg.card("claude", "").focusPolicy()
              == Qt.FocusPolicy.ClickFocus)
        dlg.select("claude", acc.id)
        # long enough to need shortening in any font
        long_name = " ".join(["Production coding account (Shared)"] * 4)
        dlg.registry.rename("claude", acc.id, long_name)
        dlg._fill_tables()
        target = dlg.sections["claude"].target
        dlg.resize(dlg.minimumSize())
        dlg.show()
        app.processEvents()
        panel = dlg.sections["claude"].actions
        check("dashboard: a long account name is shortened under the table",
              target.text() != target.full_text()
              and long_name in target.toolTip()
              and panel.width() <= dlg.width()
              and dlg.sections["claude"].buttons["forget"].geometry()
              .right() <= panel.width())
        dlg.registry.rename("claude", acc.id, "<b>Work</b>")
        dlg._fill_tables()
        check("dashboard: an account name is shown as plain text",
              target.textFormat() == Qt.TextFormat.PlainText
              and "<b>Work</b>" in target.full_text()
              and "&lt;b&gt;Work" in target.toolTip()
              and "&lt;b&gt;Work" in dlg.card("claude", acc.id)
              .name.toolTip())
        dlg.registry.rename("claude", acc.id, "Work")
        dlg._fill_tables()
        app.processEvents()
        check("dashboard: a short name is not shortened when there is room",
              target.text() == target.full_text())
        check("dashboard: the signed-in email shows in full on hover",
              "me@example.com" in main.who.toolTip())

        dlg._pick_agents = lambda a, rows: [(w, ag) for w, ag, _n in rows
                                            if not ag.is_busy()]
        dlg.move_agents(acc)
        check("dashboard: move switches the picked agents only",
              switches == [("A1", acc.id)])

        agents["claude"][0][1].spec.account = acc.id
        dlg._confirm = lambda *a: True
        check("dashboard: forget refused while an agent runs on it",
              not dlg.forget(acc) and reg.find("claude", acc.id) is not None)
        agents["claude"][0][1].spec.account = ""
        check("dashboard: forget once nothing runs on it",
              dlg.forget(acc) and reg.find("claude", acc.id) is None)
        dlg.close()
    finally:
        _clear_registry()


def test_account_grok_live_session_in_its_own_folder():
    """An extra Grok account keeps its own active_sessions.json: a /new on
    it is followed there, not in the main folder."""
    import json
    from app import transcripts

    home = tempfile.mkdtemp(prefix="ai-hive-acc-grok-")
    sid = "019a0000-0000-7000-8000-000000000001"
    with open(os.path.join(home, "active_sessions.json"), "w",
              encoding="utf-8") as fh:
        json.dump([{"pid": 4242, "session_id": sid}], fh)
    check("grok live session: read from the account's own folder",
          transcripts.grok_live_session(4242, home) == sid)
    check("grok live session: the main folder knows nothing of it",
          transcripts.grok_live_session(4242) != sid)


# ------------------------------------------------- account fallback ---

def _codex_usage(*pcts, resets=None):
    from app import codex_usage
    limits = [codex_usage.CodexLimit(float(p), resets, w)
              for p, w in zip(pcts, (5 * 3600, 7 * 86400))]
    return codex_usage.CodexUsage(
        limit=limits[0] if limits else None,
        secondary_limit=limits[1] if len(limits) > 1 else None,
        fetched_at=1.0)


def _codex_catalog(home: str, *slugs):
    """A Codex login's own models_cache.json, `slugs` strongest first."""
    os.makedirs(home, exist_ok=True)
    with open(os.path.join(home, "models_cache.json"), "w",
              encoding="utf-8") as fh:
        json.dump({"models": [{"slug": s, "display_name": s.upper(),
                               "visibility": "list", "priority": i}
                              for i, s in enumerate(slugs)]}, fh)


def _codex_message(clock="5:47 AM"):
    """Codex 0.172's limit error as its TUI wraps it on a narrow card."""
    return ("\u25a0 You\u2019ve hit your usage limit. Upgrade to Pro "
            "(https://chatgpt.com/explore/pro), visit\n"
            "  https://chatgpt.com/settings/usage to purchase more credits "
            "or try again at\n"
            f"  {clock}.\n\n\u203a Ask Codex to do anything\n")


def test_account_fallback_rules():
    """Which login an out-of-usage agent can move to, which model it runs
    there and when it may move back (app/account_fallback.py)."""
    from app import account_fallback as af
    from app import accounts, claude_usage

    room, spent = _codex_usage(40, 70), _codex_usage(100, 70, resets=500.0)
    check("fallback: a login under every limit has room",
          af.has_room("openai", room) is True)
    check("fallback: a spent window means no room, until its reset",
          af.has_room("openai", spent) is False
          and af.spent_until("openai", spent) == 500.0)
    check("fallback: no reading is not room",
          af.has_room("openai", None) is None
          and af.has_room("openai", _codex_usage()) is None)
    a = accounts.Account("a", "openai", "Work", "C:/x/a")
    b = accounts.Account("b", "openai", "Side", "C:/x/b")
    main = accounts.main_account("openai")
    got = af.candidates("openai", {a: _codex_usage(60, 10),
                                   b: _codex_usage(30, 20), main: spent})
    check("fallback: candidates are the logins with room, the one whose "
          "fullest limit is lowest first",
          [c.account.id for c in got] == ["b", "a"]
          and got[0].usage_text.startswith("5h 30%"),
          [(c.account.id, c.usage_text) for c in got])

    cat = (("Default", ""), ("GPT-6-Luna", "gpt-6-luna"),
           ("GPT-6-Sol", "gpt-6-sol"))
    check("fallback: the same model when the login lists it",
          af.fallback_model("openai", "gpt-6-sol", cat) == ("gpt-6-sol",
                                                            True))
    check("fallback: else the strongest the login lists (its first)",
          af.fallback_model("openai", "gpt-6.2-sol", cat)
          == ("gpt-6-luna", False))
    check("fallback: the CLI's default stays the default",
          af.fallback_model("openai", "", cat) == ("", True))
    claude = af.model_catalog("claude", None)
    opus_spent = claude_usage.Usage(limits=(
        claude_usage.Limit("five_hour", "Session", "5h", 10.0, None),
        claude_usage.Limit("seven_day_opus", "Opus", "Opus", 100.0, None)))
    blocked = af.unavailable_models("claude", opus_spent)
    check("fallback: a Claude login whose Opus week is spent still has room",
          af.has_room("claude", opus_spent) is True and blocked == {"opus"})
    check("fallback: ...and Opus moves to the next model it runs",
          af.fallback_model("claude", "opus", claude, blocked)
          == ("sonnet", False))
    check("fallback: an older Claude model the menu omits still runs",
          af.fallback_model("claude", "claude-sonnet-4-5", claude)
          == ("claude-sonnet-4-5", True))

    rec = af.switch_back_record("", "gpt-6.2-sol", "", 1000.0, now=900.0)
    check("fallback: the switch-back record round-trips its check",
          af.clean_record(dict(rec)) == rec and af.clean_record("x") == {}
          and af.clean_record({**rec, "model": 5}) == {}
          and af.clean_record({**rec, "reset_at": True}) == {})
    check("fallback: a record from before 'exact' trusts its clock, a bad "
          "value does not",
          af.clean_record({k: v for k, v in rec.items() if k != "exact"})
          ["exact"] is True
          and af.clean_record({**rec, "exact": "yes"})["exact"] is False)
    check("fallback: switch back is due only past the reset and its grace",
          not af.switch_back_due(rec, 1000.0)
          and af.switch_back_due(rec, 1000.0 + af.SWITCH_BACK_GRACE_S)
          and not af.switch_back_due({}, 5e9))
    no_clock = af.switch_back_record("", "", "", None, now=900.0)
    check("fallback: with no reset known, it looks after a full window",
          not af.switch_back_due(no_clock, 901.0)
          and af.switch_back_due(no_clock, 900.0 + af.SWITCH_BACK_UNKNOWN_S))


def test_codex_usage_limit_latch():
    """A Codex agent out of usage is latched like Claude's and agy's, but a
    message `codex resume` redraws is history, and the user carrying on
    by hand drops the latch."""
    import time as _time
    from app import limit_banner as lb
    from app.process_worker import AgentKind, build_spec
    from app.terminal_agent import TerminalAgent

    line = lb.codex_banner_line(_codex_message())
    check("codex-limit: the wrapped message reads as one line up to its "
          "clock", line.startswith("You\u2019ve hit your usage limit")
          and line.endswith("try again at 5:47 AM."), line)
    check("codex-limit: prose about a limit is not one",
          lb.codex_banner_line("I think you've hit your usage limit") == ""
          and lb.codex_banner_line("Heads up, you've used over 90% of "
                                   "your 5h limit") == "")
    check("codex-limit: 'try again later' still reads, with no clock",
          lb.codex_banner_line("\u25a0 You've hit your usage limit. Try "
                               "again later.").endswith("later.")
          and lb.codex_reset_at("Try again later.", 1.7e9) is None)
    check("codex-limit: a reply quoting the words is not a cut-off",
          lb.codex_banner_line("• You've hit your usage limit. Try "
                               "again at 5:47 PM.") == "")
    check("codex-limit: Codex is a limit provider now",
          "openai" in lb.LIMIT_PROVIDERS)
    wrapped = lb.codex_banner_line("\u25a0 You\u2019ve hit your usage limit. "
                                   "Try again at 5:47\n  PM.\n")
    check("codex-limit: a clock wrapped before its PM keeps the PM",
          wrapped.endswith("5:47 PM.")
          and _time.localtime(lb.codex_reset_at(
              wrapped, _time.mktime((2026, 12, 3, 14, 0, 0, 0, 0, -1))))
          .tm_hour == 17, wrapped)

    spec = build_spec(AgentKind.OPENAI, "Cx", cwd=SCRATCH_CWD, pty=True)
    a = TerminalAgent(spec)
    writes = []
    a.worker = type("W", (), {
        "is_running": lambda s: True,
        "write": lambda s, d: (writes.append(d), True)[1],
        "start": lambda s: None, "dispose": lambda s: None})()
    a._prompt_ready = True
    a._session_started = _time.time() - 5
    a._on_pty_output("pty", _codex_message())
    check("codex-limit: a message before any submit is a resume's history",
          not a.is_limit_blocked())
    a._last_submit_ts = _time.time()
    a._on_pty_output("pty", "\nworking\n")
    check("codex-limit: ...and stays history once something is submitted",
          not a.is_limit_blocked())
    a._on_pty_output("pty", _codex_message("11:58 PM"))
    check("codex-limit: a new message after a submit latches",
          a.is_limit_blocked() and a.limit_window() == "usage"
          and a.limit_resets_at() is not None)
    check("codex-limit: a still-spent nudge answered by a new message is "
          "still blocked", (a._on_pty_output("pty", _codex_message("11:59 PM"))
                            or True) and a.recheck_limit() is True)
    check("codex-limit: the same message still on screen means it went on",
          a.recheck_limit() is False and not a.is_limit_blocked())
    a._on_pty_output("pty", _codex_message("10:00 PM"))
    check("codex-limit: latched again on a new cut-off",
          a.is_limit_blocked())
    # A bare clock reads as today's, so after 10 PM that reset has passed:
    # pin it ahead, as the check after this one pins it behind.
    a._limit_resets_at = _time.time() + 3600
    a.write("/status\r")
    check("codex-limit: an Enter before the reset (/status, say) keeps the "
          "latch", a.is_limit_blocked())
    a._limit_resets_at = _time.time() - 1
    a.write("continue\r")
    check("codex-limit: the user carrying on by hand drops the latch",
          not a.is_limit_blocked())
    a._on_pty_output("pty", _codex_message("10:00 PM"))
    check("codex-limit: the same words answering that submit are a new "
          "cut-off", a.is_limit_blocked())
    a.note_limit_attempt()
    a._last_submit_ts = _time.time()
    a._on_pty_output("pty", _codex_message("10:00 PM"))
    check("codex-limit: a nudge answered by the same words is still blocked",
          a.recheck_limit() is True)

    b = TerminalAgent(build_spec(AgentKind.OPENAI, "Cx2", cwd=SCRATCH_CWD,
                                 pty=True))
    b.worker = a.worker
    b._prompt_ready = True
    b._session_started = _time.time() - 5
    b._last_submit_ts = _time.time()
    check("codex-limit: a message cut at its first full stop is not whole",
          not lb.codex_banner_complete("You've hit your usage limit.")
          and lb.codex_banner_complete("You've hit your usage limit. "
                                       "Upgrade to Plus to continue using "
                                       "Codex (https://openai.com/chatgpt/"
                                       "pricing).")
          and lb.codex_banner_complete("You've hit your usage limit. Try "
                                       "again at 5:47 PM."))
    b._on_pty_output("pty", "\u25a0 You\u2019ve hit your us")
    b._on_pty_output("pty", "age limit. Try again at 5:47")
    check("codex-limit: a message still arriving is not latched yet",
          not b.is_limit_blocked())
    c = TerminalAgent(build_spec(AgentKind.OPENAI, "Cx3", cwd=SCRATCH_CWD,
                                 pty=True))
    c.worker = a.worker
    c._prompt_ready = True
    c._session_started = _time.time() - 5
    c._last_submit_ts = _time.time()
    c._screen_tail = ("■ You’ve hit your usage limit. Try again "
                      "at 5:47 PM.\n")
    c._scrape_limit(settled=True)
    check("codex-limit: an old message in view that did not arrive after the "
          "submit is not latched", not c.is_limit_blocked())
    b._on_pty_output("pty", "\n  PM.\n")
    check("codex-limit: ...and latches whole once it ends, read across the "
          "split", b.is_limit_blocked()
          and b._codex_limit_seq == 1
          and _time.localtime(b.limit_resets_at()).tm_hour == 17)


def test_account_fallback_offer_and_switch_back():
    """With the automatic move off, a Codex agent out of usage is offered
    another login with room, moves
    there on the strongest model that login lists and is asked to carry
    on; with Move back on, it returns once its own login has room."""
    import time
    from PySide6.QtWidgets import QApplication
    from app import accounts
    from app.process_worker import AgentKind, AgentSpec, build_spec
    from app.session_store import SessionStore
    from app.terminal_agent import AgentStatus
    from app.widgets import main_window as mw
    from app.widgets.account_switch_dialog import AccountSwitchDialog
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)
    _clear_registry()
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-acc-fallback-"))
    win = create_main_window(SessionStore(path=tmp / "s.json"))
    # the offer: what a cut-off brings with the automatic move off
    win._account_auto_move = False
    saved_poll = mw.ACCOUNT_CONTINUE_POLL_MS
    mw.ACCOUNT_CONTINUE_POLL_MS = 10
    main_home = accounts.main_home("openai")
    made = []
    try:
        reg = accounts.Registry.load()
        acc = reg.add("openai", "Work")
        for home in (main_home, acc.home):
            os.makedirs(home, exist_ok=True)
            auth = os.path.join(home, "auth.json")
            if not os.path.exists(auth):
                Path(auth).write_text("{}")
                made.append(auth)
        _codex_catalog(acc.home, "gpt-6-luna", "gpt-6-sol")
        readings = {"": _codex_usage(100, 50), acc.id: _codex_usage(20, 30)}
        win._read_account_usage = lambda a: readings[a.id]

        ws = win.manager.create_workspace("Fallback", SCRATCH_CWD)
        spec = build_spec(AgentKind.OPENAI, "Cx", cwd=SCRATCH_CWD,
                          model="gpt-6.2-sol")
        agent = win.manager.add_terminal(ws.id, spec, autostart=False)
        state = {"running": True}
        agent.is_running = lambda: state["running"]
        agent.status = AgentStatus.RUNNING
        agent.stop_would_lose = lambda: ""
        released, nudges = [], []

        def fake_stop():
            state["running"] = False
            agent._set_status(AgentStatus.EXITED_OK)

        def fake_release(run=False):
            released.append(run)
            state["running"] = True
            agent._set_status(AgentStatus.RUNNING)
        agent.stop = fake_stop
        agent.release_start = fake_release
        agent.prompt_ready = lambda: True
        agent.is_busy = lambda: False
        agent.nudge = lambda text, *a, **k: (nudges.append(text), True)[1]
        agent.spec.session_id = "019a0000-1111-2222-3333-444455556666"

        def wait_for(cond, secs=10):
            deadline = time.monotonic() + secs
            while not cond() and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.01)
            return cond()

        # the latch, as the live scrape sets it. First the other login can't
        # be read (a 429): no offer, but it asks again
        readings[acc.id] = None
        agent._limit_blocked = True
        agent._limit_resets_at = time.time() - 3600
        agent._limit_cut_off_at = agent._limit_at = time.time() - 7200
        win._offer_account_switch(ws.id, agent.id)
        uid = agent.spec.uid
        check("fallback: an unreadable login is asked again, not given up",
              wait_for(lambda: uid not in win._account_offers)
              and win._account_offer_tries.get(uid, (0, 0))[1] == 1
              and uid not in win._account_offer_seen)
        readings[acc.id] = _codex_usage(20, 30)
        agent._limit_blocked = True
        agent._limit_resets_at = time.time() - 3600
        agent._limit_cut_off_at = agent._limit_at = time.time() - 7200
        agent.limit_blocked_changed.emit(True)
        uid = agent.spec.uid
        check("fallback: the offer appears once another login has room",
              wait_for(lambda: isinstance(win._account_offers.get(uid),
                                          AccountSwitchDialog)))
        dlg = win._account_offers.get(uid)
        if dlg is None:
            return
        check("fallback: it offers the login with room, not the spent one",
              dlg.candidate().account.id == acc.id
              and dlg.account_box.count() == 1)
        check("fallback: Work lacks GPT-6.2-Sol, so its strongest is picked",
              dlg.model() == "gpt-6-luna"
              and "strongest" in dlg.model_note.text())
        check("fallback: Move back starts from the option (off)",
              not dlg.back_box.isChecked())
        dlg.back_box.setChecked(True)
        pinned, agent.spec.session_id = agent.spec.session_id, ""
        check("fallback: no switch before Codex's conversation is pinned",
              win._fallback_switch(ws.id, agent, acc.id, "gpt-6-luna",
                                   False) != ""
              and agent.spec.account == "" and released == [])
        agent.spec.session_id = pinned
        dlg.switch_btn.click()
        check("fallback: Switch moves the agent and closes the offer",
              agent.spec.account == acc.id and released == [True]
              and not dlg.isVisible())
        check("fallback: it runs the picked model from the restart",
              agent.spec.model == "gpt-6-luna"
              and "gpt-6-luna" in agent.spec.args)
        check("fallback: it resumes its own conversation",
              agent.spec.resume is True)
        rec = agent.spec.switch_back
        check("fallback: where to move back is recorded with the old model",
              rec.get("account") == "" and rec.get("model") == "gpt-6.2-sol")
        check("fallback: the restarted agent is asked to carry on",
              wait_for(lambda: nudges == [mw.ACCOUNT_CONTINUE_TEXT], 3))
        again = AgentSpec.from_dict(agent.spec.to_dict())
        check("fallback: the switch-back record survives a save",
              again.switch_back == rec and again.account == acc.id)
        check("fallback: the same cut-off is not offered twice",
              not win._offer_account_switch(ws.id, agent.id))
        card = win._card_for_agent(agent.id)
        check("fallback: the agent has a card", card is not None)
        if card is not None:
            real_draft = card.has_draft
            card.has_draft = lambda: True
            nudges.clear()
            win._carry_on_after_switch(agent)
            check("fallback: the carry-on line never joins the user's draft",
                  nudges == [])
            card.has_draft = real_draft
        agent._last_submit_ts = time.time()
        win._carry_on_after_switch(agent, time.time() - 5)
        check("fallback: no carry-on line after the user sent their own",
              nudges == [])
        agent._last_submit_ts = 0.0
        win._carry_on_after_switch(agent, 0.0, 5, agent.launched_at() - 1)
        check("fallback: no carry-on line into a launch it was not made for",
              nudges == [])
        agent._last_submit_ts = 0.0

        # an offer whose cut-off ended meanwhile is stale
        agent._limit_blocked = True
        win._account_offer_seen.clear()
        readings[""] = _codex_usage(10, 10)
        win._offer_account_switch(ws.id, agent.id)
        check("fallback: a second cut-off gets its own offer",
              wait_for(lambda: isinstance(win._account_offers.get(uid),
                                          AccountSwitchDialog)))
        stale = win._account_offers.get(uid)
        agent._limit_blocked = False
        check("fallback: Switch is refused once the agent carried on",
              win._fallback_switch(ws.id, agent, "", "", False) != ""
              and agent.spec.account == acc.id)
        agent._limit_blocked = True
        agent.clear_limit_block()
        check("fallback: the offer closes when the cut-off ends",
              wait_for(lambda: uid not in win._account_offers)
              and (stale is None or not stale.isVisible()))

        # switch back: off by default, then on with the main login spent
        readings[""] = _codex_usage(100, 50)
        agent._limit_blocked = False
        agent.spec.switch_back = dict(rec, reset_at=time.time() - 600)
        win._check_switch_backs(time.time())
        check("fallback: no move back while the option is off",
              not win._switch_back_jobs and agent.spec.account == acc.id)
        win._account_switch_back = True
        win._check_switch_backs(time.time())
        check("fallback: a login still spent keeps the agent where it is",
              wait_for(lambda: not win._switch_back_jobs)
              and agent.spec.account == acc.id
              and win._switch_back_next.get(uid, 0) > time.time())
        readings[""] = None
        win._switch_back_next.pop(uid, None)
        win._check_switch_backs(time.time())
        check("fallback: no reading, no move back",
              wait_for(lambda: not win._switch_back_jobs)
              and agent.spec.account == acc.id)
        readings[""] = _codex_usage(3, 50)
        win._switch_back_next.pop(uid, None)
        agent.is_busy = lambda: True
        win._check_switch_backs(time.time())
        check("fallback: a working agent is never moved back",
              not win._switch_back_jobs and agent.spec.account == acc.id)
        agent.is_busy = lambda: False
        agent._last_submit_ts = time.time()
        check("fallback: never right after a line went in",
              win._switch_back(ws.id, agent, agent.spec.switch_back) != ""
              and agent.spec.account == acc.id)
        agent._last_submit_ts = 0.0
        win._check_switch_backs(time.time())
        check("fallback: once its login has room, it moves back with its "
              "old model",
              wait_for(lambda: agent.spec.account == "")
              and agent.spec.model == "gpt-6.2-sol"
              and agent.spec.switch_back == {})
        agent.spec.switch_back = dict(rec)
        win._switch_agent_account(ws.id, agent, acc.id)
        check("fallback: a move by hand drops the plan to move back",
              agent.spec.switch_back == {})
        from app import codex_usage
        agent.spec.switch_back = dict(rec, reset_at=time.time() - 600,
                                      exact=False)
        readings[""] = codex_usage.CodexUsage(error="expired")
        win._switch_back_next.pop(uid, None)
        win._check_switch_backs(time.time())
        check("fallback: an idle login behind a weekly bare clock stays put",
              wait_for(lambda: not win._switch_back_jobs)
              and agent.spec.account == acc.id)
        agent.spec.switch_back = dict(rec, reset_at=time.time() - 600)
        win._switch_back_next.pop(uid, None)
        win._check_switch_backs(time.time())
        check("fallback: an idle original login moves back on its clock",
              wait_for(lambda: agent.spec.account == ""))
    finally:
        mw.ACCOUNT_CONTINUE_POLL_MS = saved_poll
        for path in made:
            try:
                os.remove(path)
            except OSError:
                pass
        _clear_registry()
        win.close()


class _AutoMove:
    """A main window with three Codex logins (Main, Work, Spare), each
    signed in, and their usage readings stubbed: Main spent, Work with the
    most room, Spare with some. Work lists gpt-6-luna and gpt-6-sol, Spare
    only gpt-6-luna. Audit lines are collected in `audit`."""

    def __init__(self):
        from PySide6.QtWidgets import QApplication
        from app import accounts
        from app.session_store import SessionStore
        from app.widgets import main_window as mw
        from main import create_main_window, setup_application

        self.app = QApplication.instance() or QApplication([])
        setup_application(self.app)
        _clear_registry()
        tmp = Path(tempfile.mkdtemp(prefix="ai-hive-acc-auto-"))
        self.win = win = create_main_window(SessionStore(path=tmp / "s.json"))
        self.mw = mw
        self._saved = (mw.ACCOUNT_CONTINUE_POLL_MS, mw.ACCOUNT_AUTO_RETRY_MS)
        self.made = []
        mw.ACCOUNT_CONTINUE_POLL_MS = 10
        mw.ACCOUNT_AUTO_RETRY_MS = 20
        # the caller's finally only reaches close() once __init__ returns, so
        # a setup step that raises undoes the timers and fixtures here
        try:
            self._setup(win, accounts)
        except BaseException:
            self.close()
            raise

    def _setup(self, win, accounts):
        self.audit = []
        real_audit = win._store_audit

        def log(line):
            self.audit.append(line)
            real_audit(line)
        win._store_audit = log
        reg = accounts.Registry.load()
        self.acc = reg.add("openai", "Work")
        self.third = reg.add("openai", "Spare")
        for home in (accounts.main_home("openai"), self.acc.home,
                     self.third.home):
            os.makedirs(home, exist_ok=True)
            auth = os.path.join(home, "auth.json")
            if not os.path.exists(auth):
                Path(auth).write_text("{}")
                self.made.append(auth)
        _codex_catalog(self.acc.home, "gpt-6-luna", "gpt-6-sol")
        _codex_catalog(self.third.home, "gpt-6-luna")
        self.readings = {"": _codex_usage(100, 50),
                         self.acc.id: _codex_usage(20, 30),
                         self.third.id: _codex_usage(60, 30)}
        win._read_account_usage = lambda a: self.readings[a.id]
        self.ws = win.manager.create_workspace("Auto", SCRATCH_CWD)

    def close(self):
        self.mw.ACCOUNT_CONTINUE_POLL_MS, self.mw.ACCOUNT_AUTO_RETRY_MS = \
            self._saved
        for path in self.made:
            try:
                os.remove(path)
            except OSError:
                pass
        _clear_registry()
        self.win.close()

    def wait_for(self, cond, secs=10):
        deadline = time.monotonic() + secs
        while not cond() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.01)
        return cond()

    def rig(self, name, model):
        """A running Codex agent whose stop, restart, nudge and notices are
        recorded in `agent.rig`."""
        from app.process_worker import AgentKind, build_spec
        from app.terminal_agent import AgentStatus
        spec = build_spec(AgentKind.OPENAI, name, cwd=SCRATCH_CWD, model=model)
        agent = self.win.manager.add_terminal(self.ws.id, spec,
                                              autostart=False)
        state = {"running": True}
        agent.is_running = lambda: state["running"]
        agent.status = AgentStatus.RUNNING
        agent.stop_would_lose = lambda: ""
        agent.rig = {"released": [], "nudges": [], "notices": []}

        def fake_stop():
            state["running"] = False
            agent._set_status(AgentStatus.EXITED_OK)

        def fake_release(run=False):
            agent.rig["released"].append(run)
            state["running"] = True
            agent._session_started = time.time()
            agent._set_status(AgentStatus.RUNNING)
        agent.stop = fake_stop
        agent.release_start = fake_release
        agent.prompt_ready = lambda: True
        agent.is_busy = lambda: False
        agent.nudge = lambda text, *a, **k: (
            agent.rig["nudges"].append(text), True)[1]
        real_notice = agent.notice
        agent.notice = lambda text: (agent.rig["notices"].append(text),
                                     real_notice(text))
        agent.spec.session_id = "019a0000-1111-2222-3333-44445555666" + \
            str(len(self.ws.agents))
        return agent

    @staticmethod
    def cut_off(agent, resets_in=3600):
        agent._limit_blocked = True
        agent._limit_resets_at = time.time() + resets_in
        agent._limit_cut_off_at = agent._limit_at = time.time() - 60
        agent.limit_blocked_changed.emit(True)

    def no_dialog(self):
        from app.widgets.account_switch_dialog import AccountSwitchDialog
        return not any(isinstance(v, AccountSwitchDialog)
                       for v in self.win._account_offers.values())


def test_account_auto_move_options():
    """Move an agent that runs out of usage, and Retry reviews on another
    account, are on in a fresh window and in a session without the keys. An
    older session's explicit offer off loads as no move and saves as such,
    and turning the move off brings the offer back."""
    f = _AutoMove()
    win = f.win
    try:
        check("auto move: a fresh window moves agents and retries reviews",
              win._account_auto_move and win._review_account_fallback)
        # the options as a session loads them
        win._restore_ui_state({"ui": {}})
        check("auto move: a session without the keys loads both on",
              win._account_auto_move and win._review_account_fallback)
        check("auto move: a new agent's reviewers file lists the other "
              "logins by default",
              len(win.manager.review_accounts.get("openai", [])) == 3)
        win._restore_ui_state({"ui": {"account_offer": False,
                                      "review_account_fallback": False}})
        check("auto move: an older session's offer off loads as no move",
              not win._account_auto_move and not win._account_offer
              and not win._review_account_fallback
              and win.manager.review_accounts == {})
        check("auto move: the saved options keep the off",
              win._session_payload()["ui"].get("account_auto_move") is False)
        win._restore_ui_state({"ui": {"account_offer": False,
                                      "account_auto_move": True}})
        check("auto move: the new key wins over the old one",
              win._account_auto_move)
        win.set_account_option("account_auto_move", False)
        check("auto move: turning it off brings the offer back",
              not win._account_auto_move and win._account_offer
              and win.account_options().get("account_auto_move") is False)
    finally:
        f.close()


def test_account_auto_move_first_cut_off():
    """A cut-off agent moves by itself to the login with the most room, on
    that login's strongest model when it lacks its own, with a notice, an
    auto=yes audit line and one carry-on line. No login with room or none
    readable means no move; it never moves while the user types in the card;
    one cut-off moves it at most once, a cut-off from before the move moves
    nothing, and a new one moves it on, never back to the spent login."""
    from app.widgets.account_switch_dialog import AccountSwitchDialog

    f = _AutoMove()
    win, audit, readings = f.win, f.audit, f.readings
    ws, acc, third = f.ws, f.acc, f.third
    app, mw, wait_for = f.app, f.mw, f.wait_for
    rig, cut_off, no_dialog = f.rig, f.cut_off, f.no_dialog
    try:
        # nobody has room, then nobody can be read: no move
        agent = rig("Cx", "gpt-6.2-sol")
        uid = agent.spec.uid
        lane_before = (agent.spec.cwd, dict(agent.spec.lane))
        readings[acc.id] = _codex_usage(100, 30)
        readings[third.id] = _codex_usage(100, 30)
        cut_off(agent)
        check("auto move: no login with room, no move",
              wait_for(lambda: any("ACCOUNT-OFFER-NONE" in l
                                   and "no other login has room" in l
                                   for l in audit))
              and agent.spec.account == "" and no_dialog()
              and uid not in win._account_offer_tries)
        audit.clear()
        readings[acc.id] = None
        readings[third.id] = None
        win._account_offer_seen.clear()
        win._offer_account_switch(ws.id, agent.id)
        check("auto move: unreadable logins are no target and are read again",
              wait_for(lambda: any("ACCOUNT-OFFER-NONE" in l
                                   and "could not be read" in l
                                   for l in audit))
              and agent.spec.account == ""
              and win._account_offer_tries.get(uid, (0, 0))[1] == 1
              and uid not in win._account_offer_seen)

        # the user is typing: it waits, then moves once the box is clear
        readings[acc.id] = _codex_usage(20, 30)
        readings[third.id] = _codex_usage(60, 30)
        card = win._card_for_agent(agent.id)
        check("auto move: the agent agent has a card", card is not None)
        draft = {"on": True}
        if card is not None:
            card.has_draft = lambda: draft["on"]
        audit.clear()
        win._account_offer_seen.clear()
        win._offer_account_switch(ws.id, agent.id)
        if card is not None:
            check("auto move: no move while the user is typing in the card",
                  wait_for(lambda: uid in win._account_auto_wait)
                  and agent.spec.account == "" and no_dialog()
                  and any("ACCOUNT-AUTO-WAIT" in l for l in audit))
            time.sleep(0.1)
            app.processEvents()
            check("auto move: the wait is logged once, not every retry",
                  sum("ACCOUNT-AUTO-WAIT" in l for l in audit) == 1
                  and agent.spec.account == "")
            win.set_account_option("account_auto_move", False)
            check("auto move: turned off while it waits, the offer comes "
                  "for that cut-off",
                  wait_for(lambda: isinstance(win._account_offers.get(uid),
                                              AccountSwitchDialog))
                  and uid not in win._account_auto_wait
                  and agent.spec.account == "")
            dlg = win._account_offers.get(uid)
            if dlg is not None:
                dlg.reject()
            wait_for(lambda: uid not in win._account_offers)
            win.set_account_option("account_auto_move", True)
            win._account_offer_seen.clear()
            win._offer_account_switch(ws.id, agent.id)
            wait_for(lambda: uid in win._account_auto_wait)
            draft["on"] = False
        check("auto move: it moves to the login with the most room, no dialog",
              wait_for(lambda: agent.spec.account == acc.id)
              and agent.rig["released"] == [True] and no_dialog())
        check("auto move: that login lacks its model, so its strongest runs",
              agent.spec.model == "gpt-6-luna"
              and "gpt-6-luna" in agent.spec.args)
        check("auto move: it resumes its own conversation in its own folder",
              agent.spec.resume is True
              and (agent.spec.cwd, dict(agent.spec.lane)) == lane_before)
        check("auto move: the card says where it went, why and on what",
              any("moved to the account Work: Main ran out of usage, "
                  "resets " in n and "GPT-6-LUNA" in n
                  for n in agent.rig["notices"]))
        check("auto move: the audit line says auto=yes",
              any("ACCOUNT-FALLBACK" in l and "auto=yes" in l
                  and f"to={acc.id}" in l for l in audit))
        check("auto move: with Move back off, no plan to move back",
              agent.spec.switch_back == {})
        check("auto move: the carry-on line is typed once",
              wait_for(lambda: agent.rig["nudges"]
                       == [mw.ACCOUNT_CONTINUE_TEXT], 3))
        time.sleep(0.1)
        app.processEvents()
        check("auto move: and only once", agent.rig["nudges"]
              == [mw.ACCOUNT_CONTINUE_TEXT])
        # the plan-limit auto-continue claimed it before the move
        win._resume_pending.add(agent.id)
        win._auto_continue_agent(agent, agent.launched_at() - 5)
        check("auto move: an auto-continue claimed before the move types "
              "nothing", agent.rig["nudges"] == [mw.ACCOUNT_CONTINUE_TEXT]
              and agent.id not in win._resume_pending)
        agent._limit_blocked = True
        check("auto move: one cut-off moves it at most once",
              not win._offer_account_switch(ws.id, agent.id)
              and agent.spec.account == acc.id)
        # the banner of the login it left, latched again after the move
        win._account_offer_seen.clear()
        agent._limit_cut_off_at = time.time() - 600
        agent.rig["released"].clear()
        audit.clear()
        win._offer_account_switch(ws.id, agent.id)
        check("auto move: a cut-off from before the move moves nothing",
              wait_for(lambda: any("ACCOUNT-AUTO-SKIP" in l for l in audit))
              and agent.spec.account == acc.id
              and agent.rig["released"] == [])
        # a real cut-off on Work: on to Spare, never back to the spent Main
        agent._limit_blocked = False
        win._account_switched_at[uid] = time.time() - 120
        # the carry-on line went in on Work before this cut-off
        agent._last_submit_ts = time.time() - 90
        cut_off(agent)
        check("auto move: a new cut-off moves it on to a third login, not "
              "back to the spent one",
              wait_for(lambda: agent.spec.account == third.id))
    finally:
        f.close()


def test_account_auto_move_model_and_move_back():
    """A move keeps the agent's model when the login lists it. With Move
    back on the plan to return is kept across hops and ends when a hop lands
    on the first login with its model; an offer confirmed without Move back
    keeps no plan."""
    f = _AutoMove()
    win, readings, ws = f.win, f.readings, f.ws
    acc, third, wait_for = f.acc, f.third, f.wait_for
    rig, cut_off = f.rig, f.cut_off
    try:
        # same model when that login lists it; Move back records the plan
        win._account_switch_back = True
        other = rig("Cy", "gpt-6-sol")
        cut_off(other)
        check("auto move: the same model when that login lists it",
              wait_for(lambda: other.spec.account == acc.id)
              and other.spec.model == "gpt-6-sol"
              and not any("GPT" in n for n in other.rig["notices"]))
        check("auto move: with Move back on, the plan to move back is kept",
              other.spec.switch_back.get("account") == ""
              and other.spec.switch_back.get("model") == "gpt-6-sol")
        other._limit_blocked = False
        win._account_switched_at[other.spec.uid] = time.time() - 120
        other._last_submit_ts = time.time() - 90
        cut_off(other)
        check("auto move: a second hop keeps the plan to go back to the "
              "first login",
              wait_for(lambda: other.spec.account == third.id)
              and other.spec.switch_back.get("account") == ""
              and other.spec.switch_back.get("model") == "gpt-6-sol")
        # Spare runs out too, and Main has room again: home, on its model
        readings[""] = _codex_usage(10, 10)
        other._limit_blocked = False
        win._account_switched_at[other.spec.uid] = time.time() - 120
        other._last_submit_ts = time.time() - 90
        cut_off(other)
        check("auto move: a hop back to the first login restores its model "
              "and ends the plan",
              wait_for(lambda: other.spec.account == "")
              and other.spec.model == "gpt-6-sol"
              and other.spec.switch_back == {}
              and any("the model it had there" in n
                      for n in other.rig["notices"]))
        readings[""] = _codex_usage(100, 50)
        # a confirmed offer follows its own checkbox, not the kept plan
        other.spec.switch_back = {"v": 1, "account": acc.id, "model": "x",
                                  "effort": "", "reset_at": 0.0, "at": 1.0,
                                  "exact": True}
        other._limit_blocked = True
        check("auto move: an offer confirmed without Move back keeps no plan",
              win._fallback_switch(ws.id, other, third.id, "gpt-6-luna",
                                   False) == ""
              and other.spec.switch_back == {})
        win._account_switch_back = False
    finally:
        f.close()


def test_account_auto_move_waits_for_the_user():
    """A move never stops a turn still open after the cut-off, nor an agent
    with keys typed and not sent (Codex's box shows no draft to the caret,
    so typed keys count), and the carry-on line waits for a key not drawn
    yet. A carry-on held by keys says so on the card."""
    from app.process_worker import AgentKind, build_spec

    f = _AutoMove()
    win, audit, ws = f.win, f.audit, f.ws
    acc, app, mw = f.acc, f.app, f.mw
    wait_for, rig, cut_off = f.wait_for, f.rig, f.cut_off
    try:
        # a line went in after the cut-off: its turn is not stopped
        sent = rig("Cs", "gpt-6-sol")
        audit.clear()
        turn = {"open": True}
        sent.turn_pending = lambda: turn["open"]
        sent._last_submit_ts = time.time()
        cut_off(sent)
        check("auto move: a turn still open after the cut-off is never "
              "stopped",
              wait_for(lambda: any("ACCOUNT-AUTO-WAIT" in l and "Cs" in l
                                   for l in audit))
              and sent.spec.account == "" and sent.rig["released"] == [])
        turn["open"] = False
        check("auto move: once that turn ended and it is still cut off, it "
              "moves", wait_for(lambda: sent.spec.account == acc.id))

        # keys typed since the last line, in a box that shows anything
        # (Codex's has no caret-readable draft): held, with a notice
        keyed = rig("Ck", "gpt-6-sol")
        kcard = win._card_for_agent(keyed.id)
        check("auto move: the keyed agent has a card", kcard is not None)
        if kcard is not None:
            kcard.has_draft = lambda: False
            kcard.input_box_has_text = lambda: True
            keyed._last_key_ts = time.time()
            cut_off(keyed)
            check("auto move: keys typed and not sent hold the move",
                  wait_for(lambda: keyed.spec.uid in win._account_auto_wait)
                  and keyed.spec.account == ""
                  and any("once what is typed in its box is sent" in n
                          for n in keyed.rig["notices"]))
            # the readings get old while the user keeps typing: they are
            # read again, and the card is not told the same thing again
            kuid = keyed.spec.uid
            wait = win._account_auto_wait[kuid]
            old_at = time.time() - mw.ACCOUNT_AUTO_FRESH_S - 1
            win._account_auto_wait[kuid] = wait[:4] + (old_at,) + wait[5:]
            check("auto move: a fresh reading while it waits says nothing "
                  "new on the card",
                  wait_for(lambda: kuid in win._account_auto_wait
                           and win._account_auto_wait[kuid][4] > old_at + 1)
                  and keyed.spec.account == ""
                  and sum("once what is typed in its box" in n
                          for n in keyed.rig["notices"]) == 1)
            keyed._last_submit_ts = time.time()
            check("auto move: sent, it moves",
                  wait_for(lambda: keyed.spec.account == acc.id))
            # after the move a stray key in the box holds the carry-on line:
            # the card says to carry on by hand, a real draft gets no word
            keyed.rig["nudges"].clear()
            keyed._last_key_ts = time.time() + 1
            before = len(keyed.rig["notices"])
            win._carry_on_after_switch(keyed)
            check("auto move: a carry-on held by keys only says so on the card",
                  keyed.rig["nudges"] == []
                  and keyed.rig["notices"][before:]
                  == ["[moved to another account; type to carry on]"])
            kcard.has_draft = lambda: True
            win._carry_on_after_switch(keyed)
            check("auto move: a carry-on held by a real draft adds no notice",
                  keyed.rig["nudges"] == []
                  and len(keyed.rig["notices"]) == before + 1)

        # a key just typed the box has not drawn yet (a paste still echoing)
        # reads as an empty box: held until it has had time to show
        echo = rig("Ce", "gpt-6-sol")
        ecard = win._card_for_agent(echo.id)
        check("auto move: the echo agent has a card", ecard is not None)
        if ecard is not None:
            ecard.has_draft = lambda: False
            ecard.input_box_has_text = lambda: False
            echo._last_key_ts = time.time() + 60
            audit.clear()
            cut_off(echo)
            check("auto move: a Codex key in a box that reads empty holds "
                  "the move",
                  wait_for(lambda: any("ACCOUNT-AUTO-WAIT" in l and "Ce" in l
                                       for l in audit))
                  and echo.spec.account == "")
            # a multi-line Codex draft paused on a blank row reads empty
            # long after its keys were drawn: still held
            echo._last_key_ts = time.time() - mw.ACCOUNT_KEY_ECHO_S - 1
            time.sleep(0.1)
            app.processEvents()
            check("auto move: and still held once that key had time to show",
                  echo.spec.account == ""
                  and echo.spec.uid in win._account_auto_wait)
            echo._last_submit_ts = time.time()
            check("auto move: the line sent, it moves",
                  wait_for(lambda: echo.spec.account == acc.id))

        # Claude's box is read from the caret: an empty one is trusted once
        # a key had time to show in it, and not before
        cl = win.manager.add_terminal(
            ws.id, build_spec(AgentKind.CLAUDE, "Cl", cwd=SCRATCH_CWD),
            autostart=False)
        clcard = win._card_for_agent(cl.id)
        check("auto move: the cl agent has a card", clcard is not None)
        if clcard is not None:
            clcard.has_draft = lambda: False
            clcard.input_box_has_text = lambda: False
            cl._session_started = time.time() - 30
            cl._last_key_ts = time.time()
            check("auto move: a Claude key not drawn yet is held, not read as "
                  "a draft", win._key_unechoed(cl) and not win._maybe_draft(cl))
            nudged = []
            cl.is_running = lambda: True
            cl.prompt_ready = lambda: True
            cl.is_busy = lambda: False
            cl.nudge = lambda text, *a, **k: (nudged.append(text), True)[1]
            win._carry_on_after_switch(cl)
            check("auto move: the carry-on waits for a key not drawn yet",
                  nudged == [])
            cl._last_key_ts = time.time() - mw.ACCOUNT_KEY_ECHO_S - 1
            check("auto move: then types the carry-on line into the empty box",
                  wait_for(lambda: nudged == [mw.ACCOUNT_CONTINUE_TEXT], 3)
                  and not win._key_unechoed(cl))
    finally:
        f.close()


def test_account_auto_move_skips_and_off():
    """A stopped agent is left to the user, a cut-off past its own reset
    stays put (a passed weekly bare clock proves nothing and still moves),
    and with the option off the offer dialog appears and nothing moves by
    itself."""
    from app.widgets.account_switch_dialog import AccountSwitchDialog

    f = _AutoMove()
    win, audit, acc = f.win, f.audit, f.acc
    wait_for, rig, cut_off = f.wait_for, f.rig, f.cut_off
    try:
        # stopped by hand while the readings were out: not moved
        stopped = rig("Cq", "gpt-6-sol")
        stopped.is_running = lambda: False
        audit.clear()
        cut_off(stopped)
        check("auto move: a stopped agent is left to the user",
              wait_for(lambda: any("ACCOUNT-AUTO-SKIP" in l and "Cq" in l
                                   and "stopped" in l for l in audit))
              and stopped.spec.account == "")

        # its own limit has already reset: the auto-continue's, not a move
        late = rig("Cz", "gpt-6-sol")
        cut_off(late, resets_in=-60)
        check("auto move: a cut-off past its own reset stays put",
              wait_for(lambda: any("ACCOUNT-AUTO-SKIP" in l
                                   and "Cz" in l for l in audit))
              and late.spec.account == "")

        # a weekly window's bare clock that has passed proves nothing
        weekly = rig("Cv", "gpt-6-sol")
        weekly._limit_window = "weekly"
        weekly._limit_reset_exact = False
        cut_off(weekly, resets_in=-60)
        check("auto move: a passed weekly bare clock still moves it",
              wait_for(lambda: weekly.spec.account == acc.id))

        # option off: the offer, and nothing moves by itself
        win.set_account_option("account_auto_move", False)
        asked = rig("Cw", "gpt-6-sol")
        cut_off(asked)
        check("auto move: off, the offer dialog appears instead",
              wait_for(lambda: isinstance(
                  win._account_offers.get(asked.spec.uid),
                  AccountSwitchDialog)))
        check("auto move: off, nothing moves by itself",
              asked.spec.account == "" and asked.rig["released"] == [])
        dlg = win._account_offers.get(asked.spec.uid)
        if dlg is not None:
            dlg.reject()
    finally:
        f.close()


def test_review_retries_on_another_account():
    """With Retry reviews on another account on, a reviewer that ran out of
    usage runs again on the provider's next login, on the strongest model
    that login lists when it lacks the reviewer's, and the review counts."""
    from app import account_fallback, reviewers

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-review-acc-"))
    work = tmp / "work"
    _codex_catalog(str(work), "gpt-6-luna")
    rows = {"openai": [
        {"id": "", "label": "Main", "env": {}, "unset": ["CODEX_HOME"]},
        {"id": "w", "label": "Work", "env": {"CODEX_HOME": str(work)},
         "unset": []}]}
    check("review retry: the file keeps only a login's folder variable",
          reviewers.clean_accounts({"openai": [
              {"label": "x", "env": {"PATH": "C:/evil"}, "unset": []},
              rows["openai"][0], rows["openai"][1]]}) == rows
          and reviewers.clean_accounts({"gemini": rows["openai"]}) == {})
    check("review retry: a row with a malformed unset list is dropped, not "
          "a crash",
          reviewers.clean_accounts({"openai": [
              {"label": "x", "env": {}, "unset": [{"a": 1}]},
              rows["openai"][0], rows["openai"][1]]}) == rows)
    path = str(tmp / "reviewers" / "u1.json")
    reviewers.write_file(path, [{"provider": "openai",
                                 "model": "gpt-6.2-sol", "effort": "high"}],
                         accounts=rows)
    runs = []
    answers = {}

    def fake_run(r, base, program, out, procs, env=None):
        home = (env or {}).get("CODEX_HOME", "")
        runs.append((r["model"], home))
        if env is None:
            out["code"], out["text"] = 1, ("ERROR: You've hit your usage "
                                           "limit. Try again at 3:42 PM.")
        else:
            out["code"], out["text"] = answers.get(home, (0, "NO FINDINGS"))

    old_home = os.environ.pop("CODEX_HOME", None)
    import contextlib
    import io
    try:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = run_stubbed_review(path, fake_run)
        text = buf.getvalue()
        check("review retry: the review passes on the other login",
              code == 0 and runs == [("gpt-6.2-sol", ""),
                                     ("gpt-6-luna", str(work))], runs)
        check("review retry: the output says which login and model reviewed",
              "on the account Work with" in text and "strongest" in text,
              text[-400:])
        check("review retry: no limit note is left",
              not os.path.exists(reviewers.limit_state_path(path)))
        broken = tmp / "broken"
        rows["openai"].insert(1, {"id": "b", "label": "Broken",
                                  "env": {"CODEX_HOME": str(broken)},
                                  "unset": []})
        reviewers.write_file(path, [{"provider": "openai",
                                     "model": "gpt-6.2-sol",
                                     "effort": "high"}], accounts=rows)
        answers[str(broken)] = (1, "Error: not logged in")
        runs.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            code = run_stubbed_review(path, fake_run)
        check("review retry: a login that fails otherwise is passed over",
              code == 0 and [h for _m, h in runs]
              == ["", str(broken), str(work)], runs)
        answers[str(work)] = (1, "ERROR: You've hit your usage limit. "
                                 "Try again at Dec 9th, 2026 9:00 AM.")
        with contextlib.redirect_stdout(io.StringIO()):
            code = run_stubbed_review(path, fake_run)
        note = json.loads(Path(reviewers.limit_state_path(path)).read_text(
            encoding="utf-8"))
        check("review retry: with none finishing, the note waits for the "
              "first login's own reset",
              code == 1 and "3:42 PM" in note["reviewers"][0]["text"]
              and "Dec 9th" not in note["reviewers"][0]["text"], note)
        _clear_registry()
        check("review retry: one login is nothing to retry on",
              account_fallback.reviewer_accounts() == {})
    finally:
        if old_home is not None:
            os.environ["CODEX_HOME"] = old_home
        _clear_registry()


def test_usage_pill_account_menu():
    """Right-click on a usage pill: a menu of the provider's logins that
    sets where New Agent's Account picker starts, with each login's usage
    filled in off the GUI thread. Running agents keep their own login, an
    open Accounts and Integrations re-reads the file, and Gemini has no
    picker. The pill's own menu replaces the top bar's on a right-click."""
    import time
    from types import SimpleNamespace
    from PySide6.QtCore import QPoint
    from PySide6.QtGui import QContextMenuEvent
    from PySide6.QtWidgets import QApplication
    from app import accounts
    from app.session_store import SessionStore
    from app.process_worker import AgentKind, build_spec
    from app.widgets.pill_account_menu import row_text
    from main import create_main_window, setup_application

    app = QApplication.instance() or QApplication([])
    setup_application(app)
    _clear_registry()
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-pill-menu-"))
    win = create_main_window(SessionStore(path=tmp / "s.json"))
    real_fetch = accounts.fetch_usage
    try:
        reg = accounts.Registry.load()
        work = reg.add("openai", "Work & Co")
        spare = reg.add("openai", "Spare")
        vault = reg.add("openai", "Vault")
        Path(work.home, "auth.json").write_text("{}")   # signed in
        # a Codex that keeps its login in the OS keyring writes no auth.json
        Path(vault.home, "config.toml").write_text(
            'cli_auth_credentials_store = "keyring"\n')
        reads = []

        def fetch(acc):
            reads.append(acc.id)
            return SimpleNamespace(limits=[SimpleNamespace(
                short="5h", percent=23.0)])
        accounts.fetch_usage = fetch

        # the pill hands its right-click on instead of the bar's menu
        pill = win.top_bar.codex_badge
        got = []
        win.top_bar.usageAccountMenuRequested.connect(
            lambda k, p: got.append(k))
        ev = QContextMenuEvent(QContextMenuEvent.Reason.Mouse,
                               QPoint(3, 3), QPoint(30, 30))
        win.top_bar.usageAccountMenuRequested.disconnect(
            win._open_pill_account_menu)
        try:
            pill.contextMenuEvent(ev)
        finally:
            win.top_bar.usageAccountMenuRequested.connect(
                win._open_pill_account_menu)
        check("pill menu: a right-click asks for its provider's menu",
              got == ["codex_five_hour"] and ev.isAccepted(), got)
        pill._set_text("x")
        check("pill menu: the tooltip says where the menu is",
              pill.toolTip().endswith(pill.MENU_HINT), pill.toolTip())

        ws = win.manager.create_workspace("Pill", SCRATCH_CWD)
        agent = win.manager.add_terminal(
            ws.id, build_spec(AgentKind.OPENAI, "C", cwd=SCRATCH_CWD),
            autostart=False)

        win._open_pill_account_menu("codex_secondary", QPoint(0, 0))
        menu = win._pill_menu
        check("pill menu: both Codex pills open the Codex logins",
              menu.key == "openai"
              and list(menu.rows) == ["", work.id, spare.id, vault.id],
              list(menu.rows))
        check("pill menu: the default for new agents is ticked",
              menu.rows[""].isChecked()
              and not menu.rows[work.id].isChecked())
        check("pill menu: a login with no login file says so",
              menu.rows[spare.id].text().endswith("not signed in"),
              menu.rows[spare.id].text())
        check("pill menu: a keyring login is not called signed out",
              menu.rows[vault.id].text() == "Vault",
              menu.rows[vault.id].text())
        deadline = time.monotonic() + 10
        while (win._pill_usage_reading
               and time.monotonic() < deadline):
            app.processEvents()
            time.sleep(0.01)
        app.processEvents()
        check("pill menu: a signed-in login's usage fills in, the main "
              "login and an unsigned one are never read",
              reads == [work.id]
              and menu.rows[work.id].text() == "Work && Co\t5h 23%",
              (reads, menu.rows[work.id].text()))
        menu.close()
        app.processEvents()

        win._open_pill_account_menu("codex_five_hour", QPoint(0, 0))
        menu = win._pill_menu
        check("pill menu: a fresh reading is reused, not read again",
              reads == [work.id]
              and menu.rows[work.id].text().endswith("5h 23%"), reads)

        reloads = []
        win._accounts_dialog = SimpleNamespace(
            reload_registry=lambda: reloads.append(1))
        menu.rows[work.id].trigger()
        check("pill menu: picking a login makes it the default for new "
              "agents, and an open Accounts dialog re-reads the file",
              accounts.load().active("openai") == work.id and reloads == [1])
        check("pill menu: an agent that exists stays on its own login",
              agent.spec.account == "" and not agent.is_running())
        menu.close()
        app.processEvents()

        win._accounts_dialog = None
        win._open_pill_account_menu("gemini_five_hour", QPoint(0, 0))
        menu = win._pill_menu
        texts = [a.text() for a in menu.actions()]
        check("pill menu: Gemini has no picker, only the one-login note "
              "and the way to Accounts and Integrations",
              not menu.rows and any("one login" in t for t in texts)
              and texts[-1] == "Accounts and Integrations...", texts)
        menu.close()
        app.processEvents()

        check("pill menu: a label's '&' is shown, not made a shortcut",
              row_text(work, "", True) == "Work && Co")
    finally:
        accounts.fetch_usage = real_fetch
        _clear_registry()
        win.close()


def test_accounts_dialog_reloads_the_registry():
    """A default picked outside Accounts and Integrations (a usage pill's
    right-click) must not be undone by the dialog's next save of its own
    old copy."""
    from PySide6.QtWidgets import QApplication
    from app import accounts
    from app.widgets.accounts_dialog import AccountsDialog

    app = QApplication.instance() or QApplication([])
    _clear_registry()
    try:
        reg = accounts.Registry.load()
        work = reg.add("claude", "Work")
        dlg = AccountsDialog(
            lambda p: [], lambda *a: "", lambda acc: "", registry=reg,
            status_reader=lambda acc: accounts.Status(acc.is_main),
            usage_reader=lambda acc: None, detected=lambda k: True)
        dlg._message = lambda *a, **k: None
        outside = accounts.Registry.load()
        outside.set_active("claude", work.id)
        dlg.reload_registry()
        dlg.registry.rename("claude", work.id, "Work 2")
        check("dialog: a save after a reload keeps the outside default",
              accounts.Registry.load().active("claude") == work.id)
        dlg.close()
        app.processEvents()
    finally:
        _clear_registry()


def test_picked_login_moves_pill_reviewers_and_models():
    """Picking another Codex login on the pill moves the pill's reading to
    it, Codex reviewers run on it whatever login the reviewing agent is on,
    and the Reviewers dialog and New Agent list that login's own models,
    not the main login's (a user picked a bigger plan and still saw the
    old plan's usage and only its models)."""
    import time
    from PySide6.QtWidgets import QApplication
    from app import account_fallback, accounts, reviewers
    from app.process_worker import AgentKind, build_spec
    from app.session_store import SessionStore
    from app.widgets.main_window import AddTerminalDialog
    from main import create_main_window, setup_application
    from .harness import resume_list_loaded

    app = QApplication.instance() or QApplication([])
    setup_application(app)
    _clear_registry()
    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-picked-login-"))
    win = create_main_window(SessionStore(path=tmp / "s.json"))
    real_fetch = accounts.fetch_usage
    old_home = os.environ.pop("CODEX_HOME", None)
    try:
        reg = accounts.Registry.load()
        plus = reg.add("openai", "Plus")
        Path(plus.home, "auth.json").write_text("{}")
        _codex_catalog(plus.home, "gpt-6.2-sol", "gpt-6-luna")

        from app.codex_usage import CodexLimit, CodexUsage

        def reading(pct):
            return CodexUsage(limit=CodexLimit(pct, None, 5 * 3600),
                              fetched_at=time.time())
        poller = win.usage_poller("codex")
        polls = []
        poller.poll = lambda: polls.append(1)
        poller.deliver(reading(10.0))
        check("picked login: the pill reads the main login by default",
              poller.login() == "" and poller.reading() is not None)

        ws = win.manager.create_workspace("Picked", SCRATCH_CWD)
        agent = win.manager.add_terminal(
            ws.id, build_spec(AgentKind.CLAUDE, "C", cwd=SCRATCH_CWD),
            autostart=False)
        win._pick_pill_account("openai", plus.id)
        check("picked login: the pick moves the pill and drops the old "
              "login's number",
              poller.login() == plus.id and poller.reading() is None
              and win._usage_login("openai") == plus.id)
        poller._arrived((reading(10.0), ""))
        check("picked login: a fetch for the old login is thrown away and "
              "the new one read",
              poller.reading() is None and polls, polls)
        poller.deliver(reading(0.0))
        check("picked login: the new login's reading lands on the pill",
              poller.reading() is not None and poller.login() == plus.id)

        check("picked login: reviewers run on the picked login",
              win.manager.review_logins.get("openai", {}).get("id")
              == plus.id
              and win.manager.review_logins["openai"]["env"]
              == {"CODEX_HOME": plus.home}, win.manager.review_logins)
        check("picked login: its spent reading holds a review of an agent "
              "on another login",
              win._review_spent_for(agent, {"openai": 6.0})
              == {"openai": 6.0})
        poller._login = ""
        check("picked login: a reading of another login does not",
              win._review_spent_for(agent, {"openai": 6.0}) == {})
        poller._login = plus.id

        path = str(tmp / "reviewers" / "u1.json")
        reviewers.write_file(path, [{"provider": "openai",
                                     "model": "gpt-6.2-sol",
                                     "effort": "high"}],
                             logins=win.manager.review_logins)
        runs = []

        def fake_run(r, base, program, out, procs, env=None):
            runs.append((env or {}).get("CODEX_HOME", ""))
            out["code"], out["text"] = 0, "NO FINDINGS"
        import contextlib
        import io
        with contextlib.redirect_stdout(io.StringIO()):
            code = run_stubbed_review(path, fake_run)
        check("picked login: the runner applies the picked login",
              code == 0 and runs == [plus.home], runs)
        check("picked login: a file login can only set the folder variable",
              reviewers.clean_logins({"openai": {
                  "label": "x", "env": {"PATH": "C:/evil"}, "unset": []},
                  "gemini": win.manager.review_logins["openai"]}) == {})

        choices, _found = win._reviewer_dialog_inputs()
        catalog = choices.get("openai", [])
        check("picked login: the Reviewers dialog offers the picked login's "
              "models and greys out the ones its plan lacks",
              [v for _l, v, ok in catalog if ok]
              == ["gpt-6.2-sol", "gpt-6-luna"]
              and "gpt-6.2-astra" in [v for _l, v, ok in catalog if not ok],
              catalog)

        dlg = AddTerminalDialog("Agent 1", cwd=SCRATCH_CWD)
        resume_list_loaded(dlg)
        codex = dlg.kind_combo.findData(AgentKind.OPENAI)
        check("picked login: New Agent offers Codex", codex >= 0)
        if codex >= 0:
            dlg.kind_combo.setCurrentIndex(codex)
            dlg._on_kind_changed(codex)
            values = [dlg.model_combo.itemData(i)
                      for i in range(dlg.model_combo.count())
                      if dlg.model_combo.model().item(i).isEnabled()]
            check("picked login: New Agent lists the picked login's models",
                  dlg.account_combo.currentData() == plus.id
                  and values == ["", "gpt-6.2-sol", "gpt-6-luna"], values)
            dlg.account_combo.setCurrentIndex(0)
            dlg._follow_account_pick()
            values = [dlg.model_combo.itemData(i)
                      for i in range(dlg.model_combo.count())
                      if dlg.model_combo.model().item(i).isEnabled()]
            check("picked login: picking Main lists Main's models",
                  values != ["", "gpt-6.2-sol", "gpt-6-luna"], values)
        dlg.close()

        # a reading of the new pick that went out before the pill
        # followed it is the new login's, never filed as the old one's
        poller._login = ""
        poller._arrived((reading(20.0), plus.id))
        check("picked login: a reading of the new pick that beat the "
              "follow lands as the new login's",
              poller.login() == plus.id and poller.reading() is not None
              and poller.reading().limit.percent == 20.0,
              poller.login())

        # a pill stopped because its login had no sign-in polls again
        # when Accounts and Integrations changes or closes
        poller.wanted = lambda: True
        poller._started = True   # main.py started polling (start())
        poller.stop()
        polls.clear()
        win._on_accounts_changed()
        check("picked login: a pill stopped for a missing sign-in polls "
              "again after Accounts and Integrations",
              poller.is_running() and polls, polls)
        del poller.wanted

        # the picked login's plan lacks the reviewer's model: the first
        # run takes its strongest, not a run doomed to fail
        reviewers.write_file(path, [{"provider": "openai",
                                     "model": "gpt-6.2-max",
                                     "effort": "high"}],
                             logins=win.manager.review_logins)
        models = []

        def fake_model_run(r, base, program, out, procs, env=None):
            models.append(r["model"])
            out["code"], out["text"] = 0, "NO FINDINGS"
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            code = run_stubbed_review(path, fake_model_run)
        check("picked login: a model the picked plan lacks runs as its "
              "strongest, and says so",
              code == 0 and models == ["gpt-6.2-sol"]
              and "doesn't offer" in said.getvalue(), models)

        # a picked login never signed in: reviewers stay on the main one,
        # so the Reviewers dialog lists the main one's models
        pro = accounts.Registry.load().add("openai", "Pro")
        _codex_catalog(pro.home, "gpt-pro-only")
        accounts.Registry.load().set_active("openai", pro.id)
        choices, _found = win._reviewer_dialog_inputs()
        catalog = choices.get("openai", [])
        check("picked login: a never signed-in pick doesn't offer its models "
              "for reviewers that won't run on it",
              "gpt-pro-only" not in [v for _l, v, ok in catalog if ok]
              and account_fallback.reviewer_logins().get(
                  "openai", {}).get("id") != pro.id, catalog)
        accounts.Registry.load().set_active("openai", plus.id)

        win._pick_pill_account("openai", "")
        check("picked login: picking Main moves the pill back",
              poller.login() == ""
              and account_fallback.reviewer_logins().get(
                  "openai", {}).get("id", "") == "")
    finally:
        accounts.fetch_usage = real_fetch
        if old_home is not None:
            os.environ["CODEX_HOME"] = old_home
        _clear_registry()
        win.close()


def test_review_codex_sandbox_per_login():
    """Codex's Windows sandbox is set up per CODEX_HOME. A picked login
    whose folder never had it reviews on the agent's own login and says how
    to set it up; one whose sandbox fails anyway is rerun there; neither
    moves to an own login without the reviewer's model (an Astra review once
    died on a Go login with "model is not supported");
    and a Codex reviewer that never got a shell does not count as finished
    though it exits 0 (every review on a fresh extra login failed that way,
    with error 1223, and was still recorded as a review)."""
    import contextlib
    import io
    from app import reviewers

    tmp = Path(tempfile.mkdtemp(prefix="ai-hive-review-sandbox-"))
    own, plus = tmp / "own", tmp / "plus"
    for home in (own, plus):
        (home / ".sandbox").mkdir(parents=True)
        (home / "config.toml").write_text('[windows]\nsandbox = "elevated"\n')
    (own / reviewers.CODEX_SANDBOX_MARKER).write_text("{}")
    login = {"openai": {"id": "p", "label": "Plus",
                        "env": {"CODEX_HOME": str(plus)}, "unset": []}}
    path = str(tmp / "reviewers" / "u1.json")
    reviewers.write_file(path, [{"provider": "openai", "model": "gpt-6.2-sol",
                                 "effort": "high"}], logins=login)
    fail = ("exec\npowershell.exe -Command 'git diff' in C:\\x\n"
            " exited -1 in 0ms:\nFailed to create unified exec process: "
            "orchestrator_helper_launch_canceled: ShellExecuteExW failed to "
            "launch setup helper: 1223\ncodex\nI could not inspect the diff.")
    runs, models, answers = [], [], {}

    def fake_run(r, base, program, out, procs, env=None):
        home = (env or {}).get("CODEX_HOME", "")
        runs.append(home)
        models.append(r["model"])
        out["code"], out["text"] = answers.get(home, (0, "NO FINDINGS"))

    def offers(home, *slugs):
        (home / "models_cache.json").write_text(json.dumps({"models": [
            {"slug": s, "visibility": "list", "priority": i}
            for i, s in enumerate(slugs)]}))

    old_home = os.environ.get("CODEX_HOME")
    os.environ["CODEX_HOME"] = str(own)

    def review():
        runs.clear()
        models.clear()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = run_stubbed_review(path, fake_run)
        return code, buf.getvalue()
    try:
        r = {"provider": "openai"}
        check("review sandbox: Codex's own failure line means no shell",
              reviewers.sandbox_failed(r, fail))
        check("review sandbox: a diff or file quoting that line does not",
              not reviewers.sandbox_failed(
                  r, '+    "Failed to create unified exec process: '
                     'x setup helper: 1223"')
              and not reviewers.sandbox_failed({"provider": "claude"}, fail)
              and not reviewers.sandbox_failed(
                  r, "exec\ntype err.log in C:\\x\n succeeded in 9ms:\n"
                     "Failed to create unified exec process: "
                     "x setup helper: 1223"), fail)

        (plus / "config.toml").write_text('[windows]\nsandbox = "unelevated"\n')
        code, _text = review()
        check("review sandbox: a login on another sandbox mode needs no "
              "marker and reviews on itself",
              code == 0 and runs == [str(plus)], runs)
        (plus / "config.toml").write_text('[windows]\nsandbox = "elevated"\n')

        (plus / "config.toml").write_text(
            '[windows]\nsandbox = "elevated"\n[features]\nprefer_mxc = true\n')
        code, _text = review()
        check("review sandbox: a login that prefers MXC needs no marker "
              "either", code == 0 and runs == [str(plus)], runs)
        (plus / "config.toml").write_text('[windows]\nsandbox = "elevated"\n')

        offers(plus, "gpt-6.2-sol", "gpt-6-luna")
        offers(own, "gpt-6-luna")
        code, text = review()
        check("review sandbox: a picked login never set up does not move to "
              "an own login without the model",
              code == 1 and runs == []
              and "never set up for the account Plus" in text
              and "doesn't offer GPT-6.2-Sol" in text
              and f"CODEX_HOME set to {plus}" in text
              and "recorded this review" not in text, (runs, text[-900:]))
        offers(own, "gpt-6.2-sol", "gpt-6-luna")

        code, text = review()
        check("review sandbox: a picked login never set up reviews on the "
              "agent's own login and says how to set it up",
              code == 0 and runs == [""]
              and "never set up for the account Plus" in text
              and str(plus) in text, (runs, text[-500:]))
        check("review sandbox: ...and that review counts",
              code == 0 and "recorded this review" in text
              and len(reviewers.read_receipts(str(Path(path).parent))) == 3,
              text[-300:])

        (plus / reviewers.CODEX_SANDBOX_MARKER).write_text("{}")
        code, _text = review()
        check("review sandbox: a picked login set up reviews on itself",
              code == 0 and runs == [str(plus)], runs)

        answers[str(plus)] = (0, fail)
        code, text = review()
        check("review sandbox: a picked login whose sandbox fails anyway is "
              "rerun on the agent's own login",
              code == 0 and runs == [str(plus), ""]
              and models == ["gpt-6.2-sol"] * 2
              and "could not start on the account Plus" in text
              and "has to be done again" in text,
              (runs, models, text[-500:]))

        offers(own, "gpt-6-luna")
        code, text = review()
        check("review sandbox: ...but not when the own login lacks the "
              "model: the failure names the picked login and the new setup",
              code == 1 and runs == [str(plus)]
              and "The sandbox failed on the account Plus" in text
              and "has to be done again" in text
              and "running it on" not in text
              and "recorded this review" not in text,
              (runs, text[-900:]))
        for home in (own, plus):
            (home / "models_cache.json").unlink()

        answers[""] = (0, fail)
        login["openai"]["env"] = {"CODEX_HOME": str(own)}
        reviewers.write_file(path, [{"provider": "openai",
                                     "model": "gpt-6.2-sol",
                                     "effort": "high"}], logins=login)
        answers[str(own)] = (0, fail)
        code, text = review()
        check("review sandbox: a picked login that is the agent's own is "
              "not rerun on itself",
              code == 1 and runs == [str(own)]
              and "running it on" not in text, (runs, text[-500:]))
        login["openai"]["env"] = {"CODEX_HOME": str(plus)}
        reviewers.write_file(path, [{"provider": "openai",
                                     "model": "gpt-6.2-sol",
                                     "effort": "high"}], logins=login)
        code, text = review()
        check("review sandbox: a reviewer that never got a shell did not "
              "finish, though it exited 0",
              code == 1 and "could not start Codex's sandbox" in text
              and "The sandbox failed on this agent's own login" in text
              and "every reviewer finished" not in text
              and "recorded this review" not in text
              and "pick other reviewers" not in text, text[-600:])
        answers.clear()

        # the usage-limit retry passes a login with no sandbox over
        (plus / reviewers.CODEX_SANDBOX_MARKER).unlink()
        work = tmp / "work"
        (work / ".sandbox").mkdir(parents=True)
        (work / reviewers.CODEX_SANDBOX_MARKER).write_text("{}")
        rows = {"openai": [
            {"id": "p", "label": "Plus", "env": {"CODEX_HOME": str(plus)},
             "unset": []},
            {"id": "w", "label": "Work", "env": {"CODEX_HOME": str(work)},
             "unset": []}]}
        reviewers.write_file(path, [{"provider": "openai",
                                     "model": "gpt-6.2-sol",
                                     "effort": "high"}], accounts=rows)
        answers[""] = (1, "ERROR: You've hit your usage limit. "
                          "Try again at 3:42 PM.")
        code, text = review()
        check("review sandbox: the usage retry passes a login with no "
              "sandbox over",
              code == 0 and runs == ["", str(work)]
              and "passed over" in text, (runs, text[-500:]))

        # moved off the picked login, then out of usage on the own one:
        # the retry knows where it really ran
        rows["openai"].insert(0, {"id": "o", "label": "Own",
                                  "env": {"CODEX_HOME": str(own)},
                                  "unset": []})
        reviewers.write_file(path, [{"provider": "openai",
                                     "model": "gpt-6.2-sol",
                                     "effort": "high"}], accounts=rows,
                             logins=login)
        code, text = review()
        check("review sandbox: a review moved to the own login retries on "
              "the others, not the own one again",
              code == 0 and runs == ["", str(work)]
              and "on the account Own" not in text, (runs, text[-500:]))
    finally:
        if old_home is None:
            os.environ.pop("CODEX_HOME", None)
        else:
            os.environ["CODEX_HOME"] = old_home


def test_accounts_dialog_starts_from_the_pill_reading():
    """Accounts and Integrations shows the pills' reading of a login and
    asks the network only for the logins no pill reads, so opening it right
    after a pill's poll no longer gets "asked too often". Refresh reads
    them all, and a failed read keeps the pill's number."""
    import time
    from PySide6.QtWidgets import QApplication
    from app import accounts
    from app.claude_usage import Limit, Usage
    from app.widgets.accounts_dialog import AccountsDialog

    app = QApplication.instance() or QApplication([])
    _clear_registry()
    try:
        reg = accounts.Registry.load()
        work = reg.add("claude", "Work")
        pill = Usage(limits=(Limit("five_hour", "x", "5h", 12.0, None),
                             Limit("seven_day", "x", "7d", 40.0, None)),
                     fetched_at=time.time())
        fetched = []
        flips = []

        def usage(acc):
            fetched.append((acc.provider, acc.id))
            if acc.provider == "claude" and acc.is_main:
                return Usage(error="http 429")
            return Usage(limits=(Limit("five_hour", "x", "5h", 3.0, None),))

        def wait(dlg):
            deadline = time.monotonic() + 10
            while ((dlg._status_job is not None or dlg._usage_job is not None)
                   and time.monotonic() < deadline):
                app.processEvents()
                time.sleep(0.01)

        dlg = AccountsDialog(
            lambda p: [], lambda *a: "", lambda acc: "", registry=reg,
            status_reader=lambda acc: accounts.Status(True, who="me"),
            usage_reader=usage, detected=lambda k: True,
            known_reading=lambda p, a: pill if (p, a) == ("claude", "")
            else None, usage_left=lambda: False,
            set_usage_left=flips.append)
        dlg._message = lambda *a, **k: None
        wait(dlg)
        main = dlg.card("claude", "")
        check("accounts usage: the pill's login is not read again on open",
              ("claude", "") not in fetched and ("claude", work.id) in fetched)
        check("accounts usage: its card shows the pill's windows",
              [m.used for m in main.meters] == [12.0, 40.0]
              and main.usage_note.isHidden())
        check("accounts usage: another login shows its own reading",
              [m.used for m in dlg.card("claude", work.id).meters] == [3.0])
        fetched.clear()
        dlg.refresh(force=True)
        wait(dlg)
        check("accounts usage: Refresh reads the pill's login too",
              ("claude", "") in fetched)
        check("accounts usage: a failed read keeps the pill's number",
              [m.used for m in main.meters] == [12.0, 40.0]
              and "Last read" in main.usage_note.text())
        now = time.time()
        newer = Usage(limits=(Limit("five_hour", "x", "5h", 20.0, None),),
                      fetched_at=time.time() + 1)
        dlg.readings[("claude", "")] = newer
        dlg.refresh(force=True)
        wait(dlg)
        check("accounts usage: a failed read keeps the newest number",
              [m.used for m in main.meters] == [20.0])
        dlg.refresh()
        wait(dlg)
        check("accounts usage: a fresh pill number never moves a newer one "
              "back", [m.used for m in main.meters] == [20.0])
        check("accounts usage: an old pill reading is read again",
              AccountsDialog.is_fresh(pill, now)
              and not AccountsDialog.is_fresh(
                  Usage(limits=pill.limits, fetched_at=now - 3600), now)
              and not AccountsDialog.is_fresh(Usage(limits=(Limit(
                  "five_hour", "x", "5h", 99.0, now - 5),),
                  fetched_at=now), now))
        dlg.usage_left_box.setChecked(True)
        check("accounts usage: the dialog's switch flips the app's",
              flips == [True] and all(m.show_left for m in main.meters)
              and main.meters[0].shown_pct() == 80.0)
        dlg.show_usage_left(False)
        check("accounts usage: a flip elsewhere reaches every meter",
              not dlg.usage_left_box.isChecked() and flips == [True]
              and not any(m.show_left for m in main.meters))
        dlg.close()
        app.processEvents()
    finally:
        _clear_registry()
