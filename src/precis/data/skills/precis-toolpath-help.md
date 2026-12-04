---
id: precis-toolpath-help
family: core
title: precis — canonical call sequences per scenario
summary: toolpaths — the canonical call sequence for each common goal, with the skill to read for depth
answers:
  - I know what I want to accomplish but not which calls to make — where do I start?
  - what's the call sequence to mint a claim hub?
  - how do I run an async paper-search campaign?
  - how do I wire a job under a todo?
  - a search {"t": "skill"} reply looks like an error — should I reword the query?
applies-to: all
tags: [orientation, workflow]
status: active
---

# precis-toolpath-help — the canonical call sequence per goal

Start here when you know *what you want to accomplish* but not *which
calls, in what order*. Each row below is a **toolpath**: the minimal
canonical sequence for one scenario, plus the skill to read for the
full surface. Four tools — `get`, `search`, `create`, `destroy` — take
the calls; a call's `"path"` is `"<kind>/<action>"` (`memory/get`,
`memory/put`, `memory/edit`, `memory/tag`, `memory/link`,
`memory/delete`) and `search` names its kind with `"t"`. The kinds table
+ address grammar live in `precis-overview`.

Addressing (`id` vs `q`), paths and help (`"path": "<kind>/?"`): [[precis-overview]].

**Before a native tool, check for a precis kind.** External content that
precis already fetches + caches goes through a `kind`, never a native library
or ad-hoc web scrape: a **YouTube** URL → `get {"path": "youtube/get", "id": "<id>"}` (not
`youtube_transcript_api`); an arbitrary **web page** → `get {"path": "web/get", "q": "<url>"}`;
**Wikipedia** → `get {"path": "wikipedia/get", "q": "<topic>"}`; a **web search** →
`get {"path": "websearch/get", "q": "<query>"}`.
When unsure, `search {"t": "skill", "q": "<the thing>"}` first — reaching for a
native tool and only falling back to precis on failure is the slow path.

**Reading a `search {"t": "skill"}` reply — three outcomes, three responses.**
A ranked table → pick a slug and `get` it. `no skills mention '…'` means the
search *ran* and matched nothing: reword **once** if the phrasing was unusual,
then stop rewording and `get {"path": "skill/get", "id": "toc"}` — the skill is likely
named differently, or the thing isn't a skill. A *permission* or *error* reply
(`… haven't granted it yet`, `[error:…]`, a timeout) means the tool **didn't
run at all**: do **not** reword — a reworded query hits the same block and
wastes the turn. Report the tool as unavailable and move on. Rewording only
ever helps the middle case; it never unblocks a blocked or errored call.

## Find things

| Goal | Toolpath | Depth |
|---|---|---|
| Find content by topic | `search {"q": "..."}` (cross-kind) or `search {"t": "paper", "q": "..."}` | `precis-search-help` |
| Search this repo's own docs and skills prose | `search {"t": "md", "q": "..."}` | `precis-md-help` |
| Read a thing you can name | `get {"path": "paper/get", "id": "wang2020state"}` / `get {"path": "todo/get", "id": 122}` | `precis-get-help` |
| Read or tag several gripes/alerts/todos you already hold | `get {"path": "gripe/get", "id": [42, 43]}` (one summary block per id, ≤50) / `create {"path": "todo/tag", "id": [158, 159], "add": ["STATUS:done"]}` (one transaction) | `precis-gripe-help` |
| Read one section / chunk | `get {"path": "paper/get", "id": "pa5~40"}` or a chunk handle `get {"path": "paper/get", "id": "pc890282"}` | `precis-addressing-help` |
| Read a chunk + its neighborhood | `get {"path": "paper/get", "id": "pc890282", "extent": "fisheye"}` — any chunk handle (`pc`, `dc41`, …) takes `extent=` | `precis-fisheye-help` |
| Browse a paper's structure | `get {"path": "paper/get", "id": "wang2020state", "view": "toc"}` | `precis-toc-help` |
| Broad paper retrieval | `search {"t": "paper", "queries": ["<question>", "<rephrase>"], "answers": ["<a hypothetical answer>"]}` — one row per paper; `unique_per='chunk'` drills | `precis-search-help` |
| Deep async paper campaign | `search {"t": "paper", "q": "...", "good": true}` → poll the job handle | `precis-search-help` |
| Which skill do I need? | `get {"path": "skill/get", "id": "toc"}` / `search {"t": "skill", "q": "your goal"}` | `precis-overview` |
| Stumble into something new | `get {"path": "random/get"}` | `precis-random-help` |
| Debug a ref's hidden state | `get {"path": "todo/get", "id": 122, "view": "raw"}` (dumps `meta`; oversized values elide) | `precis-todo-help` |
| Inspect a ref's link graph | `get {"path": "todo/get", "id": 122, "view": "links"}` | `precis-relations` |
| Read a ref's event trail | `get {"path": "todo/get", "id": 122, "view": "log"}` | — |
| Check the inbox / read one message | `get {"path": "email/get"}` → `get {"path": "email/get", "id": "INBOX/<uid>"}` | `precis-email-help` |

