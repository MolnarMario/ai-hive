"""The Hive Plan file: a Markdown plan one or more agents wrote with the user,
read into typed records.

    parse(data) -> ParseResult      a Plan, or errors that each name a line

WHAT A PLAN IS. Stages run in document order, the tasks of one stage side by
side, each by its own agent. The format (plan_contracts.EXAMPLE_PLAN is a
whole file):

    # Title
    ## Plan                 format, state, target, parallel, shipping,
                            on-blocker
    ## Goal                 text
    ## Decisions            text
    ## Open questions       None, or one item per question
    ## Needs from the user  None, or - [x] / - [ ] lines
    ## Profiles             - name: provider / model / effort
    ## Integrator           agent, reviewers
    ## Stage N - Name       pass, then optional text
    ### Task some-id        agent, reviewers, owns, accept, verify, a blank
                            line, then the task's text

Every section and field above is required, in a draft too: silence is never
an answer. The `##` sections may come in any order, except that stages count
up from 1. Headings of level 4 and deeper are text, as are `###` headings in
Goal and Decisions. Nothing inside a ``` or ~~~ fence is ever structure.

FIELDS are `- key: value` lines right under their heading. A long value goes
on in indented lines. In a stage or task a blank line ends them, and what
follows is text, where a bullet like "- Label: Search" is only a bullet. A
line there that names one of the section's OWN fields is an error, so a
`reviewers` line below the blank line is never quietly ignored.

A DRAFT (`state: draft`) may have open questions and unchecked needs. It
parses, so it can be previewed, but `unresolved()` is not empty and it can
never start. In a final plan either one is an error.

MODELS. The parser checks a profile's shape and its provider, never whether
this PC has the model: that is preflight's job, from what was observed.
`default` as model or effort leaves it to the CLI (Gemini's effort is part
of its model name). A reviewer has to name both, since a review never picks
its own model (app/reviewers.py).

THE TEXT IS DATA. It ends up typed into terminals, so a control character is
an error: an escape sequence in an imported file could end the paste and
press keys. Nothing here runs, opens or fetches anything a plan names.

A plan is saved as its own Markdown (`Plan.source`) and read back with
parse(). `Plan.revision` is that text's hash: an approval is for one revision.

Qt-free.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field, replace

from .providers import AI_PROVIDER_KEYS
from .reviewers import MAX_REVIEWERS

FORMAT = 1
DRAFT = "draft"
FINAL = "final"
STATES = (DRAFT, FINAL)
PER_STAGE = "per-stage"         # the one way to ship: a merge per stage
PAUSE = "pause"                 # the one answer to a blocker
DEFAULT = "default"             # a profile's "leave it to the CLI"

MAX_BYTES = 1_000_000
MAX_PARALLEL = 20
SLUG_MAX = 40

PLAN_FIELDS = ("format", "state", "target", "parallel", "shipping",
               "on-blocker")
INTEGRATOR_FIELDS = ("agent", "reviewers")
STAGE_FIELDS = ("pass",)
TASK_FIELDS = ("agent", "reviewers", "owns", "accept", "verify")

# what went wrong, for code that has to tell errors apart. The message is
# for the user and may be reworded.
E_ENCODING = "encoding"         # not UTF-8, a control character, too big
E_VERSION = "version"           # a format this build doesn't read
E_STRUCTURE = "structure"       # headings, stray text, an open fence
E_MISSING = "missing"           # a section, field or value that must be there
E_UNKNOWN = "unknown"           # a section or field that isn't in the format
E_DUPLICATE = "duplicate"
E_VALUE = "value"               # a value the field doesn't take
E_REFERENCE = "reference"       # a profile that isn't defined
E_UNRESOLVED = "unresolved"     # a final plan with open items


# ------------------------------------------------------------ records ---

@dataclass(frozen=True)
class PlanError:
    line: int                   # 1-based, in the file as given
    code: str
    message: str

    def __str__(self) -> str:
        return f"Line {self.line}: {self.message}"


@dataclass(frozen=True)
class Profile:
    """A provider, model and effort under a name. "" is the CLI's own."""
    name: str
    provider: str               # a providers.AI_PROVIDER_KEYS key
    model: str
    effort: str
    line: int = field(default=0, compare=False)

    def reviewer(self) -> dict:
        """As app/reviewers.py takes it. That module swaps what it doesn't
        know for a default, so check `reviewers.clean([r]) == [r]` before
        using one: a reviewer is never replaced quietly."""
        return {"provider": self.provider, "model": self.model,
                "effort": self.effort}


