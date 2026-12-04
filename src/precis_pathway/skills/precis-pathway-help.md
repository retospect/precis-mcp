---
id: precis-pathway-help
family: science
title: precis — reaction pathways (autocatpath)
summary: explore a catalyst reaction network — intermediates, barriers, honest uncertainty — and argue with it as data, not a diagram
answers:
  - how do I sanity-check a catalyst reaction network before spending compute on it?
  - how do I run a pathway and get its barriers/energies?
  - how do I find the rate-limiting step in a reaction pathway?
  - what's the CHE electrochemistry potential lever?
  - how do I compare two candidate pathways to see which is better?
applies-to: pathway/get, pathway/put
status: active
tags: [workflow, troubleshooting]
kinds: [pathway]
---

# precis-pathway-help — reaction pathways (autocatpath)

A `pathway` is a **reaction-network exploration** on a catalyst surface. Give it
an environment (a metal surface), a substrate, and a target; it builds the
network of intermediates, relaxes each, finds transition-state barriers
(climbing-image NEB), and reports energies with **pooled uncertainty** — spread
across seeds and models, low-confidence results *flagged*, never faked into
false precision. Slug-addressed; the body is a citable methods paragraph.

The point is **not the picture**. Every number here is a fact you can contest,
cite, or act on. Read the data, argue with it, change something, run again.

Not the `route` kind (`precis-lab-help`) — that's retrosynthesis (which bonds
to break/form to reach a target molecule), unrelated to this kind's
reaction-*network* exploration on a catalyst surface. `pathway` is also
**host-gated**: it's registered on whichever host(s) run the GPU compute
lane, and calling it from a process without that provider gets `NotFound`
with a `kind 'pathway' routes through the <role> node` hint — expected
off-host, not a bug; retry from a host that has it.

## Declutter profiles and embed pathway figures

```python
get {"path": "pathway/get", "id": "<slug>", "view": "profile", "route_only": true, "hide_supply": true, "kinetics": true}
get {"path": "pathway/get", "id": "<slug>", "view": "mermaid", "route_only": true, "top_n_barriers": 5, "hide_supply": true}
```

`route_only` keeps the shortest productive route; route selection traverses
supply bridges before display pruning. `hide_supply` removes those edges and
isolated states. `top_n_barriers` keeps N largest selected reaction barriers.
`label_threshold_eV` suppresses smaller barrier labels. Profile `kinetics`
defaults true: stored TOF (log10), method, trust, T and gas table accompany
Ea and uncertainty, without solving again. Missing records say "kinetics not
solved". The highlighted largest route barrier is not a solved degree of
rate control. `U` shifts the profile using recorded `n_H`; kinetics remains at
its stored environment.

A draft figure accepts `meta={'view': {'source': 'pathway:<slug>#profile',
'route_only': True, 'kinetics': True}}`; omit the suffix for profile or use
`#graph` for the network. The same pruning, `label_threshold_eV`, `U` and
`size=[width,height]` (inches, each 1–24) options control lazy PNG rendering.
Source edits invalidate it; Refresh preserves its recipe. Full call and
provenance details: `precis-draft-rich-content-help`.

## Find existing pathways / list what has been run

A bare get lists the most recently updated pathways with their slugs, the
candidate each ran on (`st<N>` handle + its title, when the
`meta.candidate_ref` stamp resolves), status, tier (`screening` or `neb`)
and energetic span in eV, plus the total per status:

```python
get {"path": "pathway/get"}
```

Pass a listed slug back as `id=` (its `pw<id>` handle resolves too).
Every read leads with `pw<id> · /refs/pathway/<id>` — the handle plus
the web reader path (the slug works there too: `/refs/pathway/<slug>`
redirects; `view='config'`/`'mermaid'` carry it as a trailing `#`/`%%`
comment instead, so the payload still parses). `view='compare'` on one
of them ranks
it against every computed pathway for the same substrate→target.

`search {"t": "pathway", "q": "<reaction|slug words|st/qu handle>"}` finds
one by label or a linked neighbour — a structure handle resolves both its
`meta.candidate_ref` stamp and link rows, a quest handle the same
population `view='kinetics-summary'` counts. Filters on stored meta are
plain arguments: `"args_status": "ready"`, `"tier": "screening"|"neb"|"verify"`,
`"engine": "<substring of meta.autocatpath_version>"` and
`"candidate": "<st<N> handle|ref id|structure slug>"`; a filter alone
(without `q`) browses. `get {"path": "structure/get", "id": "<candidate>", "view": "pathways"}` lists every pathway that ran on that
candidate (`meta.candidate_ref`) with its title, status and a results-keys
summary — the "which ready pathways of stN carry `che_affine`/`her`" read.

On `view='compare'`, use `where` for exact values, lists or inclusive
numeric ranges, `sort=[['RATE', 'asc']]` to order, and `columns` and `limit`
to choose the page. The footer reports total rows and hidden-row aggregates.
Copy its `next:` call to continue with the same potential and filters.

## Count kinetics outcomes across pathways

```python
get {"path": "pathway/get", "view": "kinetics-summary"}
get {"path": "quest/get", "id": "qu123", "view": "kinetics-summary"}
get {"path": "quest/get", "id": "qu123", "view": "kinetics-summary", "where": {"failed_observables": "yes"}, "columns": ["pathway"], "limit": 20}
get {"path": "pathway/get", "view": "kinetics-summary", "class_": "failed_observables=yes", "page_size": 20, "offset": 0}
get {"path": "pathway/get", "view": "kinetics-summary", "axis": "environment_basis", "offset": 0}
```

