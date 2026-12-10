# Test suite revamp

Status: ready-for-agent

The smoke suite (`tests/smoke/*.py`, about 56,000 lines, 439 tests, 6,500
checks) grew one regression test per bug, plus extra checks from every review
round. Many tests still pass but no longer test what the app does now. Others
are tied to internals or copy, or repeat another test. This effort reads every
test against the current app code and leaves a suite that is smaller, tests
behavior, and catches at least as many real bugs as before.

Each ticket in `issues/` owns a set of test files. Work on one ticket per
agent, in its own lane. A ticket never edits a file another ticket owns, so
the tickets can run in parallel.

## What was already done (don't redo it)

Lane `hive/agent-4-7545f8`, commits `e9f8faa`..`472552c`:

- Mechanical cleanup is finished: pyflakes reports no unused imports, and the
  73 local copies of `pump(ms)` are now one in `harness.py`.
- The lane and integrator prompt tests are merged into `test_lane_prompt` and
  `test_integrator_prompt` (in `lanes.py`). `test_review_fixes` is split by
  topic. The board-bridge tests now live in `board.py`.
- Tombstone `not hasattr(...)` checks and checks for prompt phrases that no
  longer exist are gone.
- Per-test coverage found 97 tests with no unique branch coverage. Most of
  them were NOT redundant: they test different inputs to the same code. Low
  unique coverage is a reason to read a test. It is not a reason to delete it.

## The questions to ask of every test

Read the test, then read the app code it exercises, as the code is now. Give
the test exactly one verdict:

| Verdict | When |
|---|---|
| KEEP | It tests behavior the app has now, through the cheapest honest route. |
| TIGHTEN | It's right, but parts of it are noise: drop those checks and fix the docstring. |
| REWRITE | The guarantee is real, but the test checks it through internals or copy (see below). |
| MERGE | It's under ~60 lines, uses the same fixture and the same feature as a neighbour. |
| SPLIT | It's over ~300 lines and made of independent sections. The parallel runner then runs them at once, and a failure names the section. |
| DELETE | One of the delete reasons below holds, and you checked it in the app code. |

### Delete reasons (only these)

1. **The behavior is gone.** The app no longer does this: the feature was
   removed or replaced. Check this in `app/` or `main.py`, never from the
   docstring alone.
2. **Tombstone.** It asserts that something removed is still absent: an
   attribute, a method, a phrase in a prompt or a label. Such a check can only
   fail if someone brings back that exact name. Before deleting one about a
   phrase, grep the app for the phrase. If the phrase still exists somewhere
   and would be wrong in this context, keep the check.
3. **Superseded detail.** It pins an implementation that a later change
   replaced. Example: a test checked the font size of a `+` glyph after
   `PlusButton` started painting that `+` itself.
4. **Exact duplicate.** Another test drives the same input to the same
   assertion. Read both before deleting, and name the surviving test in the
   commit message.
5. **Tests Qt, Python or git, not AI Hive.**

### Never delete (TIGHTEN or REWRITE at most)

- Anything that guards a rule in `CLAUDE.md`'s Invariants: the session file
  (SAVE-SKIP, SAVE-FAIL, SAVE-DEGRADE, `.json.1`, `.bak`, BOM), the
  single-instance mutex, `--resume` never `--continue` for pinned agents,
  agent env stripping, Ctrl+C handling, task delivery timing, lane removal and
  junctions, lane branch upstream, `Task done` verification, auto-ship,
  reviewer selection, accounts (never logout, never write login files),
  `request_repaint`, renaming, no em dash.
- `test_lifecycle_e2e` (`e2e.py`): don't touch its timeouts.
- The suite's own guards: `runner.py`, the sandbox profile and the
  real-AI-launch guard in `harness.py`.
- A regression check for data loss, whatever it looks like.

If you're unsure, KEEP it and list it under "Unsure" in your ticket's answer.

## Two kinds of check to judge carefully

**Exact-text checks** assert that an exact string is, or isn't, in a prompt,
label, tooltip or message, for example
`"Commit each finished task ... without asking first" in prompt`. About 690
checks (11%) look like this.

- KEEP the check when the text is the contract:
  - instructions an agent acts on: the `aihive-review --base ...` command,
    the `Task done` line, commit, merge and review rules, `REVIEW_RULES`;
  - text a user needs in order to act (an error that names the fix);
  - argv and config content that a CLI parses.
- Otherwise check the meaning, not the copy. A label is non-empty, names the
  agent or the number, fits its widget, has no em dash. Or delete it if the
  test checked only copy.
