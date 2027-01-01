"""Search what was said in the agents' conversations, closed agents included.

Read from the transcripts the CLIs already write; nothing is indexed on disk
and nothing leaves the machine. The window is
`app/widgets/conversation_search_window.py`.

WHERE IT LOOKS. Three scopes, each holding the one before it: the selected
agent's conversation (`AGENT`, what the window opens on), every conversation
of its workspace (`WORKSPACE`) and every workspace in AI Hive (`APP`). A
workspace's conversations are the ones its open agents hold, plus every other
one that started in its folder or in a lane of its repository: the closed
agents, and the ones left behind by /clear. That is the same rule as the New
Agent dialog's Conversation picker. A conversation in a folder no workspace
has is never listed.

CLOSEST FIRST. Results come in the order of `_distance`: the selected agent,
what else was said in its lane, the open agents of its workspace, that
workspace's closed conversations, then other workspaces: one on the same
project, one in the same sidebar group, and the rest by how far away they
sit in the sidebar. Conversations are READ in that order too, so the first
results are the closest ones while the far ones are still being read.

WHAT COUNTS AS TEXT. What the user (or AI Hive for them) typed and what the
agent answered. Tool calls, tool output, thinking, sub-agents and the CLIs'
own plumbing are left out: on a real machine they were 633 of 636 MB, and a
hit in a file the agent once printed is not something anyone said. Headless
Codex runs (`codex exec`, which is what every review is) are not
conversations and are skipped by their first line.

COST. The first read of a long history takes seconds, so `search` runs off
the GUI thread and reports as it goes. `transcripts._scan_jsonl` keeps each
file's extracted text (a few MB in all) and continues from where it stopped
when the file has grown, so every later search is a scan of memory.

Qt-free.
"""

from __future__ import annotations

import glob
import json
import os
import re
import urllib.parse
from dataclasses import dataclass, field

from . import lanes, session_sync, transcripts

AGENT, WORKSPACE, APP = "agent", "workspace", "app"

YOU, REPLY = "you", "agent"

PROVIDERS = ("claude", "openai", "gemini", "grok", "muse")

MIN_QUERY = 2       # fewer characters than this match nearly everything
SNIPPET_BEFORE = 40
SNIPPET_AFTER = 220
TITLE_MAX = 120


@dataclass(frozen=True)
class OpenAgent:
    """An agent that has a card, as the GUI thread saw it."""

    id: str
    name: str
    provider: str
    cwd: str
    session_id: str
    lane: dict = field(default_factory=dict)    # AgentSpec.lane

    @property
    def lane_root(self) -> str:
        return self.lane.get("root", "")


@dataclass(frozen=True)
class Place:
    """One workspace. `order` is its row in the sidebar, `group` the sidebar
    group it sits in ("" for none)."""

    ws_id: str
    name: str
    folder: str
    group: str = ""
    order: int = 0
    agents: tuple = ()


@dataclass(frozen=True)
class Conversation:
    provider: str
    session_id: str
    path: str
    mtime: float
    ws_id: str
    ws_name: str
    agent_id: str = ""      # the open agent that holds it, "" when closed
    agent_name: str = ""
    # one that ran in a lane: what reviving that lane needs. Set for an open
    # one too, since its agent can close while the result is on screen and
    # it must then never resume in the main checkout
    lane: lanes.LaneConversation | None = None

    @property
    def is_open(self) -> bool:
        return bool(self.agent_id)


@dataclass(frozen=True)
class Message:
    role: str
    at: float               # epoch, 0.0 when the CLI recorded none
    text: str


@dataclass(frozen=True)
class Hit:
    """One message that matches, with a one-line excerpt around the first
    match in it."""

    index: int              # into Found.messages
    role: str
    at: float
    before: str
    match: str
    after: str


@dataclass(frozen=True)
class Found:
    conversation: Conversation
    title: str
    messages: tuple
    hits: tuple             # newest first


