"""Which processes hold a file open, from the Windows Restart Manager.

The Restart Manager (rstrtmgr.dll, Windows Vista and later) is the API
behind Explorer's "file in use by" message. Given a path it lists every
process with a handle on that file. It needs no admin rights for the
user's own processes and takes 10 to 60 ms per file (measured on
Windows 11 against a live muse session).

AI Hive uses it to tell whose a Muse session is: muse holds the session's
`.session.lock` open for as long as that session runs, and a card knows
every process in its Job Object, so the session whose lock one of them
holds is that card's and no one else's (`transcripts.latest_muse_session`).

Qt-free, and nothing here raises: None means "can't tell" (not Windows,
the file isn't there, the API failed), which callers treat apart from an
empty set ("nobody has it open")."""

from __future__ import annotations

import os
import sys

_CCH_RM_SESSION_KEY = 32          # CCH_RM_SESSION_KEY, in WCHARs
_ERROR_MORE_DATA = 234
_FIRST_GUESS = 8                  # holders per file; a session lock has one

_rm = None


def _api():
    """The rstrtmgr functions with their argument types, loaded once.
    None off Windows or when the DLL can't be loaded."""
    global _rm
    if _rm is not None:
        return _rm or None
    if sys.platform != "win32":
        _rm = False
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class _UniqueProcess(ctypes.Structure):
            _fields_ = [("dwProcessId", wintypes.DWORD),
                        ("ProcessStartTime", wintypes.FILETIME)]

        class _ProcessInfo(ctypes.Structure):
            _fields_ = [("Process", _UniqueProcess),
                        ("strAppName", wintypes.WCHAR * 256),
                        ("strServiceShortName", wintypes.WCHAR * 64),
                        ("ApplicationType", ctypes.c_int),
                        ("AppStatus", wintypes.ULONG),
                        ("TSSessionId", wintypes.DWORD),
                        ("bRestartable", wintypes.BOOL)]

        dll = ctypes.WinDLL("rstrtmgr")
        dll.RmStartSession.argtypes = [ctypes.POINTER(wintypes.DWORD),
                                       wintypes.DWORD, wintypes.LPWSTR]
        dll.RmStartSession.restype = wintypes.DWORD
        dll.RmRegisterResources.argtypes = [
            wintypes.DWORD, wintypes.UINT,
            ctypes.POINTER(wintypes.LPCWSTR), wintypes.UINT, ctypes.c_void_p,
            wintypes.UINT, ctypes.c_void_p]
        dll.RmRegisterResources.restype = wintypes.DWORD
        dll.RmGetList.argtypes = [
            wintypes.DWORD, ctypes.POINTER(wintypes.UINT),
            ctypes.POINTER(wintypes.UINT), ctypes.c_void_p,
            ctypes.POINTER(wintypes.DWORD)]
        dll.RmGetList.restype = wintypes.DWORD
        dll.RmEndSession.argtypes = [wintypes.DWORD]
        dll.RmEndSession.restype = wintypes.DWORD
        _rm = (ctypes, wintypes, dll, _ProcessInfo)
    except (OSError, AttributeError, ImportError):
        _rm = False
        return None
    return _rm


def available() -> bool:
    """Can this machine answer `holder_pids` at all?"""
    return _api() is not None


def holder_pids(path: str) -> set[int] | None:
    """Ids of the processes that have `path` open; None when that can't be
    told. Never raises."""
    api = _api()
    if api is None or not path or not os.path.exists(path):
        return None
    ctypes, wintypes, dll, info_type = api
    try:
        handle = wintypes.DWORD(0)
        key = ctypes.create_unicode_buffer(_CCH_RM_SESSION_KEY + 1)
        if dll.RmStartSession(ctypes.byref(handle), 0, key):
            return None
        try:
            files = (wintypes.LPCWSTR * 1)(path)
            if dll.RmRegisterResources(handle, 1, files, 0, None, 0, None):
                return None
            size = _FIRST_GUESS
            for _attempt in range(3):
                needed = wintypes.UINT(0)
                count = wintypes.UINT(size)
                infos = (info_type * size)()
                reason = wintypes.DWORD(0)
                err = dll.RmGetList(handle, ctypes.byref(needed),
                                    ctypes.byref(count), infos,
                                    ctypes.byref(reason))
                if err == _ERROR_MORE_DATA:
                    # more holders than slots, and the list can grow
                    # between the two calls, hence the retries
                    size = int(needed.value) + 4
                    continue
                if err:
                    return None
                return {int(infos[i].Process.dwProcessId)
                        for i in range(int(count.value))}
            return None
        finally:
            dll.RmEndSession(handle)
    except Exception:       # a ctypes surprise must never reach the poll
        return None
