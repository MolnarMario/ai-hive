"""Session persistence: atomic JSON in the per-user app-data folder.

A LOAD THAT FAILS NEVER STOPS THE LAUNCH
----------------------------------------
`load()` never raises. A file it cannot use (not UTF-8, which is what
PowerShell 5.1 `Set-Content` writes; truncated JSON; a root that is not an
object) is renamed to `session.json.bak` with a `LOAD-FAIL` line, and the
previous generation `session.json.1` is tried next (`LOAD-RECOVER`).

`session.json.1` is the last good generation only until the second save
after that: the first save finds no `session.json` to copy, the second
copies the new, nearly empty session over it. So a failed load first
copies `session.json.1` aside to `session.json.1.keep` (a timestamped name
when that one exists), which nothing rotates or deletes.

Whatever is returned is normalized first (`normalize_session`): `ui` is an
object, `workspaces` a list of objects, each `terminals` a list of objects.
An entry that is not is dropped with a `LOAD-SKIP` line, so a hand-edited
field cannot crash the readers that run before the window exists.

`load_notice` holds one message for the user after a failed load ("" when
the load was fine); main.py shows it once the window is up.
"""

import datetime
import json
import os
import shutil
from pathlib import Path

from PySide6.QtCore import QStandardPaths


def normalize_session(data: dict, audit=None) -> dict:
    """`data` with the shape every reader assumes, changed in place. Invalid
    entries are dropped (each with an audit line), never raised on. Missing
    fields stay missing: the readers' own defaults apply."""
    def note(message):
        if audit is not None:
            audit(message)

    if "ui" in data and not isinstance(data["ui"], dict):
        note(f"LOAD-SKIP ui is {type(data['ui']).__name__}, not an object")
        data["ui"] = {}
    version = data.get("version")
    if "version" in data and (isinstance(version, bool)
                              or not isinstance(version, int)):
        note(f"LOAD-SKIP version {version!r} is not a number")
        del data["version"]
    if "workspaces" in data:
        wss = data["workspaces"]
        if not isinstance(wss, list):
            note(f"LOAD-SKIP workspaces is {type(wss).__name__}, not a list")
            wss = []
        kept = []
        for i, wd in enumerate(wss):
            if not isinstance(wd, dict):
                note(f"LOAD-SKIP workspace #{i} is {type(wd).__name__}, "
                     "not an object")
                continue
            if "terminals" in wd:
                tds = wd["terminals"]
                if not isinstance(tds, list):
                    note(f"LOAD-SKIP workspace #{i} terminals is "
                         f"{type(tds).__name__}, not a list")
                    tds = []
                good = [td for td in tds if isinstance(td, dict)]
                if len(good) != len(tds):
                    note(f"LOAD-SKIP workspace #{i}: {len(tds) - len(good)} "
                         "terminal entries are not objects")
                wd["terminals"] = good
            kept.append(wd)
        data["workspaces"] = kept
    return data


