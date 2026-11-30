# Shipping finished lanes

Every laned agent ends its finished work, once it has merged the newest
main and GPT-6.2-Sol has reviewed it ("Lane agents" below), with a commit whose message has a last line of just
`Task done`. AI Hive reads every lane, sees that commit
(`lanes.DONE_GREP`), puts a check mark on the lane chip, turns it green and
logs it. That is all it does. A flag never tells the integrator.

The user decides when there is enough finished work for a pull request and
asks the integrator to ship it, in their own words or with Ship finished
lanes in the integrator's lane chip menu. That item types one request into
the integrator naming the flagged lanes, and only on the user's click. The
integrator starts only then, never on its own and never because a lane got
flagged, and does everything else in its own lane by the checklist below.

Lanes never bump the version or touch the CHANGELOG or the README check
count. The integrator does, once per pull request.

AI Hive gives every workspace's integrator the same prompt
(`coordination.system_prompt_text`), and that prompt defers to this file
on the base branch. Everything AI Hive-specific lives here: the version
and CHANGELOG bump, the smoke suite, the README count and step 10's
update of the main checkout. A project without this file gets the
prompt's default flow: test, pull request, a clean GPT-6.2-Sol review, a
merge commit. It leaves that project's main checkout alone, because it is
the user's working copy and a pull could change files under their editor
or dev server.

How a Claude lane or the integrator acts on review findings is written once,
in `SOL_REVIEW_RULES` in `app/coordination.py`, and both prompts carry it.
An agent whose instructions lack those rules (a card started before AI Hive
had them) reads them from that file on main and follows them.

## Testing policy

- A lane agent commits each finished task on its lane branch and runs the
  tests for the area it changed (`-m <area>` here, the module in
  `tests/smoke/`, or `--quick`). It never
  needs the full suite.
- The integrator runs the full suite, e2e included, once per pull request,
  on the commit it pushes.
- After that run only the README count may change, with no rerun. Any
  other change means a new commit, a new full run and a new GPT-6.2-Sol
  review.

Test command: `.venv\Scripts\python.exe tests\smoke_test.py`

## Lane agents

Before it writes `Task done`, a lane agent brings in the newest main and
gets its own GPT-6.2-Sol review. The lane prompt says so, and this section
is what it reads for this project. The agent that wrote the lane fits it
to what shipped and fixes its own findings best. Left to the integrator's
pull request, each fix costs a full suite run and another review, and
every other lane in the batch waits.

1. Commit the finished task on the lane branch, without the flag.
2. `git fetch origin` and `git merge origin/main`. A conflict keeps what
   both sides meant, never one side whole ("Resolving conflicts" below
   applies here too). If they can't both hold, stop and tell the user.
   Never rebase.
3. Run the area tests (Testing policy above).
4. Review everything the lane adds:
   `codex review --base origin/main -c model=gpt-6.2-sol -c review_model=gpt-6.2-sol -c model_reasoning_effort=high -c sandbox_mode=read-only`.
   Run it exactly as written, as a command of its own. AI Hive
   pre-approves only this exact text. Anything added to it goes to Claude
   Code's auto-mode check, which blocks it as "Unsanctioned
   Communication": a chain after a commit or a test run with `&&` or `;`,
   a `cd` in front, or a `2>&1` or pipe behind. Long output is fine,
   Claude Code saves it to a file the agent can read.
   If every command Sol runs fails with `setup refresh had errors`, the
   npm Codex CLI's sandbox setup hit a file an open Codex app session
   holds. Run the same review with the Codex app's own binary,
   `%LOCALAPPDATA%\OpenAI\Codex\bin\<hash>\codex.exe`. No rule
   pre-approves that path, so expect a permission prompt for the user to
   answer. A reply where Sol
   says it couldn't read the diff is not a clean review.
   AI Hive older than 0.60.7 pre-approved the GPT-6-Luna command
   instead, and an agent keeps the allow rule it launched with. If this
   exact command is refused, never fall back to Luna or reword it: leave
   the flag off and ask the user to update AI Hive and restart your card.
5. Act on the findings by the review rules in your lane instructions.
   They are written in one place, `coordination.SOL_REVIEW_RULES`, and
   nothing in this file changes them. After each fix commit, rerun the
   area tests and review again. If main moved
   meanwhile, merge it in again first.
6. Once the review is clean, flag the work with a commit whose last line
   is just `Task done`, `git commit --allow-empty` when nothing is left to
   commit. Name in its body each finding you rejected and why, so the
   integrator can carry it into the pull request.

If Codex is missing or keeps failing, leave the flag off and tell the user
the work isn't reviewed.

