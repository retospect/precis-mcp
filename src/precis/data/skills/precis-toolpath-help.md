---
id: precis-toolpath-help
family: core
title: precis — canonical call sequences per scenario
summary: toolpaths — the canonical get/search/put/edit/tag/link sequence for each common goal, with the skill to read for depth
answers:
  - I know what I want to accomplish but not which verbs to call — where do I start?
  - what's the call sequence to mint a claim hub?
  - how do I run an async paper-search campaign?
  - how do I wire a job under a todo?
  - a search(kind='skill') reply looks like an error — should I reword the query?
applies-to: all
tags: [orientation, workflow]
status: active
---

# precis-toolpath-help — the canonical call sequence per goal

Start here when you know *what you want to accomplish* but not *which
verbs, in what order*. Each row below is a **toolpath**: the minimal
canonical sequence for one scenario, plus the skill to read for the
full surface. Seven verbs — `get` / `search` / `put` / `edit` /
`delete` / `tag` / `link` — apply to every kind that supports them; the
kinds table + address grammar live in `precis-overview`.

Addressing (`id=` vs `q=`) and `kind=` requirements: [[precis-overview]].

**Before a native tool, check for a precis kind.** External content that
precis already fetches + caches goes through a `kind`, never a native library
or ad-hoc web scrape: a **YouTube** URL → `get(kind='youtube', id=…)` (not
`youtube_transcript_api`); an arbitrary **web page** → `get(kind='web', …)`;
**Wikipedia** → `kind='wikipedia'`; a **web search** → `kind='websearch'`.
When unsure, `search(kind='skill', q='<the thing>')` first — reaching for a
native tool and only falling back to precis on failure is the slow path.

**Reading a `search(kind='skill')` reply — three outcomes, three responses.**
A ranked table → pick a slug and `get` it. `no skills mention '…'` means the
search *ran* and matched nothing: reword **once** if the phrasing was unusual,
then stop rewording and `get(kind='skill', id='toc')` — the skill is likely
named differently, or the thing isn't a skill. A *permission* or *error* reply
(`… haven't granted it yet`, `[error:…]`, a timeout) means the tool **didn't
run at all**: do **not** reword — a reworded query hits the same block and
wastes the turn. Report the tool as unavailable and move on. Rewording only
ever helps the middle case; it never unblocks a blocked or errored call.

## Find things

| Goal | Toolpath | Depth |
|---|---|---|
| Find content by topic | `search(q='...')` (cross-kind) or `search(kind='paper', q='...')` | `precis-search-help` |
| Search this repo's own docs and skills prose | `search(kind='md', q='...')` | `precis-md-help` |
| Read a thing you can name | `get(kind='paper', id='wang2020state')` / `get(kind='todo', id=122)` | `precis-get-help` |
| Read or tag several gripes/alerts/todos you already hold | `get(kind='gripe', id=[42, 43])` (one summary block per id, ≤50) / `tag(kind='todo', id=[...], add=[...])` (one transaction) | `precis-gripe-help` |
| Read one section / chunk | `get(id='pa5~40')` or a chunk handle `get(id='pc890282')` | `precis-addressing-help` |
| Read a chunk + its neighborhood | `get(id='pc890282', extent='fisheye')` — any chunk handle (`pc`, `dc41`, …) takes `extent=` | `precis-fisheye-help` |
| Browse a paper's structure | `get(kind='paper', id='wang2020state', view='toc')` | `precis-toc-help` |
| Broad paper retrieval | `search(kind='paper', queries=[...], answers=[...HyDE])` — one row per paper; `unique_per='chunk'` drills | `precis-search-help` |
| Deep async paper campaign | `search(kind='paper', q='...', good=True)` → poll the job handle | `precis-search-help` |
| Which skill do I need? | `get(kind='skill', id='toc')` / `search(kind='skill', q='your goal')` | `precis-overview` |
| Stumble into something new | `get(kind='random')` | `precis-random-help` |
| Debug a ref's hidden state | `get(kind='todo', id=122, view='raw')` (dumps `meta`; oversized values elide) | `precis-todo-help` |
| Inspect a ref's link graph | `get(kind='todo', id=122, view='links')` | `precis-relations` |
| Read a ref's event trail | `get(kind='todo', id=122, view='log')` | — |
| Check the inbox / read one message | `get(kind='email')` → `get(kind='email', id='INBOX/<uid>')` | `precis-email-help` |

