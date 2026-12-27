"""Transcript backups: snapshot each pinned agent's Claude conversation.

Claude Code stores a conversation as a single JSONL file under
~/.claude/projects/<encoded-cwd>/<session-id>.jsonl — one file, no backup,
owned by another program. That file has been lost twice (a deleted transcript
and a concurrent-resume truncation), which is why AI Hive keeps its own
snapshots: on every app START (before any agent launches — a bad resume can
never destroy the only copy) and on every graceful CLOSE (captures the day's
conversation).

The START snapshot runs on a worker thread (`start_backup`) while the window
builds, and every agent start waits for it (`TerminalAgent.start` calls
`wait_for_backup`), so no resume can begin before the copy is taken.

Layout under <backup_dir> per session id:
  <id>.jsonl       newest snapshot
  <id>.jsonl.1     previous snapshot (one rotation)
  <id>.max.jsonl   HIGH-WATER copy — the largest version ever seen, never
                   overwritten by anything smaller. A truncated transcript
                   (the exact incident this guards against) can rotate through
                   the snapshots, but it can never displace the full copy.

Qt-free and best-effort throughout: backups must never block or crash the app.
"""

import json
import os
import re
import shutil
import glob
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from . import limit_banner, prompt_cache

_ENCODE_RE = re.compile(r"[^A-Za-z0-9]")


@dataclass(frozen=True)
class _Scan:
    stamp: tuple
    offset: int         # immediately after the last complete newline
    head: bytes
    tail: bytes
    state: object       # through offset, safe to resume
    result: object      # includes a valid last record without a newline


# Independent cursors so reading a stopped card's title doesn't require
# parsing every assistant record. Never hold the lock over I/O or parsing.
_SCAN_LOCK = threading.Lock()
_TITLE_CACHE: dict[str, _Scan] = {}
_USAGE_CACHE: dict[str, _Scan] = {}
_LIMIT_CACHE: dict[str, _Scan] = {}


def _stamp(st):
    return st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size


def _scan_jsonl(path, cache, markers, consume, initial):
    """Continue an append-only Claude transcript from a small checkpoint.
    A replacement, shrink, same-size edit or changed bytes at either end of
    the old prefix invalidates it. Bound reads to the size we opened on.
    A split UTF-8 character or JSON record is retried on the next append.
    """
    try:
        stamp = _stamp(os.stat(path))
    except OSError:
        return None
    with _SCAN_LOCK:
        cached = cache.get(path)
    if cached and cached.stamp == stamp:
        return cached.result
    try:
        with open(path, "rb") as fh:
            stamp = _stamp(os.fstat(fh.fileno()))
            size = stamp[-1]
            offset, state = 0, initial
            if (cached and cached.stamp[:2] == stamp[:2]
                    and size > cached.stamp[-1]
                    and fh.read(len(cached.head)) == cached.head):
                fh.seek(cached.offset - len(cached.tail))
                if fh.read(len(cached.tail)) == cached.tail:
                    offset, state = cached.offset, cached.state
            fh.seek(offset)
            partial = None

            def records():
                nonlocal offset, partial
                while offset < size:
                    line = fh.readline(size - offset)
                    if not line:
                        raise OSError("transcript truncated during read")
                    complete = line.endswith(b"\n")
                    if complete:
                        offset += len(line)
                    if any(marker in line for marker in markers):
                        try:
                            rec = json.loads(line.decode("utf-8"))
                        except (ValueError, RecursionError):
                            rec = None
                        if isinstance(rec, dict):
                            if complete:
                                yield rec
                            else:
                                partial = rec
                    if not complete:
                        break

            state = consume(records(), state)
            result = consume((partial,), state) if partial is not None else state
            fh.seek(0)
            head = fh.read(min(offset, 256))
            fh.seek(max(0, offset - 256))
            tail = fh.read(min(offset, 256))
    except OSError:
        return cached.result if cached else None
    with _SCAN_LOCK:
        # A concurrent reader may already have published a newer version.
        if cache.get(path) is cached:
            cache[path] = _Scan(stamp, offset, head, tail, state, result)
    return result


# cache for latest_recap: transcript path -> (mtime, size, recap text).
_RECAP_CACHE: dict[str, tuple[float, int, str]] = {}

# latest_recap reads only this much of the transcript's end, with a full-scan
# fallback when the tail holds neither a recap nor any turn
_RECAP_TAIL_BYTES = 256 * 1024

# what Claude appends to some recaps, a hint for the terminal and not part
# of the recap itself
_RECAP_HINT_RE = re.compile(r"\s*\(disable recaps in /config\)\s*$")

# cache for Gemini token usage: db path -> (mtime, size, used, window).
_GEMINI_USAGE_CACHE: dict[str, tuple[float, int, int, int]] = {}

# cache for latest_gemini_ai_title: metadata path -> (mtime, size, {session_id: title}).
_GEMINI_TITLE_CACHE: dict[str, tuple[float, int, dict[str, str]]] = {}

# cache for latest_gemini_model_effort: session_id -> (mtime, size, model, effort, mode).
_GEMINI_MODEL_CACHE: dict[str, tuple[float, int, str, str, str]] = {}

# cache for gemini_typed_prompts: path -> (mtime, size, [prompt text, ...]).
_GEMINI_PROMPT_CACHE: dict[str, tuple[float, int, list]] = {}

# cache for gemini_reply_times: path -> (mtime, size, [(epoch, final text), ...]).
_GEMINI_REPLY_CACHE: dict[str, tuple[float, int, list]] = {}
# codex_reply_times: path -> (mtime, size, replies, bytes read so far)
_CODEX_REPLY_CACHE: dict[str, tuple[float, int, list, int]] = {}

# cache for typed_prompts: path -> (mtime, size, [prompt text, ...]).
_PROMPT_CACHE: dict[str, tuple[float, int, list]] = {}

# cache for latest_model_effort: path -> (mtime, size, model, effort, mode).
_MODEL_CACHE: dict[str, tuple[float, int, str, str, str]] = {}

# Codex rollout JSONL readers are deliberately transient display data. The CLI
# owns these files; cache them by path metadata just like Claude's transcript.
_CODEX_CACHE: dict[str, tuple] = {}
_CODEX_PATHS: dict[str, str] = {}
# Codex appends title updates separately from the rollout. Share one index
# parse across cards while the file is unchanged.
_CODEX_TITLE_CACHE: dict[str, tuple[int, int, dict[str, str]]] = {}
# thread id -> monotonic time a recursive search of ~/.codex/sessions last
# found no rollout for it. That search runs on the GUI thread and grows with
# every day of Codex history, so a miss is not repeated for _CODEX_MISS_S.
_CODEX_MISSES: dict[str, float] = {}
_CODEX_MISS_S = 30.0
# codex_limit_cut_off: path -> (mtime, size, verdict)
_CODEX_LIMIT_CACHE: dict[str, tuple[float, int, dict | None]] = {}
# how much of a rollout's end codex_limit_cut_off reads first, and at most
_CODEX_LIMIT_TAIL = 128 * 1024
_CODEX_LIMIT_TAIL_MAX = 8 * 1024 * 1024

# cache for reply_times: path -> (mtime, size, [(epoch, final text), ...]).
_REPLY_CACHE: dict[str, tuple[float, int, list]] = {}

# How much of the tail reply_times reads. Its one consumer can only anchor a
# stamp to a line the scrollback still holds (bounded by REPLAY_PROJECT_CAP,
# i.e. a few turns), so scanning a multi-MB conversation from the top would
# cost a great deal to produce entries nothing can use. A full scan is the fallback for the rare case the tail holds no
# finished reply at all (one enormous turn).
_REPLY_TAIL_BYTES = 256 * 1024

# How much of the tail latest_model_effort reads. It polls far more often than
# the title/usage readers, so it must not re-scan a multi-MB conversation on
# every write: both signals it wants (the last assistant record, the last
# /model or /effort announcement) are at the END of the file. A full scan is
# the fallback for the rare case the tail holds neither.
_MODEL_TAIL_BYTES = 65536

# How far before its anchor has_tool_use searches. The call was written just
# before the hook ran, but one record can pass 1 MB (measured 1.19 MB).
_TOOL_USE_TAIL_BYTES = 4 * 1024 * 1024

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
# `/model` and `/effort` echo their result into the transcript as a
# <local-command-stdout> user record, the instant the user picks. Observed
# shapes (the model name arrives wrapped in a bold SGR run):
#   Set model to <b>Opus 5</b> and saved as your default for new sessions
#   Set model to <b>Opus 4.8 (1M context)</b> and saved ... with <b>high</b> effort
#   Set effort level to max (this session only): Maximum capability with ...
# Newer builds quote the name (and the effort) in markdown backticks instead:
#   Set model to `Sonnet 5.5` and saved as your default ... with `high` effort
_SET_MODEL_BOLD_RE = re.compile(r"Set model to\s+\x1b\[1m(.+?)\x1b\[")
_SET_MODEL_TICK_RE = re.compile(r"Set model to\s+`([^`\n]+)`")
_SET_MODEL_RE = re.compile(
    r"Set model to\s+(.+?)(?:\s+and saved\b|\s+for this session\b"
    r"|\s+with\s+\S+\s+effort\b|\.(?:\s|$)|\n|$)")
_SET_MODEL_EFFORT_RE = re.compile(r"with\s+(\w+)\s+effort")
_SET_EFFORT_RE = re.compile(r"Set effort level to\s+([A-Za-z]+)")
# a concrete model id as Claude writes it on an assistant record, e.g.
# claude-opus-5, claude-opus-4-8, claude-haiku-4-5-20251001, claude-sonnet-5[1m]
_MODEL_ID_RE = re.compile(r"^claude-(opus|sonnet|haiku|fable)-(\d+)(?:-(\d+))?")


def context_window_for(model: str) -> int:
    """The context-window size (in tokens) a model runs with in AI Hive, used
    only to turn a raw token count into a percentage for the card badge. Opus /
    Sonnet 4.x+ agents run with the 1M-token window here; anything else (and the
    unknown case) falls back to the classic 200K. Never the source of truth for
    billing — just a denominator for the on-card 'context full' indicator."""
    m = (model or "").lower()
    if any(k in m for k in ("opus-4", "opus-5", "sonnet-4", "sonnet-5", "-1m")):
        return 1_000_000
    return 200_000


def encode_project_dir(cwd: str) -> str:
    """Claude Code's project-directory encoding: every character of the
    absolute path that is not alphanumeric becomes '-'.
    C:\\Users\\Mario\\Downloads\\hive-test2 -> C--Users-Mario-Downloads-hive-test2
    (verified against the real ~/.claude/projects layout)."""
    return _ENCODE_RE.sub("-", os.path.normpath(cwd))


def projects_root() -> str:
    """Where Claude writes conversations: <config dir>/projects. The config dir
    is CLAUDE_CONFIG_DIR when set, as the CLI itself resolves it, else ~/.claude
    (claude_usage.config_dir applies the same rule)."""
    env = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    base = env or os.path.join(os.path.expanduser("~"), ".claude")
    return os.path.join(base, "projects")


def transcript_path(cwd: str, session_id: str) -> str:
    return os.path.join(projects_root(), encode_project_dir(cwd),
                        f"{session_id}.jsonl")


def latest_ai_title(cwd: str, session_id: str) -> str:
    """The most recent AI-generated conversation title Claude Code wrote into
    this session's transcript — the same short summary shown in `/resume`.
    Claude appends `{"type":"ai-title","aiTitle":"...","sessionId":...}` records
    as the conversation evolves; we return the LAST one. "" if none / no file.
    Cached by (mtime,size) so repeated polling only re-reads on a real change.
    Never raises."""
    if not session_id or not cwd:
        return ""
    return _read_latest_ai_title(transcript_path(cwd, session_id))


def _read_latest_ai_title(path: str) -> str:
    def titles(records, title):
        for rec in records:
            if rec.get("type") == "ai-title" and rec.get("aiTitle"):
                title = rec["aiTitle"]
        return title

    return _scan_jsonl(path, _TITLE_CACHE, (b'"ai-title"',), titles, "") or ""


def latest_recap(cwd: str, session_id: str) -> str:
    """Claude's newest "recap" of this conversation, if nothing happened
    after it. "" otherwise, and for no file.

    A few minutes after a turn ends, Claude writes a system record with
    `subtype: "away_summary"` (the "recap: ..." line it prints in the
    terminal): what was asked, where the work stands, what comes next. The
    sleep screen shows it under the summary (TerminalCard.sleep_screen).

    A recap describes the moment it was written. Any reply or real prompt
    after it means the work moved on, so a recap followed by one is stale
    and reads as "". Tool results and injected meta records do not count:
    they belong to a turn, and a turn has assistant records anyway.
    Cached by (mtime,size) like every other reader here. Never raises."""
    if not session_id or not cwd:
        return ""
    return _read_latest_recap(transcript_path(cwd, session_id))


def _read_latest_recap(path: str) -> str:
    try:
        st = os.stat(path)
    except OSError:
        return ""
    cached = _RECAP_CACHE.get(path)
    if cached and cached[0] == st.st_mtime and cached[1] == st.st_size:
        return cached[2]
    try:
        recap, seen = _scan_recap(_tail_lines(path, _RECAP_TAIL_BYTES))
        if not seen and st.st_size > _RECAP_TAIL_BYTES:
            # one tool result longer than the whole tail: pay for the full
            # scan once, then the cache holds until the file changes
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                recap, _seen = _scan_recap(fh)
    except OSError:
        return cached[2] if cached else ""
    _RECAP_CACHE[path] = (st.st_mtime, st.st_size, recap)
    return recap


def _scan_recap(lines) -> tuple[str, bool]:
    """(the recap still standing at the end of `lines`, whether `lines` held
    a recap or a turn at all)."""
    recap = ""
    seen = False
    for line in lines:
        if ('"away_summary"' not in line and '"assistant"' not in line
                and '"user"' not in line):
            continue      # cheap prefilter before the JSON parse
        try:
            rec = json.loads(line)
        except ValueError:
            continue      # a partial last line while Claude is writing
        if rec.get("isSidechain"):
            continue      # a sub-agent's turn, not this conversation's
        kind = rec.get("type")
        if kind == "system" and rec.get("subtype") == "away_summary":
            text = rec.get("content")
            if isinstance(text, str):
                recap = _RECAP_HINT_RE.sub("", text).strip()
                seen = True
        elif kind == "assistant" or (kind == "user" and _is_real_prompt(rec)):
            recap = ""
            seen = True
    return recap, seen


