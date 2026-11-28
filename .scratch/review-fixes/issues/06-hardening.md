# Hardening: Job Object, board pipe, smoke harness

Status: ready-for-agent

Findings: #15 (P3), #14 (P3) and #18 (P3). Spec: `../spec.md`.

This ticket owns the Job Object assignment in `app/process_worker.py` and
`app/pty_worker.py`, `app/orchestrator_bridge.py`, and
`tests/smoke/harness.py`. These three are small and independent. One agent
can do them in any order.

## A. #15: a failed Job Object assignment goes unnoticed (P3)

### What happens now

- `WinJob.assign(pid)` (`app/process_worker.py:632-643`) returns False
  when `OpenProcess` fails or `AssignProcessToJobObject` fails.
- Both workers ignore the result and mark the child running: the piped
  worker in `_on_started` (`process_worker.py:1179-1180`), and the PTY
  worker (`app/pty_worker.py:213`).
- If assignment fails, the card's background-process list reads empty.
  An AI Hive crash then also loses the automatic tree kill
  (`KILL_ON_JOB_CLOSE`).
- An explicit stop still has the `taskkill` fallback (`PtyWorker.kill`,
  `pty_worker.py:270`), which is intentional.
- Assignment rarely fails on Windows 8 and later, hence P3.

### Fix (agreed)

- Keep the degraded start: the agent still runs.
- Make the failure auditable. Write a session-log audit line with agent
  name, pid and `GetLastError()` (e.g. `JOB-ASSIGN-FAIL`).
- Make it visible. Show a card notice that crash cleanup of this agent's
  child processes is unavailable.
- Workers live on the model side, so route the notice through an existing
  signal path rather than touching widgets from the worker.
- Don't change the stop path. CLAUDE.md: never call
  `QProcess.terminate()`. Graceful stop is stdin EOF, and the hard kill is
  the Job Object.

## B. #14: the board pipe decodes oversized frames and trusts the request shape (P3)

### What happens now

- `OrchestratorBridge._on_ready` (`app/orchestrator_bridge.py:151-170`)
  checks `_MAX_REQUEST_BYTES` (1 MiB, `:52`) only against the trailing
  fragment without a newline. A complete line of any size reaches
  `json.loads` on the GUI thread (`_handle_line`, `:171-175`).
- `req.get("id")` (`:176`) runs outside the `try`. Valid JSON that isn't an
  object (`[]`, `"x"`, `1`) raises `AttributeError` in the slot, and the
  client gets no reply. The GUI doesn't crash.

### Fix (agreed)

- Check each complete line's length against `_MAX_REQUEST_BYTES` before
  decoding. Drop an oversized line and abort the socket, the same as the
  fragment path.
- Validate the request shape before dispatch: the request is an object,
  `op` is a string, and `args` is an object when present. Reply
  `{"ok": false, "error": {"code": "bad_args", ...}}` for anything else.
- Document the trust model in the module docstring. Workspace binding
  (`AIHIVE_WS`, echoed back with each RPC, falling back to the active
  workspace for legacy configs, `:198-212`) is trusted-client routing for
  same-user local processes. It is not an authorization boundary: anything
  that can reach the pipe can already write `board.md` directly.
- CLAUDE.md: `log_activity` stays the only agent-to-GUI op and stays
  scoped by workspace. Don't add ops. `app/mcp_server.py` must not import
  PySide6 (it isn't touched here).

## C. #18: the smoke harness inherits `CODEX_HOME` and git discovery (P3)

### What happens now

- The harness swaps in a throwaway profile for `_PROFILE_VARS`
  (`tests/smoke/harness.py:39-40`, values at `:54-60`). `CODEX_HOME` isn't
  among them, but the app reads it: `app/process_worker.py:812`,
  `app/transcripts.py:1704` and `app/codex_usage.py:50`.
- With `CODEX_HOME` set by the caller, the background-shell fixture
  (`tests/smoke/processes.py` around `:776`) builds paths under the
  sandbox's `~/.codex` while the app looks under `CODEX_HOME`. The
  reviewer's quick run had 8 failures with it set and 0 with it cleared.
  Running the suite from a Codex card is a realistic way to hit this.
- Some fixtures that need a folder outside any git repository assume git
  can't find a parent repo. That breaks when the temp root sits under a
  checkout.

### Fix (agreed)

- Add `CODEX_HOME` to `_PROFILE_VARS`, so `real_profile()` restores it for
  the e2e test, AND set it to `None` in `_SANDBOX_PROFILE`, so the suite
  runs without it. Adding it to `_PROFILE_VARS` alone only records it.
- Tests that exercise a `CODEX_HOME` override already set it themselves
  (`processes.py:706-773`, `reply_marks.py:1268-1336`). Keep that working.
- Check whether any other provider home or config variable the app reads
  needs the same treatment. `CLAUDE_CONFIG_DIR` is already handled.
- Set `GIT_CEILING_DIRECTORIES` only in the fixtures that need a folder
  outside any repository (agreed: scoped to those fixtures, not
  suite-wide).

### Rules that apply

The harness guards the user's real data (CLAUDE.md: throwaway profile,
`SCRATCH_CWD`, blocked AI CLI launches outside `real_profile()`). Don't
weaken any of it while changing it.

## Tests

- `tests/smoke/processes.py` (near the `test_winjob_*` tests): with
  `WinJob.assign` monkeypatched to return False, both worker types still
  run, write the audit line and raise the notice.
- `tests/smoke/board.py` (the `OrchestratorBridge` tests around `:43` and
  `:190`):
  - an oversized complete line is dropped without decoding;
  - `[]`, `"x"` and an object with a non-object `args` each get a
    `bad_args` reply;
  - a normal `log_activity` still lands on the right board.
- Harness: run `.venv\Scripts\python.exe tests\smoke_test.py --quick` once
  with `CODEX_HOME` set to a bogus folder, and once from a temp root inside
  a git checkout, if that is practical. Both runs should be clean. Record
  the result in the PR notes.

## Done when

- A failed Job Object assignment is audited and shown on the card.
- The pipe never decodes a frame over the cap, and answers malformed
  requests with `bad_args`.
- The quick suite passes whether or not the caller set `CODEX_HOME`.
