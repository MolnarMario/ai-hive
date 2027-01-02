"""Put the PC to sleep, hibernate it, log off or shut it down: what Auto-ship
can do once its work is merged (app/widgets/after_ship.py, the only caller).

Nothing is forced: a program with unsaved work can still hold a shutdown or
log off, as with Start > Shut down. That may leave the PC on, which loses
nothing.

Sleep has two forms. `SetSuspendState` enters S1 to S3 and fails on a Modern
Standby PC, which has none of them (S0 low power idle, `AoAc` below). Windows
has no call for that one. Such a PC sleeps when its display goes off, so that
is what is asked of it, and a request to keep the display or the system on
must be let go first (MainWindow.let_sleep).

Qt-free and stdlib-only. Nothing here raises. The test harness replaces
`perform`: no test may reach the real one.
"""

from __future__ import annotations

import sys

_IS_WIN = sys.platform == "win32"

# in the dialog's order: id, its name there, "..., then <verb>"
ACTIONS = (("sleep", "Sleep", "sleep"),
           ("hibernate", "Hibernate", "hibernate"),
           ("logoff", "Log off", "log off"),
           ("shutdown", "Shut down", "shut down"))
VERBS = {key: verb for key, _name, verb in ACTIONS}
# these end AI Hive, so it closes itself first, saving as on any close
ENDS_SESSION = ("logoff", "shutdown")

_WM_SYSCOMMAND, _SC_MONITORPOWER, _MONITOR_OFF = 0x0112, 0xF170, 2
_EWX_LOGOFF, _EWX_SHUTDOWN, _EWX_POWEROFF = 0x0, 0x1, 0x8
# application, planned
_REASON = 0x00040000 | 0x80000000
# SYSTEM_POWER_CAPABILITIES is 76 bytes, one BOOLEAN each up to AoAc
_CAPS_SIZE, _S1, _S2, _S3, _AOAC = 76, 3, 4, 5, 20


def _capabilities() -> bytes:
    import ctypes
    got = (ctypes.c_ubyte * _CAPS_SIZE)()
    if not ctypes.WinDLL("powrprof").GetPwrCapabilities(got):
        return bytes(_CAPS_SIZE)
    return bytes(got)


def _classic_sleep(caps: bytes) -> bool:
    return bool(caps[_S1] or caps[_S2] or caps[_S3])


def unavailable(what: str) -> str:
    """Why this PC can't do `what`, "" when it can."""
    if not _IS_WIN:
        return "Only Windows can do this."
    try:
        if what == "sleep":
            caps = _capabilities()
            if not (_classic_sleep(caps) or caps[_AOAC]):
                return "This PC has no sleep state."
        elif what == "hibernate":
            import ctypes
            fn = ctypes.WinDLL("powrprof").IsPwrHibernateAllowed
            fn.restype = ctypes.c_ubyte
            if not fn():
                return "Hibernation is off or not supported on this PC."
        elif what not in VERBS:
            return "Unknown action."
    except Exception:
        return "Windows did not say whether this PC can do it."
    return ""


def _take_privilege() -> None:
    """Sleep, hibernate and shut down need SeShutdownPrivilege, which a user
    has but a process starts with switched off."""
    import ctypes
    from ctypes import wintypes

    class _Privileges(ctypes.Structure):
        # one LUID_AND_ATTRIBUTES, the LUID as its two halves
        _fields_ = [("Count", wintypes.DWORD), ("Low", wintypes.DWORD),
                    ("High", wintypes.LONG), ("Attributes", wintypes.DWORD)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    adv.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                     ctypes.POINTER(wintypes.HANDLE)]
    adv.LookupPrivilegeValueW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR,
                                          ctypes.c_void_p]
    adv.AdjustTokenPrivileges.argtypes = [
        wintypes.HANDLE, wintypes.BOOL, ctypes.POINTER(_Privileges),
        wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p]
    token = wintypes.HANDLE()
    # TOKEN_ADJUST_PRIVILEGES | TOKEN_QUERY
    if not adv.OpenProcessToken(k32.GetCurrentProcess(), 0x28,
                                ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        p = _Privileges(1, 0, 0, 2)         # SE_PRIVILEGE_ENABLED
        ok = adv.LookupPrivilegeValueW(
            None, "SeShutdownPrivilege",
            ctypes.byref(p, _Privileges.Low.offset))
        ctypes.set_last_error(0)
        # it reports success even when it enabled nothing
        ok = ok and adv.AdjustTokenPrivileges(
            token, False, ctypes.byref(p), 0, None, None)
        if not ok or ctypes.get_last_error():
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        k32.CloseHandle(token)


def perform(what: str, hwnd: int = 0) -> str:
    """Do it now. `hwnd` is a window of this thread. Returns why it failed,
    "" when Windows took it. A sleep or hibernation that works returns only
    after the PC is back."""
    why = unavailable(what)
    if why:
        return why
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        if what == "logoff":
            ok = user32.ExitWindowsEx(_EWX_LOGOFF, wintypes.DWORD(_REASON))
        elif what == "shutdown":
            _take_privilege()
            ok = user32.ExitWindowsEx(_EWX_SHUTDOWN | _EWX_POWEROFF,
                                      wintypes.DWORD(_REASON))
        elif what == "sleep" and not _classic_sleep(_capabilities()):
            fn = user32.DefWindowProcW
            fn.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM,
                           wintypes.LPARAM]
            fn.restype = ctypes.c_ssize_t
            fn(hwnd, _WM_SYSCOMMAND, _SC_MONITORPOWER, _MONITOR_OFF)
            return ""                       # it answers nothing
        else:
            _take_privilege()
            fn = ctypes.WinDLL("powrprof", use_last_error=True).SetSuspendState
            fn.argtypes = [ctypes.c_ubyte] * 3
            fn.restype = ctypes.c_ubyte
            ok = fn(what == "hibernate", False, False)
        return "" if ok else str(ctypes.WinError(ctypes.get_last_error()))
    except Exception as exc:  # noqa: BLE001
        return str(exc) or repr(exc)