@dataclass(frozen=True)
class OpenItem:
    """One open question."""
    text: str
    line: int = field(default=0, compare=False)


@dataclass(frozen=True)
class Need:
    """Something the user has to have ready."""
    text: str
    done: bool
    line: int = field(default=0, compare=False)


@dataclass(frozen=True)
class _Fielded:
    line: int = field(default=0, compare=False, kw_only=True)
    # field name -> (first, last) line of it in Plan.source
    spans: dict = field(default_factory=dict, compare=False, repr=False,
                        kw_only=True)

    def line_of(self, name: str) -> int:
        """Where the field is, for a message; the heading without one."""
        return self.spans.get(name, (self.line,))[0]


@dataclass(frozen=True)
class Integrator(_Fielded):
    agent: str                  # a profile name
    reviewers: tuple            # profile names, in order


@dataclass(frozen=True)
class Task(_Fielded):
    id: str
    agent: str                  # a profile name
    reviewers: tuple            # profile names, in order, never empty
    owns: str
    accept: str
    verify: str
    text: str


@dataclass(frozen=True)
class Stage(_Fielded):
    number: int                 # 1-based
    name: str
    passes: str                 # the `pass` field
    tasks: tuple
    text: str = ""


@dataclass(frozen=True)
class Plan(_Fielded):
    title: str
    state: str
    target: str                 # the branch every stage merges into
    parallel: int               # agents working at once
    shipping: str
    on_blocker: str
    goal: str
    decisions: str
    open_items: tuple
    needs: tuple
    profiles: tuple
    integrator: Integrator
    stages: tuple
    # the whole file, as LF text without a BOM
    source: str = field(repr=False)

    @property
    def revision(self) -> str:
        return hashlib.sha256(self.source.encode("utf-8")).hexdigest()

    @property
    def tasks(self) -> tuple:
        """Every task in document order."""
        return tuple(t for s in self.stages for t in s.tasks)

    def task(self, task_id: str) -> Task | None:
        return next((t for t in self.tasks if t.id == task_id), None)

    def stage_of(self, task_id: str) -> Stage | None:
        return next((s for s in self.stages
                     if any(t.id == task_id for t in s.tasks)), None)

    def profile(self, name: str) -> Profile | None:
        return next((p for p in self.profiles if p.name == name), None)

    def reviewer_list(self, names) -> list:
        """Profile names as app/reviewers.py's list (Profile.reviewer)."""
        return [self.profile(n).reviewer() for n in names]

    def unresolved(self) -> tuple:
        """The open questions and unchecked needs, in document order."""
        items = [*self.open_items, *(n for n in self.needs if not n.done)]
        return tuple(sorted(items, key=lambda i: i.line))


@dataclass(frozen=True)
class ParseResult:
    """`plan` is None exactly when there are errors."""
    plan: Plan | None = None
    errors: tuple = ()          # PlanError, by line


# ------------------------------------------------------------- reading ---

_HEADING = re.compile(r" {0,3}(#{1,3})(?:[ \t](.*))?")
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
_FIELD = re.compile(r"-[ \t]+([^\s:][^:]*):(?:[ \t]+(.*))?")
_ITEM = re.compile(r" {0,3}(?:[-*+]|\d{1,9}[.)])[ \t]+(.*)")
_NEED = re.compile(r"[-*+][ \t]+\[([ xX])\][ \t]+(.*)")
_STAGE = re.compile(r"stage[ \t]+([0-9]{1,4})[ \t]+-[ \t]+(.+)", re.I)
_TASK = re.compile(r"task[ \t]+(.+)", re.I)
_SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_NONE = re.compile(r"(?:[-*+][ \t]+)?none\.?", re.I)
# a model name is one argument of a launch: never an option, never quoting
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._:/()\[\]-]{0,79}")
_EFFORT = re.compile(r"[a-z][a-z0-9-]{0,19}")
_BRANCH = re.compile(r"\w[\w./+@=,-]{0,199}")
# C0 and C1 controls but tab and newline, and the marks that make text read
# in another order than it is
_CONTROL = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f"
                      "\u202a-\u202e\u2066-\u2069]")

