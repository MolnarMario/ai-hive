"""Options > Keep the PC awake: stop Windows from sleeping while AI Hive runs.

Agents left working overnight die with the machine when it idles into sleep.
A playing video keeps a PC awake by holding a power request, and this does
the same with the cheapest call Windows has for it: one
`SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)`. No thread, no
timer, no fake input. The flag lives on the calling thread until it is
cleared or the process exits, so a crash or a kill releases it too.

Every call MUST come from the GUI thread. The state belongs to the thread
that set it, and a worker thread's state goes away when the worker ends.

Only the system is held, not the screen: the display still turns off and
locks on its normal timer, which costs nothing and saves the panel. The one
exception is a Modern Standby (S0 low power idle) machine on battery.
Microsoft's PowerSetRequest docs: "On Modern Standby systems on DC power,
system and execution required power requests are terminated 5 minutes after
the system sleep timeout has expired." A video survives that because it also
holds the display, and so does this, but only in that one case (`wanted`).
The caller watches the power source while it holds the system there.

User-initiated sleep (lid, power button, Start > Sleep) still sleeps. That
is Windows' rule for every power request, and the right one. But it also ENDS
the request for good: "power requests are terminated upon user-initiated
system sleep entry" (same docs). One lid close used to leave the switch on
and nothing held, and the PC slept on its next idle. So `DisplayWatch`
reports the display, which turns on when the user wakes the PC, and the
caller asks again then (`rearm`). It never makes a new request while the
display is off: the user may have just put the PC to sleep, and a request
made then would hold a shut laptop awake in its bag. Nothing here can wake
a PC, and a request does not outlive sleep, hibernation or shutdown.

Qt-free and stdlib-only, like `taskbar_overlay.py`. Nothing here raises: off
Windows, or when a call fails, it reports False and the app carries on.
"""

from __future__ import annotations

import functools
import sys
from typing import Callable

_IS_WIN = sys.platform == "win32"

if _IS_WIN:
    import ctypes
    from ctypes import wintypes

    class _GUID(ctypes.Structure):
        _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                    ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]

    # POWERBROADCAST_SETTING, with the one DWORD this setting carries
    class _PowerSetting(ctypes.Structure):
        _fields_ = [("PowerSetting", _GUID), ("DataLength", wintypes.DWORD),
                    ("Data", wintypes.DWORD)]

    # DEVICE_NOTIFY_CALLBACK_ROUTINE(context, type, setting)
    _NOTIFY = ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p,
                                 wintypes.ULONG, ctypes.c_void_p)

    class _Subscribe(ctypes.Structure):
        _fields_ = [("Callback", _NOTIFY), ("Context", ctypes.c_void_p)]

    # {6fe69556-704a-47a0-8f24-c28d936fda47}
    _GUID_CONSOLE_DISPLAY_STATE = _GUID(
        0x6FE69556, 0x704A, 0x47A0,
        (ctypes.c_ubyte * 8)(0x8F, 0x24, 0xC2, 0x8D, 0x93, 0x6F, 0xDA, 0x47))

DISPLAY_OFF = 0
DISPLAY_ON = 1

_DEVICE_NOTIFY_CALLBACK = 2
_PBT_POWERSETTINGCHANGE = 0x8013

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002

# byte offset of the AoAc ("always on, always connected", i.e. Modern
# Standby) BOOLEAN in SYSTEM_POWER_CAPABILITIES: 15 BOOLEANs, then the two
# throttle BYTEs, FastSystemS4, Hiberboot, WakeAlarmPresent, then AoAc
_AOAC_OFFSET = 20
# the struct is 76 bytes on Windows 10 and 11; the buffer has headroom in
# case a later SDK grows it, since GetPwrCapabilities takes no length
_CAPS_BUFFER = 256


def wanted(on: bool, on_battery: bool,
           modern_standby: bool) -> tuple[bool, bool]:
    """(hold the system, hold the display) for the switch and the machine.

    The display is held only where a system request alone would lapse: a
    Modern Standby machine running on battery (module docstring)."""
    if not on:
        return False, False
    return True, bool(on_battery and modern_standby)