def pattern(query: str):
    """The query as a regex: the whole phrase, any case, and a space stands
    for any run of white space, so a phrase still matches where the text
    wraps. None when it is too short to search for."""
    words = (query or "").split()
    if len("".join(words)) < MIN_QUERY:
        return None
    return re.compile(r"\s+".join(re.escape(w) for w in words),
                      re.IGNORECASE)


# ------------------------------------------------- reading a conversation ---

_TEXT_CACHE: dict = {}      # transcripts._scan_jsonl's, path -> _Scan

_COMMAND_RE = re.compile(r"<command-name>\s*(\S+?)\s*</command-name>")
_COMMAND_ARGS_RE = re.compile(r"<command-args>(.*?)</command-args>", re.S)
# text Codex puts into the conversation in the user's name
_CODEX_PLUMBING = ("<environment_context>", "<user_instructions>",
                   "# AGENTS.md instructions for", "<image name=", "</image>",
                   "<turn_aborted>", "<skill>", "<permissions",
                   "<collaboration_mode>", "<subagent_notification>")


def _claude_text(rec: dict) -> tuple[str, str]:
    """(role, text) of one Claude record, ("", "") for one nobody said."""
    kind = rec.get("type")
    if (kind not in ("user", "assistant") or rec.get("isSidechain")
            or rec.get("isMeta") or rec.get("isCompactSummary")):
        return "", ""
    content = (rec.get("message") or {}).get("content")
    if isinstance(content, list):
        text = "\n".join(
            b["text"] for b in content
            if isinstance(b, dict) and b.get("type") == "text"
            and isinstance(b.get("text"), str))
    else:
        text = content if isinstance(content, str) else ""
    text = text.strip()
    if kind == "assistant":
        return ("", "") if transcripts._is_api_error_record(rec) else (
            REPLY, text)
    if text.startswith("<command-"):
        # a slash command: worth finding for what was typed after it
        name, args = _COMMAND_RE.search(text), _COMMAND_ARGS_RE.search(text)
        args = args.group(1).strip() if args else ""
        return (YOU, f"{name.group(1)} {args}") if name and args else ("", "")
    if text.startswith(transcripts._SYNTHETIC_USER_TAGS
                       + ("[Request interrupted",)):
        return "", ""
    return YOU, text


def _read_claude(records, state):
    messages, title = state
    new = []
    for rec in records:
        if rec.get("type") == "ai-title":
            if isinstance(rec.get("aiTitle"), str):
                title = rec["aiTitle"]
            continue
        role, text = _claude_text(rec)
        if text:
            new.append(Message(role, transcripts._record_epoch(rec), text))
    return messages + tuple(new), title


def _read_codex(records, state):
    messages, title = state
    new = []
    for rec in records:
        payload = rec.get("payload")
        if (rec.get("type") != "response_item" or not isinstance(payload, dict)
                or payload.get("type") != "message"
                or payload.get("role") not in ("user", "assistant")
                or not isinstance(payload.get("content"), list)):
            continue
        parts = [b["text"].strip() for b in payload["content"]
                 if isinstance(b, dict) and isinstance(b.get("text"), str)]
        you = payload["role"] == "user"
        if you:
            parts = [p for p in parts if not p.startswith(_CODEX_PLUMBING)]
        text = "\n".join(p for p in parts if p)
        if text:
            new.append(Message(YOU if you else REPLY,
                               transcripts._record_epoch(rec), text))
    return messages + tuple(new), title


def _read_gemini(records, state):
    messages, title = state
    new = []
    for rec in records:
        text = rec.get("content")
        if not isinstance(text, str):
            continue
        # a GENERIC record is a tool's output, never something Gemini said
        if rec.get("type") == "USER_INPUT":
            role = YOU
            if "<USER_REQUEST>" in text:
                text = text.split("<USER_REQUEST>")[1].split(
                    "</USER_REQUEST>")[0]
        elif rec.get("type") == "PLANNER_RESPONSE":
            role = REPLY
        else:
            continue
        text = text.strip()
        if text:
            new.append(Message(role, _iso(rec.get("created_at")), text))
    return messages + tuple(new), title