_SECTIONS = {"plan": "Plan", "goal": "Goal", "decisions": "Decisions",
             "open questions": "Open questions",
             "needs from the user": "Needs from the user",
             "profiles": "Profiles", "integrator": "Integrator"}
_PROSE = ("goal", "decisions")


@dataclass
class _Line:
    no: int
    text: str
    fenced: bool

    @property
    def blank(self) -> bool:
        return not self.fenced and not self.text.strip()


@dataclass
class _Section:
    kind: str                   # a _SECTIONS key, "stage", "task" or ""
    name: str
    line: int
    number: int = 0
    lines: list = field(default_factory=list)
    tasks: list = field(default_factory=list)


@dataclass
class _Value:
    text: str
    first: int
    last: int


class _Errors(list):
    def add(self, line: int, code: str, message: str) -> None:
        self.append(PlanError(line, code, message))


def parse(data: bytes | str) -> ParseResult:
    """Read a plan file. Every error found is reported, not only the first,
    except for a format this build doesn't know: nothing else in such a file
    can be judged."""
    errors = _Errors()
    source = _decode(data, errors)
    if source is None:
        return ParseResult(errors=tuple(errors))
    title, title_line, sections = _split(source, errors)
    plan = _build(source, title, title_line, sections, errors)
    version = [e for e in errors if e.code == E_VERSION]
    if errors:
        return ParseResult(errors=tuple(
            sorted(version or dict.fromkeys(errors), key=lambda e: e.line)))
    return ParseResult(plan)


def _decode(data, errors: _Errors) -> str | None:
    raw = data.encode("utf-8", "surrogatepass") if isinstance(data, str) \
        else bytes(data)
    if len(raw) > MAX_BYTES:
        errors.add(1, E_ENCODING, "The file is too big for a plan (over "
                                  f"{MAX_BYTES // 1_000_000} MB).")
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as e:
        before = raw[:e.start].replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        errors.add(before.count(b"\n") + 1, E_ENCODING,
                   "This is not UTF-8 text. Save the file as UTF-8.")
        return None
    text = text.removeprefix("\ufeff")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    for no, line in enumerate(text.split("\n"), 1):
        m = _CONTROL.search(line)
        if m:
            errors.add(no, E_ENCODING, "There is an invisible control "
                       f"character here (U+{ord(m[0]):04X}). Remove it.")
    return None if errors else text


def _split(source: str, errors: _Errors) -> tuple:
    """(title, its line, sections). Headings inside a fence are text."""
    title, title_line = "", 0
    sections, stage, cur = [], None, None
    fence, fence_line, stray = "", 0, False
    for no, text in enumerate(source.split("\n"), 1):
        m = _FENCE.fullmatch(text)
        if fence:
            fenced = True
            if (m and m[1][0] == fence[0] and len(m[1]) >= len(fence)
                    and not m[2].strip()):
                fence = ""
        else:
            fenced = bool(m) and not (m[1][0] == "`" and "`" in m[2])
            if fenced:
                fence, fence_line = m[1], no
        head = None if fenced else _HEADING.fullmatch(text)
        level = len(head[1]) if head else 0
        name = _heading_text(head[2] or "") if head else ""
        if level == 3 and cur and cur.kind in _PROSE \
                and not _TASK.fullmatch(name):
            level = 0
        if level == 0:
            if cur is not None:
                cur.lines.append(_Line(no, text, fenced))
            elif text.strip() and not stray:
                stray = True
                errors.add(no, E_STRUCTURE, "This text is in no section. "
                           "Move it under a ## heading, such as ## Goal.")
        elif level == 1:
            if title_line:
                errors.add(no, E_STRUCTURE, "A plan has one # title, and "
                           f"line {title_line} has it already.")
                continue
            title, title_line = name, no
            if not name:
                errors.add(no, E_MISSING, "The title is empty.")
        elif level == 2:
            cur = _section(name, no, sections, errors)
            stage = cur if cur.kind == "stage" else None
        else:
            cur = _task_section(name, no, stage, errors)
    if fence:
        errors.add(fence_line, E_STRUCTURE, "This code fence is never "
                   "closed, so everything below it reads as code.")
    if not title_line:
        errors.add(1, E_MISSING, "The plan needs a title: a line like "
                                 "\"# Workspace search\".")
    return title, title_line, sections


