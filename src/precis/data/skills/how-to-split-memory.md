---
id: how-to-split-memory
family: memory
title: Split a large memory without losing claims or links
summary: Make a memory terser or split its claims into linked detail nodes before trimming the original.
answers:
  - how do I split a memory that exceeds the 4000 character goal?
  - should I shorten a memory or make summary and detail nodes?
  - how do I preserve evidence and links when splitting notes?
  - where does each claim go when I decompose a grab-bag memory?
applies-to: memory/get, memory/put, memory/edit, memory/link
tags: [workflow, drafting]
kinds: [memory]
status: active
---

# Split a large memory without losing claims or links

The fisheye body goal is 4000 characters. An oversize hint is advice after
a successful write, not a refusal. Preserve every still-true claim,
qualification and source while making each node readable on its own.
Follow [[precis-memory-help]] for reconciliation and authority; splitting
does not grant permission to change a human-origin memory.

## Read the full memory before choosing a split

Read the body and metadata, then inspect all links. Replace the example
handle with the memory being split. Follow any continuation until complete;
a clipped body or bounded eye is insufficient evidence for a rewrite.

```python
get {"path": "memory/get", "id": "me12", "view": "body"}
get {"path": "memory/get", "id": "me12", "view": "meta"}
get {"path": "memory/get", "id": "me12", "view": "links"}
```

List its claims, their evidence, scope and dependencies before editing.
Search for each proposed claim first: reuse an existing equivalent node
rather than minting a duplicate.

## Choose terseness or a logical split

- **Make it terser** when it expresses one claim. Cut repetition and
  transcript scaffolding; retain conditions, uncertainty, provenance and
  live anchors. Do not shorten by silently dropping qualifications.
- **Extract one logical detail** when the original still has a useful
  central claim. Move a separable explanation, example or result into a
  child, leaving the original's claim and necessary context intact.
- **Keep a summary and detail nodes** when the topic is coherent but the
  explanation is long. Keep the original handle as a short overview;
  give each child a unique atomic claim title and enough context to stand
  alone. Use graph links rather than a hand-maintained children list.
- **Split per claim** when independent subjects have accumulated. Give
  each claim its own node, placed as the next section says. Keep the
  original as an overview only if it still serves a coherent purpose; do
  not force unrelated claims under it merely because they shared a note.

Prefer semantic boundaries over equal-sized character slices. Keep a claim
with its supporting evidence and exceptions. Aim below 4000 characters per
body, with room for future corrections.

## Home each claim in the memory that owns it

A grab-bag restates facts whose subject already has a home. Condense, do
not only atomize: place each claim by its subject, not under the node it
was found in. Find the home before any write.

```python
search {"t": "memory", "q": "<the claim: subject and property>", "tags": ["SPACE:repo-dev"]}
get {"path": "memory/get", "id": "<candidate handle>", "extent": "fisheye+1hop"}
```

- **The home claim exists.** No-op, or extend it with the missing
  qualification or evidence. Link it and copy no values: the container
  links to it by `[handle]`, and a container claim that depends on it
  takes a `derived-from` edge. A number lives in one node.
- **The subject has a home hub but no such claim.** Create the claim
  `part-of` that hub, not the container.
- **The home hub is itself an unsplit grab-bag.** It has no claim node to
  link to yet: decompose it first, then place the claim.
- **The claim is the container's own.** Only these become `part-of`
  children of the container.
- **Two extracted claims say nearly the same.** Merge them into one node
  before writing.

The container stays as a short summary plus an ordered handle list: one
`[handle]` line per claim in reading order, its own children and claims
homed elsewhere alike. This list is not a copy of its `part-of` children;
it carries the order an export follows and names claims whose parent is
another hub.

## Create and verify children before trimming the original

For a summary/detail split, create each child with its own claim, context,
source anchor and UTC date. Use the original's space and relevant topic
tags. In a hub-shaped space, inherit the parent's section type (use
`section:reference` for results) and give each detail exactly one
`part-of` edge to the summary. It inherits the summary's scope; do not
copy its `qualifies` edges onto children. A claim homed elsewhere takes
its one `part-of` edge to its home hub instead.

```python
create {"path": "memory/put", "title": "<atomic claim, at most 12 words>", "text": "<claim, context, evidence anchor, UTC date>", "tags": ["SPACE:repo-dev", "section:reference"], "link": "me12", "rel": "part-of"}
```

Use the returned handle, not an invented one, to read each new child in
full and check its links. If interrupted, resume from those handles rather
than creating them again. Only after every moved passage is preserved,
trim the original with a unique anchored edit; keep unrelated content.

```python
create {"path": "memory/edit", "id": "me12", "mode": "find-replace", "find": "<exact passage now preserved in a child>", "text": "<remaining claim or concise overview>"}
get {"path": "memory/get", "id": "me12", "view": "body"}
```

Add `dry_run=True` to preview the trim before writing — it works on a
whole-body `mode='replace'` rewrite too. For terseness alone, use the
same anchored edit and full readback without creating a child. Keep the
title and hook accurate after either change.

## Repair links and verify the resulting graph

Check both incoming and outgoing links against the claims they describe.
Keep overview-wide links on the summary. Add evidence links to the child
that now holds the supported claim; redirect claim-specific links only
after verifying the replacement. Preserve relation direction and metadata.
Do not copy every edge indiscriminately or remove a link still needed by
the parent. Inspect dependants before changing references others rely on.

```python
get {"path": "memory/get", "id": "me12", "view": "dependants", "depth": 2}
create {"path": "memory/link", "id": "<returned child handle>", "target": "<source handle>", "rel": "cites"}
get {"path": "memory/get", "id": "me12", "extent": "fisheye+1hop"}
```

Check every child's body and links too. Confirm one parent per detail,
the parent chain reaches its hub, and no claims or evidence were lost.
Follow the write acknowledgements' remaining placement/type hints. Check
processing readiness before testing recall as [[precis-memory-help]]
describes. Retirement of an unneeded original requires preservation and
authority review; it is not a routine step of splitting.
