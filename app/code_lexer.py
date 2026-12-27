"""Syntax colours for the diff viewer: one line of code in, coloured spans out.

A small table-driven lexer instead of a dependency: a diff needs comments,
strings, keywords, numbers and calls told apart, not a parse. `lex` takes the
state the line before it left (inside a block comment, a triple-quoted
string, a `<script>`), so a diff hunk is lexed top to bottom, once per side.

A hunk starts anywhere in a file, maybe inside a docstring or a script tag.
`start_state` guesses that from the hunk's own lines: the first delimiter
that reads as a closing one means the hunk began inside.

Qt-free. A span is (start, end, kind); the kinds are the constants below and
the viewer picks their colours.
"""

from __future__ import annotations

import os
import re

KEYWORD, STRING, COMMENT, NUMBER, CALL, NAME = (
    "keyword", "string", "comment", "number", "call", "name")

_DQ = r'"(?:\\.|[^"\\])*"'
_SQ = r"'(?:\\.|[^'\\])*'"
_NUM = r"\b(?:0[xXbBoO][\da-fA-F_]+|\d[\d_]*(?:\.\d+)?(?:[eE][+-]?\d+)?)\w*"
# a regex literal, only where a value can start: elsewhere "/" divides
_JS_REGEX = (r"(?<=[(=,:\[!&|?{};])\s*/(?![/*])"
             r"(?:\\.|\[(?:\\.|[^\]\\])*\]|[^/\\\[])+/[a-z]*")


class _Lang:
    """`line`: regexes of comments that run to the line's end. `blocks`:
    (open, close, kind) that may span lines. `names`: a regex coloured as a
    property or key."""

    def __init__(self, keywords="", line=(), blocks=(), strings=(_DQ, _SQ),
                 names="", word=r"[A-Za-z_]\w*", ignore_case=False,
                 calls=True, literal=""):
        self.ignore_case = ignore_case
        words = keywords.split()
        self.keywords = frozenset(w.lower() for w in words) \
            if ignore_case else frozenset(words)
        self.blocks = blocks
        self.calls = calls
        parts = []
        # blocks first: a triple quote is not an empty string and a quote,
        # and Lua's --[[ is not a line comment
        for i, (start, _end, _kind) in enumerate(blocks):
            parts.append(f"(?P<b{i}>{re.escape(start)})")
        if line:
            parts.append(f"(?P<comment>{'|'.join(line)})")
        if names:
            parts.append(f"(?P<name>{names})")
        if literal:
            parts.append(f"(?P<literal>{literal})")
        if strings:
            parts.append(f"(?P<string>{'|'.join(strings)})")
        parts.append(f"(?P<number>{_NUM})")
        parts.append(f"(?P<word>{word})")
        self.rx = re.compile("|".join(parts),
                             re.IGNORECASE if ignore_case else 0)

    def lex(self, text: str, state, pos: int = 0, end: int | None = None):
        """(spans, state) of text[pos:end]. `state`: None, or the index of
        the block the line starts inside."""
        end = len(text) if end is None else end
        out = []
        if state is not None:
            pos, state = self._block(text, pos, pos, end, state, out)
        while pos < end:
            m = self.rx.search(text, pos, end)
            if m is None:
                break
            kind = m.lastgroup
            s, e = m.span()
            if e == s:
                pos = e + 1
                continue
            pos = e
            if kind == "word":
                w = m.group()
                if (w.lower() if self.ignore_case else w) in self.keywords:
                    out.append((s, e, KEYWORD))
                elif self.calls and text[e:e + 1] == "(":
                    out.append((s, e, CALL))
            elif kind == "literal":
                out.append((s, e, STRING))
            elif kind in ("comment", "string", "number", "name"):
                out.append((s, e, kind))
            else:
                pos, state = self._block(text, s, e, end, int(kind[1:]), out)
        return out, state

    def _block(self, text, start, inner, end, index, out):
        _open, close, kind = self.blocks[index]
        at = inner
        while True:
            at = text.find(close, at, end)
            if at < 0:
                if end > start:
                    out.append((start, end, kind))
                return end, index
            back = at - 1
            while kind == STRING and back >= inner and text[back] == "\\":
                back -= 1
            if (at - 1 - back) % 2 == 0:
                break
            at += 1
        out.append((start, at + len(close), kind))
        return at + len(close), None

    def start_state(self, lines):
        """The block a hunk with these lines most likely began inside."""
        for text in lines:
            hits = []
            for i, (start, close, _kind) in enumerate(self.blocks):
                a, b = text.find(start), text.find(close)
                if a < 0 and b < 0:
                    continue
                if start != close:
                    hits.append((min(x for x in (a, b) if x >= 0), i,
                                 b >= 0 and (a < 0 or b < a)))
                elif len(start) > 1 and text.count(start) % 2:
                    # the same mark opens and closes (""", ```): alone on
                    # its line, or with text right before it, it closes
                    head = text[:a].rstrip()
                    rest = text[a + len(start):].strip()
                    closing = (not rest if not head else
                               head[-1] not in "=([{,:+rRbBfFuU")
                    hits.append((a, i, closing))
                else:
                    hits.append((a, i, False))
            if hits:
                _at, i, closing = min(hits)
                return i if closing else None
        return None


