"""Two `PERF` audit lines in session.log, so launches and stalls on the
user's real machine can be measured instead of guessed from an offscreen
copy. Every duration is whole milliseconds.

    PERF startup update=1312 imports=412 setup=45 cli_gate=0 window=8123
        show=120 autostart=700 recovery=710 total=12001

One line per launch (`StartupPhases`). `imports` runs at module level in
main.py, before the session store exists, so main.py carries it forward.
`update` stays 0: the launch no longer pulls from GitHub. `cli_gate` is 0
unless the user opted into CLI auto-update. `total` runs from the moment
Windows created the process to the end of `recovery`, so it also holds what
no phase names (interpreter start, the PySide6 import, loading the session
file). Two pieces of file work run on workers and show up in a phase only
when the GUI thread waits for them: the transcript backup, started in
`window` and joined at the top of `autostart`, and the limit scan's reads,
which `recovery` only hands off.

    PERF stall gap=312 paint=24 grid=255x66 top=feed:290,gc:40
        at=screens.py:1022:draw<app/widgets/terminal_view.py:1180:_feed_screen
        feed=290 feed_chars=104857 agent=Agent 3
    PERF stall suppressed=37 worst_gap=812

`StallProbe` runs a 50 ms timer that measures its own lateness. `gap` is
the time between two ticks. The GUI thread was busy for all of it except
the idle stretch before the block began, which is shorter than one tick,
so a gap over STALL_MS means at least STALL_MS - TICK_MS of busy time. The
line names the longest `TerminalView.feed` and `TerminalView.paintEvent`
inside the gap, which terminal_view records in module globals. `feed_chars` counts the
decoded text, which is the byte count for ASCII.

Feed and paint alone left 110 of the user's 129 stalls unnamed, so two
more fields say what else ran. `top` is the TOP_N biggest named sections
of the gap over TOP_MS each, in ms (app/perf_sections.py: saves, lane
results, transcript scans, the usage and session-sync timers, dialog and
sidebar builds, gc, any subprocess on the GUI thread, and feed and paint
as totals), "-" for none. `at` is where a sampler thread saw the GUI thread
while the tick was over SAMPLE_LATE_MS late (`where_of`: the innermost
frame, then our own innermost after "<"), the place seen most often in the
gap, "-" when it never looked. `main.py:<n>:main` there means inside Qt
under app.exec. Both come before `feed` so the agent's name stays last,
and the older fields keep their names and order. tools/perf_summary.py
sums the lines up by cause.

At most STALL_LIMIT lines go out per STALL_WINDOW_S; the rest are counted
and one `suppressed` line reports them when the window ends or the probe
stops.

    PERF hang gap=4210 stack=threading.py:1132 _wait_for_tstate_lock < .. <
        app/lanes.py:140 _subprocess_git < .. < main.py:382 main

A gap says how long the GUI thread was gone, never where. On 0.48.0 the
user's window went "Not Responding" for 95 s after a launch with feed and
paint at about 20 ms each, so neither hook could name it, and a dozen 1 to
4 s gaps on other days were just as blank. So when the probe is given a
dump path, the same Python sampler takes one snapshot of all threads
after HANG_S without a tick. sys._current_frames() gets live Python frame
references under the GIL. The native delayed traceback watchdog could
crash while walking a thread that was changing underneath it. A C call
that keeps the GIL throughout a stall can prevent a snapshot, though the
gap itself still counts. The tick that ends the stall folds the GUI thread's
frames into one `PERF hang` line, innermost first: our own frames
(app/, main.py) in full and each run of library frames as "..". A stack
that is only `main.py ... main` was blocked inside Qt or Windows under
app.exec, or the machine slept. The other threads stay in the dump file,
which keeps every dump until it passes HANG_DUMP_MAX bytes and then only
the newest. A hang the user killed AI Hive in never gets its line, so the
next start moves a non-empty dump file to `<name>.1` rather than
truncating it: `<name>.1` holds the last run that had a dump, folded or
not. At most
HANG_LIMIT hang lines go out per run, and a `suppressed` line counts the
rest when the probe stops.

Both are armed from main.py only, like `start_usage_polling`: the suite
shares `create_main_window` and must never write these lines or run the
timer unless a test arms it on purpose. Neither touches session.json, and a
failed write is swallowed.
"""