A Codex lane agent follows the same steps with the review going the other
way. In step 4 it runs Claude Opus 5.5 at high effort, read-only, exactly
the command its lane instructions give (`coordination.opus_review_command`),
whatever this section says about Codex, and in steps 5 and 6 it acts on
Opus's findings as its lane instructions say, not by the Sol review rules:
`claude -p '<review prompt>' --model claude-opus-5-5 --effort high --setting-sources= --tools 'Read,Grep,Glob,Bash' --strict-mcp-config --permission-mode dontAsk --no-session-persistence --allowedTools '<read and git-read tools>'`.
Its `Task done` commit carries the line `Reviewed by Claude Opus 5.5`.
Codex's sandbox keeps `.git` read-only, so its git writes in the lane go
to Codex's approval step (its auto-reviewer when `approvals_reviewer` is
set, otherwise the user).
If `claude` is missing or keeps failing, it leaves the flag off and tells
the user the work isn't reviewed.

A Gemini lane agent follows the Codex lane's steps, reviewer and commit
line exactly. Claude Opus 5.5 reviews its work, never Gemini itself. agy
has no system-prompt flag, so its lane instructions
(`coordination.gemini_lane_text`) reach it as the `AGENTS.md` of a folder
of its own, `.aihive/gemini-rules/<agent uid>/`, which agy is launched
with through `--add-dir`. agy loads that file as rules on every turn. The
file is AI Hive's, outside the lane, and never committed.

A Grok lane agent follows the Codex lane's steps, reviewer and commit line
exactly too. Claude Opus 5.5 reviews its work, never Grok itself. Its lane
instructions (`coordination.grok_lane_text`) reach grok as one `--rules`
argument, which grok appends to its own system prompt.

Lanes don't open pull requests of their own. Two lanes that each pass on
their own can still break each other, and with one pull request per lane,
the second would need main merged in, a new full run and a new review after
the first one lands. The integrator's branch does those merges in one
place and one full run and one review cover the result. That review is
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
4. Run `/code-review` on the branch and fix what it finds. Commit.
5. Run the FULL suite, including the real-claude e2e test, on that commit.
   Don't shorten its timeouts. A failing check is never acceptable on your
   say-so: fix it, or run it on `origin/main` and, if it fails there too,
   say so in the PR body.
6. Set the README check count from the suite's RESULT line and commit it.
7. Push with `git push -u origin <branch>` and open the pull request with
   `gh pr create --base main --head <branch>`. The body lists the lanes and
   commits it ships, every conflict you resolved and what the resolution
   kept from each side, `Tested-commit: <full sha the suite ran on>` and
   the suite's `RESULT` line.
8. Get the review from GPT-6.2-Sol at high effort:
   `codex review --base origin/main -c model=gpt-6.2-sol -c review_model=gpt-6.2-sol -c model_reasoning_effort=high -c sandbox_mode=read-only`.
   Run it as a command of its own, as lane agents do (step 4 of "Lane
   agents"): chained after a push or the suite, it gets blocked.
   Act on the findings by the review rules in your integrator
   instructions (`coordination.SOL_REVIEW_RULES`, the same rules the lanes
   follow; nothing in this file changes them). After each fix commit,
   rerun the suite, push, update the PR body (each finding and what you
   did about it) and run the review again.
   If Codex is missing or fails, stop and tell the user. Never merge
   without a clean review.
   When the ship request marks a lane "(written by a Codex agent)",
   "(written by a Gemini agent)" or "(written by a Grok agent)", or a lane's `Task done` commit carries `Reviewed by Claude Opus 5.5`, also
   get a review from Claude Opus 5.5 at high effort, as its own command:
   `claude -p 'Review every change this branch adds since origin/main (git diff origin/main...HEAD) for correctness bugs, at high effort. Change nothing. For each finding give the file and line, a severity (important, nit or pre_existing) and a concrete failure scenario. End with the line NO FINDINGS when there is nothing to fix.' --model claude-opus-5-5 --effort high --setting-sources= --tools 'Read,Grep,Glob,Bash' --strict-mcp-config --permission-mode dontAsk --no-session-persistence --allowedTools 'Read,Grep,Glob,Bash(git diff:*),Bash(git log:*),Bash(git show:*),Bash(git status:*)'`.
   Its findings go by the same review rules as Sol's. Merge only when
   both reviews are clean.
9. Merge only when all of these hold: the last Sol review (and, for a
   batch with a Codex, Gemini or Grok lane, the last Opus review) is clean, the
   suite passed on the PR head (or the head adds only README.md on top of
   the tested commit), `gh pr view` says MERGEABLE, and `origin/main` has
   not moved since you tested. If main moved, merge it in (a conflict
   follows "Resolving conflicts") and go back to step 5. Then:
   `gh pr merge <number> --merge --match-head-commit <head sha>`.
   If a permission check refuses the merge, stop and tell the user. Never
   retry it in another form to get past the check.
10. Bring the main checkout up to date so the user's AI Hive runs what
    merged: `git -C <main checkout> switch main` (only if it sits on a
    branch whose commits are all on main) and
    `git -C <main checkout> pull --ff-only`. Skip it and tell the user if
    the main checkout has uncommitted changes or commits main lacks. Never
    edit files there.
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
   conflicted files (`-m <area>`, or `--quick` when unsure). Both lanes'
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
