# Revamp tests: usage and accounts

Status: done

Spec: `../spec.md`. Read it first.

This ticket owns these files. No other ticket edits them.

| File | Lines | Tests | Test time |
|---|---|---|---|
| `tests/smoke/usage.py` | 3123 | 21 | 5 s |
| `tests/smoke/accounts.py` | 2606 | 22 | 13 s |

## Leads

- About 80 references to review rounds in `accounts.py`. Drop round narration from docstrings and check names.
- The accounts rules in CLAUDE.md (never logout, never write login files, Codex sandbox marker) are never-delete.
- `test_plan_usage` (380 lines, 67 checks) and `test_usage_poll_policy` (360, 62) are SPLIT candidates.
- The pill geometry tests (`test_usage_pill_*`, `test_usage_pills_*`) overlap. Read them together.

## Answer

### Verdict table (written before editing)

Lead check: the "about 80 references to review rounds in accounts.py" are
almost all about the reviewer feature (`aihive-review`, reviewers on another
login), not round narration. The only narration is two comments in
`usage.py` (`Opus review:`, `GPT-6.2-Sol review:`).

#### tests/smoke/usage.py

| Test | Verdict | Reason |
|---|---|---|
| test_token_usage_badge | TIGHTEN | Real behavior; drop "sidechain usage never wins", which repeats the check above it on the same value. |
| test_plan_usage | SPLIT | 385 lines, 67 checks in four independent parts: parsing and format, credentials read-only, the pills in a window, the failure pills. Drop "persisted under ui.usage_trackers", "restored on reopen", "default is ON" (duplicates of test_usage_trackers_preference). Move the legacy `usage_visible` mirror check next to the migration checks. |
| test_usage_trackers_preference | TIGHTEN | Real behavior; trim the history out of the docstring, take the legacy-mirror check from test_plan_usage. |
| test_usage_add_plus_is_centred | KEEP | Paints the cross and measures its margins. |
| test_gemini_usage_read_disables_agy_auto_update | KEEP | The env value is what agy parses (contract). Shorter docstring. |
| test_gemini_usage_polling_is_offthread_and_optin | TIGHTEN | Real behavior; shorten the history in the docstring. |
| test_usage_poll_policy | SPLIT | 359 lines, 62 checks: pure cadence rules, the poller's retry/backoff/stale/wake/reset, startup and expired logins, every pill on the shared policy. |
| test_gemini_usage_reads_both_cli_output_shapes | TIGHTEN | Real parser guard; docstring cut to the guarantee and the incident. |
| test_usage_pill_geometry_and_close | TIGHTEN | Drop "the X reserves NO width" (restates the width formula check above it), "the full text fits" (follows from it), "_color returns a QColor" (type check; colours are test_usage_pill_provider_inks), "the shared base owns the geometry" and the `_measure_width is` identity (class shape, not behavior: the value comparison stays). |
| test_usage_pill_never_truncates | KEEP | Paint-time width repair; nothing public sees it. Shorter docstring. |
| test_usage_pill_provider_inks | KEEP | Colour per provider, red at 85%, contrast on every skin. |
| test_codex_usage_tracks_reported_windows | TIGHTEN | Drop the review-round prefixes; read trackers and pollers through `top_bar.usage_trackers()` and `usage_poller()` instead of private dicts. |
| test_gemini_usage_tracks_reported_windows | TIGHTEN | Same public accessors as above. |
| test_codex_summary_reads_first_real_prompt | KEEP | Real transcript behavior (see Moves for later). |
| test_grok_usage_reads_plan_allowance | SPLIT | 296 lines in three independent parts: billing parse, the auth file read (expired token never sent), the pills in a window. |
| test_grok_expired_signin_names_the_fix | KEEP | The pill text is what the user acts on. |
| test_grok_expired_token_is_renewed_hourly | KEEP | Renewal cooldown, PATH planting, the suite's launch guard. |
| test_usage_pills_show_left | KEEP | Wording, ring, red on used share, persisted preference. |
| test_usage_pills_compact | KEEP | Compact capsule content, ring number fit, persisted preference. |
| test_token_history_reads_claude_and_codex | REWRITE (one check) | "an unchanged file is not read again" checked a cache tuple's shape and equal totals, which a full re-read also gives. Count the reader's calls instead. Rest KEEP. |
| test_token_usage_window | KEEP | Dialog content, period cache, chart ticks. |