def latest_gemini_ai_title(cwd: str, session_id: str) -> str:
    """The most recent AI conversation title or user task summary for Gemini.
    Checks conversation_metadata.json, conversation_summaries.db, and falls
    back to the first user request in transcript.jsonl. Cached by (mtime, size).
    Never raises."""
    if not session_id:
        return ""
    from . import session_sync
    meta_path = os.path.join(session_sync.gemini_dir(), "cache", "conversation_metadata.json")
    return _read_gemini_ai_title(meta_path, session_id)


def _read_gemini_first_prompt(session_id: str) -> str:
    """Fallback conversation title: first user request in transcript.jsonl."""
    from . import session_sync
    path = os.path.join(session_sync.gemini_dir(), "brain", session_id,
                        ".system_generated", "logs", "transcript.jsonl")
    if not os.path.isfile(path):
        return ""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"USER_INPUT"' not in line:
                    continue
                rec = json.loads(line)
                if rec.get("type") == "USER_INPUT":
                    content = rec.get("content", "")
                    if "<USER_REQUEST>" in content:
                        req = content.split("<USER_REQUEST>")[1].split("</USER_REQUEST>")[0].strip()
                    else:
                        req = content.strip()
                    if req.startswith("/plan"):
                        req = req[5:].strip()
                    elif req.startswith("/"):
                        parts = req.split(" ", 1)
                        if len(parts) > 1:
                            req = parts[1]
                    flat = " ".join(req.split())
                    if flat:
                        return flat[:80] + ("…" if len(flat) > 80 else "")
    except Exception:
        pass
    return ""


def _read_gemini_ai_title(path: str, session_id: str) -> str:
    try:
        st = os.stat(path) if (path and os.path.isfile(path)) else None
    except OSError:
        st = None
    cached = _GEMINI_TITLE_CACHE.get(path) if path else None
    if st and cached and cached[0] == st.st_mtime and cached[1] == st.st_size:
        cached_title = cached[2].get(session_id, "")
        if cached_title:
            return cached_title

    titles: dict[str, str] = {}
    if st:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            convs = data.get("conversations", {})
            for sid, info in convs.items():
                s = info.get("summary") or {}
                t = s.get("Title") or s.get("Preview") or ""
                if t:
                    titles[sid] = t
        except Exception:
            pass
        _GEMINI_TITLE_CACHE[path] = (st.st_mtime, st.st_size, titles)

    title = titles.get(session_id, "")
    if title:
        return title

    # Fallback 1: conversation_summaries.db
    from . import session_sync
    sdb_path = os.path.join(session_sync.gemini_dir(), "conversation_summaries.db")
    if os.path.isfile(sdb_path):
        try:
            import sqlite3
            conn = sqlite3.connect(sdb_path)
            cur = conn.cursor()
            cur.execute("SELECT title, preview FROM conversation_summaries WHERE conversation_id = ?;", (session_id,))
            row = cur.fetchone()
            conn.close()
            if row:
                t = (row[0] or row[1] or "").strip()
                if t:
                    return t
        except Exception:
            pass

    # Fallback 2: first user request in transcript.jsonl
    return _read_gemini_first_prompt(session_id)


def typed_prompts(cwd: str, session_id: str) -> list[str]:
    """Every prompt the USER typed in this conversation, oldest first.

    Prompt milestones are transient (they live on the agent and are minted
    from a keystroke), so a conversation restored from disk starts with none --
    which is exactly when the user most wants to jump around it. This is the
    authoritative way to get them back: Claude tags a genuinely typed prompt
    with `promptSource: "typed"` and `origin: {"kind": "human"}`, both absent
    on tool results and on the plumbing turns `_is_synthetic_user_turn`
    excludes. Marking only lines that match one of these can therefore never
    invent a milestone the user did not create.

    Cached by (mtime,size) like every other reader here. Never raises."""
    if not session_id or not cwd:
        return []
    return _read_typed_prompts(transcript_path(cwd, session_id))


def _read_typed_prompts(path: str) -> list[str]:
    try:
        st = os.stat(path)
    except OSError:
        return []
    cached = _PROMPT_CACHE.get(path)
    if cached and cached[0] == st.st_mtime and cached[1] == st.st_size:
        return list(cached[2])
    out: list[str] = []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                # cheap prefilter: most records are not typed user prompts
                if '"typed"' not in line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue    # a partial last line while Claude is writing
                if rec.get("type") != "user" or rec.get("isSidechain"):
                    continue
                if rec.get("promptSource") != "typed":
                    continue
                if _is_synthetic_user_turn(rec):
                    continue
                text = _message_text(rec).strip()
                if text:
                    out.append(text)
    except OSError:
        return list(cached[2]) if cached else []
    _PROMPT_CACHE[path] = (st.st_mtime, st.st_size, list(out))
    return out


def reply_times(cwd: str, session_id: str) -> list[tuple[float, str]]:
    """Every FINISHED reply in this conversation, oldest first, as
    (epoch, final text).

    The durable answer to "when was this answer actually generated". The live
    signal cannot be: a reply mark is minted at the busy -> idle settle, so it
    only exists for turns THIS process watched finish. Reopen the app and every
    past turn has no stamp at all -- which is what the user sees, and stamping
    the current time on them instead (the bug the _turn_open latch fixed) was
    worse.
    Claude timestamps every record it writes, so the transcript knows what no
    live observation can.

    A finished reply is the LAST assistant record carrying text before the next
    real user turn -- not every assistant text record, because a turn narrates
    between its tool calls ("Now bump __version__...") and those are mid-reply,
    not the end of one. Tool RESULTS come back as `user` records and are
    therefore not a boundary; everything else from the user side is (a typed
    prompt, a delivered task, a slash command's stdout), and flushing on those
    is right either way, since the reply had plainly finished before it.

    Sub-agent sidechains are skipped (they are not this conversation's replies)
    and so is a record with no usable timestamp -- a stamp reading 1970 is worse
    than no stamp. Tail-bounded (see _REPLY_TAIL_BYTES) with a full-scan
    fallback, cached by (mtime,size) like every other reader here. Never raises.
    """
    if not session_id or not cwd:
        return []
    return _read_reply_times(transcript_path(cwd, session_id))


def _read_reply_times(path: str) -> list[tuple[float, str]]:
    try:
        st = os.stat(path)
    except OSError:
        return []
    cached = _REPLY_CACHE.get(path)
    if cached and cached[0] == st.st_mtime and cached[1] == st.st_size:
        return list(cached[2])
    try:
        out = _scan_reply_times(_tail_lines(path, _REPLY_TAIL_BYTES))
        if not out and st.st_size > _REPLY_TAIL_BYTES:
            # one turn longer than the whole tail: pay for the full scan once,
            # then the cache holds until the file changes
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                out = _scan_reply_times(fh)
    except OSError:
        return list(cached[2]) if cached else []
    _REPLY_CACHE[path] = (st.st_mtime, st.st_size, list(out))
    return out


def _scan_reply_times(lines) -> list[tuple[float, str]]:
    out: list[tuple[float, str]] = []
    pending: tuple[float, str] | None = None
    for line in lines:
        if '"assistant"' not in line and '"user"' not in line:
            continue    # cheap prefilter before the JSON parse
        try:
            rec = json.loads(line)
        except ValueError:
            continue    # a partial last line while Claude is writing
        if rec.get("isSidechain"):
            continue    # a sub-agent's turn, not this conversation's
        kind = rec.get("type")
        if kind == "user":
            if _is_tool_result(rec):
                continue        # mid-turn: the reply has not finished yet
            if pending is not None:
                out.append(pending)
                pending = None
        elif kind == "assistant":
            text = _message_text(rec).strip()
            when = _record_epoch(rec)
            if text and when:
                pending = (when, text)   # only the LAST one ends the reply
    if pending is not None:
        out.append(pending)     # the conversation ends on a reply
    return out


def _is_tool_result(rec: dict) -> bool:
    """True when a 'user' record is a tool's REPLY rather than a turn of its
    own. These sit inside a reply (Claude calls a tool, reads the result, keeps
    going), so they must not be read as the boundary that ends one."""
    content = (rec.get("message") or {}).get("content")
    if not isinstance(content, list):
        return False
    return any(b.get("type") == "tool_result" for b in content
               if isinstance(b, dict))


def gemini_typed_prompts(session_id: str) -> list[str]:
    """Every prompt the USER typed in this Gemini conversation, oldest first."""
    if not session_id:
        return []
    from . import session_sync
    path = os.path.join(session_sync.gemini_dir(), "brain", session_id,
                        ".system_generated", "logs", "transcript.jsonl")
    try:
        st = os.stat(path)
    except OSError:
        return []
    cached = _GEMINI_PROMPT_CACHE.get(path)
    if cached and cached[0] == st.st_mtime and cached[1] == st.st_size:
        return list(cached[2])
    out: list[str] = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"USER_INPUT"' not in line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("type") == "USER_INPUT":
                    content = rec.get("content", "")
                    if "<USER_REQUEST>" in content:
                        req = content.split("<USER_REQUEST>")[1].split("</USER_REQUEST>")[0].strip()
                    else:
                        req = content.strip()
                    if req:
                        out.append(req)
    except OSError:
        return list(cached[2]) if cached else []
    _GEMINI_PROMPT_CACHE[path] = (st.st_mtime, st.st_size, list(out))
    return out


def gemini_reply_times(session_id: str) -> list[tuple[float, str]]:
    """Every finished reply in this Gemini conversation as (epoch, text)."""
    if not session_id:
        return []
    from . import session_sync
    path = os.path.join(session_sync.gemini_dir(), "brain", session_id,
                        ".system_generated", "logs", "transcript.jsonl")
    try:
        st = os.stat(path)
    except OSError:
        return []
    cached = _GEMINI_REPLY_CACHE.get(path)
    if cached and cached[0] == st.st_mtime and cached[1] == st.st_size:
        return list(cached[2])
    out: list[tuple[float, str]] = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"PLANNER_RESPONSE"' not in line and '"GENERIC"' not in line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("source") == "MODEL" and rec.get("status") == "DONE":
                    text = (rec.get("content") or "").strip()
                    ts = rec.get("created_at")
                    if text and ts:
                        try:
                            epoch = datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
                            out.append((epoch, text))
                        except ValueError:
                            pass
    except OSError:
        return list(cached[2]) if cached else []
    _GEMINI_REPLY_CACHE[path] = (st.st_mtime, st.st_size, list(out))
    return out


def ended_on_limit(cwd: str, session_id: str) -> tuple[bool, float, float]:
    """Did this conversation STOP because the plan limit ran out?

    Returns (cut_off, written_at_epoch, resets_at_epoch) — `resets_at` is 0.0
    when the banner named no time. The durable record of a cut-off: after a
    restart the live screen shows a REPLAYED conversation, but the transcript
    still ends exactly where the limit stopped it, which is how both live
    failures of this feature were ultimately diagnosed.

    The test is that the LAST assistant message is the limit banner. "Last" is
    what makes it safe: if the agent said anything afterwards it plainly
    carried on, so it is not sitting cut off and must be left alone.

    The reset time is resolved HERE, against the record's own timestamp, since
    this is the only place both halves are in hand — the banner's clock is bare
    ("resets 3am") and anchoring it to the current time instead would land a
    day late. Cached by (mtime,size); never raises.
    """
    info = limit_cut_off(cwd, session_id)
    if not info or not info["cut_off"]:
        return (False, 0.0, 0.0)
    return (True, info["at"], info["resets_at"])


def cached_limit_cut_off(cwd: str, session_id: str) -> dict | None:
    """A periodic scan can only act on a verdict still current on disk.
    Defer changed transcripts to the next pass without parsing on the GUI."""
    if not cwd or not session_id:
        return None
    path = transcript_path(cwd, session_id)
    with _SCAN_LOCK:
        cached = _LIMIT_CACHE.get(path)
    try:
        if cached and cached.stamp == _stamp(os.stat(path)):
            return dict(cached.result[0])
    except OSError:
        pass
    return None


def limit_cut_off(cwd: str, session_id: str) -> dict | None:
    """The same verdict as `ended_on_limit`, but TRI-STATE and detailed.

    Returns None when there is no readable transcript at all, and otherwise
    `{"cut_off", "at", "resets_at", "banner", "window", "synthetic", "exact",
    "self_resumed", "carried_on_at", "auto", "auto_at", "auto_note"}`.
    `auto` is the last thing Claude Code's own auto-continue said about the
    OPEN cut-off (`limit_banner.auto_continue_state`, "" when it said
    nothing), `auto_at` when it said it and `auto_note` the notice itself.
    `exact` says `resets_at` came from the
    record's own `quotaLimits` epoch or a dated clock rather than a bare wall
    time; `self_resumed` says the conversation's last word on the limit was
    the CLI's own "Usage limit reset" notice, i.e. it continued without AI
    Hive. `carried_on_at` is the epoch of the record that last closed a
    cut-off (0.0 when none did): work written AFTER a screen latch is positive
    proof the latch is stale, which "not cut off" alone never is.

    The distinction between "the conversation carried on" and "there is no
    conversation to read" is what makes this safe to act on. A caller using it
    to CONTRADICT a live screen latch must only drop the latch on the former:
    a pin that has drifted, or a transcript Claude has not flushed yet, reads
    as absent — and treating that as "not cut off" would strand a genuinely
    parked agent. `ended_on_limit` collapses both to False, which is right for
    a caller that only wants positive evidence.

    CAREFUL, and this is the trap: "not flushed yet" only reads as None while
    the transcript file does not EXIST. A running agent always has one, so a
    banner Claude has drawn but not yet written reads as `cut_off False` —
    indistinguishable, on that field alone, from a conversation that carried
    on. That is fine for a caller running hours later at reset time, and
    wrong for one running seconds after the banner appeared. Hence
    `synthetic`: True only when a banner WAS found and the turn behind it was
    Claude Code's own plumbing (`_is_synthetic_user_turn`) rather than
    anything the user or AI Hive asked for, so nothing of substance was
    interrupted. It is POSITIVE evidence, never the absence of evidence, and
    it is what an early caller must gate on.

    The banner text and its window come back too, because a cut-off's identity
    (which window stopped it, and when that window reopens) cannot be
    reconstructed from a bool. Cached by (mtime,size); never raises.
    """
    if not session_id or not cwd:
        return None
    return _read_limit_cut_off(transcript_path(cwd, session_id))