def _heading_text(text: str) -> str:
    """Without the #s Markdown lets a heading end in ("## Goal ##")."""
    text = text.strip()
    cut = text.rstrip("#")
    return cut.rstrip() if not cut or cut[-1] in " \t" else text


def _section(name: str, no: int, sections: list, errors: _Errors):
    key = " ".join(name.lower().split())
    if key.split(" ")[0] == "stage":
        number = sum(s.kind == "stage" for s in sections) + 1
        m = _STAGE.fullmatch(name)
        if not m:
            errors.add(no, E_STRUCTURE, "Write a stage heading as "
                       f"\"## Stage {number} - Name\", with a plain hyphen.")
        elif int(m[1]) != number:
            errors.add(no, E_STRUCTURE, f"This is stage {number} in the "
                       f"file, but its heading says {int(m[1])}. Stages run "
                       "in the order they are written.")
        out = _Section("stage", m[2] if m else name, no, number)
    elif key in _SECTIONS:
        first = next((s for s in sections if s.kind == key), None)
        if first:
            errors.add(no, E_DUPLICATE, f"The section {_SECTIONS[key]} is "
                       f"already on line {first.line}.")
            return _Section("", name, no)
        out = _Section(key, _SECTIONS[key], no)
    else:
        errors.add(no, E_UNKNOWN, f"A plan has no section \"{name}\". It has "
                   f"{', '.join(_SECTIONS.values())} and the stages.")
        return _Section("", name, no)
    sections.append(out)
    return out


def _task_section(name: str, no: int, stage, errors: _Errors):
    m = _TASK.fullmatch(name)
    if not m:
        errors.add(no, E_STRUCTURE, "Only a task gets a ### heading here, "
                   "like \"### Task search-api\". Use #### inside its text.")
        return _Section("", name, no)
    out = _Section("task", m[1], no)
    if stage is None:
        errors.add(no, E_STRUCTURE, f"The task {m[1]} is not under a stage.")
    else:
        stage.tasks.append(out)
    return out


def _fields(sec: _Section, known, errors: _Errors, only: bool = True) -> tuple:
    """({name: _Value}, the text below as lines). `known` None takes any
    name (Profiles). With `only` the section is nothing but fields."""
    got: dict = {}
    last = None
    rest = len(sec.lines)
    where = (f"The task {sec.name}" if sec.kind == "task" else
             f"Stage {sec.number}" if sec.kind == "stage" else sec.name)
    for i, ln in enumerate(sec.lines):
        if ln.blank:
            if got and not only:
                rest = i
                break
            last = None
            continue
        m = None if ln.fenced else _FIELD.fullmatch(ln.text.rstrip())
        if m:
            name = m[1].rstrip()
            key = name if known is None else name.lower()
            last = _Value((m[2] or "").strip(), ln.no, ln.no)
            if known is not None and key not in known:
                errors.add(ln.no, E_UNKNOWN, f"{where} has no field "
                           f"\"{name}\". It has {', '.join(known)}.")
            elif key in got:
                errors.add(ln.no, E_DUPLICATE, f"\"{key}\" is already on "
                           f"line {got[key].first}.")
            else:
                got[key] = last
        elif last and not ln.fenced and ln.text[:1] in " \t":
            last.text = f"{last.text} {ln.text.strip()}".strip()
            last.last = ln.no
        elif only:
            errors.add(ln.no, E_STRUCTURE, f"{sec.name} takes only "
                       "\"- name: value\" lines.")
            break
        else:
            if got:
                errors.add(ln.no, E_STRUCTURE, "Leave a blank line above "
                           "this text, or indent it to continue the field.")
            rest = i
            break
    body = sec.lines[rest:]
    for ln in body:
        m = None if ln.fenced else _FIELD.fullmatch(ln.text.rstrip())
        if m and m[1].rstrip() in (known or ()):
            errors.add(ln.no, E_STRUCTURE, f"The field \"{m[1]}\" belongs in "
                       "the list right under the heading, with no blank "
                       "line in between.")
    for key in known or ():
        if key not in got:
            errors.add(sec.line, E_MISSING,
                       f"{where} needs the field \"{key}\".")
    for key, value in got.items():
        if not value.text:
            errors.add(value.first, E_MISSING, f"\"{key}\" has no value.")
    return got, body


