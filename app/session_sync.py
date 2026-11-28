"""Keep each Claude agent's pinned session id in sync with the transcript it
is ACTUALLY writing, and spot a pin Claude never wrote, which `--resume`
cannot open.

AI Hive launches every Claude agent with `--session-id <uuid>` and resumes it
with `--resume <uuid>`, so normally the pinned id matches the live
conversation. But the live id can DRIFT out from under AI Hive, because AI
Hive only knows the id it put on the command line — it never sees the child's
real current session id:

  - the user runs `/resume` inside the Claude TUI and switches to a different
    conversation (Claude then appends to a different <id>.jsonl);
  - a conversation forks (usage-limit recovery, `--fork-session`);
  - a card is reused / a fresh id is minted that never gets a transcript.

When that happens the pin goes stale and the NEXT reopen resumes the WRONG
conversation, or dies on `--resume <missing>`. Both have bitten the user (a
morning thread came back instead of the afternoon one; a never-used id errored
on resume). This module recovers the truth from the filesystem: Claude writes
exactly one `<id>.jsonl` per conversation under
`~/.claude/projects/<encoded-cwd>/`, and the file an agent has been appending
to during its current run IS its live conversation.

A pin written nowhere (`written_nowhere`) belongs to an agent closed before
anyone typed to it: Claude creates the transcript with the first message.
Its restore starts fresh (`TerminalAgent._recover_missing_resume_target`).
It used to resume the folder's newest conversation instead, which handed a
never-used agent somebody else's chat.

Qt-free and best-effort throughout, mirroring `transcripts.py`.
"""

import json
import os
import re
import urllib.parse
from collections import defaultdict, namedtuple

from . import transcripts

# Correlation slack: a transcript touched no earlier than (agent-start - this)
# is treated as written during the agent's current run. A couple of seconds
# absorbs the resume-replay touch racing just ahead of us stamping start time.
_START_SLACK = 3.0

# A transcript smaller than this is a near-empty STUB — a brand-new chat with
# nothing but mode/permission/slash-command lines (a fresh session, a glitched
# resume that started over, an accidental /clear). A pin must NEVER drift from
# a substantial conversation onto such a stub: a fresh chat has to EARN the
# pin by accumulating content first, or a stray empty session on reopen would
# strand a 10 MB conversation (a real incident, where the left card came back
# blank while its big chat sat un-pinned on disk). One real user turn with tool use is
# tens of KB, well above this floor.
_STUB_BYTES = 4096

# Claude session ids are UUIDs; only accept those as transcript names so a
# stray file in the project dir can never be mistaken for a conversation.
_ID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

# One running Claude agent, reduced to just what reconciliation needs.
AgentInfo = namedtuple("AgentInfo", "key cwd pinned_id started_at")

# One resumable conversation in a folder, for the New-Agent "Resume" picker.
Conversation = namedtuple("Conversation", "session_id mtime preview size")


def is_session_id(value: str) -> bool:
    """True when `value` is a Claude session id (a UUID). Used to sanity-check a
    hook-reported id before pinning to it, so a garbled mapping line can never
    become a bogus --resume target."""
    return bool(value) and bool(_ID_RE.match(value))


