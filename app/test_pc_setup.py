"""Connecting the user's test PC (remote_tests.py): AI Hive's own key pair,
the one host key the user confirmed, and the script the user runs there.

Everything lives in one folder beside the session file (`folder`): the
private key, used for nothing else and never in the session, a log, a prompt
or an agent's reviewers file (which names only the folder), its .pub, a
known_hosts with one line, and an empty SSH config, so the user's own SSH
settings change nothing. Only the user's yes puts a host key in there
(`trust`), a changed one included.

THE SCRIPT (`setup_script`) is meant to be read before it runs, and safe to
run twice. It is one `& { ... }` block: pasted line by line, its questions
would be answered by its own next lines. It can't be tried by the test suite
(it needs administrator rights and changes the PC), so it keeps to documented
commands. Two traps it knows: Windows reads an administrator's SSH keys from
administrators_authorized_keys, not from the profile, and a user who never
signed in has no profile to keep a key in, so it makes the profile first.

Qt-free.
"""

import base64
import binascii
import hashlib
import os
import subprocess

from . import remote_tests

FOLDER = "test-pc"
COMMENT = "aihive"
_TYPES = ("ssh-ed25519", "ecdsa-sha2-nistp256", "rsa-sha2-512", "ssh-rsa")
_CREATE_NO_WINDOW = 0x08000000


class SetupError(Exception):
    """What went wrong, for the user."""


def folder(session_dir: str) -> str:
    return os.path.join(session_dir, FOLDER) if session_dir else ""


def _run(name: str, *args, timeout: float = 30.0) -> tuple:
    """(exit code, stdout, stderr) of one of Windows' OpenSSH programs."""
    exe = remote_tests.system_ssh(name)
    if not os.path.isfile(exe):
        raise SetupError("Windows' OpenSSH client is not installed on this "
                         "PC. Add it in Settings, System, Optional features.")
    try:
        r = subprocess.run(
            [exe, *args], capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=timeout, stdin=subprocess.DEVNULL,
            creationflags=_CREATE_NO_WINDOW if os.name == "nt" else 0)
    except (OSError, subprocess.SubprocessError) as e:
        raise SetupError(f"{name} could not run ({type(e).__name__}).")
    return r.returncode, r.stdout or "", r.stderr or ""


def public_key(files: str) -> str:
    """AI Hive's public key for the test PC ("type base64"), made on first
    use."""
    private = os.path.join(files, remote_tests.KEY_FILE)
    try:
        os.makedirs(files, exist_ok=True)
        if not os.path.isfile(private):
            code, _out, said = _run("ssh-keygen", "-q", "-t", "ed25519",
                                    "-N", "", "-C", COMMENT, "-f", private)
            if code != 0:
                raise SetupError(f"The key could not be made: {said.strip()}")
        config = os.path.join(files, remote_tests.CONFIG_FILE)
        if not os.path.isfile(config):
            open(config, "w").close()
    except OSError as e:
        raise SetupError(f"The key could not be saved: {e.strerror or e}")
    code, out, said = _run("ssh-keygen", "-y", "-P", "", "-f", private)
    if code != 0 or len(out.split()) < 2:
        raise SetupError(f"The key could not be read: {said.strip()}")
    return " ".join(out.split()[:2])


def scan(host: str, port: int) -> str:
    """The host key the PC at `host` shows ("type base64"). Nobody has
    confirmed it yet."""
    if not remote_tests.valid_host(host):
        raise SetupError("That is not a PC's name or address.")
    _code, out, _said = _run("ssh-keyscan", "-T", "10", "-p", str(port),
                             "-t", "ed25519,ecdsa,rsa", host)
    found = {}
    for line in out.splitlines():
        part = line.split()
        if len(part) >= 3 and not line.startswith("#") and fingerprint(
                " ".join(part[1:3])):
            found[part[1]] = part[2]
    for kind in _TYPES:
        if kind in found:
            return f"{kind} {found[kind]}"
    raise SetupError(
        f"{host} doesn't answer on port {port}. Check that the setup script "
        f"ran there, that the PC is on, and that both PCs are on the same "
        f"private network.")


def fingerprint(key: str) -> str:
    """"SHA256:..." as ssh-keygen prints it, or "" for no key."""
    try:
        raw = base64.b64decode(key.split()[1], validate=True)
    except (IndexError, binascii.Error, ValueError):
        return ""
    return "SHA256:" + base64.b64encode(
        hashlib.sha256(raw).digest()).decode("ascii").rstrip("=")


def trusted(files: str) -> str:
    """The host key the user confirmed, or ""."""
    try:
        with open(os.path.join(files, remote_tests.KNOWN_FILE),
                  encoding="utf-8") as f:
            part = f.read().split()
    except (OSError, ValueError):
        return ""
    return " ".join(part[1:3]) if len(part) >= 3 else ""


def trust(files: str, key: str) -> None:
    """Keep the one host key the user just confirmed."""
    path = os.path.join(files, remote_tests.KNOWN_FILE)
    try:
        with open(path + ".tmp", "w", encoding="ascii", newline="\n") as f:
            f.write(f"{remote_tests.HOST_ALIAS} {key}\n")
        os.replace(path + ".tmp", path)
    except OSError as e:
        raise SetupError(f"The PC's key could not be saved: "
                         f"{e.strerror or e}")


