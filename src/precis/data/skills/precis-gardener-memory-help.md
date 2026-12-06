---
id: precis-gardener-memory-help
family: memory
title: precis — review memory claims and preserve their evidence
summary: verify memory prose, classify disagreements, repair exact passages and review retirement explicitly
answers:
  - how do I review a memory claim?
  - how do I repair a stale memory safely?
  - where do I record evidence for a memory review?
applies-to: memory/get, memory/edit, memory/link, memory/delete
tags: [workflow, troubleshooting]
kinds: [memory]
status: active
---

# Review memory claims against their evidence

Treat a recalled claim as something to verify. Read the current memory,
its stored links and each evidence source before proposing a correction.
For conflicting routes, use [[precis-fix-memory-gripe-help]].

## Read the current claim and its neighbours

```python
get {"path": "memory/get", "id": "me<N>", "view": "full"}
get {"path": "memory/get", "id": "me<N>", "view": "meta"}
get {"path": "memory/get", "id": "me<N>", "view": "links"}
get {"path": "memory/get", "id": "me<N>", "view": "fisheye", "depth": 2}
```

Check the claim's subject, scope, date and source. Follow every evidence
handle needed to settle it. A matching title alone does not establish truth.
Preserve quoted evidence and distinguish verified current state from dated
events. Ask before changing a human-origin record.

## Correct a verified error

Read the metadata hash, choose a unique exact passage, and change only that
claim. Use `expect` to refuse a concurrent change:

```python
create {"path": "memory/edit", "id": "me<N>", "old": "<unique exact passage>", "new": "<verified claim, scope, evidence and UTC date>", "expect": "<hash from meta>"}
get {"path": "memory/get", "id": "me<N>", "view": "full"}
get {"path": "memory/get", "id": "me<N>", "view": "history"}
```

Put the investigation and replay result in the owning gripe or task. Replay
the original searches and reads after the repair. Preserve both routes and
the still-true claims they reached.

## Preserve claims before retiring a record

Search for an existing home before creating a replacement. Move still-true
claims and evidence first; inspect incoming and outgoing links explicitly.
When a live memory replaces another, retire the old record with
`replaced_by` naming the survivor. For a useful record with several claims,
use [[how-to-split-memory]].

```python
destroy {"path": "memory/delete", "id": "me<old>", "replaced_by": "me<survivor>"}
```

## Work a memory-review todo

Read the question and evidence, check the current revision, and record what
was verified in the owning task. If the evidence does not settle the claim,
ask the specific unresolved question. Keep the memory unchanged until its
truth and authority are established.

## See also

- [[precis-memory-help]] — supported memory doors
- [[precis-fix-memory-gripe-help]] — route replay and disagreement repair
- [[how-to-split-memory]] — preserve claims while splitting a long record
