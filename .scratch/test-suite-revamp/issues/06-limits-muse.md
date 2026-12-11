# Revamp tests: limits and muse

Status: resolved

Spec: `../spec.md`. Read it first.

This ticket owns these files. No other ticket edits them.

| File | Lines | Tests | Test time |
|---|---|---|---|
| `tests/smoke/limits.py` | 3555 | 17 | 35 s |
| `tests/smoke/muse.py` | 822 | 8 | 0 s |

## Leads

- `test_limit_detection_hardening` is "one check per finding" of an audit. Retitle its checks by behavior and split it if its sections are independent.
- Many tests feed screen text fixtures for one detector. Look for table-driven merges where the fixture shape is the same.
- Usage-limit handling and auto-continue are user-facing reliability features. Use mutation checks on every REWRITE.

## Answer

### Verdict table (written before any edit)

`tests/smoke/limits.py`

| Test | Verdict | Reason |
|---|---|---|
| `test_limit_blocked_workspace_stats` | KEEP | Live stats on both edges and the rising-edge-only ledger signal, all through public API. |
| `test_limit_blocked_live_ui` | TIGHTEN | Right behavior through visible widgets; check names carry bug history ("the bug this fixes ..."). |
| `test_limit_ledger` | KEEP | The durable cut-off record: identity, open/closed, torn line, window grouping. |
| `test_auto_continue_on_limit_reset` (+ `_auto_continue_on_limit_reset_body`, 870 lines) | SPLIT | Fourteen independent sections behind one window. Split into: screen latch, NO-LATCH audit, echo guard, nudge, resume pass, watchdog due times, transcript veto, Claude's own timer, card summary, chime. Its reset-clock rollover checks MERGE into `test_reset_clock_zones`, its footer-hint checks MERGE into one prompt-readiness test, its toggle persistence MERGEs with the startup one. The shrunk-timer wrapper becomes a shared context manager. |
| `test_gemini_limit_detection` | TIGHTEN | Right and cohesive (234 lines). Drop the reporter/agent name from the docstring; the three fixed 1200 ms pumps become a wait on the resume pass with the shared shrunk timers. |
| `test_startup_limit_recovery` (430 lines) | SPLIT | Independent sections: the transcript reader (MERGEs with the hardening test's on-disk section into one reader test), arming at startup, the scan races (pin moved, conversation carried on), and the toggles (MERGE with auto-continue persistence). |
| `test_limit_recovery_reliability` | SPLIT | Six unrelated sections. Padding and gutter shapes join the screen latch test, startup echo joins the echo test, prompt readiness MERGEs with the footer-hint checks, `request_repaint` (a CLAUDE.md invariant) becomes its own test unchanged, the watchdog's repaint ask becomes its own test. Docstring's source list goes. |
| `test_reset_clock_zones` | KEEP | Named-zone and DST rollover of the banner clock. Gains the body's rollover checks (MERGE). |
| `test_limit_detection_hardening` | SPLIT | "One check per finding" of an audit. Independent sections: banner wordings (pattern level), the live path (joins the screen latch test), the conversation on disk (joins the reader test), the transcript sweep, the weekly rule (MERGEs with the watchdog's weekly checks), and the CLI's own resume (joins the transcript veto test). Check names retitled by behavior, the `limit-hardening:` prefix goes. |
| `test_limit_echo_after_self_continue` | KEEP | Clock identity guard, on-disk `carried_on_at`, background re-hits, carried-on sweep; cohesive. Docstring trimmed to behavior plus one incident sentence. |
| `test_limit_echo_after_torn_banner` | KEEP | Torn-banner echo and the uncorroborated-latch sweep. Docstring trimmed. |
| `test_limit_menu_quoted_in_prose` | KEEP | Menu only counts as its own option row; sweep agrees. |
| `test_account_check_before_resume` | KEEP | `_account_verdict` hold, release, bounded wait, per-window holds. |
| `test_claude_own_auto_continue_first` | KEEP | Notice states, the on-disk auto state, `_leave_to_claude` verdicts. |
| `test_review_limit_note_from_the_runner` | KEEP | `aihive-review`'s limit note (CLAUDE.md invariant on review limits). |
| `test_review_limit_reset_times` | KEEP | When each reviewer's limit lifts; malformed notes ignored. |
| `test_review_restarts_after_reviewer_limit_resets` | KEEP | The one line typed back after a reviewer limit (CLAUDE.md invariant). |

`tests/smoke/muse.py`

| Test | Verdict | Reason |
|---|---|---|
| `test_muse_provider_and_launch_flags` | KEEP | Kind, dialog listing, binary resolution, argv flags, resume argv. |
| `test_muse_cards_are_pinned` | KEEP | Pin, save, `resume <id>`, ghost pin, Restart; observed through argv and `to_dict()`. |
| `test_muse_file_holders_reads_real_handles` | KEEP | AI Hive's Restart Manager wrapper against a real handle. |
| `test_muse_folder_mates_never_swap_sessions` | KEEP | Lock ownership and its timing guards; the private caches it touches are the timing it guards (grace, probe budget), nothing public shows them. |
| `test_muse_session_reader_edges` | KEEP | Reader edges: UUIDv7 time, pre-launch sessions, miss caching. |
| `test_muse_usage_pill` | KEEP | Parsing, no-auth without a run, bar and menu. `_text` is the painted text, there is no public accessor. |
| `test_muse_quiet_window_keeps_weekly` | KEEP | Weekly carry-over per login, cache edges, badge text and tooltip. |
| `test_muse_program_path_with_spaces` | KEEP | argv list for a spaced program path. |

No DELETE and no REWRITE planned. Shared fixtures (stub agent, transcript writer, record builders) move to module level, so each split test builds only what it uses.

### Counts

| Module | Tests | Checks | Lines | `-m` time |
|---|---|---|---|---|
| `limits.py` before | 17 | 427 | 3554 | 12 s |
| `limits.py` after | 34 | 426 | 3808 | 11 s (27 s with `-j 1`) |
| `muse.py` before | 8 | 94 | 821 | 2 s |
| `muse.py` after | 8 | 94 | 821 | 1 s (unchanged) |

The one fewer check is the toggle merge: three auto-continue persistence
checks and three startup-recovery ones became five in
`test_limit_toggles_persist`, which now checks both preferences in both
directions. Every other check moved verbatim. `limits.py` grew by 254 lines:
each split test now builds its own window and fixtures, and has a behavior
docstring. The shared fixtures moved to module level (stub agents, running
agents, transcript writer, record builders, the shrunk-timer window,
`_drain`) and replaced eight per-test copies, which won back about 80 lines.

`--quick` passed twice (6498 checks, 0 failed). `-m limits -j 1` and
`-m muse -j 1` pass. pyflakes reports nothing new in either file, only the
`app` QApplication idiom.

### What the splits became

- `test_auto_continue_on_limit_reset` became: `test_limit_latch_from_screen`,
  `test_limit_no_latch_is_audited`, `test_limit_banner_echo_does_not_relatch`,
  `test_prompt_ready_detection` (merged with the reliability readiness
  section), `test_nudge_keeps_persisted_metadata`, `test_limit_summary_on_card`,
  `test_auto_continue_resume_pass`, `test_limit_watchdog_due_times` (plus the
  hardening weekly-rule checks), `test_limit_transcript_veto` (plus the
  hardening CLI-self-resume checks), `test_auto_continue_waits_for_claude_own_timer`,
  `test_limit_blocked_agent_does_not_chime` and `test_limit_toggles_persist`.
  Its clock-rollover checks moved into `test_reset_clock_zones`.
- `test_startup_limit_recovery` became: `test_transcript_limit_reader` (merged
  with the hardening on-disk section), `test_startup_recovery_arms_cut_offs`
  and `test_startup_recovery_scan_races`.
- `test_limit_recovery_reliability` became:
  `test_limit_latch_padded_and_guttered_screens`,
  `test_request_repaint_takes_a_row_back` (unchanged) and
  `test_limit_wait_asks_for_a_repaint`.
- `test_limit_detection_hardening` became: `test_limit_banner_wordings`,
  `test_limit_latch_on_the_pty` and
  `test_transcript_sweep_adopts_missed_cut_off`. The `limit-hardening:` check
  names are now retitled by behavior.
- One accuracy fix that came with the split: in the original single window, the
  check "the watchdog resumes it with NO usage reading at all" actually ran
  with an earlier test step's usage reading still set. It now really runs
  with none, and the account-hold section that follows gets the same reading
  back explicitly.

TIGHTEN: in `test_limit_blocked_live_ui` and the echo, torn-banner and
quoted-menu tests, the docstrings now state the behavior first, then the
incident in one sentence. Version history and bug history are out of the
check names. `test_gemini_limit_detection` lost the reporter name from its
docstring and its three fixed 1200 ms pumps.

### DELETEs

None. Every test guards behavior the app still has.

### REWRITEs and mutation checks

No REWRITE. As a sample, I still ran mutation checks on the split and merged
tests. Each mutation was applied to `app/widgets/main_window.py`, run, and
reverted, and `git diff --stat -- app main.py` came back empty afterwards.

| Mutation | Test | Result |
|---|---|---|
| Toggle gate removed from `_resume_blocked_agents` | `test_auto_continue_resume_pass`, `test_startup_recovery_arms_cut_offs` | both FAIL |
| `ui.auto_continue` not restored on load | `test_limit_toggles_persist` | FAIL |
| Grace after the reset clock removed | `test_limit_watchdog_due_times` | FAIL (3 checks) |
| Transcript veto disabled | `test_limit_transcript_veto` | FAIL (4 checks) |
| Esc sent with no menu up | `test_auto_continue_resume_pass`, `test_limit_watchdog_due_times` | both FAIL |
| Weekly bare clock treated as exact | `test_limit_watchdog_due_times` | FAIL (2 checks) |

### Unsure

- `test_muse_folder_mates_never_swap_sessions` reaches far into
  `transcripts._MUSE_*` caches. Nothing public shows the grace or probe-budget
  timing it guards, so it stays KEEP.

### App bugs found

None.

### Moves for later

- `test_request_repaint_takes_a_row_back` and `test_prompt_ready_detection`
  are terminal behavior: they belong in `tests/smoke/terminal.py` (ticket 02).
- `test_review_limit_note_from_the_runner`, `test_review_limit_reset_times`
  and `test_review_restarts_after_reviewer_limit_resets` are about
  `aihive-review` and would sit better next to the other reviewer tests.
- `test_muse_usage_pill` and `test_muse_quiet_window_keeps_weekly` could join
  the usage-pill tests (ticket 07) if that module wants every provider's
  pill in one place.

## Comments
