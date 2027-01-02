# Shipping finished lanes

Every laned agent ends its finished work, once it has merged the newest
main and its reviewers have reviewed it ("Lane agents" below), with a commit whose message has a last line of just
`Task done`. AI Hive reads every lane, sees that commit
(`lanes.DONE_GREP`), puts a check mark on the lane chip, turns it green and
logs it. That is all it does. A flag never tells the integrator.

The flag is only the agent's word, so AI Hive checks it
(`lanes._done_issues`). Every `aihive-review` that runs to the end records
the reviewed commit's tree and base in the lane's own git folder
(`reviewers.write_receipt`). A flag whose files no finished review saw,
whose review ran against a base it never merged, or with uncommitted
changes under it shows `✓?` on a dashed chip, names the failed checks in
its tooltip, and holds Auto-ship. Ship finished lanes still offers it
(the user decides), and the request tells the integrator which flags
AI Hive could not verify.

The user decides when there is enough finished work for a pull request and
asks the integrator to ship it, in their own words or with Ship finished
lanes in the integrator's lane chip menu. That item types one request into
the integrator naming the flagged lanes, and only on the user's click. The
user can also give that ask ahead of time with Auto-ship in the same menu
(`app/auto_ship.py`): once every lane with work in it, or just the lanes
they picked, is flagged and stays so for 20 seconds, AI Hive types the same
request, saying it comes from auto-ship. With Ship in stages there
(`app/staged_ship.py`) it does so once per stage of an order the user
approved, naming that stage's lanes: ship all of those and no others, since
the next stage waits for every one of them to be on the base branch. A Hive Plan the user approved and
started (`app/widgets/plan_window.py`) gives the ask the same way once per
stage, naming that stage's lanes: ship those and no others, since the next
stage starts from them. The integrator starts only on one
of those asks, never on its own and never because a lane got flagged, and
does everything else in its own lane by the checklist below. An auto-ship
request may come while the user is away: follow the checklist through to
the merge the same way, and stop and tell the user only where it says so.

Lanes never bump the version or touch the CHANGELOG. The integrator does,
once per pull request.

AI Hive gives every workspace's integrator the same prompt
(`coordination.system_prompt_text`), and that prompt defers to this file
on the base branch. Everything AI Hive-specific lives here: the version
and CHANGELOG bump, the smoke suite, GitHub's tests as a merge condition and
step 10's update of the main checkout. None of it is built into the app: in
any other project tests run on the user's PC unless the user or that
project's own doc says otherwise. A project without this file gets the
prompt's default flow: test, pull request, a clean review, a
merge commit. It leaves that project's main checkout alone, because it is
the user's working copy and a pull could change files under their editor
or dev server.

## Reviewers

The user picks who reviews (`app/reviewers.py`): per workspace, one list
for the implementers (every lane agent) and one for the integrator, from
the Reviewers button beside the workspace's Lanes toggle; per card, from
its Reviewers tray button or its lane chip's menu. The integrator's card
edits the workspace's integrator list. An implementer's card gives that
agent a list of its own, until the user changes the implementers' list,
which goes to every implementer. The default everywhere is
GPT-6.2-Sol at high effort. A list can hold Codex and Claude reviewers,
each with its own model and effort, and every one of them reviews the
same changes.

