"""Named sections for the `PERF stall` line (app/perf_audit.py).

Before these, a stall line named only the longest `TerminalView.feed` and
`paintEvent`, and on the user's machine 110 of 129 stalls had neither. A
section is a stretch of GUI-thread work with a name:

    with perf_section("save_write"):
        ...

    @perf_section("lane_poll")
    def _on_polled(self, item): ...

`add(name, seconds)` charges a stretch measured elsewhere (feed and paint
time themselves, the gc callback times a collection). A stretch that other
charges may have run inside (a gc during a feed) passes what `charged()`
grew by meanwhile as `inside`, and only the rest is its own. The probe takes the
totals once per tick (`take`), so a stall line can say where the gap went:
`top=save_write:140,gc:60`.

Time is EXCLUSIVE: a section nested in another is charged to the inner one
only, so the names add up to no more than the gap and a cause is never
counted twice. A section open across a nested event loop (a modal dialog's
exec, a processEvents) never charges time from before the newest tick: each
tick charges every open section up to that moment and starts them again
from there, so a 40 s modal does not land on one tick as a 40 s stall, and a
dialog that is still building when the stall ends is named on that line.

Only the GUI thread counts, and only while a probe is armed (`arm`, from
StallProbe.start, which main.py alone calls). Disarmed, a section costs one
global read on enter and exit. Armed, an `with` block costs about a
microsecond, a fraction of a percent of a 50 ms tick at any rate the app
calls them (checked by test_perf_section_overhead).

While armed, two hooks name what no section can:
- gc: `gc.callbacks` reports the start and stop of each collection, which
  can be long with big pyte histories in memory.
- subprocess: `Popen.__init__`, `communicate` and `wait` are wrapped, so any
  git or CLI call made on the GUI thread is named wherever it comes from.
  `disarm` puts the originals back.

Section names must hold no space, comma or colon: they go into one field.
Qt-free on purpose: session_store and terminal_view import it.
"""

import functools
import gc
import subprocess
import threading
import time

_clock = time.perf_counter
_ident = threading.get_ident

_gui = 0                    # the GUI thread's ident while armed, else 0
_owner = None               # who armed it: only they disarm it
_acc: dict = {}             # name -> seconds since the last take
# the open sections, innermost last. Three flat lists of floats and strs:
# appending one allocates no gc-tracked object, so a collection cannot run
# (and charge itself) half way through an enter
_names: list = []
_starts: list = []
_outer: list = []           # the parent's _inner when this one opened
_inner = 0.0                # charged inside the innermost open section
_since = 0.0                # the last take: nothing charges time before it
_charged = 0.0              # every second charged so far, for add(inside=)
_gc_t0 = 0.0
_patched: dict = {}         # Popen attribute -> the original


class perf_section:
    """A named stretch of GUI-thread time, as a `with` block or a decorator.
    The decorator passes every argument through, so put it only on a slot
    that takes every argument of the signal it is connected to: PySide
    passes a *args callable all of them."""

    __slots__ = ("name",)

    def __init__(self, name: str):
        self.name = name

    def __enter__(self):
        global _inner
        if _gui and _ident() == _gui:
            _names.append(self.name)
            _outer.append(_inner)
            _starts.append(_clock())
            _inner = 0.0
        return self

    def __exit__(self, *exc) -> bool:
        global _inner, _charged
        # an empty stack: arm ran inside this block, which pushed nothing
        if not _starts or not _gui or _ident() != _gui:
            return False
        now = _clock()
        name = _names.pop()
        start = _starts.pop()
        outer = _outer.pop()
        elapsed = now - (start if start > _since else _since)
        own = elapsed - _inner
        if own > 0:
            _acc[name] = _acc.get(name, 0.0) + own
            _charged += own
        _inner = outer + elapsed
        return False

    def __call__(self, fn):
        @functools.wraps(fn)
        def timed(*args, **kwargs):
            with self:
                return fn(*args, **kwargs)
        return timed


