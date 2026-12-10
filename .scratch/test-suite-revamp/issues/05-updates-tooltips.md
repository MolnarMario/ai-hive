# Revamp tests: updates and tooltips

Status: claimed

Spec: `../spec.md`. Read it first.

This ticket owns these files. No other ticket edits them.

| File | Lines | Tests | Test time |
|---|---|---|---|
| `tests/smoke/updates.py` | 4277 | 11 | 72 s |
| `tests/smoke/tooltips.py` | 305 | 4 | 2 s |

## Leads

- `test_cli_native_migration` (785 lines), `test_self_update` (680) and `test_cli_auto_update` (600) are SPLIT candidates along their numbered sections. The parallel runner gains from the split, and a failure then names its area.
- `test_workspace_sync` takes 33 s, the slowest test in the suite, and it bounds the wall time of the whole run. After a split its parts run in parallel. Keep every check.
- `inspect.getsource` checks ("create_main_window does no install work") guard the rule that the suite's factory never runs installers. Keep them.

## Answer

### Baseline (before any edit)

| Module | Tests | Checks | Lines | `-m` time |
|---|---|---|---|---|
| `updates` | 11 | 456 (+1 suite guard) | 4276 | 43 s |
| `tooltips` | 4 | 36 (+1 suite guard) | 304 | 2 s |

Slowest tests in `.smoke-times.json`: `test_workspace_sync` 42 s,
`test_background_update` 28 s, `test_workspace_sync_connect` 22 s,
`test_workspace_sync_keeps_ignored_files_and_branch` 20 s.

### Verdict table (written before editing)

`updates.py`

| Test | Verdict | Reason |
|---|---|---|
| `test_self_update` | SPLIT | 676 lines of independent parts: changelog, `check`, `apply` and its marker, the version button, the background switch. `FakeGit`, `make_repo` and the sample changelog move to module level. Drop "review finding #N" and reviewer names from comments. TIGHTEN the background switch's label/tip copy checks ("AI Hive in the background", "every hour", "never waits") to non-empty, no em dash. |
| `test_cli_auto_update` | SPLIT | 594 lines: version parsing and the gate, live processes, pill and wording, the TopBar switch, the window (persistence, report, held-back agents, factory), the splash. REWRITE the `_canonical` case check through `run_gate` (a live process whose path differs only in case blocks). TIGHTEN the two switch tooltip phrase checks to "on and off tips differ, neither empty", the Manage tooltip checks to "method line + the door's own tip", and the subtitle equality to the locked-file claim it pins. |
| `test_cli_native_migration` | SPLIT | 785 lines: classify/detect, installer and migrate, `resolve_claude` and the refusal record, the settings file and channel, targets/cleanup/revert, the window (spec rebind, panel, consent, factory). Drop "review finding #16" and the `§` references to a design doc that is gone. Source checks (`os.environ[`, `requiredMinimumVersion`, `inspect.getsource`) KEEP. |
| `test_claude_lookup_cached` | TIGHTEN | Behavior is current. Two checks share the name "...and the new answer is used": rename. |
| `test_background_update` | SPLIT | 297 lines, 28 s of real git: the background install scenarios, and the pending-install marker through `main.py`. Drop the `"startup_update" not in src` clause: tombstone (reason 2), the module is gone from `app/` and `main.py`. The rest of that check (no `self_update` before the window) KEEP. |
| `test_startup_guard` | TIGHTEN | KEEP its checks (they name the pip fix). Collapse the duplicated env save/restore. |
| `test_restart_to_update` | SPLIT | 410 lines: the relaunch and the new process's wait on the mutex (no window), and the window's restart button. Private agent flags (`_busy`, `_waiting`, `_bg_shell`) stay: no public way to make an agent busy without a real CLI. |
| `test_workspace_sync` | SPLIT | 467 lines, the slowest test: the runner, `sync_all` over folders (with progress), the notice over a workspace, the window (sidebar button, launch sync). A shared fixture builder makes each part's repos. Every check kept. TIGHTEN the auto-sync switch label copy check ("at launch") to non-empty, the tooltip "ON" check to "the tip changed". |
| `test_workspace_sync_connect` | SPLIT | 270 lines, 22 s: `link_upstream` folder by folder, and the window's Connect. Two independent fixtures, parallel gain. |
| `test_workspace_sync_keeps_ignored_files_and_branch` | TIGHTEN | Docstring opens with "Review fixes #2 and #13": restate as behavior. Under the split threshold. |
| `test_workspace_sync_results_dialog` | KEEP | Tests grouping, headlines, rows, Connect state through the dialog. `_scroll` is the only way to see "fits its list but can shrink". |

`tooltips.py`

| Test | Verdict | Reason |
|---|---|---|
| `test_tooltip_wrap_caps_the_width` | TIGHTEN | No docstring: add one. Takes the two `wrap` checks of the next test (MERGE). |
| `test_tooltip_menu_and_wrap_details` | MERGE + REWRITE | Under 60 lines. The two wrap checks join `test_tooltip_wrap_caps_the_width`. The menu checks read private `tooltips._menu_tip`: REWRITE as hovers on a real menu in `test_tooltip_filter_after_the_build` (a menu action without a tip of its own shows nothing, one with a tip shows it). Docstring "Review fixes" goes. |
| `test_tooltips_option_toggle` | REWRITE | Reads `bar._tooltips`, `win._tooltips` and calls `win._on_tooltips_toggled`. Drive the Options switch by click and read the switch's checked state and `tooltips.enabled()`; restore from a session file on disk. Keep `_save_timer` (the dirty mark, nothing public shows it) and `_session_payload`. |
| `test_tooltip_filter_after_the_build` | KEEP | Behavior through real hovers. Gains the menu-without-a-tip hover. |

## Comments
