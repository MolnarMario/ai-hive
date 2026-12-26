# Feedback on PC and AI Hive performance

Review of `PC-and-AI-Hive-performance.md` from 26 December 2026, checked against AI Hive `1a7e789` and Git for Windows 2.56.0.windows.4.

**Restore Defender coverage for the project folder.** Then change AI Hive in two steps. Limit event-driven polls to the affected repository and cache repeated comparisons between commits. Both reduce work while keeping the 15-second check for edits made outside AI Hive. Test the Git launcher separately after those changes.

## What the numbers support

The report attributes about 170 of 310 process starts in 25 seconds to Hive's Git checks and helpers. That makes polling worth investigating. Process counts alone tell us little about CPU time. The reported idle CPU drop from 16% to 5% followed several changes together, so we can't credit any one change or predict the savings from a Git optimization.

I counted calls through `lanes.RUNNER` in a temporary Git repository with one linked worktree and a local `main`. I called [`lane_snap`](../app/lanes.py) twice per state with the same cache. The middle column is the measured second read. The last column estimates the effect of caching only the counts and path lists in suggestion 1.2.

| Lane state | Git calls measured | Projected calls |
|---|---:|---:|
| At the base, no own commits | 5 | 4 |
| Ahead only | 5 | 3 |
| Ahead and behind | 6 | 3 |
| Ahead and behind, with a newer commit after the done flag | 7 | 4 |
| Merged into the base and now behind | 7 | 5 |

The repeated read of a diverged lane ran `rev-parse`, `for-each-ref`, `status`, `rev-list` and two diffs. Caching the last three would halve the calls. The first read took eight calls. Adding an untracked file left the count at six and the next read reported the file. Preserve that behavior. These counts exclude Windows helper processes, comparisons between lanes and background fetches.

## Recommended implementation order

1. **Scope turn-end polls by repository (1.4).** [`LaneService`](../app/lane_service.py) already groups lanes by repo. Collect all repo keys during the 1.5-second delay so two agents finishing together both get a refresh. Keep the full group list for cleanup or an unrelated repo could lose its snapshot. Limit both the worker launch and the retry in `_on_polled` to the requested keys. Today a busy repo's retry calls `self.poll()`, which can start work again in other repos. Scope fetch callbacks too. Keep periodic polls and explicit full refreshes available.

2. **Cache successful comparisons (1.2).** Use the resolved base and head IDs in the cache key, in `rev-list` and in both directions of the Git diff. Keep checkout identity, base resolution and `status` live. Bound the cache even in a single-lane repo. Distinguish a failed diff from a successful empty result before caching. The current path helpers return `[]` for both. Retry failures on the next poll.

3. **Reuse base IDs selectively (1.3).** Pass the resolved ID to `_done_paths` when the flag is older than HEAD. A flag at HEAD already reuses the committed paths. For `_landed_commit`, check both inputs first. `_in_base` can accept work on local `main` even when `origin/main` hasn't moved. Include both relevant tips in the cache key or skip caching that case. Keep reading the branch reflog for now. A commit followed by a reset can change which work belongs to the lane while leaving HEAD unchanged.

4. **Benchmark direct Git separately (1.1).** The three reported rounds average 543 ms via the launcher and 329 ms directly, about 39% less elapsed time for `rev-parse HEAD`. The [Git for Windows wrapper](https://gitforwindows.org/git-wrapper.html) sets up `HOME` and `PATH`, so even a successful read could see different configuration. Compare output and exit codes for the actual poll commands. Restrict any trial to verified local reads from the same Git installation. Keep ordinary Git for writes, fetches and fallback.

5. **Keep the 15-second timer (1.5).** At 30 seconds, one missed update can put 60 seconds between successful writes. [The hooks](../app/session_hook.py) stop trusting `lanes.json` after 45 seconds, affecting overlap warnings and the reminder to commit. Reconsider only if idle polling still costs enough to justify the extra delay. Never refresh the timestamp without a fresh snapshot.

Keep `--no-optional-locks`. Defer enabling [Git's filesystem monitor](https://git-scm.com/docs/git-fsmonitor--daemon) by default. It runs per working directory. Test Windows worktree removal before treating open handles as a confirmed problem.

## Agent and PC settings

- **Undo the broad Defender exclusion** for `Downloads\AI Projects` in Windows Security under Virus & threat protection → Manage settings → Exclusions. It covers newly fetched code and dependencies across projects. Avoid process exclusions too. [Microsoft explains the loss of protection](https://learn.microsoft.com/en-us/defender-endpoint/defender-endpoint-exclusions-common-mistakes) and provides a [performance analyzer](https://learn.microsoft.com/en-us/defender-endpoint/tune-performance-defender-antivirus) to identify expensive scans.
- **Batch phone steps** and reuse a screen dump until the screen changes. Stagger browser and device tests when they compete for resources. Compare total time to finish the same work. Retire lanes once their work has landed and local edits are accounted for.
- **Keep the other changes optional.** Leave project folders out of Windows Search if losing indexed results is acceptable. Disable unused startup apps and close Task Manager between measurements. With SupportAssist removed, schedule periodic Dell update checks. Leave Windows AI features alone unless memory pressure is measurable. Investigate sustained interrupt load at idle separately from short bursts during tests.

## How to verify a change

Repeat the same idle and active workloads for several minutes each with Defender enabled, fixed repo and lane counts, and the same sequence of turns. Record Git calls per repo, process starts, CPU time, median and 95th-percentile poll duration, and the longest gap between successful index writes.

Extend [the lane smoke tests](../tests/smoke/lanes.py) with a moved local base while the remote stays fixed, a new head, a dirty file, a failed diff followed by success, and simultaneous turn endings while a poll is running. Require zero extra Git calls in an unrelated repo from a targeted refresh, unchanged overlap and shipping decisions, and a fresh read for Auto-ship after its wait.