Which kinds accept `view='raw'`/`'links'`/`'log'`, and which expose
their own view set instead, is in `precis-overview`.

## Capture and edit

| Goal | Toolpath | Depth |
|---|---|---|
| File a task | `create {"path": "todo/put", "text": "...", "tags": ["PRIO:high"]}` | `precis-todo-help` |
| File a bug in precis itself | `create {"path": "gripe/put", "text": "exact command; expected; actual"}`; no duplicate search or filing cap; dogfooding adds `"tags": ["dogfood", "topic:<area>"]`; read-only agents report `FRICTION` for their coordinator to file | `precis-gripe-help` |
| Run a manual builder wave over gripes: one code todo per gripe carries the brief, handoff and verdict | `create {"path": "todo/put", "parent_id": 559473, "body": "<brief>", "meta": {"llm_tier": null}, "link": "gripe:N", "rel": "fixes"}`; then `handoff:` / `review:` comments on the todo | `precis-gripe-loop-help` |
| Run a question round before a flagged build | `search {"t": "memory,conv,paper", "q": "<the open question>"}` first, then `create {"path": "todo/put", "id": "<N>", "text": "grill: ..."}` for what stays open | `precis-grill-me-help` |
| Keep a note for later | `create {"path": "memory/put", "text": "..."}` | `precis-memory-help` |
| Capture a term into the learner's knowledge graph | `create {"path": "concept/put", "text": "<name> — <definition>"}` (`dry_run` previews near-duplicates); typed edges `has-prerequisite`/`analogy-of`/`contrasts-with` | `precis-concept-help` |
| Rewrite a region of a file | `create {"path": "markdown/edit", "id": "notes/x.md", "find": "...", "text": "..."}` | `precis-edit-help` |
| Delete a matched span | `create {"path": "markdown/edit", "id": "notes/x.md", "find": "...", "text": ""}` | `precis-edit-help` |
| Rewrite a todo in place | `create {"path": "todo/edit", "id": 122, "mode": "replace", "text": "..."}` | `precis-todo-help` |
| Soft-delete a ref (a duplicate/spam gripe; fixed gripes close via `STATUS:done`) | `destroy {"path": "gripe/delete", "id": 42}` | `precis-delete-help` |
| Classify / prioritise | `create {"path": "todo/tag", "id": 122, "add": ["STATUS:done"]}` | `precis-tag-help`, `precis-tags` |
| Connect two refs | `create {"path": "todo/link", "id": 141, "target": "todo:158", "rel": "blocked-by"}` | `precis-link-help`, `precis-relations` |
| Recover an oversized response | The result returns a head + outline + `next:`/`rest:` line — read the rest via the targeted section/range calls the outline names | `precis-toon` |

Closed-prefix (`STATUS:`/`PRIO:`/`SRC:`/`CACHE:`) replace-within-axis
semantics live in `precis-tags`.

