---
id: precis-self-consolidation-help
family: memory
title: precis — consolidate related memories
summary: memory consolidation — episodic to semantic abstraction, cluster retirement, supersedes links
answers:
  - how do I consolidate a cluster of episodic memories into one semantic memory?
  - when should I run a consolidation pass?
  - how do I undo a consolidation I got wrong?
applies-to: memory/get, memory/put, memory/link, memory/delete, search with t="memory"
status: active
tags: workflow, verbs
kinds: memory
---

# precis-self-consolidation-help — consolidate related memories

## What consolidation does

Consolidation preserves related observations as one clearer claim. Read the
originals, verify what they share and retain evidence and qualifications.
Write the synthesis explicitly, then review and retire each original.

## The consolidation pass — step by step

1. Search for the theme and read plausible candidates in full.

```python
search {"t": "memory", "q": "<theme>", "tags": ["user:asa"], "limit": 20}
```

2. Write one synthesis with its scope, evidence and uncertainty.

```python
create {"path": "memory/put", "title": "<the shared claim>", "text": "<verified synthesis and source memory handles>", "tags": ["internal-thought", "user:asa"]}
```

3. Inspect the originals' links and update dependent prose. Link the
synthesis to its source memories with a registered relation and an
optional note before retirement.

```python
create {"path": "memory/link", "id": "me<synthesis>", "target": "me<original>", "relation": "derived-from", "note": "<what the original contributes>"}
destroy {"path": "memory/delete", "id": "me<original>", "replaced_by": "me<synthesis>"}
```

Retirement preserves tags and edges. A get of an original names and follows
the live replacement memory. Read back the synthesis and repeat the recall
query to check that the resulting claim is findable.

## When to consolidate

Consolidate repeated observations when their shared pattern is supported,
or when overlapping nodes obscure a useful distinction. Keep separate nodes
when their conditions or evidence differ.

## Anti-patterns

Avoid abstracting beyond the evidence or retiring an original before its
still-true claims and qualifications have been preserved. A source handle
in prose identifies the source; create navigation edges explicitly.

## Recovery — undoing a consolidation

Restore each original that needs to be live again:

```python
destroy {"path": "memory/delete", "id": "me<original>", "restore": true}
```

Read back its body and links. Review the synthesis and its dependants before
editing or retiring it.

## See also

- [[precis-memory-help]] — memory doors and graph conventions
- [[precis-inner-life-help]] — writing reflective memories
- [[precis-link-help]] — relation vocabulary
