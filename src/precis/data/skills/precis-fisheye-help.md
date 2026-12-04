---
id: precis-fisheye-help
family: core
title: precis — the fisheye neighborhood render (focus + context) on every kind
summary: the extent argument of get, on any kind — one node plus its surroundings, scaled by distance; the extent ladder, the spatial neighborhood (draft/plan sections), the cluster map (papers), the link neighborhood grouped by ring (memory, quest, taxon, concept, component, todo, finding, …). Every kind renders or says in one sentence why not.
answers:
  - how do I read a chunk along with the text around it, not just the chunk itself?
  - how do I see the neighbourhood of a quest, a memory, a taxon or a todo?
  - what's the difference between the fisheye neighborhood and fisheye+1hop?
  - what does extent= do on get, and is it the same as view='fisheye'?
  - which kinds have the fisheye ladder?
  - how is fisheye different from view='toc'?
  - how do I walk a memory's links and see its mirror filename?
  - why does extent='fisheye' on a measure or a web page raise Unsupported?
applies-to: get, argument extent (any kind)
tags: addressing, verbs
status: active
---

# precis-fisheye-help — focus a node and get its neighborhood, not a bare chunk

A **fisheye** is a degree-of-interest render: focus one node and get it
**plus its surroundings**, scaled by distance — not a bare chunk floating
with no context, and not the whole document either. Pure assembly of
data that already exists (reading order, chunk gists, link edges) —
nothing is stored, nothing runs in the background.

Classifying refs into taxon nodes and walking their concept hierarchy:
`precis-classify-help`.

## One door: extent= on every kind's get
## Is extent= the same as view='fisheye'?

```python
get {"path": "memory/get", "id": "me4641", "extent": "fisheye+1hop"}  # the note + its links by ring
get {"path": "quest/get", "id": "qu202467", "extent": "fisheye+1hop"}  # serves / served-by under Roadmap
get {"path": "taxon/get", "id": "tn88", "extent": "fisheye+1hop"}  # specialises / has-instance under Taxonomy
get {"path": "paper/get", "id": "mao18", "extent": "fisheye"}  # the cluster map; pc<id> rows to drill
get {"path": "paper/get", "id": "pc13234", "extent": "fisheye"}  # a chunk, bare handle: the split within its cluster
get {"path": "draft/get", "id": "dc41", "extent": "fisheye+1hop"}  # a section + reading order + reference ring
get {"path": "skill/get", "id": "precis-get-help", "extent": "verbatim"}  # a skill: the body alone
get {"path": "skill/get", "id": "precis-get-help", "extent": "fisheye+1hop"}  # a skill: the section map + its wikilink ring
get {"path": "finding/get", "id": ["fi12", "fi40", "fi41"], "extent": "fisheye+1hop"}  # one combined eye
```

A list `id=[…]` (up to 50) is **one combined eye**, not one per id:
items of one parent render under its head (five `pc` chunks of a paper
open in one split), and the batch shares one ring where a neighbour
reached from several items shows once, its row ending `← fi12, fi40`.
A missing or deleted id is a one-line entry; a one-id list is the single
eye; `q=` takes one id. Memory keeps its paged batch (`Memory rings`).

`extent=` is the one size dial. A rung label on `view=` (`view='fisheye'`,
`view='fisheye+1hop'`, …) is the deprecated spelling — it still routes,
naming the read on the `interpreted:` line, and it goes away after the
transition. Passing both with different values is a `BadInput`. A kind with
no graph node answers `Unsupported` with the reason in one sentence,
never a silent fall-back to the lone chunk.

## The extent ladder — how much to render

Each rung **strictly contains** the previous one:

| `extent=` | Shows |
|---|---|
| `kwd` | one-line bookmark (a section: under its ancestor path) |
| `summary` | the node's gloss (summary → keywords → first line) — alone |
| `verbatim` | the node's full text — alone (with `q=` on a skill: the matching passages, not fisheye groups) |
| `fisheye` | verbatim center **+ the spatial neighborhood** |
| `fisheye+1hop` | `fisheye` **+ the ring**: what it points at / what points at it, one edge out |
| `fisheye+2hop` | `fisheye+1hop` **+ the second hop as counts** (not on draft/plan) |

