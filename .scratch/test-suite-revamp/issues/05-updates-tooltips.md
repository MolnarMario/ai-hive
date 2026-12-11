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

### After

| Module | Tests | Checks | Lines | `-m` time |
|---|---|---|---|---|
| `updates` | 11 -> 31 | 456 -> 456 | 4276 -> 4564 | 43 s -> 19 s (`-j 1`: 85 s) |
| `tooltips` | 4 -> 3 | 36 -> 34 | 304 -> 302 | 2 s -> 2 s |

`updates.py` grew by about 290 lines: every split part has its own
docstring, imports and fixture call, and the shared fixtures moved to
module level (`_FakeGit`, `_MovingGit`, `_make_repo`, `_self_update_window`,
`_gate_targets`, `_install_paths`, `_bg_fixture`, `_sync_fixture`,
`_sync_window`, `_two_commit_origin`). No check was dropped there: a
script comparing every `check()` call against main found the same 445
static call sites, with renames only where listed below.

Splits (old -> new):

- `test_self_update` -> `test_self_update_changelog`, `_check`, `_apply`,
  `_button`, `_background_switch`
- `test_cli_auto_update` -> `test_cli_update_gate`, `_live_processes`,
  `_pill_and_switch`, `_window`, `_self_updating_words`, `_splash`
- `test_cli_native_migration` -> `test_cli_install_detect`, `_migrate`,
  `_resolve_native`, `_settings`, `_targets`, `_window`
- `test_background_update` -> `test_background_update`,
  `test_pending_install`
- `test_restart_to_update` -> `test_restart_relaunch`,
  `test_restart_to_update`
- `test_workspace_sync` -> `test_workspace_sync_runner`,
  `test_workspace_sync` (folders and progress), `_notice`, `_window`
- `test_workspace_sync_connect` -> `test_workspace_sync_link_upstream`,
  `test_workspace_sync_connect`

The verdict table above stands as written; every row was carried out.

### DELETEs

- `tooltip: a menu item's own tip still shows` (reason 4): the same input
  to the same assertion as the surviving `tooltip filter: a menu action
  shows the wrapped tip`, which hovers a real menu action.
- `tooltips toggle: restored onto the window, bar and flag` drove the
  private `_restore_ui_state`; the same guarantee is now
  `tooltips toggle: OFF survives a close and reopen, onto the switch and
  the flag`, from the session file on disk.
- Clause `"startup_update" not in src` of `bg-update: the launch runs no
  git before the window` (reason 2): `startup_update` exists nowhere in
  `app/` or `main.py` (removed in 35fe8b6). The rest of the check stays.

### REWRITEs and their mutations (each one FAILED, then reverted;
`git diff --stat -- app main.py` empty after each)

| Check | Mutation | Result |
|---|---|---|
| `tooltip filter: a menu action without a tip of its own shows none` (was `tooltips._menu_tip`) | `_menu_tip` returns `action.toolTip()` | FAIL |
| `tooltips toggle: OFF flips the app-wide flag` (click, not `_on_tooltips_toggled`) | `_on_tooltips_toggled` skips `tooltips.set_enabled` | FAIL |
| `tooltips toggle: a session that predates it defaults ON` (from a file) | restore default flipped to False | FAIL (5 checks) |
| `tooltips toggle: OFF survives a close and reopen...` | restore ignores the saved value | FAIL |
| `cli-update: a live process whose path differs only in case is the target, and blocks` (was `_canonical` equality) | `_canonical` drops `normcase` | FAIL |
| Sample of TIGHTENs: `cli-update: the install method is named on Manage's tooltip` | Manage tip ignores the install state | FAIL |
| `ws-sync switch: turned on, it is saved...` (tip changes, not "ON") | the tip never switches to its ON text | FAIL |

### TIGHTENs (copy checks to meaning)

- `bg-switch: ...labelled and explained`: was the phrases "AI Hive in the
  background", "every hour", "never waits"; now the switch is in Options
  with a non-empty label and tip, no em dash. The hourly interval keeps its
  own check on the timer.
- `cli-update: the switch's tooltip explains both states`: was two exact
  phrases; now on and off tips are non-empty and differ.
- Manage tooltip: the method line followed by the door's own tip, instead
  of "Updates panel" / "Open the Updates".
- Splash subtitle: "not in use" present for a package-managed target, in
  place of an exact sentence.
- `ws-sync switch`: label non-empty and in Options instead of "at launch";
  the tip changes when turned on instead of containing "ON".
- Check names made unique in `test_claude_lookup_cached` (two were
  "...and the new answer is used").
- Docstrings: "review finding #N", "Review fixes", a reviewer's name and
  `§` references to a gone design doc removed; the numbered section
  comments lost their numbers.

### Unsure

- `test_workspace_sync_keeps_ignored_files_and_branch` (189 lines, about
  20 s of real git) stays whole: under the ~300 line split rule. Its two
  sections (ignored file, branch switch) are independent, so a split would
  cut its share of the wall time if that becomes the slowest test.
- `test_restart_to_update` fakes busy agents through `_busy`, `_waiting`
  and `_bg_shell`: no public route makes an agent busy without a real CLI.

### App bugs found

None.

### Moves for later

None.

## Comments