## Tool answers (no slugs, pass `q`)

| Goal | Toolpath | Cost |
|---|---|---|
| Exact / symbolic math | `get {"path": "calc/eval", "q": "integrate(sin(x)**2, x)"}` | free |
| Unit conversion | `get {"path": "calc/eval", "q": "3 ft to m"}` · `get {"path": "calc/eval", "q": "1 ton to kg"}` (local, exact, disambiguates ton/gallon/oz) | free |
| Current time / zone conversion | `get {"path": "time/at"}` · `get {"path": "time/at", "q": "2026-10-09 14:30", "to": "Asia/Tokyo"}` | free |
| Real-world fact | `get {"path": "math/get", "q": "speed of light in km/h"}` | paid |
| Fetch + extract a URL | `get {"path": "web/get", "q": "https://example.com"}` | free |
| One Wikipedia article | `get {"path": "wikipedia/get", "q": "CRISPR gene editing"}` | free |
| Fast factual web search | `get {"path": "websearch/get", "q": "latest perovskite results"}` | paid |
| Video transcript | `get {"path": "youtube/get", "q": "<video id>"}` | free |
| Semantic Scholar lookup | `get {"path": "semanticscholar/get", "q": "single-atom catalyst"}` | free |

`calc` needs an explicit unit on numeric trig angles (`sin(30 deg)`=1/2,
`sin(1.5 rad)`; bare `sin(30)` is rejected) and keeps symbolic arguments
(`sin(x)` inside `integrate`/`diff`) sympy-native so calculus comes out
clean. A
`to`/`in`/`->` clause makes `calc` a **local unit converter** (`3 ft to m`,
`100 degC to degF`) — reach for it, not paid `math`/Wolfram, for any
ordinary conversion. Paid tools cache automatically (`precis-cache`).

## The todo tree (intent → execution → review)

| Goal | Toolpath | Depth |
|---|---|---|
| See project dashboard | `search {"t": "todo", "view": "projects"}` | `precis-todo-tree-help` |
| Drill into one project's tree | `get {"path": "todo/get", "id": 122, "view": "tree"}` | `precis-todo-tree-help` |
| Doable leaves in a subtree | `search {"t": "todo", "view": "doable", "under": "<N>"}` | `precis-todo-tree-help` |
| What needs my attention | `search {"t": "todo", "view": "attention"}` | `precis-todo-tree-help` |
| Split a task | children via `create {"path": "todo/put", "text": "<subtask>", "parent_id": 122}` | `precis-decomposition-help` |
| Sketch a thread's reasoning outline | `create {"path": "plan/put", "id": "x-plan", "title": "…", "project": "<N>"}`, then add `pe<id>` nodes | `precis-plan-help` |
| Judge a business idea (go / pivot / no-go) | `search {"t": "memory", "tags": ["bizplan:*"], "view": "toc"}`, then a plan root + assumption nodes | `precis-business-plan-help` |
| Wait on a condition | leaf with `meta.auto_check` | `precis-auto-todo-help` |
| Recurring work | `meta.schedule` set | `precis-recurring-help` |
| Run a job under a todo | set `meta.executor`; `minter` mints a `job` | `precis-minter-help`, `precis-job-help` |
| Send an existing todo to a factory lane | `create {"path": "todo/edit", "id": "<N>", "meta": {"op": {"type": "run_slice"}}}` + `create {"path": "todo/tag", "id": "<N>", "add": ["plan:N"]}` | `precis-job-help`, `precis-job-factory-help` |
| Get a gripe fixed, or submit other code work to the dark factory | `create {"path": "todo/put", "mode": "plan", "template": "gripe-fix", "gripe_id": "<N>"}`; wait `get {"path": "todo/get", "id": "<N>", "wait": 900}` | `precis-factory-submit-help` |
| Read raw worker_logs (no Bash/SQL) | `get {"path": "job/get", "id": "/logs?handler=<name>&since=24&level=WARNING"}` | `precis-job-observe-help` |

