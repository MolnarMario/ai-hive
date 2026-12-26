# Rust MCP server

Status: ready-for-agent
Type: task
Blocked by: 03

Spec: `../spec.md`. This ticket owns `native/aihive-mcp`, the mcp config
writer (`app/orchestrator_bridge.py`) and `process_worker.is_hive_bridge`.

## Why

Every Claude agent starts `pythonw -m app.mcp_server` through `--mcp-config`
and keeps it for the whole session. The venv launcher starts a second
interpreter, so it is two processes of roughly 10 to 20 MB each per agent,
and the second one can come up 25 to 39 s late on a 15-agent launch (see the
`BG_SHELL_SETTLE_S` comment in `app/terminal_agent.py`). A native exe is one
process of 2 to 3 MB that is up at once.

## What to do

1. Port `app/mcp_server.py` (171 lines) to Rust: newline-delimited
   JSON-RPC 2.0 on stdio (`initialize`, `notifications/initialized`,
   `tools/list`, `tools/call`), the single `log_activity` tool with the same
   name, description and schema, and `_rpc` over the named pipe
   `\\.\pipe\<AIHIVE_PIPE>` with the same request shape and timeout.
2. Keep the environment contract: `AIHIVE_PIPE`, `AIHIVE_WS` (echoed on
   every RPC, enforced by the GUI), and the fallback to
   `%LOCALAPPDATA%\AIHive\orchestrator.json` when `AIHIVE_PIPE` is unset.
3. The mcp config writer uses the exe when `native_loader` (ticket 03)
   reports it available, and `pythonw -m app.mcp_server` otherwise.
   `PYTHONPATH` isn't needed for the exe.
4. Update `process_worker.is_hive_bridge` so the background-shell count
   still leaves the bridge out by name, for both the exe and the Python
   version.
5. `app/mcp_server.py` stays as the fallback and the reference.

## Constraints (from `CLAUDE.md`)

- `log_activity` is the only agent-to-GUI operation. Don't add tools or ops.
- Every bridge op is scoped by workspace (`AIHIVE_WS`).
- The server version reported in `initialize` must stay in step with
  `app/__init__.py:__version__`. Read it at build time, or have the config
  writer pass it in an env var. A smoke check must catch a mismatch.

## Done when

- A test drives both servers over stdio with the same script of requests
  (`tests/smoke/board.py`), against a stub pipe server, and compares the
  replies and the pipe traffic. The exe half skips cleanly when the
  artifact isn't built.
- A live agent's `log_activity` lands on the right workspace's board, and
  the agent's background-shell badge doesn't count the bridge.
- Measure memory and process count for 10 agents before and after; put
  both in the commit message.