import contextlib
import os
import re
import sys
import threading
import time

from PySide6.QtCore import QObject, QTimer

from . import perf_sections as _ps
from .perf_sections import perf_section  # noqa: F401 - the public name
from .widgets import terminal_view as _tv

STARTUP_PHASES = ("update", "imports", "setup", "cli_gate", "window",
                  "show", "autostart", "recovery")

TICK_MS = 50
STALL_MS = 150
STALL_LIMIT = 5         # stall lines per window, the rest are counted
STALL_WINDOW_S = 60.0
TOP_MS = 20             # a section under this is not named on a stall line
TOP_N = 2

SAMPLE_MS = 25          # how often the sampler looks at a late tick
SAMPLE_LATE_MS = 75     # a tick this late: the GUI thread is inside a block

HANG_S = 3.0            # one snapshot per gap this long or longer
HANG_LIMIT = 30         # hang lines per run, the rest are counted
HANG_FRAMES = 16        # frames shown on one hang line, ".." included
HANG_DUMP_MAX = 1024 * 1024

# the repo root: frames under it, outside the venv, are our own code
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_THREAD_RE = re.compile(r"^(?:Current thread|Thread) 0x([0-9a-fA-F]+)")
_FRAME_RE = re.compile(r'^\s+File "(.*)", line (\d+) in (.*)$')


def _ms(seconds: float) -> int:
    return max(0, round(seconds * 1000))


def _own_path(path: str, root: str) -> str:
    """`path` relative to `root` with forward slashes when it is our own
    code, else "". A pseudo-path like "<frozen importlib._bootstrap>" is
    never ours, though relpath would place it under the cwd."""
    if not os.path.isabs(path):
        return ""
    # faulthandler writes each non-ASCII character as an escape ("\xe9"),
    # which reads as a path separator here, so under a root with one the
    # dumped path only matches the root spelled the same way
    dumped = root.encode("ascii", "backslashreplace").decode("ascii")
    if dumped != root and os.path.normcase(path).startswith(
            os.path.normcase(dumped)):
        path = root + path[len(dumped):]
    try:
        rel = os.path.relpath(path, root)
    except ValueError:          # another drive
        return ""
    rel = rel.replace("\\", "/")
    if rel.startswith("../") or rel == ".." or rel.startswith(".venv/"):
        return ""
    return rel


def _thread_dump(elapsed: float) -> str:
    """Match the existing log format without loading source or locals.
    Keep the frame references only while formatting, never during I/O."""
    lines = [f"Timeout ({elapsed:.3f}s)!"]
    for ident, frame in sys._current_frames().items():
        lines.append(f"Thread 0x{ident:08x} (most recent call first):")
        for _ in range(100):
            if frame is None:
                break
            code = frame.f_code
            lines.append(f'  File "{code.co_filename}", line {frame.f_lineno}'
                         f' in {code.co_name}')
            frame = frame.f_back
        lines.append("")
    return "\n".join(lines) + "\n"