The first call counts **all live pathways**, not the recent-list slice.
The quest call counts pathways of live structures directly serving that quest
(`candidate_ref` or `related-to`), plus pathways directly linked `serves`.
Shared pathways count once. This view on `pathway/get` takes no `id`.

Each table partitions the same population: `kinetics_method` (chain,
mean-field, kMC, none), `failed_observables`, `failure_class`,
`bep_flux_share` (0, up to 0.1, up to 0.5, above 0.5, none),
`kinetics_trusted`, and `environment_basis` (stored hash, displayed at 12 characters).
Each table shows at most ten values, largest counts first, then full value
as the tie-breaker. An `other: <n> values, <m> pathways` line accounts for
the remainder and gives the call to page it. `"axis": "<axis>", "offset": 0`
pages that axis's complete value list with exact counts in the same order.
Every axis includes a `no v2 solve` class for v1-only and uncomputed pathways.
Missing failed-observable lists are `not recorded`, not `no`.

On a quest, use `where={axis: value}` to select a class and
`columns=['pathway']` to list its handles. Follow the cursor in the footer.
To recover full environment-basis hashes, select `columns=['environment_basis']`.

On `pathway/get`, copy the `axis=value` token into `class_`.
Class listings and axis pages accept `page_size` (1–100) and `offset`.
Pathway class selection accepts a full basis hash or its displayed prefix.
Counts group by full stored value.

Classification uses stored fields only, never warning/reason prose. KMC's
positive median outranks finite mean-field TOF, then finite chain TOF. Failure
rows are exclusive: stored diagnosis (poisoned surface names the holding
species), stored non-positive TOF sign class, non-positive TOF without a sign
class (`no positive steady state`), failed MF with chain fallback, other failed
MF, then none/not recorded. Thus a poisoned chain fallback counts in the
poisoned row. `unresolved slow mode` is omitted: no structured class was found.

`kinetics_trusted` reports an explicit pathway verdict, or `not recorded`.
Current writers stamp that verdict on jobs; the summary does not borrow a job
verdict whose correspondence to the current recomputed solve cannot be proven.
An absent environment hash is also `not recorded`; no config-derived basis or
default environment is invented.

## Stored environment objectives

`get {"path": "pathway/get", "id": "pw123", "view": "objective"}` reads the five bottleneck
terms (`m_th`, `m_kin`, `m_HER`, `s`, `r`), physical/trust mask `M` and
`J=min(terms)` at the stored run and sweep points. All terms are eV; the
matched kinetic record's T supplies kT. The rate floor is the lower bound
of the stored config's `objective.subject_to.tof` (or `tof_mf`) box.
Absent data, including an absent floor or trust diagnostics, stays `None`
with a reason. A failed mask gives `J=-inf`; unmasked terms remain visible.
CHE varies U only; kinetics remain at the run U. This read does not search,
re-solve, stamp a quest or claim a new optimum.

## Frame a run without spending compute / sanity-check the network first / preview intermediates

Building the network is cheap (rule-based, no ML). Do it *before* you pay for
relax/NEB, so you can object to a bad network before it costs anything.

```python
create {"path": "pathway/put", "id": "no-nh3-pd", "mode": "preview", "text": "\nsubstrate: \"NO\"       # quote it — bare NO is YAML false\ntarget: \"NH3\"\nnetwork: branching\nslab: {element: Pd}\n"}
# → the intermediates + elementary steps, no energies. Argue with it.
```

If an intermediate looks unphysical or a step is wrong, edit the config and
re-preview. Nothing is computed until you drop `mode='preview'`.

## Run the pathway / compute the barriers / get the energies

```python
create {"path": "pathway/put", "id": "no-nh3-pd", "text": "...same config..."}
```

Heavy backends run on the GPU nodes (the seed fan-out spreads across them); a real run takes minutes. Re-running an
unchanged config is a cache hit (free); editing it recomputes only what changed.

**Cost follows the number of NEB edges, not the hardware.** A small slab is
overhead-bound, so a faster GPU does not help; cutting edges is the first
lever on a slow run. `reagents=[] filters the network template` — an empty
list withholds the adatoms from the steps, `None` keeps the full template.
Recorded on the ammonia network: 9 NEB edges down to 2, hours down to
minutes on a 36-atom slab. Budget two more multipliers: the quest NEB tier
runs three multistarts per edge (about three times the per-edge cost), and
the MLIP device — the engine defaults to `cpu` with no auto-detect, but a
routed quest run is dispatched on `cuda` when the config omits
`mlip.device`; an explicit `mlip.device` wins either way.

## Read the objective / what's the rate-limiting step / how good is this path

```python
get {"path": "pathway/get", "id": "no-nh3-pd", "view": "analysis"}
```

- **rate-limiting** — the highest single barrier on the path (the step to fix).
- **energetic span (SPAN)** — the whole-path apparent barrier: the biggest climb
  from any intermediate to any *later* transition state. Often the *truer*
  objective — it can exceed every single step when a deep well sits before a
  high TS. Lower SPAN = better path.
- the barriers ranked, and selectivity vs competing branches.

