"""Session persistence: atomic JSON in the per-user app-data folder.

A LOAD THAT FAILS NEVER STOPS THE LAUNCH
----------------------------------------
`load()` never raises. A file it cannot use (not UTF-8, which is what
PowerShell 5.1 `Set-Content` writes; truncated JSON; a root that is not an
object) is renamed to `session.json.bak` with a `LOAD-FAIL` line, and the
previous generation `session.json.1` is tried next (`LOAD-RECOVER`). The
`.bak` name never replaces an older one (a timestamped name instead). A
version that is not a number (6, "6" and 6.0 all count) is a failed load
too: read as the oldest format, a v6 file would lose its lanes. A missing
`session.json` beside a `session.json.1` is recovered the same way: saves
always leave a `session.json`, so a launch stopped after the rename and
before its first save.

`session.json.1` is the last good generation only until the second save
after that: the first save finds no `session.json` to copy, the second
copies the new, nearly empty session over it. So a failed load first
copies `session.json.1` aside to `session.json.1.keep` (a timestamped name
when that one exists), which nothing rotates or deletes.

A workspace whose agent list restores nothing (not a list, or entries but
none usable) does not throw the rest away: the file is archived, that
workspace takes its agents from the previous copy's workspace of the same
id, and everything else loads as saved. With no usable previous copy, a
readable file in the wrong shape restores the parts it can (LOAD-SALVAGE).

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


def _as_version(value) -> "int | None":
    """A saved version as a number: 6, "6" and 6.0 all read as 6."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().isdecimal():
        try:
            return int(value.strip())
        except ValueError:      # past Python's digit limit
            return None
    return None


def _is_number(value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and value == value and abs(value) < 1e9)


# workspace fields that must be text when present; a missing one takes the
# reader's default (a new id, the home folder, the default layout)
_WORKSPACE_TEXT_FIELDS = ("id", "name", "project_path", "layout")
_AGENT_TEXT_FIELDS = ("name", "role", "cwd", "user_program", "model",
                      "effort", "permission_mode", "custom_command", "task",
                      "provider")


