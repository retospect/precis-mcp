---
id: precis-architecture-help
family: core
title: precis — memory search, review and lifecycle in quick answers
summary: memory retirement and restoration, review dates, tagged thoughts, search modes, SPACE scoping, recorded history and gripe↔todo wiring
answers:
  - is there a hard cap or forced pruning on memories?
  - what happens when a thread note expires?
  - what keeps a memory from being pruned or decayed?
  - how do dreams and dream consolidation work?
  - how does search rank memories?
  - how does SPACE: scoping work on memories?
  - what is append-only in precis — what can never be lost?
  - how do gripes and todos relate?
  - where can I read operator switches — settings, cadences, dark switches?
applies-to: get/search/tag (kind='memory'), the gripe/todo lifecycle, cache-backed kinds
tags: [orientation]
status: active
---

# precis-architecture-help — the memory and retention architecture, fast

Quick answers to the recurring "how does precis hold, rank and retire
knowledge" questions — each names the exact tag, verb or view, then the
skill that owns the detail. Verbs and kinds: [[precis-overview]].

## Is there a hard cap or forced pruning on memories?

Memories are durable records. Retire a record explicitly through
`memory/delete`; restore it with `restore=true`. Tags and edges remain
available after restoration. → [[precis-memory-help]]

## What happens when a thread note expires?

Treat an expiry date as a review cue. Read the current claim and evidence,
preserve still-true information, then edit or retire it explicitly.
`meta.expires` stores the date supplied by the writer.

## What keeps a memory from being pruned or decayed?

Use tags to find records and explicit retirement to manage their lifecycle.
For example, `pinned` can be a searchable tag:

```python
create {"path": "memory/tag", "id": 42, "add": ["pinned"]}
```

Cache retention is described in [[precis-cache]].

## How do dreams and dream consolidation work?

Use `DREAM:speculative` to label an unverified connection. Verify the claim
and its evidence before promoting or consolidating it.

```python
search {"t": "memory", "tags": ["DREAM:speculative"], "q": "<topic>"}
```

Manual consolidation: [[precis-self-consolidation-help]].

## How does recall rank memories?

Search supports `words`, `meaning` and `both` modes. It renders the
matching records as an index, full text, summary or keywords. Meaning
search requires a configured embedder; a words-only fallback is reported.
Use `view='fisheye'` to inspect stored graph neighbours.
→ [[precis-fisheye-help]] · [[precis-memory-help]]

## How does SPACE: scoping work on memories?

Creation adds `SPACE:research` unless the supplied tags include a `SPACE:`
value. Scope a search explicitly with `tags=['SPACE:repo-dev']`, for example.
Count all matching records with `count=true`, or group by namespace with
`count='SPACE'`. → [[precis-tags]] · [[precis-memory-help]]

## What is append-only in precis?

A memory's `view='history'` exposes its recorded changes. Retirement keeps
the record, tags and edges for explicit restoration. Other content kinds'
chunk and cache rules are described in their own skills.
→ [[precis-delete-help]] · [[precis-cache]]

## How do gripes and todos relate?

A `gripe` is intake — friction, bugs, annoyances, filed in one line; a
`todo` is the task substrate work actually runs against. The gripe
`STATUS:` ladder (`triaged` → `fixing` → `auto_verify`/`user_verify` →
`done`) tracks fix state; the fix lands as a `job` linked `fixes` →
the gripe, and builder waves drive it with `gripe/edit` `mode="fix"`. Put open work that outlives a retired thread into an explicit todo. → [[precis-gripe-help]] ·
[[precis-gripe-loop-help]] · [[precis-todo-tree-help]]

## Where can I read operator switches — settings, cadences, dark switches?

In the deployment, not the corpus: per-service switches (a cadence lit or
dark, a sweep's dry-run lever) are set by the operator. Read the live set
with `get {"path": "job/get", "id": "/settings"}` ([[precis-job-observe-help]]
§"Is a live switch set? — /settings") — there is no agent write verb.
Per-record values an agent can write include memory `meta.expires`
and `meta.until` on a parked gripe.

## See also

- [[precis-overview]] — the tools and kind table
- [[precis-memory-help]] — the full memory verb surface
- [[precis-inner-life-help]] — thought and state tag conventions
- [[precis-self-consolidation-help]] — the manual consolidation pass
- [[precis-tags]] — every closed axis and bare flag
- [[precis-fisheye-help]] — neighbourhood reads
- [[precis-cache]] — cache TTLs and `CACHE:*` freshness
- [[precis-job-observe-help]] — the `/settings` view and the other read-only job views