class SessionStore:
    def __init__(self, path: Path | None = None):
        if path is None:
            base = QStandardPaths.writableLocation(
                QStandardPaths.StandardLocation.AppDataLocation)
            path = Path(base) / "session.json"
        self.path = Path(path)
        self.load_notice = ""       # set by a failed load(), for the user

    def _read(self, path: Path):
        """(dict, "") for a usable file, (None, why) for an unusable one,
        (None, "") for a missing one."""
        try:
            # utf-8-sig tolerates a leading BOM (e.g. if the file was ever
            # written by a BOM-adding editor/tool): a BOM must never make us
            # treat a valid session as corrupt and wipe the user's workspaces
            with open(path, encoding="utf-8-sig") as f:
                data = json.load(f)
        except FileNotFoundError:
            return None, ""
        # ValueError covers JSONDecodeError and UnicodeDecodeError (a file
        # that is not UTF-8, e.g. written by PowerShell 5.1 Set-Content)
        except (ValueError, OSError) as e:
            return None, f"{type(e).__name__}: {e}"
        if not isinstance(data, dict):
            return None, f"root is {type(data).__name__}, not an object"
        return data, ""

    def load(self) -> dict:
        """The saved session, or {}. Never raises (module docstring)."""
        self.load_notice = ""
        data, why = self._read(self.path)
        if data is not None:
            return normalize_session(data, self._audit)
        if not why:
            return {}
        # keep the corrupt file for post-mortem
        self._audit(f"LOAD-FAIL {why} -> renamed to .bak")
        try:
            self.path.replace(self.path.with_suffix(".json.bak"))
        except OSError:
            pass
        prev = self.path.with_suffix(".json.1")
        kept = self._keep_aside(prev)
        data, prev_why = self._read(prev)
        bak = self.path.name + ".bak"
        if data is not None:
            self._audit(f"LOAD-RECOVER from {prev.name}"
                        + (f" (kept as {kept.name})" if kept else ""))
            self.load_notice = (
                f"AI Hive could not read its saved session ({self.path.name}),"
                f" so it restored the previous copy ({prev.name}). Changes "
                "from the last moments before AI Hive closed may be missing."
                f"\n\nThe unreadable file was kept as {bak}"
                + (f" and the restored copy as {kept.name}." if kept else "."))
            return normalize_session(data, self._audit)
        if prev_why:
            self._audit(f"LOAD-FAIL {prev.name} {prev_why}")
        self.load_notice = (
            f"AI Hive could not read its saved session ({self.path.name}) and "
            "found no earlier copy it could use, so it started with no "
            f"workspaces.\n\nThe unreadable file was kept as {bak}"
            + (f" and the earlier copy as {kept.name}." if kept else "."))
        return {}

    def _keep_aside(self, prev: Path) -> "Path | None":
        """Copy `prev` to a name no save rotates, never over an existing
        file. None when there is nothing to keep or the copy failed."""
        if not prev.is_file():
            return None
        keep = prev.with_name(prev.name + ".keep")
        if keep.exists():
            stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
            keep = prev.with_name(f"{prev.name}.keep-{stamp}")
            n = 1
            while keep.exists():
                n += 1
                keep = prev.with_name(f"{prev.name}.keep-{stamp}-{n}")
        try:
            shutil.copy2(prev, keep)
        except OSError as e:
            self._audit(f"LOAD-KEEP-FAIL {prev.name}: {type(e).__name__}: {e}")
            return None
        return keep

    def save(self, data: dict) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            # rolling previous-generation copy (copy, not rename: a crash
            # between two renames could leave NO session.json at all). Any
            # bad write (app bug or an external tool editing the file) is
            # recoverable from session.json.1.
            if self.path.exists():
                shutil.copy2(self.path, self.path.with_suffix(".json.1"))
            os.replace(tmp, self.path)
            wss = data.get("workspaces") or []
            self._audit("SAVE ws=%d terminals=%s"
                        % (len(wss), [len(w.get("terminals") or [])
                                      for w in wss]))
            return True
        except (OSError, TypeError, ValueError) as e:
            # a save that fails SILENTLY is how agents vanish without a trace
            # in the log: record the failure itself (an instance once
            # stopped saving and nothing showed why)
            self._audit(f"SAVE-FAIL {type(e).__name__}: {e}")
            return False

    def audit(self, message: str) -> None:
        """Public forensic line for callers upstream of save() (e.g. the
        MainWindow): a save that is SUPPRESSED or fails while BUILDING its
        payload never reaches save()'s own try/except, so without this it
        would leave no trace at all, which is precisely how agents have
        vanished silently before."""
        self._audit(message)

    def _audit(self, message: str) -> None:
        """One forensic line per save / load-failure (timestamp + pid), so a
        clobbered or wiped session is attributable after the fact. Best-effort
        and size-capped."""
        try:
            log = self.path.with_suffix(".log")
            if log.exists() and log.stat().st_size > 256 * 1024:
                log.replace(log.with_suffix(".log.1"))  # keep one generation
            stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with open(log, "a", encoding="utf-8") as f:
                f.write(f"{stamp} pid={os.getpid()} {message}\n")
        except OSError:
            pass