def _restorable(td) -> bool:
    """Whether the window can rebuild this agent record: the loader skips
    every record AgentSpec.from_dict refuses (an unknown kind, a font size
    that is no number), so recovery uses the same test."""
    if not isinstance(td, dict):
        return False
    try:
        from .process_worker import AgentSpec
    except Exception:  # noqa: BLE001 - the shape test alone, then
        return True
    # judged as it will load: normalization drops a malformed field (a null
    # user_args) and keeps the agent, so that alone must not condemn it
    wrapped = {"workspaces": [{"terminals": [dict(td)]}]}
    normalize_session(wrapped)
    try:
        AgentSpec.from_dict(wrapped["workspaces"][0]["terminals"][0])
    except Exception:  # noqa: BLE001
        return False
    return True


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
    ui = data.get("ui")
    if isinstance(ui, dict):
        # the window reads these with .get() and int() while it is built
        win = ui.get("window")
        if "window" in ui and not isinstance(win, dict):
            note(f"LOAD-SKIP ui.window is {type(win).__name__}, "
                 "not an object")
            del ui["window"]
        elif isinstance(win, dict):
            for key in ("w", "h"):
                if key in win and not _is_number(win[key]):
                    note(f"LOAD-SKIP ui.window.{key} {win[key]!r}")
                    del win[key]
        if "sidebar_width" in ui and not (ui["sidebar_width"] is None
                                          or _is_number(ui["sidebar_width"])):
            note(f"LOAD-SKIP ui.sidebar_width {ui['sidebar_width']!r}")
            del ui["sidebar_width"]
        # the sidebar uses each entry as a dict key while the window builds
        trees = ui.get("file_trees_open")
        if "file_trees_open" in ui and not (isinstance(trees, list) and all(
                isinstance(t, str) for t in trees)):
            note(f"LOAD-SKIP ui.file_trees_open {trees!r}")
            ui["file_trees_open"] = ([t for t in trees if isinstance(t, str)]
                                     if isinstance(trees, list) else [])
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
            # read as paths and names before the window exists: a list
            # where a folder belongs would raise in os.path.isdir
            for key in _WORKSPACE_TEXT_FIELDS:
                if key in wd and not isinstance(wd[key], str):
                    note(f"LOAD-SKIP workspace #{i} {key} is "
                         f"{type(wd[key]).__name__}, not text")
                    del wd[key]
            if "terminals" in wd:
                tds = wd["terminals"]
                if not isinstance(tds, list):
                    note(f"LOAD-SKIP workspace #{i} terminals is "
                         f"{type(tds).__name__}, not a list")
                    tds = []
                # the loader looks a kind up in a set before its own guard,
                # so a kind that is no text would stop every workspace
                good = [td for td in tds if isinstance(td, dict) and isinstance(
                    td.get("kind", ""), str)]
                if len(good) != len(tds):
                    note(f"LOAD-SKIP workspace #{i}: {len(tds) - len(good)} "
                         "terminal entries are not objects with a text kind")
                for td in good:
                    # AgentSpec.from_dict passes these through unconverted,
                    # and os.path.isdir on a list cwd raises mid-restore; a
                    # dropped field takes the default (cwd: the workspace)
                    for key in _AGENT_TEXT_FIELDS:
                        if key in td and not isinstance(td[key], str):
                            note(f"LOAD-SKIP workspace #{i} agent "
                                 f"{td.get('name')!r} {key} is "
                                 f"{type(td[key]).__name__}, not text")
                            del td[key]
                    args = td.get("user_args")
                    if "user_args" in td and not (isinstance(args, list) and all(
                            isinstance(a, str) for a in args)):
                        note(f"LOAD-SKIP workspace #{i} agent "
                             f"{td.get('name')!r} user_args {args!r}")
                        del td["user_args"]
                    # restore_scheduled iterates it while the window builds
                    if "scheduled" in td and not isinstance(
                            td["scheduled"], (list, type(None))):
                        note(f"LOAD-SKIP workspace #{i} agent "
                             f"{td.get('name')!r} scheduled is "
                             f"{type(td['scheduled']).__name__}, not a list")
                        del td["scheduled"]
                wd["terminals"] = good
            kept.append(wd)
        data["workspaces"] = kept
    if "sidebar" in data:
        # _normalize_layout iterates a category's children and looks ids up
        # in a set: null children or a list id would raise mid-restore
        nodes = data["sidebar"]
        if not isinstance(nodes, list):
            note(f"LOAD-SKIP sidebar is {type(nodes).__name__}, not a list")
            del data["sidebar"]
        else:
            for n in nodes:
                if not isinstance(n, dict):
                    continue
                if "id" in n and not isinstance(n["id"], str):
                    note(f"LOAD-SKIP sidebar node id {n['id']!r}")
                    n["id"] = None
                if n.get("type") == "category":
                    kids = n.get("children")
                    good = ([c for c in kids if isinstance(c, str)]
                            if isinstance(kids, list) else [])
                    if kids is not None and good != kids:
                        note(f"LOAD-SKIP sidebar category {n.get('name')!r} "
                             "children that are not workspace ids")
                    n["children"] = good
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
        """(dict, "") for a usable file, (None, "") for a missing one,
        (None, why) for one that is not a JSON object, and (dict, why) for
        an object whose shape is wrong (`_shape_problem`)."""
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
        # RecursionError: nesting deeper than the parser goes
        except (ValueError, OSError, RecursionError) as e:
            return None, f"{type(e).__name__}: {e}"
        if not isinstance(data, dict):
            return None, f"root is {type(data).__name__}, not an object"
        return data, self._shape_problem(data)

    def _usable(self, path: Path):
        """(dict, "") for a file to restore, (None, why) for one that is not
        (why is "" for a missing file). A JSON object whose shape is wrong
        comes back as (None, why) too; `_read` gives its data."""
        data, why = self._read(path)
        return (None, why) if why else (data, "")

    @staticmethod
    def _shape_problem(data: dict) -> str:
        """Why a JSON object cannot be restored as it is, or "". Changes a
        quoted version into its number."""
        # the version picks the migrations: read as the wrong one, a v6
        # file would lose its lanes, so one that names no version is not
        # used at all (a missing version is the oldest format, as always)
        if "version" in data:
            version = _as_version(data["version"])
            if version is None:
                return f"version {data['version']!r} is not a number"
            data["version"] = version
        # with no usable workspace list the file restores nothing, and its
        # first save would rotate the good previous generation away
        wss = data.get("workspaces")
        if "workspaces" in data and not isinstance(wss, list):
            return f"workspaces is {type(wss).__name__}, not a list"
        if wss and not any(isinstance(wd, dict) for wd in wss):
            return "workspaces has no usable entry"
        return ""

    @staticmethod
    def _bad_agent_lists(data: dict) -> list:
        """The workspaces whose agent list restores nothing: not a list, or
        entries but none the model can restore. Their agents may still be in
        the previous copy, and their first save would rotate it away."""
        bad = []
        for wd in data.get("workspaces") or []:
            if not isinstance(wd, dict) or "terminals" not in wd:
                continue
            tds = wd["terminals"]
            if not isinstance(tds, list) or (
                    tds and not any(_restorable(td) for td in tds)):
                bad.append(wd)
        return bad

    def _patch_agent_lists(self, primary: dict) -> dict:
        """`primary` with each unusable agent list taken from the previous
        copy's workspace of the same id (empty when there is none). The
        original is copied to .bak and the previous copy kept aside first,
        then the repaired session replaces session.json (never rotating
        session.json.1), so a launch that stops before its first save does
        not roll the healthy workspaces back to the previous copy."""
        bad = self._bad_agent_lists(primary)
        bak = self._archive(self.path, self.path.name + ".bak", move=False)
        prev = self.path.with_suffix(".json.1")
        kept = self._keep_aside(prev)
        older, _ = self._usable(prev)
        if older and _as_version(older.get("version")) != _as_version(
                primary.get("version")):
            # the primary's version picks the migrations: records from
            # another version would lose fields (a lane) in the wrong one
            self._audit("LOAD-SKIP previous copy is another session version")
            older = None
        by_id = {}
        for wd in (older or {}).get("workspaces") or []:
            if isinstance(wd, dict) and isinstance(wd.get("id"), str):
                by_id[wd["id"]] = wd
        names = []
        for wd in bad:
            source = by_id.get(wd.get("id")) if isinstance(
                wd.get("id"), str) else None
            tds = source.get("terminals") if source else None
            wd["terminals"] = tds if isinstance(tds, list) else []
            names.append(str(wd.get("name") or "a workspace"))
            self._audit(f"LOAD-FAIL workspace {wd.get('id')!r} terminals "
                        f"unusable -> "
                        + (f"{len(wd['terminals'])} from {prev.name}"
                           if source else "none"))
        where = [f"the original file as {bak.name}"] if bak else []
        if kept:
            where.append(f"the previous copy as {kept.name}")
        normalize_session(primary, self._audit)
        if bak:
            self._replace_quietly(primary)
        self.load_notice = (
            "AI Hive could not read the agents of "
            + ", ".join(names) + f" in its saved session ({self.path.name}),"
            f" so it restored them from the previous copy ({prev.name}) "
            "where it could. Everything else loaded as saved."
            + self._kept_text(where))
        return primary

    def _replace_quietly(self, data: dict) -> None:
        """Write `data` over session.json atomically WITHOUT the rolling
        copy save() makes: session.json.1 stays the previous generation."""
        tmp = self.path.with_suffix(".json.tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            os.replace(tmp, self.path)
            self._audit("LOAD-REPAIR wrote the repaired session")
        except (OSError, TypeError, ValueError) as e:
            self._audit(f"LOAD-REPAIR-FAIL {type(e).__name__}: {e}")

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
        primary, why = self._read(self.path)
        if not why and primary is not None:
            if self._bad_agent_lists(primary):
                return self._patch_agent_lists(primary)
            skipped = []

            def note(message):
                skipped.append(message)
                self._audit(message)
            normalize_session(primary, note)
            for i, wd in enumerate(primary.get("workspaces") or []):
                lost = [td for td in wd.get("terminals") or []
                        if not _restorable(td)]
                if lost:
                    note(f"LOAD-SKIP workspace #{i}: {len(lost)} agent "
                         "records the window cannot restore")
            if skipped:
                # the first save rotates this trimmed session over
                # session.json.1, which may hold the only intact copy
                bak = self._archive(self.path, self.path.name + ".bak",
                                    move=False)
                kept = self._keep_aside(self.path.with_suffix(".json.1"))
                where = [f"the original file as {bak.name}"] if bak else []
                if kept:
                    where.append(f"the previous copy as {kept.name}")
                self.load_notice = (
                    "AI Hive skipped parts of its saved session "
                    f"({self.path.name}) that it could not read. Everything "
                    "else loaded as saved." + self._kept_text(where))
            return primary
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
        data, prev_why = self._usable(prev)
        where = []
        if bak:
            where.append(f"the unreadable file as {bak.name}")
        if data is not None:
            self._audit(f"LOAD-RECOVER from {prev.name}"
                        + (f" (kept as {kept.name})" if kept else ""))
            if kept:
                where.append(f"the restored copy as {kept.name}")
            self.load_notice = (
                f"{lost}, so it restored the previous copy ({prev.name}). "
                "Changes from the last moments before AI Hive closed may be "
                "missing." + self._kept_text(where))
            return normalize_session(data, self._audit)
        if prev_why:
            self._audit(f"LOAD-FAIL {prev.name} {prev_why}")
        if kept:
            where.append(f"the earlier copy as {kept.name}")
        if primary is not None and _as_version(
                primary.get("version", 1)) is not None:
            # readable JSON in the wrong shape and nothing better: restore
            # the parts that make sense (the file itself is archived). Not
            # with a version that is no number: read as the oldest format,
            # its lanes would be lost
            self._audit(f"LOAD-SALVAGE {self.path.name}")
            self.load_notice = (
                f"{lost} in full and found no earlier copy it could use, so "
                "it restored the parts it could read. Some workspaces or "
                "agents may be missing." + self._kept_text(where))
            normalize_session(primary, self._audit)
            if bak:
                # the original is archived: a launch that stops before its
                # first save would otherwise come back to defaults
                self._replace_quietly(primary)
            return primary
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

    def _archive(self, src: Path, name: str,
                 move: bool = True) -> "Path | None":
        """Move `src` out of the way to an unused name (copy when the move
        is refused, or with move=False). None when neither worked."""
        dest = self._unused(name)
        if move:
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