def gui_stack(dump: str, ident: int, root: str = _ROOT) -> str:
    """The stack of thread `ident` in the newest stack dump in
    `dump`, as one line, innermost frame first: "file:line func" joined by
    " < ". Our own frames keep their path under `root`; a run of other
    frames after the innermost shows as "..". "" when the dump has no frame
    for that thread."""
    frames: list[tuple[str, str, str]] = []
    current = None
    for line in dump.splitlines():
        head = _THREAD_RE.match(line)
        if head:
            current = int(head.group(1), 16) == ident
            if current:
                frames = []     # a newer dump replaces an older one
            continue
        frame = _FRAME_RE.match(line) if current else None
        if frame:
            frames.append(frame.groups())
    parts: list[str] = []
    for i, (path, lineno, func) in enumerate(frames):
        own = _own_path(path, root)
        if i and not own:
            if parts[-1] != "..":
                parts.append("..")
            continue
        parts.append(f"{own or os.path.basename(path)}:{lineno} {func}")
    if len(parts) > HANG_FRAMES:
        parts = parts[:HANG_FRAMES - 1]
        if parts[-1] != "..":
            parts.append("..")
    return " < ".join(parts)


def where_of(frame, root: str = _ROOT) -> str:
    """One frame stack as one field, no spaces: the innermost frame, and
    the innermost of our own (app/, main.py) after a "<" when that is a
    different one. "file:line:func"; our own files by their path under
    `root`, the rest by base name. perf_sections' own wrapper is skipped:
    it is never the cause."""
    first = own = ""
    while frame is not None:
        code = frame.f_code
        path = _own_path(code.co_filename, root)
        if path != "app/perf_sections.py":
            spot = (f"{path or os.path.basename(code.co_filename)}"
                    f":{frame.f_lineno}:{code.co_name}")
            if not first:
                first = spot
            if path:
                own = spot
                break
        frame = frame.f_back
    where = first if own in ("", first) else f"{first}<{own}"
    return where.replace(" ", "_") or "?"


