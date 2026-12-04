"""Quest layer runtime — the striving's autonomous research loop.

Surface: :mod:`precis.handlers.quest`. Submodules: `reweight` (``serves``
DAG rotation, acquisition, reading), `gaps` (health/queue), `logbook` (WORM),
`synthesis` (graph linearisation, figures), `dossier` (deprecated synthesis),
`tick` (bounded LLM step), `compute` (simulations), `frontier` (Pareto rank),
`results_table` (objective basis, pathway credit), `protocol` (dispatch/harvest drift, histograms),
`environment_basis` and `correction_policy` (engine-free hashes/tuples),
`atomcost` (element prices), `figures` (Pareto/profile plots and draft exports),
`replay` (coverage and regret vs seeded random baseline, gr608711),
`graduate` (candidate milestones), `loop` (reconciler), `catalyst_seed`
(human seeding), `explore` (tried set), `rulings` (measurement rulings),
`narrative_budget` (context growth), `trap_check` (weekly synthetic
regression, gr593141). ``workers.job_types.quest_tick`` coordinates.
`failure_class` (gr593138) requeues mechanical barrier failures under caps
and routes science to the agent. `compute` prioritises stale engines over
seed shortfalls because a rerun must replace stale evidence.

Invariants (details in each module):

- **Need citations do not create new capabilities.** ``needs.tool_key``
  strips citation decoration and legacy capped stubs (cap before strip,
  so a filed key re-keys to itself); repeats bump even parked gripes
  without merging distinct lane prefixes.
- **Operational commits advance ticks.**
- **Acquire folds spend no fetch slot.** The logbook names the held survivor.
- **Environment objectives preserve missing evidence.**
  ``environment_optimizer`` evaluates one stored point without solving or
  stamping: the five eV terms, physical/trust mask and bottleneck J. Rates
  and selectivity use the matched kinetics record's T for kT; no T/p
  interpolation or U-dependent kinetics is claimed. Failed masks yield
  -infinity, unknown masks/terms stay unavailable with reasons. The
  log-rate term is unavailable for zero TOF, but its raw zero still fails
  a positive rate floor, so M=0 and J=-infinity.
  The pathway plugin's ``optimum`` read supplies staircase/map/bulk evidence.
  ``environment_stamps`` writes them (finite only,
  ``computed``/``interpolated`` footing);
  ``environment_space.declares_environment_space`` opts a quest into
  env_best ranking with a labelled run-point fallback.
- **The discovery agent owns all chemistry.** ``catalyst_seed.PARAM_SPACE``
  is coverage-count + buildability only, never a chemistry menu; code never
  fabricates a dispatch or picks chemistry (``tick``).
- **A periodic cell tiles — symmetry twins are one candidate.** Candidate
  scenes are stored canonicalized (``StructureHandler.put(normalize=True)``)
  and stamped ``geom_hash_c`` (:mod:`precis.structure.canonical`); a
  proposal matching an existing candidate's canonical hash is soft-deleted
  with a logbook note, never dispatched (``compute``); the frontier lazily
  backfills the stamp on pre-cutover candidates and flags energy-degenerate
  same-composition pairs (``frontier``). The tick prompt states the tiling
  rules (``tick._reaction_context``).
- **Verdicts follow geometry.** Infra failures retry once, then gripe.
  Stale relax verdicts replay their settings. Stamp the handler's saved
  version so inline results settle the retry (``compute.harvest_measures``).
  The tick checks unevaluated candidates against the live geometry gate
  because absent jobs alone cannot distinguish an invalid design from
  work that still needs dispatch. Repairs appear on the next read.
- **Seed budgets preserve full-network search.** Defaults, caps, runner margins
  and retry eligibility: ``compute._autocatpath_wall_seconds`` (gr614723).
- **Barrier assurance separates ranking from strict credit.** PASS keeps
  the strict gate; WARN needs converged, saddle-verified evidence and permits
  only one independent seed, stale engine or BEP estimates. WARN ranks with
  an approximation marker and reasons, but cannot graduate. The frontier
  retains independent PASS-only and PASS+WARN Pareto sets. Physical failures
  and missing verification remain FAIL and cannot rank, even when the
  diagnostic provisional band retains their raw values.
  Ruling-gated magnitude and twin tolerances (``trust_gate.Thresholds``)
  and ``kinetics_trusted`` remain independent. NEB applies the seed floor
  before writing trust and rechecks eligibility for selection and overwrite.
  ``frontier.ProvisionalCandidate`` retains diagnostic values.
  Trust verdicts compare ``requested_seeds`` at dispatch with
  ``executed_seeds`` recorded at child launch and flag mismatches.
  The independent-seed gate requires trust records as evidence.
  Historical launch lists stay unknown because queued jobs and
  successful-only aggregates cannot reconstruct them.
- **The graph supplies the writer's synthesis.** ``synthesis.render_synthesis``
  attaches live frontier/energy/slab figures on read; failed renders never
  persist.
- **The dossier can't bloat or lose its trail.** The pinned ledger is a
  nested attempt tree mutated only via explicit ops
  (``dossier.add_attempt``/``mark_attempt``: exact-text addressed,
  whitespace-normalized against node forgery); ``add_attempt`` **upserts**
  (whole-ledger near-dup Jaccard match advances the existing node's status,
  never appends a twin or regresses; a conflicting element signature
  (``dossier._elements_conflict``, Rh vs Ru) vetoes the match, since the
  ≥4-char token floor makes two-letter dopant symbols invisible to Jaccard;
  ``dedup_ledger``/``precis quest dossier-dedup`` retrofits old ledgers). The narrative is stored one
  paragraph per unpinned chunk (retire/re-insert wholesale each rewrite,
  so per-thought embeddings recompute), and the rewrite passes
  ``narrative_budget.narrative_growth_gate`` (growth beyond 15%+50 words
  needs same-tick progress evidence; ~2500-word ceiling tripwire; one
  compress-retry then keep-previous + logbook entry). Word counts land in
  logbook meta for tuning. Ticks mint or reuse hypothesis findings and
  link them to the quest and optional direction. Evidence and verdicts
  live on the finding so quests share them. The logbook dates the handle.
  Dossier blocks retain historical dialectic and experiment registrations.
  The pre-LLM ``rulings.mint_measurement_rulings`` pass scans these tests:
  a trusted measurement matching an experiment entry's pre-registered
  ``[st…]`` structure mints a templated **measurement-ruling finding** (no
  LLM authorship, no STATUS tag: internal only, never nanopub evidence)
  plus a ``tests`` edge (measuring pathway → hypothesis, migration 0142);
  the next tick interprets it via support/counter/settle.
- **Tick entry points.** :mod:`precis.quest.loop` reconciles active quests
  with one coordinator; ``allocator`` runs manual one-shots.
  ``view='tick-dryrun'`` reads without healing, keeps computed hashes in
  memory, and skips skill matching to avoid model calls.
- **Literature search starts with the graph.** A miss triggers full Semantic
  Scholar search and acquisition. A hit still acquires a small external
  sample (gr626691). See :mod:`precis.quest.search` for thresholds, the sample
  size, ``serves`` links and logbook entries.
- **Human-set knobs the LLM may not tune**: ``meta.rubric_composite``,
  ``meta.fidelity_levels`` (screening→neb→verify), seed time only.
  ``meta.operating_conditions`` and ``meta.environment_space`` use the
  quest handler's validated meta-edit door. Tick payloads have no generic
  meta-patch action, so they cannot change these bounds or goals.
  ``environment_space.effective_environment_space`` resolves detached
  defaults at optimizer read time: the kinetics sweep box plus operating
  windows/points, TOF_floor 1e-3 /s and tau_s 1 s. This keeps absence from
  becoming a tick-authored policy; explicit axes override defaults individually.
- **Bulk Pourbaix gates, never ranks.** Dispatch requires human-set
  ``operating_conditions`` and content-addresses geometry + inputs; a
  successful current-input verdict is stamped as evidence. A host-phase
  result ``dissolved_everywhere`` across the quest's ``window`` (not a
  dopant ``elemental`` sub-verdict, never an ``unmatched`` point) tags the
  candidate ``ruled-out:pourbaix-dissolved`` with a ``dead-end`` logbook
  entry; a later succeeded harvest under changed operating inputs that no
  longer meets the rule lifts the tag with a ``note`` entry citing both
  bases (``pourbaix``). Every Pourbaix field (including numeric ΔG) stays
  outside Pareto ranking (``pourbaix``/``compute``/``frontier``).
- **The surface-Pourbaix map is pure reads over stored job meta.**
  ``pourbaix_map`` folds a structure's ``surface_coverage_scan`` sweeps into
  the resting-state validity map (``view='pourbaix'`` on quest + structure,
  ``/pourbaix/<handle>``): one map per footing, never blended; the bulk
  verdict is a labelled uncertain overlay, never merged.
  It lives in core, not ``precis_pathway``: core handlers serve
  the view and the plugin-import boundary forbids the import
  (``tests/test_plugin_import_boundary.py``).
- **Window/Shapley measures stamp wherever the anchors exist.**
  ``window_objectives`` (SPSO slice 6) turns the resting map + staircase
  routes into measures (window area/fraction, Shapley Σφ²/IPR, ridge
  churn, the HER margin) on every candidate carrying a coverage scan.
  Declaring a key in
  ``rubric_objectives`` promotes it to a Pareto axis and the logbook;
  unflagged quests are unchanged. ``precis_pathway``
  loads lazily via ``importlib``: a
  missing plugin degrades to notes,
  never a crash. Anchor-scan placement is **propose-only**: ranked
  proposals go on the logbook; the dispatcher mints.
- **Proposal lineage is advisory.** Log skipped links per candidate.
  Resubmission can repair lineage and queue compute. Parent results do neither.
- **Tick job status** names pre-aggregate barrier seeds; its "Relax
  results and frontier visibility" section reports relax completion.
- **Explicit fresh attempts.** A proposal's ``fresh_attempt`` key gives a
  corrected spec its own candidate and dispatch identity when dedup would
  reuse stale work. Slug lookup keeps replays of one spec and key
  idempotent. Geometry hashes record equivalence for the frontier.
- **Engine deploys re-score.** The autocatpath content key folds an
  engine-version token, so results never dedupe onto stale jobs;
  ``compute.redispatch_candidates``/``reset_compute`` are the CLIs.
  Evidence from an older token demotes to a *named* blocker,
  ``engine:stale``/``engine:unknown`` (an unstamped trusted edge) in
  ``barrier_seed_blocker``/``barrier_blocked_by``, never a silent flip,
  and self-heals: the harvest re-queues a stale-trusted
  struct_neb edge on the current engine (daily-capped,
  ``StructureHandler.enqueue_stale_neb_rerun``), while an
  autocatpath pathway re-measures through the restale lane,
  for opted-in frontier and top provisional candidates.
  ``fidelity_restale_cap=0`` holds automatic restale, promotion, repair,
  wrongful-kill reconciliation and tick reruns (gr543908). Operators can
  use ``request_rerun`` and ``redispatch_candidates``. Mechanical
  stamps and classified infra/timeout failures retry on the pinned
  engine with either hold setting (gr593138), subject to a cooldown,
  ``fidelity_mechanical_retry_cap``, and
  ``fidelity_mechanical_gpu_h_budget`` at 1.5 GPU-h per seed. A fresh science
  verdict vetoes failed-job redispatch, including amnesties, and routes
  the blocker to the quest agent. ``view='trust'`` matches harvest staleness.
  Frontier rows show the barrier engine. Leaderboard rows prefer
  per-measure stamps since barrierless harvests refresh display metadata.
- **One proposal in flight (WIP=1).** ``tick.max_proposals_per_tick``
  (``PRECIS_QUEST_MAX_PROPOSALS``, default 1) caps dispatch/tick; extras
  stay ``hypothesis`` leads until the in-flight one's sims land.
- **Barrier restamps are audited atomically.** ``restamp_barrier_trust``
  (gr592669) shares one connection for provenance reads, patches and logbook writes.
- **Bad energies are part of the score** (catpath>=0.6.0 scorecard):
  ``selectivity_margin``/``poison_margin`` (max), ``trap_margin``
  (diagnostic) ride the barrier's trust gate; the default rubric ranks on
  barrier/energy/selectivity_margin/poison_margin, so
  ``reaction_config.poisons`` must screen ≥1 species or ``poison_margin``
  is an empty-frontier trap.
"""

