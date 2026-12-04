---
id: precis-minter-help
family: work
title: precis — the minter worker (todo intent → kind='job' execution)
summary: bridging intent to execution — meta.executor markers, minter worker, auto-injected resolution
answers:
  - how do I get a todo turned into a running job automatically?
  - when should I set meta.executor on a todo?
  - how does a parent todo know its child job succeeded?
  - what's the difference between the minter worker and putting a job directly?
applies-to: todo/put (with meta.executor); the precis worker --only minter pass
tags: [workflow, troubleshooting]
kinds: [todo, job]
status: active
---

# precis-minter-help — the intent → execution bridge

Set `meta.executor` + `meta.job_type` on a `todo` to mean "turn this
into a job." A background pass mints a `job` child under any open
todo with `meta.executor` set and no live job child yet, and auto-injects
`meta.auto_check={'type': 'child_job_succeeded'}` on the parent when you
didn't set one, so it flips `STATUS:done` when the job succeeds.

Direct `create {"path": "job/put", "parent_id": "<N>", "job_type": "<job_type>"}` still
works (`precis-job-help`)
but skips the auto_check injection — use it for one-off submits, not
recurring intent.

## When do I set `meta.executor`?

| You're writing a todo that… | Set `meta.executor`? |
|---|---|
| …the owner / asa will work by hand | no |
| …needs an offline `claude -p` run on a repo | yes (`'claude_inproc'`) |
| …needs to wait for a paper to ingest | no — use `meta.auto_check={'type':'paper_ingested', ...}` |
| …is the umbrella of recurring scheduled work | no — `meta.schedule` set (see `precis-recurring-help`) |
| …is one tick of a recurring (spawned automatically) | usually inherited from the umbrella |

## Toolpath — write an intent, walk away

```python
# 1) Mint the intent under whichever strategic owns the work.
create {"path": "todo/put", "text": "Diagnose gripe:42 — rate-limit edge case", "parent_id": "<engineering_hygiene_strategic_id>", "meta": {"executor": "claude_inproc", "job_type": "diagnose_gripe"}}  # → td<N>, the "<todo id>" below
# 2) Link to whatever the job operates on, if anything.
create {"path": "todo/link", "id": "<todo id>", "target": "gripe:42", "rel": "fixes"}
# 3) That's it. Within one tick you'll see:
#    - a job child of the todo with STATUS:queued
#    - meta.auto_check={'type':'child_job_succeeded'} on the todo
```

Verify by reading the todo:

```python
get {"path": "todo/get", "id": "<todo id>", "view": "tree"}
# → todo + the spawned job under it (job rendered with ⚙ marker)
```

## How long until the job appears? (and what `prio` means)

Minting is **not instant**. The minter is one pass inside the worker's
sequential SYS cycle, so a new executor todo waits for the whole cycle to
come round: typically one cycle, observed **15–18 minutes** on prod —
minutes, not seconds. Until then the todo sits `STATUS:open` with no child;
that is normal. Once minted, the parent carries a `job-minted` event and the
child job sits under it. A todo still unminted after ~30 minutes is a stalled
mint, not latency: it surfaces on `search {"t": "todo", "view": "attention"}`
under "Executor todo, no job minted".

`prio` is **ascending — lower is hotter**: 1 = chat/preempt, 2 = cron,
5 = default (migration `0014_refs_prio.sql`). `prio=8` is *colder* than the
default and will not expedite anything; and no `prio` shortens the mint wait,
it only orders claims among queued jobs.

## What gets rejected at mint time?

An unknown `meta.executor` / `meta.job_type`, or a job_type incompatible
with the chosen executor, is skipped — the todo stays open, no job mints.
Ask a human operator to check the worker log for the reason
(`docs/runbooks/minter-ops.md`).

## Toolpath — failed job, decide next move

A failed job tags the parent todo `child-failed:<job_id>` (the
failure bubble). The doable view excludes parents with that
tag, so they don't keep getting re-picked. asa-bot reads
`view='attention'` (see `precis-todo-tree-help`), sees the stuck
parent, decides:

```python
# Read the failure context.
get {"path": "todo/get", "id": 98}  # ancestry + tags
get {"path": "job/get", "id": 143}  # status + job_event chunks
# the chunks tell you what claude saw before failing.

# Option A — same executor, fresh attempt.
create {"path": "todo/tag", "id": 98, "remove": ["child-failed:143"]}
destroy {"path": "job/delete", "id": 143}
# A fresh job mints on the next tick because the "no existing
# child job" check now passes.

# Option B — switch executor (once we have more than claude_inproc).
# Edit the parent's meta.executor, then clear + delete as above.

# Option C — ask the owner.
create {"path": "todo/put", "parent_id": 98, "text": "Job jo143 failed with X — retry / switch / skip?", "tags": ["ask-user"], "meta": {"auto_check": {"type": "discord_reply_received", "ask_message_id": "<discord msg id>"}}}
create {"path": "message/put", "target": "discord/<guild>/<channel>/<thread>", "text": "Hey, td98 needs your call: ..."}

# Option D — give up.
create {"path": "todo/tag", "id": 98, "add": ["STATUS:won't-do"]}
```

**The substrate does not auto-retry.** Every retry is a deliberate
move — asa-bot or human pulls the lever each time.

## The executor / job_type registry

Job_types pair with a compatible executor at submit — see the
compatibility table in `precis-job-help`. An incompatible pairing is
rejected at mint time (above), not silently coerced.

## See also

- [[precis-job-help]] — the job surface
- [[precis-fix-gripe-help]] — reading existing `fix_gripe` jobs (lane OFF)
- [[precis-auto-todo-help]] — the child_job_succeeded evaluator
- [[precis-todo-tree-help]] — the todo tree shape