def hold(system: bool, display: bool = False) -> bool:
    """Set this thread's execution state. Idempotent: it replaces the state
    rather than counting, so calling it twice holds nothing twice.
    hold(False, False) releases. True on success."""
    if not _IS_WIN:
        return False
    flags = ES_CONTINUOUS
    if system or display:
        # Windows needs the system request with the display one, or the
        # screen stays on while the machine sleeps under it
        flags |= ES_SYSTEM_REQUIRED
    if display:
        flags |= ES_DISPLAY_REQUIRED
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        fn = k32.SetThreadExecutionState
        fn.argtypes = [wintypes.DWORD]
        fn.restype = wintypes.DWORD
        return fn(flags) != 0      # the previous state, or NULL on failure
    except Exception:
        return False


def release() -> bool:
    return hold(False, False)


def rearm(system: bool, display: bool = False) -> bool:
    """hold(), as a new request. Windows may have ended the old one while
    this thread's state still names it, and setting the same state again is
    no change, so the state is cleared first."""
    release()
    return hold(system, display)


class DisplayWatch:
    """Calls `on_state(state)` each time the display changes, and once at
    start: DISPLAY_OFF, DISPLAY_ON or 2 for dimmed. The call comes on a
    Windows thread, so it must only hand over to the GUI thread. No window
    message, no polling."""

    def __init__(self, on_state: Callable[[int], None]):
        self._on_state = on_state
        self._handle = None
        self._subscribe = None      # Windows holds a pointer to it

    def start(self) -> bool:
        if not _IS_WIN:
            return False
        if self._handle is not None:
            return True

        def notify(_context, kind, setting):
            try:
                if kind == _PBT_POWERSETTINGCHANGE and setting:
                    self._on_state(
                        int(_PowerSetting.from_address(setting).Data))
            except Exception:
                pass                # e.g. the window is already gone
            return 0

        try:
            self._subscribe = _Subscribe(_NOTIFY(notify), None)
            handle = wintypes.HANDLE()
            fn = ctypes.WinDLL("powrprof").PowerSettingRegisterNotification
            fn.argtypes = [ctypes.POINTER(_GUID), wintypes.DWORD,
                           ctypes.POINTER(_Subscribe),
                           ctypes.POINTER(wintypes.HANDLE)]
            fn.restype = wintypes.DWORD
            if fn(ctypes.byref(_GUID_CONSOLE_DISPLAY_STATE),
                  _DEVICE_NOTIFY_CALLBACK, ctypes.byref(self._subscribe),
                  ctypes.byref(handle)) != 0:
                return False
            self._handle = handle
            return True
        except Exception:
            return False

    def stop(self) -> None:
        if self._handle is None:
            return
        try:
            fn = ctypes.WinDLL("powrprof").PowerSettingUnregisterNotification
            fn.argtypes = [wintypes.HANDLE]
            fn.restype = wintypes.DWORD
            if fn(self._handle) == 0:
                self._handle = None
        except Exception:
            pass


def on_battery() -> bool:
    """True when the machine is running on battery. Unknown counts as not."""
    if not _IS_WIN:
        return False

    class _PowerStatus(ctypes.Structure):
        _fields_ = [("ACLineStatus", ctypes.c_ubyte),
                    ("BatteryFlag", ctypes.c_ubyte),
                    ("BatteryLifePercent", ctypes.c_ubyte),
                    ("SystemStatusFlag", ctypes.c_ubyte),
                    ("BatteryLifeTime", wintypes.DWORD),
                    ("BatteryFullLifeTime", wintypes.DWORD)]

    try:
        status = _PowerStatus()
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        fn = k32.GetSystemPowerStatus
        fn.argtypes = [ctypes.POINTER(_PowerStatus)]
        fn.restype = wintypes.BOOL
        if not fn(ctypes.byref(status)):
            return False
        return status.ACLineStatus == 0     # 0 offline, 1 online, 255 unknown
    except Exception:
        return False


@functools.lru_cache(maxsize=1)
def modern_standby() -> bool:
    """True on a Modern Standby (S0 low power idle) machine. Read once: it is
    a firmware fact that cannot change while the app runs."""
    if not _IS_WIN:
        return False
    try:
        buf = (ctypes.c_ubyte * _CAPS_BUFFER)()
        fn = ctypes.WinDLL("powrprof").GetPwrCapabilities
        fn.argtypes = [ctypes.c_void_p]
        fn.restype = ctypes.c_ubyte       # BOOLEAN
        if not fn(ctypes.byref(buf)):
            return False
        return buf[_AOAC_OFFSET] != 0
    except Exception:
        return False