Any rung takes a **`+recall` suffix** (`fisheye+1hop+recall`; bare
`+recall` means that one): up to 8 nearest refs of the same kind and
`finding` by embedding, each with a gist line and a similarity score —
what is *about* the same thing but was never linked. Refs already
linked to the focus (either direction, any rel) are skipped — the ring
rungs already show them — so every hit is a genuinely unlinked
near-match, and each carries a ready `<kind>/link` promote call
you run yourself to make it a real edge (a sharper rel
from `precis-relations` is better when one applies). A recall line is
a lead to check, not a connection. Not on draft/plan sections. On a
memory, recall stays inside the focus's own `SPACE:` value (a
`repo-dev` memory never recalls a `research` one).

An empty link/document hop rung says so and names the exact `+recall` call; recall is never automatic, and an empty `+recall` result offers no wider call.

The first three rungs render the node **alone**. Surroundings appear
only at `fisheye` and up.

## Which kinds have the ladder — every kind, by family

| Family | Kinds | `fisheye` shows | `fisheye+1hop` adds |
|---|---|---|---|
| Tree | `draft`, `plan` — **section handles** `dc<id>` / `pe<id>` | the reading-order span under the ancestor heading | stored links under their section (Cited / Cross-refs / Notes / Claims), the focused section first and in full; the 1-hop ring keeps body-mined refs and links on sections outside the span |
| Document | `paper`, `patent`, `datasheet`, `cfp`, `edgar`, `web`, `youtube` — whole handle or chunk handle | whole: the cluster map; chunk: the split within its cluster | links under their attachment — whole-record links under the header, chunk links under their chunk row (focused chunk first and in full); the 1-hop ring holds only links on chunks the eye didn't display |
| Link | everything else with a handle — `memory`, `finding`, `quest`, `todo`, `taxon`, `concept`, `component`, `structure`, `gripe`, `folder`, `job`, `websearch`, `perplexity-*`, … | the card (title → gist → body) | the link neighborhood by ring |
| Skill | `skill` (`sk:<slug>` or a section `sk:<slug>~N`) | whole: the **section map** — one `~N` row per H2, never the body; section: the reading-order span | the wikilink ring — `see-also` out, `see-also-by` in |

A **chunk eye** (the split within a cluster) exists only where chunks
mint a handle — `paper`/`patent`/`datasheet`/`cfp`/`edgar` chunks do;
`web`/`youtube` chunks don't (gr702962: their cluster-map rows print
`<ref>~<ord>` selectors instead). Quest-log `ql<id>` chunk handles take
the document eye, not the quest card eye. Read one with a plain `get` —
`get {"path": "web/get", "id": "wb<N>~3"}`; under `extent=` that selector is
refused, because an eye focuses the *whole* ref.

A skill is an H2 tree, so its eye is a tree eye (gr568475): focus one
section with `sk:<slug>~N` and the `fisheye` rung renders the same
graduated reading-order span a draft section gets — verbatim center,
summary neighbours, `kwd` rim — over the skill's sections. A whole-skill
eye at `fisheye` renders the section map instead: one `~N` row per
section (heading, targeting questions, size), never the body — read a
section by focusing its `~N` handle. `verbatim` on either eye still
renders the text whole. A plain `get {"path": "skill/get", "id": "<slug>"}` over
~6 kB likewise serves the section index first; `extent='verbatim'`
fetches the body (`full=true` is the deprecated spelling).

`Unsupported`, with the reason: a **whole draft or plan** (the eye
focuses one section — `view='toc'` lists the `dc<id>` handles); a
**measure** (a row of a run, not a node — fish-eye its paper or quest);
the stateless compute providers (`calc`, `math`,
`provenance`, `random`: no stored ref, no handle); **`md`**
(file-backed, no refs row); **`tag`** (a vocabulary row). **`python`**
has its own code eye (callers/callees/module members/tests at the same
rungs — `precis-python-help`).

## The spatial neighborhood (the `fisheye` rung on a section)

For a tree kind (`draft`/`plan`), `fisheye` renders a **graduated,
forward-biased span over reading-order neighbours** centered on the
focused section:

- **±5** neighbours render **full** (verbatim)
- **±10** render as a **summary** line
- **±15** render as a **keyword** (`kwd`) bookmark
- backward reach is **half** the forward reach (you've passed what's
  behind, you're heading into what's ahead)

The whole span renders under the node's **ancestor branch** so the focus
never floats free of its heading.

## The reference ring (`fisheye+1hop` on a section)

Where the spatial fisheye walks *reading order*, `fisheye+1hop` adds
what the section *points at*, one edge out. Placement (gr703057): a
stored link renders with what it attaches to — whole-record links sit
under the header, a section link under its own row in the span (the
focused section first and in full); only links on sections the span
didn't display stay in the 1-hop ring. Incoming `authored` (orcid)
links show under **Authorship** (`authored-by:`) on `paper`, `patent`,
quest log, `datasheet`, `draft` and `plan` eyes.