_C_BLOCK = (("/*", "*/", COMMENT),)
_JS = _Lang(
    "as async await break case catch class const continue debugger default "
    "delete do else enum export extends false finally for from function get "
    "if implements import in instanceof interface let new null of private "
    "protected public readonly return set static super switch this throw "
    "true try type typeof undefined var void while with yield",
    line=(r"//.*",), blocks=_C_BLOCK + (("`", "`", STRING),),
    literal=_JS_REGEX, word=r"[A-Za-z_$][\w$]*")
_CSS = _Lang("important", blocks=_C_BLOCK, calls=True,
             names=r"(?<![\w-])--?[\w-]+(?=\s*:)|[\w-]+(?=\s*:\s)|@[\w-]+",
             literal=r"#[0-9a-fA-F]{3,8}\b", word=r"[A-Za-z_][\w-]*")
_PY = _Lang(
    "and as assert async await break case class continue def del elif else "
    "except finally for from global if import in is lambda match nonlocal "
    "not or pass raise return try while with yield True False None self cls",
    line=(r"#.*",),
    blocks=(('"""', '"""', STRING), ("'''", "'''", STRING)),
    names=r"(?<![\w)\]])@[\w.]+")
_C_WORDS = (
    "auto bool break case catch char class const constexpr continue default "
    "delete do double else enum explicit extern false final float for friend "
    "goto if inline int long mutable namespace new noexcept nullptr operator "
    "override private protected public register return short signed sizeof "
    "static struct switch template this throw true try typedef typename "
    "union unsigned using virtual void volatile while NULL "
    # Java, C#, Kotlin, Swift, Go
    "abstract as async await base boolean byte chan companion data decimal "
    "defer extends extension fallthrough finally foreach fun func go guard "
    "implements import in init instanceof interface internal is let lock map "
    "nil null object out package params protocol range readonly ref sealed "
    "select self string super synchronized throws transient type typeof val "
    "var when where yield")
_C = _Lang(_C_WORDS, line=(r"//.*",), blocks=_C_BLOCK,
           names=r"^\s*#\s*\w+|(?<!\w)@\w+")
_GO = _Lang(_C_WORDS, line=(r"//.*",),
            blocks=_C_BLOCK + (("`", "`", STRING),))
_RUST = _Lang(
    "as async await break const continue crate dyn else enum extern false fn "
    "for if impl in let loop match mod move mut pub ref return self Self "
    "static struct super trait true type unsafe use where while",
    line=(r"//.*",), blocks=_C_BLOCK, strings=(_DQ, r"'(?:\\.|[^'\\])'"),
    names=r"#!?\[[^\]]*\]")