def _first_user_text(path: str, max_scan: int = 300) -> str:
    """First human message in a Claude transcript, collapsed to one line, for
    a resume-picker label. Skips system/command wrappers (lines whose text
    starts with '<'). Reads only the head of the file. Best-effort -> ''."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for i, line in enumerate(fh):
                if i >= max_scan:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if obj.get("type") != "user":
                    continue
                content = (obj.get("message") or {}).get("content")
                text = ""
                if isinstance(content, str):
                    text = content
                elif isinstance(content, list):
                    for block in content:
                        if isinstance(block, dict) and block.get("type") == "text":
                            text = block.get("text", "")
                        elif isinstance(block, str):
                            text = block
                        if text:
                            break
                text = " ".join(text.split())
                # skip tool results / injected system reminders / slash commands
                if text and not text.startswith("<"):
                    return text
    except OSError:
        pass
    return ""


def conversation_previews(cwd: str) -> list:
    """Every resumable Claude conversation in `cwd`'s folder as Conversation
    tuples, newest first: session id, mtime, a first-message preview (empty for
    a stub), and byte size. Never raises."""
    out = [
        Conversation(sid, mt,
                     _first_user_text(transcripts.transcript_path(cwd, sid)),
                     transcript_size(cwd, sid))
        for sid, mt in list_transcripts(cwd).items()
    ]
    out.sort(key=lambda c: c.mtime, reverse=True)
    return out


def project_dir(cwd: str) -> str:
    return os.path.join(transcripts.projects_root(),
                        transcripts.encode_project_dir(cwd))


def list_transcripts(cwd: str) -> dict:
    """{session_id: mtime} for every conversation Claude has written for this
    cwd. Empty when the project dir doesn't exist. Never raises."""
    out: dict = {}
    try:
        with os.scandir(project_dir(cwd)) as it:
            for entry in it:
                name = entry.name
                if not name.endswith(".jsonl"):
                    continue
                sid = name[:-6]  # strip ".jsonl"
                if not _ID_RE.match(sid):
                    continue
                try:
                    out[sid] = entry.stat().st_mtime
                except OSError:
                    continue
    except OSError:
        pass
    return out


def gemini_dir() -> str:
    return os.path.join(os.path.expanduser("~"), ".gemini", "antigravity-cli")


def _gemini_last_path() -> str:
    return os.path.join(gemini_dir(), "cache", "last_conversations.json")


def gemini_folder_last(cwd: str) -> str | None:
    """The conversation Gemini's last_conversations.json records for `cwd`,
    or None. Never raises."""
    return _gemini_folder_last(os.path.normpath(cwd).lower()) if cwd else None


def _gemini_folder_last(norm_cwd: str) -> str | None:
    """The conversation Gemini's last_conversations.json records for this
    folder (the normalized, lower-cased path), or None. Never raises."""
    last_path = _gemini_last_path()
    try:
        with open(last_path, "r", encoding="utf-8") as fh:
            last_map = json.load(fh)
        for k, v in last_map.items():
            if os.path.normpath(k).lower() == norm_cwd and is_session_id(v):
                return v
    except Exception:
        pass
    return None