Every review, lane or integrator, is one command run as a command of its
own: `aihive-review --base origin/main`. It runs the reviewers the user
picked for that agent right now, all at once, read-only, and prints each
one's findings. The user can change them while an agent works (a reviewer
out of usage, say), and the next run uses the new list. Never run a
reviewer's CLI yourself instead, and never pick your own reviewer. When
`aihive-review` says a reviewer did not finish, the review is not done:
tell the user, who can pick other reviewers, then run it again. When the
reason is a usage limit, AI Hive (with Resume on limit reset on) types
the same command back in once the limit resets: just run it. If
`aihive-review` is not found (an AI Hive from before reviewers were the
user's pick), run the review your own instructions name.

Reviews are pragmatic, whoever implements and whoever reviews. A finding
counts only when it affects real users in normal use. That bar and how a
lane or the integrator acts on findings are written once, as `REVIEW_BAR`
and `REVIEW_RULES` in `app/reviewers.py` (`coordination.REVIEW_RULES` is
the same text). Every prompt carries the rules, and `aihive-review` prints
them under each finished review, which counts for a card started before AI
Hive had them. There is no limit on rounds: another round happens only
because the last one found something worth fixing.

`aihive-review` tells every reviewer the same bar. It also hands over the
branch's commit messages, so write down there what you ignored and why: a
finding noted as ignored is not reported again. A reviewer that already
reviewed the work looks only at what changed since.

## Testing policy

- A lane agent commits each finished task on its lane branch and runs the
  tests for the area it changed (`-m <area>` here, the module in
  `tests/smoke/`, or `--quick`). It never
  needs the full suite. With the user's GitHub tests switch on
  (`app/github_tests.py`), its `aihive-review` runs `--quick` on GitHub
  instead, so here it runs only single tests (`-k`) while it works.
- For the integrator, GitHub runs the suite on the pull request, and the
  merge waits for it. On this PC it runs only what GitHub can't: the
  real-claude e2e test, and the clock-change test, part of which needs a
  time zone with daylight saving. Step 6 of the checklist says when it runs
  the full suite here as well.
- Every result counts only for the commit it ran on. Any change after it
  means a new review and new test runs.

Full suite: `.venv\Scripts\python.exe tests\smoke_test.py`

Why GitHub: on the user's PC the full suite takes 8 to 18 minutes and, when
the PC is busy, fails tests that pass alone (PRs #169, #170, #172, #177 and
#191). GitHub runs all but those two tests in 6 to 9 minutes, and the PC
stays free.

GitHub runs `--quick` on a clean Windows machine for every pull request to
main (`.github/workflows/tests.yml`) and shows the result on it. It has no
logged-in Claude, so the real-claude test always runs here. It can also run a branch that is on GitHub, or some areas of it:
`gh workflow run tests.yml --ref <branch> -f areas="lanes window"`. A test
that fails only there usually needs something a clean PC lacks, such as an
installed CLI: give the test a stand-in, don't skip it.

## Lane agents

Before it writes `Task done`, a lane agent brings in the newest main and
gets its own review. The lane prompt says so, and this section
is what it reads for this project. The agent that wrote the lane fits it
to what shipped and fixes its own findings best. Left to the integrator's
pull request, each fix costs another test run and another review, and
every other lane in the batch waits.

1. Commit the finished task on the lane branch, without the flag.
2. `git fetch origin` and `git merge origin/main`. A conflict keeps what
   both sides meant, never one side whole ("Resolving conflicts" below
   applies here too). If they can't both hold, stop and tell the user.
   Never rebase.
3. Run the area tests (Testing policy above). With GitHub tests on, skip
   this: step 4 runs them on GitHub.
4. Review everything the lane adds: `aihive-review --base origin/main`
   ("Reviewers" above).
   Run it exactly as written, as a command of its own. AI Hive
   pre-approves only this exact text. Anything added to it goes to Claude
   Code's auto-mode check, which blocks it as "Unsanctioned
   Communication": a chain after a commit or a test run with `&&` or `;`,
   a `cd` in front, or a `2>&1` or pipe behind. Long output is fine,
   Claude Code saves it to a file the agent can read.
   If every command a Codex reviewer runs fails with `setup refresh had
   errors`, the npm Codex CLI's sandbox setup hit a file an open Codex app
   session holds: tell the user, who can close that session or pick a
   Claude reviewer. If they fail with `failed to launch setup helper:
   1223`, Codex's sandbox needs its setup (again) for the login the review
   ran on, and nobody approved the Windows prompt. Again, because setting
   up another Codex login undoes it: `aihive-review` reports that review as
   not finished, names the login and prints what the user does. Pass that
   on as printed. A reply where a reviewer says it
   couldn't read the diff is not a clean review.
5. Act on the findings by the review rules in your lane instructions.
   They are written in one place, `coordination.REVIEW_RULES`, and
   nothing in this file changes them. Nothing worth fixing: go to step 6.
   Otherwise fix what is in one commit whose message names what you fixed
   and what you ignored and why, rerun the area tests and review again. If
   main moved meanwhile, merge it in again first.
6. Once the review is clean, flag the work with a commit whose last line
   is just `Task done`, `git commit --allow-empty` when nothing is left to
   commit. Name in its body each finding you ignored and why, so the
   integrator can carry it into the pull request. The flag counts as
   reviewed only when its files are exactly what the last finished
   review saw, so commit every fix before that review, never after it.

If a reviewer is missing or keeps failing, leave the flag off and tell the
user the work isn't reviewed, so they can pick other reviewers.

A Codex lane agent follows the same steps (`coordination.codex_lane_text`).
Codex's sandbox keeps `.git` read-only, so its git writes in the lane go
to Codex's approval step (its auto-reviewer when `approvals_reviewer` is
set, otherwise the user).

A Gemini lane agent follows the same steps too. agy
has no system-prompt flag, so its lane instructions
(`coordination.gemini_lane_text`) reach it as the `AGENTS.md` of a folder
of its own, `.aihive/gemini-rules/<agent uid>/`, which agy is launched
with through `--add-dir`. agy loads that file as rules on every turn. The
file is AI Hive's, outside the lane, and never committed.

A Grok lane agent follows the same steps. Its lane
instructions (`coordination.grok_lane_text`) reach grok as one `--rules`
argument, which grok appends to its own system prompt.

Lanes don't open pull requests of their own. Two lanes that each pass on
their own can still break each other, and with one pull request per lane,
the second would need main merged in, a new test run and a new review after
the first one lands. The integrator's branch does those merges in one
place and one test run and one review cover the result. That review is
still required: it is the only one that sees lanes that break each other,
the conflict resolutions between them and the version bump.

## Choosing a batch

The user picks what ships, and the lane chip colors say what each lane
will cost. Since every done lane merged main before its flag, a conflict
on a done lane is almost always with another lane. When the user asks
which lanes to ship, or names none and asks for advice, use this:

- Green, done and sharing no files with anything: cheap. Any number of
  them can go in one batch.
- Done with a yellow border, sharing files with another lane: if that
  lane is done too, ship both in the same batch, so the overlap is
  resolved once. If it is still in progress, ship the done one now. The
  other lane adapts when its agent merges main before its own flag, which
  is cheaper than the integrator fitting the two together.
- Red and done, a real conflict: ship it with the lane it conflicts with
  when that one is done too, in a batch of two or three, so a hard
  resolution doesn't hold up unrelated lanes. If the other lane isn't
  done, ship this one alone and let the other adapt.
- Amber, or anything without the flag: not ready, leave it out.

Three to five lanes is a good batch when some of them share files. A
batch of green lanes in separate areas can be larger.

## Checklist

0. If your own `integrate/` pull request is still open when the user asks
   for more, don't start a new one: merge the lanes they asked for into
   that branch (step 2), keep its one version bump, and carry on from
   step 4. Two open integration PRs would fight over the version and the
   CHANGELOG. A lane flagged while your PR is open waits for the user too.
1. `git fetch origin`. Ship the lanes the user named. If they named none,
   take every lane with finished work that main lacks, including work left
   over from earlier:
   ```
   git for-each-ref --format="%(refname:short)" refs/heads/hive/
   git log -1 --format=%H -i -E --grep="^[[:space:]]*task done[.!]?[[:space:]]*$" origin/main..<branch>
   ```
   Take each lane's newest flagged commit, not its head: commits after it
   are unfinished work.
2. In your own lane, branch from main: `git switch -c integrate/<yyyy-mm-dd>-<short-name> origin/main`.
   Merge the flagged commits oldest first, by commit time
   (`git log -1 --format=%ct <sha>`), each with
   `git -c merge.conflictStyle=zdiff3 merge --no-ff <sha>`. Oldest first
   lands the lane that finished first, as its own pull request would have,
   so the result doesn't depend on when the user asked. Order only matters
   among lanes that change the same files, and there is one exception:
   when one of them rewrites a shared file and another makes a small
   change to it, merge the rewrite first and fit the small change to it.
   Redoing a refactor around a small fix is where mistakes come from. Say
   in the pull request body whenever you change the order. Resolve a
   conflict by "Resolving conflicts" below. Never rebase, never squash,
   never force-push.
3. Bump `__version__` in `app/__init__.py` and add the matching `## x.y.z`
   section at the top of `CHANGELOG.md`, written for users, no em dash.
4. Commit, push with `git push -u origin <branch>` and open the pull
   request now, before the reviews, with
   `gh pr create --base main --head <branch>`. That starts the tests on
   GitHub, so they run while the reviewers read. Not as a draft, which
   can't be merged until it is marked ready. The body lists the lanes and
   commits it ships and every conflict you resolved, with what the
   resolution kept from each side. Steps 5 to 8 add the rest.
5. Review while GitHub tests. Run `/code-review` on the branch, and
   `aihive-review --base origin/main` ("Reviewers" above; the integrator
   has its own list) as a command of its own, as lane agents do (step 4 of
   "Lane agents"). Both are required here: `/code-review` comes on top of
   the reviewers the user picked and never replaces one. Act on the
   findings of both by the review rules in your integrator instructions
   (`coordination.REVIEW_RULES`, the same rules the lanes follow; nothing
   in this file changes them). Fix a round's findings in one commit, run
   the single tests that cover the fix (`-k`), push, which restarts the
   tests on GitHub, and run `aihive-review` again; `/code-review` runs
   once. If a reviewer is missing or fails, stop and tell the user, who can
   pick another. Never merge without a clean review from every reviewer.
6. Once the reviews are clean, run the tests GitHub can't, on the PR head:
   `.venv\Scripts\python.exe tests\smoke_test.py -k lifecycle_e2e -k reset_clock_zones`.
   Don't shorten their timeouts. The RESULT line must say 0 failed and
   0 skipped: a skipped real-claude test is not a pass, so find out why it
   was skipped or stop and tell the user. Run the FULL suite here instead
   (no `-k`) when one of these holds:
   - the pull request changes the terminal, or how agents start, run or
     stop (`app/pty_worker.py`, `app/process_worker.py`,
     `app/terminal_agent.py`, the terminal's drawing, the launch arguments
     in `app/providers.py`, closing and restoring);
   - it is a big release: a new major version, or one the user calls big;
   - the user asks for it.
7. Wait for GitHub's result on the PR head: `gh pr checks <number> --watch`.
   Right after a push it can say there are no checks yet, which is not a
   pass: ask again. When a test fails, read it
   (`gh run view <run id> --log-failed`). If it is clearly your change, fix
   it. Otherwise rerun it once, `gh run rerun <run id> --failed`. A pass
   then is a false alarm: name the test in the PR body. A test that fails
   again must be fixed before the merge, even when it fails on main too.
   The same goes for a test that fails in step 6: rerun it once, alone,
   then fix it. Never merge over a failing test on your own say-so.
8. A code change after the last clean review (a fix a test needed, a newer
   main merged in) is pushed and goes back to step 5: the review, step 6
   and GitHub's tests again. When all of it is done, complete the PR body
   with `gh pr edit`: each review finding and what you did about it,
   `Tested-commit: <full sha of the PR head>`, the `RESULT` line from
   step 6 with what it ran, and any false alarm.
9. Merge only when all of these hold for the PR head: the last review is
   clean and saw it, GitHub's tests passed on it, step 6 passed on it with
   the real-claude test not skipped, `gh pr view` says MERGEABLE, and
   `origin/main` has not moved since. If main moved, merge it in (a
   conflict follows "Resolving conflicts"), push and go back to step 5.
   These hold whether or not GitHub itself blocks the merge, and never use
   `--admin` to get past a block. Then:
   `gh pr merge <number> --merge --match-head-commit <head sha>`.
   If a permission check refuses the merge, stop and tell the user. Never
   retry it in another form to get past the check.
10. Bring the main checkout up to date so the user's AI Hive runs what
    merged: `git -C <main checkout> switch main` (only if it sits on a
    branch whose commits are all on main) and
    `git -C <main checkout> pull --ff-only`. Skip it and tell the user if
    the main checkout has uncommitted changes to tracked files or commits
    main lacks. Untracked files are no reason to skip: a fast-forward leaves
    them alone, and git refuses if one is in the way. Never edit files there.
11. Report in a few plain sentences: which lanes shipped, the version, the
    PR link, and anything you skipped or couldn't fix.

## Resolving conflicts

A red lane chip means a real merge of that lane's commits with another
lane, or with main, conflicts. The user does nothing special about it.
You resolve it while merging, the way a merge queue would: the lane that
merges later adapts to what landed before it.

1. Learn what each side meant before you touch a marker. zdiff3 puts the
   base version between the two sides. Take `<fork>` from
   `git merge-base HEAD <sha>` and read each side's commits on every
   conflicted path, `git log --format=%h%n%B <fork>..HEAD -- <path>` and
   the same for `<sha>`, and the lane's own change,
   `git diff <fork> <sha> -- <path>`.
2. Keep both behaviors. Never take one side whole (`-X ours`, `-X theirs`,
   `checkout --ours` or `--theirs`) unless the other side's change is
   already inside it.
3. Commit the merge with a `Conflicts:` section in its message: each path,
   the two lanes, and what the resolution keeps from each.
4. Test the resolution before the next merge. Run each smoke area whose
   `tests/smoke/<area>.py` either side changed, and the areas covering the
   conflicted files (`-m <area>`). GitHub runs the rest. Both lanes'
   regression checks passing on the merged tree is what shows neither
   side's behavior got lost. Fix a failure in a new commit before the next
   merge.
5. Some conflicts are product decisions, not merges: the two lanes change
   the same behavior in opposite directions, or no resolution passes both
   lanes' checks. Then `git merge --abort`, leave that lane out of the pull
   request (it stays flagged), ship the rest, and say in your report which
   lane, which file and what each side wants. Don't pick a winner.

## Setting up the integrator

- The integrator runs git through both of Claude Code's shells. Allow
  `Bash(git:*)` and `PowerShell(git:*)` in its permissions, or every git call
  waits for a click.
- Claude Code keeps its auto-memory per main checkout, so every lane of a
  repository, the integrator's included, shares one memory folder.
