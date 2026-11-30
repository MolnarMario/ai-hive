"""Lane reviewers: who reviews a lane's work before its "Task done" flag,
and who reviews the integrator's pull request before it merges.

A reviewer is {"provider", "model", "effort"}: Codex (`codex review`) or
Claude (`claude -p`), the two CLIs with a review that is verified read-only
headless. A workspace keeps one list for its implementers (lane agents) and
one for its integrator; a card can override its own list (the user's choice,
from the card's tray or lane chip). The default everywhere is GPT-6.2-Sol at
high effort (DEFAULT_REVIEWERS). More than one reviewer is allowed: each
reviews the same diff.

Agents never see a reviewer's command line. Every lane prompt names one
fixed command, `aihive-review --base <ref>` (REVIEW_COMMAND), and this module
is what it runs (`main`). It reads the agent's CURRENT reviewers from a
JSON file AI Hive rewrites whenever they change (write_file; the agent's
REVIEWERS_ENV points at it), runs every reviewer at once and prints each
one's findings. That is why a change takes effect at the agent's next
review with no restart: a launch prompt is fixed for the life of the
conversation, and so is the `--settings` file Claude Code pre-approves
commands from (it pins the file's launch-time content). A fixed command
also keeps that pre-approval exact (session_hook.LANE_REVIEW_COMMANDS): a
rule per reviewer choice would be hundreds of rules, and a wildcard in the
middle would let `-c sandbox_mode=...` through.

The reviewers run from argv lists, never a shell, and every model and
effort is checked against a plain token pattern (clean), so a hand-edited
session file can't turn a reviewer into a different command. Codex runs
with `sandbox_mode=read-only`. Claude runs with no editing tool, no
settings file, no MCP server, dontAsk and only git's read commands
allowed: `--allowedTools` only ADDS approvals, so an inherited Bash(git:*)
let a review run git writes until `--setting-sources=` loaded no settings
at all (measured: with `local` a worktree's settings.local.json still let
it run `git tag`). --no-session-persistence: a saved review transcript in
a lane folder would show up as a conversation to resume there. A plain
prompt, not the /code-review skill: under -p the skill reports its
findings in a UI tool and prints only a summary (measured, claude
2.1.332).

Stdlib-only and import-free at the top, like session_hook: the
`aihive-review` shim runs this file as a script, and it must start fast.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading

REVIEW_COMMAND = "aihive-review"
# the agent's reviewers file (write_file), set per agent by the manager
REVIEWERS_ENV = "AIHIVE_REVIEWERS"
REVIEWERS_DIRNAME = "reviewers"     # <board dir>/reviewers/<uid>.json
FILE_VERSION = 1

# Who can review. Gemini (agy) and Grok have headless modes too, but no
# read-only review AI Hive has verified, so they are not offered.
REVIEWER_PROVIDERS = ("openai", "claude")
PROVIDER_LABELS = {"openai": "Codex", "claude": "Claude"}
EXE_NAMES = {"openai": "codex", "claude": "claude"}
EFFORTS = {"openai": ("low", "medium", "high", "xhigh"),
           "claude": ("low", "medium", "high", "xhigh", "max")}
DEFAULT_EFFORT = "high"
DEFAULT_MODELS = {"openai": "gpt-6.2-sol", "claude": "claude-opus-5-5"}
DEFAULT_REVIEWERS = ({"provider": "openai", "model": "gpt-6.2-sol",
                      "effort": "high"},)
MAX_REVIEWERS = 4
# the two lists a workspace keeps (Workspace.reviewers)
ROLES = ("lane", "integrator")

# a model id or effort becomes one argument: letters, digits and the
# punctuation model ids use, never a leading "-" that would read as a flag
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/\[\]-]{0,79}")
_BASE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")

CLAUDE_REVIEW_TOOLS = ("Read,Grep,Glob,Bash(git diff:*),Bash(git log:*),"
                       "Bash(git show:*),Bash(git status:*)")
CLAUDE_REVIEW_PROMPT = (
    "Review every change this branch adds since {base} (git diff "
    "{base}...HEAD) for correctness bugs. Change nothing. "
    "For each finding give the file and line, a severity (important, nit or "
    "pre_existing) and a concrete failure scenario. End with the line NO "
    "FINDINGS when there is nothing to fix.")


# ------------------------------------------------------------- the model ---

def clean(value) -> list | None:
    """The valid reviewers in `value`, in order, without duplicates and at
    most MAX_REVIEWERS; None when `value` holds none (the caller then uses
    the next list down: the workspace's, then DEFAULT_REVIEWERS). A missing
    or unknown effort becomes DEFAULT_EFFORT, a missing model the
    provider's default."""
    if not isinstance(value, (list, tuple)):
        return None
    out = []
    for item in value:
        if not isinstance(item, dict):
            continue
        provider = item.get("provider")
        if provider not in REVIEWER_PROVIDERS:
            continue
        model = item.get("model")
        model = (model.strip() if isinstance(model, str) else "") \
            or DEFAULT_MODELS[provider]
        if not _TOKEN.fullmatch(model):
            continue
        effort = item.get("effort")
        effort = effort.strip().lower() if isinstance(effort, str) else ""
        if effort not in EFFORTS[provider]:
            effort = DEFAULT_EFFORT
        r = {"provider": provider, "model": model, "effort": effort}
        if r not in out:
            out.append(r)
        if len(out) >= MAX_REVIEWERS:
            break
    return out or None


def resolve(*lists) -> list:
    """The first of `lists` that holds a reviewer, else the default."""
    for value in lists:
        got = clean(value)
        if got:
            return got
    return [dict(r) for r in DEFAULT_REVIEWERS]


def model_label(provider: str, model: str) -> str:
    """A model as the New Agent dialog names it ("gpt-6.2-sol" ->
    "GPT-6.2-Sol"), or the id itself."""
    try:
        from app import providers
    except ImportError:         # run as a script: ids are fine
        return model
    if provider == "openai":
        catalog = providers.CODEX_MODELS
    else:
        catalog = providers.CLAUDE_MODELS + CLAUDE_FULL_IDS
    for label, value in catalog:
        if value and value == model:
            return label
    return model


# the Claude reviewer's choices name models by full id (an alias resolves
# to whatever the INSTALLED CLI thinks is newest, so a label could lie)
CLAUDE_FULL_IDS = (
    ("Opus 5.5", "claude-opus-5-5"),
    ("Sonnet 5.5", "claude-sonnet-5-5"),
    ("Fable 5.2", "claude-fable-5-2"),
    ("Haiku 5.5", "claude-haiku-5-5"),
)


def model_choices(provider: str, codex_catalog=None) -> list:
    """(label, model id) pairs a reviewer row offers for `provider`.
    `codex_catalog`: the live Codex picker list (providers.
    codex_available_models), when the caller has it."""
    if provider == "openai":
        catalog = codex_catalog or ()
        try:
            from app import providers
            catalog = catalog or providers.CODEX_MODELS
        except ImportError:
            pass
        return [(label, value) for label, value in catalog
                if value and _TOKEN.fullmatch(value)]
    if provider == "claude":
        older = []
        try:
            from app import providers
            older = [(label, value) for label, value in providers.CLAUDE_MODELS
                     if value.startswith("claude-")]
        except ImportError:
            pass
        seen = {v for _l, v in CLAUDE_FULL_IDS}
        return list(CLAUDE_FULL_IDS) + [p for p in older if p[1] not in seen]
    return []


def label(r: dict) -> str:
    """"Codex GPT-6.2-Sol (high)" for one reviewer."""
    return (f"{PROVIDER_LABELS.get(r.get('provider'), '?')} "
            f"{model_label(r.get('provider', ''), r.get('model', ''))} "
            f"({r.get('effort', '')})")


def summary(reviewers) -> str:
    """Every reviewer in `reviewers`, for a tooltip or a prompt."""
    return ", ".join(label(r) for r in resolve(reviewers))


def is_default(reviewers) -> bool:
    return clean(reviewers) == [dict(r) for r in DEFAULT_REVIEWERS]


# -------------------------------------------------------- the commands ---

def argv(r: dict, base: str, program: str = "") -> list:
    """The read-only review `r` runs on everything since `base`."""
    model, effort = r["model"], r["effort"]
    if r["provider"] == "openai":
        return [program or "codex", "review", "--base", base,
                "-c", f"model={model}", "-c", f"review_model={model}",
                "-c", f"model_reasoning_effort={effort}",
                "-c", "sandbox_mode=read-only"]
    return [program or "claude", "-p", CLAUDE_REVIEW_PROMPT.format(base=base),
            "--model", model, "--effort", effort,
            "--setting-sources=", "--tools", "Read,Grep,Glob,Bash",
            "--strict-mcp-config", "--permission-mode", "dontAsk",
            "--no-session-persistence",
            "--allowedTools", CLAUDE_REVIEW_TOOLS]


def prompt_command(base_ref: str) -> str:
    """The exact text a lane or integrator prompt tells the agent to run."""
    return f"{REVIEW_COMMAND} --base {base_ref}"


# ------------------------------------------------------- the agent file ---

def file_path(board_dir: str, uid: str) -> str:
    """<board dir>/reviewers/<uid>.json, or "" for a uid that is not a
    plain file name (the uid comes from the session file)."""
    uid = str(uid or "")
    if (not uid or uid in (".", "..") or os.path.basename(uid) != uid
            or ":" in uid or not board_dir):
        return ""
    return os.path.join(board_dir, REVIEWERS_DIRNAME, uid + ".json")


def write_file(path: str, reviewers, role: str = "lane",
               programs: dict | None = None) -> bool:
    """Write an agent's reviewers for the runner. Rewritten only when it
    changed. False when it could not be written."""
    if not path:
        return False
    rs = resolve(reviewers)
    data = {"version": FILE_VERSION, "role": role,
            "reviewers": [{**r, "label": label(r)} for r in rs],
            "programs": {k: v for k, v in (programs or {}).items()
                         if k in REVIEWER_PROVIDERS and isinstance(v, str)
                         and v}}
    text = json.dumps(data, indent=1)
    try:
        try:
            with open(path, encoding="utf-8") as f:
                if f.read() == text:
                    return True
        except (OSError, ValueError):
            pass
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def read_file(path: str) -> tuple:
    """(reviewers, labels, programs, note) from an agent's file. A missing
    or broken file gives the default reviewers and a note saying so."""
    note = ""
    data = {}
    if not path:
        note = (f"{REVIEWERS_ENV} is not set (an agent started before "
                f"AI Hive had reviewers): using the default reviewer.")
    else:
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError) as e:
            note = (f"Could not read {path} ({type(e).__name__}): using the "
                    f"default reviewer.")
    if not isinstance(data, dict):
        data = {}
    rs = resolve(data.get("reviewers"))
    labels = {}
    for item in data.get("reviewers") or []:
        if isinstance(item, dict) and isinstance(item.get("label"), str):
            key = (item.get("provider"), item.get("model"), item.get("effort"))
            labels[key] = item["label"]
    programs = data.get("programs")
    programs = programs if isinstance(programs, dict) else {}
    return rs, labels, programs, note


