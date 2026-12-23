---
id: precis-spec-help
family: work
title: precis — specifications live in graph memory: the spec-in-memory format
summary: a specification is a hub of small linked memory nodes under the Specifications hub — hierarchy, spec root and section shapes, feature/ruling/gotcha/thread placement, slices as plan todos, link budget and lint, the transfer writer procedure, the prune pass against code, and the supersede step on retirement; reading a spec and how each consumer reads it are in precis-spec-consume-help
answers:
  - how is a specification stored in the graph, and where does it live?
  - what does a spec root node look like, and what goes in its body?
  - what does a spec section node look like, and how big may it be?
  - where do feature, ruling, gotcha and thread nodes live around a spec?
  - how do slices and plan todos carry a spec's execution state?
  - what are the link budget, the lint checks and the size rules for a spec?
  - how do I write or transfer a spec into the graph?
  - how do I prune a transferred spec against the code?
  - how do I retire a file spec or a built section?
applies-to: memory/get, memory/put, memory/edit, memory/delete, memory/link, memory/tag, search {"t": "memory", "under": "<under>"}, todo/get, search {"t": "todo"}, python/get
tags: [workflow]
kinds: [memory, todo]
status: active
---

# precis-spec-help — the spec-in-memory format

A specification is a **hub of small linked memory nodes** under the
Specifications hub `me568215` (itself part-of the repo-dev root
`me474312`). This implements Reto's ruling of 2026-11-05 (`me568168`):
specifications live in graph memory, not the filesystem, repo-wide, as
DRY densely linked structures. The format supersedes the earlier factory
limitation that kept specifications in repository files.

Two ground rules run through everything below:

- **One claim, one canonical owner.** Every other node links to or
  mentions the owner; nothing restates it. Current work status (what is
  being built, what landed) belongs on todos and gripes, never in memory
  prose.
- **Requirements carry their maturity.** Distinguish a settled contract,
  a proposed design, an unresolved decision and a verified implementation
  fact. An implementation fact needs a readable code or test anchor with
  provenance appropriate to the claim. A proposal is not made build-ready
  by giving it a title or linking a paper. A source-derived design states
  the application inference and cites the source separately.

Read one section with `get {"path": "skill/get", "id": "precis-spec-help~<n>"}`;
list them with `get {"path": "skill/get", "id": "precis-spec-help/toc"}`. The
transfer writer procedure is `precis-spec-help~8`; the prune pass is
`precis-spec-help~9`; retirement is `precis-spec-help~10`. Reading a spec
and how the slicer, the ready agent and a builder each consume it live in
[[precis-spec-consume-help]].

## How is a spec organised in the graph?

The Specifications hub `me568215` holds **programme roots** as its
children. Each programme contains its **spec roots**, a feature index,
cross-spec rulings, gotchas and campaign threads. A spec root contains
its sections directly or through design sub-hubs.

- Each node has exactly **one `part-of` parent**. Cross-topic relevance
  is a `related-to` edge or a handle mention: the Chemistry hub
  `me477660` links to Kinetics rather than taking a second parent. A
  thread hangs under its programme, not directly under the hub.
- Move a misplaced node by replacing its parent edge, preserving
  evidence and its other links.
- A spec root is identified by its `spec:<slug>` tag. Search
  `tags=['spec:*']` with `view='index'` for roots, then inspect each root's
  body and links. Page the result with `limit` and `offset`.
- Tags are flat `axis:value` labels — hierarchy lives only in `part-of`
  edges (me631991): a tag names a searchable axis, never a level in the
  tree, so no tag is minted to fake a parent-child step.
- Programme membership plus the index and links are the navigable
  inventory. **No file index** is required or wanted, and no
  hand-maintained outline either.
- A legacy reference with no graph replacement becomes a clearly scoped
  unresolved dependency on the owning plan — never an invented complete
  spec standing in for unseen content.

## What does a spec root node look like?

A spec root is `section:index`, part-of its programme root, tagged
`spec:<slug>` and `SPACE:repo-dev`. Title form: `Spec: <slug>: <purpose>`.

