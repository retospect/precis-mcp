# Shipping — the four ship paths in detail

Failed commands must show the original error, command and exit code (or timeout
duration), with URL credentials removed; best-effort failures still warn.
Use `scripts/lib/git_network.py::run_git` for network git calls: transient pushes
retry briefly after reconciling the remote ref, retaining the original lease.
On an unexplained push failure, check githubstatus.com first. A converged
release whose `prod` publication failed can use `scripts/round deploy
--finish-pointer` to recover from its receipt without another rollout; runtime
confirmation remains required.

CLAUDE.md carries the short form of the ship path and the hard rules;
this file is the mechanics. The skills (`/land`, `/go`, `/qland`, `/qgo`,
`/round`) carry the step-by-step.

When specced work ships and its spec section retires, append a shipping
comment to each associated gripe naming the landed **main commit SHA**,
instead of a path or handle that is about to go away; the coordinator
adds this after landing if a task branch is handed off. Preserve earlier
comments as history. Audit stale citations with
`scripts/gripe-dangling-backlog --comments comments.jsonl` from the checkout
being checked: enumerate every page of session MCP
`search {"t": "gripe", "status": "*", "page_size": 100, "page": "<N>"}`, then read each
`get {"path": "gripe/get", "id": "<ID>", "view": "comments"}` and save its full text as a JSONL
record `{"id":"gr123","text":"<response text>"}`. The advisory report includes
closed gripes and historical citations even after a SHA follow-up; a subset
snapshot checks only that subset. Production reads use only those session
MCP verbs; the checker itself reads local files and never repoints comments.

**Name the gripes a commit fixes** in one of two places, and only there:
a parenthesised id list ending the subject (`fix(x): y (gr123)`) or a
`Fixes: gr123` trailer line in the body (`Fixes: gr1, gr2` also works).
Any other mention (`blocks gr…`, `related gr…`, `per gr… c6`) is context
and gets nothing. A commit that *touches* a gripe without finishing it
uses the partial form `refs grN` inside the same trailing list
(`fix(x): y (gr1, refs gr2)`, gr547015): land-notify posts a
`landed (partial): <sha>` comment with no `resolved:` and no STATUS
write, so nothing auto-closes. `part grN` spells the same partial. A
plain `grN` whose gripe-fix build is still in flight (an open factory
build) is never resolved at a land (gr686283): the factory lander posts
the partial comment, and `scripts/lib/land_notify.py` skips it, reading
`precis gripes --fix-open --ids` first and resolving as before if that
read fails. A gripe that must *never* auto-close carries the
`hold:no-autoclose` tag (a plain tag, applied with
`create {"path": "gripe/tag", "id": "<N>", "add": ["hold:no-autoclose"]}`) — even if a commit
names it plainly, gripe-validate skips it and posts a `shipped in r<N>`
note instead of `STATUS:done`.

**Declare coupled commits when a change must ship whole or not at all**
(gr687874, Reto 2026-11-15: "commit A requires B" is a release-cutting
restriction). Add a trailer to the commit message. Ship carries it
through the squash on every path: verbatim with the resolved message
(gr517803), and from the branch's commits when `-m` or the factory lander
supplies the subject (`land_slice` always passes one; ship's branch-trailer
carriage includes `Change-Set:` and `Requires:` next to `Co-Authored-By:` and
`Claude-Session:`). `scripts/release` reads the trailers on main's
first-parent line at cut time:

- `Change-Set: <id> [<n>]` — every commit carrying the same one-token
  `<id>` is one set of `<n>` members (n defaults to 2; write the count for
  a bigger set). Every member carries the trailer — that is the explicit
  membership. A release keeps landed members together. A set with fewer
  than n members on main is *incomplete*. Members origin/prod already
  holds count as shipped.
- `Requires: <sha>` — the commit requires commit `<sha>` (7-40 hex, a
  commit reachable from origin/main — the landed sha, not a pre-squash
  builder sha). A release carries both or neither; a `<sha>` already on
  origin/prod satisfies the pairing. A value that names no commit on
  origin/main (a `td`/`gr` handle, a squashed-away builder commit, a
  sibling that never landed) cannot be honoured: the cut names it in a
  `warning: … not enforced` line on stderr and goes out anyway.

The cut, not the land, is constrained — and the check runs only where a
cut is selected, so re-running `scripts/release` still resumes, deploys
or reports a release already recorded at its base when the newer tip
straddles a pairing. A pinned cut that would split a landed set
(Requires is checked in both directions — a cut at B with A above it, A
requiring B, holds) refuses with a `holding: ` line: a classified wait,
attempt-free, and the next cut re-targets to origin/main's tip where the
set ships whole. An incomplete set moves the cut below its oldest landed
member for an older hand-pinned cut when there is earlier work to ship.
Tip cuts and factory cuts hold for completion. The hold expires 24 hours
after the oldest unshipped member's committer timestamp. If a cut includes
an expired incomplete set, release warns on stderr with the set ID and
the number of missing siblings. A factory pass needs a
release containing its requested SHA. A pending cut whose branch is not
yet on origin reconciles at its recorded base after the same check; a
base that would split a set holds until the pending record is abandoned.
A pending cut whose branch origin already holds at its base (the push
landed, the record was never finalized) is finalized without the check:
nothing new is published, and a counterpart landed since rides the next
cut. Release passes `--require-pushed` there, so a branch deleted before
round reads it is never re-pushed unchecked (a `holding: ` wait; the next
run checks it like any unpushed pending cut). Unreadable history also
holds.

The check reads one origin/main snapshot, and only that snapshot may
authorize the push: `scripts/release` passes it to `scripts/round cut
--main-at <sha>`, which pushes and records nothing when its own refresh of
main differs (`origin/main moved since the pairing check`). A fresh cut
then re-checks on a new fetch and retries (an unrelated land costs one
retry; a counterpart that would now be split holds; main still moving
after the retry cap holds too). A pending reconcile or a red re-cut holds
with a `holding: ` line instead, and the next pass re-checks. A failed
fetch of main under `--main-at` is a `holding: ` wait too.

After a landing, `scripts/ship` comments `landed <sha> on main` on each
gripe the landed commit fixes. On a deploy, `scripts/release` comments
`deployed r<N> (<sha>); runtime confirmation pending` on each gripe fixed by
a commit in the old-prod..release range, when `round deploy` exits 3
(rollout done, runtime pending): the release owner's path. Runtime
confirmation (`scripts/round deploy --confirm-runtime`) posts nothing.
These are comments, not closes; a gripe closes with a `resolved:` comment
after the deploy is verified.

