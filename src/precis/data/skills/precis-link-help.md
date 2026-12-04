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

```python
create {"path": "memory/link", "id": 42, "target": "pa5", "rel": "cites"}
```

Source is the path's kind and `id`. Target is a canonical address. `rel=`
defaults to `related-to` — name a specific relation when one fits.
Re-adding the same `(source, target, rel)` is a no-op. The eye's
`+recall` rung (`precis-fisheye-help`) lists nearest unlinked
near-matches with a ready `<kind>/link` promote call per hit — the
deliberate step that turns a semantic near-match into a real edge.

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

```python
create {"path": "memory/link", "id": 42, "target": "pa5", "rel": "cites", "mode": "remove"}  # one specific (target, rel)

create {"path": "memory/link", "id": 42, "target": "pa5", "mode": "remove"}  # every edge to this target
```

With `rel=` set, `mode='remove'` deletes that exact pair. Omit
`rel=` to drop every link from source to target regardless of
relation.

## Link several sources to one target (fan-in)
## Link many refs to the same target at once

```python
create {"path": "memory/link", "id": [101, 102, 103], "target": "me200", "rel": "qualifies"}
```

One call, one transaction, one summary line — the batch the repeated
`link|memory -> link|memory` chain was doing by hand. A bad id rolls
the whole call back. `mode='remove'` takes the same id list.

## Arguments

| Arg | Type | Default | Meaning |
|---|---|---|---|
| `path` | str | required | `<kind>/link`; the kind is that of the source ref. |
| `id` | str / int / list | required | Source ref id. A list links every id to the one `target=`/`rel=` (fan-in, ≤50), one transaction, one summary line — numeric-ref kinds only (`memory`, `gripe`, `todo`, `alert`). |
| `target` | str | required | A handle, or `kind:identifier[~selector]` (required for file-backed kinds). |
| `rel` | str | `related-to` | Relation slug (see `precis-relations`). |
| `mode` | str | `add` | `add` or `remove`. |
| `reason` | str | — | The edge's why (`links.meta.reason`), on kinds whose `link` takes `meta=` (memory/finding/paper/taxon/todo/gripe — except `rel='parent'`, which is a virtual edge with nowhere to store it). `'.'` marks reviewed-obvious; a sentence records what the edge adds beyond what the row already shows. A `considered` edge carries its why inside the verdict block (`meta`), not `reason=`. |
| `note` | str | — | An alias for `reason=` on `finding` and `todo`. It errors when it disagrees with `reason=` or `meta['reason']` and is refused on `mode='remove'`. Todo also refuses it on the virtual `rel='parent'` edge and on fan-in `id=[...]`. `structure` has its own `note=` for provenance (`meta.note`). |

## Record that a candidate was considered and rejected

```python
create {"path": "memory/link", "id": 73, "target": "pa<id>", "rel": "considered", "meta": {"verdict": "not-useful", "reason": "lithium-only; question is sodium", "depth": "abstract"}}
```

The verdict, depth, ledger and `novel_for` exclusion are in
`precis-memory-help` §Record a considered verdict on a source.

## Link at creation time instead

When a fresh ref ships with one outbound edge, attach it on the
`<kind>/put` call rather than a follow-up `<kind>/link`:

```python
create {"path": "memory/put", "text": "Counter-evidence to Wang.", "link": "pa5", "rel": "disputes"}
```

`contradicts` is adjudication-derived (claim-graph disagreement, not built) and
not something to file by hand between a memory and a paper — `disputes`
is the free, non-blocking way to flag "these disagree" (`precis-relations`
has the full split; memory↔memory `contradicts` is a separate, unaffected
subsystem — `precis-memory-help`).

Use `<kind>/link` directly for removal, for second edges, or when adding
to a ref that already exists.

## Block-level link to a paper paragraph

```python
create {"path": "memory/link", "id": 42, "target": "pc38", "rel": "cites"}
```

A chunk-pinned `qualifies` from a setup note marks the conditions a
result holds under ([[precis-read-paper]]).

## Workflow blocker between tasks

```python
create {"path": "todo/link", "id": 158, "target": "gr7", "rel": "blocks"}
```

## Edge validity — `asserted_fingerprint` and `· suspect`

Every edge **from a memory** records the target's content sha at write
time (`meta.asserted_fingerprint`; a `~chunk` target's own sha). When
the target later changes, the edge turns **suspect** — derived at read
time, never written back — and the `fisheye+1hop` ring marks the row
`· suspect` on both ends' eyes. Nothing else changes: the edge still
works.

Clearing is a reviewed re-link: read the target again, then `link` the
same pair once more. The re-link refreshes the fingerprint and records
`suspect_cleared_by` / `suspect_cleared_at`. `mode='remove'` deletes
the edge outright, as before. Callers cannot set these meta keys by
hand.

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

## Machine-written edges

A write under a machine-writer context (trust origin `generated`/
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
or `yt<N>~0`. See [[precis-memory-help]], "File a cache-only finding
as a machine writer", for the cache read and filing calls.

The same annotation rides `create {"path": "finding/put", "title": "<claim>", "meta": {"model": "<model>", "prompt_version": "<version>", "run_id": "<run>", "why": "<why>"}}` when a writer
mints the claim itself — [[precis-finding-help]] §the writer
annotation.

## See also

- [[precis-relations]] — relation vocabulary, per-kind constraints
- [[precis-link-reason-help]] — what to write in reason=
- [[precis-memory-help]] — considered verdicts, the ledger
- [[precis-put-help]] — link= on creation
- [[precis-tags]] — tags vs links — when to reach for which
- [[precis-overview]] — tools, paths and address grammar
