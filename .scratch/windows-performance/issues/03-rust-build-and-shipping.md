# Rust build and shipping

Status: needs-info
Type: task
Blocked by: none

Spec: `../spec.md`. Tickets 04, 05 and 07 wait on this one. It sets up the
Rust workspace, the build, and how compiled pieces reach users. It ships
nothing that users run yet, except a trivial probe to prove the pipeline.

## Decision needed from the user before starting

How do compiled binaries reach users? The in-app updater is
`git merge --ff-only origin/main` plus `pip install -r requirements.txt` when
requirements change (`app/self_update.py`, "WHY GIT AND NOT A DOWNLOAD").

- **A. Commit prebuilt binaries to the repo (recommended).** The updater
  works unchanged. Costs a few MB of repo growth per release that touches
  Rust.
- **B. Publish them as GitHub Release assets** and have the updater download
  them. Changes the updater's design and adds a network step that can fail.
- **C. Build on the user's machine.** Needs a Rust toolchain on every
  machine. Not recommended.

The rest of this ticket assumes A. Record the answer under `## Comments`.

## What to do (assuming A)

1. Add a Cargo workspace at `native/` with one crate per piece:
   - `native/aihive-hook` (exe, ticket 04)
   - `native/aihive-mcp` (exe, ticket 05)
   - `native/aihive-term` (PyO3 extension module, ticket 07), built with
     `abi3` so one `.pyd` works on every Python 3.10+.
2. Built artifacts go in `app/native/` (for example
   `app/native/aihive_hook.exe`, `app/native/aihive_term.pyd`), committed.
   Target `x86_64-pc-windows-msvc` with the static CRT
   (`-C target-feature=+crt-static`) so no VC++ redistributable is needed.
3. `tools/build_native.py`: builds every crate in release mode, copies the
   artifacts into `app/native/`, and writes `app/native/BUILD.json` with each
   artifact's SHA-256 and a hash of the crate's source files.
4. A smoke check (`tests/smoke/updates.py` or a new `tests/smoke/native.py`)
   fails when a crate's source hash differs from the one in `BUILD.json`, so
   a source change without a rebuild can't merge. The check must not need
   cargo installed: it only hashes files.
5. A loader in Python, `app/native_loader.py` (Qt-free): finds each artifact,
   and reports "not available" instead of raising when a file is missing,
   fails to load, or doesn't match the interpreter's architecture (an ARM64
   Python can't load an x64 `.pyd`). Every caller falls back to the Python
   version, and logs one line saying which one it uses.
6. Document the build in `docs/agents/native.md`: install rustup, run
   `tools/build_native.py`, commit the artifacts with the source.
7. Add a one-line entry to `docs/agents/integration.md` asking the
   integrator to run the source-hash check (it already runs in the suite).

## Constraints

- The suite must pass on a machine with no Rust toolchain.
- Never let a missing or broken binary stop AI Hive from starting.
- Windows Defender and SmartScreen can flag new unsigned `.exe` files. Note
  in `docs/agents/native.md` that a first-run block is possible and how to
  confirm it; code signing is out of scope.

## Done when

- `tools/build_native.py` builds a probe crate, the loader finds it, the
  source-hash check passes, and deleting the artifact makes the loader report
  it missing without errors.