Both go through `scripts/gripe-note`: one prod call (`scripts/prod-precis
gripes --note`), writing as the host's prod DSN role (`agent_rw`), with no
repeat of a comment the gripe already has. It is best-effort: it runs
after the push or rollout, its prod call stops at 25 s (release waits at
most 30 s), and an outage, refusal or timeout prints one `gripe-note:` line
and exits 0. It never fails the ship or the deploy. Off switch:
`PRECIS_GRIPE_NOTE=0`. A host without the prod DSN skips. `prod-precis`
refuses writes from a tree behind `origin/prod`, so a stale tree prints a
failed post and posts nothing.

The handles ending the squash subject also move status (gr541800/gr543584
ladder: triaged → fixing → auto_verify|user_verify → done). After the gripe-note comment,
`scripts/ship` runs `scripts/lib/land_notify.py`: each `grN` in the
trailing `(grN, tdM)` list gets `resolved: <sha> (main, release pending)`
+ `STATUS:auto_verify` (`PRECIS_VERIFY_KIND=user` → `STATUS:user_verify`;
each `refs grN` (the partial form, above) gets only a `landed (partial):
<sha>` comment — no `resolved:`, no STATUS write;
each `tdM` gets `landed: <sha>` + `STATUS:done`.
Same best-effort contract, one `land-notify` line, forwarded to the quiet
epilogue next to `SHIP_STATUS`; off switch
`PRECIS_LAND_NOTIFY=0`. A faulting prod call retries once at double the
timeout; every handle's calls are journaled to
`scratch/land-notify-pending/<sha9>-<handle>.json` before they run and
deleted once posted, so a failed (or killed) notify leaves the unsent
calls replayable — `scripts/ship --replay-notes` drains the dir
(gr543833). Notes are idempotent: a read-only `precis gripes
--comments-naming <sha9> --ids …` runs before any write, and a handle whose
note for that sha is already on the record is left `already noted,
unchanged`; if that read fails nothing posts (the notes stay journaled), so
rerunning `land_notify.py --sha … --subject …` or a replay never doubles a
note. `--dry-run` runs the same reads and prints what would move. A failed
call's line shows the `[error:…]` cause, not the `next:` hint
(gr8888574). The land emits `SHIP_STATUS: shipped` before these notifies,
so a dead notify cannot take the status token with it; the notify call
itself is alarm-bounded (`PRECIS_LAND_NOTIFY_BUDGET`, 600 s). Ship owns
this close — after a land, check the
ref's state, not the log, and never post a second `landed:` comment or
`STATUS:done` by hand (gr542762). After each rollout `scripts/release` runs
`scripts/gripe-validate`, which flips every auto-verify gripe whose resolved
sha is an ancestor of `origin/prod` to `done` — except a gripe tagged
`hold:no-autoclose`, which stays and gets a `shipped in r<N>` note per
release instead — keeps one ask-user todo
for `user_verify` gripes, and closes `needs_spec` gripes a prod spec
names (`--dry-run` lists them;
it is safe to run on a schedule; off switch `PRECIS_GRIPE_VALIDATE=0`).

Write the commit message to a file and `git commit -F <file>` — never
`git commit -m "$(cat <<'EOF' …)"`. A commit wrapped in a heredoc or
`$(…)` substitution is a shape the worktree guard cannot statically
parse, so it dies at parse time with a bare syntax error that names no
fix (`scripts/hooks/guard-commit-on-main.py` refuses it earlier, naming
this fix — gr514943), and the recipe's quoting breaks on apostrophes,
backticks and `$` in the message anyway (gr513763, gr514743). The
scratch file goes under `scratch/` — e.g. `scratch/msg-1.txt` — the
named gitignored scratch dir, so the message file can never be
committed and never trips ship's dirty-tree refusal (gr515326,
gr515092, gr515823; `.claude/` is the other gitignored session-state
dir). A plain
literal `-m "subject"` plus a second `-m` for the body stays fine when
the text carries no shell-active characters.

`git commit` records the **index**, not the worktree: after a
`git reset --soft` — and any regenerate-then-commit flow — the index can
still hold stale pre-regen blobs, and the commit silently ships them
instead of the current files (gr515222). Re-stage after regenerating
(`git add -A`) and verify what actually landed with
`git show HEAD:<path>` before pushing on.

## Red main, and "did it land"

`check.yml` runs the slim lane (lint + the docs lane for docs-only diffs;
gr495187) on every push to main, so a lint-red main's failures usually
already sit on GitHub — a pytest red surfaces on the release gate or the
nightly instead. Run `scripts/main-ci-status` first (run id, failing
jobs, UNCLAIMED or not), then `scripts/ci-failed <id>` (the signal-line
digest of `gh run view <id> --log-failed`); read the
whole summary line ("1 failed, 2 errors" is three problems). A full local
gate validates, never diagnoses. Claim the fix in `.claude/purpose`, fix every
named cause in one branch, un-red with `--remote`; it skips the local ruff
autofix, so run `ruff check` and `ruff format --check` before pushing.

Squash-landing mints a new sha, so ancestry checks lie for the commits you
wrote: `git merge-base --is-ancestor <sha> origin/main` is permanently false
for them, and `rev-list main..branch` / 3-dot `git diff` over-report. The
branch NAME is different: ship resets it onto the squash commit before the
push, so a landed branch is an ancestor of main and plain
`git branch --merged main` lists it (dirty tree or lost CAS race included).
A branch not listed there holds unlanded work.
Feature landed? `git cat-file -e origin/main:<path the commit added>`.
Branch holds unmerged work? `git log --cherry-pick --right-only --no-merges
--oneline main...<branch>`; non-zero is a candidate (a multi-commit branch
squashed to one commit still shows), confirm against files on main. For a
superseded stale branch, `git diff --stat origin/main <branch> -- <files it
touched>` showing main newer on every file is proof. Bulk triage: one
worker per branch; merge the unsuperseded with `git merge -X ours`; the
branch's tree cannot be entered from another session.

`scripts/ship` squashes with `git commit-tree` plumbing and CAS-pushes
(`git push origin <new>:main`) because all worktrees share one `.git/index`;
a hand-rolled `merge --squash` from two sessions co-mingles staged files.
The squash commit is the branch's own: `reset --soft` onto it just before the
push, so the branch tip is the landed sha. While ship runs the tree is not
yours: on a clean tree it then `reset --hard`s the branch to shipped main,
destroying edits made meanwhile; on a dirty tree it leaves them and the
branch stays on the landed sha. The squash re-mints author and
trailers under the shipper's identity, so a builder commit's own author is
not gated — a Devin-authored commit carrying the required
Co-Authored-By/session trailer is accepted (Reto, gr514432).