# Claude Code's own plumbing, as it appears in a bare-string 'user' record.
# An ALLOWLIST, deliberately, not "any <tag>": the tags below are things the
# CLI injects with nobody asking, while `<command-name>`/`<command-message>`
# -- which read identically -- are a slash command the USER typed, i.e. work
# they asked for and would want resumed. Keying off the leading "<" alone
# swept those in and would silently drop a genuine cut-off during `/compact`,
# a custom command, or anything else invoked by name (observed in real
# transcripts: a `<command-name>` record followed directly by the assistant
# turn). Every entry here was seen standing alone in a real transcript;
# `<system-reminder>` is the one defensive addition -- it is injected context,
# never a request.
_SYNTHETIC_USER_TAGS = ("<task-notification>", "<local-command-stdout>",
                        "<local-command-caveat>", "<system-reminder>")


def _is_synthetic_user_turn(rec: dict) -> bool:
    """True when a 'user' record is Claude Code's OWN plumbing -- a background
    command's completion notification, a slash-command's stdout, ... -- rather
    than something a human or AI Hive actually asked for.

    These are a bare `<tag>...` string from `_SYNTHETIC_USER_TAGS` (the same
    family `latest_model_effort` already skips as `<synthetic>`), never how a
    real prompt or a delivered task reads. The distinction matters here
    because Claude Code can turn a background tool's own completion into a
    brand-new turn with NO input from the user or AI Hive at all -- and if the
    account happens to be exhausted right then, that turn eats the SAME
    cut-off notice a real interruption would, with nothing of substance
    actually lost."""
    content = (rec.get("message") or {}).get("content")
    if not isinstance(content, str):
        return False        # a list of blocks is a real prompt or a tool reply
    return content.lstrip().startswith(_SYNTHETIC_USER_TAGS)


def _is_api_error_record(rec: dict) -> bool:
    """True when an assistant record is one Claude Code SYNTHESIZED from an
    API error rather than text the model wrote. A real 429 cut-off is always
    one: `error: "rate_limit"`, `isApiErrorMessage: true`, model
    `<synthetic>` (all three on every real one on this machine). Requiring it
    is what keeps an agent that WROTE a line starting "You've hit your session
    limit" in its own reply from reading as a cut-off on disk."""
    if rec.get("isApiErrorMessage") or rec.get("error"):
        return True
    return (rec.get("message") or {}).get("model") == "<synthetic>"


def _quota_reset(rec: dict) -> tuple[float, str]:
    """`(reset_epoch, window)` from a 429 record's `quotaLimits` block, or
    (0.0, "") when it has none. The exact epoch the server sent, which beats
    re-parsing the printed wall clock: it needs no rollover guess and is
    right for a 7-day window days away."""
    q = rec.get("quotaLimits")
    if not isinstance(q, dict):
        return 0.0, ""
    try:
        at = float(q.get("resetsAt") or 0.0)
    except (TypeError, ValueError):
        at = 0.0
    window = limit_banner.RATE_LIMIT_WINDOWS.get(q.get("rateLimitType") or "",
                                                 "")
    return at, window


def _is_real_prompt(rec: dict) -> bool:
    """A user record that is a NEW request (typed, delivered, nudged), as
    opposed to a tool result, injected meta context or CLI plumbing."""
    if rec.get("isMeta"):
        return False
    content = (rec.get("message") or {}).get("content")
    if isinstance(content, str):
        return not _is_synthetic_user_turn(rec)
    if isinstance(content, list):
        return any(isinstance(b, dict) and b.get("type") == "text"
                   for b in content)
    return False


def _no_cut_off(**extra) -> dict:
    found = {"cut_off": False, "at": 0.0, "resets_at": 0.0, "banner": "",
             "window": "", "synthetic": False, "exact": False,
             "self_resumed": False, "carried_on_at": 0.0, "auto": "",
             "auto_at": 0.0, "auto_note": ""}
    found.update(extra)
    return found


def _read_limit_cut_off(path: str) -> dict | None:
    """The verdict behind `limit_cut_off`. A small state machine over the
    main-chain records, where only the LAST relevant one counts:

      * a cut-off line (see `limit_banner`) in an API-error assistant record,
        or in a system record (the CLI's own quota notices), OPENS a cut-off;
      * a grace-window wrap-up note (`usageLimitNote: "wrap_up"` on a meta
        user record) opens one too, and the wrap-up reply that follows it
        does NOT close it: that reply is the agent checkpointing because it
        was stopped;
      * ordinary assistant output closes it (the conversation carried on), as
        does the CLI's "Usage limit reset" notice (it continued on its own,
        reported as `self_resumed`) or a grace "release" note;
      * a cut-off line behind a plumbing turn (`_is_synthetic_user_turn`)
        reads as `synthetic` only when no cut-off is open. Behind an open one
        it is the same spent limit refusing again, and the open cut-off
        stands;
      * every OTHER system record is IGNORED. This is the bug that let a
        genuine cut-off be dismissed: any system record with text content
        used to overwrite the verdict, and Claude writes those to idle
        sessions all the time (`away_summary` recaps, "Remote Control
        disconnected - /login" into every open session at once), so an agent
        parked on a spent limit read as "carried on" and was either skipped
        at startup or dismissed as a PHANTOM at resume time.
    """
    state = _scan_jsonl(path, _LIMIT_CACHE, (b'"assistant"', b'"user"', b'"system"'),
                        _scan_limits, (_no_cut_off(), False, False))
    return dict(state[0]) if state else None


def _scan_limits(records, state):
    found, last_user_synthetic, grace_hold = state
    found = dict(found)  # never mutate the published verdict on an append
    closer = None
    for rec in records:
        if rec.get("isSidechain"):
            continue
        rtype = rec.get("type")
        if rtype == "user":
            note = rec.get("usageLimitNote")
            if note == "wrap_up":
                # The grace window: the limit is spent and the agent
                # is being let finish its step. Nothing else on disk
                # marks this cut-off, so the note IS the record.
                found = _no_cut_off(cut_off=True,
                                    at=_record_epoch(rec),
                                    banner="Usage limit reached")
                grace_hold, closer = True, None
                continue
            if note == "release":
                found, grace_hold, closer = _no_cut_off(), False, None
                continue
            if rec.get("isMeta"):
                continue      # injected context, not a turn
            last_user_synthetic = _is_synthetic_user_turn(rec)
            if _is_real_prompt(rec):
                grace_hold = False
            continue
        if rtype == "system":
            text = rec.get("content")
            if not isinstance(text, str):
                continue
            if limit_banner.is_reset_notice(text):
                found = _no_cut_off(self_resumed=True)
                grace_hold, closer = False, rec
                continue
            auto = limit_banner.auto_continue_state(text)
            banner = limit_banner.banner_line(text)
            if not banner:
                # Claude's timer re-armed, gave up or was cancelled:
                # news about the open cut-off, never a new one
                if auto and found["cut_off"]:
                    found = dict(found, auto=auto,
                                 auto_at=_record_epoch(rec),
                                 auto_note=text.strip())
                continue      # away_summary, informational, ...
        elif rtype == "assistant":
            auto = ""
            text = _message_text(rec)
            banner = (limit_banner.banner_line(text)
                      if _is_api_error_record(rec) else "")
            if not banner:
                if not grace_hold:
                    found, closer = _no_cut_off(), rec
                continue
        else:
            continue
        # A banner is only a genuine interruption when the turn it cut
        # off was one the user (or a delivered task) actually asked
        # for -- see `_is_synthetic_user_turn`. Otherwise nothing of
        # the agent's assigned work was lost. `synthetic` is POSITIVE
        # evidence and only that: a banner we DID see, refuted by the
        # turn behind it, which keeps "the record isn't written yet"
        # distinguishable from "this was never real work".
        closer = None     # a banner: whatever carried on came before it
        when = _record_epoch(rec)
        resets_at, q_window = _quota_reset(rec)
        exact = bool(resets_at)
        if not resets_at and limit_banner.banner_due_now(text):
            resets_at, exact = when, True
        if not resets_at:
            resets_at = limit_banner.banner_reset_at(text, when) or 0.0
            exact = (bool(resets_at)
                     and limit_banner.reset_is_dated(text))
        window = q_window or limit_banner.banner_window(banner)
        if last_user_synthetic:
            # A cut-off still OPEN from an earlier real turn stays
            # open. The plumbing turn hit the same spent limit, and
            # it refutes nothing: no real work has run since that
            # earlier cut-off, or it would have closed. On 2026-09-25
            # three agents stopped mid-task at 03:16, background
            # commands finished at 05:16 and hit the limit again, and
            # this branch replaced the real cut-off with the
            # synthetic one. AI Hive dismissed all three as PHANTOM
            # and would have left them idle if Claude Code had not
            # continued them itself. Only the later reset is kept,
            # since a still-spent limit answers with the current one.
            if not found["cut_off"]:
                found = _no_cut_off(synthetic=True)
            else:
                if resets_at > found["resets_at"]:
                    found.update(resets_at=resets_at, exact=exact,
                                 window=window or found["window"])
                if auto:
                    found.update(auto=auto, auto_at=when,
                                 auto_note=banner)
            continue
        found = _no_cut_off(
            cut_off=True, at=when, banner=banner, window=window,
            resets_at=resets_at, exact=exact, auto=auto,
            auto_at=when if auto else 0.0,
            auto_note=banner if auto else "")
    if closer is not None:
        found["carried_on_at"] = _record_epoch(closer)
    return found, last_user_synthetic, grace_hold


def _message_text(rec: dict) -> str:
    """Flatten an assistant record's content to plain text."""
    content = (rec.get("message") or {}).get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(b["text"] for b in content
                        if isinstance(b, dict) and b.get("text")
                        and isinstance(b["text"], str))
    return ""


def _record_epoch(rec: dict) -> float:
    """A transcript record's ISO-8601 UTC timestamp as epoch seconds."""
    ts = rec.get("timestamp")
    if not isinstance(ts, str):
        return 0.0
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def latest_token_usage(cwd: str, session_id: str) -> tuple[int, int]:
    """Context-window occupancy of this session's LAST main-conversation turn,
    as (used_tokens, window_tokens). Claude writes a `message.usage` block on
    every assistant record; the tokens occupying the window after a turn are
    input + cache_creation + cache_read + output. We take the last such record
    (skipping sub-agent sidechains, whose usage is a separate context) and size
    the window from that record's model. Returns (0, 0) when there is no file /
    no usage yet. Cached by (mtime,size) so polling several agents stays cheap.
    Never raises.

    A compaction writes no usage record of its own, only a `compact_boundary`
    and the summary, and an idle compaction may be the last thing written for
    hours. Until the next turn reports real numbers, the reading after a
    boundary is the smallest prompt sent before the first compaction (system
    prompt, tools and memory, which a compacted conversation sends again)
    plus what the compaction kept. Newer Claude versions record that on the
    boundary as `compactMetadata.postTokens`, the summary and the preserved
    tail together. Older ones don't, and the summary at 4 characters a token
    stands in. On 5 real compactions with a following turn, postTokens
    landed within 6K of that turn's prompt every time. The summary estimate
    did within 3K in 4 of them and missed by 14K on the one with a large
    preserved tail. A later turn can't set the floor: its prompt carries an
    old summary, which a second compaction replaces."""
    if not session_id or not cwd:
        return (0, 0)
    return _read_latest_token_usage(transcript_path(cwd, session_id))


def latest_cache_reading(cwd: str, session_id: str
                         ) -> "prompt_cache.CacheReading | None":
    """When this conversation's last main turn was sent, how long the prompt
    cache keeps it and which model it ran on (app/prompt_cache.py). None when
    there is no turn yet or it reported no caching. The same read as
    latest_token_usage, so asking for both costs one. Never raises."""
    if not session_id or not cwd:
        return None
    return _read_latest_cache_reading(transcript_path(cwd, session_id))


def _read_latest_token_usage(path: str) -> tuple[int, int]:
    used, window, _reading = _read_usage(path)
    return used, window


def _read_latest_cache_reading(path: str) -> "prompt_cache.CacheReading | None":
    return _read_usage(path)[2]


