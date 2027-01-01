"""What a failed test run's log boils down to, for the agent that has to fix
it: shared by the tests on GitHub (github_tests.py) and on the user's test PC
(remote_tests.py).

Stdlib only, no import from `app`: both are imported by a script
(`aihive-review`)."""

import re

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_TELLS = re.compile(r"\b(fail(ed|ure|ures|ing)?|errors?|exception|traceback|"
                    r"assert\w*|panic(ked)?)\b|\w+Error\b", re.I)
_FINE = re.compile(r"^\W*(pass(ed)?|ok)\b", re.I)


def plain(line: str) -> str:
    return _ANSI.sub("", line)


def excerpt(log: str, tells: int = 60, tail: int = 20) -> str:
    """The lines that name a failure, then the end of the log."""
    lines = [line[:400] for line in
             (plain(x).rstrip() for x in log.splitlines()) if line]
    told = [n for n, line in enumerate(lines)
            if _TELLS.search(line) and not _FINE.match(line)]
    keep = sorted({*told[:tells], *range(max(0, len(lines) - tail),
                                         len(lines))})
    out = [lines[n] for n in keep]
    if len(told) > tells:
        out.append(f"(and {len(told) - tells} more lines like these)")
    return "\n".join(out)
