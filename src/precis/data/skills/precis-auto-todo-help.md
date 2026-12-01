---
id: precis-auto-todo-help
family: work
title: precis — wait-for-condition todos via meta.auto_check
summary: wait-for-condition todos — SQL-checkable evaluators, parking leaves, auto-resolve, timeouts
answers:
  - how do I make a todo that waits for a condition instead of being claimed immediately?
  - what evaluators are available for meta.auto_check?
  - how do I make a leaf wait for a child job to finish before it's doable?
  - how do I schedule a todo to wake up at a specific time?
applies-to: put (kind='todo' with meta.auto_check); precis worker --only auto_check
status: active
tags: [workflow]
kinds: [todo, job, message]
---

# precis-auto-todo-help — wait-for-condition todos

A todo can be a leaf that the agent *parks* until a SQL-checkable
condition flips. The worker polls every cycle; when the condition
holds it flips the leaf to `STATUS:done` and appends an
`auto-resolved` event. When the optional `timeout_at` is in the
past, the worker flips to `STATUS:auto-timeout` instead (so the
nursery sweep surfaces the abandoned wait for triage).

The mechanism is one JSON dict on the existing
`refs.meta` column — no schema work needed.

A parked leaf stays parked: `meta.auto_check` opts the write out of
the parented-put `llm_tier='opus'` default (`precis-todo-tree-help`'s
"silently auto-dispatch" note), so an `auto_check` leaf is never a
`plan_tick` dispatch candidate — it sits inert until its evaluator
flips it. No `llm_tier: None` boilerplate needed.

```python
put(
    kind="todo",
    text="[auto] wait for paper 10.x/y1 ingested+indexed",
    parent_id=98,
    meta={
        "auto_check": {
            "type": "paper_ingested",
            "doi": "10.x/y1",
        }
    },
)
```

The handler validates the `type` against the registered evaluators
at write time, so a typo lands as an error, not a silently-broken
leaf. The parenting kwarg is `parent_id` (`args={'parent_id': N}` on
the slim schema) — `parent`, the link rel's name, is the near-miss
spelling and reads as `parent_id`.

## Evaluator catalogue

| `type` | Resolves true when | Required args |
|---|---|---|
| `paper_ingested` | Paper actually ingested — a `paper` ref with the given identifier exists and has ≥1 embedded *body* chunk (`ord >= 0`); a metadata-only stub's card chunks (`ord < 0`) don't count | one of `doi` / `arxiv` / `s2` / `pubmed` |
| `discord_reply_received` | A memory tagged `replied-to:<ask_message_id>` exists | `ask_message_id` |
| `time_past` | `now() >= at` (ISO 8601 timestamp) | `at` |
| `tag_present` | At least one live ref carries the given tag | `tag` (optional `kind` to narrow) |
| `ref_done` | The named record carries `STATUS:done`. Other statuses leave the todo waiting | `ref` (a live record handle such as `gr123`, checked at write time) |
| `child_job_succeeded` | A non-deleted child `kind='job'` of *this leaf* hits `STATUS:succeeded`. Auto-injected by the dispatch worker when a writer sets `meta.executor` but no `auto_check` (Slice 5) | none — scoped to the calling leaf's children |
| `derived_job_succeeded` | A `kind='job'` this leaf `requested` (link, ADR 0044) hits `STATUS:succeeded`. The compute-lane twin of `child_job_succeeded` for a *derived* build (DFT relax / route / compile) that parents on its subject artifact, not the leaf — so it's reached by the `requested` link, not by walking children. Auto-injected by the dispatch when the requester is named (e.g. relax `requested_by=<todo>`) | none — follows the leaf's `requested` links |
| `all_child_findings_resolved` | Every direct `kind='finding'` child of this leaf reaches a terminal state (`STATUS:established` / `dead_chain` / `multi_candidate`) — `tracing` and `acquiring` block the close. Closes lit-hunt todos in the planner-coroutine cascade | none — walks the leaf's own finding children |
| `placement_legal` | The PCB design's latest persisted placement has every instance placed, no courtyard overlaps, and every courtyard inside the board outline (pcb-guided-place-route Slice 10) | `pcb` (slug or ref id) |
| `route_complete` | Every net on the PCB design's board is `pcb_routes.status='realized'` — none `unrouted`/`sketched`/`failed`; `None` (leaf stays open) when the design has no nets or no route run yet | `pcb` (slug or ref id) |
| `netlist_drc_clean` | The PCB design's latest persisted geometric-DRC run has zero unwaived `severity='error'` findings (`warn` and waived errors don't block); `None` (leaf stays open) if DRC has never run or the run predates the board's last edit | `pcb` (slug or ref id) |
| `checklist_clean` | Every *blocking* item of the named checklist is settled on the target (current `pass`/`n/a`/`waived` verdict, or a live tool checker reading `pass`) with no `fail`; `None` while any blocking item is not checked, stale, its checker cannot run, or the checklist is not assigned. Advisory items never block. See precis-checklist-help | `checklist` (name), `target` (`'<kind>:<slug>'`) |

