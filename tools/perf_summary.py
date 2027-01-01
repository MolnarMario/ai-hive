"""Sum up the `PERF stall` and `PERF hang` lines of a session.log: what
froze the window, how often and for how long (app/perf_audit.py writes the
lines and explains each field).

    .venv\\Scripts\\python.exe tools\\perf_summary.py
    .venv\\Scripts\\python.exe tools\\perf_summary.py path\\to\\session.log
    .venv\\Scripts\\python.exe tools\\perf_summary.py session.log.1 session.log
    .venv\\Scripts\\python.exe tools\\perf_summary.py --since "2026-12-08 12:00"

With no path it reads the live log in %APPDATA%\\AIHive\\AI Hive. It only
ever reads: the app keeps appending while this runs, and a line it is still
writing is skipped.

`median` and `worst` are the cause's own ms per stall, the numbers a
speed-up should move. The counts also follow how busy the day was.

A stall's cause is its biggest named section (`top=`, the first entry). A
line from a build before sections has no `top=`; its cause is `feed` or
`paint` when that one took TOP_MS or more, the way the newer line would
name it. A stall with neither is unnamed. `at=` is where the sampler saw
the GUI thread while the tick was late, so for an unnamed stall it is the
best lead; those places are listed by how often they came up.
"""

from __future__ import annotations

import argparse
import os
import re
import statistics
import sys
from collections import Counter, defaultdict

TOP_MS = 20     # app/perf_audit.TOP_MS: kept here so this runs without Qt
LONG_MS = 60_000    # a gap this long is the machine sleeping, or a hang

_LINE_RE = re.compile(
    r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) pid=\d+ PERF (stall|hang) (.*)$")
_FIELD_RE = re.compile(r"(\w+)=(\S*)")


def default_log() -> str:
    return os.path.join(os.environ.get("APPDATA", ""), "AIHive", "AI Hive",
                        "session.log")


def parse_fields(rest: str) -> dict:
    """key=value fields of one line. `agent=` is last and may hold spaces;
    `stack=` (hang lines) runs to the end and holds them too."""
    for tail in (" agent=", "stack="):
        cut = rest.find(tail)
        if cut >= 0:
            head, value = rest[:cut], rest[cut + len(tail):]
            fields = dict(_FIELD_RE.findall(head))
            fields[tail.strip(" =")] = value
            return fields
    return dict(_FIELD_RE.findall(rest))


def sections_of(fields: dict) -> list:
    """[(name, ms)] for one stall line, biggest first. Old lines: feed and
    paint, whichever reached TOP_MS."""
    top = fields.get("top")
    if top is not None:
        out = []
        for part in top.split(","):
            name, _, ms = part.rpartition(":")
            if name and ms.isdigit():
                out.append((name, int(ms)))
        return out
    old = [(k, int(fields.get(k, "0") or 0)) for k in ("feed", "paint")
           if (fields.get(k, "0") or "0").isdigit()]
    old = [(k, ms) for k, ms in old if ms >= TOP_MS]
    old.sort(key=lambda kv: kv[1], reverse=True)
    return old


def read_lines(paths: list, since: str = "") -> tuple[list, list]:
    """(stalls, hangs) as (stamp, fields) pairs, oldest first."""
    stalls, hangs = [], []
    for path in paths:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                if not raw.endswith("\n"):
                    continue            # still being written
                m = _LINE_RE.match(raw.rstrip("\n"))
                if not m or (since and m.group(1) < since):
                    continue
                stamp, kind, rest = m.groups()
                fields = parse_fields(rest)
                (stalls if kind == "stall" else hangs).append((stamp, fields))
    return stalls, hangs