```python
create {"path": "memory/put", "text": "Spec: routing: task-aware MCP tool routing", "link": "me<programme root id>", "rel": "part-of", "tags": ["section:index", "spec:routing", "SPACE:repo-dev"], "meta": {"hook": "routing spec root"}}
```

Body order: purpose; owner thread and quest handles; the plan todo
`td<N>` that carries state ("state lives on plan todo td<N>"); scope
exclusions; graph dependencies; source gripes and evidence. The
root's links show its sections. Read them with
`get {"path": "memory/get", "id": "<root>", "view": "links"}` and list
the subtree with `search {"t": "memory", "under": "<root>", "view": "index"}`.
Put reading order in the root body when order matters.

- Make the contract maturity explicit: proposed requirement, unresolved
  decision or verified behavior.
- A build-ready slice needs a concrete trigger, expected result and
  acceptance evidence; missing fixtures or thresholds are **named
  decisions on its plan**, not hidden assumptions.
- All required context must resolve through the graph. A missing legacy
  dependency gets a recovery item on the plan; it is not replaced by a
  confident filename-free paraphrase of unseen content.

## What does a section node look like, and how big may it be?

A section node is `section:reference`, part-of its spec root. The title
is the section's **claim in at most 12 words**, with no slug prefix —
the hook carries "<slug> section <n>", and the section's spec follows
from its `part-of` ancestry (me631991: no `spec:<slug>` tag on
sections; `spec:*` tags stay on spec roots only).

```python
create {"path": "memory/put", "text": "Routing prefers cache hits over model calls", "link": "me<spec root id>", "rel": "part-of", "tags": ["section:reference", "SPACE:repo-dev"], "meta": {"hook": "routing section 3"}}
```

- **One design claim per node**, prose only, under about **3500
  characters** as a writing guideline; split independent claims into linked nodes.
- Evidence uses verified source handles in prose; add deliberate edges
  to existing readable records when needed. Rulings and gotchas use `[me<N>]` mentions. Fenced YAML or
  mermaid never goes in a body — that content lives in a plan or mermaid
  ref that the section links.
- Verify every number against the cited source before writing it.

## Where do feature, ruling, gotcha and thread nodes live?

**Feature node** — `section:reference`, part-of the programme's
feature-list node. Title `Feature: <name>`. Body: what and why in one
paragraph, then its spec section, task, gripe, ruling and gotcha handles,
and the surface it renders on. One hub per programme, one node per
cross-spec feature: a feature **spans specs**, and slices serve a feature
*and* a section.

**Single-spec variant.** A section node may stand in for the feature and
slice todos serve it directly. Mint a feature node when a feature spans
specs or surfaces, and re-point the `serves` edges then (first used by `me568172`).

**Ruling node** — tagged `ruling`, one decision per node. State the
decision-maker, UTC date, scope, rationale and review date in its body.
Use a `related-to` edge with a note explaining what the ruling decides.

```python
create {"path": "memory/put", "text": "<decision, scope, source and UTC review date>", "link": "me<spec root id>", "rel": "part-of", "tags": ["ruling", "SPACE:repo-dev"]}
create {"path": "memory/link", "id": "<ruling id>", "rel": "related-to", "target": "me<spec root id>", "note": "decides <question>"}
```

**Gotcha node** — `section:gotchas`, `qualifies` the feature or section
it bounds.

**Thread node** — `section:threads`, first line `Left: …` with every
handle on that same line. Review and explicitly retire a completed thread
after preserving its still-true claims.

**Placement (first conversion wave, 2026-11-05).** A ruling or gotcha
that concerns one spec is part-of that spec root; only **cross-spec**
rulings sit in a rulings sub-hub (`section:index`) under the programme
root, so no hub passes 40 direct members. Preserve the original decision
date and provenance in a transferred ruling's body. Record whether the
decision remains current or has been absorbed into code. A prior-art
comparison gets a deliberate relevance edge to its subject and one filing parent.

