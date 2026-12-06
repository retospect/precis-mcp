---
id: precis-link-reason-help
family: core
title: precis — explain the contribution of a typed link
summary: write a memory link note; distinguish the edge's contribution from endpoint titles and preserve direction
answers:
  - what do I write in note when linking memories?
  - what is the reason for an edge?
  - how do I explain a scoped disagreement?
applies-to: memory/link note; reason on kinds declaring it
tags: [verbs, addressing]
status: active
scope: write
---

# Explain the edge's contribution

Memory links accept `note` as text. It renders with the stored relation
and endpoints in `view='links'`. Use it for information the titles and
relation alone do not convey.

## What do I write in reason=?
## What is a reason for?

Name which result supports which premise, under what conditions, or how
the two claims differ. Keep the direction clear: a note on A→B explains
that relationship without inventing reciprocal usefulness.

```python
create {"path": "memory/link", "id": "me42", "target": "me5", "relation": "cites", "note": "me5 records the measurements behind the temperature bound"}
```

For kinds that declare `reason`, use their documented argument. On
`finding/link` and `todo/link`, `note` is an alias for `reason` and must
agree with any separately supplied reason. Memory uses `note` directly.

## What if I have nothing to add?

Omit the note when the relation and titles explain the connection. When
the connection is unresolved, check the evidence before linking; a blank
note does not establish the claim's truth.

## Explain a scoped disagreement

Read both claims and their sources. State the differing conditions in
the note, then choose a registered relation matching the judgment.

```python
create {"path": "memory/link", "id": "me73", "target": "me5", "relation": "disputes", "note": "the reported bound applies to bulk material; this claim concerns a surface"}
```

Record a longer investigation in a memory body or the owning task. Keep
the source addresses and UTC review date where the reader can verify them.

## Backfill missing reasons

Read one memory's stored links and follow both endpoints before adding a
present-day rationale. Re-link the exact source, relation and target with
the verified `note`:

```python
get {"path": "memory/get", "id": "me42", "view": "links"}
create {"path": "memory/link", "id": "me42", "target": "me5", "relation": "cites", "note": "<verified contribution>"}
```

Never invent the original writer's intent. Preserve an uncertainty when
the evidence does not settle it.

## See also

- [[precis-link-help]] — link arguments and removal
- [[precis-relations]] — relation meanings
- [[precis-memory-help]] — memory reads and writes
