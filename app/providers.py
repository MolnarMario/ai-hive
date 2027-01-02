"""AI-agent provider registry.

Each provider maps to a CLI. Claude Code is fully wired — its real
`--model` / `--effort` flags (verified on this machine: effort tokens are
low|medium|high|xhigh|max; model aliases include opus|sonnet|haiku|fable
and opusplan, and full ids name the older models).
Other providers are editable command templates that only launch once their
CLI is installed; until then the dialog shows them as "not detected".

This module is Qt-free (pure data + os/shutil helpers) so the model layer
and headless tests can use it without a GUI.
"""

import json
import os
import re
import shlex
import shutil
from dataclasses import dataclass, field

DEFAULT_MODEL = ""   # empty = omit the flag, use the CLI's own default
DEFAULT_EFFORT = ""
# What the New Agent dialog starts on for Claude. The CLI's own default can be
# xhigh (it was on Opus 5.5), more than most tasks need; Default stays in the
# picker.
CLAUDE_START_MODEL = "opus"
CLAUDE_START_EFFORT = "high"

# _json_file's cache of the CLIs' settings files (Claude's and
# Antigravity's): path -> (mtime, size, dict)
_JSON_CACHE: dict = {}

# resolve_claude's PATH lookup: (the PATH it searched, the file it found).
# One `shutil.which` is about 5 ms and every Claude spec built at load asks
# for it, so the answer is kept for the launch. A miss is never kept, so a
# CLI installed by hand while AI Hive runs is still found. forget_claude()
# drops it.
_CLAUDE_ON_PATH: tuple = ("", "")


@dataclass(frozen=True)
class Provider:
    key: str
    display: str
    exe_names: tuple            # for shutil.which detection
    models: tuple              # ((label, value), ...); value "" = default
    efforts: tuple = ()        # effort tokens; "" prepended = default
    # ((label, value), ...) startup permission modes (Claude only). value "" =
    # launch with no --permission-mode flag (the CLI's own default), which is
    # exactly today's behavior. These mirror the modes the interactive TUI
    # cycles through with Shift+Tab, so a spawned agent can start pre-set.
    permission_modes: tuple = ()
    # every token the CLI's own --permission-mode actually accepts. A SUPERSET
    # of the dropdown above, because a mode read back off a live conversation
    # can be one the dialog never offers (the TUI's Shift+Tab cycle sets modes
    # of its own). Empty = only the dropdown values are launchable.
    cli_permission_modes: tuple = ()
    native_flags: bool = False  # True → --model/--effort (Claude); else template
    base_cmd: str = ""         # template providers, e.g. "codex"
    model_flag: str = ""       # template, e.g. "--model {model}" / "-m {model}"
    # template providers with a reasoning-effort flag (Codex, Grok, Muse):
    # the arguments that carry one of `efforts`, "{effort}" being the token
    effort_flag: str = ""
    fallback_paths: tuple = ()  # known install paths (env vars expanded) —
    # the app may run with a PATH older than the CLI's install
    note: str = ""
    # how to install the CLI, shown while it is not detected
    install_hint: str = ""


# providers whose CLI can resume its previous conversation with --continue
# (claude verified 2.1.197; agy verified 1.0.16; grok verified 0.2.93).
# Each resumes a pinned id instead once it has one (claude --resume, agy
# --conversation, grok --resume, the last verified with grok 1.0.92).
# Muse resumes only a pinned id (`muse resume <id>`, muse 1.4.25): one with
# no pin starts fresh (process_worker.AgentSpec.effective_args).
RESUME_PROVIDERS = ("claude", "gemini", "grok", "muse")


# The in-session command that hands a running conversation to the provider's
# own app or website, typed by the card's Remote control button. Only
# providers whose command acts on THIS session are listed:
#   claude 2.1.335: `/remote-control [name]` (claude.ai/code and the Claude
#     app). It runs at once, even mid-turn, and the name is what the app
#     lists, so the agent's name goes with it. Typed again it offers to
#     disconnect, which is the button's off switch.
#   agy 1.5.22: `/remote-control [on|off]`. Bare, it toggles, so "on" keeps
#     a second click from turning it off unseen. Only agy: a custom command
#     that runs the npm `gemini` CLI instead has no such command.
# Codex 0.172 is left out: its `/rc` and `codex remote-control` manage the
# shared app-server daemon, and AI Hive runs each Codex agent with
# --no-daemon (process_worker), so no Codex card is reachable that way.
# Grok 1.x has no such command.
REMOTE_CONTROL_COMMANDS = {
    "claude": "/remote-control {name}",
    "gemini": "/remote-control on",
}

# where each provider's remote session shows up, for the button's tooltip
REMOTE_CONTROL_WHERE = {
    "claude": "the Claude app or claude.ai/code",
    "gemini": "your other devices",
}


def remote_control_command(key: str, name: str = "",
                           program: str = "") -> str:
    """The text that turns on remote control in a `key` session run by
    `program`, or "" when that CLI has none. `name` is the session's name
    in the remote app; it is flattened to one line of plain words so it
    can't submit early or reach the CLI as a second command."""
    template = REMOTE_CONTROL_COMMANDS.get(key, "")
    if not template:
        return ""
    if key == "gemini" and os.path.splitext(
            os.path.basename(program or ""))[0].lower() != "agy":
        return ""
    clean = " ".join(re.sub(r"[^\w .\-]", " ", name or "").split())[:60]
    return template.format(name=clean).strip()


# The Claude models the picker offers, newest generation first. The newest of
# each family goes by the CLI's alias, which resolves client-side to the
# newest model the installed CLI knows; the version in its label is what the
# alias meant when this list was last refreshed (measured on claude 2.1.355),
# so update the labels when a new model ships, and give the model the alias
# moved off a row of its own. Older models go by full id. There are no
# "[1m]" entries: the fable, opus and sonnet aliases resolve to models with a
# native 1M window, so "opus[1m]" launched the same model as "opus", and
# claude's menu offers no 1M variant of Opus 4.6 or Sonnet 4.6 either. "opusplan" plans with Opus
# and executes with Sonnet; the menu doesn't list it but --model takes it.
CLAUDE_MODELS = (
    ("Default", ""),
    ("Opus 5.6", "opus"),
    ("Sonnet 5.6", "sonnet"),
    ("Fable 5.2", "fable"),
    ("Haiku 5.5", "haiku"),
    ("Opus 5.5", "claude-opus-5-5"),
    ("Sonnet 5.5", "claude-sonnet-5-5"),
    ("Fable 5.1", "claude-fable-5-1"),
    ("Haiku 4.5", "claude-haiku-4-5"),
    ("Sonnet 5", "claude-sonnet-5"),
    ("Opus 5", "claude-opus-5"),
    ("Fable 5", "claude-fable-5"),
    ("Opus 4.8", "claude-opus-4-8"),
    ("Opus 4.7", "claude-opus-4-7"),
    ("Opus 4.6", "claude-opus-4-6"),
    ("Sonnet 4.6", "claude-sonnet-4-6"),
    ("Opus Plan (Opus plans, Sonnet executes)", "opusplan"),
)
CLAUDE_EFFORTS = ("", "low", "medium", "high", "xhigh", "max")

# Codex CLI's picker-visible catalog as of 2026-11-28. Used before Codex has
# written a usable local catalog.
CODEX_MODELS = (
    ("Default", ""),
    ("GPT-6.2-Sol", "gpt-6.2-sol"),
    ("GPT-6.2-Astra", "gpt-6.2-astra"),
    ("GPT-6.1 Terra", "gpt-6.1-terra"),
    ("GPT-6.1-Sol", "gpt-6.1-sol"),
    ("GPT-6-Astra", "gpt-6-astra"),
    ("GPT-6-Sol", "gpt-6-sol"),
    ("GPT-6-Luna", "gpt-6-luna"),
    ("GPT-5.6-Sol", "gpt-5.6-sol"),
    ("GPT-5.6-Terra", "gpt-5.6-terra"),
    ("GPT-5.6-Luna", "gpt-5.6-luna"),
)