## How do slices and plan todos carry a spec's execution?

Execution state belongs on todos; memories hold the design contract. One **plan root todo per spec**,
naming its spec root in the body; slice
todos are its children; sequence is `blocked-by` edges; every parented
`todo/put` carries `"meta": {"llm_tier": null}`, or a billed `plan_tick`
auto-dispatches ([[precis-todo-tree-help]]). Tags `thread:<slug>` and
`spec:<slug>`:

```python
create {"path": "todo/put", "text": "Routing spec — plan", "parent_id": "<programme todo root>", "tags": ["thread:routing", "spec:routing"], "meta": {"llm_tier": null}}
# Record the spec root handle in the plan body.
create {"path": "todo/link", "id": "<slice A id>", "rel": "blocked-by", "target": "todo:<slice B id>"}
```

- A slice todo names its feature and section handles in its body. The section owns the normative acceptance contract;
  the todo points to it and records slice-specific verification.
- If a builder cannot read the graph, its self-contained brief is a
  **snapshot naming the source handles and revision**, refreshed when
  those requirements change. A copied brief never becomes an independent
  specification.
- Status, landed sha, lease and lane live on the todo (`STATUS:`,
  `landed:` comment, `claimed-by:` lease, lane comment); `factory:build`
  on a leaf is the ready step's offer to the build dispatcher
  ([[precis-spec-consume-help]]).
- Next doable slice for a programme:
  `search {"t": "todo", "view": "doable", "under": "<programme todo root>"}`.

## What are the link budget, lint checks and size rules?

- Each node has **one `part-of` parent plus up to three deliberate
  evidence or relationship edges** (`cites`, `derived-from`, `qualifies`,
  `decides`…); additional cross-references are handle mentions in the
  body. Create navigation edges explicitly where needed. A ruling's decision, a section's requirement and a task's
  status each have one canonical owner.
- Keep bodies compact; section guidance is about 3500 characters. When a root becomes hard to scan,
  group sections into meaningful sub-hubs: the root lists the groups in
  reading order, each group lists its own sections in reading order, and
  you do not duplicate every descendant on the root as well.
- **More than 40 direct members requires grouping** (the sub-hub size
  rule); a smaller hub is still split when its body is unreadable.
- **Lint a spec node for**: unresolved handles, ungrounded numbers (a
  number next to a cite must appear in the cited text), several
  independent claims in one section, stale current-state prose, and
  snapshot duplication. Cite verified canonical code symbols
  (`python:<alias>::<qualname>`), never old commit shas or bare source
  paths. An unavailable dependency is an explicit unresolved item on the
  plan, never a silent omission.
- **Notation canon**: an en dash for a numeric range (`60–90%`), no digit
  grouping (`10000`, not `10,000`).
- Navigation: the Specifications hub lists programmes; a programme lists
  spec and feature roots; each spec's outline leads to its sections; a
  feature exposes its implementing tasks and constraints; the plan shows
  execution state. Verify bodies and links against evidence; a listing is not a correctness certificate.

## How do I write or transfer a spec into the graph?

The writer procedure (from the kinetics conversion, 2026-11-05):

1. **Inventory** the claims, rulings, evidence, open decisions and tasks
   in the input — an existing graph, a supplied draft, or a readable
   legacy source. Never infer missing source content from its filename.
2. **Search for existing owners and read them before writing.** Map each
   claim to one canonical node; merge equivalent wording, preserve
   genuinely different scopes, expose unresolved conflicts. Record the
   original source in the audit/revision trail.
3. **Write each root** with its owner, ordered sections, dependencies
   and plan. Write sections as one design claim with observable
   acceptance and explicit unknowns. Search after a lost write receipt
   before retrying. Preserve human rulings and existing tasks. Assign one
   `part-of` parent, with `derived-from`/`cites` for evidence and
   `qualifies` for a limiting gotcha.
4. **Resolve placeholders** (cross-file and cross-spec handle gaps)
   before calling the transfer complete; a placeholder left in prose is
   an unresolved dependency, not a citation.