All shapes accept two optional fields: `timeout_at` — when the
timeout passes before the evaluator resolves, the leaf flips to
`STATUS:auto-timeout` rather than resolving, and no further
evaluation happens; and `on_resolve: 'done'|'open'` — what
resolution does (`'done'` completes the leaf, `'open'` wakes it —
see Pattern 3). Evaluator arguments are checked at `put` time where
the evaluator can (`paper_ingested` refuses a spec with no
`doi`/`arxiv`/`s2`/`pubmed` — a `paper: 'pa…'` ref id is NOT an
identifier); a row that slips through is parked `STATUS:auto-timeout`
with a `spec-error` event on its first pass.

## Pattern 1 — wait on the ingest pipeline

A discovery worker finds three DOIs, queues each for ingest, then
parks consumer work behind them:

```python
for doi in ["10.x/y1", "10.x/y2", "10.x/y3"]:
    put(kind="paper", args={"doi": doi})  # queue ingest
    wait = put(
        kind="todo",
        parent_id=98,
        text=f"[auto] wait for paper {doi} ingested+indexed",
        meta={
            "auto_check": {
                "type": "paper_ingested",
                "doi": doi,
                # Surface stalled fetches after a week.
                "timeout_at": "2026-06-20T00:00:00+00:00",
            }
        },
    )
    link(kind="todo", id=108, target=f"todo:{wait.id}", rel="blocked-by")

tag(kind="todo", id=103, add=["STATUS:done"])  # discovery is done
```

The consumer leaf (`td108`) drops out of `view='doable'` until every
linked `wait` resolves.

## Pattern 2 — ask the owner on Discord

```python
msg = put(
    kind="message",
    text="Owner: should §3 cite Tanaka 2024, or skip?",
    target="discord/<guild>/<channel>/<thread>",
)

ask = put(
    kind="todo",
    parent_id=98,
    text="Decide: cite Tanaka 2024 in §3 — asked the owner",
    tags=["ask-user"],
    meta={
        "auto_check": {
            "type": "discord_reply_received",
            "ask_message_id": str(msg.id),
            "thread": "discord/<guild>/<channel>/<thread>",
        }
    },
)

link(kind="todo", id=consumer_leaf, target=f"todo:{ask.id}", rel="blocked-by")
```

The chatter side detects the owner's in-thread reply and stamps a
memory `replied-to:<msg_id>`; the auto-check worker resolves the
ask on the next tick.

## Pattern 3 — snooze / scheduled wake (`on_resolve: 'open'`)

A leaf that should re-surface next week: park it with a
`waiting-for:*` tag (drops it out of `doable`) and let the wake
clear the park:

```python
put(
    kind="todo",
    text="Revisit the API rate-limit decision",
    tags=["waiting-for:2026-06-20"],
    meta={
        "auto_check": {
            "type": "time_past",
            "at": "2026-06-20T09:00:00+00:00",
            "on_resolve": "open",
        }
    },
)
```

`on_resolve` picks what resolution means: `'done'` (the default)
completes the leaf; `'open'` **wakes** it — STATUS flips to `open`,
every `waiting-for:*` tag is dropped (so it re-enters `doable`), and
the spec is consumed (fire-once; re-snoozing is a fresh `auto_check`
write). Works with every evaluator, not just `time_past` — e.g.
"when the paper is ingested, wake the reading task" reads better than
done-flipping a fake wait-leaf. `ask-user` / `halt` / `child-failed`
parks are deliberately NOT cleared by a wake.

## Pattern 4 — wait for a child job to succeed (Slice 5)

Mostly written by the dispatch worker automatically. When you
write a todo with `meta.executor` set and no `meta.auto_check`,
the dispatch worker auto-injects this:

```python
put(
    kind="todo",
    text="Diagnose gripe:42",
    parent_id=engineering_hygiene_strategic,
    meta={
        "executor": "claude_inproc",
        "job_type": "diagnose_gripe",
        # auto_check auto-injected by dispatch worker:
        # 'auto_check': {'type': 'child_job_succeeded'}
    },
)
```

You can write it explicitly to make the wait visible:

```python
meta = {
    "auto_check": {"type": "child_job_succeeded"},
    "executor": "claude_inproc",
    "job_type": "diagnose_gripe",
}
```

When the dispatched job hits `STATUS:succeeded`, the parent flips
to `STATUS:done`. When the job *fails*, the parent gets a
`child-failed:<job_id>` open tag instead — see `precis-job-help`.
The `auto_check` doesn't resolve on failure; the bubble flag is
the signal that the parent needs human (or asa-bot) attention.

## Running the worker

```sh
precis worker --only auto_check            # drain alone
precis worker                              # default cycle includes auto_check
```

The pass is cheap — SQL-only, no LLM, no embeddings — so it runs
in the default rotation. Polling cadence matches the worker's
`--idle-seconds` (default 2s for active cycles, longer when idle).

## See also

- [[precis-todo-tree-help]] — the tree itself
- [[precis-tags]] — STATUS / PRIO / open tag rules
- [[precis-relations]] — blocked-by + note-for links
