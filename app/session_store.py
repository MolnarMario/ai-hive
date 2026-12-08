"""Session persistence: atomic JSON in the per-user app-data folder.

A LOAD THAT FAILS NEVER STOPS THE LAUNCH
----------------------------------------
`load()` never raises. A file it cannot use (not UTF-8, which is what
PowerShell 5.1 `Set-Content` writes; truncated JSON; a root that is not an
object; a `workspaces` that is no list, or has no object in it) is renamed
to `session.json.bak` (a timestamped name when that exists) with a
`LOAD-FAIL` line, and the previous generation `session.json.1` is restored
(`LOAD-RECOVER`). A missing `session.json` beside a `session.json.1` is
recovered the same way: saves always leave a `session.json`, so a launch
stopped after the rename and before its first save.

`session.json.1` is the last good generation only until the second save
after that: the first save finds no `session.json` to copy, the second
copies the new, nearly empty session over it. So a failed load first
copies `session.json.1` aside to `session.json.1.keep` (a timestamped name
when that one exists), which nothing rotates or deletes.

What `load()` returns is normalized (`normalize_session`): `ui` is an
object, `workspaces` a list of objects, each `terminals` a list of objects.
Other entries are dropped with a `LOAD-SKIP` line. Anything else that stops
the launch reaches main.py's startup message, never a silent exit.

`load_notice` holds one message for the user after a failed load ("" when
the load was fine); main.py shows it once the window is up.
"""

import datetime
import json
import os
import shutil
from pathlib import Path

from PySide6.QtCore import QStandardPaths

from .perf_sections import perf_section


def normalize_session(data: dict, audit=None) -> dict:
    """`data` with the shape the startup readers assume, changed in place.
    Invalid entries are dropped (each with an audit line), never raised on."""
    def note(message):
        if audit is not None:
            audit(message)

    if "ui" in data and not isinstance(data["ui"], dict):
        note(f"LOAD-SKIP ui is {type(data['ui']).__name__}, not an object")
        data["ui"] = {}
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

    @staticmethod
    def _read(path: Path):
        """(data, "") for a usable file, (None, "") for a missing one and
        (None, why) for one that cannot be restored."""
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
        # with no usable workspace list the file restores nothing, and its
        # first save would rotate the good previous generation away
        wss = data.get("workspaces")
        if "workspaces" in data and not isinstance(wss, list):
            return None, f"workspaces is {type(wss).__name__}, not a list"
        if wss and not any(isinstance(wd, dict) for wd in wss):
            return None, "workspaces has no usable entry"
        return data, ""

    def load(self) -> dict:
        """The saved session, or {}. Never raises (module docstring)."""
        self.load_notice = ""
        try:
            return self._load()
        except Exception as e:  # noqa: BLE001 - recovery is best effort
            # e.g. a folder Windows refuses to list: the launch goes on, but
            # the previous generation is kept aside first if it can be
            self._audit(f"LOAD-ERROR {type(e).__name__}: {e}")
            try:
                self._keep_aside(self.path.with_suffix(".json.1"))
            except Exception:  # noqa: BLE001
                pass
            self.load_notice = (
                f"AI Hive could not read the folder of its saved session "
                f"({self.path.parent}), so it started with no workspaces.")
            return {}

    def _load(self) -> dict:
        data, why = self._read(self.path)
        if data is not None:
            return normalize_session(data, self._audit)
        prev = self.path.with_suffix(".json.1")
        bak = None
        if not why:
            # a save always leaves session.json, so a session.json.1 without
            # one means a launch renamed an unreadable file and stopped
            # before its first save: recover again rather than start empty
            if not prev.is_file():
                return {}
            self._audit(f"LOAD-FAIL {self.path.name} missing, "
                        f"{prev.name} present")
            lost = (f"AI Hive could not find its saved session "
                    f"({self.path.name})")
        else:
            # keep the unreadable file for post-mortem, never over an older one
            bak = self._archive(self.path, self.path.name + ".bak")
            self._audit(f"LOAD-FAIL {why} -> "
                        + (f"renamed to {bak.name}" if bak else "NOT archived"))
            lost = (f"AI Hive could not read its saved session "
                    f"({self.path.name})")
        kept = self._keep_aside(prev)
        older, prev_why = self._read(prev)
        where = [f"the unreadable file as {bak.name}"] if bak else []
        if older is not None:
            self._audit(f"LOAD-RECOVER from {prev.name}"
                        + (f" (kept as {kept.name})" if kept else ""))
            if kept:
                where.append(f"the restored copy as {kept.name}")
            self.load_notice = (
                f"{lost}, so it restored the previous copy ({prev.name}). "
                "Changes from the last moments before AI Hive closed may be "
                "missing." + self._kept_text(where))
            return normalize_session(older, self._audit)
        if prev_why:
            self._audit(f"LOAD-FAIL {prev.name} {prev_why}")
        if kept:
            where.append(f"the earlier copy as {kept.name}")
        self.load_notice = (
            f"{lost} and found no earlier copy it could use, so it started "
            "with no workspaces." + self._kept_text(where))
        return {}

    @staticmethod
    def _kept_text(where: list) -> str:
        return ("\n\nAI Hive kept " + " and ".join(where) + "."
                if where else "")

    def _unused(self, name: str) -> Path:
        """`name` in the session folder, or a timestamped variant of it when
        that file exists already."""
        path = self.path.with_name(name)
        if not path.exists():
            return path
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        path = self.path.with_name(f"{name}-{stamp}")
        n = 1
        while path.exists():
            n += 1
            path = self.path.with_name(f"{name}-{stamp}-{n}")
        return path

    def _archive(self, src: Path, name: str) -> "Path | None":
        """Move `src` out of the way to an unused name (copy when the move
        is refused). None when neither worked."""
        dest = self._unused(name)
        try:
            src.replace(dest)
            return dest
        except OSError:
            pass
        try:
            shutil.copy2(src, dest)
            return dest
        except OSError as e:
            self._audit(f"LOAD-BAK-FAIL {src.name}: {type(e).__name__}: {e}")
            return None

    def _keep_aside(self, prev: Path) -> "Path | None":
        """Copy `prev` to a name no save rotates, never over an existing
        file. None when there is nothing to keep or the copy failed."""
        if not prev.is_file():
            return None
        keep = self._unused(prev.name + ".keep")
        try:
            shutil.copy2(prev, keep)
        except OSError as e:
            self._audit(f"LOAD-KEEP-FAIL {prev.name}: {type(e).__name__}: {e}")
            return None
        return keep

    @perf_section("save_write")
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
