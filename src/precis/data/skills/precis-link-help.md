---
id: precis-link-help
family: core
title: precis — the link action (typed edges between refs)
summary: the <kind>/link action of create — typed directional edges between refs, target addressing, idempotency
answers:
  - how do I record that one ref cites, supports, or blocks another?
  - how do I point target= at a specific block of a paper instead of the whole ref?
  - how do I remove a link I added earlier?
  - how do I link two refs at creation time instead of with a separate call?
applies-to: the create tool, path <kind>/link (every kind that supports it)
tags: verbs, addressing
status: active
scope: write
---

# precis-link-help — typed edges between refs

`<kind>/link`, sent through `create`, creates or removes a directional, typed edge from one ref to
another. The relation vocabulary (`cites`, `blocks`, `contradicts`,
…) lives in `precis-relations`; this skill documents the action.

## Connect one ref to another
## Add a typed edge between two refs
## How do I record that ref A cites ref B?

Memory links take one source, a registered relation and one existing readable
target. The optional `note` explains the edge's contribution. Reads show the
edge from both endpoints, using the inverse relation where registered.

```python
create {"path": "memory/link", "id": "me42", "target": "me5", "relation": "cites", "note": "source for the scoped claim"}
```

`rel` is an alternative spelling of `relation`; pass only one. Repeating
the same edge updates its note. Use a typed relation that states the role.

## Address the other end of the edge
## What does target= take?
## How do I point at a block of a paper, not the whole paper?

A target is a universal handle or `kind:identifier[~selector]`. Among
file-backed kinds, only the `python` and `md` indexes require slug
addresses. Stored `markdown`, `plaintext`, and `tex` refs accept
`md<N>`, `pl<N>`, and `tx<N>` handles, respectively.

```text
pa5                                # a paper by handle
pc38                               # block 38 of that paper by handle
td158                              # a todo by handle
sk484247                           # a skill anchor by handle
patent:ep4123456a1                 # DOCDB fetch key, kind: prefix required
md42                               # a stored markdown file by handle
markdown:notes/foo.md
markdown:notes/foo.md~intro        # block in a file
```

A handle (`pa5`, `pc38`) self-identifies its kind. The `kind:identifier`
form needs the `kind:` prefix — slug shapes overlap across kinds and the
parser won't guess.

## Remove an edge I added earlier
## Drop a link between two refs
## Undo a link

For memory, name the exact source, relation and target and pass `remove=true`:

```python
create {"path": "memory/link", "id": "me42", "target": "me5", "relation": "cites", "remove": true}
```

Other kinds declare their own removal argument; many use `mode='remove'`.

## Link several sources to one target (fan-in)
## Link many refs to the same target at once

```python
create {"path": "todo/link", "id": [101, 102, 103], "target": "td200", "rel": "blocks"}
```

One call, one transaction, one summary line — the batch supported by todo and other kinds declaring fan-in. A bad id rolls
the whole call back. `mode='remove'` takes the same id list.

## Arguments

| Arg | Type | Default | Meaning |
|---|---|---|---|
| `path` | str | required | `<kind>/link`; the kind is that of the source ref. |
| `id` | str / int / list | required | Source ref id. A list links every id to the one `target=`/`rel=` (fan-in, ≤50), one transaction, one summary line — numeric-ref kinds only (`gripe`, `todo`, `alert`); memory accepts one source. |
| `target` | str / int | required | An existing readable target. Other kinds may resolve `kind:identifier[~selector]`; memory accepts record handles and registered aliases. |
| `rel` | str | kind-specific | Relation slug (see `precis-relations`); required on memory, also spelled `relation`. |
| `mode` | str | `add` | Other kinds: `add` or `remove`. Memory uses boolean `remove` instead. |
| `reason` | str | — | The edge's why (`links.meta.reason`), on kinds whose `link` takes `meta=` (finding/paper/taxon/todo/gripe — except `rel='parent'`, which is a virtual edge with nowhere to store it). `'.'` marks reviewed-obvious; a sentence records what the edge adds beyond what the row already shows. A `considered` edge carries its why inside the verdict block (`meta`), not `reason=`. |
| `note` | str | — | Memory stores this text on the edge. An alias for `reason=` on `finding` and `todo`. It errors when it disagrees with `reason=` or `meta['reason']` and is refused on `mode='remove'`. Todo also refuses it on the virtual `rel='parent'` edge and on fan-in `id=[...]`. `structure` has its own `note=` for provenance (`meta.note`). |