- Negative checks (`"old phrase" not in text`) fall under delete reason 2.

**Private-attribute checks** reach into internals: `card._boot_timer`,
`panel._scroll`, `view._feed_screen`. About 950 checks (15%) do this. They
break on refactors that keep the behavior, and they keep passing after the
behavior they meant has moved elsewhere.

- Prefer what can be observed: widget visibility and geometry, emitted
  signals, `to_session_dict()` and files on disk, `screen_text()`, the argv a
  spec would launch (`effective_args()`), audit lines in `session.log`.
- Private access is fine when nothing public can see the guarantee (a cache
  that exists for speed, a debounce timer). Then assert the guarantee ("the
  transcript is read once"), not the shape ("`_cache` has 3 keys").

## Hygiene for every test you keep

- The docstring states the guaranteed behavior, then the incident that made it
  matter, in a sentence. Drop "review finding #N", "review round", "Was
  test_x" and version history.
- Check names are `area: behavior`, ASCII, with no version or round prefixes,
  and unique within the test.
- Use `harness.pump`, `harness.check` and `harness.skip`. Never add another
  local copy of a helper the harness already has.
- No fixed sleeps when there's a condition to wait on. Every wait has a
  timeout.

## How to work a ticket

1. Set `Status: claimed` in your ticket and commit that first.
2. Take a baseline. For each module you own, run
   `.venv\Scripts\python.exe tests\smoke_test.py -m <module>`
   and record tests, checks and seconds. Also record `wc -l` of the file.
3. Read the whole module, and next to it the app code each test exercises.
   Write the verdict table in your ticket (test name, verdict, one-line
   reason) **before** editing. That table is the review artifact.
4. Make the edits in batches. After each batch, rerun `-m <module>`.
5. **Prove that every REWRITE still catches the bug** (mutation check). Break
   the app behavior it guards locally: flip the condition, return early.
   Confirm the rewritten test FAILS. Revert, then confirm
   `git diff --stat -- app main.py` is empty. Do this for every REWRITE of a
   test that guards an invariant, and for a sample of the rest. A rewritten
   test that never failed proves nothing.
6. Lint with pyflakes, installed into your scratch directory and never into
   the shared `.venv` (lanes share it):
   `python -m pip install --target <scratch>/pylib pyflakes`, then
   `PYTHONPATH=<scratch>/pylib .venv/Scripts/python.exe -m pyflakes tests/`
   in Git Bash, or in PowerShell `$env:PYTHONPATH = "<scratch>/pylib"`
   and then `.venv\Scripts\python.exe -m pyflakes tests/`.
   Your files must have no new findings. `local variable 'app' is assigned to
   but never used` is the QApplication idiom, so ignore it.
7. Finish with `--quick` twice (it should be green both times, so you aren't
   shipping a flaky test) and `-m <module> -j 1` once (no hidden test-order
   dependence).
8. Commit one module per commit, with the counts in the body. Then follow the
   lane steps in `docs/agents/integration.md`.

### Hard rules

- Tests only. Don't edit `app/`, `main.py` or the README check count. If a
  test exposes an app bug, stop, write it under "App bugs found" in your
  ticket and tell the user. Don't fix it in this effort.
- Never loosen an assertion to make it pass. When a check fails after your
  change, the change is wrong, unless the app code proves the old assertion
  was wrong. Then say so in the commit message.
- Never move a test into a file another ticket owns. Write the suggestion
  under "Moves for later" in your ticket.
- Everything in `CLAUDE.md` under "Verifying changes" still holds: a
  throwaway profile, temp `SessionStore` paths, stubbed workers, no real AI
  CLI, check names in ASCII, each test independent of the others.

## Report (append to your ticket under `## Answer`)

- Per module: tests, checks, lines and `-m` seconds, before and after.
- The verdict table.
- DELETEs: test or check, the reason number, and the evidence (an app file
  and line, or the surviving duplicate).
- REWRITEs: the mutation you ran, and that it failed.
- Unsure, App bugs found, Moves for later.

## Optional aid: per-test coverage

To see which app branches a test alone reaches, install `coverage` into your
scratch `pylib`, start `coverage.Coverage(branch=True,
include=[".../app/*", ".../main.py"])` before importing `smoke_test`, call
`harness._guard_real_ai_launches()` once (`smoke_test.main()` does, and
`_run_one` alone would let a test start a real AI CLI), and call
`cov.switch_context(test.__name__)` around `smoke_test._run_one(test)` for
each test from `smoke_test.collect()` in your module. Arcs that only one
context reaches are that test's unique coverage. Use this to decide what to
read first, never as a verdict.