def charged() -> float:
    """A running total of every charge on the GUI thread. Read it before a
    stretch timed by hand and pass how much it grew to add(inside=)."""
    return _charged


def add(name: str, seconds: float, inside: float = 0.0) -> None:
    """Charge `seconds` measured by the caller to `name`, as a section that
    just ended would, less `inside`: what other charges (a gc, a section)
    already took of that stretch, so no time is counted twice."""
    global _inner, _charged
    if _gui and _ident() == _gui:
        own = seconds - inside
        if own > 0:
            _acc[name] = _acc.get(name, 0.0) + own
            _inner += own
            _charged += own


def take() -> dict:
    """{name: seconds} since the last take, with the open sections charged
    up to now, and start again. The probe calls this on every tick. Cheap
    when nothing ran: two truth tests and a clock read."""
    global _acc, _inner, _since, _charged
    now = _clock()
    if _starts:
        child = _inner
        for i in range(len(_starts) - 1, -1, -1):
            start = _starts[i]
            elapsed = now - (start if start > _since else _since)
            own = elapsed - child
            if own > 0:
                _acc[_names[i]] = _acc.get(_names[i], 0.0) + own
                _charged += own
            child = _outer[i] + elapsed
            _outer[i] = 0.0
    _inner = 0.0
    _since = now
    if not _acc:
        return {}
    got, _acc = _acc, {}
    return got


def top(sections: dict, floor_s: float, n: int = 2) -> list:
    """The `n` biggest (name, seconds) over `floor_s`, biggest first."""
    big = [(k, v) for k, v in sections.items() if v >= floor_s]
    big.sort(key=lambda kv: kv[1], reverse=True)
    return big[:n]


def armed() -> bool:
    return bool(_gui)


def arm(ident: int | None = None, owner=None) -> None:
    """Count sections on thread `ident` (default: the caller's) from now,
    for `owner` (a StallProbe): a later arm takes it over."""
    global _gui, _acc, _inner, _since, _owner
    disarm()
    _owner = owner
    _names.clear()
    _starts.clear()
    _outer.clear()
    _acc = {}
    _inner = 0.0
    _since = _clock()
    _gui = ident or _ident()
    if _on_gc not in gc.callbacks:
        gc.callbacks.append(_on_gc)
    _patch_subprocess()


def disarm(owner=None) -> None:
    """Stop counting. With `owner`, only if that is who armed it last, so
    one probe stopping leaves another's sections running."""
    global _gui, _acc, _owner
    if owner is not None and owner is not _owner:
        return
    _gui = 0
    _owner = None
    while _on_gc in gc.callbacks:
        gc.callbacks.remove(_on_gc)
    _unpatch_subprocess()
    _names.clear()
    _starts.clear()
    _outer.clear()
    _acc = {}


def _on_gc(phase: str, _info: dict) -> None:
    global _gc_t0
    if not _gui or _ident() != _gui:
        return
    if phase == "start":
        _gc_t0 = _clock()
    elif _gc_t0:
        add("gc", _clock() - _gc_t0)
        _gc_t0 = 0.0


def _patch_subprocess() -> None:
    popen = subprocess.Popen
    for attr in ("__init__", "communicate", "wait"):
        if attr in _patched:
            continue
        real = popen.__dict__.get(attr)
        if real is None:
            continue
        timed = perf_section("subprocess")(real)
        timed._perf_real = real
        _patched[attr] = real
        setattr(popen, attr, timed)


def _unpatch_subprocess() -> None:
    popen = subprocess.Popen
    for attr, real in list(_patched.items()):
        # someone wrapped ours meanwhile (a test stub): leave theirs alone,
        # it calls ours, which passes through once disarmed
        if getattr(popen.__dict__.get(attr), "_perf_real", None) is real:
            setattr(popen, attr, real)
        del _patched[attr]