## /land — gate on GitHub (harness only)

`scripts/ship --remote`: refuse uncommitted edits outside `.claude/`
(named; never committed or reset for you, gr489288) → sync main → push `ci/<branch>` → wait
for the check.yml gate (shape and duration: `docs/conventions/testing.md`
§CI shapes; run ship in background, output to a log) → atomic CAS
squash-merge to `main`. A full-gate ship lands an exactly-tested tree, or
says it did not and pins nothing.

Wait on any CI gate — a ship or release log, or a check.yml run id —
with `scripts/ship-wait <log|run-id>` in the background: one until-loop
that exits on green, red or cancelled, prints the verdict plus the first
failure line, and exits nonzero on red or cancelled. It is the only way
to wait on a gate (gr515152): no polling subagents, no log-tail loops in
the main loop.

Wait on a backgrounded `scripts/ship` run itself with `scripts/ship
--await [--timeout S]` from the same worktree: the run that owns the
per-worktree ship lock records its pid/log/verdict in a per-worktree
state file, so no log arg is needed — a sibling ship refused by that
lock never touches the record (gr541681, gr564499).
It exits with the run's own code after printing `SHIP_STATUS` and the
first `✖` block; `124` + the log path on timeout (default 1200 s), `2`
when no ship is recorded (gr541681).

Under the release train (Reto 2026-10-23) `--remote` is the HARNESS lane:
required when the diff touches the landing harness, refused otherwise
("`--remote` is for harness diffs … Re-run scripts/ship --quick").
Harness-lane membership has ONE canonical list — the `HARNESS_DIFF` case
in `scripts/ship` (`scripts/ship`, `scripts/test`, `scripts/lib/*`,
`.github/*`; NOT the whole `scripts/` dir — `scripts/release`,
`scripts/deploy` and friends are not harness). `uv.lock`,
`pyproject.toml`, migrations and schema are not harness — they qland like
everything else.

A red remote gate still lands when the red is carried (gr739541, Reto
2026-11-20): main collects red tests between releases, because the quick
lane runs no pytest, and the harness gate runs on main + diff.
`scripts/lib/red_carried.py` compares the gate's failing ids with the
check run closest behind the gate's base that has a test verdict (a
release cut, a nightly, a landed gate; never a main push). The land goes
ahead only if all of this holds:

- nothing but test shards failed, each with its junit from the current
  attempt, and no failing test crashed its worker (that ends the shard
  early);
- the rest of the suite has a verdict on this tree: the red is in the soak
  legs (gate-fast was green, the soak ran everything), or the diff touches
  a FULL trigger of `scripts/impacted-tests` (gate-fast ran everything);
- no failing id sits in a file the diff changes, and the diff does not
  change `scripts/lib/red_carried.py` or `scripts/ci-failed-first`;
- every failing id is red in the reference run too, and that run is at
  most 50 commits behind the base.

The land then carries `Gate: red-carried <ids>; base run <id>`, prints a
warning and writes no deploy pin. Any other red, and any evidence gh
cannot read, stays a refusal; the refusal line starts `red-carried: no —`
and names the reason.

A red gate-fast on a selected (non-FULL) gate is refused by default:
check.yml runs the soak only after a green gate-fast, so the test files
outside gate-fast's selection have no verdict on that tree.
`PRECIS_RED_CARRIED_SOAKLESS=1` accepts gate-fast's selection as the
verdict for one ship.

Switches: `PRECIS_RED_CARRIED=0` turns the rule off;
`PRECIS_RED_CARRIED_MAX` (25) caps the carried ids;
`PRECIS_RED_CARRIED_MAX_BEHIND` (50) bounds how far back the reference run
may be; `PRECIS_RED_CARRIED_WAIT_MIN` (30) bounds the wait for a reference
run still in flight.

When the operator explicitly assigns gating/release to another toolchain,
`PRECIS_QLAND_EXTERNAL_GATE=1 scripts/ship --quick` acknowledges that ownership
for one invocation and admits a harness diff to qland. Normal quick-lane lint,
secret scan and fast guards still run. This does not run a remote gate, mint
a gate warrant or deploy; it does not claim an external gate has already
passed. Without that acknowledgement the default harness refusal remains.

The repo-wide ship lock is narrow: held only for the seconds of fetch →
squash → CAS push → local-main ff, never across sync, lint, a gate or the CI
wait. If main moves meanwhile, a tree that adds a migration or touches
`safe_fetch.py` re-syncs and re-runs CI once; any other tree, or that one
after its retry, lands by an in-lock forward merge of main instead, prints
"not a deploy warrant", writes no `.ship-sha` and moves no `gated` ref, and
the squash carries a `Gate: forward-merged over N commits` trailer
(`--quick` forward-merges the same way when main moved, with a
`Gate: lint only` trailer, or `Gate: none` under `PRECIS_QLAND_LINT=0`).
Squawk on new migration SQL stays host-side. `--remote --impacted` = opt-in
local impacted pre-gate first; bare `--impacted` = legacy local-only gate.

## Sync, and agent branches

Every ship path except `--release` syncs Git Town style: squash the branch to
one commit on its merge-base, then `git rebase origin/main`. A conflict stops
mid-rebase: resolve, `git add -A`, then `GIT_EDITOR=true git rebase
--continue`, re-run ship (ship refuses to start while a rebase is in
progress). The `GIT_EDITOR=true` accepts the existing message — a bare
`--continue` can spawn an editor and hang a non-tty shell (gr514728). In a fleet wave the
resolution itself belongs to a coder sub-agent or the builder's own tree —
never a desk or coordinator main loop (the `gripe-fleet` skill's standing
rules). The in-lock forward merge
above stays a merge; the squash and the branch reset absorb it.

A hand `git rebase origin/main` with uncommitted edits refuses outright
("You have unstaged changes"), and the obvious stash/rebase/pop round-trip
is worse than refused: the stash stack is shared across the primary
checkout and every worktree, so `guard-git-stash.py` denies a bare
`git stash` and any `git stash pop` — a pop can apply a *sibling*
session's entry (gr513770). The cheap path is **commit the slice first,
then rebase** — ship squashes the branch to one commit anyway, so a WIP
commit costs nothing. Two narrower options: `git rebase --autostash
origin/main` works only with a clean index — `guard-autostash-staged.py`
refuses it staged because the pop restores the staged changes unstaged
and the next `git commit` silently takes part of the diff (gr514868) — or
a tagged `git stash push -u -m "<tag>"` restored with `git stash apply`,
never `pop`.

