# Claude cards lose their scrollback (wheel and scrollbar stop working)

Status: resolved (findings 1 and 2; 3 and 4 stay open, see Comments)

Investigated 2026-12-05 to 2026-12-08 by Agent 7 in lane
`hive/agent-7-f47f8a`. This file records what was found, the fixes it
suggests, how sure each finding is, and what is still open. **No code
change shipped with it**: the two fixes below were prototyped in the lane,
then reverted at the user's request, so only this file reached `main`.
Their code is still in git history (see "Suggested fixes").

## Symptom

A Claude card stops scrolling: the wheel does nothing and the scrollbar
thumb fills the track, as if the conversation were one screen long. It
comes back after a resize (resizing the window, maximizing the card and
restoring it). Seen on the user's new laptop, never on the always-maximized
desktop. Ways it was triggered:

1. Card size changes during normal use (sidebar toggle, retile).
2. Closing the workspace sidebar: reproduced it every time on the laptop.
3. Restarting AI Hive and getting back into a long conversation
   (2026-12-08, AI Hive 0.75.0 from main, claude 2.1.339). **Not
   reproduced, cause unknown.**

Compaction is not the cause (checked first).

## Background: how the scrollback is rebuilt after a resize

The wheel scrolls only the view's own scrollback (`TerminalView.scroll_by`,
clamped to `len(screen.history.top)`); Claude never asks for mouse events
(no `?1000h`/`?1049h` in any saved stream). A resize leaves the scrollback
wrapped at the old size, so `TerminalAgent` runs a **reflow**:
`REFLOW_DELAY_MS` (600 ms) after the resize, once the agent is idle, it gives
the child `rows + 2000` rows (the tall step). Claude reprints the whole
conversation, conhost forwards all of it, and the agent puts `REFLOW_BEGIN`
before the first frame that homes the cursor (`_reprint_start`) and
`REFLOW_END` after `REFLOW_QUIET_MS` (350 ms) of quiet. The view drops the
old scrollback at BEGIN.

So if BEGIN lands on something that is not the reprint, and the reprint
then never arrives, the card ends with one screen of scrollback. Every
failure found so far is that.

## Finding 1: a reflow can get no reprint (confirmed from user data)

Evidence: render dump
`%APPDATA%\AIHive\AI Hive\render_dumps\20261205-112329-Agent-1-d924dee3.json`
(claude 2.1.337, card 49 columns). At stream offset ~94738 the card went
from 15 to 19 rows; the reflow's BEGIN landed on a frame where conhost
erased and repainted only the card's 19 rows (19 `ESC[2K ESC[1B`, not the
~2019 a real tall answer erases). No reprint followed; at END the
scrollback was **283 rows before, 0 after**. It stayed 0 until the next
reflow (a later resize) rebuilt 282 rows. Every other reflow in the saved
dumps erased 2015 to 2043 rows and rebuilt the scrollback.

Suggested fix (prototyped in commit `02c35ce`, then reverted;
`TerminalView._keep_unreprinted`): REFLOW_BEGIN keeps
the dropped rows until END. At END, if the reprint brought less than a
screenful into the scrollback and does not contain the old scrollback's
first rows, the old rows go back (minus the run a taller screen shows
again). Guards: only at the column count the rows were drawn at (new
`_FastHistoryScreen.history_cols`, None once widths are mixed), never past
an ED 3 inside the reprint. Replayed on the dump: 283 rows kept; every other
reflow in all saved dumps came out unchanged (one got back a banner row it
used to lose).

This is a safety net. It does not help when the width changed, which is the
sidebar case.

## Finding 2: the tall step does not wait for Claude's answer to the resize (confirmed live)

Method: real claude 2.1.337/2.1.339 in a pywinpty pseudo-console in a
scratch folder, resuming a **copy** of a long transcript (`--resume`, no
model calls), classic renderer (`--settings {"tui":"default"}`), raw chunks
recorded with timestamps. Then the same bytes were fed through AI Hive's
real `TerminalAgent` + `TerminalCard` with a stand-in worker that replays
each phase's chunks, with their timing, when the agent gives it that size.

Result, 2 MB transcript, width 60 to 90:

| t (s) | what |
|---|---|
| 0.000 | card resized (width change) |
| 0.000 | Claude sends only `ESC[6n` |
| ~0.6 | AI Hive sends the tall size (Claude still has not answered) |
| 1.208 | Claude's answer to the WIDTH change arrives (34 rows erased) |
| 1.378 | the real tall reprint arrives (2034 rows erased, 1244 lines) |

