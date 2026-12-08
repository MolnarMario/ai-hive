"""Filesystem answers for TerminalView's link underlines, off the GUI thread.

TerminalView underlines every path on the visible screen that names a file
or folder, and that takes a stat per path-ish token. The scan runs from
paintEvent, many times a second while an agent streams, and a stat on a
slow, sleeping or missing network location (a mapped drive, a
\\\\server\\share, a OneDrive placeholder) can block for tens of seconds:
the user's log had 21 and 22 s hangs inside _classify_link. So paint only
reads answers from here and never waits for one:

- peek(path) returns the cached kind (MISSING, FILE or DIR), or None while
  nobody knows yet, and asks a worker thread. An unknown path isn't
  underlined until a worker answers; take_changed() then tells the view to
  rescan once.
- Answers live FRESH_S, so a file Claude just wrote underlines soon after.
  An expired answer is still returned while a worker checks it again, so
  links don't flicker, and only an answer that changes what underlines
  counts as a change, so an idle screen doesn't rescan every FRESH_S.
- begin_scan() drops what the previous screen queued and no worker has
  started: only the newest screen's tokens matter. A path is never queued,
  or checked, twice at once.
- One slow path doesn't hold up the rest. A stat running longer than
  SLOW_S stops counting as a worker, so another one starts (BASE_THREADS
  working, MAX_THREADS in all), and its path is remembered as not a link
  for DEAD_S, so a dead share isn't asked again every frame.
- The background scan never touches a UNC path or a drive letter Windows
  reports as remote or unmounted (GetDriveTypeW, asked on the worker).
- wait(path) is for a click (Ctrl+click, the right-click menu). It may
  block the GUI thread, because the user asked, but for CLICK_WAIT_S at
  most, and it does stat remote paths. It trusts a cached FILE or DIR but
  checks a cached MISSING again, since the file may have appeared since.
  None means no answer in time, and the click does nothing.

Qt-free, so it can't touch a deleted widget: the view polls take_changed()
from a timer of its own. close() lets every worker end as soon as its
current stat returns, and an idle worker ends by itself after IDLE_EXIT_S.
"""

import collections
import os
import stat
import sys
import threading
import time

MISSING, FILE, DIR = 0, 1, 2

FRESH_S = 3.0        # how long an answer is trusted
SLOW_S = 2.0         # a stat slower than this is a dead location...
DEAD_S = 60.0        # ...and its path is not a link for this long
CLICK_WAIT_S = 2.0   # longest a click waits for its answer
BASE_THREADS = 3     # workers whose stat isn't stuck
MAX_THREADS = 6      # stuck ones included
IDLE_EXIT_S = 10.0   # a worker with nothing to do ends
DRIVE_TTL_S = 30.0   # how long a drive letter's type is trusted
CACHE_MAX = 4096     # past this, expired answers are dropped

_DRIVE_NO_ROOT_DIR, _DRIVE_REMOTE = 1, 4


def kind(path: str) -> int:
    """MISSING, FILE or DIR: one stat, which may block for a long time."""
    try:
        st = os.stat(path)
    except (OSError, ValueError):
        return MISSING
    return DIR if stat.S_ISDIR(st.st_mode) else FILE


def drive_type(root: str) -> int:
    """GetDriveTypeW for a root like 'C:\\', 0 off Windows or on failure."""
    if sys.platform != "win32":
        return 0
    try:
        import ctypes
        fn = ctypes.windll.kernel32.GetDriveTypeW
        fn.argtypes = [ctypes.c_wchar_p]
        fn.restype = ctypes.c_uint
        return int(fn(root))
    except Exception:
        return 0