def _read_grok(records, state):
    """updates.jsonl, not chat_history.jsonl: it dates every message and
    holds none of the context grok adds in the user's name. A message can
    come in several chunks in a row, which belong together."""
    messages, last = state
    out = list(messages)
    for rec in records:
        update = (rec.get("params") or {}).get("update")
        if not isinstance(update, dict):
            continue
        kind = update.get("sessionUpdate")
        role = {"user_message_chunk": YOU,
                "agent_message_chunk": REPLY}.get(kind)
        content = update.get("content")
        text = content.get("text") if isinstance(content, dict) else None
        if role and isinstance(text, str) and text:
            if last == kind and out:
                out[-1] = Message(role, out[-1].at, out[-1].text + text)
            else:
                at = rec.get("timestamp")
                out.append(Message(role, float(at) if isinstance(
                    at, (int, float)) else 0.0, text))
        last = kind
    return tuple(out), last


def _read_muse(records, state):
    messages, title = state
    new = []
    for rec in records:
        payload = rec.get("payload")
        event = payload.get("event") if isinstance(payload, dict) else None
        if not isinstance(event, dict) or payload.get("kind") != "run":
            continue
        if event.get("kind") == "started":
            role, text = YOU, event.get("prompt")
        elif event.get("kind") == "assistant_message_committed":
            role, text = REPLY, event.get("text")
        else:
            continue
        if isinstance(text, str) and text.strip():
            at = rec.get("recorded_at")     # microseconds
            new.append(Message(role, at / 1e6 if isinstance(
                at, (int, float)) else 0.0, text.strip()))
    return messages + tuple(new), title


# provider -> (what a line must hold to be parsed, the reader). The markers
# keep the tool output, nearly all of every file, away from the JSON parser.
_READERS = {
    "claude": ((b'"type":"text"', b'"role":"user","content":"',
                b'"ai-title"'), _read_claude),
    "openai": ((b'"input_text"', b'"output_text"'), _read_codex),
    "gemini": ((b'"USER_INPUT"', b'"PLANNER_RESPONSE"'), _read_gemini),
    "grok": ((b'"sessionUpdate"',), _read_grok),
    "muse": ((b'"started"', b'"assistant_message_committed"'), _read_muse),
}


def _iso(stamp) -> float:
    return transcripts._record_epoch({"timestamp": stamp})


def read(conv: Conversation) -> tuple | None:
    """(title, messages) of a conversation, None when it can't be read."""
    markers, reader = _READERS[conv.provider]
    state = transcripts._scan_jsonl(conv.path, _TEXT_CACHE, markers, reader,
                                    ((), ""))
    if state is None:
        return None
    messages, title = state
    if conv.provider == "openai":
        title = transcripts.latest_codex_title(conv.session_id)
    elif conv.provider == "gemini":
        title = transcripts.latest_gemini_ai_title("", conv.session_id)
    elif conv.provider == "grok":
        title = _grok_summary(os.path.dirname(conv.path))[1]
    elif conv.provider == "muse":
        title = ""          # muse's own title is the first prompt
    if not title:
        title = next((m.text for m in messages if m.role == YOU), "")
    title = " ".join(title.split())
    if len(title) > TITLE_MAX:
        title = title[:TITLE_MAX - 1].rstrip() + "…"
    return title, messages


# ------------------------------------------------ finding conversations ---

@dataclass(frozen=True)
class _OnDisk:
    """A conversation file and the folder it started in."""

    provider: str
    session_id: str
    path: str
    cwd: str
    branch: str = ""


# rollout path -> (session id, cwd, branch), or None for a headless run.
# Codex writes that first line once, so a path is never read twice.
_CODEX_HEADS: dict = {}


