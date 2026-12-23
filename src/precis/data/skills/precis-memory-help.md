---
id: precis-memory-help
family: memory
title: precis — capture notes, decisions, ideas, questions
summary: store exact prose, recall it by words or meaning, edit one unique passage, and maintain tags, links and retirement
answers:
  - how do I jot down a quick note before I forget it?
  - how do I record a decision with its rationale?
  - how do I recall what I know before starting a task?
  - how do I write a good memory title and hook?
  - how do I avoid writing a duplicate memory?
  - how do I link a memory to its hub?
  - how do I edit, retire or restore a memory?
  - how do I park an unresolved question and flag it as tentative?
  - how do I distil the gist of a long expensive research answer into a durable memory with a provenance pointer?
  - how do I list five memories tagged DREAM:speculative?
applies-to: memory/get, memory/put, memory/edit, memory/tag, memory/link, memory/delete, search with t="memory"
tags: [drafting, addressing, workflow]
kinds: [memory]
status: active
---

# precis-memory-help — capture notes, decisions, ideas, questions

A memory stores exact prose with a title, tags and typed graph links.
Creation returns its `me<id>` handle. Use that handle, a numeric id or an
existing registered alias in later calls. Attribution comes from the
authenticated request; put source names and dates in the prose.

## Write a memory that will be found later
## Capture a durable fact so recall brings it back
## Update or new node? — the duplicate check
## Memory reconciliation policy

Search before writing. A changed fact belongs on its existing node; a new
claim gets a new node. Give each node one claim, a short title stating the
claim, and a body explaining its scope, evidence and consequences. Put
distinct recall words in `meta.hook`.

```python
search {"t": "memory", "q": "<topic>", "tags": ["SPACE:repo-dev"], "view": "index"}
create {"path": "memory/put", "title": "Cache entries expire after one day", "text": "The cache expires entries after one day. Evidence: <verified source> · <UTC date>.", "tags": ["SPACE:repo-dev", "section:reference"], "meta": {"hook": "cache expiry"}}
```

`text` is the complete body. An omitted title comes from the first
nonempty line, shortened to 80 characters. An explicit `SPACE:` tag
replaces the default `SPACE:research`. Writable data keys are `hook`,
`type`, `expires`, `order`, `rule` and `warrant`; pass them in `meta` or
`data`, or as named fields. Use one spelling for each key.

## Save a thought
## Capture a note

```python
create {"path": "memory/put", "title": "Retry requires a fresh token", "text": "<observation, evidence, uncertainty and next question>", "tags": ["topic:authentication"]}
```

Keep notation and source lines readable; see [[precis-notation-canon]].
State uncertainty in the body and use a descriptive tag to find it later.

## Close the loop after a web, search, Perplexity or YouTube fetch

Keep a durable result when it changes ongoing work. State the claim, its
source handle, what the source established and what remains uncertain.
Search for the subject first, then update its existing memory or create
one new claim. Preserve source precision and separate evidence from
inference. See [[precis-make-memory]].

## Find memories I wrote earlier
## Recall what I already know before starting a task

```python
search {"t": "memory", "q": "<topic>", "mode": "both", "view": "index", "limit": 20}
search {"t": "memory", "tags": ["SPACE:repo-dev", "section:gotchas"], "under": "me<hub>", "view": "summary"}
search {"t": "memory", "tags": ["SPACE:research"], "since": "2026-01-01T00:00:00Z", "limit": 20, "offset": 20}
```

Modes are `words`, `meaning` and `both`; `lexical`, `semantic` and
`hybrid` are their aliases. Meaning search needs an embedder. A `both`
search without one reports that it searched by words only.

Filters include `tags`, `without`, `since`, `until`, `under`, `parent`,
`owner` and `where`. Page with `limit` (1–100) and `offset`. Queryless
search defaults to `index`; a query defaults to `summary`. Search views
are `index`, `summary`, `keywords` and `full`. An index row carries the
title, handle, selected tags and hook.

```python
search {"t": "memory", "tags": ["SPACE:repo-dev"], "count": true}
search {"t": "memory", "count": "SPACE"}
```

Counts take the same filters without `q`; a namespace count returns
counts grouped by that namespace.

## Read a memory I have the id for
## Open a memory by id

```python
get {"path": "memory/get", "id": "me47"}  # the depth-1 fisheye: the memory, then its neighbours
get {"path": "memory/get", "id": "me47", "view": "full"}  # the memory alone
get {"path": "memory/get", "id": ["me47", "me48"], "view": "summary"}
get {"path": "memory/get", "id": "me47", "view": "meta", "mark": null}
get {"path": "memory/get", "id": "me47", "view": "history"}
```

Get views are `full`, `summary`, `keywords`, `fisheye`, `meta`, `links`
and `history`. With no view, one handle reads exactly as
`view: "fisheye"` with `depth: 1`: the full text, then its neighbours
as summaries grouped by how they are reached. A neighbour your own get
could not read shows only as a placeholder. A list of handles reads
`full`. `view: "full"` preserves
stored prose and nothing else. Summary
uses the stored summary or an excerpt; keywords uses stored terms. Meta
exposes record fields including data, tags and the current hash. History
returns the record's changes. Batch reads preserve caller order and
report missing or retired handles beside readable results. `mark=null`
skips the read attention mark.

## Review a memory's graph neighbourhood