#: Sim job_types this quest's compute lane mints (barrier + stability). Their
#: non-terminal count is the loop's wait set + backpressure signal.
#:
#: The barrier lane fans out into ``autocatpath_seed`` (one job per model×seed)
#: plus an ``autocatpath_aggregate`` rollup — both landed with 47332ad3,
#: retiring the flat ``autocatpath_explore`` job. That new pair was never added
#: here, so once the fan-out shipped this wait set saw only the (fast)
#: ``struct_relax`` lane and went empty the instant the relax finished — blind
#: to a deep queue of still-running barrier seeds. The loop then proposed a new
#: batch every slice regardless of how many seeds were queued: the per-quest
#: backpressure and cross-quest starvation gate were both disconnected, which is
#: how one catalyst quest piled up 238 seeds. ``autocatpath_explore`` is kept so
#: any lingering non-terminal legacy job still registers.
SIM_JOB_TYPES = (
    "autocatpath_explore",  # legacy flat barrier job (retired by the fan-out)
    "autocatpath_seed",  # barrier lane — per-(model, seed) compute (the fan-out)
    "autocatpath_aggregate",  # barrier lane — the rollup that closes the eval
    "struct_relax",  # stability lane
    "struct_search",  # search lane — one job mints N candidates
)

#: Quest meta key holding the compute-lane switch. ``"off"`` makes every
#: armed tick reason-only (``run_quest_tick(compute=False)``); any other
#: value — or the key's absence — keeps the compute lane on.
COMPUTE_LANE_META_KEY = "compute_lane"