_PHP = _Lang(
    _C_WORDS + " echo function elseif endif endforeach require require_once "
    "include use isset unset array global", line=(r"//.*", r"#(?!\[).*"),
    blocks=_C_BLOCK, names=r"\$\w+")
_SHELL = _Lang(
    "case do done elif else esac export fi for function if in local return "
    "set shift then unset until while echo exit source readonly",
    line=(r"(?<![\w$&{])#.*",), names=r"\$\{?\w+\}?", calls=False,
    word=r"[A-Za-z_][\w-]*")
_POWERSHELL = _Lang(
    "begin break catch class continue do else elseif end exit filter finally "
    "for foreach function if in param process return switch throw trap try "
    "until using while", line=(r"#.*",), blocks=(("<#", "#>", COMMENT),),
    strings=(r'"(?:`.|[^"`])*"', r"'[^']*'"),
    names=r"\$[\w:]+|(?<=\s)-[A-Za-z]+", word=r"[A-Za-z_][\w-]*",
    ignore_case=True, calls=False)
_BATCH = _Lang(
    "call do echo else endlocal errorlevel exist exit for goto if in not off "
    "on pause set setlocal shift start", line=(r"^\s*@?rem\b.*", r"^\s*::.*"),
    strings=(_DQ,), names=r"%~?\w+%?|^\s*:\w+", ignore_case=True,
    calls=False)
_SQL = _Lang(
    "add all alter and as asc begin between by case check column commit "
    "constraint create cross database default delete desc distinct drop else "
    "end exists false foreign from full function grant group having if in "
    "index inner insert into is join key left like limit not null offset on "
    "or order outer primary references returning right rollback select set "
    "table then trigger true union unique update using values view when "
    "where with", line=(r"--.*",), blocks=_C_BLOCK, ignore_case=True)
_RUBY = _Lang(
    "alias and begin break case class def do else elsif end ensure false for "
    "if in module next nil not or redo rescue retry return self super then "
    "true undef unless until when while yield require",
    line=(r"#.*",), names=r"(?<![:\w]):\w+|@{1,2}\w+")
_LUA = _Lang(
    "and break do else elseif end false for function goto if in local nil "
    "not or repeat return then true until while",
    blocks=(("--[[", "]]", COMMENT), ("[[", "]]", STRING)),
    line=(r"--.*",))
_JSON = _Lang("true false null", names=_DQ + r"(?=\s*:)", line=(r"//.*",),
              strings=(_DQ,), calls=False)
_YAML = _Lang("true false null yes no on off", line=(r"(?:^|(?<=\s))#.*",),
              names=r"^\s*(?:- +)*[\w./-]+(?=\s*:(?:\s|$))", calls=False)
_TOML = _Lang("true false", line=(r"(?:^|(?<=\s))[#;].*",),
              names=r"^\s*\[.*?\]+|^\s*[\w.-]+(?=\s*=)", calls=False)


class _Markdown:
    _rx = re.compile(r"(?P<string>`[^`]+`)|(?P<call>\[[^\]]*\]\([^)]*\))"
                     r"|(?P<keyword>\*\*[^*]+\*\*)")
    _mark = re.compile(r"\s*(?:[-*+]|\d+[.)]|>+)\s")

    def lex(self, text, state):
        if text.lstrip().startswith("```"):
            return [(0, len(text), COMMENT)], None if state else "fence"
        if state:
            return [(0, len(text), STRING)] if text else [], state
        if re.match(r"#{1,6}\s", text):
            return [(0, len(text), KEYWORD)], None
        out = []
        m = self._mark.match(text)
        if m:
            out.append((0, m.end(), NUMBER))
        for m in self._rx.finditer(text, m.end() if m else 0):
            out.append((*m.span(), m.lastgroup))
        return out, None

    def start_state(self, lines):
        return None


