"""Saved prompts: messages the user reuses, each with an optional shortcut.

Qt-free: the rows, what a stored row must look like, and which keys a prompt
may take. The window and the sending are `app/widgets/saved_prompts.py`.

A row is {"id", "name", "text", "key"}. The list belongs to the user, not to a
workspace, and is stored under "ui" in the session file. `key` is a shortcut as
QKeySequence spells it ("Ctrl+Shift+1"), or "".

KEYS are Ctrl+Shift plus a digit or a letter, because that is the one family a
focused terminal leaves to the app (`TerminalView.event`). Not the ones the
terminal handles itself (TERMINAL_LETTERS), and not the ones the window uses,
which the caller passes as `taken`. Letters are offered beside the digits for
keyboards that need Shift to type a digit (French, Czech): there
Ctrl+Shift+1 never arrives as such.
"""

import uuid

from .coordination import sanitize_text

NAME_MAX = 60
PREFIX = "Ctrl+Shift+"
# select all, copy, paste, cut, redo
TERMINAL_LETTERS = "ACVXZ"
KEYS = tuple(PREFIX + c for c in "123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
             if c not in TERMINAL_LETTERS)


def new(name: str = "", text: str = "", key: str = "") -> dict:
    return {"id": uuid.uuid4().hex, "name": name, "text": text, "key": key}


def clean(rows, taken=()) -> tuple[list, int]:
    """(the usable rows of a session record, how many were not). One bad row
    never costs the others. A key that is not offered any more, or that two
    rows hold, is dropped and the prompt kept."""
    out, bad, used, ids = [], 0, set(taken), set()
    if not isinstance(rows, list):
        return [], int(rows is not None)
    for row in rows:
        text = row.get("text") if isinstance(row, dict) else None
        if not isinstance(text, str) or not text.strip():
            bad += 1
            continue
        pid, name, key = row.get("id"), row.get("name"), row.get("key")
        if not isinstance(pid, str) or not pid or pid in ids:
            pid = uuid.uuid4().hex
        if key not in KEYS or key in used:
            key = ""
        ids.add(pid)
        used.add(key)
        out.append({"id": pid, "text": sanitize_text(text), "key": key,
                    "name": sanitize_text(name)[:NAME_MAX]
                    if isinstance(name, str) else ""})
    return out, bad


def title(row: dict) -> str:
    """The prompt's name, or the start of its text when it has none."""
    name = row["name"].strip()
    if name:
        return name
    line = next((s.strip() for s in row["text"].splitlines() if s.strip()),
                "")
    return (line[:39] + "…" if len(line) > 40 else line) or "New prompt"


def free_keys(rows, pid: str, taken=()) -> list:
    """The keys prompt `pid` can have: not the window's, nor another
    prompt's."""
    used = {r["key"] for r in rows if r["id"] != pid} | set(taken)
    return [k for k in KEYS if k not in used]