## State the gas environment / product pressures / sticking (kinetics)

The steady-state kinetics solve that rides on every aggregate prices gases at
an `environment:` block (engine ≥ 0.32). Put it in the YAML body, or pass it
as the `environment` and `objective` arguments of `pathway/put`:

```yaml
environment:
  T: 298.15                       # must equal the run temperature
  p_total: null                   # null = sum of the table; a number = the table is a composition
  gases:
    inputs:  {NO: 0.10, H2: 1.00} # feed partial pressures, bar
    outputs: {NH3: 1.0e-3, H2O: 1.0e-3, N2: 1.0e-4, N2O: 1.0e-5, NH2OH: 1.0e-6}
    inerts:  {}                   # priced nowhere, counted in p_total
    unlisted: refuse              # refuse (default) | reference (1 bar + warning)
  sticking: {NO: {s0: 0.5, source: pa498804}, H2: 0.1}   # bare number = uncited
objective:                        # stored now; the (T, p_total) sweep acts on it later
  maximise: selectivity.NH3
  competing: [CO, H]
```

- **Refuse rule.** With a block, every gas the network consumes or releases
  must have a pressure; a missing one refuses the solve naming the gas and the
  key (`environment.gases.inputs` / `.outputs`), landing as `kinetics_error`.
  A config that wants no product pressures is meant for the sweep (not yet
  built); until then use `outputs: far` (1e-6 bar per product, recorded as a
  preset). A product at 0 bar is refused.
- An adsorbing gas whose `sticking` has no `source` makes the solve
  untrusted (`kinetics_trusted=False`, note `sticking uncited: <gas>`).
- Configs without a block price exactly as before (1 bar fallback with a
  warning). Every solve reports `q_over_k`, the `environment_basis` hash
  (folded into the network basis: measures compare only on an equal
  environment) and per-step reversibility in `view='kinetics'`, which
  also renders the record's coverages per site class and reaction orders
  per gas.

## Look up a stored environment point without computing

`analysis`, `staircase` and `kinetics` accept the same D1 environment:

```python
get {"path": "pathway/get", "id": "no-nh3-pd", "view": "kinetics", "environment": {"T": 350, "p_total": 10, "gases": {"inputs": {"NO": 0.1, "H2": 1}, "outputs": "far"}, "electrochemical": {"U_vs_RHE": -0.3, "pH": 7, "ion_conc_M": 1e-06}}}
```

The reply gives `environment_basis` and `stored result: exact`, `bracketed`
(the complete adjacent T/pressure sweep corners), or `none`. Bracketed
returns the stored corners, not an interpolated rate. Changing composition,
potential, pH or salt cannot reuse a solve at another point. No read queues
work. Sweeps without a stored environment answer T and pressure requests
from their recorded rows; requests naming electrochemical conditions return
`none` with a reason because that provenance is missing.
T and pressures must be positive, pH is 0–14,
ion concentration is positive, and all numbers must be finite.

`analysis` and `staircase` apply the named pH terms below when the record
includes pH. Other stored thermodynamic energies retain their T/gas/salt
footing. Do not combine `environment` with `U`, `pH` or `point` args.

Pathway and Pourbaix links share `?env=<URL-encoded JSON D1 block>`;
`precis_pathway.environment.Environment.to_url` writes it. The old `u/ph`
links and the states endpoint's `U/pH` aliases remain valid. Legacy page
defaults and clamps are unchanged. Quest `operating_conditions.U_RHE`
projects to `electrochemical.U_vs_RHE`; windows specify a domain, not a
point. Older pathways project their stored legacy conditions without a
backfill; absent electrochemical coordinates remain unknown.

## Closed-form pH terms on analysis and staircase reads

```python
get {"path": "pathway/get", "id": "no-nh3-pd", "view": "analysis", "environment": {"T": 298.15, "electrochemical": {"U_vs_SHE": -0.3, "pH": 7}}}
```

The same record works with `view="staircase"`. Choose one potential scale:
`U_vs_RHE`, or `U_vs_SHE` together with pH. The existing conversion uses
the 298.15 K Nernst prefactor (approximately 0.0592 V/pH). Omitting U uses
the pathway's recorded operating potential, else 0 V_RHE. For analysis,
`config.environment` takes precedence over legacy operating fields. A graph
without `n_H` stays at its stored footing when U is omitted, applies the
potential-independent pH terms, and reports that it did not re-lever.

- `product_protonation`: NH3 and NH2OH desorption gains
  `−kT ln(1 + 10^(pKa−pH))`, with pKa 9.25 and 6 respectively and T
  from this record. A recorded `speciation.species[product].dG` is removed
  first and named separately, so the product is not protonated twice.
  Other products report no table entry and no term.
- `fixed_SHE`: `U_RHE = U_SHE + 0.0592 pH`; each electrochemical rung
  names its `n_e × (U_RHE − U_SHE)` energy contribution in eV. At fixed
  RHE the PCET-only fork remains pH invariant.
- `HER_competitor`: measured `her.dG_H_star` gives Volmer `dG_H* + U_RHE`
  and Heyrovsky `−dG_H* + U_RHE`. H2 uses the standard CHE equilibrium
  reference, zero overall free energy at 0 V_RHE. No measured H* means
  unavailable, never a default energy. Each competitor rung prints eV.

