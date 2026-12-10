# Revamp tests: window

Status: ready-for-agent

Spec: `../spec.md`. Read it first.

This ticket owns these files. No other ticket edits them.

| File | Lines | Tests | Test time |
|---|---|---|---|
| `tests/smoke/window.py` | 7031 | 51 | 56 s |

## Leads

- `test_app` (550 lines) and `test_scheduled_send` / `test_scheduled_send_delivery_rules` (500+ each) are SPLIT candidates. Split them along their `# --- N.` sections where those don't depend on each other.
- The model-picker tests (`test_codex_model_picker`, `test_grok_model_picker`, `test_gemini_model_picker_plan_gating`, `test_plan_gated_model_choices`) may fold into one table-driven test.
- The perf tests (`test_perf_*`, 7 tests) check `perf_audit` internals heavily. Keep the guarantees: no PERF line or timer from `create_main_window`, and stall and hang detection.
- `test_workspace_repoint_and_card_controls`, `test_hook_feed_pipe_and_submit_guards` and `test_render_clipboard_and_perm_mode` are leftover grab-bags. Split them by topic, inside this file only.
- The `topbar_extras` / `options_panel_*` layout tests are pixel-geometry tests. Keep the user-visible guarantees (nothing clipped, fits a 1366x760 laptop).

## Answer

## Comments
