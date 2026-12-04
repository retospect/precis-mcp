---
id: precis-mermaid-help
family: mermaid
title: precis — the mermaid diagram kind
summary: mermaid diagrams you draw with the model — mermaid/put, mermaid/get, mermaid/edit, mermaid/delete, mermaid/link, the three model-owned docs, node→chunk bindings, the /mermaid web editor, and the pure-Python mermaidx render/validate/export
answers:
  - which mermaid diagram types can precis actually render?
  - how do I bind a mermaid node to the chunk it depicts?
  - how do I validate, render, or export a mermaid diagram?
  - how do I draw a mermaid diagram together with the model in the browser?
applies-to: mermaid/get, mermaid/put, mermaid/edit, mermaid/delete, mermaid/link
tags: [orientation, verbs]
kinds: [mermaid]
status: active
---

# precis-mermaid-help — the mermaid kind

A `mermaid` is a diagram you draw **with** the model (flowchart, sequence,
state, class, …). It is the second instance of the shared diagram core beside
`figure`: the same draw-with-me turn loop, the same node→chunk bindings — only
the language is mermaid text instead of SVG. Never exported
(`corpus_role='none'`); addressed by `mm<ref>` / `mn<chunk>`. A first-class kind
— mermaidx (the render/validate engine) is a core dependency, no extra
needed. Authoring craft: `precis-mermaid`.

## Diagram types (what the engine renders)

Each supported type has its own discoverable skill (search by intent —
"org chart", "sequence diagram", "database schema" — surfaces the right one):

| Type | Say | Skill |
|---|---|---|
| flowchart | flow chart, process, decision tree, org chart, workflow | `precis-mermaid-flowchart` |
| sequence | interaction, message flow, call flow | `precis-mermaid-sequence` |
| class | UML, object model, type hierarchy, inheritance | `precis-mermaid-class` |
| state | state machine, FSM, lifecycle, status flow | `precis-mermaid-state` |
| ER | entity-relationship, database schema, data model | `precis-mermaid-er` |
| journey | user/customer journey, experience map | `precis-mermaid-journey` |
| quadrant | 2×2, prioritization matrix, effort-impact | `precis-mermaid-quadrant` |
| requirement | requirements, traceability, verification matrix | `precis-mermaid-requirement` |
| gitGraph | git branching, commit history, branch flow | `precis-mermaid-gitgraph` |
| timeline | chronology, history, roadmap of events | `precis-mermaid-timeline` |
| xychart | bar chart, line chart, plot, graph of values | `precis-mermaid-xychart` |
| mindmap | mind map, concept map, idea tree, brainstorm | `precis-mermaid-mindmap` |

Every type in the tested matrix renders — sankey-beta, block-beta, gantt, pie and C4Context too
(mermaidx 0.10.1 covers Sankey and block; `precis-mermaid-unsupported` documents
the quoted class cardinality limitation).

## The documents

- **source** — the mermaid text (a `mermaid_node` chunk, `mn<id>`; not embedded).
- **shared vocabulary** — high-level, human-facing "what this diagram is" (a
  `mermaid_vocab` chunk; embedded + searchable).
- **implementation notes** — the model's private design log (node ids,
  structure; a `mermaid_notes` chunk; not embedded).
- chat turns persist as `mermaid_turn` chunks (resumable, searchable).

## Verbs

- `create {"path": "mermaid/put", "id": "<slug>", "title": "…", "project": "<todo>", "text": "<source>", "vocab": "…"}` — create. Source defaults to a starter flowchart.
- `get {"path": "mermaid/get"}` lists; `id='<slug>'` renders (`## Lints` —
  a bounded preview of the first 20 findings — + source + vocab + notes +
  `## Bindings`; a byte-capped read can only cut the prose, and each doc
  section header names its `mn<id>` handle). `id='mn<id>'` reads that one
  chunk — whole when it fits, else page by `"offset": "<N>"` following
  the footer's `rest:` to the end. `view='links'|'log'|'raw'|'lints'` are
  the ref-inspection views — `'lints'` pages the full finding list by
  `"offset": "<N>"` (a node handle takes no `view=` — pass the owning
  slug).
- `create {"path": "mermaid/edit", "id": "<slug>", "text": "<source>"}` (or
  `"vocab"`, or `"notes"`, in place of `"text"`) — set the source, the shared
  vocabulary, or the notes.
- `destroy {"path": "mermaid/delete", "id": "<slug>"}` — soft-retire.
- `create {"path": "mermaid/link", "id": "<slug>", "element": "<node id>", "target": "<dc…/pc…/me…>"}`
  — bind a node to the chunk it depicts (`mode='remove'` unbinds). Also
  `rel='parent'` for folder placement.

## Bindings (ADR 0057)

A node (by its stable id) binds to the chunk it depicts via a chunk-level
`depicts` link (the node id lives in the link's meta, not the source) — so the
diagram joins the knowledge graph and the model edits with the linked sources
in hand. Drift (a bound id no longer in the source) is caught by a `[binding]`
lint. In the /mermaid turn loop the model sees the prepared context (each node
+ topology + the linked chunk body) and edits bindings via the reply's `links`
field. See `precis-mermaid`.

## Validation, render & export — pure-Python (mermaidx)

Validation, SVG render, and PNG/PDF export all go through **mermaidx** — the
real mermaid.js in an embedded QuickJS engine + a Rust rasterizer, so there is
**no Node, no Chromium, no container**. Every write is validated (an invalid
source is rejected with the mermaid parse error, one auto-heal in the turn
loop). Node extraction for bindings is a pure source scan, so bindings work
even where the engine isn't installed.

## Drawing with the model (the /mermaid web canvas)

The interactive draw-with-me loop is the **web** editor (`/mermaid/<slug>`): the
rendered diagram on the left, the shared vocabulary + chat on the right. Each
turn the model sees the current source, the lints, the vocabulary, the prepared
context, and your message, and rewrites the whole source (a broken reply
auto-heals once, else the good source is kept). From MCP you drive the same data
with `mermaid/put`/`mermaid/edit`. Attach the diagram to a draft chunk with
`create {"path": "mermaid/link", "id": "<slug>", "rel": "mermaid-of", "target": "dc42"}`.
Attaching to another chunk moves the draft anchor. Use `mode='remove'`
with the current anchor to detach.
The drawer includes the draft outline and up to five relevant passages.
