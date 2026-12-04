---
id: precis-lab-help
family: science
title: precis — the in-silico lab (agentic chem/bio research over the narrow verbs)
summary: the ChemCrow-analog playbook (ADR 0056 slice 6) — compose retrosynthesis (route), folding (protein), structure, and the literature into a research loop; precis has no chemistry agent framework, the planner/agent just drives the call tools, so this is the recipe layer, not a new tool
answers:
  - how do I plan a synthesis route for a target molecule?
  - how do I fold and inspect a protein target?
  - how do I chain route/protein/structure/literature into one research design loop?
applies-to: route/put, route/get, protein/put, protein/get, structure/get, search {"t": "paper"}
tags: workflow, design
kinds: route, protein, structure, paper
status: active
---

# precis-lab-help — chain the compute kinds toward a goal

precis's answer to a chemistry/biology **agent** (ChemCrow, ADR 0056 slice 6) is
*not* a separate framework with its own toolbox. The tools already exist as
**kinds** — `route` (retrosynthesis), `protein` (folding), `structure` (the 3D
atom graph), and `paper` (the grounded literature) — and the call tools already
drive them. This skill is the **composition layer**: the canonical recipes that
chain those calls into a research loop, for an interactive agent *or* an
autonomous planner tick (`plan_tick`) working a todo with a `meta.llm_tier`
(model tier) set. Augmentation, not foundation — read the per-kind skills
for depth.

`route` (retrosynthesis: which bonds to break/form to reach a target
molecule) is unrelated to the `pathway` kind (`precis-pathway-help`) —
reaction-*network* exploration on a catalyst surface (intermediates,
barriers, NEB). Don't confuse the two on "pathway"/"route" wording alone.

Each recipe is a **toolpath**: the minimal verb sequence for one goal. All the
heavy compute (a plan, a fold, a relax) runs **off the request path** on the
compute lane — you mint it and poll, never block. Everything is grounded in the
corpus, so a claim you make can be cited.

## Recipe: plan a synthesis for a target molecule

```
search {"t": "paper", "queries": ["synthesis of <target>", "total synthesis <scaffold>"], "answers": ["<a one-line HyDE answer>"]}   # prior art first
create {"path": "route/put", "id": "<slug>", "target": "<SMILES>", "engine": "aizynth", "strategy": "avoid protecting groups"}            # mint the plan + record a strategy
get {"path": "route/get", "id": "<slug>"}                     # poll — the step graph
get {"path": "route/get", "id": "<slug>", "view": "metrics"}     # LinChemIn descriptors to score/compare
get {"path": "route/get", "id": "<slug>", "view": "steer", "q": "avoid protecting groups"}  # read the cached rerank
get {"path": "chem/get", "id": "<name or CAS>"}               # the target's SMILES, sourced
```

**Rerank by strategy.** `create {"path": "route/put", "strategy": "<strategy>"}` records it on the route (not
part of the content address — a second put differing only in strategy
shares one engine run); when the plan job lands it reranks off the request
path, and the route page then leads with the best route for the strategy,
the engine's own top beside it. For a new strategy on an existing route,
repeat the same `route/put` (same target, engine, max_steps, max_routes,
constraints) with the new `strategy=`: the plan is a cache hit and only
the rerank runs (a steer-only job, or inline without a route node).
`view='steer', q='…'` reads a cached rerank and never computes one; on a
miss it prints the exact `route/put` to run. AiZynth returns several routes, and
precis keeps the top route plus up to 9 alternatives. Each route is
scored 0–10 by an LLM for how well it fits your plain-language strategy,
and the scores come back with rationales, best first. A deterministic
pre-rank (hazards, steps, protecting groups, unsolved steps) orders all
routes first and drops none; the LLM scores only its top 5, the rest are
listed unscored. `view='steer'` shows both the pre-rank and final order. This changes only
the ranking. It does not check feasibility, and it does not make the
engine search differently. The scores are cached per strategy;
`create {"path": "route/put", "strategy": "<strategy>", "refresh": true}` asks again and keeps the old
scores if the new pass scores nothing. Each step's `class:` line is the RXNO reaction
class (`precis-rxn-help`).

Read the prior art *before* proposing a route so you can favour a known
disconnection. Swap `engine='askcos'` for a second opinion — the IR is identical,
so `get` renders the same graph. A route is **solved** when every branch reaches
buyable leaves; an unsolved one is a hypothesis to refine (deeper `max_steps`, a
different engine). Depth: `precis-search-help` (no retrosynthesis depth
skill yet — this recipe is the depth for `route`).