#### tests/smoke/accounts.py

| Test | Verdict | Reason |
|---|---|---|
| test_account_folders_share_conversations_not_logins | KEEP | Invariant: no login file copied into an account folder; Forget keeps the folder. |
| test_account_registry_and_launch_env | KEEP | Registry round trip, rollback on a failed save, launch env per CLI. |
| test_account_status_reads_never_show_tokens | KEEP | No token in any status. |
| test_account_usage_readers_take_a_folder | KEEP | Readers follow the account folder; no request without a login. |
| test_account_login_console | KEEP | Invariant: never sign in over an existing login; cmd quoting is a parsed contract. |
| test_agent_account_saved_and_launched | TIGHTEN | Invariant (persisted field, `_agent_dict_safe`). Replace the `hasattr(mgr, "remove_terminal")` guard (the method exists) with a plain call. |
| test_switch_agent_account_flow | TIGHTEN | Drop the always-true `if provider == "claude" else True` escape; make the card lookup a check instead of a silent `if`; name the dialog checks `accounts dialog:`. |
| test_new_agent_account_picker | TIGHTEN | The `if codex >= 0` guard never skips (the kind list is static): make it a check. |
| test_accounts_dialog_usage_colors | MERGE | 31 lines, no fixture, same feature (usage meter) as test_usage_meter_windows_and_pace: merged into it. |
| test_usage_meter_windows_and_pace | KEEP | Merge target. |
| test_accounts_dialog | TIGHTEN | Drop "sign in is off for a signed-in login": same state and same assertion as "the main login is not signed in from here" two lines up. |
| test_account_grok_live_session_in_its_own_folder | TIGHTEN | Drop the `or not is_grok_session_id(sid)` escape: the id is a valid UUID, so the check can never fail through it. |
| test_account_fallback_rules | KEEP | Pure fallback rules. |
| test_codex_usage_limit_latch | KEEP | Feeds PTY output, the honest route to the latch. Reorder the two last checks so each sits after its own setup. |
| test_account_fallback_offer_and_switch_back | TIGHTEN | Invariant (never mid-turn, never into a draft). Card lookups become checks, not silent `if`s. |
| test_account_fallback_moves_by_itself | SPLIT | 454 lines in independent parts on one window: the options, the first agent's chain of moves, model choice and move-back hops, holds while the user types or a turn is open, skips and the option off. A shared rig class builds each part's window. Invariant: never mid-turn, never while the user types. |
| test_review_retries_on_another_account | KEEP | Reviewer env scrubbing, retry on another login. |
| test_usage_pill_account_menu | KEEP | Menu rows, keyring login, no read of unsigned logins. |
| test_accounts_dialog_reloads_the_registry | KEEP | Data-loss regression (an outside default undone by a stale save). |
| test_picked_login_moves_pill_reviewers_and_models | TIGHTEN | `if codex >= 0` guard becomes a check. |
| test_review_codex_sandbox_per_login | KEEP | Invariant: Codex sandbox marker per login. |
| test_accounts_dialog_starts_from_the_pill_reading | KEEP | No re-read on open, a failed read keeps the number. |

### Report

#### Counts

| Module | Tests | Checks | Lines | `-m` seconds |
|---|---|---|---|---|
| usage.py before | 21 | 384 | 3122 | 4 |
| usage.py after | 30 | 377 | 3166 | 2 (6 with `-j 1`) |
| accounts.py before | 22 | 309 | 2605 | 8 |
| accounts.py after | 25 | 315 | 2677 | 9 (20 with `-j 1`) |

The line counts grow a little because the splits add a header and a
docstring per test, plus shared fixtures (`_claude_window`,
`_FakeClockPoller`, `_grok_payloads`, `_AutoMove`). `--quick` ran green
twice (6498 checks each), and both modules pass with `-j 1`.