- **Cited** — papers / datasheets / patents the section cites
- **Cross-refs** — other draft/plan chunks it links (`[dc<id>]`)
- **Notes** — memories/findings **linked to** the section (inbound
  `related-to`, `see-also`, `cites`, …)
- **Claims** — a `[fi<id>]` (or `[pub_id]`) cite naming a live claim hub
  explodes into its evidence: the claim, its derived `establishes`
  originator(s) (★, with the grounding chunk when known), a one-line
  corroborator/contradictor count, and its advisory `refines` neighbours
  (`↰ refined by fi<id>` — a sharper claim exists; `↳ refines fi<id>` —
  what this one sharpens). An authorial pin (`[fi<id>>pa5]` /
  `[fi<id>+pa5]`) marks the pinned paper 📌 and notes a divergence from
  the derived originator. A hub nobody has chased yet shows the claim
  with `(no evidence derived yet)`. A composite hub's `conjunct-of`
  atoms are not in the ring — `get {"path": "finding/get", "id": "fi<id>", "view": "links"}`.

Edges only, both directions, each group capped with a visible
`+N more — focus to expand` line. Each row ends `· <n>kB` when the
neighbour's body is 1 kB or more (the stored `ref_body_bytes` row;
an uncomputed ref shows none). A memory merely *about* the section
but never linked is a `search` hit, not a hop.

A **skill** eye has no spatial rung (a file has no corpus position) but
does carry a link ring: the `[[…]]` wikilinks it writes (`see-also`)
and the skills that link to it (`see-also-by`), derived live from the
skill graph — no stored edges, so the pointers can't drift from the
files. `fisheye+2hop` counts what those neighbours link to in the same
shape (`N skill via see-also`); `q='see-also'` expands one first-hop
group, `q='<kind>:see-also'` (`<kind>` = skill) a second-hop one.

## The link neighborhood — one heading per ring, one line per neighbour