def list_gemini_transcripts(cwd: str) -> dict:
    """{session_id: mtime} for every conversation Gemini (Antigravity CLI) has
    recorded for `cwd`. Never raises.

    Only a conversation positively attributed to the folder counts: one whose
    metadata lists the folder among its WorkspaceURIs, or the folder's own
    entry in last_conversations.json. A conversation without metadata
    belongs to no folder: counting it as every folder's pinned cards to
    conversations from other folders. Gemini can write the metadata of a
    brand-new conversation late; live sync then pins it on a later tick."""
    base = gemini_dir()
    meta_path = os.path.join(base, "cache", "conversation_metadata.json")
    conv_dir = os.path.join(base, "conversations")
    norm_cwd = os.path.normpath(cwd).lower() if cwd else ""
    if not norm_cwd:
        return {}

    out: dict = {}
    if os.path.isdir(conv_dir):
        try:
            for name in os.listdir(conv_dir):
                if name.endswith(".db"):
                    sid = name[:-3]
                    if _ID_RE.match(sid):
                        try:
                            out[sid] = os.path.getmtime(os.path.join(conv_dir, name))
                        except OSError:
                            pass
        except OSError:
            pass

    meta_map = {}
    if os.path.isfile(meta_path):
        try:
            with open(meta_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            meta_map = data.get("conversations", {})
            if not isinstance(meta_map, dict):
                meta_map = {}
        except Exception:
            pass

    folder_last = _gemini_folder_last(norm_cwd)
    filtered = {}
    for sid, mtime in out.items():
        if sid == folder_last or _gemini_uris_match(meta_map.get(sid), norm_cwd):
            filtered[sid] = mtime
    return filtered


def _gemini_uris_match(info, norm_cwd: str) -> bool:
    """True when a conversation's metadata lists the folder in its
    WorkspaceURIs."""
    if not isinstance(info, dict):
        return False
    summary = info.get("summary")
    uris = summary.get("WorkspaceURIs") if isinstance(summary, dict) else None
    if not isinstance(uris, list):
        return False
    for u in uris:
        if isinstance(u, str) and u.startswith("file:///"):
            path = urllib.parse.unquote(u[8:])
            if os.path.normpath(path).lower() == norm_cwd:
                return True
    return False


def gemini_transcript_exists(cwd: str, session_id: str) -> bool:
    if not session_id:
        return False
    db_path = os.path.join(gemini_dir(), "conversations", f"{session_id}.db")
    return os.path.isfile(db_path)


def best_gemini_recovery_id(cwd: str, exclude=()) -> str | None:
    ex = set(exclude)
    cands = [(mt, sid) for sid, mt in list_gemini_transcripts(cwd).items()
             if sid not in ex]
    if not cands:
        return None
    cands.sort()
    return cands[-1][1]


def get_gemini_live_session(cwd: str, exclude=(), since: float = 0.0,
                            until: float = 0.0, switch=None) -> str | None:
    """Read the active Gemini session id for `cwd` from last_conversations.json
    or the newest conversation attributed to `cwd`, skipping any session_id
    in `exclude`. None when nothing is attributed to the folder: the caller
    then keeps the pin it has.

    `since` (the card's child reached STARTING, before it spawned) and
    `until` (it ended) keep only conversations written during that run, with
    no slack: nothing the child wrote can fall outside them, and anything
    just outside is another process, such as the child a Restart replaced.
    Without the window, a brand-new chat whose metadata Gemini has not
    written yet drops out and an OLDER attributed chat would win; a card
    closed in that window would save it. `switch` is (id, when) for a change of the folder's
    cache entry the caller saw during the run: a switch to an existing chat
    can leave its file untouched, so it counts as written at `when`, and it
    stays a candidate after the cache entry moves on."""
    norm_cwd = os.path.normpath(cwd).lower() if cwd else ""
    if not norm_cwd:
        return None
    ex = set(exclude or ())
    attributed = {sid: mt for sid, mt in list_gemini_transcripts(cwd).items()
                  if sid not in ex}
    if switch and switch[0] and switch[0] not in ex:
        sid, when = switch
        mt = attributed.get(sid)
        if mt is None:
            try:   # attributed when it was seen; still the card's if on disk
                mt = os.path.getmtime(os.path.join(gemini_dir(),
                                                   "conversations", f"{sid}.db"))
            except OSError:
                mt = None
        if mt is not None:
            attributed[sid] = max(mt, when)
    trans = {sid: mt for sid, mt in attributed.items()
             if (not since or mt >= since)
             and (not until or mt <= until)}
    last_sid = _gemini_folder_last(norm_cwd)
    if last_sid in ex:
        last_sid = None

    if last_sid and last_sid in trans:
        last_mt = trans[last_sid]
        newer = [sid for sid, mt in trans.items() if mt > last_mt + 1.0]
        if not newer:
            return last_sid

    if trans:
        cands = sorted(trans.items(), key=lambda x: x[1])
        return cands[-1][0]
    # a folder entry with no conversation file to date it is evidence only
    # when the caller asked for no run window
    return None if (since or until) else last_sid


def transcript_exists(cwd: str, session_id: str) -> bool:
    return bool(session_id) and os.path.isfile(
        transcripts.transcript_path(cwd, session_id))


def written_nowhere(session_id: str) -> bool:
    """True only when Claude has provably never written this conversation:
    no project folder holds `<id>.jsonl`. `claude --resume <id>` finds a
    conversation from any cwd (app/lanes.py), so this, not a miss in the
    agent's own folder, is what makes `--resume` fail. A folder that can't
    be read answers False, so a read error never costs an agent its resume.
    That is why each folder gets an `os.stat` and not `os.path.isfile`,
    which says False for a file it was denied."""
    if not is_session_id(session_id):
        return False
    name = f"{session_id}.jsonl"
    try:
        with os.scandir(transcripts.projects_root()) as it:
            for entry in it:
                try:
                    os.stat(os.path.join(entry.path, name))
                except (FileNotFoundError, NotADirectoryError):
                    continue  # not in this folder, or a stray file
                return False
    except FileNotFoundError:
        # no projects folder in a config dir that exists: Claude has written
        # nothing at all. A missing config dir (a drive not mounted yet)
        # raises the same error and proves nothing.
        return os.path.isdir(os.path.dirname(transcripts.projects_root()))
    except OSError:
        return False
    return True


def transcript_size(cwd: str, session_id: str) -> int:
    """Byte size of a pinned transcript, or 0 if missing/unreadable. Used to
    tell a barely-used STUB launch pin (the mark of an agent that /resumed
    away to another conversation) from a substantial one an agent still owns."""
    if not session_id:
        return 0
    try:
        return os.path.getsize(transcripts.transcript_path(cwd, session_id))
    except OSError:
        return 0


def resolve_live_ids(agents, lister=list_transcripts,
                     sizer=transcript_size) -> dict:
    """Given the currently-running Claude agents, return
    {key: corrected_session_id} for those whose pinned id no longer matches
    the transcript they are really writing.

    ONLY tracks folders with a SINGLE Claude agent, where "the transcript being
    written" is unambiguous. In a folder with two or more agents the filesystem
    cannot say WHICH agent owns WHICH transcript — a resume touches them all at
    launch, so mtime correlation guesses, and a wrong guess SWAPS two live
    conversations or strands one on an empty stub. That happened repeatedly
    (a good conversation got pushed onto a fresh /recap session while its real
    chat sat un-pinned on disk), so multi-agent folders are deliberately left
    exactly as launched/restored. A Claude pin with no transcript in any
    folder starts that agent fresh at restore
    (`TerminalAgent._recover_missing_resume_target`), and no Claude agent is
    ever moved onto another conversation there.

    For the single-agent case it proposes a transcript that:
      * is NOT the agent's own pin (nothing to do);
      * was modified DURING this agent's current run (mtime >= start - slack),
        so a pre-existing unrelated conversation is never adopted, and a
        freshly-minted-but-unused id is left alone until it actually gets used;
      * is newer than the agent's pinned transcript (or the pin is missing);
      * is not a near-empty STUB while the current pin is a real conversation
        (a fresh chat must earn the pin by accumulating content first).
    Worst case it changes nothing and the app behaves exactly as before.
    """
    groups = defaultdict(list)
    for a in agents:
        groups[transcripts.encode_project_dir(a.cwd)].append(a)

    updates: dict = {}
    for group in groups.values():
        if len(group) != 1:
            continue  # multi-agent folder: correlation is unsafe (see above)
        a = group[0]
        if not a.started_at:
            continue  # unknown start time -> can't correlate safely
        files = lister(a.cwd)
        if not files:
            continue
        best = None  # (mtime, sid)
        for sid, mt in files.items():
            if sid == a.pinned_id:
                continue
            if mt < a.started_at - _START_SLACK:
                continue  # written before this run — not ours
            if best is None or mt > best[0]:
                best = (mt, sid)
        if best is None:
            continue
        pin_mt = files.get(a.pinned_id)
        if pin_mt is None or best[0] > pin_mt:
            # never abandon a real conversation for a near-empty stub
            if (sizer(a.cwd, best[1]) < _STUB_BYTES
                    <= sizer(a.cwd, a.pinned_id)):
                continue
            updates[a.key] = best[1]
    return updates
