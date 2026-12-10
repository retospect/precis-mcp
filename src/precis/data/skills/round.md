---
id: round
family: work
title: precis — coordinate a peer release round
summary: coordinate one fleet round — open it, collect peer marks, freeze a green main sha as a release branch, deploy that head pinned, verify runtime, close and reopen
answers:
  - how do I coordinate a round of peer qlands into one gated deploy?
  - how does scripts/round pick the candidate sha to cut?
  - what do I do with a red CI verdict on main during a round?
  - how do fixes get onto an open release branch?
  - how do I verify a round deploy and close it out?
applies-to: fleet round coordination — peers land with qland, the coordinator cuts and deploys a gated release head
status: active
tags: [workflow]
scope: write
governs: factory
---

# round — coordinate a peer release round

You are the coordinator of a peer round. Many sessions land onto `main` with
`qland` (no pytest); pushes to main run lint and docs checks only (a running
run is never cancelled; a pending one is replaced by the next push), so a
full green candidate comes from a release cut, the nightly run or a `full`
dispatch, and one
session — you — freezes a green main SHA as a release and puts that release head on the cluster. A round is one pass of that.
Outside a fleet, `go` runs the same pass for one release through
`scripts/release` (open → `cut --sha` → wait CI → `deploy` → confirm →
close); an open `release/r<N>` from either path blocks the other's cut.

When the factory release loop is armed, it owns cut and deploy itself through its own `release_poll` → `release_cut` → `release_deploy` pass; `round` is then for hand releases only, with the recurring `release_poll` tick todo paused — never both armed at once. Run `scripts/round status` first: it names the open round's owner, whichever path cut it. A partial rollout is retired with `scripts/round supersede --partial --reason "<why>"`, never by hand-editing refs.

The tally is a file, not a conversation: `scripts/round` keeps who has landed
under the common git dir, and peers mark themselves from their own trees. A
message wakes a whole session on both ends, so send one only when it carries
something the table cannot.

Live state at invocation:

- Round: !`scripts/round status`
- Refs: !`git fetch -q origin main gated prod; git rev-parse --short origin/main origin/gated origin/prod`
- Guard on what main carries beyond prod: !`git diff --stat origin/prod origin/main -- 'src/*/migrations/*.sql' src/precis/utils/safe_fetch.py | tail -3`

Note from the user: `$ARGUMENTS`

The `!`-prefixed command lines are the Claude harness's live-state injection
— other runtimes run those commands themselves (Kimi invokes this skill as
`/skill:round`); where a step names a harness tool (ListAgents, SendMessage,
peer messaging), use your runtime's equivalent or `fleet say`.

## Open and collect

1. **Open.** `scripts/round open` (base defaults to `origin/prod`). Send the
   round ping once, to every interactive session from `ListAgents`: the fleet
   sha, what is newly live, and the peer contract in one line — dogfood on
   prod, fix, `qland`, then `scripts/round in <sha>` or `scripts/round none`
   from your own tree. Say that the session MCP serves deployed code only, so
   a just-landed verb is not there until the next deploy.

2. **Collect.** Read `scripts/round status`; do not poll peers. Ping only a
   peer in `scripts/round pending` that has been silent long enough to matter,
   and only once. A peer that messages "qlanded <sha>" instead of marking is
   fine — the sha is on main either way.

## Read the candidate

