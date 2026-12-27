"""Options > Keep the PC awake: while AI Hive runs, an idle PC stays as the
user left it: awake, screen on, not locked.

Agents left working overnight die with the machine when it idles into sleep.
A playing video keeps a PC awake by holding a power request, and this does
the same with the cheapest call Windows has for it: one
`SetThreadExecutionState` with the system and the display flag. No thread, no
timer, no fake input. The flags live on the calling thread until they are
cleared or the process exits, so a crash or a kill releases them too.

Every call MUST come from the GUI thread. The state belongs to the thread
that set it, and a worker thread's state goes away when the worker ends.

The display is always held with the system. Holding the system alone (what
this did on AC power until 0.86) did keep the PC running, but the screen
still went dark on its timer and Windows locked with it, so the user came
back to a PC they had to wake and sign in to, and read that as sleep. The
display hold is also what makes a Modern Standby (S0 low power idle) laptop
last on battery. Microsoft's PowerSetRequest docs: "On Modern Standby systems
on DC power, system and execution required power requests are terminated 5
minutes after the system sleep timeout has expired."

User-initiated sleep (lid, power button, Start > Sleep) still sleeps. That
is Windows' rule for every power request, and the right one. But it also ENDS
the request for good: "power requests are terminated upon user-initiated
system sleep entry" (same docs). One lid close used to leave the switch on
and nothing held, and the PC slept on its next idle. So `DisplayWatch`
reports the display, which turns on when the user wakes the PC, and the
caller asks again then (`rearm`). The caller must not ask while the display
is off: the user may have just put the PC to sleep, and a request made then
would hold a shut laptop awake in its bag. Nothing here can wake a PC, and a
request does not outlive sleep, hibernation or shutdown.

Qt-free and stdlib-only, like `taskbar_overlay.py`. Nothing here raises: off
Windows, or when a call fails, it reports False and the app carries on.
"""

from __future__ import annotations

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

DISPLAY_ON = 1

_DEVICE_NOTIFY_CALLBACK = 2
_PBT_POWERSETTINGCHANGE = 0x8013

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002


def hold(on: bool) -> bool:
    """Keep the system and the display on, or stop doing so. Idempotent: it
    sets this thread's execution state rather than counting, so calling it
    twice holds nothing twice. True on success."""
    if not _IS_WIN:
        return False
    flags = ES_CONTINUOUS
    if on:
        # Windows needs the system request with the display one, or the
        # screen stays on while the machine sleeps under it
        flags |= ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        fn = k32.SetThreadExecutionState
        fn.argtypes = [wintypes.DWORD]
        fn.restype = wintypes.DWORD
        return fn(flags) != 0      # the previous state, or NULL on failure
    except Exception:
        return False


def rearm() -> bool:
    """hold(True), as a new request. Windows may have ended the old one while
    this thread's state still names it, and setting the same state again is
    no change, so the state is cleared first."""
    hold(False)
    return hold(True)


class DisplayWatch:
    """Calls `on_state(state)` each time the display changes, and once at
    start: 0 for off, DISPLAY_ON or 2 for dimmed. The call comes on a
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
