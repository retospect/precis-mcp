---
id: precis-inner-life-help
family: memory
title: precis — thought and state tag conventions
summary: record thoughts, state, speculative connections and interests as tagged memories; search, review and edit them explicitly
answers:
  - how do I capture a fleeting thought or internal-state note?
  - how do I update a living state document?
  - how do I find old thoughts and interests?
  - how do I review a speculative connection?
applies-to: memory/put, memory/get, memory/edit, memory/tag, search t=memory
tags: [drafting, workflow]
kinds: [memory]
status: active
---

# Record thoughts and state as tagged memories

Use ordinary memory records with explicit tags. A thought is a fragment;
a state document records a current account; an interest names a recurring
topic. Search these tags when the task needs that context.

## Tag taxonomy

| Tag | Use |
|---|---|
| `internal-state` | A living state document |
| `internal-thought` | A thought fragment |
| `DREAM:speculative` | A connection that still needs verification |
| `interest:<topic>` | A recurring interest |
| `changed-mind:<topic>` | A dated change of view |

## Capture a thought

```python
create {"path": "memory/put", "text": "<thought, context, evidence and UTC date>", "title": "<short distinguishing claim>", "tags": ["internal-thought", "SPACE:personal"]}
```

The body is stored exactly. Omit `title` to derive it from the first
nonempty line. Keep the subject explicit so a later reader can understand
the fragment without the original conversation.

## Update the state-of-self doc

Search before writing to find the current document. Edit that record for
an incremental refinement; create a separately dated record when preserving
two distinct accounts matters.

```python
search {"t": "memory", "tags": ["internal-state", "SPACE:personal"], "view": "index"}
get {"path": "memory/get", "id": "me<state>", "view": "meta"}
create {"path": "memory/edit", "id": "me<state>", "old": "<unique exact passage>", "new": "<current account>", "expect": "<hash from meta>"}
get {"path": "memory/get", "id": "me<state>", "view": "full"}
```

## Find older items

```python
search {"t": "memory", "tags": ["internal-thought", "SPACE:personal"], "limit": 100, "offset": 0}
search {"t": "memory", "tags": ["interest:<topic>"], "q": "<question>"}
search {"t": "memory", "tags": ["DREAM:speculative"], "q": "<topic>"}
```

`tags` requires every supplied tag to match. Use `limit` and `offset` for
a bounded listing; add `q` to search the matching records.

## Promote a dream

Check the proposed connection against evidence. Rewrite it as a scoped
claim with a source and UTC date before removing its speculative label.

```python
create {"path": "memory/edit", "id": "me<N>", "old": "<speculation>", "new": "<verified claim, scope and evidence>"}
create {"path": "memory/tag", "id": "me<N>", "remove": ["DREAM:speculative"], "add": ["internal-thought"]}
```

## Write future-facing items so they're actionable

Include the trigger, concrete next action, and reason with a verifiable
source address. Name the subject instead of leaving a dangling pronoun.
Put work requiring follow-through on its owning task.

## Bulk review old fragments

Read each fragment and preserve any still-true claim before retiring it.
Use `memory/delete` explicitly and name a live memory in `replaced_by`
when one record replaces another. Read changes with `view='history'`.

## See also

- [[precis-memory-help]] — supported memory doors
- [[precis-tag-help]] — add and remove tags
- [[precis-search-help]] — search modes and filters