def summarize(stalls: list, hangs: list) -> str:
    out = []
    timed = [(s, f) for s, f in stalls if "gap" in f]
    suppressed = sum(int(f.get("suppressed", "0") or 0)
                     for _s, f in stalls if "suppressed" in f)
    if not timed and not hangs:
        return "No PERF stall or hang lines."
    span = f" from {timed[0][0]} to {timed[-1][0]}" if timed else ""
    gaps = [int(f["gap"]) for _s, f in timed]
    long_gaps = sum(g >= LONG_MS for g in gaps)
    total_gap = sum(g for g in gaps if g < LONG_MS)
    out.append(f"{len(timed)} stalls{span}, {total_gap} ms in all"
               + (f" not counting {long_gaps} gaps of a minute or more "
                  f"(sleep, or a hang)" if long_gaps else "")
               + (f", {suppressed} more suppressed (not counted)"
                  if suppressed else "")
               + f", {len(hangs)} hangs")

    causes: dict = defaultdict(lambda: [0, 0, 0, []])  # stalls, ms, gap, each
    every: dict = defaultdict(lambda: [0, 0])       # stalls, ms
    unnamed_at: Counter = Counter()
    named = unnamed = placed = with_top = 0
    for _s, f in timed:
        gap = int(f["gap"])
        secs = sections_of(f)
        with_top += "top" in f
        for name, ms in secs:
            every[name][0] += 1
            every[name][1] += ms
        if secs:
            named += 1
            c = causes[secs[0][0]]
            c[0] += 1
            c[1] += secs[0][1]
            c[2] += gap
            c[3].append(secs[0][1])
        else:
            unnamed += 1
            at = f.get("at", "-")
            if at and at != "-":
                placed += 1
                unnamed_at[at] += 1
    if timed:
        out.append(f"named: {named} ({100 * named // len(timed)}%), "
                   f"unnamed: {unnamed}"
                   + (f" ({placed} of them placed by the sampler, below)"
                      if placed else ""))
        if with_top < len(timed):
            out.append(f"{len(timed) - with_top} lines are from builds "
                       f"before sections: only feed and paint can name "
                       f"those")
    if causes:
        out += ["", "Cause (the biggest section)    stalls   cause ms    gap ms"
                "    median     worst"]
        for name, (n, ms, gap, each) in sorted(causes.items(),
                                         key=lambda kv: -kv[1][1]):
            out.append(f"  {name:<28} {n:>6} {ms:>10} {gap:>9} "
                       f"{round(statistics.median(each)):>9} {max(each):>9}")
    if every:
        out += ["", "Every section in a top list    stalls   total ms"]
        for name, (n, ms) in sorted(every.items(), key=lambda kv: -kv[1][1]):
            out.append(f"  {name:<28} {n:>6} {ms:>10}")
    if unnamed_at:
        out += ["", "Where unnamed stalls were (at=, the sampler)"]
        for at, n in unnamed_at.most_common(15):
            out.append(f"  {n:>5}  {at}")
    all_at = Counter(f.get("at") for _s, f in timed
                     if f.get("at") not in (None, "", "-"))
    if all_at:
        out += ["", "Where every stall was (at=), most frequent"]
        for at, n in all_at.most_common(10):
            out.append(f"  {n:>5}  {at}")
    if hangs:
        out += ["", "Hangs (gap ms, innermost frame of ours)"]
        for stamp, f in hangs:
            if "gap" not in f:
                continue
            stack = [p for p in f.get("stack", "").split(" < ")
                     if p and p != ".."]
            own = next((p for p in stack if p.startswith(("app/", "main.py"))),
                       stack[0] if stack else "?")
            out.append(f"  {stamp}  {f['gap']:>7}  {own}")
    return "\n".join(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("logs", nargs="*",
                    help="session.log files, oldest first (default: the "
                         "live one in %%APPDATA%%)")
    ap.add_argument("--since", default="",
                    help='only lines at or after this time, as the log '
                         'writes it: "2026-12-08 12:00"')
    args = ap.parse_args(argv)
    paths = args.logs or [default_log()]
    for p in paths:
        if not os.path.isfile(p):
            print(f"No such file: {p}", file=sys.stderr)
            return 2
    stalls, hangs = read_lines(paths, args.since)
    print(summarize(stalls, hangs))
    return 0


if __name__ == "__main__":
    sys.exit(main())
