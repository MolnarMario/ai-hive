"""Accounts and integrations (app/accounts.py): more than one login per AI
provider, each in a folder of its own, and switching agents between them."""

import base64
import json
import os
import tempfile
from pathlib import Path

from .harness import SCRATCH_CWD, check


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
        mgr.remove_terminal(ws.id, agent.id) if hasattr(
            mgr, "remove_terminal") else None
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
              win._review_spent_for(agent, spent) == {"openai": 6.0}
              if agent.spec.provider == "claude" else True)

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
        check("switch: Accounts and integrations opens from the window",
              dlg is not None and dlg.isVisible())
        if dlg is not None:
            deadline = time.monotonic() + 10
            while ((dlg._status_job is not None or dlg._usage_job is not None)
                   and time.monotonic() < deadline):
                app.processEvents()
                time.sleep(0.01)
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
        codex = dlg.kind_combo.findData(AgentKind.OPENAI)
        if codex >= 0:
            dlg.kind_combo.setCurrentIndex(codex)
            check("picker: hidden for a provider with no account",
                  dlg.account_combo.isHidden()
                  and dlg.result_spec(SCRATCH_CWD).account == "")
        dlg.close()
    finally:
        _clear_registry()


def test_accounts_dialog():
    """The dashboard lists every provider, adds an account and opens its
    sign-in, moves agents, refuses to forget an account in use, and leaves
    Gemini at one login."""
    import time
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
        t = dlg.sections["claude"].table
        check("dashboard: main login row with who and plan",
              t.rowCount() == 1 and t.item(0, 1).text() == "me@example.com"
              and t.item(0, 2).text() == "pro")
        check("dashboard: agent count shown", t.item(0, 4).text() == "2")
        check("dashboard: grok's plan comes from its usage reading",
              dlg.sections["grok"].table.item(0, 2).text() == "SuperGrok")
        dlg.select("claude", "")
        check("dashboard: the main login is not signed in from here",
              not dlg.sections["claude"].buttons["login"].isEnabled())
        check("dashboard: gemini says one login per Windows user",
              dlg.sections["gemini"].table is None
              and "one Google login" in dlg.sections["gemini"].status.text())
        check("dashboard: sign in is off for a signed-in login",
              not dlg.sections["claude"].buttons["login"].isEnabled())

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
              and logins == [acc.id] and t.rowCount() == 2)
        check("dashboard: the new account is not signed in yet",
              dlg.sections["claude"].buttons["login"].isEnabled())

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
          transcripts.grok_live_session(4242, home) == sid
          or not transcripts.is_grok_session_id(sid))
    check("grok live session: the main folder knows nothing of it",
          transcripts.grok_live_session(4242) != sid)