def forget(files: str) -> bool:
    """Delete AI Hive's key and the confirmed host key from this PC."""
    gone = True
    for name in (remote_tests.KEY_FILE, remote_tests.KEY_FILE + ".pub",
                 remote_tests.KNOWN_FILE, remote_tests.CONFIG_FILE):
        try:
            os.remove(os.path.join(files, name))
        except FileNotFoundError:
            pass
        except OSError:
            gone = False
    return gone


def setup_script(key: str, user: str, port: int = 22) -> str:
    """What the user runs once on the test PC, as administrator."""
    if not remote_tests.valid_user(user) or not fingerprint(key):
        raise SetupError("Type the Windows user name first.")
    return (_SCRIPT.replace("@USER@", user).replace("@PORT@", str(int(port)))
            .replace("@KEY@", key).replace("@COMMENT@", COMMENT + "-"
                                           + _this_name()))


def _this_name() -> str:
    """This PC's name, for the key's comment over there: two laptops can use
    one test PC."""
    name = os.environ.get("COMPUTERNAME", "")
    return "".join(c for c in name if c.isascii() and c.isalnum()) or "pc"


_SCRIPT = r"""# AI Hive: let this PC run tests for AI Hive on your other PC.
#
# Read it first. Then open PowerShell on THIS PC as administrator, paste all
# of it and press Enter. You can run it again at any time.
#
# It installs the SSH server that comes with Windows, opens it on private
# networks only, and lets AI Hive's key sign in as the user below. It asks
# before anything else.
& {
$ErrorActionPreference = 'Stop'
$User = '@USER@'
$Port = @PORT@
$Key = '@KEY@'
$Comment = '@COMMENT@'

function Test-Yes([string]$question) {
    (Read-Host "$question [y/N]") -match '^\s*(y|yes)\s*$'
}

$me = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
if (-not $me.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host 'Nothing was changed. Open PowerShell as administrator and paste this again.' -ForegroundColor Yellow
    return
}

# 1. The user the tests run as
$sid = $null
foreach ($name in "$env:COMPUTERNAME\$User", $User) {
    try {
        $sid = (New-Object Security.Principal.NTAccount($name)).Translate([Security.Principal.SecurityIdentifier]).Value
        break
    } catch { }
}
if (-not $sid) {
    if (-not (Test-Yes "There is no Windows user called $User here. Create it, as a normal user without administrator rights?")) {
        Write-Host 'Nothing was changed.'
        return
    }
    $password = Read-Host 'Choose a password for it' -AsSecureString
    $sid = (New-LocalUser -Name $User -Password $password -PasswordNeverExpires -Description 'Runs tests for AI Hive').SID.Value
    Add-LocalGroupMember -SID 'S-1-5-32-545' -Member $User
}

# 2. The SSH server that comes with Windows
$had = Get-Service sshd -ErrorAction SilentlyContinue
if (-not $had) {
    Write-Host 'Installing the OpenSSH server that comes with Windows. This can take some minutes.'
    $feature = Get-WindowsCapability -Online -Name 'OpenSSH.Server*' | Select-Object -First 1
    [void](Add-WindowsCapability -Online -Name $feature.Name)
}
Set-Service sshd -StartupType Automatic
Start-Service sshd
$ssh = Join-Path $env:ProgramData 'ssh'
$config = Join-Path $ssh 'sshd_config'

# The port. A server that was here before keeps the one it has
$ports = @(Select-String -LiteralPath $config -Pattern '^\s*Port\s+(\d+)' | ForEach-Object { [int]$_.Matches[0].Groups[1].Value })
if (-not $ports) { $ports = @(22) }
if ($Port -notin $ports) {
    if ($had) {
        Write-Host "The SSH server here listens on port $($ports -join ', '), not $Port. Type that port in AI Hive, copy the setup script again and run it here." -ForegroundColor Yellow
        return
    }
    [IO.File]::WriteAllLines($config, [string[]](@("Port $Port") + @(Get-Content -LiteralPath $config)))
}

# 3. The firewall: private networks only
Get-NetFirewallRule -Name 'AIHive-SSH*' -ErrorAction SilentlyContinue | Remove-NetFirewallRule
[void](New-NetFirewallRule -Name 'AIHive-SSH' -DisplayName 'AI Hive tests (SSH, private networks)' -Direction Inbound -Protocol TCP -LocalPort $Port -Action Allow -Profile Private)
$stock = Get-NetFirewallRule -Name 'OpenSSH-Server-In-TCP' -ErrorAction SilentlyContinue
if ($stock -and "$($stock.Profile)" -ne 'Private') {
    if (-not $had -or (Test-Yes 'SSH is open on public networks too. Allow it on private networks only?')) {
        Set-NetFirewallRule -Name 'OpenSSH-Server-In-TCP' -Profile Private
    }
}
if (Test-Yes 'Will you also use this PC while away from home, through Tailscale or a private VPN like it?') {
    [void](New-NetFirewallRule -Name 'AIHive-SSH-VPN' -DisplayName 'AI Hive tests (SSH, private VPN)' -Direction Inbound -Protocol TCP -LocalPort $Port -Action Allow -Profile Any -RemoteAddress '100.64.0.0/10')
    Write-Host 'Tailscale and other VPNs with 100.x addresses can reach it now. For any other VPN, set its network to Private in Windows Settings.'
    Write-Host 'Never open SSH to the internet in your router instead.'
}

# 4. AI Hive's key. Windows keeps an administrator's keys in another file
$admin = $false
try {
    $admin = [bool](Get-LocalGroupMember -SID 'S-1-5-32-544' | Where-Object { $_.SID.Value -eq $sid })
} catch {
    $group = (New-Object Security.Principal.SecurityIdentifier('S-1-5-32-544')).Translate([Security.Principal.NTAccount]).Value.Split('\')[-1]
    $admin = (net localgroup $group) -contains $User
}
$shared = [bool](Select-String -LiteralPath $config -Pattern '^\s*AuthorizedKeysFile\s+__PROGRAMDATA__/ssh/administrators_authorized_keys' -Quiet)
if ($admin -and $shared) {
    $file = Join-Path $ssh 'administrators_authorized_keys'
    Write-Host "$User is an administrator, so the tests can reach everything on this PC." -ForegroundColor Yellow
} else {
    $profiles = "HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList\$sid"
    if (-not (Test-Path -LiteralPath $profiles)) {
        # a user who never signed in has no folder yet
        $api = Add-Type -PassThru -Name Profiles -Namespace AIHiveSetup -MemberDefinition '[DllImport("userenv.dll", CharSet = CharSet.Unicode)] public static extern int CreateProfile(string sid, string name, System.Text.StringBuilder path, uint size);'
        $made = $api::CreateProfile($sid, $User, (New-Object Text.StringBuilder 260), 260)
        if ($made -ne 0) { throw "Windows could not make a folder for $User. Sign in as $User once, then run this again." }
    }
    $folder = Join-Path (Get-ItemProperty -LiteralPath $profiles).ProfileImagePath '.ssh'
    [void](New-Item -ItemType Directory -Force -Path $folder)
    $file = Join-Path $folder 'authorized_keys'
}
$lines = @()
if (Test-Path -LiteralPath $file) {
    # every other key stays. Only an earlier one of AI Hive's goes
    $lines = @(Get-Content -LiteralPath $file | Where-Object { $_ -and -not $_.EndsWith(" $Comment") })
}
[IO.File]::WriteAllLines($file, [string[]]($lines + "restrict $Key $Comment"))
# sshd ignores a key file that others may change
[void](icacls $file /reset)
$may = @('*S-1-5-32-544:F', '*S-1-5-18:F')
if (-not ($admin -and $shared)) { $may += "*${sid}:F" }
[void](icacls $file /inheritance:r /grant $may)

# 5. Passwords
$text = @(Get-Content -LiteralPath $config)
if ($text[0] -ne 'PasswordAuthentication no') {
    if (Test-Yes 'Turn off signing in over SSH with a password, so only keys work? Say no if you use that yourself.') {
        $backup = "$config.before-aihive"
        Copy-Item -LiteralPath $config -Destination $backup -Force
        [IO.File]::WriteAllLines($config, [string[]](@('PasswordAuthentication no') + $text))
        & (Join-Path $env:SystemRoot 'System32\OpenSSH\sshd.exe') -t
        if ($LASTEXITCODE -ne 0) {
            Copy-Item -LiteralPath $backup -Destination $config -Force
            Write-Host 'The SSH server did not accept that, so its settings are as they were.' -ForegroundColor Yellow
        }
    }
}
Restart-Service sshd

# 6. What AI Hive asks for
Write-Host ''
if (-not (Get-Command git.exe -ErrorAction SilentlyContinue)) {
    Write-Host 'Git is missing. Install it with: winget install --id Git.Git -e' -ForegroundColor Yellow
}
foreach ($net in Get-NetConnectionProfile | Where-Object { $_.NetworkCategory -eq 'Public' }) {
    Write-Host "The network $($net.Name) is set to Public here, so your other PC can't connect through it. If it is your home network, set it to Private in Windows Settings." -ForegroundColor Yellow
}
$addresses = @(Get-NetIPAddress -AddressFamily IPv4 | Where-Object { $_.IPAddress -notmatch '^(127|169\.254)\.' } | ForEach-Object { $_.IPAddress })
Write-Host 'Ready. In AI Hive on your other PC, use:'
Write-Host "  Name or address:  $env:COMPUTERNAME   (or $($addresses -join ', '))"
Write-Host "  Windows user:     $User"
Write-Host "  Port:             $Port"
Write-Host 'and check that AI Hive shows the same key as one of these:'
foreach ($public in Get-ChildItem -Path (Join-Path $ssh 'ssh_host_*_key.pub')) {
    Write-Host ('  ' + (& (Join-Path $env:SystemRoot 'System32\OpenSSH\ssh-keygen.exe') -lf $public.FullName))
}
}
"""