Which kinds accept `view='raw'`/`'links'`/`'log'`, and which expose
their own view set instead, is in `precis-overview`.

## Capture and edit

| Goal | Toolpath | Depth |
|---|---|---|
| File a task | `put(kind='todo', text='...', tags=['PRIO:high'])` | `precis-todo-help` |
| File a bug in precis itself | `put(kind='gripe', text='exact command; expected; actual')`; no duplicate search or filing cap; dogfooding adds `tags=['dogfood', 'topic:<area>']`; read-only agents report `FRICTION` for their coordinator to file | `precis-gripe-help` |
| Run a manual builder wave over gripes: one code todo per gripe carries the brief, handoff and verdict | `put(kind='todo', parent_id=559473, body='<brief>', meta={'llm_tier': None}, link='gripe:N', rel='fixes')`; then `handoff:` / `review:` comments on the todo | `precis-gripe-loop-help` |
| Run a question round before a flagged build | `search(kind='memory'|'conv'|'paper', q=...)` first, then `put(kind='todo', id=N, text='grill: ...')` for what stays open | `precis-grill-me-help` |
| Keep a note for later | `put(kind='memory', text='...')` | `precis-memory-help` |
| Capture a term into the learner's knowledge graph | `put(kind='concept', text='<name> — <definition>')` (`dry_run` previews near-duplicates); typed edges `has-prerequisite`/`analogy-of`/`contrasts-with` | `precis-concept-help` |
| Rewrite a region of a file | `edit(kind='markdown', id='notes/x.md', find='...', text='...')` | `precis-edit-help` |
| Delete a matched span | `edit(..., find='...', text='')` | `precis-edit-help` |
| Rewrite a todo in place | `edit(kind='todo', id=122, mode='replace', text='...')` | `precis-todo-help` |
| Soft-delete a ref (a duplicate/spam gripe; fixed gripes close via `STATUS:done`) | `delete(kind='gripe', id=42)` | `precis-delete-help` |
| Classify / prioritise | `tag(kind='todo', id=122, add=['STATUS:done'])` | `precis-tag-help`, `precis-tags` |
| Connect two refs | `link(kind='todo', id=141, target='todo:158', rel='blocked-by')` | `precis-link-help`, `precis-relations` |
| Recover an oversized response | The result returns a head + outline + `next:`/`rest:` line — read the rest via the targeted section/range calls the outline names | `precis-toon` |

Closed-prefix (`STATUS:`/`PRIO:`/`SRC:`/`CACHE:`) replace-within-axis
semantics live in `precis-tags`.

## Tool answers (no slugs, pass `q=`)