`_reprint_start` takes the 1.208 frame for the reprint and BEGIN drops the
scrollback there. Here the real reprint came 170 ms later, inside the 350 ms
quiet window, so it survived. Replayed 2.5x and 4x slower (a slower laptop,
a longer conversation), END fired after the late answer with **0 rows**.
A short conversation (no lag) always worked, which matches "only on the
laptop". The Finding 1 dump is plausibly the same race (an earlier size's
answer arriving after the tall size went out).

Suggested fix (prototyped in commit `95dbbfb`, then reverted;
`TerminalAgent._size_answered` / `_note_answer`,
`REFLOW_ANSWER_MS = 4000`): every `_resize_child` marks the resize
unanswered; the answer counts as drawn once a frame that homes the cursor
has ended (`ESC[?25h` after the last home, tracked across reads, since an
answer has two homes and a read can split them). `_can_reflow` waits for
it, or for 4 s if the child never answers. With the fix, the same capture
rebuilt 1210 rows at 1x, 2.5x and 4x; the old sequencing ended at 0 at
2.5x and 4x. A second live capture taken with the new sequencing showed
the width answer and the tall reprint cleanly separated.

## Finding 3: restart path (open, NOT reproduced)

2026-12-08: the user restarted AI Hive (0.75.0 from main, so **without**
either fix) and had to maximize and restore the card to scroll again.
`session.log` for pid 18392:

- 04:20:31 the card's saved screen was projected (`feed_chars=117764`).
- 04:20:35 claude 2.1.339 started a **new** session `eeb9e84f` (its
  transcript says `/clear`, "The user started this conversation instead of
  resuming an earlier, inactive one"), `SESSION-SYNC d54a4353 -> eeb9e84f`.
- 04:20:54 back on `d54a4353` (`SESSION-SYNC eeb9e84f -> d54a4353`).
- 04:21:09 the maximize (grid 49x43), later back to 49x34.

Ruled out, each with a live capture through the real agent and card code:

- Startup resize race (Finding 2): resuming a copy of this very conversation
  and resizing 1 s and 3 s after launch kept ~1760 rows even with the OLD
  code. The reflow waits for `_prompt_ready` (~8 s), long after the answer.
- `/clear` then `/resume <id>`, and `/clear` then the bare `/resume` picker:
  2000 rows kept. The picker draws inline (no alternate screen).
- `SESSION-SYNC` only re-pins the conversation; it does not touch the view.
- No app code sends `/clear` or `/resume`.

Not covered by the captures: claude's "resume this inactive conversation?"
prompt never appeared (a copied transcript, even with its old mtime, resumed
directly), and the harness skips AI Hive's launch steps: the snapshot seed
and its drop on start (`TerminalCard` ~2301, `note_history_cleared` +
`screen.reset()`), `_rerender_restored`, the BootVeil, `settle_layout`. The
loss is most likely in that combination.

Proposed next step (not started, user's call): a diagnostic, not a fix.
When a Claude card's scrollback drops to about one screen while its pty
buffer holds far more, write a `SCROLLBACK-LOST` line to `session.log` and
save the stream the way `RENDER-DUP` does (`app/render_dump.py`), so the
next occurrence comes with the exact bytes and the step that caused it.
Also useful from the user: whether claude asked "resume or start fresh",
and how they got back into the conversation.

## Finding 4: input box drawn one row too high (open, separate)

Screenshot 2026-12-05: typed text drawn over the input box's top border,
the `>` row empty, with claude's red "Auto-update failed · Run claude
doctor" footer line present (university wifi blocks the update; never seen
at home).

Mechanism, from the stream: each keystroke echo is
`ESC[nD ESC[4B CR ESC[nC ESC[4A <char>`: down to the blank row under the
footer, back up, draw. With the error line the footer is one row taller
(`4B` instead of `3B`). If the view's screen lacks the blank row below the
footer, `ESC[4B` clamps at the bottom and `ESC[4A` lands one row above the
`>` row: exactly the screenshot. Where the row goes missing is unknown:
Agent 7's own dump (`20261205-152557-Agent-7-33cca398.json`) stays aligned
the whole way and ends before the screenshot. Checked and ruled out:
character widths of `×`, `·`, `…`, `⏵` (all 1 cell in our emulator), and
the footer line overflowing (it ends 2 columns short at 40 columns).
Suspects: a pull-back (`REFLOW_END`'s `n = lines-1-bottom`,
`_pull_back_redrawn`) or a repaint wiggle moving our rows relative to
conhost's. Needs a stream captured right after it happens (AI Hive writes
`screens/*.vt` on close).