This is CHE post-processing: no solvation, field, potential-dependent
barrier, or H2 pressure correction. Stored barriers and ranking scalars
are unchanged. Protonated routes do not reuse stored U_opt/span_at_UL.
No pH in the record preserves the existing output. Legacy staircase
`"U": -0.3, "pH": 7` or `"point": "-0.3,7"` uses the same
terms at the stored CHE temperature; analysis uses the environment form.
The web environment controls are a separate feature.

## Measure the modes a stored pathway lacks

A sweep that varies T needs each state's normal modes on a `thermo.mode: vib`
pathway. Engines from 0.43 store them; for an older pathway every point is
refused ("carries no stored modes") until you measure them from the geometries
on its seed jobs:

```python
create {"path": "pathway/put", "id": "no-nh3-pd", "mode": "measure_modes"}
```

The job takes a gpu slot and needs no relaxation. It keeps the baked correction
(the modes only move it away from the run T) and reports the re-measured `g`
against the stored one on its own `meta.modes_check`.

## Recompute the kinetics of a stored pathway

Verify- and neb-tier aggregates mint an `autocatpath_kinetics` job
automatically (screening never does; operators can switch the mint off with
the `pathway.kinetics_mint_enabled` setting). For an older pathway, or to
price it under another environment, ask for it by hand:

```python
create {"path": "pathway/put", "id": "no-nh3-pd", "mode": "recompute_kinetics", "environment": {}, "objective": {}, "sweep": {}}  # all optional
```

With no args it re-solves under the stored config on the current engine.
CHE environments accept `electrochemical: {provider: che, U_vs_RHE: -0.3}`
and the engine's `pH`, `sigma_uC_cm2`, `U_pzc` and `cation` fields.
`ion_conc_M` is supported for stored-result reads only: recomputes refuse it
before queuing work because the engine cannot price it. Use a lookup for that
condition, or explicitly request an environment without `ion_conc_M` only if
that different solve is intended; a recompute never silently drops it.
`environment` and `objective` replace the stored blocks (validated at `pathway/put`);
a new `environment` must keep the run temperature, and replaces the stored
gas table. `sweep` replaces `kinetics.sweep` (shape-checked at `pathway/put` —
the refusal names the accepted keys; deeper checks run at job time and a
refusal lands as `kinetics_sweep_error`). A quest-minted pathway
(`meta.candidate_ref` or a `q<N>cand-` slug) recomputed with no sweep arg
takes the widened quest default box — T 350-900 K linear, p_total
0.1-100 bar log, 8x8 — unless its config declares `kinetics.sweep`
(gr543723). The
job runs detached (no gpu slot, no worker thread held), refreshes
`kinetics`/`kinetics_v2` (the old `tof_mf` is replaced, not kept), then the
sweep. It re-measures gas references with the config's MLIP backend, so it
needs a host that has it. A solve that returned but did not settle shows as
"state not fully settled" in `view='kinetics'`: treat that TOF as
order-of-magnitude. The result overwrites the pathway's stored kinetics
record; the stored `config` is not changed.

## Reproducible validation (manifest + re-validate)

A result aggregated on autocatpath >= 0.38 carries a validation manifest:
code shas, lock and weights hashes, platform, seeds, input hashes and the
drift tolerances. `view='manifest'` shows it with every re-validation.
Before calling a result validated, re-run it:

```python
create {"path": "pathway/put", "id": "no-nh3-pd", "mode": "revalidate", "manifest": "<manifest_id from view='manifest'>"}
```

The `autocatpath_revalidate` job refuses, naming the field, when the host's
lock hash or engine version/commit differs. Otherwise it re-runs the
TPD, kinetics and sweep legs and reports `reproduced`, `reproduced_partial(...)`,
`drifted(<observables>)` or `failed(<leg>)`. It uses the same-platform
tolerance column when arch, OS and accelerator match, else the
cross-platform column.

**A result is validated only when a re-validation says `complete: true`.**
Today the relax/NEB leg is not re-run (nor TPD on a result stored without
a TPD record), so every re-validation is `reproduced_partial(energies)` or
`reproduced_partial(energies,tpd)` with `complete: false`: the kinetics
reproduce, but the result is NOT validated. An engine without a stamped
commit gives `reproduced_partial(engine-unstamped-…)`, also not validated.
`view='manifest'` prints `validated: NO` until a complete run exists.

## TPD check (experiment anchor)

The `autocatpath_kinetics` job (engine >= 0.39) ramps every adsorbate the
network desorbs in UHV and compares the simulated peak with literature TPD
for the surface family `kinetics.tpd.family` (e.g. `"Pd(111)"`; absent =
every reference null). `view='tpd'` shows per adsorbate the reference
paper, simulated vs reference T_p and the status: `matched` (within
15 K), `corrected` (a `tpd_corrected` offset was fitted and every rate
uses it; offset, sigma and base provenance are listed), `refused`
(dissociation, reservoir, order not reproduced or |offset| > 0.5 eV —
the reason is printed) or `no_reference`. A refused or uncorrected
mismatch makes the TOF untrusted.

## The potential lever (CHE electrochemistry)

NOx reduction is *electro*catalysis: applied potential `U` (V vs **RHE**) is a
real design lever. Under the computational hydrogen electrode, `U` enters only
through the `+H*` reservoir (each supplied H is H⁺ + e⁻), so a state's energy
shifts by `n_H·eU`. All of it is **post-processing over energies already
computed** — no new relax/NEB, closed-form optima, no search.

