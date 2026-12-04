---
id: precis-overview
family: core
title: precis — four tools, one address scheme
summary: top-level orientation — four tools, call form, address scheme, kinds table, skill index
answers:
  - what verbs does precis support?
  - what tools and calls does precis have?
  - when do I use get vs search vs put?
  - how do I address a specific chunk or section of a ref?
  - what's the difference between id and q?
  - which skill do I need for a given kind?
  - where does my work live — the graph, a file, or SQL?
applies-to: all
status: active
tags: [orientation, verbs]
---

# precis-overview — four tools, one address scheme

Address by **`id` for names, `q` for content**. Four tools — `get`,
`search`, `create`, `destroy` — apply to every kind that supports them.
A call is one JSON object. `"path"` is `"<kind>/<action>"` (the kind,
then what to do with it); every other key is an argument:

```
get {"path": "memory/get", "id": "me1"}
```

## How do I convert units?
**Never convert units yourself — always through the tools.** Write each quantity in the unit you have (`"[3 0 0] nm"`, `12 lbf`) and let the tool convert; for a conversion you need, use `calc/eval` (`get {"path": "calc/eval", "q": "3 ft to m"}`). A hand conversion is a silent-error site this policy exists to remove.

## Verb cheat-sheet
## What are the four tools?
## When do I use get vs search vs put?

| Tool | Path | Use when |
|------|------|----------|
| `get` | `<kind>/get` | You know the name (slug, id, file path) — or you're calling a tool. |
| `search` | none; `t` names the kind | You're looking for content by topic or phrase. |
| `create` | `<kind>/put` | You want to create a new ref (optionally tag/link on creation). |
| `create` | `<kind>/edit` | You want to rewrite a region of an existing file. |
| `create` | `<kind>/tag` | Add or remove tags (`add`, `remove`). |
| `create` | `<kind>/link` | Add or remove a cross-link (`target`, `rel`). |
| `destroy` | `<kind>/delete` | Soft-delete a numeric ref, or delete a region from a file. |

The kind is always in the path, even when `id` names it: a call with a
handle and no path is refused, and the refusal gives the path to use.
`search` has no path: `"t"` is the kind (`"memory"`), several
(`"paper,patent"`), or left out for every kind. A path ending in `?` is
help and runs nothing: `get {"path": "?"}` lists the kinds,
`get {"path": "memory/?"}` the calls of one, `get {"path": "memory/get?"}`
the arguments of one call; `search {"path": "paper/search?"}` shows a
search's narrowing keys. Several calls at once go in one request, each
call a full call of its own; a batch of `create` or `destroy` is checked
whole before any call runs:
`get {"calls": [{"path": "memory/get", "id": "me1"}, {"path": "todo/get", "id": "td2"}]}`.

**A precis web path is a handle, not a page to fetch.** If a user gives
you `/smartdraft/348633`, `/papers/<id-or-slug>` or `/gripes/<id>`, read
it with the MCP (`get {"path": "draft/get", "id": "dr348633"}`,
`get {"path": "paper/get", "id": "<id-or-slug>"}`, `get {"path": "gripe/get", "id": "<id>"}`);
`webfetch` on the web UI returns 401. For a sample, take the outline or
a chunk handle, not the whole body.

## Where does my work live? (the graph is the memory)

In the graph. Papers, extracted numbers, notes, findings, experiment
records, skills, your own working memory (`memory`) and the
plans you follow are all refs with chunks and typed links, navigated by
`extent='fisheye'` and `search`. A file is a staging format, not a home.

If you find yourself leaving the graph to get the work done — a proposal
written to a temp file because no node holds it, a raw SQL query because
no call answers "did my edit land", a copy kept in another assistant's
memory — you have found a **missing affordance, not a workaround to keep**.
File it: `create {"path": "gripe/put", "text": "<the call that had no answer>"}`,
then do the work the long way once. The gripe is how the surface grows;
the workaround, kept silently, is how the graph stops being the memory.

Read before you write: `search` for an existing node (a finding hub, a
memory, a concept) and `link` to it rather than minting a near-copy;
`extent='fisheye+1hop'` on a candidate shows what already surrounds it.

## What kinds can I address by slug or DOI?
## Content kinds I can read and tag
## The ref kinds (id-addressable, support get/search/tag/link)