# Codex has no effort flag, only the config key: `-c
# model_reasoning_effort=<token>`, the same override its reviewers use
# (reviewers.argv). "" leaves the effort to the user's config.toml.
CODEX_EFFORTS = ("", "low", "medium", "high", "xhigh")

# grok's catalog as models_cache.json listed it on grok 1.0.92 (2026-11-30).
# Used when that file is missing or unusable. The live file wins
# (grok_available_models): a plan or a newer grok can list different ids.
# Labels are grok's own names; values are the -m ids. "grok-build" was the
# only id an older grok reported and is not in this catalog.
GROK_MODELS = (
    ("Default", ""),
    ("Grok 4.7", "grok-4.7"),
    ("Grok 4.7 Fast", "grok-4.7-build-fast"),
    ("Grok 4.6", "grok-4.6"),
    ("Grok 4.5", "grok-4.5"),
)

# grok --reasoning-effort's tokens (grok 1.0.116); "" omits the flag. Not
# every model takes every one: provider_efforts reads which from the catalog.
GROK_EFFORTS = ("", "low", "medium", "high", "xhigh")

# Muse Code's catalog as `muse exec --list-models` listed it on muse 1.4.25
# (2026-12-03). Values are the --model ids; "" omits the flag and runs the
# CLI's own default (muse-wonder-1.0 on that account).
MUSE_MODELS = (
    ("Default", ""),
    ("Muse Wonder 1.0", "muse-wonder-1.0"),
    ("Muse Ember 1.0", "muse-ember-1.0"),
    ("Muse Spark 1.3", "muse-spark-1.3"),
    ("Muse Spark 1.2", "muse-spark-1.2"),
)
# muse --reasoning-effort's tokens (muse 1.4.25 --help); "" omits the flag,
# and muse then picks high, or Meta's top served tier up to max.
MUSE_EFFORTS = ("", "none", "minimal", "low", "medium", "high", "xhigh",
                "max", "ultra")
# Where Muse's Windows installer puts its launcher (verified 1.4.25):
# muse.cmd runs .muse-launcher.ps1 in PowerShell, which updates and then
# runs muse-bin-<version>.exe, the version named in .muse-version.
MUSE_INSTALL_DIR = r"%LOCALAPPDATA%\Programs\muse"
_MUSE_VERSION_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z._-]*")
# Where Google's installer puts agy, and how to install it.
GEMINI_AGY_PATH = r"%LOCALAPPDATA%\agy\bin\agy.exe"
GEMINI_INSTALL_HINT = ("Install Google's Antigravity CLI in PowerShell: "
                       "irm https://antigravity.google/cli/install.ps1 | iex")

# agy's launchable models as its /model picker shows them (agy 1.5.20).
# Labels are also the --model values: agy takes the display name, and
# sessions saved before this list changed hold those names. `agy models`
# lists only what the signed-in account's plan includes, so the live list
# (fetch_gemini_models) decides which of these the dialog greys out; this
# list is what is offered when the CLI can't be asked.
GEMINI_MODELS = (
    ("Default", ""),
    ("Gemini 4 Hydrogen (High)", "Gemini 4 Hydrogen (High)"),
    ("Gemini 4 Hydrogen (XHigh)", "Gemini 4 Hydrogen (XHigh)"),
    ("Gemini 4 Hydrogen (Medium)", "Gemini 4 Hydrogen (Medium)"),
    ("Gemini 4 Hydrogen (Low)", "Gemini 4 Hydrogen (Low)"),
    ("Gemini 3.8 Flash (High)", "Gemini 3.8 Flash (High)"),
    ("Gemini 3.8 Flash (Medium)", "Gemini 3.8 Flash (Medium)"),
    ("Gemini 3.8 Flash (Low)", "Gemini 3.8 Flash (Low)"),
    ("Claude Sonnet 4.6 (Thinking)", "Claude Sonnet 4.6 (Thinking)"),
    ("Claude Opus 4.6 (Thinking)", "Claude Opus 4.6 (Thinking)"),
    ("GPT-OSS 120B (Medium)", "GPT-OSS 120B (Medium)"),
)
# Models agy's picker shows greyed out on plans without them. Only family
# names: their per-effort launch names show up in `agy models` on a plan
# that has them, so these are never a --model value, only picker rows.
GEMINI_PLAN_FAMILIES = ("Gemini 4 Carbon", "Gemini 4 Argon", "Gemini 4 Neon")
GEMINI_EFFORTS = ("", "low", "medium", "high")
# The startup permission modes the interactive TUI cycles through with
# Shift+Tab. "" launches with NO --permission-mode flag and is the dialog
# default; the dialog names what that resolves to
# (user_default_permission_mode), because since claude 2.1.316 it is auto,
# not ask-each-time. "manual" is the explicit ask-each-time launch, the only
# way to get it once the CLI's own default is auto. acceptEdits/plan are the
# other steps of the ordinary Shift+Tab cycle; bypassPermissions is the opt-in
# mode that only appears in the cycle once launched with it. (Verified
# against `claude --permission-mode` choices on 2.1.316: acceptEdits, auto,
# bypassPermissions, manual, dontAsk, plan. There is NO "default" token.)
CLAUDE_PERMISSION_MODES = (
    ("Default", ""),
    ("Manual (ask before each action)", "manual"),
    ("Accept edits (auto-approve file edits)", "acceptEdits"),
    ("Plan mode (read-only until you approve)", "plan"),
    ("Bypass permissions (skip all prompts)", "bypassPermissions"),
)
# Every token `claude --permission-mode` accepts (verified 2.1.220). The
# dropdown above is the curated subset a NEW agent can be launched in; this is
# the full vocabulary, needed because the mode is also read back off a live
# conversation, where the user's own Shift+Tab may have picked something the
# dialog never offers ("auto" is what a current CLI records where an older
# build said "acceptEdits"). Note there is NO "default" token even though the
# transcript writes that name for the ask-each-time mode: it is spelled
# "manual" on the command line.
CLAUDE_CLI_PERMISSION_MODES = ("acceptEdits", "auto", "bypassPermissions",
                               "manual", "dontAsk", "plan")

# transcript token -> the launch flag that reproduces it. Only the modes whose
# names differ between the two need an entry; anything else passes through if
# the CLI accepts it. "default" is the transcript's name for ask-each-time and
# must become the explicit "manual" flag: omitting the flag starts claude
# 2.1.316 in auto mode, so an agent the user put in manual mode came back in
# auto on every reopen.
_MODE_LAUNCH = {"": "", "default": "manual", "manual": "manual"}

# ...and how each reads on the card. Short lowercase words, since this sits in
# a header chip beside the model and effort.
_MODE_DISPLAY = {
    "": "manual", "default": "manual", "manual": "manual",
    "auto": "auto", "acceptEdits": "auto edits", "plan": "plan",
    "bypassPermissions": "bypass", "dontAsk": "no prompts",
}


def normalize_permission_mode(raw: str) -> str:
    """The `--permission-mode` value that reproduces `raw` on the next launch.

    `raw` is a mode as the CLI names it internally (what a transcript record
    carries), which is not always a launchable token: the ask-each-time mode is
    written "default" and launches as "manual", since no flag at all starts
    claude 2.1.316 in auto. Anything unrecognized becomes "" (omit the flag)
    rather than a bogus flag that would stop the agent launching."""
    token = (raw or "").strip()
    if token in _MODE_LAUNCH:
        return _MODE_LAUNCH[token]
    return token if token in CLAUDE_CLI_PERMISSION_MODES else ""


def permission_mode_display(raw: str) -> str:
    """A permission mode as a short label for the card header, e.g.
    "default" -> "manual". Unknown tokens show verbatim (a newer CLI's mode is
    better shown as-is than hidden). "" reads as "manual": it is what
    user_default_permission_mode returns when nothing says the CLI starts
    elsewhere."""
    token = (raw or "").strip()
    return _MODE_DISPLAY.get(token, token)


