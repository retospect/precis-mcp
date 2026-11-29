---
id: qgo
family: work
title: precis — deploy first, repair the gate after
summary: deploy-first fast lane — ungated squash-merge to main, deploy that exact sha, start a repair gate only if a slot is free; inverts go deliberately and refuses irreversible diffs
answers:
  - when is deploy-first acceptable instead of the gated go path?
  - what does the qgo irreversibility guard refuse?
  - how do I deploy an exact sha when no .ship-sha pin exists?
  - when do I start a repair gate and when do I skip it?
applies-to: fast deploy-first ship on a dev cluster — ungated merge, deploy the sha, repair gate if a slot is free
status: active
tags: [workflow]
scope: write
governs: factory
---

# qgo — deploy first, repair after

You are shipping **deploy-first**: merge ungated, push it to the fleet, and
let a later pass find what broke. This inverts `go` deliberately.

**Why this exists.** The full local gate is ~1h15m and the deploy is ~10-20
min. On a day of nine in-flight sessions that made the gate ~85% of cycle
time, and GitHub CI — which runs per-commit, unfiltered, in ~90 min, for free
— caught every red the local gate caught, sooner. On a dev cluster the cost of
shipping a bad worker for twenty minutes is smaller than the cost of not
seeing prod for an hour. So: deploy now, repair from evidence.

**The trade, and say it out loud in the confirm block:** the cluster may run
broken code until the next repair pass or a corrected deploy. That is accepted
on a dev system. It is NOT accepted for changes that production cannot take
back — see the guard in step 1, which is the one thing here you may not skip.

Live state at invocation:

- Branch + status:
  !`git -c color.ui=never status -sb`
- Commits this branch is ahead of main:
  !`git -c color.ui=never log --oneline origin/main..HEAD 2>/dev/null || echo "(none — tree may already equal main)"`
- Irreversibility guard:
  !`scripts/qgo-guard 2>&1 || true`
- Gate slots in use right now:
  !`docker ps --format '{{.Names}}' 2>/dev/null | grep -c 'precis-dev-run' || echo 0`

Optional ship message from the user: `$ARGUMENTS`

The `!`-prefixed command lines are the Claude harness's live-state injection
— other runtimes run those commands themselves (Kimi invokes this skill as
`/skill:qgo`); where a step names a harness tool (Monitor), map it to your
runtime's equivalent watcher.

## Procedure

1. **Respect the guard — this is the one hard stop.** If `scripts/qgo-guard`
   above printed a refusal, **do not `qgo`**. It refuses exactly two things,
   both irreversible once deployed:
   - a migration (`src/*/migrations/*.sql`) — forward-only by project rule and
     auto-applied to prod by the precis-web role on every deploy, so a broken
     one writes schema no later gate can undo;
   - `utils/safe_fetch.py` — the SSRF boundary for agent-supplied URLs, which
     the fleet exercises against the open internet the moment it lands.

   Tell the user which it was, and that `go` is the path for this change
   (gate first, then deploy). Do not argue the guard down, do not add an
   override flag, and do not split the diff to sneak the rest through — if the
   merge contains a migration, the whole merge takes the slow path.

2. **Decide the message.** Use `$ARGUMENTS` if non-empty; otherwise write a
   concise conventional-commit one-liner for what this branch changes. The
   message is required (`-m`, or derived from the branch's own commit); ship
   refuses `ship(...)`/`wip(...)`/unprefixed subjects before linting.

3. **Merge, untested.**
   ```
   scripts/ship --quick "<message>"
   ```
   Refuse a dirty tree (outside `.claude/`) → sync → pre-qland lint (ruff autofix · secret scan ·
   fast DB-free guards · mypy on the changed Python files under `src/` and
   `tests/` only, a human operator can switch it off; no test DB, no gate slot) → ship-lock (seconds) → squash-merge → CAS push. No
   pytest; full mypy, import contracts and the other hygiene tests wait for
   the release gate. Ship refuses to start in the middle of a rebase. Failures: the pre-qland lint is blocking — fix what it prints and
   re-run. The rest is merge machinery only: sync conflict → resolve, `git add -A &&
   GIT_EDITOR=true git rebase --continue` (or `git rebase --abort`), re-run; a lost CAS is retried by ship itself, inside the lock
   (fetch · forward merge · push, ≤5 tries, no re-lint), so only the named
   die after those tries needs a re-run.

## Deploy that exact sha

4. **Deploy that exact sha.** Read it back rather than assuming:
   ```
   git rev-parse origin/main
   ```
   There is no `.ship-sha` pin here — only a full gate writes one — so pass the
   sha explicitly. Never pass the branch name `main`: it re-resolves at deploy
   time and a sibling landing in between would send a different tree.
   A successful deploy fast-forwards origin's `prod` ref to it; `gated` does
   not move, so `prod` sits ahead of `gated` until a full gate passes — that
   gap is the published form of "the cluster runs untested code".

   Run it **in the background**, output to a log, as one plain call:
   ```
   scripts/deploy <that full 40-char sha> > .claude/qgo-deploy.log 2>&1
   ```
   Then watch `.claude/qgo-deploy.log` for the milestone (`▶`) and failure
   signatures (`✖`, `PLAY [`, `fatal:`, `FAILED`, `UNREACHABLE`, `ERROR!`,
   `failed=[1-9]`) — `scripts/ship-wait .claude/qgo-deploy.log` in the
   background reports the first `✖`. **Read the script's own exit code:**
   nothing is chained after the command, so the background task's exit code
   is the deploy's. If it is non-zero, say so plainly: the cluster may be on
   mixed versions.

## Repair gate

5. **Start a repair gate ONLY if a slot is free.** Check the slot count above.
   If it is 0 or 1 (a 2-slot semaphore), launch a background
   `scripts/ship --mutate --full --slow` over the now-deployed main and report
   its result whenever it lands.

   **If both slots are busy, skip it — do not queue.** Queuing a gate per ship
   is what starves the semaphore: with many sessions, gates pile up faster than
   they clear and you get slow *and* ungated, the worst of both (`gr343941`
   recorded an 80-minute wait from exactly this). The scheduled daily
   `--full --slow` over main is the backstop; a skipped repair gate is normal,
   not a failure. Say which happened.

## Confirm

6. **Confirm — always end with this exact block** (verify the sha against
   `git rev-parse origin/main`, don't assume):
   ```
   Merged to main:  ✓ <sha> on origin/main   (or ✗ — ship failed above)
   Gated:           ✗ NOT tested — ruff+mypy passed, /qgo deployed untested code; <repair gate started | repair gate skipped, slots busy>
   Deployed:        ✓ cluster running <sha>   (or ✗ — deploy failed above)
   ```
   The middle line is the point of the command: never render it as a ✓.

## Watch prod, persist residuals

7. **Watch prod, since that is what you bought.** The reason to deploy first is
   to see the change running. Say in one line what the user could look at to
   tell whether it worked — a view, a worker lane, a job. If the change has no
   observable prod surface (a library with no caller, docs), say that instead;
   it means `qgo` bought nothing here and `qland` would have done.

8. **Residuals still get persisted.** Speed removes ceremony, not memory. A
   latent bug found this session becomes a gripe or a `kind='todo'` row
   before you finish — free text does not survive compaction. A red repair
   gate is itself a residual: fix it in the next cycle rather than leaving
   main red for a sibling to trip over.

## See also

- [[go]] — the authoritative gated path this deliberately inverts.
- [[qland]] — the merge-only fast lane when deploy buys nothing.
- [[round]] — the coordinator lane that owns deploys during a round.
- [[rebase]] — sync this branch onto main before the ship.