| Goal | Toolpath | Cost |
|---|---|---|
| Exact / symbolic math | `get(kind='calc', q='integrate(sin(x)**2, x)')` | free |
| Unit conversion | `get(kind='calc', q='3 ft to m')` · `q='1 ton to kg'` (local, exact, disambiguates ton/gallon/oz) | free |
| Current time / zone conversion | `get(kind='time')` · `get(kind='time', q='2026-10-09 14:30', args={'to': 'Asia/Tokyo'})` | free |
| Real-world fact | `get(kind='math', q='speed of light in km/h')` | paid |
| Fetch + extract a URL | `get(kind='web', q='https://example.com')` | free |
| One Wikipedia article | `get(kind='wikipedia', q='CRISPR gene editing')` | free |
| Fast factual web search | `get(kind='websearch', q='latest perovskite results')` | paid |
| Video transcript | `get(kind='youtube', q='<video id>')` | free |
| Semantic Scholar lookup | `get(kind='semanticscholar', q='single-atom catalyst')` | free |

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
| See project dashboard | `search(kind='todo', view='projects')` | `precis-todo-tree-help` |
| Drill into one project's tree | `get(kind='todo', id=122, view='tree')` | `precis-todo-tree-help` |
| Doable leaves in a subtree | `search(kind='todo', view='doable', args={'under': N})` | `precis-todo-tree-help` |
| What needs my attention | `search(kind='todo', view='attention')` | `precis-todo-tree-help` |
| Split a task | children via `put(..., parent_id=122)` | `precis-decomposition-help` |
| Sketch a thread's reasoning outline | `put(kind='plan', id='x-plan', title='…', project=N)`, then add `pe<id>` nodes | `precis-plan-help` |
| Judge a business idea (go / pivot / no-go) | `search(kind='memory', tags=['bizplan:*'], view='toc')`, then a plan root + assumption nodes | `precis-business-plan-help` |
| Wait on a condition | leaf with `meta.auto_check` | `precis-auto-todo-help` |
| Recurring work | `meta.schedule` set | `precis-recurring-help` |
| Run a job under a todo | set `meta.executor`; `minter` mints a `kind='job'` | `precis-minter-help`, `precis-job-help` |
| Send an existing todo to a factory lane | `edit(kind='todo', id=N, args={'meta': {'op': {'type': 'run_slice'}}})` + `tag(add=['plan:N'])` | `precis-job-help`, `precis-job-factory-help` |
| Get a gripe fixed, or submit other code work to the dark factory | `put(kind='todo', mode='plan', args={'template': 'gripe-fix', 'gripe_id': N})`; wait `get(kind='todo', id=N, args={'wait': 900})` | `precis-factory-submit-help` |
| Read raw worker_logs (no Bash/SQL) | `get(kind='job', id='/logs?handler=<name>&since=24&level=WARNING')` | `precis-job-observe-help` |

## Authoring artifacts — models & files