# -------------------------------------------------------------- shims ---

def write_shims(bin_dir: str, python_exe: str = "") -> bool:
    """Put `aihive-review` in `bin_dir`: a .cmd for PowerShell and cmd.exe
    (Codex, Grok and Claude Code's PowerShell tool) and an extensionless sh
    script for Git Bash (Claude Code's Bash tool), the layout npm uses for
    its own shims. Both run this file with AI Hive's Python. pythonw is
    swapped for python: a review must print."""
    py = python_exe or sys.executable
    folder, name = os.path.split(py)
    if name.lower() == "pythonw.exe":
        alt = os.path.join(folder, "python.exe")
        py = alt if os.path.isfile(alt) else py
    script = os.path.abspath(__file__)
    cmd = ("@echo off\r\n"
           f"\"{py.replace('%', '%%')}\" \"{script.replace('%', '%%')}\" %*\r\n")

    def sq(text):
        return "'" + text.replace("\\", "/").replace("'", "'\\''") + "'"
    sh = f"#!/bin/sh\nexec {sq(py)} {sq(script)} \"$@\"\n"
    try:
        os.makedirs(bin_dir, exist_ok=True)
        for fname, text in ((REVIEW_COMMAND + ".cmd", cmd),
                            (REVIEW_COMMAND, sh)):
            path = os.path.join(bin_dir, fname)
            try:
                with open(path, encoding="utf-8", newline="") as f:
                    if f.read() == text:
                        continue
            except (OSError, ValueError):
                pass
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write(text)
        return True
    except OSError:
        return False


