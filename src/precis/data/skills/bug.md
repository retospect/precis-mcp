---
id: bug
family: work
title: precis — triage a bug report before you patch it
summary: three-bucket triage for a bug report or gripe — most bugs are see-it-fix-it, but a tempting fix that masks the real defect is worse than no fix; dispatch root-cause investigation before coding when bucket 3 might apply
answers:
  - a bug report just landed — do I fix it directly or investigate first?
  - when is a root-cause investigation worth the time?
  - what do I do when the obvious fix might hide the real defect?
  - how do I hand a diagnosed root cause to a coder with a regression test?
applies-to: repo-dev bug fixes (gripes, bug reports) in this checkout
status: active
tags: [workflow, troubleshooting]
governs: factory
---

# bug — triage before you patch

**The problem this isn't.** Most bugs don't need ceremony — see it, fix it,
ship it. This skill exists for the minority where the tempting fix is a trap:
it makes the symptom go away while the real defect stays live, now harder to
find because the loud signal is gone. `bug` is the triage gate that catches
that case before code gets written, not a mandatory process for every fix.

## The three buckets

1. **No root cause.** "Add a green button," a typo, a genuinely-missing
   check. The symptom *is* the defect. Fix it directly.
2. **Root cause == symptom.** The obvious fix and the real defect are the
   same thing. Fix it directly.
3. **Masked root cause.** The obvious/tempting fix patches the symptom but
   hides a deeper defect — which stays live, harder to find, until it
   resurfaces somewhere else. **This is the bucket the skill exists for**: the
   root-cause analysis is worth more than the fix, because shipping the wrong
   fix here is worse than shipping no fix.

Triage is an Opus-loop judgment call, not mechanical — it's the same kind of
call as "does this need a spec" in [[flow-stages]]. When in doubt whether bucket 3
applies, treat it as if it might: the cost of a wasted `root-cause` dispatch
is far lower than the cost of shipping a masking patch.

## The sequence

1. **Triage.** Classify the bug into one of the three buckets above.
   Buckets 1/2 → skip straight to coding.
2. **Root-cause investigation (bucket 3 only), before any patch.** Spawn the
   `root-cause` agent (read-only, sonnet) with the bug/gripe. It reproduces
   the failure, traces symptom→true defect through the call graph
   (`scripts/coderef`, python kind, git log/bisect), and explicitly answers
   whether the tempting fix would mask something deeper. It returns a
   dossier — root cause + evidence, blast radius, masking risk, fix strategy,
   the regression test to write — and does not itself patch anything.
   (No subagent runtime? Do the investigation yourself with the same remit.)
3. **Regression test.** Hand the dossier's test description to `test-author`
   — write the test that would have caught the real defect, not just the
   symptom.
4. **Fix.** Hand the dossier's recommended strategy to `coder` (a decided,
   well-scoped change) — or keep it on Opus if the dossier surfaced a genuine
   architecture/API/domain call the agent escalated back.
5. **Ship.** `[[qland]]` then `[[go]]`, or `[[go]]` alone (`[[land]]` is for harness
   diffs only), per [[flow-stages]]'s last stage — nothing new here.

## Where durable findings go

A root cause worth remembering beyond this fix — a pattern likely to recur, an
incident worth a runbook — lands in the owning package docstring's "why" lines or
`docs/runbooks/`. It never goes in a "completed log": this repo has no
done-log by design (see `docs/README.md`'s delete-on-ship rule and
memory's landed-work convention) — `git log` plus the regression test is
already the record that the bug is fixed.

## When NOT to reach for this

A trivial fix with no root cause to chase — buckets 1 and 2 above, or
anything where "what's the real defect" isn't even a coherent question — just
do the work. `bug` is a gate for the case where a wrong-but-tempting fix would
hide something, not a mandatory step in front of every patch.

## See also

- [[flow-stages]] — the stage router this gate plugs into.
- [[remember]] — where the durable finding lands in graph memory.
- [[precis-gripe-help]] — the bug tracker these reports come from.
