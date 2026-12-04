---
id: precis-agentlog-help
family: work
title: precis — the agentlog kind (run attribution + touch graph)
summary: agentlog — one record per agentic run; the assembled prompt plus `touched` links to every chunk it wrote; walk a suspicious chunk back to its run
answers:
  - which agent run wrote or touched this chunk?
  - what does an agentlog record carry, and how long is it kept?
applies-to: agentlog/get, agentlog/search; PRECIS_CURRENT_AGENTLOG; /agentlogs web tab
status: active
tags: [troubleshooting]
kinds: [agentlog]
---

# precis-agentlog-help — the `agentlog` kind

An **agentlog** is a *run-attribution record*: one row per agentic run
(a `plan_tick` coroutine, an operator-requested change, a chat
follow-up) that touched the corpus. It answers **"this chunk looks
wrong — who wrote it, and what were they told to do?"** by storing the
full assembled prompt (`meta.prompt`, system + user verbatim), the
model + source + owning `todo`/`job` (`meta.model`, `meta.source`,
`meta.parent_ref_id`, `meta.job_ref_id`), and a **`touched` link to
every chunk the run wrote or moved** — the draft reader's Connections
surface shows "written by run N".

It is the structural twin of `alert`: numeric-id, machine-produced,
**not embedded** (body in `title` + `meta`), so it never reaches
semantic search. Where an alert is a *condition*, an agentlog is a
*run*; the link graph carries the many-to-many.

## Shape

```
agentlog                         # numeric id, NOT embedded
title='plan_tick #<todo> (<model>)'
meta.source='plan_tick' | 'operator' | 'chat'
meta.model='opus' | 'sonnet' | ...   # the REQUESTED name (tier/pin)
meta.model_actual='claude-sonnet-5-5' | ...   # the id the router dispatched
meta.models_used=['claude-sonnet-4-5-20250929', ...]  # exact versioned ids
        # (claude_agent runs only, from the stream result's modelUsage)
meta.prompt='<full assembled system+user prompt>'
meta.parent_ref_id=<owning todo>     meta.job_ref_id=<the tick's job>
meta.started_at / ended_at / status
tags=[agentlog-source:<source>]
links: agentlog --touched--> <draft chunk>
```

`touched` is **symmetric, no inverse** (like `related-to`): surfaced
from either end. The bulky LLM *transcript* stays on the owning job —
the agentlog is one hop from it via `meta.job_ref_id`.

## Producer side (machinery only)

Runs write agentlogs through `precis.agentlog`: `open_log` at run
start, **`PRECIS_CURRENT_AGENTLOG`** threads the id to the run's
subprocess (the MCP server inside reads it and attributes every draft
write/move), `finalize_log` stamps run-end state. `plan_tick` already
does all of this — a new agentic write path gets attribution by
opening a log and setting the env var. `stamp_result_meta(store,
log_id=, res=)` writes the resolved-model ids (`meta.model_actual`,
`meta.models_used`) from the run's `LlmResult`; `meta.model` is only the
requested tier/pin. An OSS tool loop also calls `stamp_dispatched_model`
before its first tool write, so `meta.model_actual` is already set on a run
that is still going; `models_used` arrives only at run end.

## Reading (agent side)

Agentlog handles use **`ag`**, not `jo`: `get {"path": "agentlog/get", "id": "ag42"}` reads
agentlog 42, equivalent to `get {"path": "agentlog/get", "id": 42}`. A `jo42`
handle asks for **job** 42; it cannot read agentlog 42. Ref IDs share a
global sequence, so an agentlog and its owning job have different IDs.
To read the owning job's transcript, first read the agentlog, then use
its **`meta.job_ref_id`** with `get {"path": "job/get", "id": "<job_ref_id>"}`.
If no `job_ref_id` is present, do not invent a job handle from the
agentlog's ID. A wrong-kind NotFound naming a live agentlog is recovered
with the reported `ag…` handle, not by retrying `jo…`.

```
get {"path": "agentlog/get", "id": "ag42"}                    # one run, kind inferred from ag
get {"path": "agentlog/get", "id": 42}         # same run, explicit kind
get {"path": "agentlog/get", "id": "/recent"}  # recent runs, newest-first
get {"path": "agentlog/get", "id": "/traces", "since": "90d", "searched_kind": "memory"}
                                  # search traces, excluded from /recent
get {"path": "agentlog/get", "id": "/scope?since=24&role=builder"}
                                  # slice-scope would-refuse ledger
                                  # (td575705 G1): observe-mode marks +
                                  # enforced refusals, grouped by
                                  # role/rule/verb/kind — filters since,
                                  # role, rule, verb, kind, page_size
search {"t": "agentlog", "q": "..."}    # lexical over run titles
search {"t": "agentlog", "link": "dr42995"}  # runs linked to that ref — the
                                    # touched edges included, so this is
                                    # "which runs wrote this draft/chunk"
                                    # (a dc… chunk handle resolves to its
                                    # owning ref); q= never matches handles
tag / link / delete                 # classify / relate / prune
```

No `agentlog/put` / `agentlog/edit` — agentlogs are opened by run machinery, not
hand-authored.

## Lifecycle / GC

The sweeper (`gc_stale_logs`) reaps agentlogs past
`PRECIS_AGENTLOG_RETENTION_DAYS` (default 30): `touched` links go —
they're pure attribution — but **never the chunks** (append-only).
The ref is soft-deleted, kept for forensics.

Search calls append one best-effort `meta.trace='search'` row after the
page is built, with query, mode, kinds, view, current agentlog session and
up to 50 pre-cut candidates (`candidates_total` keeps the uncapped count).
Reading that row shows lexical ranks, semantic distances, fused ranks,
cut reasons and whether each candidate rendered. Traces create no chunks
or derived work and never alter search output. They have their own
retention window (default 60 days), physically deleted by the same sweeper
to bound storage rather than retained as tombstones. To change the window
or switch trace writes off, ask a human operator (recipe:
`docs/runbooks/agentlog-search-traces.md`).

## Web

`/agentlogs` lists recent runs by source; `/agentlogs/{id}` shows one
run's prompt + touched chunks + the transcript link. A touched chunk
shows an `agentlog:N` Connections chip on the draft reader.

## See also

- [[precis-alert-help]] — the structural twin: a condition, not a run
- [[precis-job-help]] — the owning job's full transcript, one hop from
  `meta.job_ref_id`
