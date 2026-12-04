---
id: precis-source-comparison
family: drafting
title: precis — compare corpus sources into an agreement matrix
summary: source-comparison runbook — cross-kind gather, agreement/disagreement/confidence matrix, disputes links, one draft
answers:
  - how do I compare what several sources say about the same question?
  - how do I record a disagreement between sources on the link graph, not just in prose?
  - when does a source-comparison deserve a diagram?
flavor: runbook
status: active
applies-to: search (cross-kind); draft/put; paper/link (rel="disputes")
tags: workflow, external-sources
kinds: draft, mermaid, paper
---

# precis-source-comparison — compare multiple sources on a topic

Adapted from companion-inc/feynman (MIT). Builds a source-grounded
matrix of what different corpus sources say about one topic, and
where they disagree.

## Build the mesh first

Before the matrix, mint a finding hub for every claim a paper row will
quote and close that cell with `[fi<id>]`. A hub takes paper supporters
only, so a web, news or wikipedia row cites a memory node `[me<id>]`
that holds the source handle: one node per non-paper source, or per
surveyed project. The draft comes last and cites `[fi<id>]` and
`[me<id>]` only, never bare `[pc<id>]` or `[pa<id>]`; the step order is
[[precis-gap-analysis]].

## Gather across kinds

```python
search {"q": "<topic>"}  # cross-kind fan-out: paper, web, wikipedia, news, ...
search {"t": "paper,web,wikipedia,news", "q": "<topic>"}
```

Each hit is tagged with its source kind — read the chunk before
summarising its position.

## Build the matrix

Columns: source, key claim, evidence type, caveats, confidence. One
row per source; quote the claim, don't paraphrase past what it says, and
close the claim cell with its hub `[fi<id>]` (a paper row) or its memory
node `[me<id>]` (a web, news or wikipedia row).

```python
create {"path": "draft/put", "id": "<topic>-comparison", "project": "<todo-id>", "title": "<Topic> — source comparison"}
create {"path": "draft/put", "id": "<topic>-comparison", "chunk_kind": "table", "table": {"header": ["source", "claim", "evidence", "caveats", "confidence"], "rows": [["<source>", "<claim>", "<evidence>", "<caveats>", "<confidence>"]]}, "at": {"last": true}}
```

## Record disagreements on the graph, not just in prose

```python
create {"path": "paper/link", "id": "<slug-a>", "target": "pa<id-b>", "rel": "disputes"}
```

Two sources disagreeing is itself worth carrying past this document —
the link survives independent of the matrix. Use `disputes`, not
`contradicts` — the latter is adjudication-derived (claim-graph
disagreement, unbuilt) and rejected between two papers; `disputes`
is free to file and never blocks either source.

## Diagram only when the structure earns it

```python
create {"path": "mermaid/put", "id": "<topic>-comparison-map", "title": "<Topic> comparison", "project": "<todo-id>"}
```

Reach for `mermaid/put` only when the comparison is genuinely
structural (a decision tree, a method lineage) — a table covers most
agreement/disagreement comparisons on its own.

## See also

- [[precis-search-help]] — cross-kind fan-out mechanics
- [[precis-relations]] — rel='disputes' and the rest of the vocabulary
- [[precis-draft-help]] — the document kind for the matrix
- [[precis-mermaid-help]] — when a diagram is warranted
- [[precis-paper-code-audit]] — claim-vs-code, a narrower comparison
