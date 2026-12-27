"""One file's patch, parsed for the diff viewer (widgets/diff_view.py).

`parse_patch` turns the text `git diff` printed for one file into hunks of
numbered lines. A line keeps its raw text (what a copy gives back) and the
text the viewer draws: tabs expanded, control characters made visible, and
cut at SHOWN_CHARS, since a baked data file has lines of a million
characters. Colours and the changed words inside a line are worked out per
hunk or line when they are first drawn, not for the whole diff up front.

Qt-free.
"""

from __future__ import annotations

import difflib
import re

from . import code_lexer

TAB = 4
SHOWN_CHARS = 2000              # of one line; the rest is counted, not drawn
WORD_DIFF_CHARS = 600           # longer lines get no word highlights
WORD_DIFF_MIN_RATIO = 0.35      # less alike than this is a rewritten line
LEX_STATE_LINES = 6000          # a longer hunk is lexed line by line

_HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@ ?(.*)")
_CONTROL = {i: 0x2400 + i for i in range(32) if i != 9}
_CONTROL[127] = 0x2421
_WORDS = re.compile(r"\w+|\s+|[^\w\s]")


def shown_text(raw: str) -> str:
    text = raw if len(raw) <= SHOWN_CHARS else raw[:SHOWN_CHARS]
    if not text.isprintable():
        text = text.expandtabs(TAB).translate(_CONTROL)
    if len(raw) > SHOWN_CHARS:
        text += f" ... ({len(raw) - SHOWN_CHARS:,} more characters)"
    return text


def raw_slice(raw: str, start: int, end: int | None) -> str:
    """The raw text behind columns [start, end) of `shown_text(raw)`.
    `end` None: to the end of the line, with what the cut left out. So is
    an `end` inside the note that stands for what was cut."""
    if end is not None and len(raw) > SHOWN_CHARS \
            and end > len(raw[:SHOWN_CHARS].expandtabs(TAB)):
        end = None
    if "\t" not in raw[:SHOWN_CHARS]:
        return raw[start:end]
    out, col = [], 0
    for ch in raw:
        if end is not None and col >= end:
            break
        width = TAB - col % TAB if ch == "\t" else 1
        if col >= start or col + width > start:
            out.append(ch)
        col += width
    return "".join(out)


class Line:
    """`kind`: " ", "+", "-", or "\\" for git's "No newline" note.
    `mate`: the index in the hunk of the line it replaced or was replaced
    by, None when it has none."""
    __slots__ = ("kind", "old", "new", "raw", "text", "mate")

    def __init__(self, kind, old, new, raw):
        self.kind, self.old, self.new, self.raw = kind, old, new, raw
        self.text = shown_text(raw)
        self.mate = None


class Hunk:
    def __init__(self, header: str, context: str):
        self.header = header            # "@@ -1,2 +3,4 @@"
        self.context = context          # the function git names after it
        self.lines: list = []
        self._spans = None
        self._words: dict = {}

    def pair(self) -> None:
        """Match each run of removed lines with the added run after it."""
        i, lines, n = 0, self.lines, len(self.lines)
        while i < n:
            if lines[i].kind != "-":
                i += 1
                continue
            gone, came = [], []
            while i < n and lines[i].kind in "-\\":
                if lines[i].kind == "-":
                    gone.append(i)
                i += 1
            while i < n and lines[i].kind in "+\\":
                if lines[i].kind == "+":
                    came.append(i)
                i += 1
            for a, b in zip(gone, came):
                lines[a].mate, lines[b].mate = b, a

    def split_rows(self) -> list:
        """(left, right) line indexes for the side by side view, None for
        an empty half."""
        rows, gone, came = [], [], []

        def flush():
            for k in range(max(len(gone), len(came))):
                rows.append((gone[k] if k < len(gone) else None,
                             came[k] if k < len(came) else None))
            gone.clear()
            came.clear()
        side = None
        for i, line in enumerate(self.lines):
            if line.kind == "-":
                if came:
                    flush()
                gone.append(i)
                side = gone
            elif line.kind == "+":
                came.append(i)
                side = came
            elif line.kind == "\\" and side is not None:
                side.append(i)
            else:
                flush()
                side = None
                rows.append((i, i))
        flush()
        return rows

    def spans(self, index: int, lang) -> list:
        """Syntax spans of one line, the hunk lexed once on first use."""
        if lang is None:
            return []
        if self._spans is None:
            self._spans = self._lex(lang)
        got = self._spans[index]
        if got is None:
            got = self._spans[index] = lang.lex(self.lines[index].text,
                                                None)[0]
        return got

    def _lex(self, lang) -> list:
        if len(self.lines) > LEX_STATE_LINES:
            return [None] * len(self.lines)
        out = []
        old = lang.start_state([x.text for x in self.lines if x.kind in " -"])
        new = lang.start_state([x.text for x in self.lines if x.kind in " +"])
        for line in self.lines:
            if line.kind == "\\":
                out.append([])
            elif line.kind == "-":
                spans, old = lang.lex(line.text, old)
                out.append(spans)
            else:
                same = line.kind == " " and old == new
                if line.kind == " " and not same:
                    old = lang.lex(line.text, old)[1]
                spans, new = lang.lex(line.text, new)
                if same:
                    old = new
                out.append(spans)
        return out

    def words(self, index: int) -> list:
        """The [start, end) ranges of a changed line that differ from the
        line it is paired with."""
        got = self._words.get(index)
        if got is None:
            mate = self.lines[index].mate
            if mate is None:
                got = self._words[index] = []
            else:
                a, b = sorted((index, mate))
                self._words[a], self._words[b] = word_diff(
                    self.lines[a].text, self.lines[b].text)
                got = self._words[index]
        return got