5. **Reuse the programme's plan tree.** Each slice serves its canonical
   section, states its acceptance once or explicitly names the generated
   snapshot, and records dependencies and unresolved decisions. A
   snapshot needs a source revision and refresh rule. Keep dispatch
   disabled unless separately authorized.
6. **Final pass.** Re-read bodies and links; roots fit the rendering
   limit; single-parent membership holds; no active file dependencies or
   stale current-state claims remain; search and read back the resulting nodes.

Multiple writers own **disjoint subtrees**; the **coordinator resolves
shared nodes** — one writer's placeholder in a shared body is the
coordinator's cross-file resolution pass, run before the transfer is
called complete. `gr621795`'s tags-plus-`under` search leak is fixed —
`under=` resolves into the same `include_ref_ids` set the tag filter
intersects (pinned by `test_search_under.py`). Still inspect the
returned handles on a scoped read: a banner says what was asked, not
what came back.

## How do I prune a transferred spec against the code?

The prune pass keeps the spec graph free of things that are already
built. Run it after a transfer and repeat it as code lands.

- **Classify every section** `BUILT`, `PARTIAL`, `OPEN` or `REFERENCE`
  against code **through the python kind** (`search {"t": "python", "mode": "pattern"}`, `get {"path": "python/get", "id": "<alias>::<qualname>"}`).
  Evidence rule: **no verified handle, no BUILT** — a section whose
  behaviour exists in code does not stay in the graph as design text.
- **Apply**: a holding hub per spec carries the prune results. While
  `gr569350` blocks deletion, a retire-pending section becomes a pointer
  node under it; hub bodies carry the code handles. A `PARTIAL` body
  opens with **one Built sentence** naming the built part and its
  handles, and keeps only its open design. Design absent in code gets
  **new slices** on the plan. Surveys and evidence stay as reference;
  gotchas stay; record a shipped ruling's disposition in its body.
- **Verification caveat (`gr569538`)**: before trusting a BUILT verdict,
  check `get {"path": "python/get", "id": "<alias>", "view": "provenance"}` against
  the pyproject pin — a symbol that resolves against a stale engine is
  not evidence about the served code.

## How do I retire a file spec or a built section?

**File spec retired in favour of the graph spec.** The file is deleted
**in the landing commit** that ships the graph spec — the same commit,
so no interval exists where the pointer names a file that is already
gone. A `supersedes` edge runs **from the spec root to the old thread
node** so the file-era history stays reachable:

```python
create {"path": "memory/link", "id": "<spec root id>", "rel": "supersedes", "target": "me<old thread node id>"}
```

Keep prior text and source-path provenance in revision history; it is
not repeated as current instructions. Never infer a completed migration,
an implementation verdict, or a missing file's contents from a pointer
alone — the tooling prerequisite is tracked separately (`gr568171`), and
its completion is not proof of physical file deletion.

**Built section.** Verify its behavior against the code, preserve any
still-true claims, and record the owning symbol's handle in its surviving
hub or root. Then retire the section explicitly. A partially built section
keeps its open design and one Built sentence naming the implemented part.

**Lifecycle retirement.** Review a section when its tasks are done and
gripes are closed. Update dependent prose and edges before retiring it;
the root retires after its remaining sections have been reviewed.

```python
destroy {"path": "memory/delete", "id": "<id>"}
```

Use `replaced_by` only for a live replacement memory. Retirement preserves
tags and edges and can be reversed with `restore=true`.

## See also

- [[precis-spec-consume-help]] — reading a spec; how the slicer, ready agent and builder consume it
- [[precis-memory-help]] — hubs, part-of, rulings, retirement mechanics
- [[precis-fisheye-help]] — neighbourhood views for reading
- [[precis-todo-tree-help]] — plan roots, slices, blocked-by, leases
- [[precis-repo-dev-start-help]] — checking source in the project checkout
- [[precis-todo-tree-help]] — following work under one root task