# ------------------------------------------------------------- runner ---

_CREATE_NO_WINDOW = 0x08000000


def _program(provider: str, programs: dict) -> str:
    known = programs.get(provider)
    if isinstance(known, str) and os.path.isfile(known):
        return known
    return shutil.which(EXE_NAMES[provider]) or ""


def _run_one(r: dict, base: str, program: str, out: dict) -> None:
    """Run one reviewer to completion; its output and exit code go in
    `out`. Output goes to a temp file, not a pipe, so a chatty reviewer
    can't block on a full pipe while the others run."""
    try:
        with tempfile.TemporaryFile() as buf:
            proc = subprocess.Popen(
                argv(r, base, program), stdin=subprocess.DEVNULL,
                stdout=buf, stderr=subprocess.STDOUT,
                creationflags=_CREATE_NO_WINDOW if os.name == "nt" else 0)
            out["code"] = proc.wait()
            buf.seek(0)
            out["text"] = buf.read().decode("utf-8", errors="replace")
    except OSError as e:
        out["code"] = -1
        out["text"] = f"Could not start {program}: {e}"


def main(args=None) -> int:
    """`aihive-review --base <ref>`: run this agent's reviewers on every
    change since <ref>, all at once, and print each one's findings."""
    args = list(sys.argv[1:] if args is None else args)
    for stream in (sys.stdout, sys.stderr):
        try:
            # UTF-8, as the reviewers themselves print it
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    base = ""
    if len(args) == 2 and args[0] == "--base":
        base = args[1]
    elif len(args) == 1 and args[0].startswith("--base="):
        base = args[0][len("--base="):]
    if not _BASE.fullmatch(base or "") or ".." in base:
        print(f"usage: {REVIEW_COMMAND} --base <branch>, e.g. "
              f"{REVIEW_COMMAND} --base origin/main")
        return 2
    path = os.environ.get(REVIEWERS_ENV, "")
    rs, labels, programs, note = read_file(path)
    if note:
        print(note)

    def name(r):
        return labels.get((r["provider"], r["model"], r["effort"])) or label(r)
    print(f"{REVIEW_COMMAND}: {len(rs)} reviewer"
          f"{'s' if len(rs) != 1 else ''} on everything since {base}: "
          + ", ".join(name(r) for r in rs)
          + (". They run at once and each prints its findings below."
             if len(rs) > 1 else "."), flush=True)
    results, threads = [], []
    for r in rs:
        out = {"code": None, "text": ""}
        program = _program(r["provider"], programs)
        if not program:
            out["code"] = -1
            out["text"] = (f"The {EXE_NAMES[r['provider']]} command was not "
                           f"found.")
        else:
            t = threading.Thread(target=_run_one,
                                 args=(r, base, program, out), daemon=True)
            t.start()
            threads.append(t)
        results.append((r, out))
    for t in threads:
        t.join()
    failed = []
    for i, (r, out) in enumerate(results, 1):
        print(f"\n===== Reviewer {i} of {len(rs)}: {name(r)} "
              f"(exit {out['code']}) =====", flush=True)
        print(out["text"].rstrip(), flush=True)
        if out["code"] != 0:
            failed.append(name(r))
    print()
    if failed:
        print(f"{REVIEW_COMMAND}: these reviewers did not finish: "
              f"{', '.join(failed)}. Their output is above (out of usage, "
              f"not signed in or not installed, say). Do not count their "
              f"review as done: tell the user, who can pick other reviewers "
              f"for you, then run {REVIEW_COMMAND} again.")
        return 1
    print(f"{REVIEW_COMMAND}: every reviewer finished.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