def _codex_head(path: str):
    if path in _CODEX_HEADS:
        return _CODEX_HEADS[path]
    try:
        with open(path, "rb") as fh:
            rec = json.loads(fh.readline())
        payload = rec["payload"]
        meta = payload.get("meta", payload)
        head = (str(meta.get("id") or ""), str(meta.get("cwd") or ""),
                str((meta.get("git") or {}).get("branch") or ""))
        source = meta.get("source")
        if (rec.get("type") != "session_meta" or not head[0] or not head[1]
                or source == "exec" or isinstance(source, dict)):
            head = None     # a review, or a sub-agent of another thread
    except OSError:
        return None
    except (ValueError, KeyError, AttributeError, TypeError):
        return None         # its first line is still being written
    _CODEX_HEADS[path] = head
    return head


def _codex_on_disk():
    for path in glob.iglob(os.path.join(
            glob.escape(transcripts.codex_home()), "sessions", "**",
            "rollout-*.jsonl"), recursive=True):
        head = _codex_head(path)
        if head:
            yield _OnDisk("openai", head[0], path, head[1], head[2])


def _gemini_log(session_id: str) -> str:
    return os.path.join(session_sync.gemini_dir(), "brain", session_id,
                        ".system_generated", "logs", "transcript.jsonl")


def _gemini_on_disk():
    path = os.path.join(session_sync.gemini_dir(), "cache",
                        "conversation_metadata.json")
    try:
        with open(path, encoding="utf-8") as fh:
            rows = json.load(fh).get("conversations")
    except (OSError, ValueError, AttributeError):
        return
    for sid, info in (rows.items() if isinstance(rows, dict) else ()):
        if not session_sync.is_session_id(sid):
            continue
        for uri in session_sync._gemini_uris(info):
            if uri.startswith("file:///"):
                folder = urllib.parse.unquote(uri[8:])
                yield _OnDisk("gemini", sid, _gemini_log(sid),
                              os.path.normpath(folder))


def _grok_summary(folder: str) -> tuple[str, str]:
    """(cwd, title) from a grok session folder's summary.json."""
    data = transcripts._grok_json(os.path.join(folder, "summary.json"))
    if not isinstance(data, dict):
        return "", ""
    info = data.get("info")
    cwd = info.get("cwd") if isinstance(info, dict) else ""
    title = data.get("session_summary") or data.get("generated_title")
    return (cwd if isinstance(cwd, str) else "",
            title if isinstance(title, str) else "")


def _grok_on_disk():
    for path in glob.iglob(os.path.join(
            glob.escape(transcripts.grok_home()), "sessions", "*", "*",
            "updates.jsonl")):
        folder = os.path.dirname(path)
        cwd = _grok_summary(folder)[0]
        if cwd:
            yield _OnDisk("grok", os.path.basename(folder), path, cwd)


def _muse_on_disk():
    for path in glob.iglob(os.path.join(
            glob.escape(transcripts.muse_data_root()), "sessions", "*", "*",
            "*", "*", "session.jsonl")):
        # not _muse_plain_path: it lower-cases, and a lane is revived by name
        cwd = transcripts._muse_head(path)[0].removeprefix("\\\\?\\")
        if cwd:
            yield _OnDisk("muse", os.path.basename(os.path.dirname(path)),
                          path, cwd)


def _claude_on_disk(places, repos):
    """Claude names its folders after the cwd in a way that can't be read
    back, so its conversations are asked for by folder, not listed."""
    for folder in {lanes._norm(p.folder): p.folder for p in places}.values():
        for sid in session_sync.list_transcripts(folder):
            yield _OnDisk("claude", sid,
                          transcripts.transcript_path(folder, sid), folder)
    for repo in {lanes._norm(r): r for r in repos.values() if r}.values():
        for conv in lanes.lane_conversations(repo):
            yield _OnDisk("claude", conv.session_id,
                          transcripts.transcript_path(conv.cwd,
                                                      conv.session_id),
                          conv.cwd, conv.branch)