def _text(lines: list) -> str:
    out = [ln.text for ln in lines]
    while out and not out[0].strip():
        out.pop(0)
    return "\n".join(out).rstrip()


def _items(sec: _Section) -> tuple:
    """The open questions: one per bullet or paragraph."""
    if _NONE.fullmatch(_text(sec.lines).strip()):
        return ()
    found: list = []
    for ln in sec.lines:
        m = None if ln.fenced else _ITEM.fullmatch(ln.text)
        if ln.blank:
            found.append(None)
        elif m or not found or (found[-1] is None
                                and ln.text[:1] not in " \t"):
            found.append(OpenItem((m[1] if m else ln.text).strip(), ln.no))
        else:
            while found[-1] is None and len(found) > 1:
                found.pop()
            if found[-1] is None:
                found[-1] = OpenItem(ln.text.strip(), ln.no)
            else:
                found[-1] = replace(found[-1], text=f"{found[-1].text} "
                                                    f"{ln.text.strip()}")
    return tuple(i for i in found if i)


def _needs(sec: _Section, errors: _Errors) -> tuple:
    if _NONE.fullmatch(_text(sec.lines).strip()):
        return ()
    found: list = []
    for ln in sec.lines:
        m = None if ln.fenced else _NEED.fullmatch(ln.text.rstrip())
        if m:
            found.append(Need(m[2].strip(), m[1] != " ", ln.no))
        elif ln.blank:
            continue
        elif found and not ln.fenced and ln.text[:1] in " \t" \
                and not _ITEM.fullmatch(ln.text.strip()):
            found[-1] = replace(found[-1], text=f"{found[-1].text} "
                                                f"{ln.text.strip()}")
        else:
            errors.add(ln.no, E_STRUCTURE, "Write each need as \"- [ ] what "
                       "is needed\", checked with an x once it is there, or "
                       "write None.")
    return tuple(found)


# ------------------------------------------------------------- checking ---