class _Html:
    """Markup with the script and style inside it. State: (mode, inner),
    mode "text", "comment", "tag:<name>", "script" or "style"."""

    _tag = re.compile(r"<!--|</?[A-Za-z][\w:-]*|<![A-Za-z]+")
    _attr = re.compile(r"(?P<end>/?>)|(?P<string>" + _DQ + "|" + _SQ +
                       r")|(?P<name>[\w:@.-]+)")
    _edge = re.compile(r"<(/?)(script|style)\b", re.IGNORECASE)
    _js = re.compile(r"[;{}(,]\s*$|^\s*//|=>|\b(?:const|let|var|function|"
                     r"return|if|else)\b")
    _css = re.compile(r"^\s*[\w-]+\s*:\s*[^;{]+;|^\s*[.#:*\w][^;=]*\{\s*$")

    def lex(self, text, state):
        mode, inner = state or ("text", None)
        out, pos, n = [], 0, len(text)
        while True:
            if mode in ("script", "style"):
                m = re.compile(rf"</{mode}\b", re.I).search(text, pos)
                stop = m.start() if m else n
                lang = _JS if mode == "script" else _CSS
                spans, inner = lang.lex(text, inner, pos, stop)
                out += spans
                if m is None:
                    return out, (mode, inner)
                mode, inner, pos = "text", None, stop
            elif mode == "comment":
                at = text.find("-->", pos)
                stop = n if at < 0 else at + 3
                if stop > pos:
                    out.append((pos, stop, COMMENT))
                if at < 0:
                    return out, (mode, None)
                mode, pos = "text", stop
            elif mode.startswith("tag:"):
                m = self._attr.search(text, pos)
                if m is None:
                    return out, (mode, None)
                pos = m.end()
                if m.lastgroup == "end":
                    out.append((*m.span(), KEYWORD))
                    name = mode[4:]
                    mode = name if name in ("script", "style") \
                        and m.group() == ">" else "text"
                else:
                    out.append((*m.span(), m.lastgroup))
            else:
                m = self._tag.search(text, pos)
                if m is None:
                    return out, None
                pos = m.end()
                if m.group() == "<!--":
                    mode, pos = "comment", m.start()
                else:
                    out.append((*m.span(), KEYWORD))
                    mode = "tag:" + m.group()[1:].lower()

    def start_state(self, lines):
        for text in lines:
            m = self._edge.search(text)
            if m:
                return (m.group(2).lower(), None) if m.group(1) else None
        tags = sum(1 for t in lines if t.lstrip().startswith("<"))
        js = sum(1 for t in lines if self._js.search(t))
        css = sum(1 for t in lines if self._css.search(t))
        if max(js, css) <= tags:
            return None
        if css >= js:
            return "style", _CSS.start_state(lines)
        return "script", _JS.start_state(lines)


_MD, _HTML = _Markdown(), _Html()
_BY_EXT = {}
for _lang, _exts in (
        (_PY, "py pyw pyi"), (_JS, "js jsx mjs cjs ts tsx mts cts"),
        (_CSS, "css scss less"), (_HTML, "html htm xml svg vue svelte xaml "
                                         "csproj qrc ui"),
        (_C, "c h cc cpp cxx hpp hh cs java kt kts swift dart m mm scala "
             "glsl hlsl frag vert proto gradle groovy"),
        (_GO, "go"), (_RUST, "rs"), (_PHP, "php"),
        (_SHELL, "sh bash zsh fish mk dockerfile makefile"),
        (_POWERSHELL, "ps1 psm1 psd1"), (_BATCH, "bat cmd"), (_SQL, "sql"),
        (_RUBY, "rb rake gemspec"), (_LUA, "lua"),
        (_JSON, "json jsonc json5 webmanifest"), (_YAML, "yaml yml"),
        (_TOML, "toml ini cfg conf editorconfig gitconfig env properties"),
        (_MD, "md markdown mdx")):
    for _ext in _exts.split():
        _BY_EXT[_ext] = _lang


def language(path: str):
    """The lexer for a file, by its name, or None for plain text."""
    name = os.path.basename(path).lower()
    return _BY_EXT.get(name.rsplit(".", 1)[-1])