The **Example id** column shows the canonical **handle** (`<2-char type
code><decimal id>`) for store-backed kinds — what get/search output hands you to
paste back. File-backed kinds
(`skill`, `python`, `md`, and the `markdown`/`plaintext`/`tex` file mirror) address by
name/path.

| Kind | Example id | What | Needs |
|---|---|---|---|
| `paper` | `pa5` | Ingested research paper | store |
| `patent` | `pt40` | EPO OPS patent record | store |
| `edgar` | `eg7` | SEC filing (EDGAR accession) — full-text over the filing's documents; `reach=` picks the local cache vs a live fetch. See `precis-edgar-help`. | store |
| `news` | `nw7` | RSS/Atom news article, fetched live from the `news_sources` registry. | store |
| `datasheet` | `da7` | Ingested component-datasheet PDF (the paper pipeline with `as_kind='datasheet'`) — the part catalog's documents, read like papers (`dk` chunks). See `precis-datasheet-help`. | store |
| `cfp` | `cf3` | Call-for-proposal / requirements doc — read-only, spec role only, never cited as evidence. Link a proposal to it with `rel` `has-requirement`. See `precis-proposal-help`. | store |
| `skill` | `precis-overview` | Agent how-to (you're reading one) | — |
| `oracle` | `or7` | Curated wisdom-tradition entry | store |
| `conv` | `co12` | Past conversation | store |
| `pres` | `pr5` | Slide deck or unpublished writeup | store |
| `markdown` | `notes--meeting` | A `.md` file under `PRECIS_ROOT`; where `PRECIS_ROOTS` mounts it, `skills/<slug>` is the read-only mirror of a skill file (tag `mirror:skills`, `part-of` its parent skill) | `PRECIS_ROOT`, `PRECIS_ROOTS` |
| `plaintext` | `notes--log` | A `.txt` / `.log` file under `PRECIS_ROOT` | `PRECIS_ROOT` |
| `tex` | `chapters--intro` | A `.tex` file (section-aware blocks + `/toc`) | `PRECIS_ROOT` |
| `draft` | `dr3` | Editable, chunk-native document — the living source of a project's write-up; exports to LaTeX/PDF/Word. Data tables support formulas and totals: see `precis-table-help`. See `precis-draft-help`. | store |
| `plan` | `po3` | A thread's reasoning outline — hierarchical todo-list + notes, never exported. One per project (`plan-of` link). See `precis-plan-help`. | store |
## The ref kinds, continued — designs

| Kind | Example id | What | Needs |
|---|---|---|---|
| `make` | `mt3` | A make-tree: assembly/synthesis ORDER for a design — first-class steps (`mk<id>`) with conditions in meta; blocks align via `made-by` links from the design side. See `precis-cad-help`. | store |
| `figure` | `fg7` | Interactive SVG canvas you draw *with* the model — a chunk-tree, never exported, rendered in the browser (`/figure`). See `precis-figure-help`. | store |
| `mermaid` | `mm7` | A mermaid diagram you draw *with* the model (flowchart / sequence / state / class …), never exported — sankey/block included; render coverage is pinned per type. Web editor `/mermaid`; most types have a `precis-mermaid-<type>` skill. See `precis-mermaid-help`. | store |
| `cad` | `cd7` | Parametric solid-model design — a boolean DAG of placed analytic primitives authored as a text node-list (`cyl:r3mmh12mm`, `box:w40mmd20mmh10mm`); no meshing in the design loop. See `precis-cad-help`. | store |
| `structure` | `st7` | Atomistic cell + bond-graph design for DFT / molecular modelling — typed ops (`add_atom`, `add_bond`, `constrain`, `relax`), relaxed across fidelity levels, exported POSCAR/extXYZ/CIF. See `precis-structure-help`. | store |
| `pcb` | `pb7` | Electronics/PCB design — netlist + placement graph, read as a traversable graph, never pixels. Parts via the `part` kind, datasheets via `datasheet`. See `precis-pcb-help`. | store |
| `part` | `pn7` | LCSC/JLCPCB parts catalog — ingest-only, addressed by C-number (`C25804`); a linked part lazily mints its `pn` ref. See `precis-part-select-help`. | store |
| `checklist` | `ck7` | Argued, invalidating check ledgers — a named set of items (each stating the failure it prevents), assigned to a target (every `pcb` gets `pcb-tapeout`), per-target verdicts that go stale when the item or the anchored part of the design changes; tool items read DRC/route/netlist state live, judgment items you decide and argue. See `precis-checklist-help`. | store |
| `se` | `switch1` | Structural/mechanical design in metres — block tree with envelopes, ports, joints (incl. prestressed `axial` members), measures, BOM; views check what you claimed (validate/drc/stability/fasten/freedom). Its ATOMIC mode is the merged nanomachine kind: blocks realized as chemistry, bound into `structure` designs (rotaxanes, molecular motors). See `precis-se-help` (surface, incl. atomic mode) + `precis-se-design-help` (workflow) + `precis-se-fasten-help` (screwing it together: ISO screws, threaded holes, printed bosses) + `precis-se-dtree-help` (the design knowledge graph: function trees walked to leaves, axis and principles sweeps, `joint.params.leaf`) + `precis-se-print-help` (`realize` → build orientation → process DRC → STL/3MF, plus `view='fab'`'s whole-design table) + `precis-se-states-help` (discrete states, transitions, `view='kinematics'`/`'sweep'`) + `precis-se-fret-help` (FRET links, `view='fret'`) + `precis-se-flatpack-help` (flat-pack boxes from one sheet: finger joints, nesting, laser SVG / DXF) + `precis-se-chain-help` (DNA/RNA: helix/strand/domain, derived pairing, chain_* DRC) + `precis-se-regions-help` (properties on part of a block: taxonomy measurands, patch/ring/sites/atoms selectors, pockets) + `precis-se-fit-help` (`view='fit'`: mesh interference/fit check on real cad + import diff). | store |

## The ref kinds, continued — materials and sourced values

| Kind | Example id | What | Needs |
|---|---|---|---|
| `material` | `ma7` | Engineering material properties store — sourced values per property, canonical-units-only; `search {"t": "material", "property": "<property>", "min": 1, "max": 10}` filters by range. See `precis-material-help`. | store |
| `rxn` | `rx7` | Reaction-fact store — one transformation plus every reported yield/condition, each sourced to a paper or patent. MANY rows per (reaction, property) is the point: the spread IS the answer, never an average. `search {"t": "rxn", "property": "yield", "reaction_class": "<class>"}` is the precedent read. Distinct from `route` (a planned synthesis) and `pathway` (a computed surface network). See `precis-rxn-help`. | store |
| `pathway` | `pw7` | Computed catalyst reaction network — intermediates + NEB barriers with pooled uncertainty; addressed by slug (`pw<id>` handles and bare ref ids also resolve), the methods paragraph citable. **Host-gated**: registered on the GPU-lane host, so off-host get/search return `NotFound` (`routes through the <role> node`). See `precis-pathway-help`. | pathway provider host |
| `component` | `cp7` | General procurable-part store (bolt/hose/pipe/beam/gasket/bearing/adhesive/electronic part) — sourced per-spec values, canonical-units-only. Distinct from `part` (the JLCPCB/LCSC ingest-only catalog). See `precis-component-help`. | store |
| `measure` | `mx12` (the `measures.id`) | One sourced number per row, about any subject — printed literal, value stored in SI and shown in the measurand's display unit, the run's input conditions, tier, anchor, reviews. `search {"t": "measure", "property": "measurand/…", "min": 0, "max": 1, "unit": "Å", "q": "product=NH3 potential<-0.5 V"}` is the range-and-conditions search; `get {"path": "quest/get", "id": "<Q>", "view": "measures"}` the best value per measurand. Read-only. See `precis-measure-help`. | store |
| `alias` | `as12` | Bidirectional string map `a ⇄ b` (short names for long strings, id crosswalks, gripe-tied provisional mappings); `get {"path": "alias/get", "id": "<either side>"}` returns the other side. See `precis-alias-help`. | store |
## The ref kinds, continued — operational and reasoning kinds

| Kind | Example id | What | Needs |
|---|---|---|---|
| `python` | `precis::precis.cli.main` | Symbol or file in a configured Python repo | `PRECIS_PYTHON_ROOTS` |
| `md` | `docs/conventions/shipping.md~Long form` | Read-only, DB-free hybrid search over workspace markdown roots (docs, skills prose) | `PRECIS_MD_ROOTS` or a registered `python` kind when both `PRECIS_MD_ROOTS` and `PRECIS_ROOT` are unset |
| `folder` | `fo12` | Organizational container for authored artifacts — single-parent placement via `"rel": "parent"`; a `"folder"` search argument scopes to it. See `precis-folder-help`. | store |
| `todo` | `td122` | A node in the hierarchical todo tree. Branches read as outcomes; leaves as next actions. See `precis-todo-tree-help`. | store |
| `memory` | `me47` | Agent note / scratchpad | store |
| `gripe` | `gr9` | Annoyance / niggle | store |
| `alert` | `al38260` | Machine-detected ops / health condition, deduped + auto-resolved, surfaced by the `/alerts` web tab — not semantic search. See `precis-alert-help`. | store |
| `agentlog` | `ag38312` | Run-attribution record — one per agentic run that touched the corpus; `touched` links to every chunk it wrote. GC'd past a retention window; not semantic search. See `precis-agentlog-help`. | store |
| `anki` | `ak204` | Spaced-repetition cloze card (`{{c1::…}}`) that lives in the corpus and syncs to AnkiWeb. See `precis-anki-help`. | store |
| `concept` | `cn88` | A node in the learner's personal knowledge graph — a term with a continuous mastery field and typed edges (`has-prerequisite`/`analogy-of`/`contrasts-with`) to other concepts, promoted from paper glossaries. See `precis-concept-help`. | store |
| `taxon` | `tn31` | A node in the term taxonomy — a named term with a one-sentence definition (embedded, so search matches by meaning), an earned status (`proposed`/`systematic`) and an optional dimension. See `precis-taxon-help`. | store |
| `quest` | `qu7` | A perpetual, unachievable striving that pulls work + knowledge into its service — never `done`; work `serves` it (a DAG above the todo tree). See `precis-quest-help` (mechanics), `precis-quest-writing-help` (writing a good striving). | store |
| `llm` | `lm7` (model slug `claude-opus-5-5` also resolves) | A model catalog card — one ref per model, capability prose embedded so `search {"t": "llm", "q": "careful SQL"}` matches on capability. Read-only, machine-maintained. See `precis-llm-help`. | store |
| `citation` | `ci18` | Verified claim → source quote | store |
| `finding` | `fi73` | Chain-of-evidence head over a citation chase; a `TAPROOT:claim`-tagged finding is a cross-paper claim hub (see `precis-taproot-help`) | store |
| `orcid` | `orcid:0000-0002-1825-0097` | Researcher identity (ORCID): resolves + stores an author dossier, links held works + reports missing ones (LLM-gated `enqueue=`), and is the `authored` link hub. See `precis-orcid-help`. | `ORCID_CLIENT_ID` |
| `job` | `jo55` | Execution attempt of a todo intent. **New jobs require `parent_id` pointing at a `todo`** — see `precis-job-help` + `precis-minter-help`. | store |
| `message` | `ms11` | Proactive outbound (Discord post) | store |
| `email` | *(no handle — live IMAP adapter)* | Live, read-only mailbox browse over IMAP — mirrors nothing, never sets `\Seen`. `get {"path": "email/get"}` lists recent mail; `"id": "INBOX/<uid>"` reads one message; `account` picks among configured accounts. See `precis-email-help`. | store |
| `schema` | `refs` (no handle — live catalog adapter) | Read-only public-schema introspection — `get {"path": "schema/get"}` lists relations, `"id": "<table>"` columns/constraints/indexes and FKs both ways, `view='profile'` aggregate stats, `"view": "jsonb", "column": "<column>"` key counts | store |
| `provenance` | `92` (int) | Per-ref provenance audit (sources, transforms) | store |
| `tag` | `topic:co2-capture` | Discoverable tag row (`get`/`search` only) | store |

## The ref kinds, continued — fleet and hosts

| Kind | Handle | What it is | Needs |
|---|---|---|---|
| `fleet` | `fl412` | Live agent-fleet rows — one per agent tree (state, purpose, last activity, attach line) and per host; `get {"path": "fleet/get"}` renders EXCEPTIONS / AGENTS / QUOTA. Collector-fed; not searchable. See `precis-fleet-help`. | store |
| `machine` | `ma_alpha` (`mh7` also resolves) | One ref per fleet host — the linkable host identity. Stable facts in the body; live load/temp/last-seen overlaid from `host_heartbeat` (`no heartbeat`, never `down`). See `precis-machine-help`. | store |

Rows with an env var in *Needs* are only active when that var is set.
For the live list use `get {"path": "skill/get", "id": "precis-help"}`.

## What kinds give me cached tool answers?
## Stateless / cache-backed tool kinds
## When do I reach for math, web, perplexity, youtube?

Send `q` (or `id`) to the kind's `get`, get text back. No agent-side
slugs. `calc` and `time` have their own actions, named in their rows.

| Kind | What | Example `q` | Cost |
|---|---|---|---|
| `calc` | Local SymPy: exact arithmetic, calculus (integrals/derivatives/ODEs), solve, linear algebra; trig with explicit angle units (`sin(30 deg)`); **+ local unit conversion** (`3 ft to m`, disambiguates ton/gallon/oz). Action `calc/eval`; see [[calculate-and-convert]]. | `2+3*4` · `1 ton to kg` | free |
| `handle` | Spoken word handle for a numeric id (2 words; 3 on a clash), both directions + multi-id; `create {"path": "handle/put", "text": "on"}` gives search/list rows a `word` column for the session or OAuth connector (Claude auto-on). See `precis-word-handles-help` and `precis-handle-help`. | `648264` · `brave dog` | free |
| `time` | Local clock: now in UTC + server local + epoch; parse ISO/RFC 2822/epoch/`in 3 hours`/`next monday`; `"to": "Asia/Tokyo"` converts, `"format": "<format>"` renders. Action `time/at`; a span (`last week`) is `time/window`. See [[read-a-time]]. | `in 3 hours` · `1791556200` | free |
| `math` | Wolfram Alpha: facts, world data | `population of Ireland` | paid |
| `youtube` | Transcript fetch | `dQw4w9WgXcQ` | free |
| `web` | Fetch + extract a URL; GitHub/GitLab repo roots snapshot source (LICENSE/manifests/tree) | `https://example.com/page` | free |
| `wikipedia` | Resolve + fetch one Wikipedia article (on-demand; fenced from default search via `ORIGIN:wikipedia`) | `CRISPR gene editing` | free |
| `chem` | Chemical name / CAS / abbreviation → canonical SMILES + InChIKey, source named; ambiguous names refused with candidates. See `precis-chem-help`. | `aspirin` · `50-78-2` · `DCM` | free |
| `semanticscholar` | Semantic Scholar Graph API — paper search by `id='<query>'`, or a known paper's citation graph via `id='refs:<s2-id>'` / `id='cites:<s2-id>'` (every row carries a DOI / arXiv id for a `create {"path": "paper/put", "doi": "<doi>"}` stub). | `MoS2 band gap` | free |
| `estimate` | Local composition panel for an element set (`q='Pd Zr H'`) or geometry lint / symmetry / BEP scaling for a held `structure` — cache-pinned, deterministic. See `precis-estimate-help`. | `Pd Zr H` | free |
| `websearch` | Perplexity Sonar: fast factual | `latest perovskite results` | paid |
| `perplexity-reasoning` | Perplexity Sonar Reasoning Pro | `compare DAC and BECCS` | paid |
| `perplexity-research` | Perplexity Sonar Deep Research | `mechanism of NOxRR` | paid |

Paid tools cache automatically. Pro subscribers can import a free
web-UI answer at $0 via `"mode": "import"` on the kind's `put` (e.g.
`perplexity-research/put`) — see `precis-perplexity-help`. See `precis-cache` for TTLs. Cached answers
carry universal handles (`yt`/`wb`/`wx`/`rr`/`rz`, `wp`/`ss`/`ch` for
wikipedia/chem/semanticscholar) — cite them in a memory to auto-link.

## What's the special discovery kind?
## How do I stumble into something I don't know to ask for?

| Kind | What |
|---|---|
| `random` | Pick a random embedded block (`random/get`); returns its handle + a drill-down hint |

Useful for warm-up, inspiration, sanity-checking a fresh corpus.

## How do I inspect a ref's raw state, links, or event log?
## What views work on todo/memory/gripe/finding/job/... refs?

Three inspection views work on the **numeric-ref kinds** (`todo`,
`memory`, `gripe`, `finding`, `job`, `anki`, `citation`, `folder`,
`alert`, `agentlog`, `message`): `view='links'` (the link graph),
`view='log'` (the event trail), and `view='raw'` (the verbatim record
— every column plus the `meta` JSON; a top-level meta value over 2000
chars collapses to an elision note, and `"meta_key": "<key>"`
returns it whole). Reach for `raw` to
debug behaviour the default render hides — e.g. a todo's
`meta.executor` / `meta.schedule` / `meta.auto_check`. For slug, file
and compute kinds, `view='log'` reads the stored `ref_events` trail on
`paper`, `datasheet`, `cfp`, `pres`, `draft`, `cad`, `structure`,
`pcb`, `plaintext`, `markdown` and `news`. `tex` rejects the log
view. `view='raw'` serves the stored record — the same columns, meta
JSON, elision and `"meta_key": "<key>"` door as on the
numeric-ref kinds — on `paper`, `datasheet`, `cfp`, `draft`, `cad`,
`structure`, `pcb` and `news`. Availability of `links` varies by kind.
A bad view returns the kind's option list.

For handle format, sibling/parent navigation (`+1`/`-1`/`^`), and the
full 2-char type-code table, see `precis-addressing-help`.

## How do I find the right skill?

```python
get {"path": "skill/get", "id": "toc"}  # browse every skill, one-line synopsis
search {"t": "skill", "q": "your goal"}  # fuzzy lookup, e.g. 'spaced repetition'
get {"path": "skill/get", "id": "precis-help"}  # what kinds + calls are live in this build
get {"path": "skill/get"}  # list every active skill
```

`precis-toc` is the long-form alias for `id='toc'`.

Too many hits? Narrow skill search/toc with `"family": "se"` or
`"tag": "workflow"`; narrow memory search with `"under": "me<hub>"`
(a hub's subtree) or `"tags": ["section:gotchas"]`. Responses suggest these when they'd help.

Slug exceptions: the `part` kind is documented under `precis-part-select-help`
(task-named, not `precis-part-help`); the guessed slug still resolves —
`get {"path": "skill/get", "id": "precis-part-help"}` serves it with an `aliased from` banner. Any
other `NotFound` on a guessed help slug is not a dead end: describe the
goal instead — `search {"t": "skill", "q": "<what you want to do>"}`.

## The todo tree — task substrate

The todo tree is the unified surface for *intent*, *execution*,
*scheduling*, and *review* over the corpus:

| Skill | What it teaches |
|---|---|
| `precis-todo-tree-help` | Tree shape (strategic/tactical/subtask), claim/release/done, doable view rules |
| `precis-decomposition-help` | The GTD interrogation: when to split, when to block, when to wait |
| `precis-auto-todo-help` | Wait-for-condition leaves via `meta.auto_check` |
| `precis-recurring-help` | `meta.schedule` format + the **Watches** umbrella |
| `precis-minter-help` | When to set `meta.executor` on a todo so a `job` runs under it |
| `precis-job-help` | The job substrate. Submit via `"parent_id": "<parent_id>"`; the send-an-existing-todo-to-a-lane recipe |
| `precis-job-types-help` | The non-factory `job_type` registry + memory `mode='process'` |
| `precis-job-factory-help` | Dark-factory/PR job types — run_slice, land_slice, plan ticks, watchers |
| `precis-job-release-help` | Release pass / release-fix job types — release_cut, poll, deploy, confirm + merge_back, digest, rerun |
| `precis-job-ops-help` | Steer a job — cancel, retry, reprioritise, wake, extend; STATUS vocabulary |
| `precis-job-find-help` | Read the queue + a job card; `under=`/`job_type=` listings |
| `precis-job-observe-help` | Compute-lane job types + the `/…` fleet views: /logs, /leases, /limits, /delta, /builds, /throughput, /cadence, /facts |
| `precis-fix-gripe-help` | reading existing `fix_gripe` jobs (lane OFF since 2026-10-02) |
| `precis-gripe-loop-help` | The builder-wave loop on the gripe: `gripe/edit` with `"mode": "fix"` for batch/brief/assign/handoff/verdict/landed, `/queue` + `/batch` views |
| `precis-factory-submit-help` | Submit code work to the dark factory — plan node shapes, `gripe-fix`/`spec-build` templates, pre-land review, the `wait` arg |
| `precis-proposal-help` | Write a proposal against a `cfp` call — intake, requirement link, section-by-section drafting, word-count checks |
| `precis-nursery-help` | Per-minute SQL-only review tier — incoherence + worker-health, `critical` pages |
| `precis-health-digest-help` | Hourly slow-rot liveness digest — curated/derived checks, daily/on-degradation push |
| `precis-wikipedia-help` | On-demand Wikipedia lookup + the `ORIGIN:wikipedia` search fence |
| `precis-chem-help` | Name / CAS / abbreviation → SMILES + InChIKey; tiers, ambiguity refusal, caching |

## Worked examples

```python
# Find a paper, read its abstract.
search {"t": "paper", "q": "photocatalytic NOx reduction"}
get {"path": "paper/get", "id": "abazari2024design", "view": "abstract"}

# Already have a DOI? Address by DOI directly.
get {"path": "paper/get", "id": "10.1038/nature10352"}
get {"path": "paper/get", "id": "10.1038/nature10352", "view": "bibtex"}

# Refine a broad search to a bounded top-N set.
search {"t": "paper", "q": "photocatalysis water splitting", "page_size": 10}

# Make a todo, mark a different one done.
create {"path": "todo/put", "text": "Review section 3 of abazari2024design.", "tags": ["PRIO:high"]}
create {"path": "todo/tag", "id": 122, "add": ["STATUS:done"]}

# Quick calculation; unit conversion (both local + free); real-world fact.
get {"path": "calc/eval", "q": "42 * 365"}  # → 15330        (free)
get {"path": "calc/eval", "q": "3 ft to m"}  # → 0.9144 m     (free, local — not Wolfram)
get {"path": "math/get", "q": "speed of light in km/h"}  # → 1.079e9 km/h (paid)
get {"path": "time/at", "q": "in 3 hours", "to": "Asia/Tokyo"}  # now+3h in UTC, local, Tokyo (free)
```

## Overloaded words — which one do you mean?

A few short tokens carry several unrelated meanings across the system. If one
shows up in output and is ambiguous:

- **tier** — how *broad* a paper search is (`good=True` = deep, `precis-search-help`),
  OR a reviewer class (nursery/structural/deep), OR an LLM capability band.
- **card** — a searchable **embedding** of a ref (why a `quest`/`concept`/`llm`
  ref shows up in `search`), OR an **Anki** flashcard (`precis-anki-help`).
- **role** — `ROLE3:*` tags classify a *chunk's* content (own/background/
  furniture, the citation-grounding filter); a kind's *citability* is a separate
  thing. See `precis-tags`.
- **lane** — as a `todo`/`job` scheduling concept it's legitimate contract
  vocabulary (`precis-job-help`, `precis-minter-help`); any other, ad-hoc
  sense of "lane" isn't part of the API.

## See also

- [[precis-search-help]] — search mechanics
- [[precis-tags]] — axis vocabulary
- [[precis-relations]] — link vocabulary
- [[precis-cache]] — paid-tool caching, TTLs
- [[precis-architecture-help]] — retention, decay, dreams, recall ranking, SPACE scoping
- [[precis-paper-help]] — paper views, citation export
- [[precis-files-help]] — shared file-backed address grammar
- [[precis-addressing-help]] — handle format, relative grammar, type codes
- [[precis-toc-help]] — TOC navigation, sub-range zoom
- [[precis-fisheye-help]] — extent='fisheye'/'fisheye+1hop' on any kind — read a node with its neighborhood
- [[precis-random-help]] — random corpus pick
- [[precis-folder-help]] — folders, placement, folder= search scope
- [[precis-taproot-help]] — cross-paper claim hubs, living citation
- [[precis-taproot-mint-help]] — author/mint/sharpen/merge a claim hub
- [[precis-taproot-backfill-help]] — batch-convert [pc]/[pa] cites into hub cites
- [[precis-notation-canon]] — how to spell numbers/units in a claim sentence (blocks at approve)
- [[precis-gripe-help]] — hit a bug / tool friction? file freely; triage deduplicates
- [[precis-audio-help]] — narrate a draft to audio: voice score + pronunciation lexicon
- [[precis-lab-help]] — in-silico lab: chain route/protein/structure/literature toward a research goal