def _build(source: str, title: str, title_line: int, sections: list,
           errors: _Errors) -> Plan | None:
    by_kind = {s.kind: s for s in sections if s.kind != "stage"}
    end = source.rstrip("\n").count("\n") + 1
    for key, name in _SECTIONS.items():
        if key not in by_kind:
            errors.add(end, E_MISSING, f"The section ## {name} is missing.")

    def sec(key):
        return by_kind.get(key) or _Section(key, _SECTIONS[key], 0)

    def fields(key, known):
        return _fields(by_kind[key], known, errors)[0] if key in by_kind \
            else {}

    head = fields("plan", PLAN_FIELDS)
    top = _plan_values(head, errors)
    texts = {}
    for key in _PROSE:
        texts[key] = _text(sec(key).lines)
        if key in by_kind and not texts[key]:
            errors.add(sec(key).line, E_MISSING, f"{_SECTIONS[key]} is empty.")
    opened, needs = _items(sec("open questions")), \
        _needs(sec("needs from the user"), errors)
    for key, found, what in (
            ("open questions", opened, "there is no open question"),
            ("needs from the user", needs, "nothing is needed")):
        if key in by_kind and not found and not _text(sec(key).lines).strip():
            errors.add(sec(key).line, E_MISSING, f"{_SECTIONS[key]} is "
                       f"empty. Write None when {what}.")

    profiles = _profiles(fields("profiles", None), errors)
    if "profiles" in by_kind and not profiles and not sec("profiles").lines:
        errors.add(sec("profiles").line, E_MISSING, "Profiles is empty.")
    named = {p.name: p for p in profiles}
    lead = fields("integrator", INTEGRATOR_FIELDS)
    integrator = Integrator(
        _agent(lead, named, errors), _reviewers(lead, named, errors),
        line=sec("integrator").line, spans=_spans(lead))

    stages, seen = [], {}
    for s in sections:
        if s.kind == "stage":
            stages.append(_stage(s, named, seen, errors))
    if not stages:
        errors.add(end, E_MISSING, "The plan has no stage. Add one as "
                                   "\"## Stage 1 - Name\".")

    if top.get("state") == FINAL:
        for item in opened:
            errors.add(item.line, E_UNRESOLVED, "A final plan can't have an "
                       "open question. Answer it under Decisions and write "
                       "None here, or set state to draft.")
        for need in needs:
            if not need.done:
                errors.add(need.line, E_UNRESOLVED, "A final plan can't wait "
                           "for a need. Check it off once it is there, or "
                           "set state to draft.")
    if errors:
        return None
    return Plan(title=title, state=top["state"], target=top["target"],
                parallel=top["parallel"], shipping=top["shipping"],
                on_blocker=top["on-blocker"], goal=texts["goal"],
                decisions=texts["decisions"], open_items=opened, needs=needs,
                profiles=profiles, integrator=integrator,
                stages=tuple(stages), source=source, line=title_line,
                spans=_spans(head))


def _spans(got: dict) -> dict:
    return {k: (v.first, v.last) for k, v in got.items()}


def _plan_values(head: dict, errors: _Errors) -> dict:
    out = {k: v.text for k, v in head.items()}

    def bad(key, message, code=E_VALUE):
        if out.get(key):
            errors.add(head[key].first, code, message)

    if out.get("format") != str(FORMAT):
        bad("format", f"This plan uses format {out.get('format')}. This "
            f"version of AI Hive reads format {FORMAT}.", E_VERSION)
    for key, takes in (("state", STATES), ("shipping", (PER_STAGE,)),
                       ("on-blocker", (PAUSE,))):
        if out.get(key) not in takes:
            bad(key, f"\"{key}\" takes {' or '.join(takes)}, not "
                     f"\"{out.get(key)}\".")
    target = out.get("target", "")
    if (not _BRANCH.fullmatch(target) or ".." in target or "//" in target
            or "@{" in target or target.endswith(("/", ".", ".lock"))):
        bad("target", f"\"{target}\" is not a branch name.")
    count = out.get("parallel", "")
    if re.fullmatch("[0-9]{1,4}", count) and 1 <= int(count) <= MAX_PARALLEL:
        out["parallel"] = int(count)
    else:
        bad("parallel", f"\"parallel\" takes a number from 1 to "
                        f"{MAX_PARALLEL}, not \"{count}\".")
    return out


def _slug_error(name: str) -> str:
    if len(name) <= SLUG_MAX and _SLUG.fullmatch(name):
        return ""
    return (f"\"{name}\" is not a usable name. Use lowercase letters, digits "
            f"and single hyphens, {SLUG_MAX} at most.")


def _profiles(got: dict, errors: _Errors) -> tuple:
    out = []
    for name, value in got.items():
        problem = _slug_error(name)
        if problem:
            errors.add(value.first, E_VALUE, problem)
        if not value.text:
            continue
        parts = [p.strip() for p in re.split(r"[ \t]+/[ \t]+", value.text)]
        if len(parts) != 3 or not all(parts):
            errors.add(value.first, E_VALUE, f"Write the profile {name} as "
                       "provider / model / effort, with spaces around the "
                       "slashes.")
            continue
        provider, model, effort = parts[0].lower(), parts[1], parts[2].lower()
        if provider not in AI_PROVIDER_KEYS:
            errors.add(value.first, E_VALUE, "AI Hive has no provider "
                       f"\"{parts[0]}\". It has "
                       f"{', '.join(AI_PROVIDER_KEYS)}.")
        if not _MODEL.fullmatch(model):
            errors.add(value.first, E_VALUE, f"\"{model}\" is not a model "
                                             "name.")
        if not _EFFORT.fullmatch(effort):
            errors.add(value.first, E_VALUE, f"\"{parts[2]}\" is not an "
                                             "effort level.")
        # kept even when wrong, so its references don't fail too
        out.append(Profile(name, provider,
                           "" if model.lower() == DEFAULT else model,
                           "" if effort == DEFAULT else effort, value.first))
    return tuple(out)


