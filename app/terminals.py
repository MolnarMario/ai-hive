"""Plain terminal cards: the New Agent dialog's Terminal and Terminal (Admin).

A terminal card is the user's own shell in the workspace folder, nothing
more. It is not an AI kind (`process_worker.AI_KINDS`), so none of the AI
agent machinery reaches it: no lane, no reviewers, no coordination rules,
no MCP config, no resume. It always runs in a real pseudo-console
(`PTY_ONLY_KINDS`) and loads the user's PowerShell profile, unlike the
dialog's bare PowerShell entry, which is started with -NoProfile.

Administrator rights. An unelevated process cannot start an elevated child
inside its own console: UAC's "runas" always opens a new window. So the
admin card goes through something that elevates INTO the current console,
picked once per launch by `admin_route`:

1. AI Hive itself runs elevated: the shell is started directly and inherits
   it.
2. gsudo on PATH: `gsudo <shell>`, which runs elevated in the console it
   was started from.
3. Windows sudo (Windows 11 24H2 and later) set to Inline: `sudo <shell>`.
   Its other modes open a new window or start with input disabled, so they
   don't count. The mode is read from the registry, never by running sudo.

With none of these the dialog says how to get one and keeps OK off. A card
restored on a machine that lost its route never launches sudo.exe: in its
"new window" mode that opens an elevated shell outside the card, and in
"input disabled" one nobody can type into. It runs Windows PowerShell with
just a message saying why it can't start and how to fix that, then exits,
so it never quietly gives the user an unelevated prompt either.

An admin card is not started again on restore: it would ask for UAC on
every AI Hive launch, even from a workspace the user isn't looking at
(`workspace_manager`). It comes back stopped, and a key in it starts it.

Qt-free, like providers.py.
"""

import os
import shutil
import sys

# HKLM values of Windows sudo (microsoft/sudo): 0 disabled, 1 new window,
# 2 input disabled, 3 inline. A Group Policy value caps the user's choice.
SUDO_KEY = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Sudo"
SUDO_POLICY_KEY = r"SOFTWARE\Policies\Microsoft\Windows\Sudo"
SUDO_INLINE = 3

TERMINAL_ROLE = "Terminal"
ADMIN_ROLE = "Terminal (Admin)"

TERMINAL_NOTE = ("Your own PowerShell, with your profile, in this "
                 "workspace's folder. A plain terminal: no lanes, reviewers "
                 "or agent rules.")
ADMIN_NOTE = ("Your own PowerShell, running as administrator. Windows asks "
              "for permission (UAC) each time it starts.")
ADMIN_SETUP_HINT = (
    "Needs a way to run as administrator inside AI Hive: turn on sudo in "
    "Windows Settings (System > Advanced, Enable sudo) and set it to "
    "Inline, or install gsudo (winget install gerardog.gsudo). Or run "
    "AI Hive itself as administrator.")


def shell_program() -> str:
    """The shell a terminal card runs: PowerShell 7 when it is installed,
    else Windows PowerShell, which every Windows has."""
    return shutil.which("pwsh") or "powershell.exe"


def shell_args() -> list:
    # no -NoProfile: the user's profile is what makes it their terminal
    return ["-NoLogo"]


def is_elevated() -> bool:
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _reg_dword(path: str, name: str):
    """A DWORD under HKLM, or None when it is missing or unreadable."""
    if sys.platform != "win32":
        return None
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as key:
            value, kind = winreg.QueryValueEx(key, name)
    except OSError:
        return None
    return value if kind == winreg.REG_DWORD else None


def sudo_mode() -> int:
    """Windows sudo's effective mode (0 disabled .. 3 inline)."""
    mode = _reg_dword(SUDO_KEY, "Enabled") or 0
    cap = _reg_dword(SUDO_POLICY_KEY, "Enabled")
    if cap is not None:
        mode = min(mode, cap)
    return mode


def windows_sudo() -> str:
    found = shutil.which("sudo")
    if found and os.path.basename(found).lower() == "sudo.exe":
        return found
    path = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                        "System32", "sudo.exe")
    return path if os.path.isfile(path) else ""


def admin_route() -> tuple[list, str]:
    """(prefix, how) for an elevated terminal: the argv that goes before the
    shell's own, and a short line for the dialog. ([], "") when there is no
    way to elevate inside a console."""
    if is_elevated():
        return [], "AI Hive runs as administrator, so this terminal does too."
    gsudo = shutil.which("gsudo")
    if gsudo:
        return [gsudo], "Elevates with gsudo."
    sudo = windows_sudo()
    if sudo and sudo_mode() == SUDO_INLINE:
        return [sudo], "Elevates with Windows sudo (Inline)."
    return [], ""


NO_ROUTE_MESSAGE = ("Terminal (Admin) cannot start. It n"
                    + ADMIN_SETUP_HINT[1:] + " Then restart this card.")


def admin_invocation() -> tuple[str, list, bool]:
    """(program, args, routed) for the admin card. Not routed, it is a
    PowerShell that prints NO_ROUTE_MESSAGE and exits, never the bare shell
    (a card the user made to be admin must not quietly run without the
    rights) and never sudo.exe in a mode that isn't Inline."""
    shell = [shell_program()] + shell_args()
    prefix, how = admin_route()
    if how:
        argv = prefix + shell
        return argv[0], argv[1:], True
    say = NO_ROUTE_MESSAGE.replace("'", "''")
    return ("powershell.exe",
            ["-NoLogo", "-NoProfile", "-Command", f"Write-Host '{say}'"],
            False)