**Plan for an execution platform** with `constraints=` — e.g.
`constraints=['ewod-oil']` (EWOD digital microfluidics, oil filler). The
declared constraint is recorded on the route, folds into the content
address (a constrained plan is a distinct cache row), and each planned
step is screened **advisorily** against the platform's rules — for
`ewod-oil`: droplet solvent must be immiscible with silicone oil (in
practice water/aqueous or acetonitrile), ≈20–120 °C thermal window, no
gas evolution, no filtration, solutes that partition into oil
cross-contaminate. The screen is honest: a step whose engine reported no
conditions renders `unscreened`, never a fake pass — the planner itself
does not condition its search on the platform (no engine supports that),
so read the flags as review guidance, not a guarantee.

## Recipe: fold + inspect a protein target

```
create {"path": "protein/put", "id": "<slug>", "sequence": "<AA>", "engine": "alphafold3"}   # mint the fold
get {"path": "protein/get", "id": "<slug>"}                        # poll — mean pLDDT / pTM
get {"path": "protein/get", "id": "<slug>", "view": "structure"}      # project into the 3D viewer
get {"path": "structure/get", "id": "<slug>-fold"}                 # probe it as an atom graph
```

Read the confidences before trusting the model: **mean pLDDT** is per-residue
local confidence (≥70 confident), **pTM** the global fold. A de-novo
(single-sequence) fold is a *hypothesis*, not ground truth — low confidence means
"needs an MSA-based engine or experimental backing", not "wrong". `view='structure'`
gives you the shared `/structure` 3D viewer + `find`/`dihedral`/coordination
probes. Depth: `precis-protein-help`, `precis-structure-help`.

## Recipe: a design loop (the ChemCrow spirit)

Given a goal — "a molecule that does X" / "a protein that binds Y" — chain the
kinds and iterate on the numbers, grounding each step:

1. **Frame it in the literature.** `search {"t": "paper"}` for the target class,
   known actives, prior routes. Cite what you lean on (`create {"path": "citation/put"}`).
2. **Propose + score.** Mint a `route` to the candidate molecule and/or a
   `protein` fold of the target; poll; read `view='metrics'` / mean pLDDT.
3. **Inspect the geometry.** `get {"path": "protein/get", "view": "structure"}` →
   `get {"path": "structure/get", "id": "<slug>-fold"}` and probe the active site.
4. **Decide + iterate.** Keep the high-confidence branch; re-mint with a deeper
   search / a different engine on the weak one. Every plan is content-addressed,
   so re-asking an identical question is a **zero-compute cache hit** — iterate
   freely.

The loop is bounded by real signals (route solved? pLDDT confident?), never by a
fixed step count — stop when the numbers converge or the corpus says you're done.

## Running it autonomously (planner tick)

A `meta.llm_tier`-set todo whose goal is one of the above runs this playbook as a
`plan_tick` coroutine: each tick reads this skill, issues the next verb call,
records what it learned as a memory/comment, and either continues (`verdict:
continue`) or yields to the human (`ask-user:`) when a decision needs you (which
engine, whether a low-pLDDT fold is worth wet-lab time). The compute (route/fold)
lands off the tick via the compute lane, so a tick never blocks on the GPU — it
mints, then a later tick reads the result. Depth: `precis-minter-help`,
`precis-auto-todo-help`.

## SMILES come back in code spans — strip before parsing

`route` renders every SMILES inside backticks, and so does `rxn`. A
stereocentre followed by a branch (`C[C@H](N)C(=O)O` — alanine, and much of
drug-like space) matches markdown's inline-link grammar and would otherwise
render as a *link*, silently deleting the structure from what you read.

So: strip the backticks before handing a SMILES to anything that parses it.
What is **stored** is always the bare canonical string — the wrapping is
display-only. Passing SMILES *in* needs no escaping at all (MCP args are JSON,
which round-trips them intact); it is only shells (`>>` redirects) and YAML
(bare `NO` is *false*) that need quoting.

## The discipline (same as the rest of precis)

- **Ground, then assert.** A route or a fold is a *model*; the corpus is the
  check. Prefer a cited claim over a confident one.
- **Read the numbers, not the vibe.** Route metrics + pLDDT/pTM are the truth of
  a compute result — a "plausible" route that isn't solved is unsolved.
- **Never block on compute.** Mint the job, poll the kind; the request path stays
  sub-second (ADR 0056 §6 content-addressed cache).
- **One IR, many engines.** Swapping `aizynth`↔`askcos` or (later) an MSA folder
  changes nothing you read — so try a second engine when the first is weak.