def process_age_s() -> float | None:
    """Seconds since Windows created this process, or None off Windows or
    when the call fails."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32")   # its own copy: argtypes stay here
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.GetProcessTimes.argtypes = (
            [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4)
        k32.GetProcessTimes.restype = wintypes.BOOL
        created, exited, kernel, user, now = (wintypes.FILETIME()
                                              for _ in range(5))
        if not k32.GetProcessTimes(
                k32.GetCurrentProcess(), ctypes.byref(created),
                ctypes.byref(exited), ctypes.byref(kernel),
                ctypes.byref(user)):
            return None
        k32.GetSystemTimePreciseAsFileTime(ctypes.byref(now))

        def ticks(ft):  # 100 ns units
            return (ft.dwHighDateTime << 32) | ft.dwLowDateTime
        return max(0.0, (ticks(now) - ticks(created)) / 1e7)
    except Exception:  # noqa: BLE001 - a missing total beats a dead launch
        return None


class StartupPhases:
    """The `PERF startup` line, one phase at a time."""

    def __init__(self, started: float, **carried: float):
        self.started = started   # perf_counter at the top of main.py
        self.seconds = dict.fromkeys(STARTUP_PHASES, 0.0)
        self.seconds.update(carried)

    @contextlib.contextmanager
    def measure(self, phase: str):
        t = time.perf_counter()
        try:
            yield
        finally:
            self.seconds[phase] = time.perf_counter() - t

    def line(self, total_s: float | None = None) -> str:
        if total_s is None:
            total_s = process_age_s()
        if total_s is None:
            total_s = time.perf_counter() - self.started
        parts = [f"{p}={_ms(self.seconds[p])}" for p in STARTUP_PHASES]
        return f"PERF startup {' '.join(parts)} total={_ms(total_s)}"

    def write(self, store) -> None:
        try:
            store.audit(self.line())
        except Exception:  # noqa: BLE001 - forensics, never fatal
            pass


class StallProbe(QObject):
    """The `PERF stall` lines, and the `PERF hang` lines when `dump_path`
    names a file for stack snapshots. `name_of(view)` names the agent
    a TerminalView belongs to. `clock` is for tests that drive `_tick` by
    hand. `hang_s` is for tests that cannot wait seconds."""

    def __init__(self, store, name_of, parent=None, clock=time.perf_counter,
                 dump_path: str = "", hang_s: float = HANG_S):
        super().__init__(parent)
        self._store = store
        self._name_of = name_of
        self._clock = clock
        self._last = 0.0
        self._window_start = float("-inf")
        self._written = 0
        self._suppressed = 0
        self._worst_suppressed = 0.0
        self._dump_path = dump_path
        self._hang_s = hang_s
        self._pending_stack = ""    # published by the sampler under _sample_lock
        self._gui_ident = 0
        self._hangs = 0
        self._hangs_suppressed = 0
        self._sampler = None        # the sampler thread while running
        self._sampler_stop = threading.Event()
        self._sample_lock = threading.Lock()
        self._sample_key = None     # the `_last` the samples belong to
        self._samples: dict[str, int] = {}
        self._timer = QTimer(self)
        self._timer.setObjectName("perfStallTimer")
        self._timer.setInterval(TICK_MS)
        self._timer.timeout.connect(self._tick)

    def start(self) -> None:
        if self.is_running():
            return
        self._reset_max()
        self._last = self._clock()
        self._gui_ident = threading.get_ident()
        _ps.arm(self._gui_ident, owner=self)
        self._rotate_dump()
        self._start_sampler()
        self._timer.start()

    def stop(self) -> None:
        self._timer.stop()
        self._stop_sampler()
        _ps.disarm(owner=self)
        if self._suppressed:
            self._flush_suppressed()
        with self._sample_lock:
            stack, self._pending_stack = self._pending_stack, ""
        self._fold_hang(self._clock() - self._last, stack)
        if self._hangs_suppressed:
            self._audit(f"PERF hang suppressed={self._hangs_suppressed}")
            self._hangs_suppressed = 0

    def is_running(self) -> bool:
        return self._timer.isActive()

    def _tick(self) -> None:
        now = self._clock()
        with self._sample_lock:
            prev = self._last
            self._last = now
            stack, self._pending_stack = self._pending_stack, ""
        gap = now - prev
        sections = _ps.take()
        stalled = gap > STALL_MS / 1000
        if stalled:
            self._on_stall(gap, now, sections, prev)
        elif (self._suppressed
              and now - self._window_start >= STALL_WINDOW_S):
            self._flush_suppressed()
        self._fold_hang(gap, stack)
        self._reset_max()

    # ---- the hang dump ---------------------------------------------------

    def _rotate_dump(self) -> None:
        if not self._dump_path:
            return
        try:
            if os.path.getsize(self._dump_path) > 0:
                os.replace(self._dump_path, self._dump_path + ".1")
        except OSError:
            pass

    def _record_hang(self, last: float, text: str) -> None:
        """Publish the summary before any disk I/O. Only the sampler
        writes the file. The GUI never waits on the write to fold a gap."""
        stack = gui_stack(text, self._gui_ident) or "?"
        with self._sample_lock:
            if self._last != last or self._sampler_stop.is_set():
                return
            self._pending_stack = stack
        data = text.encode("utf-8", "backslashreplace")
        with open(self._dump_path, "ab", buffering=0) as fh:
            if fh.tell() + len(data) > HANG_DUMP_MAX:
                fh.truncate(0)
            fh.write(data)

    def _fold_hang(self, gap: float, stack: str) -> None:
        if not stack:
            return
        if self._hangs >= HANG_LIMIT:
            self._hangs_suppressed += 1
            return
        self._hangs += 1
        self._audit(f"PERF hang gap={_ms(gap)} stack={stack}")

    @staticmethod
    def _reset_max() -> None:
        _tv._perf_feed_s = 0.0
        _tv._perf_feed_view = None
        _tv._perf_paint_s = 0.0
        _tv._perf_paint_view = None

    def _on_stall(self, gap: float, now: float, sections: dict | None = None,
                  prev: float | None = None) -> None:
        if now - self._window_start >= STALL_WINDOW_S:
            if self._suppressed:
                self._flush_suppressed()
            self._window_start = now
            self._written = 0
        if self._written >= STALL_LIMIT:
            self._suppressed += 1
            self._worst_suppressed = max(self._worst_suppressed, gap)
            return
        self._written += 1
        self._audit(self._stall_line(gap, sections or {}, prev))

    def _stall_line(self, gap: float, sections: dict | None = None,
                    prev: float | None = None) -> str:
        line = f"PERF stall gap={_ms(gap)}"
        view = _tv._perf_paint_view
        if view is not None:
            grid = f"{view.screen.columns}x{view.screen.lines}"
            line += f" paint={_ms(_tv._perf_paint_s)} grid={grid}"
        else:
            line += " paint=0 grid=-"
        # added after grid, before feed: the agent's name stays last
        top = _ps.top(sections or {}, TOP_MS / 1000, TOP_N)
        line += " top=" + (",".join(f"{k}:{_ms(v)}" for k, v in top) or "-")
        line += " at=" + (self._take_samples(prev) or "-")
        view = _tv._perf_feed_view
        if view is not None:
            # last: an agent's name can hold spaces
            line += (f" feed={_ms(_tv._perf_feed_s)}"
                     f" feed_chars={_tv._perf_feed_len}"
                     f" agent={self._name_of(view) or '?'}")
        else:
            line += " feed=0 feed_chars=0 agent=-"
        return line

    # ---- the sampler -----------------------------------------------------

    def _start_sampler(self) -> None:
        if self._sampler is not None:
            return
        self._sampler_stop = stop = threading.Event()
        self._sampler = threading.Thread(
            target=self._sample_loop, args=(stop,), daemon=True,
            name="aihive-perf-sampler")
        try:
            self._sampler.start()
        except RuntimeError:   # thread exhaustion must not prevent startup
            self._sampler = None

    def _stop_sampler(self) -> None:
        if self._sampler is None:
            return
        self._sampler_stop.set()
        self._sampler.join(1.0)
        self._sampler = None
        with self._sample_lock:
            self._sample_key, self._samples = None, {}

    def _sample_loop(self, stop: threading.Event) -> None:
        while not stop.wait(SAMPLE_MS / 1000):
            try:
                self._sample()
            except Exception:  # noqa: BLE001 - forensics, never fatal
                pass

    def _sample(self) -> None:
        """One look from the sampler thread: when the tick is late, where
        the GUI thread is. A section only names code someone wrapped; this
        names whatever runs. It needs the GIL, so a block in C code that
        holds it is seen only after; the tick that ends the stall would
        have moved `_last` by then, and that sample is dropped."""
        last = self._last
        elapsed = self._clock() - last
        if elapsed < SAMPLE_LATE_MS / 1000:
            return
        if self._dump_path and elapsed >= self._hang_s and not self._pending_stack:
            self._record_hang(last, _thread_dump(elapsed))
        frame = sys._current_frames().get(self._gui_ident)
        if frame is None:
            return
        where = where_of(frame)
        del frame
        with self._sample_lock:
            if self._last != last:
                return
            if self._sample_key != last:
                self._sample_key, self._samples = last, {}
            self._samples[where] = self._samples.get(where, 0) + 1

    def _take_samples(self, prev: float | None) -> str:
        """The place the sampler saw most often in the gap that began at
        `prev`, or ""."""
        with self._sample_lock:
            samples = self._samples if self._sample_key == prev else {}
            self._sample_key, self._samples = None, {}
        if not samples:
            return ""
        return max(samples.items(), key=lambda kv: kv[1])[0]

    def _flush_suppressed(self) -> None:
        self._audit(f"PERF stall suppressed={self._suppressed} "
                    f"worst_gap={_ms(self._worst_suppressed)}")
        self._suppressed = 0
        self._worst_suppressed = 0.0

    def _audit(self, line: str) -> None:
        try:
            self._store.audit(line)
        except Exception:  # noqa: BLE001 - forensics, never fatal
            pass