def word_diff(old: str, new: str) -> tuple:
    """The ranges that changed in each of two lines. Nothing when they are
    too different for that to say more than the line colour does."""
    if max(len(old), len(new)) > WORD_DIFF_CHARS or old == new:
        return [], []
    a, b = _WORDS.findall(old), _WORDS.findall(new)
    match = difflib.SequenceMatcher(None, a, b, autojunk=False)
    # characters in common, not tokens: every line shares its spaces
    blocks = match.get_matching_blocks()
    common = sum(len(t) for m in blocks for t in a[m.a:m.a + m.size]
                 if not t.isspace())
    total = sum(len(t) for t in a + b if not t.isspace())
    if not total or 2 * common / total < WORD_DIFF_MIN_RATIO:
        return [], []
    out: tuple = ([], [])
    ops = match.get_opcodes()
    for side, toks, lo, hi in ((0, a, 1, 2), (1, b, 3, 4)):
        at = [0]
        for t in toks:
            at.append(at[-1] + len(t))
        text = old if side == 0 else new
        for op in ops:
            s, e = at[op[lo]], at[op[hi]]
            if op[0] == "equal" or s == e:
                continue
            ranges = out[side]
            if ranges and not text[ranges[-1][1]:s].strip():
                ranges[-1] = (ranges[-1][0], e)     # only a space between
            else:
                ranges.append((s, e))
    return out


class FileDiff:
    """A parsed patch. `status`: "A" added, "D" deleted, "R" renamed, "M"
    modified. `note`: why there is no hunk to show, "" when there is."""

    def __init__(self):
        self.status = "M"
        self.hunks: list = []
        self.note = ""
        self.max_line = 0


def patch_status(patch: str, old_path: str = "") -> str:
    """The status alone, from the patch's header."""
    for text in patch[:4000].split("\n", 6)[1:6]:
        if text.startswith("new file"):
            return "A"
        if text.startswith("deleted file"):
            return "D"
        if text.startswith("@@"):
            break
    return "R" if old_path else "M"


def parse_patch(patch: str, old_path: str = "") -> FileDiff:
    out = FileDiff()
    out.status = patch_status(patch, old_path)
    hunk = None
    old = new = left_old = left_new = 0
    header = []
    for text in patch.split("\n"):
        if hunk is not None and (left_old > 0 or left_new > 0):
            kind = text[:1] or " "
            # git's runner strips the output's tail, so the last hunk can
            # miss its blank context lines; an empty line is one of those
            if kind == "+":
                hunk.lines.append(Line("+", None, new, text[1:]))
                new += 1
                left_new -= 1
                continue
            if kind == "-":
                hunk.lines.append(Line("-", old, None, text[1:]))
                old += 1
                left_old -= 1
                continue
            if kind == " ":
                hunk.lines.append(Line(" ", old, new, text[1:]))
                old, new = old + 1, new + 1
                left_old, left_new = left_old - 1, left_new - 1
                continue
        if hunk is not None and text.startswith("\\"):
            hunk.lines.append(Line("\\", None, None, text[2:]))
            continue
        m = _HUNK.match(text)
        if m:
            old, new = int(m[1]), int(m[3])
            left_old = int(m[2]) if m[2] is not None else 1
            left_new = int(m[4]) if m[4] is not None else 1
            out.max_line = max(out.max_line, old + left_old, new + left_new)
            hunk = Hunk(text[:m.start(5)].rstrip(), m[5])
            out.hunks.append(hunk)
        elif hunk is None:
            header.append(text)
    for hunk in out.hunks:
        hunk.pair()
    if not out.hunks:
        out.note = _note(header, out.status)
    return out


def _note(header: list, status: str) -> str:
    text = "\n".join(header)
    if "\nBinary files " in text or "\nGIT binary patch" in text:
        return "Binary file not shown."
    if status == "R":
        return "File renamed without changes."
    if status in "AD":
        return "Empty file."
    if "\nold mode " in text:
        return "Only the file's mode changed."
    return "No text changes to show."
