# Scheduled sends

Status: ready-for-agent

Findings: #11 (P1), #4 (P2) and #17 (P3). Spec: `../spec.md`.

This ticket owns `MainWindow._tick_schedules` and `_deliver_scheduled`,
`ScheduleMessageDialog._send_now` (all in `app/widgets/main_window.py`),
`TerminalAgent.nudge` and the typed-submit machinery in
`app/terminal_agent.py`, and `app/scheduled_send.py`.

## A. #11: a scheduled send fires hours late after the PC sleeps (P1)

### What happens now

- `_deliver_scheduled` (`app/widgets/main_window.py:5321-5370`) calls
  `agent.nudge(msg.text)` first (`:5346`). Only when that is refused does it
  look at the give-up window, `SCHEDULE_GIVE_UP_S = 900`
  (`:231`, check at `:5361`).
- Say a laptop sleeps from 02:55 to 09:00 with a message due at 03:00. On
  resume the tick runs, the agent's prompt is ready, and the message goes
  out six hours late.
- That is exactly what `TerminalAgent.restore_scheduled`'s docstring
  (`app/terminal_agent.py:2388-2397`) says must never happen: "an
  unexpected prompt hours late is both a surprise and real quota spent".

### Fix (agreed)

- Check expiry first. When `now - msg.due_ts >= SCHEDULE_GIVE_UP_S`, mark
  the message MISSED with an expiry reason (e.g. "it came due N minutes
  ago, while the computer was asleep or AI Hive was busy"). Then don't
  wake the agent and don't type anything.
- Leave the restore rule as it is (anything already past due at launch
  comes back MISSED).

## B. #4: scheduled sends combine, land in a draft, or report a dropped message as sent (P2)

### What happens now

- `_prompt_ready` is a boot latch. It is set once by
  `_became_prompt_ready` (`terminal_agent.py:3763-3765`) and cleared only on
  start or restart (`:979`, `:1242`). It does NOT mean "idle with an empty
  input box".
- `nudge` (`:2264-2282`) types the body through `_write_task_to_pty`
  (`:2415-2442`) and returns True straight away. The Enter comes later:
  - for Claude, after the echo and at least 350 ms (`_pending_submits`,
    `_submit_floor`, `_submit_pending`, `_watch_task_echo`, `:2438-2479`);
  - for every other provider, on a bare `QTimer.singleShot` (`:2435-2437`).
    Nothing tracks those.
- `_tick_schedules` delivers every due message for an agent in the same
  pass (`main_window.py:5317-5318`). With two messages due together, both
  bodies are typed before either Enter, and Claude gets one combined
  prompt.
- A user's half-typed draft in the input box gets the scheduled text
  appended and submitted.
- `_write_task_to_pty` ignores the result of `self.worker.write(...)`
  (`:2423`, `:2425`), even though `PtyWorker.write` returns a bool
  (`app/pty_worker.py:221`). A failed body write still schedules the
  Enter, which submits whatever draft was there.
- The message is marked sent as soon as `nudge` returns
  (`main_window.py:5347`). If a restart bumps `_submit_gen` before the
  Enter, the Enter is dropped (`_submit_typed`, `:2444-2450`), but the
  message is already gone from the queue. `ScheduleMessageDialog._send_now`
  (`main_window.py:2911-2919`) has the same problem.

### Fix (agreed)

1. Allow one submission in flight per agent, for every provider. Give
   `TerminalAgent` a single notion of "a typed submit is in flight". It
   covers the Claude echo-wait AND the non-Claude timer path, and ends when
   the Enter is written or dropped. `nudge` refuses while one is in flight.
2. Check the body write. If `worker.write(body)` fails, don't schedule the
   Enter, and report failure.
3. Mark a message sent only after its Enter write succeeds. `nudge` needs
   a way to report the final outcome: a callback, a signal with a token, or
   a returned handle. Your call. Until the outcome is known, the message is
   in flight and the next tick must not deliver it again.
   - Enter written: mark sent, notice, audit, event hub (today's
     `:5347-5352`).
   - Enter dropped (a restart came first) or body write failed: keep the
     message. It goes back to PENDING if still inside the give-up window,
     else MISSED with the reason "interrupted before it was submitted".
   - At close with a message in flight, let the normal save rules decide.
     `scheduled_dicts` saves only PENDING entries
     (`terminal_agent.py:2382-2386`), and a restore that finds it past due
     marks it MISSED.
4. Wait out a Claude draft. Before delivering to a Claude agent, defer
   (leave it PENDING, retry next tick) when the input box has text OR no
   input box can be recognized.
   - Use `TerminalCard.input_box_has_text()`
     (`app/widgets/terminal_card.py:1536`, which calls
     `TerminalView.input_box_has_text()`, `terminal_view.py:3443`). It
     counts text behind a caret parked at the box's start, which
     `has_draft` misses.
   - Pair it with `TerminalView._has_prompt_box()` (`terminal_view.py:4384`).
     `_box_is_empty` counts a screen with no box as empty, so without the
     pair a missing box would read as "safe to type".
   - Ship already waits out a draft this way: `main_window.py:6748-6753`.
   - Check that every agent has a card, including agents in workspaces
     that aren't on screen. If there is no card, treat it as ambiguous and
     defer, but then check that hidden workspaces still deliver.
5. Apply the same in-flight guard and the sent-after-Enter rule to
   `_send_now`.

### The other `nudge` callers

- Auto-continue after a plan-limit reset (`main_window.py:5117`) audits
  `NUDGE-SKIP` and drops its pending claim when `nudge` refuses.
- Ship (`_type_ship`, `:6656`) shows "Nothing shipped ... Try again".
- Both will now also refuse while a submit is in flight. That is correct,
  since two back-to-back nudges would combine for them too.
- Check that a refusal there still reads sensibly. The auto-continue
  limit-retry logic (`limit_retry_ready`, `note_limit_attempt`) must not
  count a refused nudge as an attempt.
- Don't make them wait for drafts unless that is clearly right.

### Rules that apply

- CLAUDE.md: "Claude task delivery types the text, then sends Enter once
  Claude has drawn that text, never sooner than 350 ms after it
  (`_write_task_to_pty`)". Keep the echo wait and the floor exactly as they
  are. A CR read in the same chunk as the text counts as part of the paste,
  and the task never runs.
- `nudge` must keep NOT touching `current_task`, the assignment or
  `_last_input_ts` (its docstring explains why).
- The schedule tick must not mark the session dirty every second. Only
  real queue changes emit `scheduled_changed` (`_tick_schedules`
  docstring).

## C. #17: the confirmation can say "tomorrow" for the day after (P3)

### What happens now

`format_clock` (`app/scheduled_send.py:188-198`) labels any time that
isn't today but is less than 36 hours away as "tomorrow". For example, at
Sunday 23:00 a send for Tuesday 01:00 is 26 hours away and reads "tomorrow
at 01:00".

### Fix (agreed)

Compare local calendar dates: same date reads "today", the next date reads
"tomorrow", and anything else gets the explicit date. Use `datetime.date`
from local time so DST nights stay right.

## Tests

- `tests/smoke/window.py` (`test_scheduled_send`) and
  `tests/smoke/sessions.py` (`test_scheduled_message_wakes_sleeping_agent`).
  Use stub workers only, never a real CLI (CLAUDE.md). Add:
  - a message 20 minutes past due with a ready agent: MISSED with the
    expiry reason, nothing written, no wake;
  - two messages due in the same tick: only the first body is written; the
    second waits until the first Enter is written, then goes as its own
    submit;
  - a body write that fails: no Enter is scheduled and the message is not
    marked sent;
  - a restart between body and Enter: the message is kept (PENDING or
    MISSED with "interrupted"), not dropped;
  - a Claude card with a draft in the input box, and a screen with no
    recognizable box: delivery is deferred and the draft is unchanged;
  - Send now while a submit is in flight is refused and the entry is kept;
  - a non-Claude provider gets the same one-in-flight behavior;
  - `format_clock` across the second midnight inside 36 hours, and across
    a DST change.

## Done when

- A message never goes out after its give-up window, live or restored.
- Two scheduled messages never share one prompt, and none is typed into a
  user's draft.
- A message is reported sent only when its Enter was written. Anything
  interrupted stays visible.
- The confirmation names the right day.