#### Splits

- `test_plan_usage` -> `test_plan_usage_parsing_and_format`,
  `test_plan_usage_never_writes_credentials`,
  `test_plan_usage_pills_in_window`, `test_plan_usage_failure_pills`.
- `test_usage_poll_policy` -> `test_usage_poll_cadence_rules`,
  `test_usage_poller_retry_backoff_and_stale`,
  `test_usage_poller_unused_wake_and_reset`,
  `test_usage_poller_startup_and_expired`,
  `test_usage_pills_all_on_shared_policy`.
- `test_grok_usage_reads_plan_allowance` -> `test_grok_usage_parses_billing`,
  `test_grok_usage_fetch_never_sends_expired_token`,
  `test_grok_usage_pills_follow_windows`.
- `test_account_fallback_moves_by_itself` -> `test_account_auto_move_options`,
  `test_account_auto_move_first_cut_off`,
  `test_account_auto_move_model_and_move_back`,
  `test_account_auto_move_waits_for_the_user`,
  `test_account_auto_move_skips_and_off`.

#### Merge

- `test_accounts_dialog_usage_colors` merged into
  `test_usage_meter_windows_pace_and_colors`.

#### DELETEs (checks; no whole test was deleted)

| Check | Reason | Evidence |
|---|---|---|
| plan-usage: preference persisted under ui.usage_trackers | 4 | test_usage_trackers_preference "persisted per key under ui.usage_trackers" |
| plan-usage: preference restored on reopen | 4 | test_usage_trackers_preference "restored per key on reopen" |
| plan-usage: default is ON when never saved | 4 | test_usage_trackers_preference "every readout is on by default" |
| tokens: sidechain usage never wins | 4 | same value (`used == 201000`) as the check above it, which now names the sidechain |
| usage-pill: the X reserves NO width | 3 | restates `_chrome_width()` + text, already asserted by the width check |
| usage-pill: the full text fits | 3 | follows from width == chrome + text advance |
| usage-pill: `_measure_width is UsagePillBadge._measure_width` (part of a check) | 3 | class shape; the value comparison of both pills stays |
| usage-pill: the shared base owns the geometry (issubclass) | 3/5 | class shape, not behavior |
| usage-pill: _color returns a QColor | 5 | type check; colours are test_usage_pill_provider_inks |
| dashboard: sign in is off for a signed-in login | 4 | same state and assertion as "the main login is not signed in from here" |

Escapes removed (each made a check unable to fail):
`or not is_grok_session_id(sid)` (the id matches `_GROK_ID_RE`,
`app/transcripts.py:2013`), `if provider == "claude" else True`,
`hasattr(mgr, "remove_terminal")` (`app/workspace_manager.py:855`), `if
codex >= 0` (the kind list is static, `app/widgets/main_window.py:2314`).
Silent `if card is not None:` guards now check the card first.

#### REWRITE

- `tokens: an unchanged file is not read again`: it checked a cache tuple
  and equal totals, which a full re-read also gives. It now counts
  `read_claude_file` calls on the second `read_history`. Mutation: made
  `token_usage._read_cached` skip its cache hit (`if False and hit ...`):
  the check FAILED listing the three re-read files. Reverted;
  `git diff --stat -- app main.py` was empty.

#### Unsure

- None kept for uncertainty. `test_codex_usage_limit_latch` drives the
  latch through private PTY entry points (`_on_pty_output`,
  `_last_submit_ts`); that is the honest route today, so it stays.

#### App bugs found

- None.

#### Moves for later

- `test_codex_summary_reads_first_real_prompt` (usage.py) tests transcript
  summaries, not usage: it belongs with the transcript/session tests.
- `test_codex_usage_limit_latch` (accounts.py) tests the limit latch: it
  belongs with the limits tests (ticket 06's area).
- `test_review_retries_on_another_account` and
  `test_review_codex_sandbox_per_login` (accounts.py) drive
  `reviewers.main`: they could sit with the reviewer tests.

## Comments