## Record that a candidate was considered and rejected

State the scoped judgment and supporting evidence in memory prose. If a
registered relation fits between existing readable records, add it with a
note explaining the scope of the judgment.

## Link at creation time instead

When a fresh ref ships with one outbound edge, attach it on the
`<kind>/put` call rather than a follow-up `<kind>/link`:

```python
create {"path": "memory/put", "text": "Counter-evidence to the scoped claim.", "link": "me5", "rel": "disputes"}
```

For memory, `link` names one existing readable record and `rel` defaults
to `related-to` on creation. See [[precis-relations]] for relation meanings.

Use `<kind>/link` directly for removal, for second edges, or when adding
to a ref that already exists.

## Block-level link to a paper paragraph

```python
create {"path": "finding/link", "id": 42, "target": "pc38", "rel": "cites"}
```

A chunk-pinned `qualifies` from a setup note marks the conditions a
result holds under ([[precis-read-paper]]).

## Workflow blocker between tasks

```python
create {"path": "todo/link", "id": 158, "target": "gr7", "rel": "blocks"}
```

## Verify an edge against its endpoints

Read both endpoints before creating or revising a memory link. State the
edge's contribution in `note` and check `view='links'` after the write.

## Reparent a todo (`rel='parent'`)

Todos form a tree. `rel='parent'` places one todo under another;
`mode='remove'` lifts it back out to a top-level root. The `parent`
relation applies to `todo`.

```python
create {"path": "todo/link", "id": 141, "target": "td158", "rel": "parent"}  # move 141 under 158
create {"path": "todo/link", "id": 141, "rel": "parent", "mode": "remove"}  # detach 141 to a root
```

A move that would form a cycle or nest deeper than the tree's depth
cap is rejected. The current parent shows under `## parent` in
`get {"path": "todo/get", "id": 141, "view": "links"}`. See `precis-todo-help` for
the full tree workflow.

## Read links on cached provider answers

YouTube (`yt`), web (`wb`), websearch (`wx`), perplexity-research (`rr`),
and perplexity-reasoning (`rz`) answers carry record handles. Open a
handle with `get {"path": "websearch/get", "id": "wx123", "view": "links"}` for inbound and outbound
edges, or use `extent='fisheye+1hop'` to see the linked neighbours.
The default cached read includes a Links section when edges exist.

## Machine-written edges on finding and taxonomy writers

On kinds with machine-writer admission, a write under a machine-writer context (trust origin `generated`/
`computed` with a model identity — a gardener/mesher/scout pass, not a
plain agent `link` call) is gated at the link admission itself:

- `related-to` / `see-also` are refused — human-only.
- Structural rels (`specialises`/`generalises`, `part-of`/`contains`,
  `instance-of`/`has-instance`) are never direct writes: a call carrying
  the evidence contract below with live passage pins files a gardener
  proposal. The judge sees the pinned passage text. The receipt names
  the pending review. Missing or unavailable evidence is refused
  `machine-edge-structural` (gr723211).
- Other rels need a passage pin in `meta.evidence`, the
  annotation `meta.{model,prompt_version,run_id,why}`, and — unless the
  rel is stance/provenance (`supports`, `disputes`, `qualifies`,
  `derived-from`, `establishes`, `corroborates`, `refines`, `explains`) —
  endpoints past the `+recall` distance floor.
- `explains` is claim hub → claim hub only and routes through
  `taproot.hub.link_claims`; it carries no evidence pins itself.

A passage pin can be a chunk handle such as `pc<N>` or a single
ordinal on an exact cache ref such as `wb<N>~0`, `wx<N>~0`, `rr<N>~0`
or `yt<N>~0`. See [[precis-finding-help]] for finding evidence and
writer annotation.

The same annotation rides `create {"path": "finding/put", "title": "<claim>", "meta": {"model": "<model>", "prompt_version": "<version>", "run_id": "<run>", "why": "<why>"}}` when a writer
mints the claim itself — [[precis-finding-help]] §the writer
annotation.

## See also

- [[precis-relations]] — relation vocabulary, per-kind constraints
- [[precis-link-reason-help]] — what to write in reason=
- [[precis-memory-help]] — memory links and retirement
- [[precis-put-help]] — link= on creation
- [[precis-tags]] — tags vs links — when to reach for which
- [[precis-overview]] — tools, paths and address grammar