def _known(name: str, line: int, named: dict, errors: _Errors) -> bool:
    if name in named:
        return True
    have = f"It has {', '.join(named)}." if named else "It has none."
    errors.add(line, E_REFERENCE, f"Profiles has no \"{name}\". {have}")
    return False


def _agent(got: dict, named: dict, errors: _Errors) -> str:
    value = got.get("agent")
    if value is None or not value.text:
        return ""
    _known(value.text, value.first, named, errors)
    return value.text


def _reviewers(got: dict, named: dict, errors: _Errors) -> tuple:
    value = got.get("reviewers")
    if value is None or not value.text:
        return ()
    names, line = [n.strip() for n in value.text.split(",")], value.first
    if not all(names):
        errors.add(line, E_MISSING, "There is a comma with no reviewer "
                                    "next to it.")
    names = [n for n in names if n]
    if len(names) > MAX_REVIEWERS:
        errors.add(line, E_VALUE, f"{len(names)} reviewers are too many. The "
                                  f"most is {MAX_REVIEWERS}.")
    used: dict = {}
    for name in names:
        if not _known(name, line, named, errors):
            continue
        p = named[name]
        same = used.setdefault((p.provider, p.model, p.effort), name)
        if names.count(name) > 1:
            errors.add(line, E_DUPLICATE, f"\"{name}\" is listed twice.")
        elif same != name:
            # app/reviewers.py would run the two as one
            errors.add(line, E_DUPLICATE, f"{same} and {name} are the same "
                       "reviewer: same provider, model and effort.")
        if not (p.model and p.effort):
            errors.add(line, E_VALUE, f"The reviewer {name} has to name its "
                       "model and effort. \"default\" only works for agents.")
    return tuple(names)


def _stage(sec: _Section, named: dict, seen: dict, errors: _Errors) -> Stage:
    got, body = _fields(sec, STAGE_FIELDS, errors, only=False)
    tasks = []
    for t in sec.tasks:
        problem = _slug_error(t.name)
        if problem:
            errors.add(t.line, E_VALUE, problem)
        elif t.name in seen:
            errors.add(t.line, E_DUPLICATE, f"The task {t.name} is already "
                       f"on line {seen[t.name]}. Each task needs its own "
                       "name.")
        seen.setdefault(t.name, t.line)
        f, text = _fields(t, TASK_FIELDS, errors, only=False)
        if not _text(text):
            errors.add(t.line, E_MISSING, f"The task {t.name} has no text. "
                       "Say what to build below its fields.")
        values = {k: f[k].text if k in f else ""
                  for k in ("owns", "accept", "verify")}
        tasks.append(Task(
            id=t.name, agent=_agent(f, named, errors),
            reviewers=_reviewers(f, named, errors), text=_text(text),
            line=t.line, spans=_spans(f), **values))
    if not tasks:
        errors.add(sec.line, E_MISSING, f"Stage {sec.number} has no task.")
    return Stage(number=sec.number, name=sec.name,
                 passes=got["pass"].text if "pass" in got else "",
                 tasks=tuple(tasks), text=_text(body), line=sec.line,
                 spans=_spans(got))


# --------------------------------------------------------- using a plan ---

def with_crew(plan: Plan, picks: dict) -> ParseResult:
    """`plan` with the models the user picked: {task id: (who does it, [who
    reviews it])}, each a {"provider", "model", "effort"}. A new revision."""
    return _recast(plan, [
        (plan.task(task_id), who, reviewers, "build", "review")
        for task_id, (who, reviewers) in picks.items()])