On a link or document kind, `fisheye+1hop` lists every ref linked to the
focus, either direction, under one heading per ring group, each
`(group, label)` block capped at 8 with a `… +N more` line. On a
chunked document the same links render with their attachment first —
whole-record links under the header, chunk links under their chunk row,
the focused chunk first and in full — and the ring then holds only what
isn't shown inline: links on undisplayed chunks, and ref-level groups
such as **Authorship** for an incoming `authored` (orcid) edge. Each line
reads from the focus's side: an edge it is the source of keeps its name
(`serves: qu12`), an edge pointing at it reads as the inverse
(`served-by: qu7`, `contradicted-by: pa3`), and an inbound edge with no
inverse reads `<-establishes: pa5` ("pa5 establishes this"). Each row
carries the stored body size (`· <n>kB` from 1 kB; none while
recompute is pending). `AUDIT:ungrounded-number` neighbours are flagged.
A memory with a mirrored file reads `me4641 (diagnosis.md)`. A row
trailing `· suspect` is an edge whose target changed since a memory
linked it (the edge's stored `asserted_fingerprint` no longer matches
the target's sha) — re-read the target, then re-link to clear
(`precis-link-help`).

Parallel edges to the **same** neighbour collapse into one row:
`<-corroborates: pa5 — …  ×4 (pc11 ~29 · pc12 ~28 · +2 more)`. `×N`
counts edges; the handles are the neighbour's passages to `get`. A
chunk-grounded edge also names the *focus's own* chunk it pins on this
side — `via pc118 ~12` — so a rolled-up relationship keeps a route back
to the passage that carries it; a ref-level edge has no `via`. Group
headers count targets and edges apart when they differ —
`<-corroborates (1 target · 2 edges):` — and a capped block's
`… +N more` line states `showing S of T` so a partial ring never reads
as complete.

A row's why is composed: a link's `reason` appends ` — <reason>` (also in
the Links table and `view='links'`); a `considered` edge appends its
verdict, depth, date and reason. With more than one `considered` edge the
label line is count-first, `considered (3: 2 not useful · 1 uncertain):`,
then at most 3 rows and `… +K more · get {"path": "memory/get", "id": "me<N>", "view": "considerations"}` — the ledger. `precis-link-reason-help`.

## The ring groups — relation → heading

| Ring | Relations | Worked example |
|---|---|---|
| **Claim graph** | `establishes`, `corroborates`, `contradicts`, `refines`, `conjunct-of`, `disputes`, `motivated-by` | `get {"path": "finding/get", "id": "fi42", "extent": "fisheye+1hop"}` → `Claim graph:` · `<-establishes: pa5 — …` · `<-refines: fi77 — …` (fi77 refines this); a claim hub leads with its trust posture (`precis-finding-help`) |
| **Roadmap** | `serves`, `served-by` | `get {"path": "quest/get", "id": "qu12", "extent": "fisheye+1hop"}` → `Roadmap:` · `serves: qu3 — Grow the mesh` · `served-by: qu40 — …` · `served-by: pa88 — …`; a todo that `serves` a quest shows the same block. Serving **sub-quests list before any paper** — a hub with hundreds of serving papers can't hide them behind the cap |
| **Dependencies** | `blocks`, `blocked-by` | `get {"path": "todo/get", "id": "td17", "extent": "fisheye+1hop"}` → `Dependencies:` · `blocked-by: td9 — …`; either stored slug reads from the focus's side |
| **Taxonomy** | `specialises`, `generalises`, `instance-of`, `has-instance`, `quantifies`, `quantified-by` | `get {"path": "taxon/get", "id": "tn88", "extent": "fisheye+1hop"}` → `Taxonomy:` · `specialises: tn2 — Faradaic efficiency` · `has-instance: me5 — FE at −0.5 V` |
| **Concepts** | `has-prerequisite`, `prerequisite-of`, `analogy-of`, `contrasts-with` | `get {"path": "concept/get", "id": "cn9", "extent": "fisheye+1hop"}` → `Concepts:` · `has-prerequisite: cn4 — Maxwell counting` |
| **Parts** | `contains`, `part-of`, `made-of`, `used-in` | `get {"path": "component/get", "id": "cp3", "extent": "fisheye+1hop"}` → `Parts:` · `contains: cp7 — Bipolar plate`; on `cp7` the same row reads `part-of: cp3`; a memory section `part-of` its file reads `contains:` on the file's eye |
| **Argument** | `entails`, `entailed-by`, `qualifies`, `qualified-by`, `derived-from`, `derived-into` | `get {"path": "memory/get", "id": "me12", "extent": "fisheye+1hop"}` → `Argument:` · `derived-from: me3 — …` (the proof tree itself: `view='argument'`, `precis-memory-help`) |
| **Notes & links** | `related-to`, `see-also`, `supports`, `cites`, `generalises`, `corrects` | `get {"path": "paper/get", "id": "pa5", "extent": "fisheye+1hop"}` → `Notes & links:` · `related-to: me77 — Read this for the floppy modes`; a finding joins a quest by `serves` (a `supports` edge on a quest is refused), so it reads `served-by:` under `Roadmap` on the quest, listed after sub-quests and before papers |
| **Considered** (listed last) | `considered` (an inbound edge reads `<-considered`) | `get {"path": "memory/get", "id": "me42", "extent": "fisheye+1hop"}` → `Considered:` · `considered: pa5 — <title> — not useful (abstract, 2026-11-14): lithium-only; question is sodium`; on `pa5` the same edge reads `<-considered: me42 — … — not useful (abstract, 2026-11-14): …` |

A relation outside these groups (`parent`, `draft-of`, `touched`, …) is
structural and not in the ring; `view='links'` lists everything — a page
of rows, then `next:` with the exact `"cursor": "<cursor>"` continuation
until `complete`.

## Narrowing the rings — kinds, space, tags

The rings narrow three ways — `"ring": {"kinds": "memory,quest", "space": "repo-dev", "tags": ["scratch-for:td575121"]}` (every axis
optional; `space` selects inside the closed `SPACE:` tag axis and drops
untagged neighbours; `tags` keeps only neighbours carrying *all* the
listed tags — the AND of `tags` on `search`). First hop, second hop and
`+recall` all honour it. The `?kind=&space=` state on the browser page
`/eye/<handle>` is the same narrowing; a draft/plan section eye (reading
order, not link edges) has no ring to narrow, and a skill eye's ring
narrows on `kinds` only — a file carries no `SPACE:` or open tags, so
either filter empties it.

A **quest** eye opens with its gist — the striving statement +
`rubric:`/`demand:`/`supply:` lines from meta — not its logbook
(`view='logbook'`).

A **todo** eye adds `status: <STATUS> · prio: <N>` to the focal card
(prio is the effective sort value — unset rides as the default 5, and
the ladder name rides along: `prio: 5 (normal)`) and a
`— tree —` ring at `fisheye+1hop`: parent, peers, children from
`parent_id`, or a `lone leaf` line when it has none. These sit alongside
its `Dependencies:` and other link groups (`precis-todo-help`).

## Memory rings

Memory eyes accept `id=[...]` (up to 50) at every fisheye rung, including
`fisheye+1hop+recall`. Focuses render in caller order, duplicates
collapsed, sharing one extent, ring and `q=`; missing or deleted IDs
get per-ID blocks, malformed IDs refuse the batch, and results keep
whole focus blocks naming unread IDs for continuation.

On a **memory** focus the same rings read: `part-of` to its hub (or
summary node) under `Parts:` on both ends — and on the `section:index`
hub itself every member lists under `contains:`, one line each,
exempt from the 8-cap (a `… +N more` line past 300 expands with
`q='contains'`); a `qualifies` edge (gotcha → thread) under `Argument:`
on both ends; a `[handle]` mention in the body materialises
`related-to` under `Notes & links` on the target's eye; `cites` lands
under `Notes & links`, `derived-from` under `Argument`. Every label
block caps at 8 — `related-to` is the default write and the most
numerous, so it is the first group to fold behind `… +N more`.

## The second hop (`fisheye+2hop`)

What the ring's refs link to, excluding the focus and the ring itself,
as one count line per kind and relation: `12 paper via cites` reads
"twelve papers that the ring's refs cite". Counts keep a hub with
hundreds of second-hop edges inside one response. To list one group,
repeat the call with `q='<kind>:<label>'`:

```python
get {"path": "finding/get", "id": "fi42", "extent": "fisheye+2hop"}  # counts
get {"path": "finding/get", "id": "fi42", "extent": "fisheye+2hop", "q": "paper:cites"}  # that group, ≤40 refs
```

`more()` is gone with the pages — a `+N more` fold is a render cap,
not a page; expand a folded group by narrowing (`q=` here,
`"ring": "<ring>"` on the ring).

For an **exploratory** memory/hub/index read — orienting a task or
discovering useful connections — `fisheye+2hop` is the preferred
starting extent (the canonical procedure, Reto 2026-11-04): read the
focus and direct links, take the second-hop counts as leads, and
expand only the groups relevant to the task. Stop when there is
enough context to decide the next action; do not expand every group
or load the whole graph. An explicit request for a narrow read stays
narrow — keep the requested extent/selector, add no graph context and
no `+recall`.

A count is not a list of inspected evidence. Distinguish counted,
listed and read refs, and report any `+N more` fold, clipped body,
render cap or failed expansion that limits a claim — with the
narrowing call that would follow it. Absence from a bounded view is
not proof of absence. A second-hop group pools links from the whole
direct ring: verify a member's provenance path before attributing it
to the focus.

For **mutation review** — "who relies on this ref before I edit or
delete it" — `view='dependants'` is the paged answer, not the eye:
`get {"path": "memory/get", "id": "me<N>", "view": "dependants", "depth": 2, "limit": 25}`
lists rely-side refs (direct + transitive) with an explicit `complete` /
`INCOMPLETE` footer and a `next:` cursor call. The fisheye rings stay
the exploratory read — they fold at render caps and never claim a
rely-side census.

## Read the same neighborhood in a browser

`/eye/<handle>?extent=<rung>` renders the same text the `get` returns,
every handle in it a link to its own focus page, the ladder as a row of
links; `/eye/` takes a handle or a query. A draft section also has the
three-pane reader, `/smartdraft/<draft-slug>?focus=dc<id>`.

## Don't confuse `fisheye` with `view='toc'`

`view='toc'` (`precis-toc-help`) is a **separate, recursive drill-down**
render for long documents — you pick a range, it re-clusters, you drill
again; its `kinds:` line is the authoritative list of where it works.
`fisheye` is the opposite move: you've already picked one node and want
its immediate surroundings rendered around it.

## See also

- [[precis-draft-help]] — draft chunk addressing, editing
- [[precis-toc-help]] — the recursive drill-down TOC render
- [[precis-get-help]] — the get tool generally
- [[precis-paper-help]] — paper chunk handles (pc<id>), citation export
- [[precis-relations]] — link relation vocabulary (cites, see-also, …)
- [[precis-taproot-help]] — the Claims group's claim hubs, evidence edges
- [[precis-memory-help]] — the memory walk, view='argument'
- [[precis-link-reason-help]] — the why on a ring row