Hand-run sync has three wrong-base traps:

- **Sync fetches are `git fetch origin`, never `git fetch origin
  main`.** The single-branch form fills `FETCH_HEAD` and updates
  `origin/main` only when `remote.origin.fetch` maps the branch (a
  stock clone's does); under a narrower refspec the tracking ref
  silently stays stale and the next `git rebase origin/main` works off
  the old tip. `git fetch origin` refreshes every tracking ref and is
  the habit (gr515809).
- **Part of the branch already landed squashed? Don't replay it.** A
  plain `git rebase origin/main` replays the landed commits too, and
  they conflict against their own squash. Replay only the unlanded
  tail: `git rebase --onto origin/main <sha of the last landed
  commit>`. When the branch's content all landed, skip the rebase and
  `git reset --hard origin/main` (gr515474).
- **A fresh tree taking over an existing branch resets, never
  rebases.** `git rebase <branch>` from a tree cut at `origin/main`
  replays every upstream commit the branch is missing — 46 commits and
  a conflict chain in the gr515502 case, silently wrong if no conflict
  had surfaced. `git reset --hard <branch>` puts the tree on the tip;
  a fresh tree has no commits of its own to replay.
- **A stack base that already merged is not a base.** Before proposing a
  fix lands on a branch — cherry-pick onto it, a PR against it, stacking
  a builder or agent on it — run `git merge-base --is-ancestor <branch>
  origin/main`; when the base is already in main, land on `main`
  instead, or the next release ships without the fix (gr518102).
  `scripts/rebase` (non-default base) and `scripts/take-agent` warn on
  this.

`scripts/ship` and `scripts/rebase` are quiet by default (gr497896): the
full transcript goes to a `/tmp` log whose path is printed, and the terminal
sees only the ✖ lines, a conflict's file list, the landed sha and any
`land-notify` line, and the final
`SHIP_STATUS:`/`REBASE_STATUS:` token. `--verbose` (or
`PRECIS_SHIP_VERBOSE=1`) restores the old full stream. `scripts/branch-audit
[BRANCH...]` prints each branch's landed/unlanded/partial verdict; the same
`scripts/branch_audit.py` test drives `fleet-wave close`'s refusal.

An editing subagent's work enters your branch only by fast-forward:
`scripts/take-agent <agent-tree>` rebases the agent branch onto yours and
`git merge --ff-only`s it, and records it in this worktree's git dir
(`taken-agents`). After the land, ship removes every recorded worktree and
branch (keeping a dirty, moved or live-locked one recorded for the next
ship). Never copy an agent's diff by hand. A copied diff leaves the agent branch looking
unmerged forever, which is how 28 stale agent trees piled up on 2026-10-11.
Work you won't use: `scripts/take-agent --discard <agent-tree>`.

## /go — land, cut a release, gate it, deploy it

`scripts/ship --quick` lands the tree on `main` (lint + fast DB-free guards), then
`scripts/release` drives `scripts/round`: open a round if none is open,
`round cut --sha S` pushes `release/r<N>` at S = `origin/main`, check.yml
runs the full gate (lint + the shard matrix, never cancelled) on that exact head,
and `round deploy` deploys it `--pinned` and moves `gated`/`prod`. Exit 3
leaves runtime proof to the session: verify boot shas and the session MCP,
then `round deploy --confirm-runtime S --runtime-evidence …` tags
`deployed/r<N>`, deletes the branch, and `round close` ends the round.

After a release that carried migrations, a dev session runs
`scripts/gen-schema` (it needs prod ssh) from a tree at the released sha and
commits the regenerated `docs/reference/schema.md`; `scripts/gen-schema
--check` shows the lag (no ssh; exit 1 past 10 migrations, or when the header
names no migration). The check is advisory: no gate runs it.

When the factory is armed, `release_poll` ticks every 10 minutes and mints a `release-pass` plan only when `origin/main` is ahead of `origin/prod`, no pass, round or release branch is already in flight, and the clock sits outside `release.no_release_windows`. The minted plan runs the same cut → gate → approval → deploy → confirm shape as `/go`: `release_cut` cuts, `ci_verdict_poll` polls check.yml, and each red verdict starts a fix iteration on the same release branch. The digest includes earlier fix findings, the fix lands on the release branch, and the poll reads CI on the new head. A stopped CI run is over budget and supplies no verdict. Under `release.red_waiver`, 1–2 low-risk failures can be waived and recorded in a `broken-build` gripe. With `release.auto_deploy` on (default off, DB-only), minting skips the approval node entirely; `may_release(deploy)` gates deployment on the window, other in-flight releases, prod/main ancestry, cleared reviews and green CI on the exact head. GitHub read failures hold deployment. With it off, a green verdict reaches the unchanged manual `approval` ask. `release_deploy` then deploys pinned, and `release_confirm` attests the runtime — mechanical evidence, no rollback. The same pass also files a stuck-release ruling ask when a stage runs longer than `release.stage_deadlines` allows; answering it executes nothing. Detail: `docs/runbooks/dark-factory-arming.md` §Release pass, §Standing approval, §Stuck watchdog; the stage table is `docs/runbooks/release-cycle.md` §Factory loop.

Main pushes after the cut never reach the release. One *open* release at a
time, but the train pipelines (release-train §5): once release N is deploying,
`round cut` may cut r<N+1> at `origin/main` (which must contain N's head with
a differing tree). A `/go` whose sha an in-flight release contains exits 0
(rides along); any other exits 0 with "rides the next cut" — the driver cuts
N+1 at deploy start, there is no queue. Release CI has no diff-coverage gate or mutation pass yet
(gr692382); the local full gate with
both is still `scripts/ship --mutate --full` + `scripts/deploy <.ship-sha>
--pinned`, now off the `/go` path. Exit-code table: `.claude/commands/go.md`
step 7.

**Don't wait (Reto 2026-10-16).** When the release owner is ready to cut,
it cuts. No release waits for a red fix, a straggler's `eta`, a planning
pass or a ruling still in discussion. Cut at the newest all-green main sha;
if main is red on a commit that is not ready, revert that commit (it
relands later) or cut at the last green sha, whichever is faster. Never
weaken a test or ratchet to make the cut. Work that misses the cut rides
the next release.

## /qland — pytest-ungated burst-land (the default lane)

Before a factory `--quick` ship, `land_slice` runs `scripts/test` on
added, modified or renamed `tests/**/test_*.py` files after integrating
the launch tip. This also applies after a checked gate falls back to
`--quick`. The lander reruns failed IDs on the launch tip and reports
pre-existing failures in the `lander:` comment. New failures, a run that
cannot start, or a run exceeding `QUICK_TEST_TIMEOUT_S` (15 minutes)
fail the land and return the build to its builder (gr817941). A run the
host cannot admit or start (capacity) defers the land attempt-free —
the branch is never charged for the host's capacity.

`--quick`: ruff + secret scan + the fast DB-free guards (skill vocabulary,
render, type-ignore ratchet, next-literal ratchet, ruff scripts-excludes sync,
scripts-use-uv shebangs) + mypy on the changed `src/`/`tests/` python
files (`scripts/lib/mypy_changed.py`: only errors in those files fail, so a
red in an imported module never blocks an unrelated land; gr579772;
`PRECIS_SHIP_QUICK_MYPY=0` skips it); full mypy, import contracts and all
pytest run at the release gate (Reto 2026-10-30: "Don't even bother with python checks,
we'll do it all as a batch in the release branch"). The secret scan
(`tests/test_deploy_tree_no_secrets.py`) stays because the repo is public and
a qland push publishes at once; the guards joined after r229-r231 each went
red on a guard `--quick` had skipped (gr573555). Since 2026-11-20 the list
also holds the repo-rule pins the catch ledger ranks highest (posix-only
guard, skill size cap, outbound-timeout ratchet and others; ruling on
gr738762), so main stops shipping reds that only the release lane found.
The admission rule and the budget sit above `QUICK_GUARDS` in
`scripts/ship`: DB-free, two or more catch episodes, 10 s or less (30 s
with five or more episodes), whole set under 3 min on an idle Docker VM —
2 min 15 s measured, 3 min 28 s while another guard run shared the VM; no
test stack. `--checked` and `--release` keep mypy, import contracts and
the hygiene tests in their lint.

`scripts/ship --quick`: refuse a dirty tree → sync → **drift guard** (warns when
main's last all-green shard matrix is 24h old, refuses at 48h — a burst that
outran its verdicts wants a `/go`, not another qland; never refuses on an age
it could not look up) → **pre-qland lint** (ruff · secret scan · fast
DB-free guards · mypy on the changed files — no full mypy, import contracts,
rest of the hygiene batch or pytest, no gate slot;
`PRECIS_QLAND_LINT=0` to skip) → squash-merge. For when many trees are in
flight — qland them one by one, then one `/go` releases the integrated
`main` (ship lands nothing when the tree already equals main).

Under the release train `--quick` is the default lane for every non-harness
diff; a harness diff (the `HARNESS_DIFF` classifier in `scripts/ship` —
the canonical list, see /land above) is refused before any gate and takes
`/land`.
The same refusal covers `--checked`.

## --factory-review — engine diffs from hand sessions

A hand `scripts/ship --quick` squashes straight onto `main`; the release
engine-review gate then mints a post-land reviewer, and a FIX from it lands
on `main`, not on the open release branch, stalling the release (r319,
gr682541). For a hand session's **engine diff** (anything under
`lanes.ENGINE_PATHS`) prefer

```
scripts/ship --factory-review ["feat(x): subject"] [--vendor anthropic]
```

It mints a `hand-land` plan on prod (a done build todo plus a pre-land
reviewer from another vendor), pushes `HEAD` to the hidden
`refs/factory/slice/<td>`, prints the todo id and returns — it lands
nothing and never touches `main`. On `review: LAND` or
`review: LAND WITH FOLLOW-UPS`, the tick mints `land_slice`. The lander
squashes onto `main` and files any follow-ups against the landed SHA.
The release gate uses the squash subject's `(td<id>)` trailer to credit
that approval. On FIX, a `run_slice` rebuild starts from the pushed
branch with all findings. The builder may decline numbered follow-ups
with a reason in the handoff.
Wait with `get {"path": "todo/get", "id": "<td>", "wait": 1800}`; do not ship the
branch yourself. It fails closed: a mint or push failure retires the plan
and exits non-zero. Needs a prod DSN on the host; the diff must not touch
the factory deny set (a harness diff keeps `--remote`). `--quick` is
unchanged and still right for non-engine diffs; an engine land that
bypasses this verb is still reviewed post-land by the gate.

## --checked — opt-in: qland plus a selected pytest

Not the default: builders and sessions land with plain `--quick` as each tree
finishes, with no batch plan and no batch-size counting (Reto 2026-10-30,
reaffirmed 2026-10-31 and 2026-11-05). Pytest runs once, in the release
branch gate; a red release is fixed forward.

`scripts/ship --checked` is `--quick`'s merge machinery plus one more gate
leg: after the pre-qland lint it runs the selection from
`scripts/impacted-tests` — the one diff→tests selector (see "Impacted-test
gates" below), shared with `scripts/test --selected`. The CONTRACT set of
fast repo-invariant tests (audited
mode/kwarg tables, closed registries, ratchets, vocab and secret scans)
runs unconditionally, plus PATH_MAP/corpus-coupled tests for non-Python
inputs (skills `.md`, `.hx` examples, reviewed-blob pins, fixtures,
deploy/docs corpus) and, for Python changes, the python index's
call/import evidence plus measured coverage when a fresh per-test DB is
around; testmon joins in when the worktree has a `.testmondata` map. The
pytest leg takes a real fleet gate slot; the lint leg still doesn't. A
harness/schema diff has no honest subset — the selector answers FULL and
`--checked` refuses (harness takes `--remote`; schema takes `--quick`,
`--full` or `--impacted`).
It lands like a qland: no `.ship-sha`, no diff-coverage, forward-merge
trailer `Gate: lint + selected pytest` when it races main.

### `--gate-only` — a verdict on a tree, no landing (landing trains)

`scripts/ship --checked --gate-only` (or `--full --gate-only`) runs the
gate legs of that mode on the CURRENT tree as it is, and stops. A train
stacks reviewed branches, gates the tip once and lands each member in
order; the evidence is the gate on the exact final tree, and the checked
selection is computed on the tip against main (the union of what the
members touch), not the full suite. It refuses a dirty tree (any path,
`.claude/` included), needs no commit message, and does no WIP commit,
squash, rebase, ruff autofix amend, push, local-main move, `.ship-sha`
pin or land note; the lint leg is check-only, the qland drift guard, the
stale-migration auto-renumber and the harness-diff refusal (a harness diff
only refuses at landing) do not run. It prints `GATE_ONLY: GREEN` with
`gate`, `targets` (the selection size, or "full suite"), `tree`
(`git rev-parse HEAD^{tree}`), `head` and `base`, then
`SHIP_STATUS: gated`; exit 0 on green, non-zero on red (a gate that
changed the tree voids the verdict). `scripts/ship-wait <log>` and
`scripts/ship --await` read `gated` as green. Not with `--remote`,
`--release`, `--impacted` or `--mutate`.

Factory lands run basic checks only (gr599427, Reto 2026-11-08):
`land_slice.ship_flag` picks `--checked` only when the selector's answer
is a small spot selection (`pytest --collect-only` over the selected
targets reports ≤ `SPOT_SELECTION_MAX_IDS` = 200 items — items, not
target lines — with the selector and the count together answered inside
`SPOT_SELECTION_TIMEOUT_S` = 3 min; `testmon=1` is unbounded and goes
`--quick`), else `--quick` — engine
diffs follow the same rule, and a FULL-selector refusal relaunches
`--quick`, never `--full`. One class bypasses the spot bound
(gr579772): a diff touching a `SHARED_WRITE_PATHS` module (the
write-path files every memory kind shares — `filing_origin.py`,
`principal.py`, `runtime/dispatch.py`, `store/_refs_ops.py`,
`tools/core.py`) is forced `--checked` outright, because its ~150-target
reverse-dependency selection is exactly what the lint-only quick lane
kept missing (the r236/r275/r289/r307/r309 release reds); the spot
probe is skipped and a FULL answer still relaunches `--quick`. The full suite is the release gate's job —
GitHub CI on `release/r<N>`; a red release goes through the existing
fix loop. The td574937 E1 "an engine land never drops to lint" clause is
superseded: the engine review reads the landed diff, not a checked gate.

It exists because every r35 red was a lint-only land whose failure a cheap
invariant/snapshot/table test would have caught (gr485791). Use it when a
diff touches something those tests guard; the suite debt is still settled by
the release gate. Run the same selection without landing
via `scripts/test --selected` (or `scripts/impacted-tests` bare). Refused
with `--remote`, `--impacted`,
`--full`, `--mutate`, `--release` (also via `PRECIS_SHIP_CHECKED=1`).

## Impacted-test gates

`scripts/impacted-tests` is the one diff→tests selector: `BASE [HEAD]`
prints `file<TAB>reason` (or `FULL`); with no BASE it speaks the checked
wire protocol (`testmon=N` then bare targets) for `ship --checked` /
`test --selected`. Evidence, strongest first:

- **measured** — the per-test-context coverage DB (`.coverage` +
  `.coverage.precis.json`, produced by `scripts/test --coverage` and the
  nightly `coverage-db` job; `--fetch-db` downloads the latest artifact to
  `$PRECIS_COVERAGE_DB_DIR`, default `~/.cache/precis/coverage-db`). Used
  only when fresh (< 48h, not older than the base) and a file's manifest
  hash matches its BASE blob — coverage line numbers are base-side.
  The slice lander's deploy account has no GitHub credential: `scripts/deploy`
  runs `--fetch-db` on the controller (best-effort, warns on failure) and
  the 20g play copies the map to the lander's `PRECIS_COVERAGE_DB_DIR`
  (`precis_coverage_db_dir`), set in the 20b/20g worker unit env that
  `land_slice` → `scripts/ship` inherits. No local map: copy skipped.
- **static** — the python index's call graph and imports: `discover_tests`
  per changed symbol, test modules importing the changed module, test
  files named `test_<stem>`, test sources naming the changed path or
  basename (prompts, skills, templates, fixtures, scripts), and test
  sources naming a changed spec/tuple attribute — a spec-pin test
  (`XHandler.spec.edit_modes == (...)`) has no import edge and no name
  match (gr599427). The two
  weakest navigation tiers (test-name substrings, fixture-parameter
  guesses) are deliberately excluded — they match hundreds of tests on
  names like `main`.
- **contract** — the CONTRACT set of fast repo-invariant tests runs on
  every non-empty diff (audited tables, closed registries, ratchets,
  doc/secret/vocab scans).
- **corpus** — PATH_MAP glob couplings (handler vocab → parity tables,
  reviewed-blob pins, migrations → guard tests, skill corpus, `.hx`), plus
  resolved corpus refs: a change under a path a test reads selects it.
- **always** — a changed test file is itself; `*/migrations/*.sql` selects
  the migration/schema battery; docs-only diffs get the doc-hygiene set; a
  non-doc file with zero evidence adds the smoke set (`--smoke`: dispatch,
  kwarg parity, CLI, empty-DB migrate, startup schema gate, skill corpus,
  web import).
- **full** — `pyproject.toml`, `uv.lock`, `conftest.py`, `scripts/test`,
  `scripts/impacted-tests`, `docker/`, `.github/workflows/` changes answer
  `FULL`: no subset is honest when the test machinery (or the selector
  itself) moves. This set is wider than the `HARNESS_DIFF` harness-lane
  list — `pyproject.toml`, `uv.lock` and `docker/` are not harness-lane
  paths; they just have no honest subset.

When unsure it widens; it never narrows below the always-include floor.

Where it gates today: **`scripts/ship --checked`** (selection over
`merge-base origin/main..HEAD`; FULL refuses) and **`scripts/test
--selected`**. Release gating on the impacted set is **deferred** —
releases keep the full suite until the selector has a track record
(Reto, 2026-10-15). The `BASE HEAD` mode and the nightly coverage DB are
kept so a later slice can flip the release lane on: a `test-release` job
selecting over `deployed/r<N-1>` was designed and measured (~15–30 min
static-only on release diffs, tighter once the measured tier feeds it),
and the soak-vs-verdict wiring is on `docs/backlog/threads/ship-gate-ci.md`.

**Post-deploy: refresh the session MCP image.** The session MCP runs from
the operator-side `precis-mcp:dev` image, which bakes autocatpath at build
time; a deploy that moves the `uv.lock` autocatpath pin does not update it
(gr493148). The release owner runs `scripts/mcp-image-refresh` after such a
deploy (`--dry-run` first: plan, both versions, installed-script diff, no
changes). It compares the image's `precis.autocatpath_rev` and
`precis.uv_lock_sha256` labels with the served lock — a dependency bump
that leaves the autocatpath pin alone still shows stale — names which
part differs, and compares the installed ensure script with the repo
copy; "up to date" when everything matches. `--force` rebuilds and
recreates regardless of the labels. Otherwise (before building anything) it decides on the
installed script: byte-identical to a past revision of
`deploy/mcp-http/precis-mcp-http-ensure.sh` in git history means no local
edits, so it auto-applies (`scripts/mcp-http-install --apply`, which backs up
the old copy). A script matching **no** revision (local edits, or missing) is
the one human stop (as is a dirty repo copy or unreadable git history): exit 3,
nothing built or changed, diff content never printed (hashes and line counts
only). The installed file is re-checked just before the apply. After a stale-image
`scripts/build-image precis-dev` and the apply, it runs `--recreate`
(blue-green) and waits up to `--timeout` (180s) for the new colour to answer
401 on both probes, else exit 4. `--dry-run` prints the plan and the
decision (auto-apply or refuse) and changes nothing. Not wired into
`scripts/release` or `scripts/deploy` (the repo copy compared is the
checkout's HEAD, so the release owner runs it from the deployed sha). The
prepare step also logs `autocatpath SKEW` at child start when the baked
commit is not the pin.

## /qgo — ungated deploy

qland + deploy that sha **ungated**, then a repair gate only if a slot is
free (never queued — queuing starves the gate-slot semaphore). Prod may run
broken code until the next pass: accepted on a dev cluster, and
`scripts/qgo-guard` hard-refuses the two things prod cannot take back (any
`*/migrations/*.sql`, `safe_fetch.py`) — those take `/go`.

## Failure and refs

All paths abort+report on failure and are idempotent — fix and re-run.
Merge target is `main` (no `master`). Red gate: the failure is printed above
the `✖` — read *that*, never `scripts/ship` (remote-gate red: ship prints the
failing jobs + `scripts/ci-failed <id>`). A dead package-index route
is NOT a red: before the gate command, ship syncs the gate's project env
offline-first (`uv sync --offline`, falling back online only on a uv cache
miss — the cache lives on the per-worktree `gate-cache` volume shared by
both gate services), and any fetch/transport failure exits 68 with
"NETWORK failure" naming the unreachable host instead of a lint/test verdict
(gr496615). Where a commit has got to is
three refs: `main` (landed), `origin/gated` (last full-gate green),
`origin/prod` (what the cluster runs) — script-moved, fast-forward only,
never committed to (`deploy/README.md`). While a release is open,
`release/r<N>` is the frozen sha being gated/deployed; `deployed/r<N>` tags
each one that went live. `good/r<N>` (gr517170) marks a deployed release
that ran ~24h clean — `scripts/round good` pushes it from the coordinator's
sweep, `round good --resolve` prints the newest, `round status` shows it.
Rollbacks target the newest `good/r<N>`, not a guessed `deployed/r<N-1>`.

The shared session MCP serves a plain clone kept on `origin/prod`, moved by
the same deploy step (`env_prod_checkout_sync` in
`scripts/lib/env-pointers.sh`). Its path is derived as `<dirname of the git
common dir>-prod` — the sibling `-prod` of the checkout's repo — which only
matches a machine that deploys from the repo the server was installed
against. A deploy run from a second checkout (a fleet worktree of another
clone, another machine) derives a path that may not exist; the sync then
warns instead of staying silent, and the served clone goes stale
(gr482226). `PRECIS_PROD_CHECKOUT=<clone path>` overrides the derivation;
`deploy/mcp-http/`'s ensure script also re-follows `origin/prod` at
SessionStart. When a clone does resolve but still is not at the deployed
sha after the sync attempt, `scripts/deploy`'s confirmation
(`_confirm_prod_clone`) fails the run naming both shas.

## Object-store tidy — scripts/git-tidy

Every squash-land leaves the branch's commits unreachable, the worktree
reaper deletes the branches, and nothing expires them: git's defaults
keep unreachable reflog entries 30 days and pruneExpire 2 weeks, so the
shared `.git` accumulates tens of thousands of dangling objects
(gr548630: 16k unreachable commits / 261k trees on 2026-11-01).
`scripts/git-tidy` is the recipe — an operator runs it by hand from the
main checkout; it is deliberately never wired to a hook, cadence or
worker (Reto 2026-11-01).

`scripts/git-tidy` with no args is a dry run: it prints `git fsck
--unreachable --no-reflogs` counts, every stash entry with age, branch
and sha (stashes hold their objects reachable and hide WIP nobody owns —
the script lists them, dropping by sha stays manual), and the commands
`--apply` would run.

`scripts/git-tidy --apply`:

1. Refuses while any ship lock is held — the repo-wide squash lock
   (`precis-ship.lock.d` under `--git-common-dir`) or any worktree's
   `precis-ship-worktree.lock.d`, judged by lock-holder.sh's live-holder
   rule so a stale lock warns and proceeds. A gc racing a ship could reap
   objects the in-flight squash still needs.
2. Writes the durable repo-local config (`--local`, idempotent):
   `gc.reflogExpireUnreachable=7.days`, `gc.pruneExpire=3.days`,
   `gc.auto=1000` — after the one-off bankruptcy pass, plain `git gc
   --auto` self-cleans instead of regrowing the pile.
3. Runs `git reflog expire --expire-unreachable=1.day.ago --all`, then
   `git gc --prune=1.day.ago`, and prints the fsck counts before/after.

Never `--prune=now`: ~50 live sessions share the object store, and a
session that just wrote objects for an in-flight ship or commit would
lose them. The 1-day window is the safety margin.

## Rounds and the fleet

Routine fleet status — landed, red, waiting, done — goes on the board,
never in a message: `scripts/board post <window> <one line>` appends a
stamped line to the shared gitignored `.claude/fleet/board.log` in the
main checkout; the coordinator reads it each sweep with
`scripts/board read [--since <ts>]`. SendMessage is only for things that
need action now — and a harness without it (Devin) reaches the
coordinator over tmux instead: `scripts/fleet panes say
<coordinator-window> '<text>'` (`scripts/fleet panes status` lists the
windows) or `scripts/fleet say -m '<text>' <window>` (gr514682).
`scripts/board` is a repo script, so a tree stacked on
an old base can predate it — run the main checkout's copy by absolute
path, or rebase the tree first (gr515501). Post lines over 120 chars are
refused: keep the line short, put detail in a handoff or gripe.

Hand releases are that same `release_poll` todo paused — never both armed. Origin (branch heads, `deployed/r<N>` tags, the `release.round` row) is the truth for release numbering and in-flight state; a clone's `round.json` is only that host's own journal of its own verb calls.

When a coordinator has a peer round open (`scripts/round status`), end your
land by marking it from your own tree — `scripts/round in <sha>`,
`scripts/round none`, or `scripts/round eta <text>` — instead of messaging.
Outside a fleet, `/go` is its own coordinator for one release (above); in a
fleet session leave deploys to the coordinator (`/round`: deploys the exact open release
head with a fresh green CI verdict (newest green main without a release) via
`scripts/round gate|deploy` — no local gate, no ship lock). The fleet itself
— one tmux window per active thread plus Reto's `review` window — comes up,
and recovers after a crash, with `/fleet` (`scripts/fleet up`); in a fleet
session a question for Reto is an `ask-user` todo with `meta.ask`
(`search {"t": "todo", "view": "asks"}`), not a stop in the pane.

**A branch lands only by ship run in its own tree** (Reto 2026-10-30).
Subagent work enters through `scripts/take-agent`; a tier-R fleet builder's
work lands with `scripts/fleet-wave land <tree>`, which runs that tree's own
`scripts/ship`. Copying a commit onto another branch (cherry-pick, a `*-pin`
branch) lands the copy and leaves the original looking unmerged forever —
the 147 `*-pin` branches this rule retires.

**A lander removes its own landing tree** (Reto 2026-11-02). When a ship
from a scratch tree it made (`qland-<x>` tree, `land-<x>` branch) reports
shipped, the same session removes that tree and deletes that branch — no
further go needed. Never someone else's tree.

Two fleet-coordination rules (Reto 2026-09-30):

- **The no-deploy windows.** Deploys wait out both backup windows
  `scripts/deploy` reads from `deploy/roles/backups/defaults/main.yml`:
  00:30–04:30Z (nightly pg_dump) and 21:30–23:30Z (directory dump), each
  end exclusive; when a peer asks when the deploy runs, the answer is the
  window's end ("after 04:30Z"), never a time inside it. `scripts/deploy` already
  enforces the migration side mechanically (`container-ops.md` §Ship vs
  deploy; runbook `migration-deploy-window.md`); the ruling covers the
  deploy itself, code-only included.
- **Peer-ping cadence.** Ping only pending peers — every ping is a billed
  turn — no "gate starting" broadcasts, and drop a peer silent for 3+
  pings. A peer's "landed `<sha>` remote-green, carry it" is the /go
  trigger.

## Long form — ship workflow and commit messages (moved from CLAUDE.md, 2026-11-01)

The resident brief (`CLAUDE.md`) keeps only the hard rules and a short ship
paragraph (Reto 2026-11-12); the detail that used to sit there lives here.

Work always happens on a task branch in a separate worktree (`claude -w
<name>`). Never edit or commit in the primary `main` checkout; integrate
branches in a dedicated integration worktree.

- **`/land`** — `scripts/ship --remote`: GitHub's check.yml gate, then CAS
  squash-merge to `main`. Harness only under the release train — the
  canonical list is the `HARNESS_DIFF` case in `scripts/ship`
  (`scripts/ship`, `scripts/test`, `scripts/lib/*`, `.github/*`); a
  non-harness diff is refused, name `--quick`. Run ship in background,
  output to a log.
- **`/go`** — `scripts/ship --quick` to `main`, then `scripts/release`: cut
  `release/r<N>` from main at a fixed sha, gate it on check.yml, deploy that
  head pinned. Later main pushes don't touch it; one release at a time, a
  second `/go` rides along or waits.
- **`/qland`** — `scripts/ship --quick`: lint + fast DB-free guards, no pytest. The
  release-train default lane for every non-harness diff — `uv.lock`,
  `pyproject.toml`, migrations and schema included; a harness diff is
  refused, name `--remote`. Burst-land many trees, then one `/go`.
  Land each tree with plain `--quick` as it finishes; no batching plan.
  `--checked` is an opt-in: the same machinery plus a cheap selected pytest
  (`scripts/impacted-tests`: contract invariants + corpus/import map + index
  evidence, testmon when a map exists; gr485791); preview the selection with
  `scripts/test --selected`.
- **`/qgo`** — qland + ungated deploy. Never for `*/migrations/*.sql` or
  `safe_fetch.py` (`scripts/qgo-guard` refuses; those take `/go`).

All are idempotent — fix and re-run. Red gate: read the failure above the
`✖`, not `scripts/ship`. Refs: `main` (landed), `origin/gated` (last
full-gate green), `origin/prod` (what runs), `release/r<N>` (the open
release) — script-moved, never committed to.

Many sibling sessions run at once: the SessionStart hook prints only a
counts line (trees, dirty, live sessions — gr499042, ~3.6k tokens saved per
session), so before starting work and before touching shared files run
`scripts/inflight` (or `--json`) to see sibling trees, purpose lines and
overlap; once your task is clear, write one line to `.claude/purpose`. When
a coordinator has a round open (`scripts/round status`), mark it from your
tree (`scripts/round in <sha>|none|eta <text>`) instead of messaging. In a
fleet session leave deploys (and `/go`) to the coordinator. Fleet: `/fleet`;
in a fleet session a question for Reto is an `ask-user` todo with
`meta.ask`, never a file (`search {"t": "todo", "view": "asks"}`; skill
`precis-work-help`). Merged+clean+sessionless worktrees auto-reap. Work that
belongs to a thread (`docs/backlog/threads/<slug>.md`) updates that file in
the same commit — delete what shipped, insert what you filed at its rank
(README there).

Never pipe `scripts/ship|deploy|bump` into `tail`/`grep`/`tee` — a pipeline
reports the *filter's* status, so a red gate reads as exit 0. Redirect to a
log, or `set -o pipefail`.

**Commit messages: `type(scope): what changed`** (aim ≤80 chars, hard limit 120;
feat/fix/docs/test/chore/refactor…; `docs(backlog)` for thread files), optional
short why as body, then the required Co-Authored-By/session footer. Write
the message to a file and `git commit -F <file>` — the `-m "$(cat <<'EOF'
…)"` recipe trips the shell rules and breaks on apostrophes (gr513763).
`scripts/ship` reuses your branch's single commit message or takes `-m`; it
refuses `ship(...)`/`wip(...)` placeholders and unprefixed subjects. A
multi-line message or one carrying `'`/`` ` ``/`$` goes via `git commit -F
scratch/commit-msg.txt`, never a quoted `-m` (→
`docs/conventions/container-ops.md`). Non-Claude builders (Devin) use the
literal footer `Co-Authored-By: Devin SWE-2 <noreply@cognition.ai>` then
`Claude-Session: none (Devin builder, <fleet name>)`.