## Suggested fixes (not shipped)

Both were written, tested and reviewed in the lane, then reverted before
shipping: the user did not want unproven reflow changes in `main` yet. To
pick one up, `git show <commit>` or `git cherry-pick <commit>` and run the
tests it adds.

| commit | what | tests it adds |
|---|---|---|
| `02c35ce` | Finding 1 safety net (`terminal_view.py`) | `test_reflow_without_a_reprint_keeps_the_scrollback` |
| `95dbbfb` | Finding 2 fix (`terminal_agent.py`), doc note in `docs/agents/terminal-rendering.md` | `test_reflow_waits_for_the_resize_answer`; eight existing reflow fixtures mark the resize answered (`agent._resize_answered = True`) |

- With both applied (2026-12-05): quick suite 6217 passed, 0 failed;
  terminal module 953.
- Reviewed 2026-12-08 by Codex GPT-6-Luna (high), with both applied: "I
  found no definite, actionable regressions in the diff."
- Live verification was on the user's laptop only, claude 2.1.337/2.1.339.
- `95dbbfb` is the one that addresses the sidebar case; `02c35ce` alone
  does not (it never restores across a width change).

Risks to check before applying them:

- `_keep_unreprinted` decides "real reprint or not" from the old
  scrollback's first three non-blank rows. If Claude re-renders those rows
  differently (same width), a short conversation could show twice.
- The answer wait adds up to 1 s (`REFLOW_RETRY_MS`) after Claude answers,
  and up to 4 s when it never does. It relies on claude ending frames with
  `ESC[?25h`; a frame left with the cursor hidden falls back to the 4 s cap.
- Every `_resize_child` resets the answer flag, including
  `request_repaint`'s one-row wiggle and `_end_reflow`'s give-back, so a
  reflow owed after those also waits for their answers (intended).

## Reproducing (method; the scratch scripts are not kept)

- Raw capture: `PtyProcess.spawn([claude, "--settings",
  '{"tui":"default"}', "--resume", <id>], dimensions=(rows, cols))` in a
  `tempfile.mkdtemp` folder, with the transcript copied (`shutil.copy2`)
  into `~/.claude/projects/<transcripts.encode_project_dir(folder)>/`. Strip
  `CLAUDECODE`/`CLAUDE_CODE_*` from the env. Answer the trust prompt with
  Down, Enter. Type text, wait 1 s, then send Enter separately (an Enter in
  the same write counts as part of the paste). `setwinsize` to play
  resizes. Delete the project folder and scratch folder afterwards.
- Replay through the card: a fake worker whose `resize(r, c)` schedules the
  recorded chunks for that phase with QTimers, delivered strictly in order
  (Qt timers with equal delays fired out of order and produced a false
  repro once). Connect `agent.pty_output` to watch `REFLOW_BEGIN`/`END`
  and `len(view.screen.history.top)`.
- `tools/render_replay.py <dump>` replays a saved render dump.

## Comments

2026-12-27, Agent 4: fixed, by neither prototype. Claude 2.1.358 answers every
resize 530 to 560 ms later, and the tall size goes out at 600 ms, so Finding
2's race is now 40 to 70 ms away on any machine, long conversation or not. A
late answer erases one row per card row and the tall reprint one per tall row,
so `TerminalAgent._reprint_start` now counts the erases and drops nothing
before the real reprint. That covers Finding 1 too (its frame erased 19 rows)
and needs no wait for the answer and no restoring of old rows.

Measured through the real agent and card with a live claude, a 2.5 MB
transcript, sizes 67x90, 67x137, 20x90, and the child's output held back:

| code | output held back | rows of scrollback |
|---|---|---|
| before | 0 ms | 1480, 1392, 1529 |
| before | 80 ms | 1480, **0**, **22** |
| after | 80 ms | 1480, 1392, 1529 |
| after | 600 ms | 1480, 1392, 1529 |

Finding 3 (restart) has the same symptom and may be the same race, but that
was not reproduced or shown. Finding 4 is untouched.