## Authoring artifacts — models & files

| Goal | Toolpath | Depth |
|---|---|---|
| Chunk-native document | `draft` kind (chunks addressed `dc<id>`) | `precis-draft-help` |
| `.tex` file store | `tex` kind (section-aware blocks) | `precis-tex-help` |
| Parametric solid model | `cad` kind (node-list, analytic probes) | `precis-cad-help` |
| Atomistic cell + bonds | `structure` kind (DFT ladder) | `precis-structure-help` |
| Molecular-machine block tree (rotaxane, motor) | `se` kind with `"mode": "atomic"` (blocks, ports, connects, threading, `bind_structure` into a `structure` design) | `precis-se-help` |
| Turn an `se` block into a printed part (STL/3MF) | `realize` (mint the cad implementation) → `view='print'` (build orientation, process DRC, export) → `view='fab'` (the whole design's fabrication plan) | `precis-se-print-help` |
| Check a design's fit/interference | `get {"path": "se/get", "id": "<id>", "view": "fit"}` — mesh check on real cad; `"recompute": true` forces live, else the stored import report + new/cleared diff | `precis-se-fit-help` |
| PCB netlist + placement | `pcb` kind + `part` / `datasheet` | `precis-pcb-help` |
| PCB requirements → fab (record why a part was chosen, budgets, BOM home) | `memory` selection records + the `pcb` kind — the 11-step flow | `precis-pcb-design-flow-help` |

## Authoring artifacts — materials, components, reactions

| Goal | Toolpath | Depth |
|---|---|---|
| Sourced material property (density, yield strength, ...) | `create {"path": "material/put", "id": "<slug>", "property": "<prop_id>", "value": "<value>", "unit": "<canonical unit>"}` — entity first, canonical units only | `precis-material-help` |
| Materials with property in a range | `search {"t": "material", "property": "thermal_conductivity", "max": 0.05}` | `precis-material-help` |
| Record what a reaction actually yielded | `create {"path": "rxn/put", "id": "<slug>", "rxn_smiles": "A.B>>C"}` then `create {"path": "rxn/put", "id": "<slug>", "property": "yield", "value": 83, "unit": "%", "conditions": {}, "method": "measured", "source": "paper:<slug>", "chunk": "pc123"}` | `precis-rxn-help` |
| Precedent for a step ("what do amide couplings yield?") | `search {"t": "rxn", "property": "yield", "min": 70, "reaction_class": "RXNO:..."}` — works for a target nobody has made, since precedent transfers by transformation, not by molecule | `precis-rxn-help` |
| Sourced component spec (bolt/hose/bearing/...) | `create {"path": "component/put", "id": "<slug>", "spec": "<spec_id>", "value": "<value>", "unit": "<canonical unit>"}` — entity first (`category` required), canonical units only | `precis-component-help` |
| Component made of a material | `create {"path": "component/put", "id": "<slug>", "made_of": "material:<slug>"}` | `precis-component-help` |
| Components with spec in a range | `search {"t": "component", "spec": "max_working_pressure", "min": 20, "category": "hose"}` | `precis-component-help` |
## Authoring artifacts — claims, citations & cards

| Goal | Toolpath | Depth |
|---|---|---|
| Organize artifacts | `folder` kind; place with `create {"path": "draft/link", "id": "<slug>", "target": "folder:<N>", "rel": "parent"}`; a `"folder": "<folder>"` argument on a search scopes it | `precis-folder-help` |
| Verified claim → source | `citation` / `finding` kinds | `precis-citation-help`, `precis-finding-help` |
| Find/cite a cross-paper claim hub | `search {"t": "finding", "tags": ["TAPROOT:claim"]}` → cite `[fi<id>]` (living) or pin `[fi<id>>pa5]` | `precis-taproot-help` |
| Only claims that are actually settled | `search {"t": "finding", "q": "<q>", "trust": "verified"}` — evidence-backed + unopposed (`'signed'` is provenance, a separate axis, not a higher bar); read the `state`/`support`/`flags` columns; `"trust": "disputed"` for what's opposed | `precis-finding-help` |
| What is this claim's shape in the graph? | `get {"path": "finding/get", "id": "fi<id>", "extent": "fisheye+1hop"}` — trust posture, then evidence/`refines`/`conjunct-of` one edge out | `precis-finding-help`, `precis-fisheye-help` |
| Mint a claim hub | **`search {"t": "finding", "q": "<the sentence>", "status": "*", "mode": "semantic"}` first** — attach to an existing hub rather than mint a near-duplicate — then `create {"path": "finding/put", "title": "<the claim sentence>", "supporters": [{"paper": "pa5", "source_handle": "pc293"}]}` | `precis-taproot-mint-help`, `precis-notation-canon` |
| Convert a draft's legacy `[pc]`/`[pa]` cites into hub cites | `create {"path": "job/put", "job_type": "taproot_backfill", "params": {"scope": "<slug>"}}` or `precis taproot backfill --draft <slug>` | `precis-taproot-backfill-help` |
| Reusable reasoning step beside a draft | `memory` tagged `kind:lemma`/`kind:inference`, `entails`/`derived-from` edges → `get {"path": "memory/get", "id": "me<id>", "view": "argument"}` | `precis-argument-help` |
| Spaced-repetition cards (Anki) | **`search {"t": "anki", "q": "<q>"}` first (dedup)** → `create {"path": "anki/put", "text": "… {{cN::…}} …", "tags": ["deck-<topic>"]}` → syncs to AnkiWeb | `precis-cloze` (craft), `precis-anki-help` (ref) |
| Cards I keep forgetting | `get {"path": "anki/get", "id": "/leeches"}` → fix the cloze (tag `precis-fix` in Anki) or study more | `precis-anki-help` |

## Chemistry / biology (the in-silico lab)

Compute kinds — the engine runs off the request path (mint → poll), the IR is
what you read. Plugin kinds (`route`/`protein`), on where the tool-pack is
enabled; `pathway` is additionally **host-gated** — it's registered only on
the host(s) running the GPU compute lane, so calling it elsewhere raises
`NotFound` with a `routes through the <role> node` hint (expected, not
a bug).

`route` (retrosynthesis) and `pathway` (catalyst reaction-*network*
exploration — intermediates, NEB barriers) are unrelated kinds despite the
similar-sounding names — don't conflate them.

| Goal | Toolpath | Depth |
|---|---|---|
| Plan a synthesis to a target | `create {"path": "route/put", "id": "<slug>", "target": "<SMILES>", "engine": "aizynth"}` → `get {"path": "route/get", "id": "<slug>"}` / `view='metrics'` | `precis-lab-help` |
| Fold a protein from its sequence | `create {"path": "protein/put", "id": "<slug>", "sequence": "<AA>", "engine": "alphafold3"}` → `get {"path": "protein/get", "id": "<slug>"}` | `precis-protein-help` |
| See a fold in 3D | `get {"path": "protein/get", "id": "<slug>", "view": "structure"}` → `get {"path": "structure/get", "id": "<slug>-fold"}` | `precis-structure-help` |
| Explore a catalyst reaction network (barriers, rate-limiting step) | `create {"path": "pathway/put", "id": "<slug>", "mode": "preview", "text": "..."}` → drop `mode='preview'` to compute | `precis-pathway-help` |
| Compose them toward a research goal | search prior art → mint route/fold → read metrics/pLDDT → iterate | `precis-lab-help` |

## See also

- [[precis-overview]] — kinds table + address scheme + view roster
- [[precis-tags]] — tag axis vocabulary
- [[precis-help]] — call table from the live registry (synthesized,
  not a file — still a valid wikilink target)
- [[toc]] — every skill, one-line synopsis (synthesized alias of
  [[precis-toc]])

---
Read `precis-overview` for the full kinds catalogue and the handle /
address grammar; this file is the *sequence* index, that one is the
*surface* map.
