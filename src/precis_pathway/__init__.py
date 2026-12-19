"""precis-pathway — the reaction-pathway tool-pack.

Catalyst sibling of ``precis_bio``/``precis_chem``: a first-party
**plugin** snapping into the three plugin entry-point groups
(``precis.handlers`` / ``precis.job_types`` / ``precis.migrations``,
declared in precis-mcp's ``pyproject.toml``) — ``dispatch.py`` and the
core kind catalogue stay untouched.

**Glue only**: the ``pathway`` kind handler, the ``autocatpath_explore``
job, TOON/text views, persist, the native structure-ingest bridge. It
imports the **pure** ``autocatpath`` engine
(``autocatpath.structures``/``.neb``/``.network``/``.uncertainty``/
``.provenance``/…; extras ``precis-mcp[catalyst]``/``[catalyst-gpu]``) and
precis's own types directly — no cross-repo seam.

Tool surface is **TOON-first**: the LLM reads/argues the reaction network
as data (``mcp_dispatch.toon`` tables, ``search``-shaped), never a picture.
``put(mode='preview')`` frames a network with no compute; ``view='analysis'``
is the objective the optimiser reads (rate-limiting Eₐ + selectivity +
confidence); ``view='compare'`` ranks candidates (rows) along the
reaction coordinate (columns; ``RATE``/``SPAN`` precomputed).
``args={'U': x}`` (V vs RHE) re-levers ``analysis``/``profile``/``compare``
under CHE (``analysis.at_potential``: states shift by ``n_H·eU``, barriers
don't; refused on a pre-CHE graph). Loop + levers: skill
``precis-pathway-help``.
Mermaid labels a null NEB barrier ``Ea n/a`` with a low-confidence flag:
when both optimizers fail, no measured barrier exists, not a zero barrier.

Seed diagnostics separate intent (``requested_seeds``), observed child
launches (``executed_seeds``), and result trust. A launched child remains
executed even if its compute fails; queued work and successful polls do not
prove a new launch. Detached submit records immediately, while the legacy
blocking runner records when ``subprocess.run`` returns or times out.
Pathway execution lists are atomically unioned across seed/model jobs;
diagnostic write failures never discard a compute handle or alter dispatch.

Endpoint minima retain (state, seed, step) identity: adjacent steps may
relax the same state into different geometries. The runner separates their
state and barrier estimates before engine analysis, so scores, traps, CHE
and kinetics consume the same per-minimum network. Energy chooses the
reference basin; geometry decides membership.
Fresh endpoint verdicts use the human-ruled tolerance before basin
demotion and engine analysis. The saved tolerance keeps historical
evidence interpretable when later rulings change the threshold.

``results_json``/``graph_json`` are ``autocatpath.pipeline.analyze``'s
output (>= 0.5.2) verbatim — traps/poisons/selectivity/CHE/``score``
(>= 0.6.0) — not a local mirror. The aggregate additionally runs the
engine's **microkinetics** post-combine (``runner.run_kinetics_subprocess``,
mirrors the ``autocatpath kinetics`` CLI; feature-detected, engine >= 0.15;
failure → ``results_json.kinetics_error``, never fails the run). It runs in a
killable child under ``PRECIS_AUTOCATPATH_KINETICS_SECONDS`` (default 900, 0 =
unbounded in-process): the solve is a diagnostic bonus, and job 449981 showed
an unbounded one can hold a worker for 11h on work that measures 33s.
Both the solve and the sweep receive ``results.thermo``: temperature
perturbations must re-evaluate the stored per-seed vibrational modes, not
substitute table corrections for measured ones.
Sweep persistence clears a null-valued optimum rather than storing the
first grid row as an answer. A zero KMC median with an all-zero interval
renders as no measurement within the event budget, not a zero rate;
the correlation diagnostic is explicitly unavailable.
Environment lookup searches current and previous v2 solves and sweeps. Gas
pressures use 1e-12 relative tolerance to absorb resolved-table roundoff,
without changing the engine-compatible basis hash. Sweep rows without a
resolved environment answer only their recorded T and gas-pressure axes.
Sticking, electrochemical and reservoir distinctions require the sweep's own
environment, at sweep or row level: a newer solve or graph config cannot
establish an older sweep's provenance. Missing provenance returns no match
with a reason; lookup never strips requested conditions to obtain a match. The read
record preserves the engine's electrochemical envelope; ion concentration
is read-only and recomputes refuse it because dropping it changes the request.
The recompute door validates finite numeric values (including numeric strings)
and environment shape locally, preserving stored/args refusal context and the
original job environment values. Engine validation also runs when importable;
dispatch hosts without the catalyst extra defer those checks to the remote job.
Electrochemical number types survive validation so basis hashes match persisted
quest keys. Web readers promote a matching previous v2 record into the kinetics
panel and display exact current or previous sweep rates as scalar summaries.
``_dispatch_common`` reduces this to the scalar summary quest harvests:
barrier/span, ``selectivity_margin``/``trap_margin``/``poison_margin``
(from ``results_json.score``), the CHE route scalars ``U_L``/``U_opt``/
``span_at_UL``/``span_at_Uopt`` gated on the barrier's trust blockers
(``electro_trusted``/``electro_note``; an untrusted value is stashed as
``{key}_untrusted_value``), and trust-gated kinetics scalars
``tof``/``log_tof``/band, ``kinetics_trusted``/``kinetics_note``/``drc_top``.
Stored X_RC readers use ``precis.utils.pathway_rate_control`` to refuse the
recorded source's TOF noise flag before checking the complete map's unit sum.
Unknown sources check both flags; missing flags do not refuse. Large offsetting
values only caution, since inhibition can produce them even with a resolved
rate. Readers retain the control map's original record across v1/v2 merges so
another solve's flags cannot decide its usability. X_TRC keeps its own rule.

``surface_pourbaix`` + ``coverage_job`` are the surface-Pourbaix inner loop
(`me692414` slice 1): the
``surface_coverage_scan`` job runs catpath's ab-initio-thermodynamics
coverage scan for one MLIP model (the anchors, on a recorded footing:
``anchor_key``/``engine_version``/``corrections``) and pools every model's
scan on the same key into the CHE sweep — resting termination along U, each
boundary with its propagated and model-form bands kept apart. A model whose
recorded correction set is a strict subset of the pool's is dropped first
(``surface_pourbaix.drop_uncorrected`` — a mixed corrected/uncorrected band
prices the correction, not the model form; gr486949). The slice-2
read — the resting-state validity map (``view='pourbaix'`` on the quest and
structure kinds, ``/pourbaix/<handle>`` on the web) — lives in
``precis.quest.pourbaix_map`` and is re-exported as
``precis_pathway.pourbaix_map``: core handlers serve the view and may not
import this plugin (the reaction_graph precedent).
``staircase_masks`` (slices 4+5, same spec) is the pure layer above the
resting map: per-rung viability masks and toggles, the honest operating
window (resting ∩ active rungs ∩ HER margin), and Shapley attribution of
the lost window as a field — exact ``2^N`` enumeration to N = 16, seeded
permutation sampling past it — with its reductions (sum of squares, IPR,
ridge churn), never a field sum.

``step_retry`` + the tail of ``aggregate_job`` are the step-level retry:
when the just-aggregated ``trust_summary`` names a quantity blocker that is
a fatal ``neb_convergence``/``relax_convergence`` record, the aggregate
re-queues ONLY that step at a fresh seed (a new ``autocatpath_seed`` job,
``params.only_steps``/``step_retry``, its own idem key) under a new
aggregate todo on the candidate, capped at ``PRECIS_PATHWAY_STEP_RETRIES``
(default 2) per step and model, each dispatch logged on the pathway ref's
``meta.step_retries``; the retry round's aggregate inherits the base
partials, swaps the failed step measurement for the narrowed retry and
persists onto the same pathway. Endpoint-mismatch-class records are never
retried (basin diagnosis, not a re-roll); infra/budget failures never reach
this path. Trade-off: the pinned engine has no single-step entry point, so
the retry seed still computes the whole network and precis narrows what it
records — the evidence and replacement semantics are step-scoped, the
compute saving waits on an engine step filter.

The verify- and neb-tier aggregate's ``autocatpath_kinetics`` auto-mint sits
behind the ``pathway.kinetics_mint_enabled`` setting (``precis settings``;
``PRECIS_PATHWAY_KINETICS_MINT_ENABLED`` for env-only boots). The job is a
detached submit/poll job (``kinetics_job``): it re-solves the kinetics on the
current engine, runs TPD and the sweep in a child process, holds no
``ssh_node`` worker thread and takes no gpu slot, so it may share the seed
hosts. Its ``idem_key`` carries the engine version and the config's
environment fingerprint. Explicit ``autocatpath_kinetics`` jobs
(``put(kind='pathway', mode='recompute_kinetics')``) never touch the flag.

Validation (kinetics v2 D10, ``manifest.py``): from engine 0.38 every
persisted result carries ``meta.validation_manifest`` + ``meta.manifest_id``
(also on the producing job and the D8 record). ``autocatpath_revalidate``
(``revalidate_job.py``) re-runs the CPU legs from it and judges drift; only
``put(mode='revalidate')`` or a direct job put mints it, so there is no
auto-mint and no flag.

Gated on **dependency presence**, not a feature flag: with no
``autocatpath``/``[catalyst]`` extra installed the handler raises
``InitError`` at registration and the ``pathway`` kind just doesn't
appear — no ``ImportError`` at boot.
"""

from __future__ import annotations

from precis_pathway.handler import PathwayHandler

__all__ = ["PathwayHandler"]