_GEMINI_MODE_DISPLAY = {
    "": "manual", "default": "manual", "ask-permission": "manual",
    "accept-edits": "auto", "auto": "auto", "accept_edits": "auto",
    "always-proceed": "bypass", "always_proceed": "bypass",
    "yolo": "bypass", "bypasspermissions": "bypass", "bypass": "bypass",
    "plan": "plan",
}


def gemini_permission_mode_display(raw: str) -> str:
    """A Gemini permission mode as a short label for the card header, e.g.
    'accept-edits' -> 'auto', 'always-proceed' -> 'bypass', 'plan' -> 'plan'."""
    token = (raw or "").strip().lower()
    return _GEMINI_MODE_DISPLAY.get(token, token)

PROVIDERS: dict[str, Provider] = {
    "claude": Provider(
        key="claude", display="Claude Code", exe_names=("claude",),
        models=CLAUDE_MODELS, efforts=CLAUDE_EFFORTS,
        permission_modes=CLAUDE_PERMISSION_MODES,
        cli_permission_modes=CLAUDE_CLI_PERMISSION_MODES, native_flags=True,
        note="Anthropic Claude Code: full interactive agent."),
    "openai": Provider(
        key="openai", display="OpenAI (Codex CLI)", exe_names=("codex",),
        models=CODEX_MODELS, efforts=CODEX_EFFORTS,
        base_cmd="codex", model_flag="--model {model}",
        effort_flag="-c model_reasoning_effort={effort}",
        note="Requires the OpenAI Codex CLI (`codex`) on PATH."),
    # Gemini runs ONLY through Google's Antigravity CLI (`agy`), never the
    # npm Gemini CLI (`gemini`). Since 2026-06-18 `gemini` refuses personal
    # Google logins (free, AI Pro, Ultra: "This client is no longer supported
    # for Gemini Code Assist for individuals", measured with gemini 0.72.0 on
    # 2026-12-05), and every Gemini launch flag here is agy's (--conversation,
    # --add-dir, --effort, agy's model names), which `gemini` doesn't take.
    # A `gemini` fallback here once launched it whenever agy wasn't on PATH,
    # even with agy installed at its fallback path, so the card failed
    # instead of saying agy was missing. The key stays "gemini": saved
    # sessions hold it.
    "gemini": Provider(
        key="gemini", display="Gemini (agy)",
        exe_names=("agy",),
        models=GEMINI_MODELS, efforts=(), native_flags=True,
        base_cmd="agy", model_flag="--model {model}",
        fallback_paths=(GEMINI_AGY_PATH,),
        note="Google Antigravity CLI (`agy`): Gemini 4 agent.",
        install_hint=GEMINI_INSTALL_HINT),
    "grok": Provider(
        key="grok", display="Grok (xAI CLI)", exe_names=("grok",),
        # The dialog asks grok_available_models, which reads grok's own
        # catalog. This tuple is the fallback. "" omits -m and uses the CLI's
        # own default. Model IDs are single tokens, so -m {model} is one arg.
        models=GROK_MODELS, efforts=GROK_EFFORTS,
        base_cmd="grok", model_flag="-m {model}",
        effort_flag="--reasoning-effort {effort}",
        # the xAI installer drops grok.exe under the user profile, which may not
        # be on the app's PATH (verified: %USERPROFILE%\.grok\bin\grok.exe)
        fallback_paths=(r"%USERPROFILE%\.grok\bin\grok.exe",),
        note="xAI Grok CLI (`grok`): interactive Grok agent."),
    "muse": Provider(
        key="muse", display="Muse Code (Meta)", exe_names=("muse",),
        models=MUSE_MODELS, efforts=MUSE_EFFORTS,
        base_cmd="muse", model_flag="--model {model}",
        effort_flag="--reasoning-effort {effort}",
        # the installer's folder may not be on the app's PATH yet
        fallback_paths=(MUSE_INSTALL_DIR + r"\muse.cmd",),
        note="Meta Muse Code CLI (`muse`): interactive Muse agent."),
}

AI_PROVIDER_KEYS = tuple(PROVIDERS.keys())
# the CLIs whose screen tells AI Hive that the input box is empty and that
# nothing is being asked. On any other an open approval looks like a quiet
# prompt, and Enter would answer it
READABLE = ("claude", "openai")


def get(key: str) -> Provider | None:
    return PROVIDERS.get(key)


def resolve_claude() -> str:
    """The Claude Code binary AI Hive launches, native install FIRST.

    THE ORDER IS LOAD-BEARING AND IS THE MOST LIKELY WAY TO SHIP THE NATIVE
    MIGRATION BROKEN. Measured on the reporting machine: the winget package
    directory is on PATH DIRECTLY (not through a Links shim), and
    `%USERPROFILE%\\.local\\bin` is not on PATH at all. The native installer
    APPENDS its own directory, so after a migration PATH holds both and order
    decides which one `shutil.which` finds. It would keep answering with the
    STALE winget copy, AI Hive would go on launching the old binary, and the
    migration would appear to have done nothing. That is exactly the risk
    CLAUDE.md used to record as a reason not to migrate at all; checking the
    native launcher first is what handles it.

    Deliberate consequence, worth keeping: AI Hive does not depend on the
    installer's PATH edit, so a migration never needs a new terminal, and every
    agent rebuilt from `session.json` re-resolves through here (`to_dict`
    stores `user_program`, and `from_dict` re-runs `build_spec`). An agent that
    already exists in the LIVE process does not, which is why the migration
    also rebuilds those specs (`MainWindow.rebind_claude_specs`).

    Only the PATH lookup is cached (`_claude_on_path`). The native check runs
    every time, so a migration is seen on the next call even before the
    install path calls `forget_claude()`.

    A native file a migration refused (older than the install it replaced,
    or no readable version) is skipped while it is unchanged
    (`reject_native_claude`), so AI Hive keeps launching the install it had
    instead of the build the panel said it did not adopt.
    """
    native = native_claude_path()
    rejected = os.path.isfile(native) and native_claude_rejected(native)
    if os.path.isfile(native) and not rejected:
        return native
    found = _claude_on_path()
    if found and rejected and _same_file_path(found, native):
        # .local\bin can come first on PATH: look past it
        found = _claude_on_path_except(native)
    if found:
        return found
    guess = os.path.join(
        os.environ.get("LOCALAPPDATA", ""),
        r"Microsoft\WinGet\Packages"
        r"\Anthropic.ClaudeCode_Microsoft.Winget.Source_8wekyb3d8bbwe"
        r"\claude.exe")
    if os.path.isfile(guess):
        return guess
    # The refused build is the only Claude Code there is. Name it rather
    # than a bare "claude.exe", which would find the same file through PATH.
    return native if rejected else "claude.exe"


def native_claude_path() -> str:
    """Where Anthropic's native installer puts the Claude Code launcher."""
    return os.path.join(os.environ.get("USERPROFILE")
                        or os.path.expanduser("~"),
                        ".local", "bin", "claude.exe")


def _same_file_path(a: str, b: str) -> bool:
    """One file, however it is spelled or reached (a junction or symlink on
    PATH leads to the same file)."""
    try:
        return os.path.samefile(a, b)
    except OSError:
        return (os.path.normcase(os.path.abspath(a))
                == os.path.normcase(os.path.abspath(b)))


def _rejected_native_record_path() -> str:
    """AI Hive's own record of the native build a migration refused. Kept
    in AI Hive's folder, never next to the binary: the native installer and
    its updater own `.local\\bin`. "" when there is no LOCALAPPDATA."""
    base = os.environ.get("LOCALAPPDATA", "")
    return os.path.join(base, "AIHive", "rejected_native_claude.json") if base else ""


def _file_fingerprint(path: str) -> dict | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return {"path": os.path.normcase(os.path.abspath(path)),
            "size": st.st_size, "mtime_ns": st.st_mtime_ns}


# the refusal this process made, so it holds even when the record file
# could not be written (that only costs the next launch), and the build a
# migration verified, which overrides a record that could not be deleted
_REJECTED_NATIVE: dict | None = None
_VERIFIED_NATIVE: dict | None = None