def with_integrator(plan: Plan, who: dict, reviewers) -> ParseResult:
    """`plan` with the integrator and reviewers the workspace has, as
    with_crew takes them. A new revision, not approved."""
    return _recast(plan, [(plan.integrator, who, reviewers, "integrator",
                           "integration-review")])


def _recast(plan: Plan, owners: list) -> ParseResult:
    """Each (Task or Integrator, who, reviewers, two names for new profiles).
    A profile that says the same is used, else one is added."""
    lines = plan.source.split("\n")
    taken = {p.name for p in plan.profiles}
    known = {(p.provider, p.model, p.effort): p.name for p in plan.profiles}
    added: list = []

    def named(row: dict, base: str) -> str:
        key = (row["provider"], row["model"], row["effort"])
        if key not in known:
            name, n = base, 1
            while name in taken:
                n += 1
                name = f"{base}-{n}"
            taken.add(name)
            known[key] = name
            added.append(f"- {name}: " + " / ".join(
                [key[0], key[1] or DEFAULT, key[2] or DEFAULT]))
        return known[key]
    edits = []
    for owner, who, reviewers, agent_base, review_base in owners:
        names = dict.fromkeys(named(r, review_base) for r in reviewers)
        edits += [
            (owner.spans["agent"], [f"- agent: {named(who, agent_base)}"]),
            (owner.spans["reviewers"], [f"- reviewers: {', '.join(names)}"])]
    if added:
        # above the first one: the last may go on in indented lines
        top = min(p.line for p in plan.profiles)
        edits.append(((top, top), [*added, lines[top - 1]]))
    # from the bottom up, so the line numbers above stay right
    for (first, end), new in sorted(edits, reverse=True):
        lines[first - 1:end] = new
    return parse("\n".join(lines))


def assignment(plan: Plan, task_id: str) -> str:
    """The message a task's agent gets: all it needs, as the user approved
    it. The board shows this very text and the runtime types it. It never
    starts with the plan's own words, so no CLI reads it as a command."""
    task, stage = plan.task(task_id), plan.stage_of(task_id)
    if task is None or stage is None:
        raise KeyError(task_id)
    peers = [f"- {t.id}: {t.owns}" for t in stage.tasks if t.id != task_id]
    parts = [
        f"Your assignment is the task {task.id} of the plan \"{plan.title}\", "
        f"stage {stage.number} of {len(plan.stages)} ({stage.name}). Do only "
        "this task, in your own lane, by your normal lane rules. Never start "
        "another task and never ship.",
        "The user approved the decisions below. Don't ask design questions "
        "while you work. If something is missing that would change the "
        "result, or you need a permission or an expense nobody approved, "
        "stop, say what blocks you, and leave the work unflagged.",
        f"## Goal\n{plan.goal}",
        f"## Decisions\n{plan.decisions}",
        f"## Your task: {task.id}\n{task.text}",
        f"You own: {task.owns}\nIt is done when: {task.accept}\n"
        f"Verify it: {task.verify}\nThe whole stage passes when: "
        f"{stage.passes}",
    ]
    if stage.text:
        parts.append(f"About this stage:\n{stage.text}")
    if peers:
        parts.append("Other agents do the rest of this stage at the same "
                     "time. Leave these to them:\n" + "\n".join(peers)
                     + "\nWhere your task needs a change in the same place as "
                     "theirs, make it in your lane. The integrator brings "
                     "both together.")
    return "\n\n".join(parts)


def ship_note(plan: Plan, number: int) -> str:
    """What the integrator has to know to merge a stage: what each task must
    still do once the lanes, which may have changed the same code, are one.
    One line, and "" for a stage of one task that nothing else meets."""
    stage = next((s for s in plan.stages if s.number == number), None)
    if stage is None or len(stage.tasks) < 2:
        return ""

    def line(text):
        return " ".join(text.split()).rstrip(".")
    return (f"They are stage {number} of the plan \"{plan.title}\", built side "
            "by side, so they may have changed the same code. Where they "
            "meet, write a version that does what every task asks for, never "
            "one side alone. In the merged result all of this has to hold: "
            + " ".join(f"{t.id}: {line(t.accept)}." for t in stage.tasks)
            + f" The stage passes when: {line(stage.passes)}.")