def _open_path(agent: OpenAgent) -> str:
    """The file of the conversation an open agent holds, "" before its CLI
    has written one. Looked up by id, never through the readers' caches of
    misses: those decide whether a card keeps its pin."""
    sid = agent.session_id
    if not sid or agent.provider not in PROVIDERS:
        return ""
    if agent.provider == "claude":
        path = transcripts.transcript_path(agent.cwd, sid)
        if os.path.isfile(path):
            return path
        # resumed from another folder: claude keeps writing the first file
        where = (transcripts.projects_root(), "*", f"{glob.escape(sid)}.jsonl")
    elif agent.provider == "openai":
        where = (transcripts.codex_home(), "sessions", "**",
                 f"rollout-*-{glob.escape(sid)}.jsonl")
    elif agent.provider == "gemini":
        return _gemini_log(sid) if os.path.isfile(_gemini_log(sid)) else ""
    elif agent.provider == "grok":
        where = (transcripts.grok_home(), "sessions", "*", glob.escape(sid),
                 "updates.jsonl")
    else:
        where = (transcripts.muse_data_root(), "sessions", "*", "*", "*",
                 glob.escape(sid), "session.jsonl")
    found = glob.glob(os.path.join(glob.escape(where[0]), *where[1:]),
                      recursive=True)
    return max(found, key=_mtime, default="")


def _mtime(path: str) -> float:
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def _lane_of(cwd: str, repo: str) -> tuple[str, str]:
    """(lane folder name, path below it) for a cwd in one of `repo`'s lanes,
    ("", "") for any other."""
    if not repo:
        return "", ""
    try:
        rel = os.path.relpath(os.path.normpath(cwd), lanes.lanes_dir_for(repo))
    except ValueError:          # another drive
        return "", ""
    first, _, below = rel.partition(os.sep)
    return ("", "") if first in ("", os.curdir, os.pardir) else (first, below)


def _home_of(cwd: str, places, repos) -> tuple:
    """(place, lane folder name) a conversation that started in `cwd`
    belongs to, (None, "") for none. `places` come closest first. Two
    workspaces in one repository share its lanes folder: the one whose own
    folder the cwd mirrors wins."""
    for place in places:
        if lanes.same_path(cwd, place.folder):
            return place, ""
    fallback = (None, "")
    for place in places:
        repo = repos.get(place.ws_id, "")
        name, below = _lane_of(cwd, repo)
        if not name:
            continue
        try:
            own = os.path.relpath(place.folder, repo)
        except ValueError:
            own = os.curdir
        if lanes._norm(own) == lanes._norm(below or os.curdir):
            return place, name
        if fallback[0] is None:
            fallback = (place, name)
    return fallback