- `meta.graph` nodes carry `n_H`; `meta.results` carries flat scalars:
  `U_L` (limiting potential, over **every** electrochemical step reachable
  from the root — both branches must turn over), `U_opt` + `span_at_Uopt`
  (span minimized over U; span = worst over *required* leaves — target **and**
  each parked branch's sink — of the easiest route to each),
  `span_at_UL`, `span_target_at_Uopt` (target-path-only diagnostic),
  `P_side` (probability of leaving the target path at its forks, branch
  fractions ∝ `exp(−ΔEa/kT)`; `null` = insufficient data — a fork with any
  missing or untrustworthy competitor barrier is never scored), and `T`
  (default **298.15 K**).
- **Trust gate.** `U_L`/`U_opt`/`span_at_UL`/`span_at_Uopt` are optima over
  the same route edges the barrier gate judges: when `view='warnings'`
  shows a *blocking* record (`trust_summary.barrier.available: false`),
  the harvested summary drops them (`electro_trusted: false`,
  `electro_note` names the blockers; the raw number survives only as
  `<key>_untrusted_value`). `meta.results` still holds the engine's
  verbatim value — read `view='warnings'` before quoting it.
- engine >= 0.6.0 also carries `meta.results.score` (the four-axis
  scorecard) — `results.score.selectivity.margin_eV` > 0 means side products are
  kinetically disfavored at the worst branch point, `trap.margin_eV` > 0
  means the worst off-route state can't outcompete the best route's span
  — alongside the raw `results.traps` (per-state cheapest escape vs the
  best route's span; `trap: true` = a self-poisoning resting state) and
  `results.poisons`
  (per-species clean-slab `E_ads` vs the substrate's; verdict
  `blocks`/`competitive`/`weak` — the site-competition screen, config
  `poisons: ["CO"]`).
- engine >= 0.6.0 adds `results.score` — the four-axis scorecard
  (activity span + worst-case selectivity/poison/trap margins, each with
  its ranked breakdown); its `limiting_factor` + one-line `worst_problem`
  ride onto quest candidates as naming context ("what do I fix first"),
  never as measures.
- **Read a pathway at a chosen potential:** `get {"path": "pathway/get", "id": "<id>", "view": "<analysis|profile|compare>", "U": -0.3}` (V vs RHE) —
  states re-levered by `n_H·eU`, the span and the most endergonic route
  step reported at that U; `compare` at U ranks siblings by span at U
  (`RATE` never moves — NEB barriers are U-independent under CHE; no
  solvation). A pre-CHE pathway (no `n_H` on its graph) refuses the lever
  by name rather than shifting by zero. Same closed form the explorer's
  slider applies; the report's U set is 0 V · mid · `U_opt` · `U_L`.
- The explorer (`/refs/pathway/{id}`) re-renders the diagram at any `U`
  client-side (slider, `→ U_L` / `→ U_opt` snaps), shows RHE **and** SHE
  (`U_SHE = U_RHE − 0.0592·pH` at 298.15 K; PCET steps are pH-independent on
  RHE), and labels guarded fork percentages.
- Quest ranking: the scalars (plus derived `U_L_abs`) are harvested onto
  candidates under the same trust gate as `barrier`. Declare them in
  `meta.rubric_objectives` (Pareto), or combine via `meta.rubric_composite`
  (`{key, weights: {measure: weight}}`, e.g. span/|U_L|/P_side). Weights are
  **human-set per quest** — the agent may not tune its own objective; a
  candidate missing any weighted component simply isn't scored on the
  composite.

## Fidelity tiers (screening → neb → verify)

`meta.results` also carries `screening: true` (relax-only run — **no
barriers**, spans are thermodynamic) and `template: parked|coadsorbed`.
Pathways and candidates carry `meta.tier`; a verify (coadsorbed) pathway
`refines`-links its parked sibling. A candidate's canonical `barrier` comes
from the highest-fidelity trusted run; a superseded parked value is kept as
`barrier_screen` — the screen→verify delta is the parking-approximation
error, calibration data, never deleted. Graduation requires a trusted
verify-tier barrier on tier-ladder quests.

Promotion is code-driven, never an LLM call. screening→neb takes the
best-ranked screening candidates (cap `meta.fidelity_promote_neb`);
neb→verify takes any live neb-tier candidate with a **trusted barrier**
(cap `meta.fidelity_promote_verify`), Pareto-frontier members first, then
the rest best-first — a trusted barrier is the evidence that earns the
authoritative pass, and it is deliberately not gated on the frontier being
populated (an axis only verify can measure would otherwise deadlock the
ladder). The caps are counts per pass, not time-windowed rates: cap=N
admits up to N promotions each time the pass runs, whatever the quest's
tick cadence — cap=1 is not "one a day" on a faster cadence (gr649534).
`meta.fidelity_restale_cap=0` is the master hold: it stops every
automatic pathway re-mint on the quest — both promote passes, the restale
pass, harvest repair re-dispatches, the reconciler's wrongful-kill arm and
the tick's `reruns` entries — while `create {"path": "structure/put", "id": "st<N>", "mode": "rerun"}` and
`precis quest redispatch` stay open as the deliberate doors. A minted
pathway's `meta.created_by` names the pass or door that asked for it.

The verify tier always runs at least three seeds (a pinned
`search.seeds` shorter than that is widened to `[0, 1, 2]`): a single-seed
Estimate is `insufficient_samples` and blocks every branch fraction built on
it, so a one-seed verify would re-measure the barrier and still leave
`P_side` unavailable.

`P_side` is normally unavailable below verify (best_first prunes the
competitor barriers a branch fraction needs; single-seed estimates are
low-confidence). Rank on it anyway by flagging the axis
`{"key": "P_side", "sense": "min", "optional": true}` in
`meta.rubric_objectives`: a candidate missing an optional axis is still
evaluated, scored worst on that axis (anyone with a real value beats it
there), so trusted neb-tier candidates converge on their measured axes and
verify fills the missing one in. Without the flag every rubric key is
required and a candidate lacking one stays "awaiting a sim".

## Compare candidates / rank levers / which surface is best

```python
get {"path": "pathway/get", "id": "no-nh3-pd", "view": "compare"}
```

Compares this pathway against every computed sibling for the same
substrate→target, as one table: **candidates are rows** (sorted best-first by
`RATE`; the `candidate` column names the structure each ran on — `st<N>`
handle + title), the **reaction coordinate is the columns** (state energies +
`‡` barriers). Scan a `‡` column to see which candidate lowers that step; read
a row for one candidate's whole landscape. Add `"U": "<x>"` to rank the same
table at a potential (rows sorted by `SPAN` at U; see the potential lever).

Each row carries a `gate` column — the barrier trust-gate verdict, replayed
per row exactly like `view='trust'` (`pass` | `blocked (why)` | `n/a` for
pre-trust-schema runs) — and an `anchor` cell, the named credit anchor
computed per row like `view='trust'`: the gates credited + the seed set a
quest citing this row's barrier names (`no credit (…)` names the blocking
gates). `conf` is **only** the rate-limiting step's seed-spread
verdict (`ok` = std within tolerance) — NOT the gate: a candidate can read
`conf=ok` and still be gate-`blocked`, so pick candidates by `gate`, not
`conf`. `"gate": "pass"` keeps only gate-passing rows;
`"gate": "blocked"` the failures.

## The staircase read — per-rung ΔG(U), U_L and the reset contour

- `view='staircase'` — the reaction staircase from the engine's affine CHE
  export (`che_affine`, engine ≥ 0.25.0): per scored route every rung's
  ΔG(U) = ΔG0 + n_e·U (n_e = proton-electron pairs **consumed** — reductions
  ease at more negative U; PCET is pH-flat on RHE), the limiting rung at U,
  per-route U_L/U_opt/span_at_UL — U_L and the window verdict read each
  H* adsorption + hydrogenation pair as one PCET rung (the engine's
  split U_L shown beside it), a U-flat chemical rung counts as
  viable up to +0.3 eV and one past it makes the header read
  "U_L n/a — blocked by <rung>" instead — the HER competitor's U_L_her + margin
  when `network.her` was on, the DAG-wide U_L, the footing (engine ·
  corrections · network_digest), and a `missing:` line naming what the
  results lack rather than fabricating rungs. `"U": -0.3` re-tilts;
  the default is the config's recorded operating point (else 0 V). Linked
  structures' resting maps name the starting surface with the
  coads-mismatch verdict. Same panel on the web at `/pourbaix/<handle>`.
- The staircase's **reset contour** (the guaranteed-reset layer): every
  rung is a reset edge — a cycle must close for the surface to reset.
  Each edge is guaranteed where it is downhill by its priced overdrive
  margin m_e, the estimator labelled per edge: `overdrive` (flat η =
  0.2 eV) · `bep` (the edge's recorded α/β fit — guaranteed where the
  predicted barrier hits the floor) · `neb` (a measured barrier — the
  driving force must exceed it). Margins launch past each rung's σ —
  pessimistic series composition, never averaged. `view='staircase'`
  prints the per-route verdict at U; `/pourbaix/<handle>` draws the
  guaranteed span and the dashed hysteretic band (viable, not
  guaranteed) as a togglable layer. `reset_window_area` /
  `reset_window_fraction` are declared quest measures beside
  `window_area_VpH` — the guaranteed window, never blended into it.

## Read the operating optimum of one slab

`get {"path": "pathway/get", "id": "pw…", "view": "optimum"}` reads stored evidence and
names the record behind each value. It queues no job and runs no engine.
The two answers have separate validity:

- **thermodynamic window at the stored T**: CHE route U_L/U_opt and spans;
  with a coverage scan on this slab, the operating-window and Shapley
  measures, restricted to the pathway's assumed termination. Without a
  scan the read is pathway energetics only: resting state unknown, no
  claimed window area or Shapley. pH is flat on RHE, so there is no unique
  optimal pH. Each coverage footing stays separate.
- **kinetic optimum at the run U**: the sweep's stored objective, value,
  T, total pressure and composition. A missing run U or unrecorded
  `subject_to` rate floor is explicit; a configured floor is labelled as
  a declaration, not proof that the stored sweep applied it.

Either half can be absent; the other still renders, with a next call for
the missing data. An empty/null sweep optimum is not its first grid point.
There is no joint score: CHE is thermodynamic post-processing, and a joint
objective needs a U axis on the kinetics sweep. This view does not optimize
or enqueue the suggested calls.

## Other reads

- `view='intermediates'` / `view='steps'` — the states / elementary steps as tables.
- `view='trust'` — the barrier trust gate, replayed from the stored trust
  records: a `gate × verdict × input × threshold × blocking` table (the
  engine checks, then the precis-side `seed independence`, absurd-magnitude,
  twin-disagreement and engine-staleness guards and the never-gating
  spread readout), the recomputed `blocked_by` checked against the stored
  `trust_summary` (`replay DISAGREES` names the difference), then `## endpoint agreement` —
  one row per route state and seed with `delta_meV` next to the `tol_eV` it
  was judged against. A check that never ran reads `not-run`, never `pass`.
  The `engine staleness` row compares the pathway's stamped engine against
  the env-or-pinned current version — the same check the harvest's seed
  gate demotes on: an OLDER stamp fails with `engine:stale` in `blocked_by`
  (see assurance tiers below), and the pathway re-measures on
  the current engine when the quest opted into the tier ladder
  (`fidelity_restale_cap` > 0, frontier or top provisional band only),
  while a pathway with no engine stamp reads `not-run`. The seed-independence row
  is a real gate: a neb-tier run needs ≥2 distinct same-engine seeds in
  the union pooled across its ready siblings — 1 seed
  (`seeds:1-independent`) or no provable seed evidence (`seeds:unknown`)
  block as `BLOCKED`, and the `next:` footer names a rerun with fresh
  seed numbers. When pooling makes the union, the
  `endpoint_agreement` row replays agreement over the merged
  `endpoint_identity` records across seeds: a spread beyond `tol_eV`
  reads `fail` with `endpoint:union-disagree` in `blocked_by`, and no
  cross-seed pair blocks as `endpoint:union-not-run`; when the union
  answers a check the run's own seeds couldn't, the row shows the
  union's verdict instead of a bare `not-run`. A screening-tier pathway
  has no records by design (relax-only — no NEB legs): the view says
  `screening tier: no NEB trust records` and names the promotion door
  (`create {"path": "structure/put", "id": "st<N>", "mode": "rerun", "tier": "neb"}` on its candidate), not the pre-schema re-run line an old
  neb/verify artifact gets. Read this first; `view='warnings'` keeps
  the per-record detail.
## Other reads — warnings, step retry, methods, the resting-state map

- `view='warnings'` — where to distrust the numbers, in three sections:
  **blocking** (real fatal, on-route trust-record fails — read these first),
  **counts** (everything else, one row per check/verdict, e.g. `wrong_binder
  marginal 12 (off-route 3)`, plus barrier/selectivity `blocked_by` totals),
  **messages** (the flat prose, collapsed by numeric-literal template,
  capped at 25). A ~0 eV barrier carries no auto-flag — see `precis-quest-
  help`'s trust section for the full auto-flag list. A
  `correction provenance:` line flags a missing corrections record or a
  config the result overrides.
- **Step retry.** A blocker that is a fatal `neb_convergence`/
  `relax_convergence` record is re-measured automatically: the aggregate
  re-queues only that step at a fresh seed (up to 2 per step and model),
  and a clean retry replaces the failed measurement so the quantity flips
  to available on the next aggregate. `meta.step_retries` lists every
  retry (step, seed → seed, the record it answered, the job); a blocker
  still shown after that has spent its retries or is an endpoint-mismatch
  class failure, which is never re-rolled.
- `view='methods'` — the citable methods paragraph; `view='config'` — the snapshot.
- **The resting-state surface map** (a different kind's view, not this
  kind's): `get {"path": "structure/get", "id": "<id>", "view": "pourbaix"}` (or `quest/get`) folds the
  stored `surface_coverage_scan` sweeps into the validity map — termination
  regions per U interval, each boundary with its propagated and model-form
  bands apart, the bulk verdict as a labelled uncertain overlay, `no
  anchors` until a scan lands. Same map as an SVG page at
  `/pourbaix/<handle>`.

## Scan a candidate's coverage anchors (surface-Pourbaix)

A `surface_coverage_scan` job measures one model's adsorbate coverage
anchors on a slab and pools every succeeded scan on the same `anchor_key`
(one per model) into the inner CHE sweep the map above renders. To scan a
named list of candidates × models **without** flagging
`meta.surface_anchors` on the quest (which would mint a scan for every
eligible candidate), put one job per (candidate, model) — the job parents
on the candidate structure so `view='pourbaix'` picks it up:

```python
create {"path": "job/put", "parent_id": "<structure_ref_id>", "link": "quest:<quest_id>", "job_type": "surface_coverage_scan", "params": {"config": "<the quest's meta.reaction_config>", "structure_ref": "<structure_ref_id>", "model_index": 0}, "idem_key": "surface_coverage_scan:<structure_ref_id>:m0:<config digest>"}
```

- `params.structure_ref` alone is enough — the put resolves the structure
  and exports the slab with its constraints
  (`export.to_extxyz(scene, constraints=True)`, the same export the
  quest-minted scans inline) into `params.slab_extxyz` server-side. It
  refuses at submit time if the structure is not a (111) slab cell or pins
  no atoms — the frozen bottom layers ride the export as a `FixAtoms`.
  `slab_extxyz` and `structure_ref` are one-of: a put carrying both is
  refused (pass the pasted slab alone only for geometry no structure ref
  holds).
- **Always pass an explicit `idem_key`.** A `job/put` that omits it derives
  the key from `link=` alone — so a second scan carrying the same
  `link='quest:N'` would silently reuse the first job instead of minting.
  `scan_idem_key(structure_ref, model_index, config)` in
  `precis_pathway.coverage_job` is the recipe's formula:
  `surface_coverage_scan:<sid>:m<idx>:<sha256(config)[:16]>` — distinct
  per candidate, model and config basis; a re-run of the same put
  collapses onto the same job.
- `config.coverage.adsorbates` selects the anchor terminations; the
  default is `["H", "O", "OH"]` (the resting-state baseline). For
  NO-reduction intermediates use `["N", "NH", "NH2", "NO", "NOH"]`; union
  the two lists for the expanded set. `config.coverage.coverages`
  (default `[0.25, 0.5, 0.75, 1.0]`, snapped to the slab's representable
  `n/n_top`) likewise folds into `anchor_key` — a different anchor set is
  a different footing and does not pool.
- **Models.** `config.mlip.models: ["medium", "large"]` exposes one spec
  per entry; `params.model_index` picks which one this job runs (scan one
  job per index — several models pool under one `anchor_key` and the
  sweep keeps their model-form band apart). `params.target_node` pins a
  GPU node; `point_U_RHE` / `window_U_RHE` / `pH` frame the sweep. An
  unpinned scan (and every `autocatpath_*` job) is claimed only by a worker
  whose heartbeat advertises the `autocatpath` capability — a venv that can
  import the engine; on any other node it waits `STATUS:queued`, and the
  `scheduler` alert names the missing capability if no host has it.
- Baseline probes ride along first: a scan with no `structure_ref` runs
  the config's own clean label slab (the footing candidate scans pool
  under). Check for ones still in flight before widening this recipe —
  `search {"t": "job", "q": "surface_coverage_scan", "tags": ["STATUS:queued"]}`
  and the `STATUS:running` tag — and leave them alone (no
  retry/cancel/edit); their outcome gates widening.

## See the reaction — the interactive web explorer

`/refs/pathway/{id}` (web, not an MCP verb) is the interactive reaction
diagram — energy profiles, per-state 3D structure viewer, kinetics panel,
and candidate comparison, all in one page.

## Moves worth having — a menu, not a recipe

Compose these as the situation calls for. They're how a careful chemist works,
not a fixed pipeline — pick what fits.

- **Argue before you compute.** Preview, contest an intermediate or step, edit,
  then run. Cheap doubt beats expensive certainty.
- **Doubt the gate.** If the rate-limiting (or span-setting) step is `conf=low`,
  its spread is too wide to act on — re-run that step at a higher fidelity
  (EMT → MACE → DFT) before trusting the number.
- **Ground the lever in evidence.** Before proposing a change — a dopant, a
  poison like trace S, a different facet, a reagent swap — search the corpus for
  what's known (`search {"t": "paper", "queries": []}`) and cite it. Grounded
  fuzzing beats blind fuzzing.
- **Rank on the objective, not the eye.** Use `compare` / `SPAN`, not a glance.
- **Optimize the path, not just a step.** Sometimes the best move lowers `SPAN`
  by filling a deep well, not by shaving the tallest barrier.

## Levers — what you can change between runs

Today's config knobs are the search space you explore:

- `slab.element` — the catalyst surface metal.
- `network` — `branching` (a DAG with competing routes), `oxidation`, or `auto`.
- `reagents` — which adatoms (O\*, H\*) are available to the steps; `[]`
  filters the template down (the speed lever above), `None` keeps it full.
- `mlip.backend` — the fidelity: `emt` (free, qualitative — a smoke test only),
  `mace` / `fairchem` (real ML potentials, GPU), and higher DFT rungs.
- `search.seeds` — more seeds → a real mean ± spread (use ≥3 for confidence).

More levers (dopants, facets, pH/potential) arrive as autocatpath grows; the calls
above don't change — only what you can put in the config.

## Avoid the traps that waste a run

- **Quote chemical labels.** `substrate: NO` parses as `false` in YAML — write `"NO"`.
- **EMT is not physics.** It exercises the pipeline; barriers are qualitative.
  Trust MACE / FAIRChem / DFT for numbers you'll act on.
- **Compute is expensive; preview is free.** Preview and argue first.
- **Uncertainty is a signal, not noise.** A `low` flag says *escalate*, not *ignore*.

## See also

- [[precis-search-help]] — grounding levers in the paper corpus.
- [[precis-todo-tree-help]] / [[precis-decomposition-help]] — running a
  standing optimization campaign on the todo tree.
- [[precis-structure-help]] — the atomistic structures behind each
  intermediate.

## Barrier assurance tiers

The trust verdict is PASS, WARN or FAIL. PASS retains the strict gate.
WARN requires converged, saddle-verified evidence and permits only a single
seed, stale engine or BEP estimate; it ranks with `≈` and its reason.
FAIL includes unconverged NEB, absurd magnitude, endpoint split, detachment
and wrong binder, and never ranks. A failed sibling lookup or stored barrier
refusal remains FAIL. A vacuous endpoint check remains labelled on PASS.
Quest frontiers show PASS-only and PASS+WARN Pareto bands side by side;
leaderboards carry those membership columns and the assurance reason in
`quality`. Carry the `≈` marker and reason into reports of WARN numbers;
do not report numbers from FAIL rows.
