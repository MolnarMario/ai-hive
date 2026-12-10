# Revamp tests: limits and muse

Status: claimed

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

## Comments