def conversations(scope: str, ws_id: str, agent_id: str, places) -> list:
    """Every conversation in `scope`, closest to the agent `agent_id` of
    workspace `ws_id` first (see the module docstring)."""
    home = next((p for p in places if p.ws_id == ws_id), None)
    if home is None:
        return []
    me = next((a for a in home.agents if a.id == agent_id), None)
    if scope == AGENT:
        path = _open_path(me) if me is not None else ""
        return [_opened(home, me, path)] if path else []

    repos = {p.ws_id: lanes.find_repo_root(p.folder) for p in places}

    def away(place) -> tuple:
        """How far a workspace is from the one the search started in."""
        if place is home:
            return (0, 0, 0)
        same = (lanes.same_path(place.folder, home.folder)
                or lanes.same_path(repos[place.ws_id], repos[home.ws_id]))
        group = bool(home.group) and place.group == home.group
        return (1 if same else 2 if group else 3,
                abs(place.order - home.order), place.order)

    wanted = ([home] if scope == WORKSPACE
              else sorted(places, key=away))
    rows, seen = [], set()

    def add(conv, place, lane_root) -> None:
        seen.add((conv.provider, conv.session_id))
        if me is not None and conv.agent_id == me.id:
            near = 0
        elif (place is home and me is not None and me.lane_root
              and lanes.same_path(lane_root, me.lane_root)):
            near = 1
        else:
            near = 2 if conv.is_open else 3
        rows.append(((*away(place), near, -conv.mtime), conv))

    for place in wanted:
        for agent in place.agents:
            path = _open_path(agent)
            if path and (agent.provider, agent.session_id) not in seen:
                add(_opened(place, agent, path), place, agent.lane_root)
    # held by an agent outside this scope: open there, not closed here
    held = {(a.provider, a.session_id) for p in places for a in p.agents}

    def on_disk():
        yield from _claude_on_disk(wanted, {p.ws_id: repos[p.ws_id]
                                            for p in wanted})
        yield from _codex_on_disk()
        yield from _gemini_on_disk()
        yield from _grok_on_disk()
        yield from _muse_on_disk()

    for item in on_disk():
        key = (item.provider, item.session_id)
        if key in seen or key in held:
            continue
        place, lane_name = _home_of(item.cwd, wanted, repos)
        mtime = _mtime(item.path) if place is not None else 0.0
        if not mtime:
            continue
        lane = None
        if lane_name:
            repo = os.path.normpath(repos[place.ws_id])
            # every lane is made on a branch named after its folder
            lane = lanes.LaneConversation(
                session_id=item.session_id, mtime=mtime, preview="",
                root=os.path.join(lanes.lanes_dir_for(repo), lane_name),
                cwd=os.path.normpath(item.cwd),
                branch=(item.branch if item.branch.startswith(
                    lanes.BRANCH_PREFIX) else lanes.BRANCH_PREFIX + lane_name),
                repo=repo)
        add(Conversation(item.provider, item.session_id, item.path, mtime,
                         place.ws_id, place.name, lane=lane),
            place, lane.root if lane else "")
    rows.sort(key=lambda row: row[0])
    return [conv for _key, conv in rows]


def _opened(place: Place, agent: OpenAgent, path: str) -> Conversation:
    mtime, lane = _mtime(path), None
    if agent.lane:
        lane = lanes.LaneConversation(
            session_id=agent.session_id, mtime=mtime, preview="",
            root=agent.lane_root, cwd=os.path.normpath(agent.cwd),
            branch=agent.lane.get("branch", ""),
            repo=agent.lane.get("repo", ""))
    return Conversation(agent.provider, agent.session_id, path, mtime,
                        place.ws_id, place.name, agent.id, agent.name, lane)


# ------------------------------------------------------------- searching ---

def _hit(index: int, message: Message, m) -> Hit:
    text, start, end = message.text, m.start(), m.end()
    before = text[max(0, start - SNIPPET_BEFORE):start]
    if start > SNIPPET_BEFORE:
        # start on a whole word when there is one to start on
        before = "…" + (before.partition(" ")[2] or before)
    after = text[end:end + SNIPPET_AFTER]

    def flat(part: str) -> str:
        return re.sub(r"\s+", " ", part)
    return Hit(index, message.role, message.at, flat(before).lstrip(),
               flat(m.group()), flat(after))


def find(conv: Conversation, rx) -> Found | None:
    """The messages of one conversation that match, None when it can't be
    read."""
    got = read(conv)
    if got is None:
        return None
    title, messages = got
    hits = []
    for index in range(len(messages) - 1, -1, -1):
        m = rx.search(messages[index].text)
        if m:
            hits.append(_hit(index, messages[index], m))
    return Found(conv, title, messages, tuple(hits))


def search(rx, scope: str, ws_id: str, agent_id: str, places, emit,
           stopped=lambda: False) -> None:
    """Run one search, on a worker thread. `emit` gets ("found", Found) per
    conversation with a match, closest first, ("progress", read, all) as it
    goes, and ("done", conversations read, ones that could not be read) at
    the end unless `stopped` said to give up."""
    rows = conversations(scope, ws_id, agent_id, places)
    unread = 0
    for n, conv in enumerate(rows):
        if stopped():
            return
        emit(("progress", n, len(rows)))
        found = find(conv, rx)
        if found is None:
            unread += 1
        elif found.hits:
            emit(("found", found))
    if not stopped():
        emit(("done", len(rows), unread))