```python
get {"path": "memory/get", "id": "me47", "view": "fisheye", "depth": 2, "limit": 60}
```

The focus is full text, first-step neighbours are summaries and more
distant neighbours are keywords. Neighbours are grouped by step and
relation; the answer reports omitted one-step records. Depth is 1–3;
limit is positive; `depth` or `limit` without a view also read the
fisheye. The older `"extent": "fisheye+1hop"` spelling is refused with
this call as its next step; `ring` and the `+recall` suffix have no
equivalent here. See [[precis-fisheye-help]].

## Edit a memory in place
## Rewrite a memory body without losing its id or links

Read first, choose a nonempty passage that occurs exactly once, then
replace it. The comparison is exact, including whitespace.

```python
create {"path": "memory/edit", "id": "me47", "old": "after one day", "new": "after two days"}
create {"path": "memory/edit", "id": "me47", "mode": "find-replace", "find": "after two days", "text": "after three days"}
create {"path": "memory/edit", "id": "me47", "title": "Cache entries expire after three days", "meta": {"hook": "cache retention"}}
```

For complete replacement pass `text`; for concurrency protection copy
the hash from `view='meta'` into `expect`. A stale hash refuses the edit:
read again, merge the change and retry. A title derived from the old
body's first line follows a body replacement; an explicit title stays.
Edits merge permitted data fields. Read back the full body after a change.

## Hubs, part-of and qualifies
## Link a new memory into its hub

Use one `part-of` parent for repo-dev filing and `qualifies` for a
gotcha's scope. Evidence and related claims get deliberate typed edges.
Targets must already be readable records or registered aliases.

```python
create {"path": "memory/put", "title": "Cache requests reuse the same token", "text": "<one claim and evidence>", "tags": ["SPACE:repo-dev", "section:reference"], "link": "me<hub>", "rel": "part-of"}
create {"path": "memory/link", "id": "me47", "target": "me48", "relation": "cites", "note": "<what this evidence establishes>"}
get {"path": "memory/get", "id": "me47", "view": "links"}
create {"path": "memory/link", "id": "me47", "target": "me48", "relation": "cites", "remove": true}
```

Link takes one source, one target and a registered `relation` (`rel` is
an alias), with optional `note`. Put can create one initial link, whose
relation defaults to `related-to`. The links view shows both directions,
inverse relation names and notes.

## Update tags on one memory or a batch

```python
create {"path": "memory/tag", "id": ["me47", "me48"], "add": ["topic:cache"], "remove": ["wip"]}
```

Use exact tag names: bare words or `namespace:value`, without whitespace,
up to 200 characters. Registered namespace rules govern replacement.
System-owned tags are maintained by their owning detector or writer.

## Compact or split a memory without losing its context
## Merge a duplicate instead of keeping both

Read all candidates and their links before changing them. Preserve each
still-true claim once, choose the correct hub and evidence edges, and
verify the resulting recall route. Write the combined prose with put or
edit; retire reviewed originals explicitly after preserving their claims.

```python
destroy {"path": "memory/delete", "id": "me47", "replaced_by": "me48"}
destroy {"path": "memory/delete", "id": "me47", "restore": true}
```

A replacement must be another live memory. Get follows a replacement and
names it; a retired memory without a replacement answers as retired.
Retirement preserves tags and edges for restoration. Inspect and update
dependent prose and links as part of the review.

## Expiry
## Scratch memories

Record an explicit review date in the body or `expires` data. A scratch
note is a memory tagged `SPACE:scratch`; search that tag to review the
notes and explicitly retire those whose useful claims have been kept.

## Rulings

Keep one decision per `ruling`-tagged node. Record who decided, the UTC
date, scope, rationale and review date in prose. Link it to the claim it
qualifies and search `tags=['ruling']` when reviewing decisions.

## A memory I recalled turned out wrong
## A recalled memory misled me

Record the recall route and evidence. On suspicion, file a memory gripe;
after verifying the fact, use a unique anchored edit and full readback.
Hold and ask before changing human-origin prose. Preserve unrelated
claims and replay the search or link walk that exposed the problem.

## Working a memory-review todo

Read the todo, memory, sibling hub and linked memories; compare the claim
with the current evidence and record what you checked in the closing
comment. If the python kind answers `Unsupported … disabled in this build`,
do not retry; follow [[precis-kinds-disabled-help]]. Agreement with linked
memories is corroboration, not a repo check. State in the closing comment
that the repo check was not run and why. Apply evidence-backed anchored
edits only, then read back the memory and repeat the original recall route.

## Bound the result shape

Choose a summary, keywords or index view for orientation; read selected
handles in full. Keep individual claims compact and split independent
topics into linked nodes so the requested result remains readable.

## Evidence and revision history

Keep the evidence with the claim in the memory. A seal pins the reviewed
revision. Editing the claim keeps its handle and leaves the old seal in
history. Review the revised evidence before sealing it again.

On workers assigned to maintenance, `derive_summary` prepares short
summaries for texts over 2 KiB. `derive_vector` indexes the body and
eligible summary for meaning search. Word search can find new text while
these jobs wait.

## See also

- [[remember]] — search, reconcile and write a repo-dev claim
- [[reconsolidate]] — review a bounded graph scope
- [[precis-fisheye-help]] — neighbourhood reads
- [[precis-delete-help]] — retirement and restoration
- [[precis-spec-help]] — linked specification nodes