def _same_fingerprint(rec, fp: dict) -> bool:
    return (isinstance(rec, dict) and rec.get("path") == fp["path"]
            and rec.get("size") == fp["size"]
            and rec.get("mtime_ns") == fp["mtime_ns"])


def native_claude_fingerprint(path: str) -> dict | None:
    """The file identity a refusal or verification is recorded against.
    Taken BEFORE the version probe, so a file replaced meanwhile is not
    judged by the build that was probed."""
    return _file_fingerprint(path)


def reject_native_claude(path: str, version: str = "",
                         probed: dict | None = None) -> bool:
    """Record `path` as a native build a migration refused, so
    `resolve_claude` skips it until the file changes or a later migration
    verifies. This process skips it either way; False when the record for
    later launches could not be written. With `probed` (the fingerprint
    taken before the probe), a file replaced since is left alone: it is not
    the build that was refused."""
    global _REJECTED_NATIVE, _VERIFIED_NATIVE
    record = _rejected_native_record_path()
    fp = _file_fingerprint(path)
    if fp is None:
        return False
    if probed is not None and not _same_fingerprint(probed, fp):
        return True
    fp["version"] = version or ""
    _REJECTED_NATIVE = dict(fp)
    _VERIFIED_NATIVE = None
    if not record:
        return False
    tmp = record + ".tmp"
    try:
        os.makedirs(os.path.dirname(record), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(fp, fh)
        os.replace(tmp, record)
    except OSError:
        return False
    return True


def clear_rejected_native_claude(path: str = "",
                                 probed: dict | None = None) -> bool:
    """A migration verified the native build at `path`: stop skipping it.
    This process stops either way; False when the saved refusal could not
    be removed, so a later launch may still skip the file. With `probed`,
    only the build that was probed counts as verified."""
    global _REJECTED_NATIVE, _VERIFIED_NATIVE
    _REJECTED_NATIVE = None
    fp = _file_fingerprint(path) if path else None
    if fp is not None and probed is not None and not _same_fingerprint(probed, fp):
        fp = None
    _VERIFIED_NATIVE = fp
    record = _rejected_native_record_path()
    if record:
        try:
            os.remove(record)
        except FileNotFoundError:
            pass
        except OSError:
            return False
    return True


def native_claude_rejected(path: str) -> bool:
    """True when `path` is, byte for byte as far as size and mtime tell,
    the native build a migration refused. A file the native updater has
    replaced since is a new candidate."""
    fp = _file_fingerprint(path)
    if fp is None or _same_fingerprint(_VERIFIED_NATIVE, fp):
        return False
    records = [_REJECTED_NATIVE]
    record = _rejected_native_record_path()
    if record:
        try:
            with open(record, "r", encoding="utf-8") as fh:
                records.append(json.load(fh))
        except (OSError, ValueError):
            pass
    return any(_same_fingerprint(rec, fp) for rec in records)


def _claude_on_path() -> str:
    """`shutil.which("claude")`, kept while PATH is unchanged and the file it
    named is still there. "" when PATH has no claude."""
    global _CLAUDE_ON_PATH
    searched = os.environ.get("PATH", "")
    key, found = _CLAUDE_ON_PATH
    if found and key == searched and os.path.isfile(found):
        return found
    found = shutil.which("claude") or ""
    _CLAUDE_ON_PATH = (searched, found)
    return found


def _claude_on_path_except(avoid: str) -> str:
    """The first claude on PATH that is not `avoid`, "" when there is none.
    Every PATHEXT extension in a folder is tried, so a claude.cmd beside the
    avoided claude.exe is found. Uncached: only a refused native build that
    PATH lists first needs it."""
    exts = [e for e in os.environ.get("PATHEXT", ".EXE;.CMD;.BAT").split(";")
            if e]
    for d in os.environ.get("PATH", "").split(os.pathsep):
        d = d.strip().strip('"')
        if not d:
            continue
        for ext in exts:
            hit = os.path.join(d, "claude" + ext.lower())
            if os.path.isfile(hit) and not _same_file_path(hit, avoid):
                return hit
    return ""


def forget_claude() -> None:
    """Drop the cached PATH lookup, so the next `resolve_claude()` searches
    again. `cli_install` and `cli_update` call it after every step that
    installs, upgrades or removes a Claude Code binary."""
    global _CLAUDE_ON_PATH
    _CLAUDE_ON_PATH = ("", "")


def user_default_model() -> str:
    """The model the Claude CLI will pick when AI Hive passes no --model, i.e.
    the user's own `~/.claude/settings.json` "model" setting (what `/model`
    writes when it says "saved as your default"). A cold-start seed for the
    card's model label (once the conversation has a transcript, the
    transcript is the truth) and what the New Agent dialog's "Default" names.
    "" when unset/unreadable. Cheap to call (cached by mtime+size); never
    raises."""
    model = _claude_user_settings().get("model")
    return model.strip() if isinstance(model, str) else ""


# the levels claude reads back from settings; "max" is session-only
_SAVED_EFFORTS = ("low", "medium", "high", "xhigh")


def user_default_effort(model: str = "") -> str:
    """The effort the Claude CLI will pick for `model` when AI Hive passes no
    --effort ("" = the model `user_default_model` names). `/effort` saves
    "as your default for new sessions" from ANY terminal, and since claude
    2.1.316 it saves per model: `modelSettings.<model id>.effortLevel` in
    `~/.claude/settings.json`, with the top-level "effortLevel" the fallback
    for a model that has none. A user on Opus 5.5 at xhigh had a top-level
    "high" left over, and the dialog and the card both said high.

    The CLI reads only low|medium|high|xhigh from there (max is
    session-only), so anything else is "", the model's own default.
    Measured on claude 2.1.309: no launch flag undoes a saved level, and
    `--settings '{"effortLevel": "auto"}'` still ran at the saved "high". So
    the New Agent dialog names this rather than promising the recommended
    effort.

    With no model pick at all, claude runs its own default model, which
    depends on the account. The per-model levels then name it only when
    they all agree. Never raises."""
    data = _claude_user_settings()
    key = _claude_model_key(model or user_default_model())
    per_model = data.get("modelSettings")
    if isinstance(per_model, dict):
        levels = set()
        for name, conf in per_model.items():
            if not (isinstance(name, str) and isinstance(conf, dict)):
                continue
            level = _saved_effort(conf.get("effortLevel"))
            if key and _claude_model_key(name) == key and level:
                return level
            levels.add(level)
        if (not key and not (model or user_default_model())
                and len(levels) == 1 and "" not in levels):
            return levels.pop()
    return _saved_effort(data.get("effortLevel"))


def _saved_effort(level) -> str:
    if isinstance(level, str) and level.strip().lower() in _SAVED_EFFORTS:
        return level.strip().lower()
    return ""


def claude_picker_label(model: str) -> str:
    """The label CLAUDE_MODELS gives the --model value `model`, without the
    label's own note in brackets: "opus" -> "Opus 5.6", "sonnet[1m]" ->
    "Sonnet 5.6". "" when the table has no entry for it, or for "" and
    "default". transcripts.claude_model_label and _claude_model_key both
    read the table through this, so the card's label and the modelSettings
    key can't disagree."""
    bare = _bare_claude_model(model)
    if not bare or bare == "default":
        return ""
    for label, value in CLAUDE_MODELS:
        if value and value == bare:
            return label.split(" (", 1)[0]
    return ""


def _bare_claude_model(model: str) -> str:
    """`model` lowercase, without a "[1m]" window suffix."""
    return (model or "").strip().lower().replace("[1m]", "").strip()


def _claude_model_key(model: str) -> str:
    """`model` as claude keys it under settings' "modelSettings": the full id,
    lowercase, without a "[1m]" window suffix. An alias resolves through the
    label CLAUDE_MODELS gives it ("opus" -> "Opus 5.6" -> "claude-opus-5-6"),
    since the CLI saves the model the alias meant, not the alias. "" for a
    pick with no single model behind it ("opusplan") or no pick at all.
    This parses the label, so a picker label must stay "<Family> <version>"
    (a smoke check holds every alias to its full id)."""
    bare = _bare_claude_model(model)
    if bare.startswith("claude-"):
        return bare
    m = re.fullmatch(r"([a-z]+) (\d+(?:\.\d+)?)",
                     claude_picker_label(bare).lower())
    return f"claude-{m.group(1)}-{m.group(2).replace('.', '-')}" if m else ""


# the startup modes a settings file's permissions.defaultMode may name
_SETTINGS_MODES = ("default", "manual", "acceptEdits", "plan", "auto",
                   "bypassPermissions", "dontAsk")


def user_default_permission_mode(cwd: str = "") -> str:
    """The permission mode a NEW Claude conversation in `cwd` starts in when
    AI Hive passes no --permission-mode, as the transcript names it ("auto",
    "default" for ask-each-time, "plan", ...). The card shows it until the
    transcript says, and the New Agent dialog's Default names it.

    A settings file's `permissions.defaultMode` wins, the most specific file
    first: `<cwd>/.claude/settings.local.json`, `<cwd>/.claude/settings.json`,
    then `~/.claude/settings.json`. Without one, the CLI's own default.
    claude 2.1.316 starts in auto, so "no flag" stopped meaning ask-each-time
    and every new card said "manual" over a terminal in auto mode. Whether
    the CLI does that is read off `~/.claude.json`: it sets
    "hasSeenAutoDefaultNotice" the first time a session starts in auto by
    default, and keeps the gate behind it as
    `cachedGrowthBookFeatures.tengu_harbor_willow`. A settings file that turns
    auto mode off (`disableAutoMode: "disable"`) rules auto out either way.
    Never raises; "" when nothing says, which reads as manual on the card."""
    files = [_claude_user_settings()]
    if cwd:
        files[:0] = [_json_file(os.path.join(cwd, ".claude", name))
                     for name in ("settings.local.json", "settings.json")]
    auto_off = any(_auto_mode_disabled(d) for d in files)
    for data in files:
        perms = data.get("permissions")
        mode = perms.get("defaultMode") if isinstance(perms, dict) else None
        if isinstance(mode, str) and mode.strip() in _SETTINGS_MODES:
            mode = mode.strip()
            if mode == "manual":
                return "default"   # the transcript's name for it
            if mode != "auto":
                return mode
            if not auto_off:
                return "auto"
            break
    if auto_off:
        return ""
    state = _json_file(os.path.join(os.path.expanduser("~"), ".claude.json"))
    gates = state.get("cachedGrowthBookFeatures")
    gate = gates.get("tengu_harbor_willow") if isinstance(gates, dict) else None
    if state.get("hasSeenAutoDefaultNotice") is True and gate is not False:
        return "auto"
    return ""


def _auto_mode_disabled(data: dict) -> bool:
    perms = data.get("permissions")
    return (data.get("disableAutoMode") == "disable"
            or (isinstance(perms, dict)
                and perms.get("disableAutoMode") == "disable"))


def _claude_user_settings() -> dict:
    """`~/.claude/settings.json` as a dict, {} when missing or unreadable."""
    return _json_file(os.path.join(os.path.expanduser("~"), ".claude",
                                   "settings.json"))


def _json_file(path: str) -> dict:
    """The JSON object in `path`, cached by mtime+size so a caller that runs
    on every card build costs one stat. {} when the file is missing or is
    not an object. An unreadable or half-written file keeps the last good
    reading: the CLIs rewrite these files while AI Hive reads them."""
    try:
        st = os.stat(path)
    except OSError:
        _JSON_CACHE.pop(path, None)
        return {}
    cached = _JSON_CACHE.get(path)
    if cached and cached[0] == st.st_mtime and cached[1] == st.st_size:
        return cached[2]
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return cached[2] if cached else {}
    if not isinstance(data, dict):
        data = {}
    _JSON_CACHE[path] = (st.st_mtime, st.st_size, data)
    return data


def parse_codex_models(data) -> tuple[tuple[str, str], ...]:
    """A Codex catalog (models_cache.json, or `codex debug models` output:
    both are {"models": [...]}) as picker rows, ordered by its priority,
    "Default" first. Only entries the CLI's own picker lists
    (visibility "list"). () when it lists none."""
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, list):
        return ()
    entries = {}
    for model in models:
        if not isinstance(model, dict) or model.get("visibility") != "list":
            continue
        slug = model.get("slug")
        # The ID becomes a command-line argument, including through .cmd shims.
        if (not isinstance(slug, str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]*", slug)):
            continue
        label = model.get("display_name")
        label = label.strip() if isinstance(label, str) else ""
        priority = model.get("priority")
        if type(priority) is not int:
            priority = float("inf")
        entries.setdefault(slug, (priority, label or slug))
    if not entries:
        return ()
    ordered = sorted(entries.items(), key=lambda item: item[1][0])
    return (("Default", ""),) + tuple(
        (label, slug) for slug, (_, label) in ordered)


# CODEX MODELS ARE PER PLAN. OpenAI's server answers each login's model
# request with what its plan includes (measured 2026-12-10, codex 0.172: a
# Go login got GPT-6-Luna and GPT-5.6-Luna, the Plus login every model), and
# Codex caches that answer in <CODEX_HOME>/models_cache.json. A login Codex
# never ran interactively has no cache, and the picker then offered every
# model, Go included. `codex debug models` asks the server the same way and
# writes the cache, so the dialogs ask it (fetch_codex_models) and draw the
# models a login lacks greyed out (codex_model_choices).

# home (normcased) -> (when, the list `codex debug models` gave for it).
# Set from a worker thread, read on the GUI thread; one dict item
# assignment. A cache file Codex rewrote since wins (codex_listed_models).
_CODEX_FETCHED: dict = {}


def _codex_key(codex_home: str) -> str:
    return os.path.normcase(os.path.normpath(codex_home or ""))


def codex_listed_models(codex_home: str) -> tuple | None:
    """The picker rows `codex_home`'s login offers, None when nothing says
    (no usable cache and no answer from `codex debug models` yet)."""
    path = os.path.join(codex_home, "models_cache.json")
    when, fetched = _CODEX_FETCHED.get(_codex_key(codex_home), (0.0, ()))
    try:
        newer = os.path.getmtime(path) > when
    except OSError:
        newer = False
    rows = parse_codex_models(_json_file(path)) if newer or not fetched else ()
    return rows or fetched or None


def codex_available_models(codex_home: str) -> tuple[tuple[str, str], ...]:
    """The login's own catalog, ordered by its priority; CODEX_MODELS when
    it has none."""
    return codex_listed_models(codex_home) or CODEX_MODELS


def _run_codex_models(program: str, env: dict) -> str:
    """`codex debug models`'s stdout, "" on any failure. Replaced in the
    test suite, which never starts a real AI CLI."""
    import subprocess
    try:
        res = subprocess.run(
            [program, "debug", "models"], capture_output=True, text=True,
            timeout=20, encoding="utf-8", errors="replace", env=env,
            stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""
    return res.stdout if res.returncode == 0 else ""


def fetch_codex_models(codex_home: str) -> tuple[tuple[str, str], ...]:
    """Ask `codex debug models` which models `codex_home`'s login includes
    (under a second; call it off the GUI thread). Codex writes the answer
    to that login's models_cache.json as well. () when the CLI is missing,
    the ask fails or lists nothing, and then the cache stays the answer."""
    if not codex_home or not detected("openai"):
        return ()
    env = {k: v for k, v in os.environ.items() if k.upper() != "CODEX_HOME"}
    env["CODEX_HOME"] = codex_home
    try:
        rows = parse_codex_models(json.loads(
            _run_codex_models(resolve_program("openai"), env) or "{}"))
    except ValueError:
        rows = ()
    if rows:
        import time
        _CODEX_FETCHED[_codex_key(codex_home)] = (time.time(), rows)
    return rows


# a picker row's state, for every provider: launchable, or not in the
# signed-in plan (shown greyed out, never launched)
MODEL_OK, MODEL_UNAVAILABLE = "ok", "unavailable"


def codex_model_choices(codex_home: str, other_homes=()
                        ) -> tuple[tuple[str, str, str], ...]:
    """The Codex picker's rows for `codex_home`'s login: (label, model id,
    state). What the login lists comes first, MODEL_OK; then every model
    CODEX_MODELS or another login (`other_homes`) lists that this one
    doesn't, MODEL_UNAVAILABLE. With nothing known about the login every
    CODEX_MODELS entry is offered: an unknown plan greyed out would block
    models it may well have."""
    listed = codex_listed_models(codex_home)
    if not listed:
        return tuple((label, value, MODEL_OK) for label, value in CODEX_MODELS)
    rows = [(label, value, MODEL_OK) for label, value in listed]
    have = {value for _, value in listed}
    catalog = list(CODEX_MODELS)
    for home in other_homes:
        if _codex_key(home) != _codex_key(codex_home):
            catalog += list(codex_listed_models(home) or ())
    for label, value in catalog:
        if value and value not in have:
            have.add(value)
            rows.append((label, value, MODEL_UNAVAILABLE))
    return tuple(rows)


# CLAUDE MODELS PER PLAN. Claude keeps no list of what a plan includes that
# AI Hive can read (its server-side model access answer lives only inside
# the CLI), so this is the plan rule as the user's own account shows it: a
# Pro subscription doesn't include Fable; Claude bills it to extra usage
# (its flag tengu_usage_overage_included_models names every Fable), so with
# extra usage turned on it stays launchable. Plan names are the
# subscriptionType in .credentials.json; families match the --model value
# ("fable", "claude-fable-5", "claude-fable-5-2").
CLAUDE_PLAN_LACKS = {"pro": ("fable",)}


def claude_plan_lacks(model: str, plan: str, extra_usage: bool) -> bool:
    """Whether a Claude login on `plan` can't run `model`."""
    if extra_usage:
        return False
    low = (model or "").lower()
    return any(family in low
               for family in CLAUDE_PLAN_LACKS.get((plan or "").lower(), ()))


def claude_model_choices(plan: str = "", extra_usage: bool = False,
                         models=None) -> tuple[tuple[str, str, str], ...]:
    """The Claude picker's rows for a login on `plan`: (label, --model value,
    state), the models it can run first and the rest MODEL_UNAVAILABLE."""
    rows = tuple((label, value,
                  MODEL_UNAVAILABLE if value and claude_plan_lacks(
                      value, plan, extra_usage) else MODEL_OK)
                 for label, value in (CLAUDE_MODELS if models is None
                                      else models))
    return (tuple(r for r in rows if r[2] == MODEL_OK)
            + tuple(r for r in rows if r[2] != MODEL_OK))


# A model id becomes one -m argument, including through a .cmd shim.
_GROK_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]*")


def grok_available_models(grok_home: str) -> tuple[tuple[str, str], ...]:
    """The New Agent picker rows for Grok.

    Default first, then every model grok's catalog lists
    (``<grok home>/models_cache.json``, the file ``grok models`` refreshes),
    in the file's order, skipping ``hidden`` entries. grok 1.0.92 writes
    ``models`` as an object keyed by id, each value ``{"info": {id, name,
    hidden, ...}}``. A missing catalog, one whose ``models`` is not an
    object, or one with no launchable id falls back to GROK_MODELS. A file
    grok is in the middle of rewriting keeps the last good reading."""
    models = _json_file(os.path.join(grok_home, "models_cache.json")).get(
        "models")
    if not isinstance(models, dict):
        return GROK_MODELS

    entries: list[tuple[str, str]] = []
    seen: set[str] = set()
    for key, entry in models.items():
        info = entry.get("info") if isinstance(entry, dict) else None
        info = info if isinstance(info, dict) else {}
        if info.get("hidden") is True:
            continue
        model_id = info.get("id") or info.get("model") or key
        if (not isinstance(model_id, str)
                or not _GROK_MODEL_ID.fullmatch(model_id)
                or model_id in seen):
            continue
        name = info.get("name")
        label = name.strip() if isinstance(name, str) and name.strip() else model_id
        seen.add(model_id)
        entries.append((label, model_id))
    if not entries:
        return GROK_MODELS
    return (("Default", ""),) + tuple(entries)


def provider_efforts(key: str, model: str = "", home: str = "") -> tuple:
    """The effort tokens a picker offers for `model`, "" (the CLI's own
    default) first; () for a provider with no effort choice (Gemini's is
    part of its model names). Grok's catalog lists the efforts each model
    takes (Grok 4.5 has no xhigh), and `home` is the Grok login to read it
    from. With no model picked, or none listed, every token is offered."""
    p = PROVIDERS.get(key)
    if p is None:
        return ()
    if key != "grok" or not model or not home:
        return p.efforts
    models = _json_file(os.path.join(home, "models_cache.json")).get("models")
    for entry_key, entry in (models.items() if isinstance(models, dict)
                             else ()):
        info = entry.get("info") if isinstance(entry, dict) else None
        info = info if isinstance(info, dict) else {}
        if model not in (info.get("id"), info.get("model"), entry_key):
            continue
        listed = info.get("reasoning_efforts")
        takes = {e.get("value") for e in (listed if isinstance(listed, list)
                                          else ()) if isinstance(e, dict)
                 and isinstance(e.get("value"), str)}
        if takes:
            return tuple(e for e in p.efforts if not e or e in takes)
        break
    return p.efforts


def gemini_user_default_settings() -> dict:
    """~/.gemini/antigravity-cli/settings.json as a dict, {} when missing.
    Cached by mtime+size, like the Claude settings (_json_file)."""
    return _json_file(os.path.join(os.path.expanduser("~"), ".gemini",
                                   "antigravity-cli", "settings.json"))


# The model a card on "Default" shows until agy's transcript names the real
# one, when agy's settings name none. agy 1.5.25 lists Gemini 4 Hydrogen
# first; Gemini 3.8 Flash, the old fallback, was gone from `agy models` on
# the plan measured 2026-12-05.
GEMINI_FALLBACK_DEFAULT = "Gemini 4 Hydrogen (High)"


def gemini_user_default_model() -> str:
    """The default model configured in Gemini/agy settings.json, or fallback."""
    sett = gemini_user_default_settings()
    model = sett.get("model")
    if isinstance(model, str) and model.strip():
        return model.strip()
    # the first model the signed-in plan lists, as agy orders it: a plan
    # without Hydrogen shouldn't see it named on its own cards
    live = [value for _, value in (_GEMINI_MODELS_CACHE or ()) if value]
    return live[0] if live else GEMINI_FALLBACK_DEFAULT


# the last list `agy models` gave: what the signed-in plan includes. None
# until a fetch succeeds. Set from a worker thread, read on the GUI thread;
# one tuple assignment, so a reader sees the old list or the new one.
_GEMINI_MODELS_CACHE: tuple | None = None

_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

# shown after a model the signed-in plan leaves out, for every provider
# (no em dash: user visible)
UNAVAILABLE_NOTE = "unavailable on your connected subscription"
GEMINI_UNAVAILABLE_NOTE = UNAVAILABLE_NOTE


def parse_gemini_models(stdout: str) -> tuple[tuple[str, str], ...]:
    """`agy models` output as (label, --model value) pairs, "Default" first.
    Each line is "<id>\t<display name>"; the value is the display name, as
    in GEMINI_MODELS. The spinner ("Fetching available models...", redrawn
    with CRs and a clear-line escape, on stderr today) and any other line
    without a tab are skipped. () when no model line was found."""
    entries: list[tuple[str, str]] = []
    seen: set[str] = set()
    # splitlines() also splits at the spinner's CRs
    for raw in _ANSI_ESCAPE.sub("", stdout or "").splitlines():
        # only "<id>\t<name>" rows: a notice agy prints (an update hint, a
        # warning) is not a model, and a list of notices is no answer
        parts = raw.strip().split("\t")
        if len(parts) < 2 or not parts[0].strip():
            continue
        display = parts[1].strip()
        if display and display not in seen:
            seen.add(display)
            entries.append((display, display))
    return (("Default", ""),) + tuple(entries) if entries else ()


def _run_gemini_models(program: str) -> str:
    """`agy models`'s stdout, "" on any failure. Replaced in the test
    suite, which never starts a real AI CLI."""
    import subprocess
    try:
        res = subprocess.run(
            [program, "models"], capture_output=True, text=True, timeout=15,
            encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""
    return res.stdout if res.returncode == 0 else ""


def fetch_gemini_models() -> tuple[tuple[str, str], ...]:
    """Ask `agy models` which models the signed-in plan includes (about a
    second, so call it off the GUI thread). Caches and returns the live list.
    A failed ask clears the cache and returns () (unknown): the account may
    have changed since the last answer, and greying out models from another
    account's plan would be worse than not knowing."""
    global _GEMINI_MODELS_CACHE
    entries: tuple = ()
    prog = resolve_program("gemini")
    if prog and detected("gemini"):
        entries = parse_gemini_models(_run_gemini_models(prog))
    _GEMINI_MODELS_CACHE = entries or None
    return entries


# a picker row's state: launchable, missing from the plan's live list, or a
# family row while nothing is known about the plan (never launchable)
GEMINI_OK, GEMINI_UNAVAILABLE = MODEL_OK, MODEL_UNAVAILABLE
GEMINI_UNKNOWN = "unknown"


def gemini_model_choices(live: tuple | None = None
                         ) -> tuple[tuple[str, str, str], ...]:
    """The New Agent picker's Gemini rows: (label, --model value, state).

    With a live list (default: the cached `agy models` result) its models
    come first, in agy's order, then every GEMINI_MODELS entry and
    GEMINI_PLAN_FAMILIES name it leaves out, GEMINI_UNAVAILABLE. A name
    counts as listed when a live label is that name or that name plus an
    effort ("Gemini 4 Carbon" matches "Gemini 4 Carbon (High)"), so a plan
    that has a model never sees it greyed out beside its own variants. With
    no live list nothing is known about the plan: every GEMINI_MODELS entry
    is offered, and the families are GEMINI_UNKNOWN, since only the live
    list knows their launch names."""
    if live is None:
        live = _GEMINI_MODELS_CACHE
    if not live:
        return (tuple((label, value, GEMINI_OK)
                      for label, value in GEMINI_MODELS)
                + tuple((name, "", GEMINI_UNKNOWN)
                        for name in GEMINI_PLAN_FAMILIES))
    rows = [(label, value, GEMINI_OK) for label, value in live]
    listed = [value for _, value in live if value]
    catalog = list(GEMINI_MODELS) + [(n, n) for n in GEMINI_PLAN_FAMILIES]
    for label, value in catalog:
        if not value or any(v == value or v.startswith(value + " (")
                            for v in listed):
            continue
        rows.append((label, "", GEMINI_UNAVAILABLE))
    return tuple(rows)


def gemini_available_models() -> tuple[tuple[str, str], ...]:
    """The models the picker can launch: the live list when one has been
    fetched, else GEMINI_MODELS."""
    return tuple((label, value) for label, value, state
                 in gemini_model_choices() if state == GEMINI_OK)


def muse_binary(folder: str) -> str:
    """The muse-bin-<version>.exe Muse's launcher would run from `folder`,
    "" when `folder` holds no usable install. The version comes from the
    launcher's own .muse-version file, the same rule .muse-launcher.ps1
    follows, so a muse updated since AI Hive started is found too."""
    try:
        with open(os.path.join(folder, ".muse-version"), "r",
                  encoding="utf-8-sig") as fh:
            version = fh.read().strip()
    except (OSError, ValueError):
        return ""
    if not _MUSE_VERSION_RE.fullmatch(version):
        return ""
    exe = os.path.join(folder, f"muse-bin-{version}.exe")
    return exe if os.path.isfile(exe) else ""


def resolve_muse() -> str:
    """The program a Muse card launches: the real muse-bin-<version>.exe
    behind the muse.cmd launcher, else whatever `muse` resolves to.

    Never the .cmd when the binary is there. Through it, cmd.exe and a
    PowerShell sit between the card and muse: Ctrl+C reaches cmd.exe's
    "Terminate batch job (Y/N)?" instead of muse, and the card's child is
    PowerShell rather than muse. The launcher's update check is skipped,
    but every `muse` the user runs still does it, and the next start here
    picks up the new version from .muse-version."""
    found = shutil.which("muse") or ""
    folders = [os.path.dirname(found)] if found else []
    folders.append(os.path.expandvars(MUSE_INSTALL_DIR))
    for folder in folders:
        exe = muse_binary(folder)
        if exe:
            return exe
    if found:
        return found
    fallback = os.path.expandvars(MUSE_INSTALL_DIR + r"\muse.cmd")
    return fallback if os.path.isfile(fallback) else "muse"


def muse_channel_url() -> str:
    """The public file naming the newest Muse version, as its launcher picks
    it (MUSE_CHANNEL). "" when the launcher would not update: the user opted
    out, or the channel is one it refuses."""
    channel = os.environ.get("MUSE_CHANNEL", "").strip() or "muse-stable"
    if (os.environ.get("MUSE_NO_AUTO_UPDATE") == "1"
            or channel not in ("muse-stable", "muse-canary")):
        return ""
    return f"https://api.meta.ai/muse-code/channels/{channel}"


def start_muse_update(now: float | None = None, force: bool = False) -> bool:
    """Run Muse's own background update, as its launcher would. Returns
    True when one was started.

    Cards launch muse-bin-<version>.exe directly (resolve_muse), so the
    update check the launcher does on every `muse` never runs for them. This
    does the launcher's Start-BackgroundUpdate instead (.muse-launcher.ps1,
    launcher version 3): stamp .muse-update-checked-at, then a hidden
    PowerShell runs the launcher with MUSE_INTERNAL_UPDATE=1, which updates
    the launcher and the binary and exits. Same hourly interval
    (MUSE_UPDATE_INTERVAL_SECONDS overrides it) and the same opt-out
    (MUSE_NO_AUTO_UPDATE=1). `force` skips the interval, for the startup gate
    once it has SEEN a newer version (`cli_update.check_background`); the
    launcher's own lock turns a second run at once into a no-op. The new
    binary sits beside the running one, so
    nothing a card runs is touched; its next start picks it up. Only main.py
    and the gate it runs call this: the smoke suite must never update a real
    CLI."""
    import subprocess
    import time
    if os.environ.get("MUSE_NO_AUTO_UPDATE") == "1":
        return False
    found = shutil.which("muse") or ""
    folders = [os.path.dirname(found)] if found else []
    folders.append(os.path.expandvars(MUSE_INSTALL_DIR))
    folder = next((f for f in folders if muse_binary(f)), "")
    launcher = os.path.join(folder, ".muse-launcher.ps1") if folder else ""
    if not launcher or not os.path.isfile(launcher):
        return False
    now = time.time() if now is None else now
    raw = os.environ.get("MUSE_UPDATE_INTERVAL_SECONDS", "")
    interval = int(raw) if raw.isdigit() else 3600
    stamp = os.path.join(folder, ".muse-update-checked-at")
    try:
        with open(stamp, "r", encoding="utf-8") as fh:
            previous = fh.read().strip()
        if (not force and previous.isdigit()
                and now - int(previous) < interval):
            return False
    except OSError:
        pass
    try:
        with open(stamp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(f"{int(now)}\n")
        powershell = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                                  "System32", "WindowsPowerShell", "v1.0",
                                  "powershell.exe")
        # its own hidden console: no window, and no Ctrl+C from ours
        flags = (getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                 if os.name == "nt" else 0)
        subprocess.Popen(
            [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-File", launcher],
            env={**os.environ, "MUSE_INTERNAL_UPDATE": "1"},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, creationflags=flags,
            close_fds=True)
    except OSError:
        return False
    return True


def resolve_program(key: str) -> str:
    if key == "claude":
        return resolve_claude()
    if key == "muse":
        return resolve_muse()
    p = PROVIDERS.get(key)
    if p is None:
        return ""
    for exe in p.exe_names:
        found = shutil.which(exe)
        if found:
            return found
    # the app process may hold a PATH from before the CLI was installed —
    # known install locations still resolve it
    for guess in p.fallback_paths:
        path = os.path.expandvars(guess)
        if os.path.isfile(path):
            return path
    return p.base_cmd or p.exe_names[0]


# Codex 0.156 began running every interactive session inside one shared
# app-server daemon per Windows user, and added `--no-daemon` with it.
CODEX_NO_DAEMON_SINCE = (0, 156, 0)
_CODEX_PKG_RE = re.compile(r"@openai[\\/]codex[\\/]", re.IGNORECASE)
_CODEX_SHIM_MAX_BYTES = 64 * 1024
_SHIM_DIR_VARS = ("%~dp0", "%dp0%", "${basedir}", "$basedir", "$PSScriptRoot")


def codex_version(program: str) -> tuple:
    """(major, minor, patch) of the Codex CLI `program` launches, or () when
    that can't be told without running it.

    Read from the npm package's package.json, never by starting the CLI: a
    launch shouldn't wait on node, and the smoke suite must never start a real
    AI CLI. `program` is what resolve_program found, usually a shim. npm's own
    names the package relative to itself (`%dp0%\\node_modules\\@openai\\...`);
    a hand-written one can name it by absolute path (measured: the reporting
    machine's `~\\.local\\bin\\codex.cmd`). A standalone codex.exe has no
    package.json and reads as unknown."""
    if program and not os.path.isabs(program):
        # a bare name (resolve_program's fallback) launches through this
        # same PATH lookup, so read the file the launch would find
        program = shutil.which(program) or ""
    if not program or not os.path.isfile(program):
        return ()
    for pkg in _codex_package_dirs(program):
        try:
            with open(os.path.join(pkg, "package.json"), encoding="utf-8") as f:
                meta = json.load(f)
        except (OSError, ValueError):
            continue
        if not isinstance(meta, dict) or meta.get("name") != "@openai/codex":
            continue
        found = re.match(r"(\d+)\.(\d+)\.(\d+)", str(meta.get("version", "")))
        if found:
            return tuple(int(n) for n in found.groups())
    return ()


_FRESH_PROMPT_FLAG = b"--system-prompt-snapshot"
_fresh_prompt_known: dict = {}      # (path, size, mtime) -> bool


def claude_takes_fresh_prompt(program: str) -> bool:
    """Does the Claude Code at `program` know --system-prompt-snapshot (off:
    build the system prompt anew on a resume)? An older one refuses to start
    on a flag it doesn't know, so the executable is searched for it (about
    0.1 s, once per version) and never run. False for anything else, npm's
    shim too."""
    import mmap
    path = shutil.which(program or "") or ""
    if not path.lower().endswith(".exe"):
        return False
    try:
        st = os.stat(path)
        key = (path, st.st_size, st.st_mtime_ns)
        if key not in _fresh_prompt_known:
            with open(path, "rb") as f, mmap.mmap(
                    f.fileno(), 0, access=mmap.ACCESS_READ) as data:
                _fresh_prompt_known[key] = data.find(_FRESH_PROMPT_FLAG) >= 0
        return _fresh_prompt_known[key]
    except (OSError, ValueError):
        return False


def codex_has_no_daemon(program: str) -> bool:
    """Does the Codex CLI at `program` accept --no-daemon? False when unknown,
    since an older Codex refuses to start on a flag it doesn't know."""
    return codex_version(program) >= CODEX_NO_DAEMON_SINCE


def _codex_package_dirs(program: str) -> list:
    """Folders that may hold the @openai/codex package `program` runs."""
    path = os.path.normpath(program)
    here = os.path.dirname(path)
    dirs = []
    # `program` inside the package itself, e.g. its bin\codex.js or the
    # vendor codex.exe of the platform package nested in it
    up = here
    while os.path.dirname(up) != up:
        if (os.path.basename(up).lower() == "codex"
                and os.path.basename(os.path.dirname(up)).lower() == "@openai"):
            dirs.append(up)
        up = os.path.dirname(up)
    dirs.append(os.path.join(here, "node_modules", "@openai", "codex"))
    if os.path.splitext(path)[1].lower() in ("", ".cmd", ".bat", ".ps1"):
        try:
            if os.path.getsize(path) <= _CODEX_SHIM_MAX_BYTES:
                with open(path, encoding="utf-8", errors="replace") as f:
                    text = f.read()
            else:
                text = ""
        except OSError:
            text = ""
        # a path with spaces is quoted in any shim that works, so a quoted
        # string or else a bare word is the whole path
        for m in re.finditer(r'"([^"\r\n]*)"|\'([^\'\r\n]*)\'|(\S+)', text):
            token = next(g for g in m.groups() if g is not None)
            hit = _CODEX_PKG_RE.search(token)
            if not hit:
                continue
            prefix = token[:hit.start()]
            for var in _SHIM_DIR_VARS:
                prefix = prefix.replace(var, here + os.sep)
            prefix = os.path.expandvars(prefix)
            if os.path.isabs(prefix):
                dirs.append(os.path.normpath(
                    os.path.join(prefix, "@openai", "codex")))
    return dirs


def detected(key: str) -> bool:
    if key == "claude":
        return (os.path.isfile(resolve_claude())
                or bool(_claude_on_path()))
    p = PROVIDERS.get(key)
    if p is None:
        return False
    if any(shutil.which(e) for e in p.exe_names):
        return True
    return any(os.path.isfile(os.path.expandvars(g)) for g in p.fallback_paths)


def build_invocation(key: str, model: str = "", effort: str = "",
                     custom_command: str = "", extra_args=None,
                     permission_mode: str = "", *, resolve=None) -> tuple[str, list]:
    """Return (program, args) for an AI provider.

    custom_command (if given) overrides the built-in template/base for
    template providers, so users can wire their own CLI invocation.
    permission_mode (Claude only) is a Shift+Tab startup mode; "" omits the
    flag (the CLI default).
    """
    extra_args = list(extra_args or [])
    p = PROVIDERS.get(key)
    if p is None:
        return "", extra_args

    # A restore or multi-add may supply a resolver cached for that batch.
    resolve = resolve or resolve_program
    if p.native_flags:  # Claude: real flags
        program = resolve(key)
        args = []
        if model:
            args += ["--model", model]
        # defense in depth: 'ultracode' (and any non-CLI token) is NOT a valid
        # --effort value — it's an in-session mode — so it must never launch
        if effort and effort in p.efforts and effort:
            args += ["--effort", effort]
        # only ever pass a mode the provider actually declares (the "" default
        # is not a launch token — it means "omit the flag"), so a stale or
        # bogus value can never reach the CLI as an invalid --permission-mode.
        # The CLI's own vocabulary wins where it is known, since a mode adopted
        # from a live conversation is often outside the dialog's shortlist.
        valid_modes = (set(p.cli_permission_modes)
                       or {v for _, v in p.permission_modes if v})
        if permission_mode and permission_mode in valid_modes:
            args += ["--permission-mode", permission_mode]
        return program, args + extra_args

    # template provider (OpenAI/Grok/Muse/custom)
    if custom_command.strip():
        tokens = _split_command(custom_command)
        program = tokens[0] if tokens else resolve(key)
        args = tokens[1:]
    else:
        program = resolve(key)
        args = []
        if model and p.model_flag:
            # substitute AFTER splitting the template: a multiword model value
            # ("Gemini 3.1 Pro (High)") must stay ONE argument, not four
            args += [t.format(model=model)
                     for t in _split_command(p.model_flag)]
        # only a token the provider declares, so a stale value never
        # reaches the CLI as an invalid flag
        if effort and p.effort_flag and effort in p.efforts:
            args += [t.format(effort=effort)
                     for t in _split_command(p.effort_flag)]
    return program, args + extra_args


def _split_command(command: str) -> list:
    """Windows-aware command split. shlex(posix=False) keeps the surrounding
    quotes on tokens like "C:\\Program Files\\x\\y.exe", which then fails as a
    program path — strip them (a token that is fully quoted has no other
    quotes inside on Windows)."""
    tokens = shlex.split(command, posix=False)
    return [t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in "\"'" else t
            for t in tokens]