| Goal | Toolpath | Depth |
|---|---|---|
| Chunk-native document | `kind='draft'` (chunks addressed `¶<handle>`) | `precis-draft-help` |
| `.tex` file store | `kind='tex'` (section-aware blocks) | `precis-tex-help` |
| Parametric solid model | `kind='cad'` (node-list, analytic probes) | `precis-cad-help` |
| Atomistic cell + bonds | `kind='structure'` (DFT ladder) | `precis-structure-help` |
| Molecular-machine block tree (rotaxane, motor) | `kind='se'`, `mode='atomic'` (blocks, ports, connects, threading, `bind_structure` into a `structure` design) | `precis-se-help` |
| Turn an `se` block into a printed part (STL/3MF) | `realize` (mint the cad implementation) → `view='print'` (build orientation, process DRC, export) → `view='fab'` (the whole design's fabrication plan) | `precis-se-print-help` |
| Check a design's fit/interference | `get(kind='se', id=..., view='fit')` — mesh check on real cad; `args={'recompute': true}` forces live, else the stored import report + new/cleared diff | `precis-se-fit-help` |
| PCB netlist + placement | `kind='pcb'` + `kind='part'` / `kind='datasheet'` | `precis-pcb-help` |
| PCB requirements → fab (record why a part was chosen, budgets, BOM home) | `kind='memory'` selection records + `kind='pcb'` — the 11-step flow | `precis-pcb-design-flow-help` |

## Authoring artifacts — materials, components, reactions

| Goal | Toolpath | Depth |
|---|---|---|
| Sourced material property (density, yield strength, ...) | `put(kind='material', id='<slug>', property='<prop_id>', value=..., unit='<canonical unit>')` — entity first, canonical units only | `precis-material-help` |
| Materials with property in a range | `search(kind='material', property='thermal_conductivity', max=0.05)` | `precis-material-help` |
| Record what a reaction actually yielded | `put(kind='rxn', id='<slug>', rxn_smiles='A.B>>C')` then `put(kind='rxn', id='<slug>', property='yield', value=83, unit='%', conditions={...}, method='measured', source='paper:<slug>', chunk='pc123')` | `precis-rxn-help` |
| Precedent for a step ("what do amide couplings yield?") | `search(kind='rxn', property='yield', min=70, reaction_class='RXNO:...')` — works for a target nobody has made, since precedent transfers by transformation, not by molecule | `precis-rxn-help` |
| Sourced component spec (bolt/hose/bearing/...) | `put(kind='component', id='<slug>', spec='<spec_id>', value=..., unit='<canonical unit>')` — entity first (`category=` required), canonical units only | `precis-component-help` |
| Component made of a material | `put(kind='component', id='<slug>', made_of='material:<slug>')` | `precis-component-help` |
| Components with spec in a range | `search(kind='component', spec='max_working_pressure', min=20, category='hose')` | `precis-component-help` |
## Authoring artifacts — claims, citations & cards

| Goal | Toolpath | Depth |
|---|---|---|
| Organize artifacts | `kind='folder'` + `link(rel='parent')`; `search(folder=...)` | `precis-folder-help` |
| Verified claim → source | `kind='citation'` / `kind='finding'` | `precis-citation-help`, `precis-finding-help` |
| Find/cite a cross-paper claim hub | `search(kind='finding', tags=['TAPROOT:claim'])` → cite `[fi<id>]` (living) or pin `[fi<id>>pa5]` | `precis-taproot-help` |
| Only claims that are actually settled | `search(kind='finding', q=…, args={'trust': 'verified'})` — evidence-backed + unopposed (`'signed'` is provenance, a separate axis, not a higher bar); read the `state`/`support`/`flags` columns; `args={'trust': 'disputed'}` for what's opposed | `precis-finding-help` |
| What is this claim's shape in the graph? | `get(kind='finding', id='fi<id>', view='fisheye+1hop')` — trust posture, then evidence/`refines`/`conjunct-of` one edge out | `precis-finding-help`, `precis-fisheye-help` |
| Mint a claim hub | **`search(kind='finding', q='<the sentence>', status='*', mode='semantic')` first** — attach to an existing hub rather than mint a near-duplicate — then `put(kind='finding', args={'supporters': …})` | `precis-taproot-mint-help`, `precis-notation-canon` |
| Convert a draft's legacy `[pc]`/`[pa]` cites into hub cites | `put(kind='job', job_type='taproot_backfill', params={'scope': '<slug>'})` or `precis taproot backfill --draft <slug>` | `precis-taproot-backfill-help` |
| Reusable reasoning step beside a draft | `kind='memory'` tagged `kind:lemma`/`kind:inference`, `entails`/`derived-from` edges → `get(view='argument')` | `precis-argument-help` |
| Spaced-repetition cards (Anki) | **`search(kind='anki', q=…)` first (dedup)** → `put(kind='anki', text='… {{cN::…}} …', tags=['deck-<topic>'])` → syncs to AnkiWeb | `precis-cloze` (craft), `precis-anki-help` (ref) |
| Cards I keep forgetting | `get(kind='anki', id='/leeches')` → fix the cloze (tag `precis-fix` in Anki) or study more | `precis-anki-help` |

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
| Plan a synthesis to a target | `put(kind='route', id='<slug>', target='<SMILES>', engine='aizynth')` → `get(kind='route', id='<slug>')` / `view='metrics'` | `precis-lab-help` |
| Fold a protein from its sequence | `put(kind='protein', id='<slug>', sequence='<AA>', engine='alphafold3')` → `get(kind='protein', id='<slug>')` | `precis-protein-help` |
| See a fold in 3D | `get(kind='protein', id='<slug>', view='structure')` → `get(kind='structure', id='<slug>-fold')` | `precis-structure-help` |
| Explore a catalyst reaction network (barriers, rate-limiting step) | `put(kind='pathway', id='<slug>', mode='preview', text='...')` → drop `mode='preview'` to compute | `precis-pathway-help` |
| Compose them toward a research goal | search prior art → mint route/fold → read metrics/pLDDT → iterate | `precis-lab-help` |

## See also

- [[precis-overview]] — kinds table + address scheme + view roster
- [[precis-tags]] — tag axis vocabulary
- [[precis-help]] — verb table from the live registry (synthesized,
  not a file — still a valid wikilink target)
- [[toc]] — every skill, one-line synopsis (synthesized alias of
  [[precis-toc]])

---
Read `precis-overview` for the full kinds catalogue and the handle /
address grammar; this file is the *sequence* index, that one is the
*surface* map.