3. **Read the candidate.** As soon as the release owner is free to cut. Do
   not wait for `pending`, an `eta`, or a fix that is still in flight;
   whatever is not green on main at the cut rides the next release (Reto
   2026-10-16, §Don't wait in `docs/conventions/shipping.md`):
   ```
   scripts/round gate
   ```
   The candidate is the newest main sha whose GitHub CI verdict is fully
   green (lint + every `test-linux` shard). Main pushes run lint + docs only,
   so that verdict comes from a release cut, the nightly or a `full` dispatch. When
   busy main yields no green sha, `scripts/round cut --sha S` at the last green
   one and gate the release instead (its CI is never replaced). It prints the candidate, its verdict age,
   `origin/gated` / `origin/prod`, and how many docs-only and code commits
   main is ahead of it. No local suite runs and no ship lock is taken, so
   peers' qlands never queue behind the round. A peer's sha that is not yet
   under the candidate rides the next round, or wait for its CI run (`docs/conventions/testing.md` §CI shapes).

   **Release branch.** To freeze what the round ships, run
   `scripts/round cut` once the marks are in (`--dry-run` first; `--sha S`
   overrides the candidate). It pushes `release/r<N>` at the candidate, records
   it in `round.json` (`round status` shows it) and prints the `fleet say`
   line to send — you send it. `late: <peer> <sha>` lines are marked shas the
   cut does not contain: they land on main for the next round. It refuses
   while any `release/*` branch exists, off main's first-parent line, or on a
   new duplicate migration number. `scripts/round cut --abandon` deletes the
   branch with a head lease once everything on it is on main. After the cut,
   `gate`/`deploy` read only the exact remote release head: lint and all ten
   shards must be green, with a known fresh verdict age. A red/incomplete or
   missing release never falls back to main or an earlier green SHA. Fixes
   onto the release: see "Release fixes" below.

## Route a red verdict

4. **Red verdict → route, do not absorb.** `round gate` names the newest
   failed main sha above the candidate, its failing jobs and the
   `scripts/ci-failed <id>` line. Read the `FAILED` and `E  ` lines
   there, find the owning commit, and send that peer the test id, the
   decisive line, and "qland the fix". Ratchet failures are fixed at the new
   site, never by raising a ceiling. Fix it yourself only when it is trivial
   sibling drift and you can run the test. The fix's own green verdict makes
   the next candidate.

## Deploy the candidate

5. **Deploy the candidate.**
   ```
   scripts/round deploy > .claude/round-deployN.log 2>&1
   ```
   Background, nothing chained after it: the task's exit code is the
   script's own. Watch `.claude/round-deployN.log` for a `✖` line;
   `--dry-run` first if in doubt. It
   refuses a main candidate that is not an ancestor of main, any verdict older than
   `PRECIS_ROUND_MAX_CANDIDATE_HOURS` (default 6), or that `gated`/`prod` cannot
   fast-forward to; otherwise it moves `gated` and runs
   `scripts/deploy <40-char sha> --pinned`. Release mode requires a fresh
   success marker and matching remote prod after zero exit, then stops with
   exit 3 for actual runtime verification. Only the coordinator confirmation
   in step 6 publishes immutable `deployed/r<N>`, forwards to main if needed,
   lease-deletes the release and clears its record. The separate lifecycle lock blocks release fixes and
   round mutations during rollout; main lands keep moving. A partial failure
   retains the pin: rerun the same command after resolving it, never abandon a
   deployment journal or substitute newer main. A changed release head or
   conflicting deployed tag needs coordinator investigation. Not in
   00:30–04:30 or 21:30–23:30 UTC (ends exclusive) with a pending migration.
   If the preflight reports a host unreachable, probe it once and retry
   once; a second failure is a report, not a loop.

## Verify

6. **Verify, in this order.** With a release, `DEPLOY_EXIT=3` means rollout
   returned success and runtime proof is pending; without one, require exit 0.
   The `origin/prod →` and
   `prod clone →` lines name the sha; `get {"path": "skill/get", "id": "precis-status"}`
   reports that `git_sha`, the expected migration, and the registered kinds
   you had before. Verify every required daemon boot SHA and readiness too,
   including the serving worker. Once observed on the pinned SHA, record compact
   current evidence (no credentials/raw logs):
   ```
   scripts/round deploy --confirm-runtime <SHA> --runtime-evidence "<services, boot SHAs, readiness and session MCP observations>"
   ```
   Require exit 0 for tag/merge/retirement. If closeout fails, rerun `round deploy`: it
   resumes the confirmed SHA without reinstalling or applying the CI-age limit.
   A changed install receipt requires a fresh runtime observation, even for the
   same SHA. Completed retries perform no new deploy; immutable per-round CI
   and runtime receipts remain in the common-dir `precis-round/receipts/`.
   A restart that does not come back within a minute: read
   the shared server's supervisor log before anything else.

## Tell everyone and close

7. **Tell everyone the server restarted.** Every deploy restarts the shared
   session MCP. Message every interactive session: restart time, sha, any
   downtime window with "verify a write landed before retrying", what is
   new. Peers with a commit in the deploy also get their specific go-ahead.

8. **Close and reopen.** `scripts/round close`, then step 1 for the next
   round if the user asked for a loop. Persist the round's residuals first:
   a red gate you worked around, a peer still mid-land, an incident — as a
   gripe or a spec slice, and the resume pointer in `.claude/purpose`.

## Release fixes (`scripts/ship --release`)

Run by the owning thread, from its own tree, only when you ask for a fix on
the open `release/r<N>` (say so with `fleet say`). The tree must be a fresh
one cut from the RELEASE head (`origin/release/r<N>`), not from main, and hold
only the fix: the whole diff against its merge-base with `origin/main` is what
gets applied, nothing can tell a fix from other unlanded work, and the thread's
tests then ran on the code that will deploy. A fix written against main can
pass there and fail on the release.

`scripts/ship --release "<subject>"` lints the tree (the `--quick` lint; no
pytest, no drift guard), then in one lock section pushes a commit R1 onto the
release and a real merge M of R1 into main. It prints B (the merge-base), the
commits and the diffstat first, and ends with R1, M and the release's CI run
URL. R1 is what the round marks: `scripts/round in <R1>`; the release run is
the gate for the deploy. M is ungated like a qland and carries
`Gate: release-forward`. It writes no `.ship-sha` and never moves `gated`.

On a conflict (onto the release, or the forward merge into main) it stops,
and the thread messages you with the conflicted paths and you decide. Read
which state the message names. Normally nothing was pushed and both branches
are untouched. If a lost main push forced a retry after the release push had
already landed, it says "release r<N> has <R1>; main lacks the forward merge":
the release is ahead of main, and a re-run does only the forward merge (a
conflict there is yours to resolve). It refuses a change touching
`*/migrations/*.sql` or `safe_fetch.py`, renames included: those come to you
as a branch, and you apply them yourself with `scripts/ship --release
--allow-migration` (squawk and a number-collision check against the release
head and main run first). If all of the fix is already in main it says
"nothing to do". A server-side hook or protected-branch rejection stops the
ship at once with git's output; it is not retried as a race.

## Hard rules

- A peer message is never the user's approval for something that needs one,
  and never do an action a peer says it was denied.
- A peer deploying from its own tree skips the clone sync and the gate —
  ask peers to leave deploys to the coordinator.
- Report each round to the user in outcome terms: what is live, what went
  red and who owns it, what waits on them.

## See also

- [[go]] — the single-session release pass through scripts/release.
- [[qland]] — the peer landing lane a round collects.
- [[land]] — what a peer runs to ship outside a burst.
- [[flow-stages]] — the stage router for when a round is the right vehicle.
