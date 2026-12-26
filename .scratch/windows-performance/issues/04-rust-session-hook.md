# Rust session hook

Status: ready-for-agent
Type: task
Blocked by: 03

Spec: `../spec.md`. This ticket owns `native/aihive-hook` and the hook
command built in `app/session_hook.py` (`_hook_command`,
`write_settings_file`).

## Why

Claude runs our hook script as a new process: `pythonw session_hook.py
<mapping> <events>`. It runs at the end of every turn of every Claude agent
(Stop), on AskUserQuestion / ExitPlanMode (Pre and PostToolUse), on in-TUI
conversation switches (SessionStart resume|clear|compact), and for laned
agents also on every edit (PostToolUse on `EDIT_TOOLS`) and every prompt
(UserPromptSubmit). Python start-up measured 36 to 99 ms on the user's
machine; a native exe starts in a few milliseconds. The hook command also
hard-codes the venv's `pythonw.exe`, so rebuilding or moving `.venv` breaks
every running agent's hooks.

## What to do

1. Port the hook's command-line path to Rust: `main()` and `_dispatch()` in
   `app/session_hook.py` and everything they call, including
   `lane_overlap_context`, `lane_notice_context` and `lane_stop_decision`
   (it runs `git` with a timeout and `CREATE_NO_WINDOW`).
2. `session_hook.py` stays. The app imports it for the writers and readers
   of the same files (`read_live_map`, `read_prompt_events`,
   `write_lanes_index`, `append_notice`, `read_seen`, ...). It remains the
   reference for the file formats; the Rust hook must write byte-compatible
   records.
3. `_hook_command` uses the exe when `native_loader` (ticket 03) reports it
   available, and the current Python command otherwise. Same arguments, same
   quoting of paths with spaces.
4. Parity test (`tests/smoke/sessions.py` and `tests/smoke/lanes.py`): feed
   the same stdin payloads to the Python script and the exe (every event
   kind, with and without lane env vars, a stale `lanes.json`, a lane with
   dirty files, malformed JSON, an empty payload) and compare stdout, exit
   code and the appended file contents. Skip the exe half with a clear
   message when the artifact isn't built.

## Constraints (from `session_hook.py` and `CLAUDE.md`)

- Never add a `startup` SessionStart matcher: it drops the first task.
- Print nothing except the documented outputs
  (`hookSpecificOutput.additionalContext`, the Stop `{"decision": "block"}`).
  Anything else on stdout reaches the model.
- Stay silent and exit 0 on any error. A hook that fails loudly breaks the
  agent's turn.
- Keep `LANE_REVIEW_COMMANDS` / `LANE_ALLOW_RULES` in the settings file
  exactly as they are; they pre-approve `aihive-review`.
- Appends must be safe when several agents' hooks write the same file at
  once (match what the Python version does today).

## Done when

- The parity test passes for every payload.
- With the exe in place, a laned agent's edit and a turn end run the exe
  (check the settings file), and the sidebar "?" and lane notices still work
  in a live check.
- Measure: time 100 hook runs of each version and put both numbers in the
  commit message.