def _read_usage(path: str) -> tuple:
    """(used, window, CacheReading or None), out of one resumable scan."""
    state = _scan_jsonl(path, _USAGE_CACHE,
                        (b'"usage"', b'"compact_boundary"',
                         b'"isCompactSummary"', b"Set model to"),
                        _scan_usage, _USAGE_START)
    if state is None:
        return 0, 0, None
    last, window, floor, _, summary, kept = state[0]
    used = floor + (kept or summary // 4) if summary >= 0 and floor else last
    _turn, at, ttl, model, cold, pick, pick_at = state[1]
    reading = (prompt_cache.CacheReading(at, ttl, model_display(model), cold,
                                         pick, pick_at)
               if at and ttl else None)
    # A real turn that overflowed the sized window proves the larger beta
    # is active. Compaction changes the reading, not the window.
    return used, 1_000_000 if last > window else window, reading


# _scan_usage's state: the context reading, then the prompt cache one
_USAGE_START = ((0, 0, 0, False, -1, 0), (None, 0.0, 0, "", False, "", 0.0))


def _scan_usage(records, state):
    # Keep the real reading separate from the estimate. The floor is the
    # smallest prompt before the first compaction. Summary is a character
    # count since the boundary (-1 for none), kept is its postTokens.
    last, window, floor, compacted, summary, kept = state[0]
    # The last turn's message id, when it began, its cache lifetime and its
    # model. Then what happened since it: a compaction, a /model pick.
    turn, at, ttl, model, cold, pick, pick_at = state[1]
    for rec in records:
        if rec.get("isSidechain"):
            continue  # a sub-agent's context, not this conversation's
        if (rec.get("type") == "system"
                and rec.get("subtype") == "compact_boundary"):
            summary, compacted, cold = 0, True, True
            post = (rec.get("compactMetadata") or {}).get("postTokens")
            kept = post if isinstance(post, int) and post > 0 else 0
            continue
        msg = rec.get("message") or {}
        if rec.get("isCompactSummary"):
            if summary >= 0:
                summary += len(_message_text(rec))
            continue
        usage = msg.get("usage")
        if not isinstance(usage, dict):
            # the same record _scan_model_effort reads the pick from
            said = msg.get("content")
            if isinstance(said, str) and "Set model to" in said:
                picked = _parse_set_model(said)[0]
                if picked:
                    pick, pick_at = picked, _record_epoch(rec)
            continue
        # `or 0`: a gateway can write null for a count it doesn't report
        prompt = ((usage.get("input_tokens") or 0)
                  + (usage.get("cache_creation_input_tokens") or 0)
                  + (usage.get("cache_read_input_tokens") or 0))
        total = prompt + (usage.get("output_tokens") or 0)
        if total <= 0:
            continue
        last = total
        window = context_window_for(msg.get("model", ""))
        if prompt > 0 and not compacted:
            floor = min(floor, prompt) if floor else prompt
        summary = -1   # a real reading supersedes any estimate
        # one turn is several records (a block each) with one id.
        # The first is the nearest to when the cache was renewed
        if msg.get("id") is None or msg.get("id") != turn:
            turn, at = msg.get("id"), _record_epoch(rec)
        ttl = prompt_cache.split_ttl(usage, ttl)
        model = msg.get("model", "")
        cold, pick, pick_at = False, "", 0.0
    return ((last, window, floor, compacted, summary, kept),
            (turn, at, ttl, model, cold, pick, pick_at))


def _parse_varint(data: bytes, pos: int) -> tuple[int | None, int]:
    """Decode a variable-length integer from protobuf byte stream."""
    res = 0
    shift = 0
    while pos < len(data):
        b = data[pos]
        pos += 1
        res |= (b & 0x7f) << shift
        shift += 7
        if not (b & 0x80):
            return res, pos
    return None, pos


def _parse_proto(data: bytes) -> list[tuple[int, int, bytes | int]]:
    """Decode raw protobuf stream into list of (field_num, wire_type, value)."""
    pos = 0
    items = []
    while pos < len(data):
        key, pos = _parse_varint(data, pos)
        if key is None:
            break
        field_num = key >> 3
        wire_type = key & 0x7
        if wire_type == 0:  # Varint
            val, pos = _parse_varint(data, pos)
            if val is None:
                break
            items.append((field_num, wire_type, val))
        elif wire_type == 2:  # Length-delimited (bytes / string / submessage)
            length, pos = _parse_varint(data, pos)
            if length is None or pos + length > len(data):
                break
            items.append((field_num, wire_type, data[pos:pos+length]))
            pos += length
        elif wire_type == 1:  # 64-bit fixed
            pos += 8
        elif wire_type == 5:  # 32-bit fixed
            pos += 4
        else:
            break
    return items


def _extract_gemini_db_metadata(path: str) -> tuple[str, int]:
    """Extract (raw_model_name, context_tokens) from Gemini SQLite database."""
    try:
        import sqlite3
        conn = sqlite3.connect(path)
        cur = conn.cursor()
        cur.execute('SELECT data FROM gen_metadata ORDER BY idx DESC LIMIT 25;')
        rows = cur.fetchall()
        conn.close()
        for (row_data,) in rows:
            if not row_data:
                continue
            data = bytes(row_data)
            top = _parse_proto(data)
            for fnum, wire_type, fval in top:
                if fnum == 1 and isinstance(fval, bytes):
                    f1_items = _parse_proto(fval)
                    model = ""
                    tokens = 0
                    for snum, swire, sval in f1_items:
                        if snum == 19 and isinstance(sval, bytes):
                            model = sval.decode("utf-8", "replace").strip()
                        elif snum == 4 and isinstance(sval, bytes):
                            sub4 = _parse_proto(sval)
                            for n, _, v in sub4:
                                if n == 5 and isinstance(v, int):
                                    tokens = v
                    if tokens > 0 or model:
                        return (model, tokens)
    except Exception:
        pass
    return ("", 0)


def latest_gemini_token_usage(cwd: str, session_id: str) -> tuple[int, int]:
    """Context-window occupancy of Gemini session, as (used_tokens, window_tokens).
    Reads the latest token count from Gemini's sqlite conversation database.
    Returns (0, 0) when no usage data is found."""
    if not session_id:
        return (0, 0)
    from . import session_sync
    db_path = os.path.join(session_sync.gemini_dir(), "conversations", f"{session_id}.db")
    return _read_gemini_db_token_usage(db_path)


def _read_gemini_db_token_usage(path: str) -> tuple[int, int]:
    try:
        st = os.stat(path)
    except OSError:
        return (0, 0)
    cached = _GEMINI_USAGE_CACHE.get(path)
    if cached and cached[0] == st.st_mtime and cached[1] == st.st_size:
        return (cached[2], cached[3])
    used, window = 0, 1_000_000
    try:
        model, tokens = _extract_gemini_db_metadata(path)
        if tokens > 0:
            used = tokens
            if "pro" in model.lower():
                window = 2_000_000
            elif "flash" in model.lower():
                window = 1_000_000
            if used > window:
                window = 2_000_000
    except Exception:
        return (cached[2], cached[3]) if cached else (0, 0)
    _GEMINI_USAGE_CACHE[path] = (st.st_mtime, st.st_size, used, window)
    return (used, window)


_GEMINI_MODEL_MAP = {
    "gemini-4-hydrogen": "Gemini 4 Hydrogen",
    "gemini-4-carbon": "Gemini 4 Carbon",
    "gemini-4-argon": "Gemini 4 Argon",
    "gemini-4-neon": "Gemini 4 Neon",
    "gemini-3.8-flash": "Gemini 3.8 Flash",
    "gemini-3.7-flash-control": "Gemini 3.7 Flash",
    "gemini-3.7-flash": "Gemini 3.7 Flash",
    "gemini-3.6-flash": "Gemini 3.6 Flash",
    "gemini-3.5-flash": "Gemini 3.5 Flash",
    "gemini-3.1-pro": "Gemini 3.1 Pro",
    "claude-sonnet-4-6": "Claude Sonnet 4.6",
    "claude-opus-4-6-thinking": "Claude Opus 4.6",
    "gpt-oss-120b-medium": "GPT-OSS 120B",
}


def parse_gemini_model_effort(raw: str) -> tuple[str, str]:
    """Split a raw Gemini model string into (model_display, effort).
    'Gemini 3.8 Flash (High)' -> ('Gemini 3.8 Flash', 'high')
    'gemini-3.8-flash-high' -> ('Gemini 3.8 Flash', 'high')
    'gemini-4-hydrogen-xhigh' -> ('Gemini 4 Hydrogen', 'xhigh')
    'gemini-3.7-flash-control' -> ('Gemini 3.7 Flash', '')
    'Claude Sonnet 4.6 (Thinking)' -> ('Claude Sonnet 4.6', 'thinking')
    """
    raw = (raw or "").strip()
    if not raw:
        return ("", "")
    eff = ""
    m_eff = re.search(r"\((XHigh|High|Medium|Low|Thinking)\)", raw,
                      re.IGNORECASE)
    if m_eff:
        eff = m_eff.group(1).lower()
        core = raw[:m_eff.start()].strip()
    else:
        m_slug = re.search(r"-(xhigh|high|medium|low|thinking)$", raw, re.IGNORECASE)
        if m_slug:
            eff = m_slug.group(1).lower()
            core = raw[:m_slug.start()].strip()
        elif "thinking" in raw.lower():
            eff = "thinking"
            core = raw
        else:
            core = raw

    c_lower = core.lower()
    for key, disp in _GEMINI_MODEL_MAP.items():
        if key in c_lower:
            return (disp, eff)
    return (core, eff)


def latest_gemini_model_effort(cwd: str, session_id: str) -> tuple[str, str, str]:
    """Live model, effort, and permission mode for a Gemini/agy agent.
    Combines settings.json defaults, live SQLite gen_metadata, and transcript.jsonl
    USER_SETTINGS_CHANGE / /plan records. Cached by (mtime, size)."""
    if not session_id:
        return ("", "", "")
    from . import providers, session_sync
    base = session_sync.gemini_dir()
    db_path = os.path.join(base, "conversations", f"{session_id}.db")
    tpath = os.path.join(base, "brain", session_id, ".system_generated", "logs", "transcript.jsonl")

    st_db = None
    try:
        if os.path.isfile(db_path):
            st_db = os.stat(db_path)
    except OSError:
        pass

    cached = _GEMINI_MODEL_CACHE.get(session_id)
    if st_db and cached and cached[0] == st_db.st_mtime and cached[1] == st_db.st_size:
        return (cached[2], cached[3], cached[4])

    sett = providers.gemini_user_default_settings()
    def_raw_model = sett.get("model", "")
    def_model, def_effort = parse_gemini_model_effort(def_raw_model)

    mode = ""
    if sett.get("skipPermissionChecks") or sett.get("toolExecutionPolicy") == "always-proceed":
        mode = "bypass"
    elif sett.get("agentMode") or sett.get("defaultMode"):
        raw_mode = sett.get("agentMode") or sett.get("defaultMode")
        mode = providers.gemini_permission_mode_display(raw_mode)

    live_model = ""
    live_effort = ""
    if st_db:
        raw_model, _ = _extract_gemini_db_metadata(db_path)
        if raw_model:
            parsed_m, parsed_e = parse_gemini_model_effort(raw_model)
            live_model = parsed_m
            if parsed_e:
                live_effort = parsed_e

    if os.path.isfile(tpath):
        try:
            with open(tpath, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    rec = json.loads(line)
                    content = rec.get("content", "")
                    if "USER_SETTINGS_CHANGE" in content:
                        m = re.search(r"Model Selection[^\n]+?from\s+.*?to\s+(.+?)(?:\.\s+[A-Z]|\.\n|\n|<|$)", content)
                        if m:
                            tm, te = parse_gemini_model_effort(m.group(1))
                            if tm:
                                live_model = tm
                            if te:
                                live_effort = te
                    if rec.get("type") == "USER_INPUT" and "/plan" in content:
                        mode = "plan"
        except Exception:
            pass

    final_model = live_model or def_model or ""
    final_effort = live_effort or def_effort or ""
    final_mode = mode or "auto"

    if st_db:
        _GEMINI_MODEL_CACHE[session_id] = (st_db.st_mtime, st_db.st_size, final_model, final_effort, final_mode)
    return (final_model, final_effort, final_mode)


def model_display(raw: str) -> str:
    """A concrete model id or alias as a short human label: claude-opus-5 ->
    'Opus 5', claude-opus-4-8 -> 'Opus 4.8', claude-haiku-4-5-20251001 ->
    'Haiku 4.5', claude-sonnet-5[1m] -> 'Sonnet 5 (1M)', 'opus' -> 'Opus'.
    Names Claude already prints in friendly form (from a /model announcement)
    pass through, only trimmed. "" stays ""."""
    text = (raw or "").strip()
    if not text:
        return ""
    lowered = text.lower()
    big = "[1m]" in lowered or lowered.endswith("-1m")
    core = lowered.replace("[1m]", "").rstrip()
    m = _MODEL_ID_RE.match(core)
    if m:
        family, major, minor = m.group(1).title(), m.group(2), m.group(3)
        # a trailing 8-digit group is a release date (claude-haiku-4-5-20251001),
        # not a version component
        version = f"{major}.{minor}" if minor and len(minor) <= 2 else major
        return f"{family} {version}" + (" (1M)" if big else "")
    if core in ("opus", "sonnet", "haiku", "fable"):
        return core.title() + (" (1M)" if big else "")
    if core == "opusplan":
        return "Opus Plan" + (" (1M)" if big else "")
    # already friendly ("Opus 4.8 (1M context)"): only shorten the window note
    return text.replace("(1M context)", "(1M)").strip()


def claude_model_label(raw: str) -> str:
    """A Claude --model value or saved /model pick as the New Agent picker
    labels it: "opus" -> "Opus 5.6", where `model_display` says only "Opus".
    The card seeds its chip with this, so a fresh card names the same model
    the dialog did and the transcript will. A "[1m]" pick names the same
    model as the bare alias, and a label's own note in brackets is left out.
    "" for nothing picked or "default" (the CLI's own choice)."""
    from . import providers
    text = (raw or "").strip()
    if not text or text.lower() == "default":
        # before the fallback: model_display would show "default" verbatim
        return ""
    return providers.claude_picker_label(text) or model_display(text)


def latest_model_effort(cwd: str, session_id: str) -> tuple[str, str, str]:
    """What this conversation is running with RIGHT NOW, as
    (model_display, effort, permission_mode). All three can change mid-session
    (/model, /effort, Shift+Tab), so neither the launch flags nor a single
    record kind is enough; the sources are merged in file order, last one wins:

      * every assistant record carries `message.model` and a top-level `effort`
        (ground truth, but only as of the last turn);
      * `/model` and `/effort` append a <local-command-stdout> user record the
        instant the user picks, which is what makes an idle agent's switch
        visible without waiting for a turn;
      * the permission mode rides on every user prompt record as a top-level
        `permissionMode`, AND on a dedicated `{"type":"permission-mode"}`
        record Claude appends as soon as Shift+Tab changes it (again, the part
        that shows an idle agent's switch). Its token is the CLI's INTERNAL
        name, which is not always a launch flag ("default"); translating that
        is providers.normalize_permission_mode's job, not this reader's.

    Sub-agent sidechains are skipped (they run their own model) and so is the
    `<synthetic>` pseudo-model. ("", "", "") when there is no file / no
    evidence. Cached by (mtime,size); never raises."""
    if not session_id or not cwd:
        return ("", "", "")
    return _read_model_effort(transcript_path(cwd, session_id))


def _read_model_effort(path: str) -> tuple[str, str, str]:
    try:
        st = os.stat(path)
    except OSError:
        return ("", "", "")
    cached = _MODEL_CACHE.get(path)
    if cached and cached[0] == st.st_mtime and cached[1] == st.st_size:
        return (cached[2], cached[3], cached[4])
    try:
        model, effort, mode = _scan_model_effort(
            _tail_lines(path, _MODEL_TAIL_BYTES))
        if not model and st.st_size > _MODEL_TAIL_BYTES:
            # nothing in the tail (a long stretch of tool output, say): pay for
            # the full scan once, then the cache holds until the file changes
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                model, effort, mode = _scan_model_effort(fh)
    except OSError:
        return (cached[2], cached[3], cached[4]) if cached else ("", "", "")
    _MODEL_CACHE[path] = (st.st_mtime, st.st_size, model, effort, mode)
    return (model, effort, mode)


def has_tool_use(path: str, tool_use_id: str,
                 anchor: int | None = None) -> bool | None:
    """Whether the transcript at `path` holds the tool call `tool_use_id`:
    True or False, or None when the file can't be read. See scan_tool_use."""
    return scan_tool_use(path, tool_use_id, anchor)[0]


def scan_tool_use(path: str, tool_use_id: str, anchor: int | None = None,
                  start: int | None = None) -> tuple[bool | None, int]:
    """(found, resume) for the tool call `tool_use_id` in the transcript at
    `path`. found is True or False, or None when the file can't be read. A
    plain byte search for the call block's own `"id":"<tool_use_id>"`
    (compact JSON, as Claude writes it). Hook and result records name the id
    under other keys (toolUseID, tool_use_id), so they never count as the
    call.

    The first search runs from _TOOL_USE_TAIL_BYTES before `anchor` (the
    file's size when the hook ran, or its current size) to the end, so
    whatever Claude appends after the call stays in range. Pass the returned
    `resume` as `start` on the next poll to search only what was appended
    since, with enough overlap to catch a match split across the two reads.
    The manager polls a pending prompt every tick on the GUI thread, so a
    full 4 MiB read each time would add up."""
    needle = b'"id":' + json.dumps(tool_use_id).encode("utf-8")
    try:
        with open(path, "rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            if start is None:
                end = size if anchor is None else min(anchor, size)
                start = max(0, end - _TOOL_USE_TAIL_BYTES)
            fh.seek(min(start, size))
            data = fh.read()
    except OSError:
        return None, start or 0
    resume = max(start, min(start, size) + len(data) - len(needle) + 1)
    return needle in data, resume


def subagent_transcript(parent_path: str, agent_id: str) -> str:
    """The transcript Claude writes for sub-agent `agent_id` of the
    conversation whose transcript is `parent_path`, or "" while there is
    none. Claude keeps it at <conversation>/subagents/agent-<id>.jsonl,
    beside <conversation>.jsonl, and puts some agents one or more folders
    further down (2.1.317), so a miss at the top searches below. A fork run
    without a transcript has none at all: Claude's prompt suggestion, which
    can fire a PreToolUse hook for a call it then denies (see
    WorkspaceManager._confirm_tool_prompts). `agent_id` must already be a
    plain name (session_hook._plain_id)."""
    stem, ext = os.path.splitext(parent_path)
    if ext != ".jsonl" or not agent_id:
        return ""
    base = os.path.join(stem, "subagents")
    name = f"agent-{agent_id}.jsonl"
    direct = os.path.join(base, name)
    if os.path.isfile(direct):
        return direct
    for root, _dirs, files in os.walk(base):
        if name in files:
            return os.path.join(root, name)
    return ""


# How long a sub-agent may sit silent and unfinished before it stops counting
# as running. A crash or an older Claude can leave one unfinished for good
# (20 of 64 metas on one machine have no `finished` key), so the hold needs an
# end, and that end has to outlast the plan's 5-hour limit: one real sub-agent
# sat 7036 s on "You've hit your session limit", then carried on. The other
# 63 never went quiet for more than 103 s.
SUBAGENT_SILENT_S = 6 * 3600.0
# Claude deletes a recurring cron job after this long (CronCreate's own docs)
CRON_EXPIRE_S = 7 * 86400.0
_TIMER_NEEDLES = (b'"name":"CronCreate"', b'"name":"CronDelete"',
                  b'"name":"ScheduleWakeup"')
_TIMER_CACHE: dict[str, tuple] = {}


def transcript_size(path: str) -> int:
    """The transcript's size now, 0 while it has none."""
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _subagent_files(parent_path: str) -> list[tuple[str, float | None]]:
    """(path, last write) of every sub-agent transcript of the conversation
    at `parent_path`, in any depth of folder (2.1.317). The time is None for
    one that exists and can't be read. A folder or file that is simply gone
    is no entry."""
    stem, ext = os.path.splitext(parent_path)
    if ext != ".jsonl":
        return []
    found: list[tuple[str, float | None]] = []

    def failed(err: OSError) -> None:
        if not isinstance(err, FileNotFoundError):
            found.append((str(err.filename or stem), None))

    for root, _dirs, files in os.walk(os.path.join(stem, "subagents"),
                                      onerror=failed):
        for name in files:
            if name.startswith("agent-") and name.endswith(".jsonl"):
                path = os.path.join(root, name)
                try:
                    found.append((path, os.path.getmtime(path)))
                except FileNotFoundError:
                    pass
                except OSError:
                    found.append((path, None))
    return found


def working_subagents(parent_path: str, since: float, now: float,
                      grace: float) -> list[str]:
    """What a stop of Claude would end: the sub-agents of the conversation
    at `parent_path` still at work, by description. They run inside
    claude.exe, so the job shows no process for them, and Claude's own trace
    is the only sign: <agent>.meta.json has no `finished` key while one
    runs, and `"finished":true` once it ends.

    One counts if its transcript moved in the last `grace` seconds, finished
    or not, since Claude answers a finished one with no submit. It also
    counts while it has not finished, wrote during this launch (`since`,
    what an earlier run left unfinished is dead) and has not been silent for
    SUBAGENT_SILENT_S. A missing or unreadable meta reads as not finished,
    and a transcript that can't be read counts."""
    found = []
    for path, written in _subagent_files(parent_path):
        if written is None:
            found.append(f"unreadable {os.path.basename(path)}")
            continue
        age = now - written
        if age >= grace and (written < since or age >= SUBAGENT_SILENT_S):
            continue
        meta = _subagent_meta(path)
        if age < grace or meta.get("finished") is not True:
            found.append(str(meta.get("description")
                             or os.path.basename(path)[6:-6]))
    return found


def _subagent_meta(transcript: str) -> dict:
    try:
        with open(transcript[:-len(".jsonl")] + ".meta.json", "r",
                  encoding="utf-8") as fh:
            meta = json.load(fh)
    except (OSError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def pending_timers(path: str, start: int, since: float, now: float,
                   grace: float) -> list[str]:
    """What a stop of Claude would cancel: the cron jobs and wakeups set
    during this launch (`since`) that are still to fire, in the conversation
    at `path` (read from byte `start`, where it stood at launch) or by one
    of its sub-agents. Claude keeps them in memory only ("gone when Claude
    exits", CronCreate's docs, and `durable` has no effect), so a stop loses
    them with no trace, and a resume can't bring them back. A one-shot job
    counts until `grace` past the `nextFireAt` Claude recorded, a recurring
    one until it expires, a wakeup until `grace` past its delay. A job whose
    result can't be read counts until it would expire, and a transcript
    that can't be read counts as a timer."""
    files = [(path, start)] + [
        (sub, 0) for sub, written in _subagent_files(path)
        if written is not None and written >= since]
    jobs, wakeups, deleted = [], [], set()
    for name, offset in files:
        read = _read_timers(name, offset)
        if read is None:
            return [f"unreadable {os.path.basename(name)}"]
        jobs += read[0]
        wakeups += read[1]
        deleted |= read[2]
    pending = []
    for job in jobs:
        if job["made"] < since or job["id"] in deleted:
            continue
        ends = (job["fire"] + grace if job["fire"] and not job["recurring"]
                else job["made"] + CRON_EXPIRE_S)
        if now < ends:
            pending.append(f"cron {job['id'] or job['cron']}")
    if any(made >= since and now < fire + grace for made, fire in wakeups):
        pending.append("wakeup")
    return pending


def _read_timers(path: str, start: int) -> tuple | None:
    """(cron jobs, wakeups as [(made, fire)], deleted job ids) from one
    transcript, from byte `start`, or None when it can't be read. A file
    that isn't there yet holds none. Reads line by line from `start`, so a
    47 MB conversation costs only what this launch added to it, and only
    when that changed. A delete, or a wakeup replacing the last one, takes
    effect only once its result says it worked: a failed call leaves what
    was there alive. A wakeup with no result yet counts. Never raises."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return [], [], set()
    except OSError:
        return None
    stamp = (start, st.st_mtime, st.st_size)
    cached = _TIMER_CACHE.get(path)
    if cached and cached[0] == stamp:
        return cached[1]
    jobs: dict[str, dict] = {}
    deletes: dict[str, str] = {}
    deleted: set[str] = set()
    calls: dict[str, tuple | None] = {}     # wakeups with no result yet
    wakeup = None
    needles = list(_TIMER_NEEDLES)
    try:
        with open(path, "rb") as fh:
            fh.seek(start)
            for raw in fh:
                if not any(n in raw for n in needles):
                    continue
                try:
                    rec = json.loads(raw)
                except ValueError:
                    continue
                msg = rec.get("message") if isinstance(rec, dict) else None
                blocks = msg.get("content") if isinstance(msg, dict) else None
                if not isinstance(blocks, list):
                    continue
                made = _record_epoch(rec) or st.st_mtime
                for block in blocks:
                    if not isinstance(block, dict):
                        continue
                    call = str(block.get("tool_use_id") or block.get("id"))
                    if block.get("type") == "tool_result":
                        result = rec.get("toolUseResult")
                        if call in deletes and not block.get("is_error"):
                            deleted.add(deletes[call])
                        elif call in calls:
                            asked = calls.pop(call)
                            if not block.get("is_error"):
                                wakeup = asked
                        elif call not in jobs:
                            pass
                        elif block.get("is_error"):
                            del jobs[call]
                        elif isinstance(result, dict):
                            fire = result.get("nextFireAt")
                            jobs[call]["id"] = str(result.get("id") or "")
                            jobs[call]["fire"] = (
                                fire / 1000.0
                                if isinstance(fire, (int, float)) else 0.0)
                    elif block.get("type") == "tool_use":
                        args = block.get("input")
                        args = args if isinstance(args, dict) else {}
                        name = block.get("name")
                        if name == "CronCreate":
                            jobs[call] = {
                                "made": made, "id": "", "fire": 0.0,
                                "cron": str(args.get("cron") or ""),
                                "recurring": args.get("recurring") is not False}
                            needles.append(call.encode("utf-8"))
                        elif name == "CronDelete":
                            deletes[call] = str(args.get("id"))
                            needles.append(call.encode("utf-8"))
                        elif name == "ScheduleWakeup":
                            delay = args.get("delaySeconds")
                            delay = (delay if isinstance(delay, (int, float))
                                     else 3600)
                            calls[call] = (None if args.get("stop")
                                           else (made, made + delay))
                            needles.append(call.encode("utf-8"))
    except OSError:
        return None
    parsed = (list(jobs.values()),
              [w for w in (wakeup, *calls.values()) if w], deleted)
    _TIMER_CACHE[path] = (stamp, parsed)
    return parsed


def latest_cli_version(cwd: str, session_id: str) -> str:
    """The Claude Code version that last wrote this conversation: every record
    carries a top-level `version` ("2.1.316"). "" when there is no file or no
    such record. Reads only the tail; never raises."""
    if not session_id or not cwd:
        return ""
    try:
        lines = _tail_lines(transcript_path(cwd, session_id), 64 * 1024)
    except OSError:
        return ""
    for line in reversed(lines):
        if '"version"' not in line:
            continue
        try:
            version = json.loads(line).get("version")
        except (ValueError, AttributeError):
            continue
        if isinstance(version, str) and version:
            return version
    return ""


def _tail_lines(path: str, limit: int) -> list[str]:
    """The last `limit` bytes of `path` as whole lines (a leading partial line
    is dropped, since it cannot be parsed anyway)."""
    with open(path, "rb") as fh:
        size = fh.seek(0, os.SEEK_END)
        start = max(0, size - limit)
        fh.seek(start)
        data = fh.read()
    if start:
        cut = data.find(b"\n")
        data = data[cut + 1:] if cut >= 0 else b""
    return data.decode("utf-8", "replace").splitlines()


def _scan_model_effort(lines) -> tuple[str, str, str]:
    model = effort = mode = ""
    for line in lines:
        is_turn = '"assistant"' in line
        is_pick = "Set model to" in line or "Set effort level to" in line
        is_mode = '"permissionMode"' in line
        if not (is_turn or is_pick or is_mode):
            continue  # cheap prefilter before the JSON parse
        try:
            rec = json.loads(line)
        except ValueError:
            continue  # a partial last line while Claude is writing
        if rec.get("isSidechain"):
            continue  # a sub-agent's model, not this conversation's
        # the permission mode rides on ordinary records rather than having a
        # record kind of its own, so it is read before the type dispatch: a
        # user prompt carries the mode it was submitted under, and a bare
        # {"type":"permission-mode"} record marks a Shift+Tab as it happens
        current = rec.get("permissionMode")
        if isinstance(current, str) and current:
            mode = current
        if rec.get("type") == "assistant":
            raw = ((rec.get("message") or {}).get("model") or "")
            if raw and not raw.startswith("<"):   # skip the <synthetic> model
                model = model_display(raw)
            if rec.get("effort"):
                effort = str(rec["effort"])
            continue
        content = (rec.get("message") or {}).get("content")
        if not isinstance(content, str):
            continue
        picked, with_effort = _parse_set_model(content)
        if picked:
            model = picked
        if with_effort:
            effort = with_effort
        m = _SET_EFFORT_RE.search(_ANSI_RE.sub("", content))
        if m:
            effort = m.group(1).lower()
    return (model, effort, mode)


def codex_home() -> str:
    """Codex's local state directory (CODEX_HOME or ~/.codex)."""
    return os.path.expandvars(os.path.expanduser(
        os.environ.get("CODEX_HOME") or "~/.codex"))


def latest_codex_title(session_id: str) -> str:
    """The latest usable generated or manual name in Codex's resume index."""
    if not session_id:
        return ""
    path = os.path.join(codex_home(), "session_index.jsonl")
    cached = _CODEX_TITLE_CACHE.get(path)
    try:
        st = os.stat(path)
        stamp = (st.st_mtime_ns, st.st_size)
        if cached and cached[:2] == stamp:
            return cached[2].get(session_id, "")
        titles = {}
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue  # Codex may still be appending the last row
                if not isinstance(row, dict):
                    continue
                sid, name = row.get("id"), row.get("thread_name")
                if isinstance(sid, str) and isinstance(name, str):
                    title = _codex_summary_line(name)
                    if title:
                        titles[sid] = title
        _CODEX_TITLE_CACHE[path] = (*stamp, titles)
        return titles.get(session_id, "")
    except FileNotFoundError:
        _CODEX_TITLE_CACHE.pop(path, None)
        return ""
    except OSError:
        return cached[2].get(session_id, "") if cached else ""


def _codex_summary_line(text: str) -> str:
    text = " ".join(text.split())
    return text[:237].rstrip() + "..." if len(text) > 240 else text


def codex_user_defaults() -> tuple[str, str]:
    """Read Codex's configured default model and reasoning effort, if set."""
    path = os.path.join(codex_home(), "config.toml")
    try:
        import tomllib
        with open(path, "rb") as f:
            config = tomllib.load(f)
        return (str(config.get("model") or ""),
                str(config.get("model_reasoning_effort") or ""))
    except (OSError, ValueError, ImportError):
        return ("", "")


def latest_codex_session(cwd: str, started_at: float,
                         excluded: set[str] | None = None) -> tuple[str, str]:
    """Find the rollout created for a running Codex terminal.

    Codex does not accept a caller-supplied session id, so correlate its
    rollout metadata by cwd and creation time. The session id is then pinned
    in the same transient session field used by the other provider readers.
    A zero start time requests legacy restore recovery by latest cwd session.
    """
    if not cwd:
        return ("", "")
    excluded = excluded or set()
    root = os.path.join(codex_home(), "sessions")
    if started_at > 0:
        now = datetime.now(timezone.utc)
        # A Codex thread can start in the previous UTC date near midnight.
        dirs = [(now - timedelta(days=i)).strftime("%Y/%m/%d")
                for i in range(2)]
        paths = (path for day in dirs for path in
                 glob.glob(os.path.join(root, day, "rollout-*.jsonl")))
    else:
        # A running card with no saved id is an older AI Hive session whose
        # first rollout poll was missed. Recover from Codex's full history.
        paths = glob.iglob(os.path.join(root, "**", "rollout-*.jsonl"),
                           recursive=True)
    candidates = []
    normalized_cwd = os.path.normcase(os.path.normpath(cwd))
    for path in paths:
        try:
            mtime = os.path.getmtime(path)
            if started_at > 0 and mtime < started_at - 20:
                continue
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                first = json.loads(f.readline())
            payload = first.get("payload", {})
            # Codex rollout files put cwd/id directly in payload. Accept the
            # older nested shape too, so a format change cannot strand cards.
            meta = payload.get("meta", payload)
            sid = str(meta.get("id") or meta.get("session_id") or "")
            rec_cwd = meta.get("cwd", "")
            if (first.get("type") != "session_meta" or not sid or
                    sid in excluded or not rec_cwd or
                    os.path.normcase(os.path.normpath(rec_cwd)) != normalized_cwd):
                continue
            stamp = meta.get("timestamp") or first.get("timestamp") or ""
            try:
                created = datetime.fromisoformat(
                    stamp.replace("Z", "+00:00")).timestamp()
            except (ValueError, TypeError):
                created = mtime
            if started_at > 0 and created < started_at - 20:
                continue
            # Fresh launches pick the rollout closest to their start edge;
            # legacy restore recovery chooses Codex's newest cwd session.
            rank = abs(created - started_at) if started_at > 0 else -created
            candidates.append((rank, created, sid, path))
        except (OSError, ValueError, TypeError):
            continue
    if not candidates:
        return ("", "")
    _, _, sid, path = min(candidates)
    _CODEX_PATHS[sid] = path
    return (sid, path)


def _codex_rollout_path(session_id: str) -> str:
    """The rollout file of one Codex thread, or "" when it is not on disk.
    _CODEX_PATHS only lasts for this AI Hive process. Codex names rollout
    files with the thread id, so a restored pin can be resolved directly even
    when its conversation started days ago."""
    if not session_id:
        return ""
    path = _CODEX_PATHS.get(session_id, "")
    if path and os.path.isfile(path):
        return path
    import time
    missed = _CODEX_MISSES.get(session_id)
    if missed is not None and time.monotonic() - missed < _CODEX_MISS_S:
        return path
    root = os.path.join(codex_home(), "sessions")
    matches = glob.glob(os.path.join(
        root, "**", f"rollout-*-{glob.escape(session_id)}.jsonl"),
        recursive=True)

    def mtime(p: str) -> float:
        try:
            return os.path.getmtime(p)
        except OSError:
            return -1.0     # deleted between the glob and here
    newest = max(matches, key=mtime, default="")
    if not newest or mtime(newest) < 0:
        _CODEX_MISSES[session_id] = time.monotonic()
        return path
    _CODEX_MISSES.pop(session_id, None)
    _CODEX_PATHS[session_id] = newest
    return newest


def codex_reply_times(session_id: str) -> list[tuple[float, str]]:
    """Every finished reply in this Codex conversation as (epoch, final text),
    oldest first. Codex closes each turn with an event_msg/task_complete record
    that carries the turn's last message and when it completed, which is the
    same fact claude's transcript gives reply_times(). A turn that ended with
    no message (an interrupt) has nothing on screen to anchor to and is
    skipped. Cached by (mtime, size), and a rollout that grew is read from
    where the last read stopped: a card asks for this while Codex works, and
    a rollout runs to tens of MB. Never raises."""
    path = _codex_rollout_path(session_id)
    if not path:
        return []
    try:
        st = os.stat(path)
    except OSError:
        return []
    cached = _CODEX_REPLY_CACHE.get(path)
    if cached and cached[0] == st.st_mtime and cached[1] == st.st_size:
        return list(cached[2])
    out: list[tuple[float, str]] = []
    offset = 0
    try:
        with open(path, "rb") as fh:
            if cached and cached[3] > 0 and cached[1] < st.st_size:
                # only a file that grew and still holds a line end where the
                # last read stopped was appended to rather than written anew
                fh.seek(cached[3] - 1)
                if fh.read(1) == b"\n":
                    out, offset = list(cached[2]), cached[3]
            fh.seek(offset)
            for raw in fh:
                if not raw.endswith(b"\n"):
                    # half a record, still being written, unless it parses
                    try:
                        json.loads(raw)
                    except ValueError:
                        break
                offset += len(raw)
                if b'"task_complete"' not in raw:
                    continue
                line = raw.decode("utf-8", "replace")
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                payload = rec.get("payload") or {}
                if (rec.get("type") != "event_msg"
                        or payload.get("type") != "task_complete"):
                    continue
                text = str(payload.get("last_agent_message") or "").strip()
                when = _record_epoch(rec)
                done = payload.get("completed_at")
                if isinstance(done, (int, float)) and done > 0:
                    when = float(done)
                if text and when:
                    out.append((when, text))
    except OSError:
        return list(cached[2]) if cached else []
    _CODEX_REPLY_CACHE[path] = (st.st_mtime, st.st_size, list(out), offset)
    return out


def codex_limit_cut_off(session_id: str) -> dict | None:
    """Whether this Codex conversation ended on a usage-limit cut-off, in
    `limit_cut_off`'s shape, or None when nothing on disk can say.

    Codex closes the turn its limit stopped with a task_complete record whose
    error is `usage_limit_exceeded`, holding the message it draws. That is
    what AI Hive goes by, because the screen stopped being readable: Codex
    0.180 paints every row with a cursor jump and no line end, and repaints
    old rows as the conversation scrolls, so its message is neither at the
    start of a line nor new when it arrives (an agent sat on a spent limit
    unflagged on 2026-12-27).

    Only the LAST turn record counts. `carried_on_at` is when the newest turn
    began, when that turn is open or ended any other way: /status and the
    like start no turn, so it is proof of work after an older cut-off.

    Reads back from the end, since records can follow the turn's end (a
    background command finishing) and a rollout runs to tens of MB. Cached
    by (mtime, size). Never raises."""
    path = _codex_rollout_path(session_id)
    if not path:
        return None
    try:
        st = os.stat(path)
        cached = _CODEX_LIMIT_CACHE.get(path)
        if cached and cached[:2] == (st.st_mtime, st.st_size):
            return cached[2]
        found, span = None, _CODEX_LIMIT_TAIL
        with open(path, "rb") as fh:
            while found is None:
                start = max(0, st.st_size - span)
                fh.seek(start)
                lines = fh.read(st.st_size - start).split(b"\n")
                # the first line of a partial read is cut
                found = _codex_last_turn(lines[1:] if start else lines)
                if not start or span >= _CODEX_LIMIT_TAIL_MAX:
                    break
                span *= 4
    except OSError:
        return None
    _CODEX_LIMIT_CACHE[path] = (st.st_mtime, st.st_size, found)
    return found


def _codex_last_turn(lines: list[bytes]) -> dict | None:
    """The verdict of the last turn record in `lines`, None without one."""
    for raw in reversed(lines):
        if (b'"task_complete"' not in raw and b'"task_started"' not in raw
                and b'"turn_aborted"' not in raw):
            continue
        try:
            rec = json.loads(raw)
        except ValueError:
            continue            # still being written
        payload = rec.get("payload") if isinstance(rec, dict) else None
        if not isinstance(payload, dict) or rec.get("type") != "event_msg":
            continue
        kind = payload.get("type")
        if kind not in ("task_complete", "task_started", "turn_aborted"):
            continue            # a record that only quotes one
        at = _record_epoch(rec)
        error = payload.get("error")
        if (kind == "task_complete" and isinstance(error, dict)
                and error.get("codex_error_info") == "usage_limit_exceeded"):
            banner = " ".join(str(error.get("message") or "").split())
            return _no_cut_off(
                cut_off=True, at=at, banner=banner, window="usage",
                resets_at=limit_banner.codex_reset_at(banner, at) or 0.0,
                exact=True)     # it is dated when it is not today's
        began = payload.get("started_at")
        if kind == "task_started" or not isinstance(began, (int, float)):
            began = at
        return _no_cut_off(carried_on_at=float(began))
    return None


def agent_cut_off(provider: str, cwd: str, session_id: str) -> dict | None:
    """`limit_cut_off` for whichever CLI wrote the conversation."""
    if provider == "openai":
        return codex_limit_cut_off(session_id)
    return limit_cut_off(cwd, session_id)


def latest_codex_state(cwd: str, session_id: str, started_at: float,
                       excluded: set[str] | None = None) -> tuple[str, str, str, str, int, int, str]:
    """Return (session id, model, effort, mode, used, window, summary).

    Codex's `turn_context` is the per-turn source for model/reasoning effort;
    `event_msg/token_count` supplies context occupancy. The session index
    supplies the resume title, with the first user prompt as a fallback.
    """
    sid, path = session_id, _codex_rollout_path(session_id)
    if not path or not os.path.isfile(path):
        sid, path = latest_codex_session(cwd, started_at, excluded)
    sid = sid or session_id
    title = latest_codex_title(sid)
    if not path:
        return (sid, "", "", "", 0, 0, title)
    try:
        st = os.stat(path)
        cached = _CODEX_CACHE.get(path)
        if cached and cached[0] == st.st_mtime and cached[1] == st.st_size:
            _, _, model, effort, mode, used, window, prompt = cached
            return (sid, model, effort, mode, used, window, title or prompt)
        model = effort = mode = summary = ""
        used = window = 0
        # Read the beginning for the fallback prompt and the tail
        # for live model/usage state. Looking only at the tail made the first
        # user message within that window look like the latest prompt.
        with open(path, "rb") as f:
            head = f.read(262144).decode("utf-8", "replace")
            if st.st_size > 262144:
                f.seek(max(0, st.st_size - 131072))
                tail = f.read().decode("utf-8", "replace")
            else:
                tail = head
        lines = head.splitlines() + (tail.splitlines() if tail != head else [])
        # Keep the earliest user text as the stable conversation summary; live
        # turn context and usage are allowed to update from the tail.
        for line in lines:
            if '"type":"' not in line and '"type": "' not in line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            kind = rec.get("type")
            payload = rec.get("payload") or {}
            if kind == "turn_context":
                model = str(payload.get("model") or model)
                effort = str(payload.get("effort") or effort)
                if not effort:
                    effort = str((payload.get("collaboration_mode") or {}).get("settings", {}).get("reasoning_effort") or "")
                approval = payload.get("approval_policy")
                sandbox = payload.get("sandbox_policy")
                if approval == "never":
                    mode = "auto"
                elif approval:
                    mode = "approve"
                if isinstance(sandbox, dict) and sandbox.get("type") == "read-only":
                    mode = "read-only"
            elif kind == "event_msg" and payload.get("type") == "token_count":
                info = payload.get("info") or {}
                usage = info.get("last_token_usage") or info.get("total_token_usage") or {}
                used = int(usage.get("total_tokens") or 0)
                window = int(info.get("model_context_window") or window or 0)
            elif kind == "event_msg" and payload.get("type") == "user_message" and not summary:
                candidate = str(payload.get("message") or "").strip()
                if candidate and "<environment_context>" not in candidate and "<image" not in candidate:
                    summary = candidate
            elif kind == "response_item":
                item = payload
                if item.get("type") == "message" and item.get("role") == "user" and not summary:
                    content = item.get("content") or []
                    candidate = " ".join(str(x.get("text", "")) for x in content if isinstance(x, dict)).strip()
                    if candidate and "<environment_context>" not in candidate and "<image" not in candidate:
                        summary = candidate
        model = codex_model_display(model)
        prompt = _codex_summary_line(summary)
        _CODEX_CACHE[path] = (st.st_mtime, st.st_size, model, effort, mode,
                              used, window, prompt)
        return (sid, model, effort, mode, used, window, title or prompt)
    except (OSError, ValueError, TypeError):
        return (sid, "", "", "", 0, 0, title)


def codex_model_display(raw: str) -> str:
    """Make Codex model ids readable while leaving unknown model ids intact."""
    token = (raw or "").strip()
    if not token:
        return ""
    m = re.match(r"(?i)^gpt-(\d+(?:\.\d+)?)(?:-(sol|terra|luna))?$", token)
    if m:
        return f"GPT-{m.group(1)}" + (f" {m.group(2).title()}" if m.group(2) else "")
    return token


# ---- Grok (xAI CLI) --------------------------------------------------------
# grok 1.0.92 keeps one folder per conversation under
# ~/.grok/sessions/<url-quoted cwd>/<session id>/. summary.json carries the
# title, the current model and reasoning effort; signals.json the context
# window in use (contextTokensUsed of contextWindowTokens); events.jsonl a
# `yolo_toggled` row per auto-approve toggle and the state at each
# `turn_started`; ~/.grok/active_sessions.json maps each live grok process
# id to the session it is on. All verified against real sessions.
GROK_AUTO_APPROVE = "auto-approve"
_GROK_ID_RE = re.compile(r"^[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")
# session id -> its folder, found once by a scan of every cwd folder
_GROK_DIRS: dict[str, str] = {}
# session id -> monotonic time a scan last found no folder for it: before
# its first frame grok may not have made one, and the scan runs on the GUI
# thread, so it is not repeated on every poll
_GROK_MISSES: dict[str, float] = {}
_GROK_MISS_S = 5.0
# path -> (mtime_ns, size, parsed JSON) for the small files read per poll
_GROK_JSON_CACHE: dict[str, tuple[int, int, object]] = {}
# events.jsonl path -> (mtime_ns, size, mode) from its tail
_GROK_MODE_CACHE: dict[str, tuple[int, int, str]] = {}
_GROK_EVENTS_TAIL_BYTES = 65536


def grok_home() -> str:
    """Grok's local state directory (GROK_HOME or ~/.grok)."""
    return os.path.expandvars(os.path.expanduser(
        os.environ.get("GROK_HOME") or "~/.grok"))


def is_grok_session_id(value: str) -> bool:
    """A UUID, the only shape grok's -s/--resume treat as an id (anything
    else is matched as a title), and never a path."""
    return isinstance(value, str) and bool(_GROK_ID_RE.match(value))


def grok_session_dir(session_id: str) -> str:
    """The folder holding one Grok conversation, "" when there is none
    (yet). Found by its id, which is unique across cwd folders, so the
    folder-name quoting never has to be reproduced."""
    if not is_grok_session_id(session_id):
        return ""
    cached = _GROK_DIRS.get(session_id)
    if cached and os.path.isdir(cached):
        return cached
    _GROK_DIRS.pop(session_id, None)
    import time
    missed = _GROK_MISSES.get(session_id)
    if missed is not None and time.monotonic() - missed < _GROK_MISS_S:
        return ""
    root = os.path.join(grok_home(), "sessions")
    try:
        with os.scandir(root) as it:
            folders = [e.path for e in it if e.is_dir()]
    except OSError:
        folders = []
    for folder in folders:
        path = os.path.join(folder, session_id)
        if os.path.isdir(path):
            _GROK_DIRS[session_id] = path
            _GROK_MISSES.pop(session_id, None)
            return path
    _GROK_MISSES[session_id] = time.monotonic()
    return ""


def grok_session_exists(session_id: str) -> bool:
    """Has grok written this conversation, so `--resume <id>` can open it?"""
    folder = grok_session_dir(session_id)
    return bool(folder) and os.path.isfile(os.path.join(folder,
                                                        "summary.json"))


def _grok_json(path: str):
    """`path` parsed as JSON, cached by (mtime, size); None when missing or
    unreadable. A file grok is rewriting at this moment keeps the last good
    parse."""
    cached = _GROK_JSON_CACHE.get(path)
    try:
        st = os.stat(path)
        stamp = (st.st_mtime_ns, st.st_size)
        if cached and cached[:2] == stamp:
            return cached[2]
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            data = json.load(fh)
        _GROK_JSON_CACHE[path] = (*stamp, data)
        return data
    except FileNotFoundError:
        _GROK_JSON_CACHE.pop(path, None)
        return None
    except (OSError, ValueError):
        return cached[2] if cached else None


def _grok_mode_in(lines) -> str:
    """The newest auto-approve state among `lines` of events.jsonl, ""
    when none of them records one."""
    for line in reversed(lines):
        if '"yolo' not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        if row.get("type") == "yolo_toggled":
            on = row.get("enabled")
        elif row.get("type") == "turn_started":
            on = row.get("yolo_mode")
        else:
            continue
        if isinstance(on, bool):
            return GROK_AUTO_APPROVE if on else "default"
    return ""


def _grok_mode(path: str) -> str:
    """GROK_AUTO_APPROVE or "default", the newest auto-approve state in
    events.jsonl, "" when the file records none (the caller then keeps what
    it showed before).

    A turn writes a phase_changed row per streamed chunk, so the newest
    mode record can sit hundreds of KB above the end (measured: about 4300
    rows in one turn). A first read scans back in chunks until it finds
    one; after that only what grok appended is read, and the mode carries
    over when the new rows hold none."""
    cached = _GROK_MODE_CACHE.get(path)
    try:
        st = os.stat(path)
        stamp = (st.st_mtime_ns, st.st_size)
        if cached and cached[:2] == stamp:
            return cached[2]
        # only whole rows are read: one grok is still writing ends without
        # its newline, and is read whole on a later poll from `done`
        with open(path, "rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            if cached and 0 < cached[3] <= size:
                # appended since the last read
                fh.seek(cached[3])
                data = fh.read(size - cached[3])
                done = cached[3] + data.rfind(b"\n") + 1
                mode = (_grok_mode_in(data[:done - cached[3]]
                                      .decode("utf-8", "replace")
                                      .splitlines()) or cached[2])
            else:
                mode, end, done, carry = "", size, -1, b""
                while end > 0 and not mode:
                    start = max(0, end - _GROK_EVENTS_TAIL_BYTES)
                    fh.seek(start)
                    data = fh.read(end - start) + carry
                    if done < 0:            # the newest chunk: drop a row
                        last = data.rfind(b"\n") + 1     # still being written
                        if last or not start:
                            done = start + last
                            data = data[:last]
                    # its head belongs to the row the next chunk back ends
                    # with: carried over to it
                    carry = b""
                    if start:
                        cut = data.find(b"\n") + 1
                        if cut:
                            carry, data = data[:cut], data[cut:]
                        else:               # one row longer than a chunk
                            carry, data = data, b""
                    mode = _grok_mode_in(data.decode("utf-8", "replace")
                                         .splitlines())
                    end = start
                done = max(done, 0)
        _GROK_MODE_CACHE[path] = (*stamp, mode, done)
        return mode
    except OSError:
        return cached[2] if cached else ""


def grok_model_display(raw: str) -> str:
    """A Grok model id as its menu names it ("grok-4.7" -> "Grok 4.7"), from
    grok's own model catalog, else the id as it is."""
    token = (raw or "").strip()
    if not token:
        return ""
    cache = _grok_json(os.path.join(grok_home(), "models_cache.json"))
    models = cache.get("models") if isinstance(cache, dict) else None
    entry = models.get(token) if isinstance(models, dict) else None
    info = entry.get("info") if isinstance(entry, dict) else None
    name = info.get("name") if isinstance(info, dict) else None
    return name.strip() if isinstance(name, str) and name.strip() else token


def grok_user_defaults() -> tuple[str, str, str]:
    """(model id, reasoning effort, mode) a new Grok conversation starts
    on: the default model grok's settings name, that model's default effort
    from its catalog, and GROK_AUTO_APPROVE when the user left auto-approve
    on (grok writes the toggle to config.toml). Blanks for what is unknown."""
    home = grok_home()
    model = ""
    settings = _grok_json(os.path.join(home, "settings_cache.json"))
    payload = settings.get("payload") if isinstance(settings, dict) else None
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            payload = None
    inner = payload.get("settings") if isinstance(payload, dict) else None
    if isinstance(inner, dict) and isinstance(inner.get("default_model"), str):
        model = inner["default_model"].strip()
    effort = ""
    cache = _grok_json(os.path.join(home, "models_cache.json"))
    models = cache.get("models") if isinstance(cache, dict) else None
    entry = models.get(model) if model and isinstance(models, dict) else None
    info = entry.get("info") if isinstance(entry, dict) else None
    if isinstance(info, dict) and isinstance(info.get("reasoning_effort"), str):
        effort = info["reasoning_effort"].strip()
    mode = ""
    try:
        import tomllib
        with open(os.path.join(home, "config.toml"), "rb") as f:
            ui = tomllib.load(f).get("ui")
        if isinstance(ui, dict) and (ui.get("permission_mode")
                                     == "always-approve"
                                     or ui.get("yolo") is True):
            mode = GROK_AUTO_APPROVE
    except (OSError, ValueError, ImportError):
        pass
    return model, effort, mode


def latest_grok_state(session_id: str) -> tuple[str, str, str, str, int, int]:
    """(title, model, effort, mode, context used, context window) of one
    Grok conversation, blanks and zeros for what it has not written yet.
    Every file is cached by (mtime, size), so a quiet session costs stats."""
    folder = grok_session_dir(session_id)
    if not folder:
        return ("", "", "", "", 0, 0)
    summary = _grok_json(os.path.join(folder, "summary.json"))
    summary = summary if isinstance(summary, dict) else {}

    def text(key: str) -> str:
        value = summary.get(key)
        return " ".join(value.split()) if isinstance(value, str) else ""
    title = _codex_summary_line(text("session_summary")
                                or text("generated_title"))
    model = grok_model_display(text("current_model_id"))
    effort = text("reasoning_effort")
    mode = _grok_mode(os.path.join(folder, "events.jsonl"))
    signals = _grok_json(os.path.join(folder, "signals.json"))
    signals = signals if isinstance(signals, dict) else {}

    def count(src: dict, key: str) -> int:
        value = src.get(key)
        return int(value) if isinstance(value, (int, float)) and value > 0 else 0
    used = count(signals, "contextTokensUsed")
    window = (count(signals, "contextWindowTokens")
              or count(summary, "context_window"))
    return (title, model, effort, mode, used, window)


def grok_live_session(pid: int, home: str = "") -> str:
    """The session id the grok process `pid` is on, per grok's own
    active_sessions.json, "" when it lists none for that process. Follows a
    /new or /load inside the TUI, and pins a card that launched without
    an id. `home` is the GROK_HOME of an agent on another account
    (app/accounts.py), which keeps its own active_sessions.json."""
    if not pid:
        return ""
    rows = _grok_json(os.path.join(home or grok_home(),
                                   "active_sessions.json"))
    if not isinstance(rows, list):
        return ""
    for row in rows:
        if (isinstance(row, dict) and row.get("pid") == pid
                and is_grok_session_id(row.get("session_id"))):
            return row["session_id"]
    return ""


# ---- Muse (Meta Muse Code CLI) ---------------------------------------------
# muse 1.4.25 keeps one folder per session under
# ~/.local/share/muse/sessions/YYYY/MM/DD/<session id>/, written from the
# moment the TUI starts. session.jsonl is an append-only event log: an early
# runtime.session.metadata row names the workspace_root (with a \\?\ prefix
# on a TUI start), each `run` event of kind "started" carries the prompt, and
# run_model / model_completed rows name the model in use. The id is a UUIDv7,
# so its first 48 bits are the session's creation time in ms. The TUI takes
# no --session-id and records no process id (only `resume` and `exec` write
# a route_facts pid), so a card finds its session by folder and launch time,
# as Codex cards do. `muse resume <id>` appends to the same folder. All
# verified against real sessions.
#
# Folder and launch time alone can swap two cards started close together
# in one folder: muse 1.4.25 writes the workspace_root about 5 s after it
# creates the session, and whichever muse starts faster creates its
# session first. What settles it is that muse holds the session's
# .session.lock open for as long as the session runs: a card that knows
# its Job Object's processes asks the Restart Manager (file_holders) who
# holds each candidate's lock, takes the one its own process holds, and
# never one another process holds (a folder-mate's, or a muse the user
# runs outside AI Hive). Matching by folder and time is left only for a
# card whose processes are unknown, or once _MUSE_OWNER_GRACE_S has
# passed with no session held by it (a muse that stopped holding the
# lock), and even then never a session another process holds.
_MUSE_ID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-7[0-9a-fA-F]{3}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{12}$")
_MUSE_PATHS: dict[str, str] = {}
# session id -> monotonic time a search for its folder last came up empty
_MUSE_MISSES: dict[str, float] = {}
_MUSE_MISS_S = 30.0
# session.jsonl path -> (workspace_root, first prompt); both are fixed once
# muse has written them, so a found pair is never read again
_MUSE_HEADS: dict[str, tuple[str, str]] = {}
# path -> (mtime_ns, size, model id read from the tail)
_MUSE_TAILS: dict[str, tuple[int, int, str]] = {}
_MUSE_HEAD_BYTES = 256 * 1024
_MUSE_TAIL_BYTES = 65536
_MUSE_MODEL_RE = re.compile(r'"model_id":"([A-Za-z0-9][A-Za-z0-9._:/-]*)"')
_MUSE_LOCK = ".session.lock"
# how long a card that knows its processes waits for a session one of them
# holds before it falls back to folder and launch time. muse holds the lock
# from the moment it creates the session, which is about 5 s before even
# the workspace_root that the fallback needs is written
_MUSE_OWNER_GRACE_S = 15.0
# how long a lock nobody could read may hold back that fallback: past it
# the card matches as it did before locks were asked, so a Restart Manager
# that fails outright (or probes always over budget) costs no pin
_MUSE_UNSURE_MAX_S = 30.0
# session id -> processes seen holding its lock. The session's process
# holds it until it ends, and a later card never looks at a session made
# before its own launch, so a held answer is kept to turn folder-mates
# away without a probe; a card about to pin by it asks again
_MUSE_OWNERS: dict[str, frozenset] = {}
# session id -> (monotonic time, answer) of a lock nobody held or nobody
# could read, so a closed lock is not probed again on every poll tick
_MUSE_UNHELD: dict[str, tuple[float, object]] = {}
_MUSE_UNHELD_S = 5.0
# the polls run on the GUI thread and a probe takes 10 to 60 ms, so probes
# share a budget per second; one over it waits for a later tick, and the
# lock it would have read counts as unreadable until then
_MUSE_PROBE_BUDGET_S = 0.08
_MUSE_PROBE_WINDOW_S = 1.0
_muse_probe_spent = [0.0, 0.0]      # [window start (monotonic), seconds]
# what _muse_lock_holders answers for a probe put off by the budget: not
# a failure, so it never lets a card fall back to a guess
_MUSE_DEFERRED = frozenset({-1})


def muse_data_root() -> str:
    """Muse's data folder (sessions, index, plugins)."""
    return os.path.join(os.path.expanduser("~"), ".local", "share", "muse")


def is_muse_session_id(value) -> bool:
    return isinstance(value, str) and bool(_MUSE_ID_RE.match(value))


def muse_id_time(session_id: str) -> float:
    """When a Muse session was created, from its UUIDv7 id (epoch seconds),
    0.0 for anything that is not one."""
    if not is_muse_session_id(session_id):
        return 0.0
    return int(session_id.replace("-", "")[:12], 16) / 1000.0


def _muse_day_dirs(*whens: float) -> list:
    """The sessions/YYYY/MM/DD folders a session created at any of `whens`
    can be in: the local and the UTC date, since the folder's date has not
    been pinned to either."""
    root = os.path.join(muse_data_root(), "sessions")
    out = []
    for when in whens:
        if when <= 0:
            continue
        for stamp in (datetime.fromtimestamp(when),
                      datetime.fromtimestamp(when, timezone.utc)):
            path = os.path.join(root, *stamp.strftime("%Y/%m/%d").split("/"))
            if path not in out:
                out.append(path)
    return out


def muse_session_path(session_id: str) -> str:
    """session.jsonl of one Muse session, "" when it is not on disk."""
    if not is_muse_session_id(session_id):
        return ""
    path = _MUSE_PATHS.get(session_id, "")
    if path and os.path.isfile(path):
        return path
    if path and os.path.isdir(os.path.dirname(path)):
        # pinned by its lock before muse wrote the log: no miss to keep
        return ""
    import time
    missed = _MUSE_MISSES.get(session_id)
    if missed is not None and time.monotonic() - missed < _MUSE_MISS_S:
        return ""
    made = muse_id_time(session_id)
    for day in _muse_day_dirs(made, made + 86400.0, made - 86400.0):
        candidate = os.path.join(day, session_id, "session.jsonl")
        if os.path.isfile(candidate):
            _MUSE_MISSES.pop(session_id, None)
            _MUSE_PATHS[session_id] = candidate
            return candidate
    found = glob.glob(os.path.join(
        muse_data_root(), "sessions", "*", "*", "*",
        glob.escape(session_id), "session.jsonl"))
    if found:
        _MUSE_MISSES.pop(session_id, None)
        _MUSE_PATHS[session_id] = found[0]
        return found[0]
    _MUSE_MISSES[session_id] = time.monotonic()
    return ""


def muse_session_exists(session_id: str) -> bool:
    """Is this session on disk now? Asked before a resume, where a stale
    "not found" from a poll would start the card fresh and drop its pin,
    so it never answers from the miss cache, nor from a remembered path
    whose log is not there."""
    _MUSE_MISSES.pop(session_id, None)
    path = _MUSE_PATHS.get(session_id, "")
    if path and not os.path.isfile(path):
        _MUSE_PATHS.pop(session_id, None)
    return bool(muse_session_path(session_id))


def _muse_plain_path(path: str) -> str:
    """A path muse wrote, comparable with a card's cwd: the \\\\?\\ prefix
    a TUI start records goes, case and separators are normalized."""
    if path.startswith("\\\\?\\UNC\\"):
        path = "\\\\" + path[8:]
    elif path.startswith("\\\\?\\"):
        path = path[4:]
    return os.path.normcase(os.path.normpath(path)) if path else ""


def _muse_head(path: str) -> tuple[str, str]:
    """(workspace_root, first prompt) of a session.jsonl, blanks for what
    muse has not written yet. Never raises."""
    cached = _MUSE_HEADS.get(path)
    if cached and cached[0] and cached[1]:
        return cached
    root = prompt = ""
    try:
        with open(path, "rb") as fh:
            head = fh.read(_MUSE_HEAD_BYTES).decode("utf-8", "replace")
    except OSError:
        return cached or ("", "")
    for line in head.splitlines():
        if not root and '"workspace_root"' in line:
            try:
                rec = json.loads(line)
                value = (((rec.get("payload") or {}).get("record") or {})
                         .get("workspace_root"))
            except (ValueError, AttributeError):
                value = None
            if isinstance(value, str):
                root = value
        if not prompt and '"prompt"' in line and '"started"' in line:
            try:
                event = ((json.loads(line).get("payload") or {})
                         .get("event") or {})
            except (ValueError, AttributeError):
                event = {}
            text = event.get("prompt") if event.get("kind") == "started" else ""
            if isinstance(text, str) and text.strip():
                prompt = _codex_summary_line(text)
        if root and prompt:
            break
    _MUSE_HEADS[path] = (root, prompt)
    return (root, prompt)


def _muse_lock_holders(folder: str, sid: str, fresh: bool = False,
                       unheld_since: float = 0.0):
    """Processes holding a session's .session.lock: a set (empty when no
    process has it open), None when that can't be told, _MUSE_DEFERRED
    when the probe budget puts it off to a later tick. `fresh` skips
    the caches; a "nobody holds it" from before the monotonic time
    `unheld_since` is asked again."""
    import time
    if not fresh:
        cached = _MUSE_OWNERS.get(sid)
        if cached:
            return set(cached)
        unheld = _MUSE_UNHELD.get(sid)
        if (unheld and unheld[0] >= unheld_since
                and time.monotonic() - unheld[0] < _MUSE_UNHELD_S):
            return None if unheld[1] is None else set()
    lock = os.path.join(folder, _MUSE_LOCK)
    if not os.path.exists(lock):
        return None                 # no lock to ask about: no probe spent
    now = time.monotonic()
    if now - _muse_probe_spent[0] >= _MUSE_PROBE_WINDOW_S:
        _muse_probe_spent[:] = [now, 0.0]
    if _muse_probe_spent[1] >= _MUSE_PROBE_BUDGET_S:
        return _MUSE_DEFERRED       # over budget: ask on a later tick
    from . import file_holders
    held = file_holders.holder_pids(lock)
    _muse_probe_spent[1] += time.monotonic() - now
    if held:
        _MUSE_OWNERS[sid] = frozenset(held)
        _MUSE_UNHELD.pop(sid, None)
    else:
        _MUSE_OWNERS.pop(sid, None)
        _MUSE_UNHELD[sid] = (time.monotonic(), held)
    return held


def latest_muse_session(cwd: str, started_at: float,
                        excluded: set | None = None,
                        owner_pids=None) -> tuple[str, str]:
    """(session id, session.jsonl) of the Muse session a card started at
    `started_at` in `cwd`, never one in `excluded` (the folder-mates'
    pins). With `owner_pids` (the card's Job Object processes) it is the
    session one of them holds open, and never one another process holds;
    without them, or once _MUSE_OWNER_GRACE_S has passed with none held,
    the one muse created in that folder closest to the launch. ("", "")
    until muse has written it."""
    if not cwd or started_at <= 0:
        return ("", "")
    excluded = excluded or set()
    owners = {int(p) for p in (owner_pids or ()) if p}
    if owners:
        from . import file_holders
        if not file_holders.available():
            owners = set()
    want = _muse_plain_path(cwd)
    import time
    # past the grace a pick by folder and time is near: no cached "nobody
    # holds it" may hide the card's own lock, or offer a lock held since
    past_grace = time.time() - started_at >= _MUSE_OWNER_GRACE_S
    # ...asked once when the grace ends, then cached as usual
    grace_end = (time.monotonic()
                 - (time.time() - started_at - _MUSE_OWNER_GRACE_S))
    mine, candidates = [], []
    unsure = []         # locks that couldn't be read: maybe the card's own
    deferred = False    # a lock not asked yet: no guess at all until it is
    for day in _muse_day_dirs(started_at, time.time()):
        try:
            names = os.listdir(day)
        except OSError:
            continue
        for sid in names:
            made = muse_id_time(sid)
            # the id says when without opening anything. muse stamps it
            # on this machine's clock after the spawn, which AI Hive
            # stamps first, so no slack: a session from before the launch
            # (the one a quick Restart just left) is never adopted
            if not made or sid in excluded or made < started_at:
                continue
            folder = os.path.join(day, sid)
            path = os.path.join(folder, "session.jsonl")
            root, _prompt = _muse_head(path)
            ours = bool(root) and _muse_plain_path(root) == want
            if root and not ours:
                continue        # muse named another folder: no probe
            if owners:
                remembered = sid in _MUSE_OWNERS
                held = _muse_lock_holders(
                    folder, sid, unheld_since=grace_end if past_grace else 0.0)
                if (held and held is not _MUSE_DEFERRED
                        and held & owners and remembered):
                    # a remembered owner is asked again before a pin
                    held = _muse_lock_holders(folder, sid, fresh=True)
                if held is _MUSE_DEFERRED:
                    deferred = True
                    continue
                if held and held & owners:
                    # muse may open more sessions later in the same
                    # process; the card's own is the first one
                    mine.append((made, sid, path))
                    continue
                if held:
                    continue        # another process's session
                if held is None and os.path.exists(
                        os.path.join(folder, _MUSE_LOCK)):
                    # a lock nobody could read may be a folder-mate's or
                    # the card's own: no guess until it is read
                    if ours:
                        unsure.append((abs(made - started_at), sid, path))
                    else:
                        unsure.append(None)     # unnamed yet: still waits
                    continue
            if ours:
                candidates.append((abs(made - started_at), sid, path))
    if mine:
        _, sid, path = min(mine)
    elif owners and (deferred or not past_grace):
        return ("", "")
    elif unsure and time.time() - started_at < _MUSE_UNSURE_MAX_S:
        return ("", "")
    elif candidates or any(unsure):
        # past the cap an unreadable lock is matched as before locks
        # were asked
        _, sid, path = min(candidates + [u for u in unsure if u])
    else:
        return ("", "")
    _MUSE_PATHS[sid] = path
    return (sid, path)


def _muse_tail_model(path: str) -> str:
    """The model id the session's newest records name. Never raises."""
    try:
        st = os.stat(path)
    except OSError:
        return ""
    cached = _MUSE_TAILS.get(path)
    if cached and cached[:2] == (st.st_mtime_ns, st.st_size):
        return cached[2]
    try:
        with open(path, "rb") as fh:
            fh.seek(max(0, st.st_size - _MUSE_TAIL_BYTES))
            tail = fh.read().decode("utf-8", "replace")
    except OSError:
        return cached[2] if cached else ""
    found = _MUSE_MODEL_RE.findall(tail)
    model = found[-1] if found else (cached[2] if cached else "")
    if not model:
        # a long turn can push the start's rows out of the tail
        try:
            with open(path, "rb") as fh:
                head = fh.read(_MUSE_HEAD_BYTES).decode("utf-8", "replace")
            found = _MUSE_MODEL_RE.findall(head)
            model = found[-1] if found else ""
        except OSError:
            pass
    _MUSE_TAILS[path] = (st.st_mtime_ns, st.st_size, model)
    return model


def muse_model_display(raw: str) -> str:
    """'muse-spark-1.3' -> 'Muse Spark 1.3'; other ids stay as they are."""
    token = (raw or "").strip()
    m = re.match(r"(?i)^muse-([a-z]+)-(\d+(?:\.\d+)*)$", token)
    if m:
        return f"Muse {m.group(1).title()} {m.group(2)}"
    return token


def latest_muse_state(cwd: str, session_id: str, started_at: float,
                      excluded: set | None = None,
                      owner_pids=None) -> tuple[str, str, str]:
    """(session id, model, title) of a running Muse card. A card with no
    pin yet finds its session (latest_muse_session: the one its processes
    in `owner_pids` hold, else by folder and launch time); a pinned one
    reads its own and only its own, so a session file that is briefly
    unreadable never costs it the pin.
    The title is the first prompt, which is also what muse's own session
    list shows."""
    if session_id:
        sid, path = session_id, muse_session_path(session_id)
    else:
        sid, path = latest_muse_session(cwd, started_at, excluded,
                                        owner_pids)
    if not path:
        return (sid, "", "")
    return (sid, muse_model_display(_muse_tail_model(path)),
            _muse_head(path)[1])


def latest_muse_title(session_id: str) -> str:
    """The first prompt of a Muse session, "" before there is one."""
    path = muse_session_path(session_id)
    return _muse_head(path)[1] if path else ""


def _parse_set_model(content: str) -> tuple[str, str]:
    """(model, effort) announced by a `/model` pick; ("", "") if this isn't one.
    The bold run around the name is the precise delimiter; the plain-text form
    is the fallback for a build that stops emitting the SGR codes."""
    if "Set model to" not in content:
        return ("", "")
    m = _SET_MODEL_BOLD_RE.search(content)
    if not m:
        # the backticks delimit the name, so match them before dropping
        # them: the plain match has only the words after it to stop at
        m = _SET_MODEL_TICK_RE.search(_ANSI_RE.sub("", content))
    # newer builds wrap the name (and the effort) in markdown backticks
    # instead of SGR bold, and the badge would show them
    plain = _ANSI_RE.sub("", content).replace("`", "")
    if not m:
        m = _SET_MODEL_RE.search(plain)
    raw = m.group(1).replace("`", "") if m else ""
    # "Opus 5.5 (default)" names the same model an assistant record calls
    # "Opus 5.5"; keeping the note would flip the badge back and forth
    raw = re.sub(r"\s*\(default\)\s*$", "", raw)
    name = model_display(raw)
    eff = _SET_MODEL_EFFORT_RE.search(plain)
    return (name, eff.group(1).lower() if eff else "")


def _same_file(a: str, b: str) -> bool:
    try:
        sa, sb = os.stat(a), os.stat(b)
        return sa.st_size == sb.st_size and int(sa.st_mtime) == int(sb.st_mtime)
    except OSError:
        return False


def _backup_one(src: str, backup_dir: str, session_id: str) -> bool:
    newest = os.path.join(backup_dir, f"{session_id}.jsonl")
    prev = newest + ".1"
    high = os.path.join(backup_dir, f"{session_id}.max.jsonl")
    if _same_file(src, newest):
        return False  # unchanged since the last snapshot
    if os.path.isfile(newest):
        try:
            os.replace(newest, prev)
        except OSError:
            pass
    shutil.copy2(src, newest)
    try:  # high-water copy: only ever replaced by something LARGER
        if (not os.path.isfile(high)
                or os.path.getsize(newest) > os.path.getsize(high)):
            shutil.copy2(newest, high)
    except OSError:
        pass
    return True


def backup_entries(agents) -> list[tuple[str, str, str]]:
    """(provider, cwd, session_id) of every agent in `agents` (objects with
    .spec), read now, so a backup on another thread never touches an agent."""
    entries = []
    for agent in agents:
        try:
            spec = agent.spec
            entries.append((spec.provider, spec.cwd, spec.session_id))
        except Exception:
            continue
    return entries


def backup_transcripts(entries, backup_dir: str) -> int:
    """Snapshot the transcript of every pinned Claude conversation in
    `entries`, (provider, cwd, session_id) tuples. Returns how many
    transcripts were snapshotted; never raises."""
    done = 0
    for entry in entries:
        try:
            provider, cwd, session_id = entry
            if provider != "claude" or not session_id:
                continue
            src = transcript_path(cwd, session_id)
            if not os.path.isfile(src):
                continue
            os.makedirs(backup_dir, exist_ok=True)
            if _backup_one(src, backup_dir, session_id):
                done += 1
        except Exception:
            continue  # best-effort: one bad transcript never stops the rest
    return done


def backup_for_agents(agents, backup_dir: str) -> int:
    """`backup_transcripts` for `agents` (objects with .spec), on this thread.
    Waits for a launch backup still running first: two backups at once
    would rotate the same snapshots."""
    wait_for_backup()
    return backup_transcripts(backup_entries(agents), backup_dir)


# Set while no launch backup runs. start_backup replaces it with one that
# its worker sets when done, and wait_for_backup blocks on whichever is
# current.
_backup_idle = threading.Event()
_backup_idle.set()


def start_backup(entries, backup_dir: str) -> None:
    """Run `backup_transcripts(entries, backup_dir)` on a worker thread and
    return at once. `wait_for_backup` returns when it is done, whatever it
    did: a copy that fails is skipped as it is on the caller's thread, and
    a worker that can't start runs the backup here instead. Either way no
    start can hang on it."""
    global _backup_idle
    wait_for_backup()   # one at a time, the same reason as backup_for_agents
    idle = threading.Event()

    def body():
        try:
            backup_transcripts(entries, backup_dir)
        except Exception:  # noqa: BLE001 - never raises; the finally matters
            pass
        finally:
            idle.set()

    _backup_idle = idle
    try:
        threading.Thread(target=body, name="ai-hive-transcript-backup",
                         daemon=True).start()
    except Exception:  # noqa: BLE001 - no thread: today's synchronous copy
        body()


def wait_for_backup() -> None:
    """Block until the launch backup has finished. Returns at once when
    none is running."""
    _backup_idle.wait()