class LinkProbe:
    """One view's worker pool and answer cache. See the module docstring."""

    def __init__(self) -> None:
        self._cv = threading.Condition()
        self._cache: dict = {}    # path -> (kind, expires, final)
        self._queue = collections.deque()
        self._queued: set = set()
        self._busy: dict = {}     # path -> monotonic start of its stat
        self._clicks: set = set()  # paths a click is waiting on
        self._drives: dict = {}   # "C:" -> (skip, expires)
        self._threads = 0
        self._idle = 0
        self._changed = False
        self._closed = False

    # ---- GUI thread -------------------------------------------------
    def peek(self, path: str):
        """The cached kind of an absolute path, or None while unknown. Never
        blocks on the filesystem: a missing or expired answer is asked of a
        worker, and the expired one is returned meanwhile."""
        now = time.monotonic()
        with self._cv:
            hit = self._cache.get(path)
            if hit is None or hit[1] <= now:
                self._ask(path, now)
            return None if hit is None else hit[0]

    def wait(self, path: str, timeout: float = CLICK_WAIT_S):
        """The kind of an absolute path for a click, checked even on a
        remote drive, waiting up to `timeout`; None if no answer came."""
        now = time.monotonic()
        deadline = now + timeout
        with self._cv:
            hit = self._cache.get(path)
            if hit is not None and hit[2] and hit[1] > now:
                if hit[0] != MISSING:
                    return hit[0]
                # the file may have appeared since: a click checks again
                del self._cache[path]
            if self._closed:
                return None
            self._clicks.add(path)
            if path in self._queued:
                self._queue.remove(path)
            if path not in self._busy:
                self._queue.appendleft(path)
                self._queued.add(path)
            self._spawn(now)
            self._cv.notify_all()
            while True:
                hit = self._cache.get(path)
                now = time.monotonic()
                if hit is not None and hit[2] and hit[1] > now:
                    return hit[0]
                if now >= deadline or self._closed:
                    self._clicks.discard(path)
                    return None
                self._cv.wait(deadline - now)

    def begin_scan(self) -> None:
        """A new screen is being scanned: forget what the last one queued
        that no worker has started (a click's request stays)."""
        with self._cv:
            keep = [p for p in self._queue if p in self._clicks]
            self._queue.clear()
            self._queue.extend(keep)
            self._queued = set(keep)

    def pending(self) -> bool:
        """Is an answer still to come? A stat stuck past SLOW_S counts too:
        when it returns, its path is answered as dead, which un-underlines
        a path that was a link, so the view has to keep polling for it."""
        with self._cv:
            if self._queue:
                self._spawn(time.monotonic())   # a stuck pool gets a fresh one
                return True
            return bool(self._busy)

    def take_changed(self) -> bool:
        """True once after an answer changed what underlines."""
        with self._cv:
            changed, self._changed = self._changed, False
            return changed

    def close(self) -> None:
        """Drop every request; each worker ends once its stat returns."""
        with self._cv:
            self._closed = True
            self._queue.clear()
            self._queued.clear()
            self._clicks.clear()
            self._cv.notify_all()

    # ---- under self._cv ----------------------------------------------
    def _ask(self, path: str, now: float) -> None:
        if self._closed or path in self._queued or path in self._busy:
            return
        self._queue.append(path)
        self._queued.add(path)
        self._spawn(now)
        self._cv.notify()

    def _spawn(self, now: float) -> None:
        stuck = sum(1 for t in self._busy.values() if now - t > SLOW_S)
        while (len(self._queue) > self._idle
               and self._threads - stuck < BASE_THREADS
               and self._threads < MAX_THREADS and not self._closed):
            self._threads += 1
            threading.Thread(target=self._work, name="aihive-link-probe",
                             daemon=True).start()

    def _store(self, path: str, got: int, final: bool, ttl: float,
               now: float) -> None:
        old = self._cache.get(path)
        if len(self._cache) >= CACHE_MAX and old is None:
            self._cache = {p: e for p, e in self._cache.items() if e[1] > now}
        self._cache[path] = (got, now + ttl, final)
        if (MISSING if old is None else old[0]) != got:
            self._changed = True

    # ---- worker threads -----------------------------------------------
    def _work(self) -> None:
        cv = self._cv
        with cv:
            while True:
                idle_from = time.monotonic()
                while not self._queue and not self._closed:
                    left = IDLE_EXIT_S - (time.monotonic() - idle_from)
                    if left <= 0:
                        break
                    self._idle += 1
                    cv.wait(left)
                    self._idle -= 1
                if self._closed or not self._queue:
                    self._threads -= 1
                    return
                path = self._queue.popleft()
                self._queued.discard(path)
                click = path in self._clicks
                start = time.monotonic()
                self._busy[path] = start
                cv.release()
                try:
                    got, final, ttl = self._look(path, click)
                except Exception:
                    got, final, ttl = MISSING, False, FRESH_S
                finally:
                    # the stat's own time: a GUI stall or a sleep while
                    # this thread waits for the lock is not a dead path
                    done = time.monotonic()
                    cv.acquire()
                now = time.monotonic()
                del self._busy[path]
                slow = done - start > SLOW_S
                if slow and not click:
                    got, final, ttl = MISSING, False, DEAD_S
                self._store(path, got, final, ttl, now)
                if final:
                    self._clicks.discard(path)
                elif (path in self._clicks and not slow
                      and path not in self._queued and not self._closed):
                    # a click came while the scan skipped this remote path
                    self._queue.appendleft(path)
                    self._queued.add(path)
                cv.notify_all()

    def _look(self, path: str, click: bool):
        """(kind, final, ttl) of one path, off the GUI thread. final is
        False for a background skip, which a click doesn't trust."""
        if not click and self._remote(path):
            return MISSING, False, DEAD_S
        return kind(path), True, FRESH_S

    def _remote(self, path: str) -> bool:
        """Should the background scan leave this path alone: a UNC path,
        or one on a drive letter that is remote or names no drive?"""
        p = path.replace("/", "\\")
        if p.startswith("\\\\"):
            return True
        drive = os.path.splitdrive(p)[0]
        if len(drive) != 2 or drive[1] != ":":
            return False
        key = drive.upper()
        now = time.monotonic()
        hit = self._drives.get(key)
        if hit is None or hit[1] <= now:
            skip = drive_type(key + "\\") in (_DRIVE_REMOTE,
                                              _DRIVE_NO_ROOT_DIR)
            hit = (skip, now + DRIVE_TTL_S)
            self._drives[key] = hit
        return hit[0]
