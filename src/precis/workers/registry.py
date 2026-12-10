"""The factory service registry — one declarative row per thing that runs.

This is the single source of truth the *factory console* + capability
scheduler are built on (gr690514,
slice 1). Before it, "what runs where, gated how" was spread across four
parallel lists that drifted:

1. the imperative ``if _pass_enabled("x"):`` blocks in ``cli/worker.py``,
2. the two profile ``frozenset``s in the same module,
3. the scattered ``env_flag("PRECIS_*_ENABLED")`` extra gates, and
4. a hand-maintained ``AgentSpec`` tuple in ``precis_web/routes/env.py``,
   explicitly "kept loosely aligned" with the real call sites.

A :class:`ServiceSpec` row per pass / job-type / compute service /
daemon / serving endpoint replaces all four. ``cli/worker.py`` derives
its profile membership and extra-enable gates from this table; the
``/env`` (soon ``/factory``) inspector derives its agent list from the
rows that carry an :class:`AgentIntrospect`. A totality test
(``tests/test_worker_registry.py``) AST-parses ``cli/worker.py`` and
fails CI if a wired pass has no spec — so the lists can no longer drift.

Slice 1 is a **pure refactor**: the derived profile sets and gates are
byte-identical to the literals they replace (guarded by the snapshot
test). Later slices layer capability ``requires``, live ``prio`` from
``service_config``, and the console renderer on top of the same table.
"""

from __future__ import annotations

import logging
from collections.abc import Container, Iterator, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from precis.utils.llm.router import Tier

log = logging.getLogger(__name__)


class ServiceKind(StrEnum):
    """What sort of runnable a :class:`ServiceSpec` describes."""

    PASS = "pass"  # a worker pass (RefPass closure or WorkerHandler)
    JOB = "job"  # a job_type drained by an executor pass
    COMPUTE = "compute"  # a heavy derived-lane service (GPU / container)
    DAEMON = "daemon"  # a standing server process (not a work unit)
    SERVING = "serving"  # an LLM/model serving endpoint


#: The worker ``--profile`` names a pass can run under in the *default*
#: rotation (no ``--only``). ``system`` = every node; ``agent`` =
#: the agent host's OAuth-bearing worker. A pass in neither is cron-/env-driven.
Profile = str


@dataclass(frozen=True, slots=True)
class AgentIntrospect:
    """Deep ``claude -p`` config snapshot for the ``/env`` agent inspector.

    Only the handful of passes that dispatch through ``call_claude_agent``
    (dream, the two reviewers, the in-proc executor) carry one. Moved here
    verbatim from the old ``routes/env.py`` ``AgentSpec`` so the registry
    is the sole source; the inspector projects these fields into its page.
    """

    launchd_label: str
    #: Fallback display string when ``model_env`` isn't set in the agent's
    #: effective env — either a free-form description (e.g.
    #: ``job_claude_inproc``'s ``"(per parent meta.llm_tier)"``) or, for a
    #: row that always resolves through one fixed router tier, left ``""``
    #: in favor of ``tier_default`` below.
    model_default: str
    model_env: str
    #: The router :class:`~precis.utils.llm.router.Tier` this agent's model
    #: resolves through when unset in its effective env — the ``/env``
    #: inspector calls :func:`~precis.utils.llm.router.resolve_model` on it
    #: at render time (rather than baking a model id in here) so the page
    #: reflects a live ``app_settings`` override too, not just the compiled
    #: default. ``None`` ⇒ use ``model_default`` verbatim (a row with no
    #: single fixed tier, e.g. ``job_claude_inproc``).
    tier_default: Tier | None = None
    system_prompt_env: str = ""
    directive_prompt_env: str = ""
    mcp_config_env: str = "PRECIS_MCP_CONFIG"
    disallowed_tools: tuple[str, ...] = ()
    max_turns: int = 20
    timeout_s: int = 600
    env_keys: tuple[str, ...] = ()
    gating: tuple[tuple[str, str], ...] = ()  # (env_var, why)
    wrapper: str = ""


@dataclass(frozen=True, slots=True)
class ServiceSpec:
    """One declarative row per thing the factory runs.

    ``name`` is the stable key used everywhere else (the ``--only`` /
    ``_register`` / ``service_config.service`` token for passes, the
    ``meta.job_type`` for jobs). ``default_profiles`` feeds ``_register``'s
    (``cli/worker.py``) structural registration decision; ``enable_env`` is
    now (§L control cutover) consulted only by the deploy-time seed task —
    the live default a missing ``service_config`` row falls back to is
    ``name in profile_passes`` alone, no env read.  ``requires`` /
    ``uses_model`` / ``uses_external`` / ``cost_sources`` feed the capability
    scheduler + console (later slices). ``introspect`` is set only for the
    ``claude -p`` agents.
    """

    name: str
    label: str
    category: str
    kind: ServiceKind
    one_line: str = ""
    doc_skill: str = ""
    # ── gating (passes) ──────────────────────────────────────────────
    #: worker profiles that run this pass in the default rotation.
    default_profiles: frozenset[Profile] = field(default_factory=frozenset)
    #: True when wired as a ``RefPass`` closure / handler in cli/worker.py
    #: (so the totality test knows to demand a wiring site). Daemons,
    #: serving endpoints, compute services, and job-types are False.
    ref_pass: bool = False
    #: presence marks this a formerly dark-switched pass (always registers,
    #: no ``default_profiles`` needed — see ``_register``/``_should_register``
    #: in cli/worker.py). §L control cutover: the named ``PRECIS_*_ENABLED``
    #: var itself is retired as the LIVE gate — a ``service_config`` row is
    #: the only thing that turns the pass on now — but it's still the name
    #: the deploy-time seed task (``deploy/roles/precis_worker*``) mirrors
    #: into a row from today's plist flag state, and quest_loop_reconcile's
    #: registration-vs-gate-default alignment test still pins it.
    enable_env: str | None = None
    #: registers on every worker like an ``enable_env`` pass, with no env var
    #: naming it: the ``service_config`` priority is its one switch (0 or no
    #: row = off). For a dark pass whose flag no deploy seed ever mirrored.
    registers_dark: bool = False
    #: env vars that must ALL be set non-empty on this host for the pass to
    #: default ON when profile membership alone says yes (gr193672: under
    #: ``--profile all`` the union carries the ``_AGT``-only passes onto
    #: every host, and one with no gate defaulted ON on hosts that cannot
    #: run it — claude_inproc plan ticks hard-failed wherever the claude
    #: CLI / MCP config is absent). Consulted by ``_profile_default_on``
    #: (cli/worker.py) as the no-row baseline only — an explicit
    #: ``service_config`` row still overrides in either direction.
    capability_env: tuple[str, ...] = ()
    #: ``"cli"`` / ``"agent"`` marks a pass whose work can ONLY go through a
    #: claude lane (gr518089) — probed ONCE at worker start (``cli/worker.py``),
    #: logged once, then composed into the per-cycle ``_pass_gate`` as a HARD
    #: veto even over an explicit ``service_config`` row: a transport that can
    #: never work on this host is a host defect, not run control (distinct
    #: from ``capability_env``, which shapes only the no-row DEFAULT — a row
    #: still overrides that one). ``"cli"`` = the pass shells the ``claude``
    #: binary itself (claude_p/subprocess — can't containerize); ``"agent"``
    #: = a ``call_claude_agent`` user, served by the binary OR the verified
    #: container lane. ``--only`` stays the operator escape hatch (ungated,
    #: same as ``service_config``).
    needs_claude: str | None = None
    # ── capability + cost (feeds later slices) ──────────────────────
    requires: frozenset[str] = field(default_factory=frozenset)
    #: Host capabilities a job of this type needs on the host that runs it
    #: (td543917) — the same ``resource_slots`` vocabulary as ``requires``,
    #: but CHECK-ONLY: the claim gate (``executors._common.claim_executor_
    #: jobs``) skips the row on a host whose heartbeat does not advertise
    #: every token, so it waits ``STATUS:queued`` for a capable host, and
    #: nothing is reserved or counted. ``requires`` reserves a capacity-1
    #: slot until the job ends and claims anyway where the token is
    #: unadvertised — wrong for a multi-hour slice session that must never
    #: start on a host without the checkout. The sweeper's
    #: ``_alert_unschedulable_jobs`` pages when no live host advertises them all.
    placement: frozenset[str] = field(default_factory=frozenset)
    uses_model: bool = False
    uses_external: tuple[str, ...] = ()
    prompt_env: str | None = None
    cost_sources: tuple[str, ...] = ()
    #: the ``BatchResult.handler`` string this pass logs under in
    #: ``worker_logs`` when it differs from ``name`` (fetch → fetch_oa,
    #: chase → finding_chase, …). The ``/factory`` console reads
    #: last-success/last-failure by this. ``None`` → same as ``name``.
    log_name: str | None = None
    # ── the /env agent inspector (claude -p passes only) ────────────
    introspect: AgentIntrospect | None = None

    @property
    def log_handler(self) -> str:
        """The name this service's activity lands under in worker_logs."""
        return self.log_name or self.name


# ---------------------------------------------------------------------------
# The catalog. Discriminated by ``kind``; the pass rows are the ones
# ``cli/worker.py`` derives its gating from, so those must stay true.
# ---------------------------------------------------------------------------

_SYS = frozenset({"system"})
_AGT = frozenset({"agent"})

SERVICES: tuple[ServiceSpec, ...] = (
    # ── System-worker passes (every node) ───────────────────────────
    ServiceSpec(
        # §F cycle b cutover: the materializer (workers/materialize.py) →
        # embed_batch → job_inproc path is now the standing drain of the
        # embed queue — NOT `default_profiles`, so this registration is
        # for a manual `--only embed` run only (still useful for a
        # one-off local drain / the rollback story). EmbedHandler and its
        # machinery stay; embed_batch reuses them directly.
        name="embed",
        label="Embed (bge-m3)",
        category="discovery",
        kind=ServiceKind.PASS,
        log_name="embed:bge-m3",
        one_line="Fill chunk_embeddings for chunks that lack a vector "
        "(manual/rollback only on the legacy layout).",
        doc_skill="precis-overview",
    ),
    ServiceSpec(
        name="summarize",
        label="Summarize (rake-lemma)",
        category="discovery",
        kind=ServiceKind.PASS,
        default_profiles=_SYS,
        log_name="summarize:rake-lemma",
        one_line="Lexical RAKE keyword summary per chunk.",
        doc_skill="precis-overview",
    ),
    ServiceSpec(
        name="chunk_keywords",
        label="Chunk keywords (KeyBERT)",
        category="discovery",
        kind=ServiceKind.PASS,
        default_profiles=_SYS,
        ref_pass=True,
        one_line="Per-chunk KeyBERT keyword arrays (F20 discovery layer).",
        doc_skill="precis-search-help",
    ),
    ServiceSpec(
        # ``citation-bib-parse`` (git-only): parses each held paper's
        # bibliography (numeric-bracket entries) into `paper_bib_entries`
        # rows and matches each to a DOI (local `s2_neighbors` exact match,
        # else a Crossref bibliographic query) + `held_ref_id`. Default-ON
        # like `chunk_keywords`/`fetch` above — the `meta.bib_parse_version`
        # predicate converges (a claimed paper is stamped and never
        # re-claimed at the same version) so normal cadence drains the
        # backlog gradually; `--only bib_parse` is the fast-path burst.
        name="bib_parse",
        label="Bibliography parse + match",
        category="discovery",
        kind=ServiceKind.PASS,
        default_profiles=_SYS,
        ref_pass=True,
        uses_model=True,
        uses_external=("crossref",),
        cost_sources=("bib_parse",),
        one_line="Parse each paper's bibliography into paper_bib_entries, "
        "DOI-matched (local s2_neighbors, else Crossref).",
        doc_skill="precis-overview",
    ),
    ServiceSpec(
        # citation-taproot-resolve (shipped, git history): extracts inline
        # citation markers ([126], [129,130], <sup>-wrapped) from paper
        # body chunks into `chunk_citations`, keyed to the parsed
        # `paper_bib_entries` marker (false-positive guarded — only real
        # bib markers accepted). Default-ON like `bib_parse`; a
        # `BIBMARK:<version>` chunk tag converges the sweep so normal
        # cadence drains the backlog; `--only bib_mark` is the burst. Pure
        # regex — no model, no external call.
        name="bib_mark",
        label="Inline citation-marker extraction",
        category="discovery",
        kind=ServiceKind.PASS,
        default_profiles=_SYS,
        ref_pass=True,
        cost_sources=("bib_mark",),
        one_line="Extract inline [N] markers into chunk_citations "
        "(taproot.resolve_citation).",
        doc_skill="precis-citation-help",
    ),
    ServiceSpec(
        name="chase",
        label="Finding chase",
        category="discovery",
        kind=ServiceKind.PASS,
        default_profiles=_SYS,
        ref_pass=True,
        log_name="finding_chase",
        one_line="Resolve STATUS:tracing findings (LLM hooks opt-in).",
        doc_skill="precis-search-help",
    ),
    ServiceSpec(
        name="fetch",
        label="OA fetcher (Unpaywall)",
        category="acquisition",
        kind=ServiceKind.PASS,
        default_profiles=_SYS,
        ref_pass=True,
        log_name="fetch_oa",
        uses_external=("unpaywall",),
        one_line="Turn stub paper refs into landed OA PDFs.",
        doc_skill="precis-search-help",
    ),
    ServiceSpec(
        name="gp_fetch",
        label="Google Patents fallback",
        category="acquisition",
        kind=ServiceKind.PASS,
        default_profiles=_SYS,
        ref_pass=True,
        log_name="fetch_google_patents",
        uses_external=("google-patents",),
        one_line="Fall-back patent fetch (PRECIS_GP_FETCH host only).",
        doc_skill="precis-overview",
    ),
    ServiceSpec(
        name="tag_embeddings",
        label="Tag embeddings",
        category="discovery",
        kind=ServiceKind.PASS,
        default_profiles=_SYS,
        ref_pass=True,
        one_line="Embed tags so kind='tag' serves semantic discovery.",
        doc_skill="precis-overview",
    ),
    ServiceSpec(
        name="auto_check",
        label="Auto-check evaluators",
        category="jobs",
        kind=ServiceKind.PASS,
        default_profiles=_SYS,
        ref_pass=True,
        one_line="Drain the todo-tree wait-for-condition leaves.",
        doc_skill="precis-todo-tree-help",
    ),
    ServiceSpec(
        name="schedule",
        label="Recurring spawner",
        category="jobs",
        kind=ServiceKind.PASS,
        default_profiles=_SYS,
        ref_pass=True,
        one_line="Mint subtasks for due recurring Watches.",
        doc_skill="precis-recurring-help",
    ),
    ServiceSpec(
        # §15i/§A: the decentralized recurring-work trigger. Folds the
        # standalone launchd thin-timers (cron tick, watch poll, dream,
        # anki-sync) into the worker via a DB-lease conditional advance
        # (exactly-once, no designated node). LIVE on both profiles — the
        # agent profile must run it too, or a host-pinned cadence
        # (dream_agent, anki_sync — both on the agent host) never has an eligible
        # claimant.
        name="scheduler",
        label="Recurring trigger (decentralized)",
        category="jobs",
        kind=ServiceKind.PASS,
        default_profiles=_SYS | _AGT,
        ref_pass=True,
        one_line="Decentralized cadences: cron tick, watch poll, dream_agent, "
        "anki_sync (host-pinned to the agent host).",
        doc_skill="precis-recurring-help",
    ),
    ServiceSpec(
        name="nursery",
        label="Nursery (SQL health)",
        category="health",
        kind=ServiceKind.PASS,
        default_profiles=_SYS,
        ref_pass=True,
        one_line="Surface incoherence + worker-health as kind='alert'.",
        doc_skill="precis-nursery-help",
    ),
    ServiceSpec(
        # me691477 Layer 2. Fleet-singleton via the
        # `health_digest` scheduler cadence (workers/scheduler.py, hourly,
        # host-agnostic) — NOT `default_profiles`, mirroring `dream_agent`
        # below: a cadence-fired pass registers here only for a manual
        # `--only health_digest` run; the standing trigger is the cadence's
        # lease claim, so it does not also run every idle cycle on every
        # system-profile host (that would need its own duplicate throttle,
        # which §A's lease machinery already is).
        name="health_digest",
        label="Health digest (§D liveness net)",
        category="health",
        kind=ServiceKind.PASS,
        ref_pass=True,
        one_line="Periodic outcome-based liveness digest — Layer-1 curated "
        "checks + cadence staleness + Layer-2 registry coherence, pushed "
        "daily/on-degradation; pure template, no LLM.",
        doc_skill="precis-health-digest-help",
    ),
    ServiceSpec(
        # §F cycle a (me695459 §F). Fleet-
        # singleton via the `materialize` scheduler cadence (workers/
        # scheduler.py, 300s) — same shape as `health_digest` just above:
        # NOT `default_profiles`, so this registration is for a manual
        # `--only materialize` run only; the standing trigger is the
        # cadence's lease claim. ON by default; stands down for core memory —
        # see workers/materialize.py's module docstring.
        name="materialize",
        label="Demand materializer (§F)",
        category="jobs",
        kind=ServiceKind.PASS,
        ref_pass=True,
        one_line="Mints bounded embed_batch jobs above the backlog "
        "high-water mark; on by default, stands down for core memory.",
        doc_skill="precis-job-help",
    ),
    ServiceSpec(
        # §A: the collection+upsert core moved to workers/heartbeat.py so it
        # can run as a per-host pass too, not just the manual/timer-fired
        # `precis heartbeat` CLI. Deliberately NOT on scheduler_leases —
        # heartbeat is the liveness signal that lease/claim machinery is
        # judged by. In-process self-throttled (PRECIS_HEARTBEAT_INTERVAL_
        # SECONDS, default 60s); a double-fire against the still-live
        # launchd/systemd timer (retired only in §L) is a harmless upsert.
        name="heartbeat",
        label="Heartbeat (load + temp)",
        category="health",
        kind=ServiceKind.PASS,
        default_profiles=_SYS,
        ref_pass=True,
        one_line="Per-host liveness UPSERT (host_heartbeat); self-throttled, "
        "timers pending §L.",
        doc_skill="precis-overview",
    ),
    ServiceSpec(
        # Vocabulary-compaction Stage D: registry name (legacy: `dispatch`)
        # renamed to `minter` — `mint kind='job' children` is what it does;
        # `log_name` keeps the `worker_logs`/`ref_events` identity the
        # still-named `workers/dispatch.py` module writes under (matches
        # the `fetch`→`fetch_oa` divergence pattern above).
        name="minter",
        label="Minter (mint jobs)",
        category="jobs",
        kind=ServiceKind.PASS,
        default_profiles=_SYS,
        ref_pass=True,
        log_name="dispatch",
        # On a copied database (todos on core, jobs on job.run) the pass
        # mints only zero-LLM ticks (job_inproc / ssh_node / devin_api, no
        # llm_tier) and names every other class refused; a mixed layout pair
        # stands down. Plan dispatch walks plan subtrees only, so it does not
        # replace this pass. See workers/dispatch.py "todos on core".
        one_line=(
            "Mint kind='job' children under executor-bearing todos "
            "(on core: zero-LLM ticks only, other classes refused)."
        ),
        doc_skill="precis-minter-help",
    ),
    ServiceSpec(
        name="sweeper",
        label="Sweeper (stuck jobs)",
        category="jobs",
        kind=ServiceKind.PASS,
        default_profiles=_SYS,
        ref_pass=True,
        one_line="Fail claim-orphaned running jobs so cascades unblock.",
        doc_skill="precis-job-help",
    ),
    ServiceSpec(
        name="job_coordinator",
        label="Job coordinator",
        category="jobs",
        kind=ServiceKind.PASS,
        default_profiles=_SYS,
        ref_pass=True,
        one_line="Drain long-running coordinator jobs one slice per pass.",
        doc_skill="precis-job-help",
    ),
    ServiceSpec(
        name="wake_runner",
        label="Wake runner",
        category="jobs",
        kind=ServiceKind.PASS,
        default_profiles=_SYS,
        ref_pass=True,
        one_line="Re-queue paused coordinator jobs whose wake fired.",
        doc_skill="precis-job-help",
    ),
    ServiceSpec(
        name="job_ssh_node",
        label="SSH-node executor",
        category="compute",
        kind=ServiceKind.PASS,
        default_profiles=_SYS,
        ref_pass=True,
        one_line="Drain jobs that shell out to a remote node.",
        doc_skill="precis-job-help",
    ),
    ServiceSpec(
        # §F cycle a: the generic in-proc lane for a BOUNDED job_type
        # (embed_batch is the first) that also needs slot reservation
        # (respect_reserve=True) — see workers/executors/job_inproc.py.
        name="job_inproc",
        label="In-process job executor (bounded, generic)",
        category="jobs",
        kind=ServiceKind.PASS,
        default_profiles=_SYS,
        ref_pass=True,
        one_line="Drain bounded in-proc job_types one-per-tick "
        "(embed_batch is the first).",
        doc_skill="precis-job-help",
    ),
    ServiceSpec(
        name="clusterize",
        label="Cluster maps (SOM)",
        category="discovery",
        kind=ServiceKind.PASS,
        default_profiles=_SYS,
        ref_pass=True,
        one_line="Hierarchical SOM cluster maps for /clusters (daily).",
        doc_skill="precis-overview",
    ),
    ServiceSpec(
        name="corpus_reconcile",
        label="Corpus presence ledger",
        category="acquisition",
        kind=ServiceKind.PASS,
        default_profiles=_SYS,
        ref_pass=True,
        one_line="Per-host pdf_locations ledger for held-but-missing ▲.",
        doc_skill="precis-overview",
    ),
    ServiceSpec(
        name="paper_reconcile",
        label="Paper dedup + hygiene",
        category="acquisition",
        kind=ServiceKind.PASS,
        default_profiles=_SYS,
        ref_pass=True,
        one_line="Fold duplicate paper refs + deterministic hygiene heals.",
        doc_skill="precis-overview",
    ),
    ServiceSpec(
        name="memory_retirement",
        label="Retired memory references",
        category="discovery",
        kind=ServiceKind.PASS,
        default_profiles=_SYS,
        ref_pass=True,
        one_line="File memory rewrite todos for retired handles.",
        doc_skill="precis-gardener-memory-help",
    ),
    ServiceSpec(
        name="survey_requeue",
        label="survey_extract requeue",
        category="acquisition",
        kind=ServiceKind.PASS,
        default_profiles=_SYS,
        ref_pass=True,
        one_line="Re-queue survey_extract on papers whose body was replaced.",
        doc_skill="precis-overview",
    ),
    ServiceSpec(
        name="openalex_enrich",
        label="OpenAlex abstract/metadata enrich",
        category="acquisition",
        kind=ServiceKind.PASS,
        default_profiles=_SYS,
        ref_pass=True,
        uses_external=("openalex",),
        one_line="Fill missing top-level abstracts + OpenAlex metadata on a "
        "cadence (self-healing).",
        doc_skill="precis-overview",
    ),
    ServiceSpec(
        # docs/backlog/paper-metadata-enrichment-pass.md: one Crossref
        # (+conditional OpenAlex) fetch per paper backfills authors
        # (structured given/family + junk flush), entry_type/journal/
        # issn, extra ref_identifiers, retraction status, and per-author
        # ORCID links. Same shape as openalex_enrich just above.
        name="paper_meta_enrich",
        label="Paper metadata enrichment (authors/entry_type/retraction)",
        category="acquisition",
        kind=ServiceKind.PASS,
        default_profiles=_SYS,
        ref_pass=True,
        uses_external=("crossref", "openalex"),
        one_line="Re-resolve authors/entry_type/journal/idents/retraction "
        "status from Crossref (+OpenAlex) on a cadence.",
        doc_skill="precis-overview",
    ),
    ServiceSpec(
        # precis.utils.authors module docstring: the background ORCID
        # identity tier. Fetches unvisited kind='orcid' stub nodes (minted
        # by paper_meta_enrich's per-author ORCID hits), stores the full
        # record via the same path OrcidHandler.get() uses, links held
        # works, and cross-checks each authored edge's paper DOI against
        # the record's works — verifying (or flushing names into) the
        # matching paper_authors row. Same shape as openalex_enrich just
        # above; cadence via PRECIS_ORCID_ENRICH_REFRESH_HOURS (default 1).
        name="orcid_enrich",
        label="ORCID identity enrich",
        category="acquisition",
        kind=ServiceKind.PASS,
        default_profiles=_SYS,
        ref_pass=True,
        uses_external=("orcid",),
        one_line="Fetch unvisited ORCID author stubs + cross-check their "
        "authored papers against paper_authors on a cadence.",
        doc_skill="precis-overview",
    ),
    ServiceSpec(
        # Stub-ranking pipeline (docs/backlog): S2-enrich + embed + anchor-
        # similarity re-rank paper stubs (title/abstract only, no PDF yet) so
        # `fetch_oa`'s claim query and the stub-backlog surfaces float the
        # relevant ones instead of draining newest-first. Same shape as
        # `fetch`/`openalex_enrich` just above — system profile, no
        # `enable_env` (§L control cutover: a `service_config` row is the
        # live gate; no named flag to seed on deploy — see workers/
        # stub_rank.py's module docstring for the three-step pass).
        name="stub_rank",
        label="Stub rank (S2-enrich + embed + prioritize)",
        category="acquisition",
        kind=ServiceKind.PASS,
        default_profiles=_SYS,
        ref_pass=True,
        uses_external=("s2",),
        one_line="S2-enrich + embed + anchor-similarity re-rank paper "
        "stubs so acquisition chases the relevant ones first.",
        doc_skill="precis-overview",
    ),
    # ── Agent-worker passes (agent host / OAuth) ──────────────────────
    ServiceSpec(
        # gr192752: cadence-fired via the `structural` scheduler lease
        # (workers/scheduler.py) — NOT `default_profiles`, mirroring
        # `health_digest`/`dream_agent`: registering into every rotation
        # would need its own duplicate throttle, which §A's lease
        # machinery already is. The lease is fleet-wide and the dark switch
        # is live on TWO hosts (gateway + inference), so one host's
        # wedged rotation (chase monopolizing the strictly-serial
        # `--profile all` loop) can no longer starve this reviewer — the
        # other eligible host's scheduler pass wins the fire.
        name="structural",
        label="Structural reviewer",
        category="review",
        kind=ServiceKind.PASS,
        ref_pass=True,
        needs_claude="agent",
        uses_model=True,
        uses_external=("anthropic",),
        cost_sources=("structural",),
        one_line="Opus 6h-dedup review of tree shape (drift, contradictions) "
        "— `structural` scheduler cadence (gr192752), not a profile default.",
        doc_skill="precis-todo-tree-help",
        introspect=AgentIntrospect(
            launchd_label="com.precis.worker",
            model_default="",
            tier_default=Tier.BIG,
            model_env="PRECIS_STRUCTURAL_MODEL",
            disallowed_tools=("WebFetch", "WebSearch"),
            max_turns=30,
            timeout_s=900,
            env_keys=(
                "PRECIS_STRUCTURAL_REVIEW",
                "PRECIS_STRUCTURAL_MODEL",
                "PRECIS_MCP_CONFIG",
                "PRECIS_DATABASE_URL",
                "PRECIS_DAILY_COST_CEILING",
            ),
            gating=(
                ("PRECIS_STRUCTURAL_REVIEW", "must be '1' to run"),
                ("PRECIS_DATABASE_URL", "runtime can't load without it"),
            ),
        ),
    ),
    ServiceSpec(
        # gr192752: same shape as `structural` just above — cadence-fired
        # via the `deep_review` scheduler lease, not `default_profiles`.
        # See that comment for the full rationale (cross-host failover is
        # the fix, not an in-band reorder of the rotation).
        name="deep_review",
        label="Deep review",
        category="review",
        kind=ServiceKind.PASS,
        ref_pass=True,
        needs_claude="agent",
        uses_model=True,
        uses_external=("anthropic",),
        cost_sources=("deep_review",),
        one_line="Opus weekly Allen-style archive / prune / rebalance review "
        "— `deep_review` scheduler cadence (gr192752), not a profile default.",
        doc_skill="precis-todo-tree-help",
        introspect=AgentIntrospect(
            launchd_label="com.precis.worker",
            model_default="",
            tier_default=Tier.BIG,
            model_env="PRECIS_DEEP_REVIEW_MODEL",
            disallowed_tools=("WebFetch", "WebSearch"),
            max_turns=60,
            timeout_s=1800,
            env_keys=(
                "PRECIS_DEEP_REVIEW",
                "PRECIS_DEEP_REVIEW_MODEL",
                "PRECIS_MCP_CONFIG",
                "PRECIS_DATABASE_URL",
                "PRECIS_DAILY_COST_CEILING",
            ),
            gating=(
                ("PRECIS_DEEP_REVIEW", "must be '1' to run"),
                ("PRECIS_DATABASE_URL", "runtime can't load without it"),
            ),
        ),
    ),
    ServiceSpec(
        name="job_claude_inproc",
        label="Claude in-process executor",
        category="jobs",
        kind=ServiceKind.PASS,
        default_profiles=_AGT,
        capability_env=("PRECIS_MCP_CONFIG",),
        needs_claude="agent",
        ref_pass=True,
        uses_model=True,
        uses_external=("anthropic",),
        one_line="Drain claude_inproc jobs (plan_tick / fix_gripe / casts).",
        doc_skill="precis-fix-gripe-help",
        introspect=AgentIntrospect(
            launchd_label="com.precis.worker",
            model_default="(per parent meta.llm_tier)",
            model_env="PRECIS_JOB_CLAUDE_MODEL",
            disallowed_tools=("WebFetch", "WebSearch"),
            max_turns=20,
            timeout_s=900,
            env_keys=(
                "PRECIS_MCP_CONFIG",
                "PRECIS_DATABASE_URL",
                "PRECIS_DAILY_COST_CEILING",
                "PRECIS_FIX_REPO_DIR",
                "PRECIS_FIX_WORK_DIR",
            ),
            gating=(("PRECIS_MCP_CONFIG", "MCP config the in-proc claude reads"),),
        ),
    ),
    ServiceSpec(
        name="quota_check",
        label="Quota check (OAuth)",
        category="health",
        kind=ServiceKind.PASS,
        default_profiles=_AGT,
        # PRECIS_MCP_CONFIG is a proxy: the real dependency is the claude
        # CLI + OAuth creds, but 20b deploys that whole agent env bundle
        # only to the gateway group, so its presence IS the deploy-
        # controlled "claude-capable host" marker.
        capability_env=("PRECIS_MCP_CONFIG",),
        # `claude -p` subprocess (claude_quota) — can't containerize.
        needs_claude="cli",
        ref_pass=True,
        uses_external=("anthropic",),
        one_line="Refresh the Claude OAuth utilisation snapshot; page on 401.",
        doc_skill="precis-nursery-help",
    ),
    ServiceSpec(
        name="disk_check",
        label="Disk-space watch",
        category="health",
        kind=ServiceKind.PASS,
        default_profiles=_SYS,
        ref_pass=True,
        one_line="Raise an alert before a node's disk fills (gripe 191008).",
        doc_skill="precis-nursery-help",
    ),
    # ── Autonomous / cron / default-off passes (no default profile) ──
    ServiceSpec(
        name="quest_loop_reconcile",
        label="Quest loop reconciler",
        category="jobs",
        kind=ServiceKind.PASS,
        ref_pass=True,
        uses_model=True,
        # The pass registers via a direct `quest_loop_enabled()` env check
        # (cli/worker.py), but the per-cycle `pass_gate` derives its default from
        # this spec's `enable_env`. Without it the two gates DISAGREE: the pass
        # registers yet is skipped every cycle (default_on=False), which is
        # exactly how it silently went dark when `e69c2b06` switched the gate
        # default from blanket-true to `_env_profile_default_on`. Keep this in
        # lockstep with the registration env var.
        enable_env="PRECIS_QUEST_LOOP_ENABLED",
        one_line=(
            "Ensures each active quest has one live quest_tick coordinator "
            "loop, re-arming a rested one (agent profile, dark switch)."
        ),
        doc_skill="precis-quest-help",
    ),
    ServiceSpec(
        name="job_claude_docker",
        label="Sandbox executor",
        category="jobs",
        kind=ServiceKind.PASS,
        ref_pass=True,
        enable_env="PRECIS_SANDBOX_ENABLED",
        requires=frozenset({"podman"}),
        one_line="Drain sandbox_run jobs in a cgroup-capped container.",
        doc_skill="precis-job-help",
    ),
    ServiceSpec(
        # gr543831: the Devin job executor (workers/executors/devin_api.py)
        # — hands a devin_task job to a cloud Devin session via the
        # official API v3 (mint, poll, collect; never a router rung).
        # Same dark-by-default shape as job_claude_docker above:
        # `enable_env` makes it a dark-switched service with NO
        # `default_profiles`, so it registers structurally and is gated
        # off every cycle until an operator lights a service_config row
        # (`precis service prio '*' job_devin_api 1`) or runs
        # `--only job_devin_api`. Needs DEVIN_API_TOKEN + an org id
        # (`PRECIS_DEVIN_ORG_ID` env or the devin.org_id setting).
        name="job_devin_api",
        label="Devin API executor",
        category="jobs",
        kind=ServiceKind.PASS,
        ref_pass=True,
        enable_env="PRECIS_DEVIN_EXEC_ENABLED",
        uses_external=("devin",),
        one_line="Drain devin_task jobs via Devin API v3 sessions; dark "
        "until service_config lights it.",
        doc_skill="precis-job-help",
    ),
    ServiceSpec(
        # §F cycle a: the first `requires`-carrying job_type (not a pass/
        # compute-lane row) — `effective_requires` derives {'embedder': 1}
        # from THIS row's `requires`, matching struct_relax/fold's
        # gpu-derivation shape. `kind=ServiceKind.JOB` (a job_type drained
        # by an executor pass), not PASS/COMPUTE: `job_inproc` is the
        # executor pass that drains it, registered separately above.
        name="embed_batch",
        label="Embed batch (job)",
        category="jobs",
        kind=ServiceKind.JOB,
        requires=frozenset({"embedder"}),
        one_line="Bounded work order draining the derived embed queue "
        " — minted by the default-ON materialize cadence on the legacy layout.",
        doc_skill="precis-job-help",
    ),
    ServiceSpec(
        # docs/backlog/small-llm-derived-drain-band.md: the SMALL-tier sibling of
        # embed_batch — a bounded work order draining a derived LLM queue
        # (summarize/classify) as a minted job. `requires=frozenset()`
        # DELIBERATELY (unlike embed_batch's {'embedder'}): concurrency is capped
        # at the ROUTER's local-serving slot per call, so reserving an executor
        # slot here would double-count. Agent-host-pinned via params.target_node;
        # llm_summarize rides its local-first llm.op.llm_summarize chain (cloud
        # rung is slot-overflow only). Minted by the materialize SMALL bands.
        name="derived_drain",
        label="Derived drain (SMALL LLM job)",
        category="jobs",
        kind=ServiceKind.JOB,
        uses_model=True,
        cost_sources=("llm_summarize", "classify"),
        one_line="Bounded work order draining a SMALL-tier derived LLM queue "
        "(summarize/classify) — agent-host-pinned, router-capped.",
        doc_skill="precis-job-help",
    ),
    ServiceSpec(
        # Fetch + ingest + link one LCSC part's datasheet; minted by
        # put(kind='pcb') for each C-number a board uses that has none.
        # job_inproc, bounded: one <=50 MB fetch + one ingest.
        name="datasheet_pull",
        label="Datasheet pull (job)",
        category="jobs",
        kind=ServiceKind.JOB,
        one_line="Fetch, ingest and link the datasheet of a part a pcb "
        'design uses — minted by create {"path": "pcb/put"}.',
        doc_skill="precis-pcb-help",
    ),
    ServiceSpec(
        # Extract a part's datasheet facts (pin table, required externals,
        # conditional tables) into refs.meta.datasheet_facts — one BIG-tier
        # routed call; enqueued at pcb put time next to datasheet_pull
        # (precis.vendor.datasheets.enqueue_facts — a facts job ahead of its
        # pull parks until the pull lands), at put(kind='datasheet') time
        # (enqueue_facts_one, parented on the part), or ad-hoc via
        # put(kind='job', job_type='datasheet_facts', parent_id=<pcb>).
        name="datasheet_facts",
        label="Datasheet facts (job)",
        category="jobs",
        kind=ServiceKind.JOB,
        uses_model=True,
        cost_sources=("datasheet-facts",),
        one_line="One BIG-tier read of a part's datasheet into its fact "
        "block — queued with the pull at pcb or datasheet put time.",
        doc_skill="precis-datasheet-help",
    ),
    ServiceSpec(
        # Fetch an agent-supplied PDF URL into the watch inbox for a paper
        # stub; minted by put(kind='paper', args={'pdf_url': ...}).
        name="paper_pull",
        label="Paper pull (job)",
        category="jobs",
        kind=ServiceKind.JOB,
        one_line="Fetch an agent-supplied PDF URL into the inbox for a "
        'body-less paper stub - minted by create {"path": "paper/put", "pdf_url": "<pdf_url>"}.',
        doc_skill="precis-paper-help",
    ),
    ServiceSpec(
        # gr531240: the enqueued half of
        # put(kind='youtube', args={'op':'fetch_many','ids':[...]}) — a
        # serialised paced fetch through the youtube cache path so an
        # N-video list never fans out N parallel gets against the shared
        # host:www.youtube.com limiter row. job_inproc, no `requires`:
        # plain outbound HTTP, no counted slot.
        name="youtube_bulk",
        label="YouTube bulk fetch (job)",
        category="jobs",
        kind=ServiceKind.JOB,
        uses_external=("youtube",),
        one_line="Serialised transcript fetch for a list of video ids — "
        'minted by create {"path": "youtube/put", "op": "fetch_many"}.',
        doc_skill="precis-youtube-help",
    ),
    ServiceSpec(
        # me693370 "Next slice": the survey/
        # review numeric-extraction pass — a local reader walks a paper's
        # chunks proposing anchored measure runs, then a spawned
        # measure_accept child samples the batch. put(kind='job',
        # job_type='survey_extract', params={'paper': ...}).
        name="survey_extract",
        label="Survey extract (job)",
        category="jobs",
        kind=ServiceKind.JOB,
        uses_model=True,
        cost_sources=("survey_extract",),
        one_line="Local-model extraction of anchored measure rows over a "
        "survey paper's chunks, then a spawned sampling-acceptance child.",
        doc_skill="precis-measure-help",
    ),
    ServiceSpec(
        # The acceptance half — stratified sample of the batch's output
        # rows, frontier verdicts, Wilson rule at a 5% bar. Standalone
        # too (re-accept a batch without re-extracting).
        name="measure_accept",
        label="Measure accept (job)",
        category="jobs",
        kind=ServiceKind.JOB,
        uses_model=True,
        cost_sources=("measure_accept",),
        one_line="Frontier-model sampling review of an extraction batch, "
        "Wilson-interval verdict on the batch.",
        doc_skill="precis-measure-help",
    ),
    ServiceSpec(
        name="llm_summarize",
        label="LLM summarize (llm-v1)",
        category="discovery",
        kind=ServiceKind.PASS,
        ref_pass=True,
        enable_env="PRECIS_SUMMARIZE_LLM",
        uses_model=True,
        cost_sources=("llm_summarize",),
        one_line="Model-authored 2-part chunk summaries (deliberate trickle).",
        doc_skill="precis-overview",
    ),
    ServiceSpec(
        name="classify",
        label="Chunk classifier cascade",
        category="discovery",
        kind=ServiceKind.PASS,
        ref_pass=True,
        enable_env="PRECIS_CLASSIFY_ENABLED",
        uses_model=True,
        cost_sources=("classify",),
        one_line="ROLE3 chunk-tag cascade (junk-gate → role3).",
        doc_skill="precis-overview",
    ),
    ServiceSpec(
        # gr497688 S1: LLM narrative `card_description` chunks for
        # structure refs (S2/S3 extend to cad/pcb/figure). Default-ON is
        # cheap: the claim is watermarked to cards minted after the
        # `card_description` chunk_kinds row landed, so it covers only
        # new/edited refs — the existing corpus is S4's Devin-agent
        # backfill, never swept at Sonnet cost. BIG tier per Reto's
        # ruling. See workers/card_describe.py.
        name="card_describe",
        label="Card descriptions (LLM)",
        category="discovery",
        kind=ServiceKind.PASS,
        default_profiles=_SYS,
        # gr518089's named symptom. card_describe dispatches through the
        # router's BIG chain (DispatchClient, Tier.BIG), which is claude-only
        # today, so a host with no claude binary has no usable rung.
        # TODO: if a non-claude rung is ever added to that chain, gate on
        # whether the chain has a usable rung on this host instead of the
        # binary. A service_config prio row does NOT override this veto: a
        # host without the binary fails at exec anyway; only --only escapes.
        needs_claude="cli",
        ref_pass=True,
        uses_model=True,
        cost_sources=("card_describe",),
        one_line="Generated narrative card_description per non-text ref (gr497688).",
        doc_skill="precis-overview",
    ),
    ServiceSpec(
        # gripe 196447 Layer 2: corpus remediation for bibliography chunks
        # mis-typed `chunk_kind='paragraph'` (marker/PDF-OCR ingest) — retypes
        # the content-detected ones to `references` in place and deletes their
        # stale chunk_embeddings/chunk_summaries so they drop out of semantic
        # search. MUTATES existing corpus, so DEFAULT-OFF (no `default_profiles`,
        # `enable_env` gate) — never auto-runs on deploy; invoke via
        # `--only bib_retag`. Converges on `meta.bib_retag_version`. No LLM, no
        # external call — pure regex detection (shared with `bib_parse`).
        name="bib_retag",
        label="Bibliography retag (Layer-2 remediation)",
        category="discovery",
        kind=ServiceKind.PASS,
        ref_pass=True,
        enable_env="PRECIS_BIB_RETAG_ENABLED",
        cost_sources=("bib_retag",),
        one_line="Retype mis-typed 'paragraph' bibliography chunks to "
        "'references' + drop their embeddings (gripe 196447, manual).",
        doc_skill="precis-overview",
    ),
    ServiceSpec(
        name="inbound_chase",
        label="Inbound citation chase",
        category="discovery",
        kind=ServiceKind.PASS,
        ref_pass=True,
        default_profiles=_SYS,
        enable_env="PRECIS_INBOUND_CHASE_ENABLED",
        uses_model=True,
        uses_external=("s2",),
        cost_sources=("inbound_chase",),
        one_line=(
            "Exhaustive one-hop inbound citer sweep + chunk-level cites "
            "verdicts for activated papers (citation-chunk-grounding)."
        ),
        doc_skill="precis-search-help",
    ),
    ServiceSpec(
        # citation-resolution-skill (gr513768 slices 1-2): mints
        # chunk→paper `cites` links from a citing paper's inline
        # markers — numeric via `chunk_citations` + `held_ref_id`,
        # author-year matched in memory. DARK by design: claims only
        # `CITERES:pending` papers (the first-`get` trigger is a later
        # slice) and registers behind `enable_env`, so a service_config
        # row (or `--only cite_resolve`) is the only door. Converges on
        # a `CITERES:<version>` chunk tag. The mint layers are pure
        # regex — no LLM — but slice 4's OpenAlex hop calls the shared
        # limiter, and slice 6's passage layer (`cite_resolve:passage`,
        # PRECIS_CITE_RESOLVE_PASSAGE_ENABLED, off by default) spends a
        # routed call per ref-level link.
        name="cite_resolve",
        label="Chunk→paper cites links",
        category="discovery",
        kind=ServiceKind.PASS,
        ref_pass=True,
        enable_env="PRECIS_CITE_RESOLVE_ENABLED",
        uses_model=True,
        uses_external=("openalex",),
        cost_sources=("cite_resolve",),
        one_line="Mint chunk→paper cites links from inline markers "
        "(access-marked papers only).",
        doc_skill="precis-cite-resolve-help",
    ),
    ServiceSpec(
        name="hub_refine",
        label="Taproot hub refine",
        category="discovery",
        kind=ServiceKind.PASS,
        ref_pass=True,
        enable_env="PRECIS_TAPROOT_REFINE_ENABLED",
        uses_model=True,
        cost_sources=("hub_refine",),
        one_line=(
            "Periodic, converging enrichment of existing taproot claim "
            "hubs with corpus corroborators."
        ),
        doc_skill="precis-taproot-help",
    ),
    ServiceSpec(
        # precis.workers.hub_tagline: claim-and-lease backfill of a 3-6
        # word human handle (`refs.meta.tagline`) on live taproot claim
        # hubs missing one -- one SMALL-tier call per hub, code-validated
        # before write. DB-only presentation metadata, never identity (the
        # freeze ladder doesn't apply). Same shape as hub_refine just
        # above: dark by default (§L: `service prio` controls it, no live
        # PRECIS_HUB_TAGLINE_ENABLED read) / --only hub_tagline.
        name="hub_tagline",
        label="Taproot hub tagline",
        category="discovery",
        kind=ServiceKind.PASS,
        ref_pass=True,
        enable_env="PRECIS_HUB_TAGLINE_ENABLED",
        uses_model=True,
        cost_sources=("hub_tagline",),
        one_line=(
            "Backfill a pithy 3-6 word tagline on claim hubs missing one "
            "(refs.meta['tagline'])."
        ),
        doc_skill="precis-taproot-help",
    ),
    ServiceSpec(
        # precis.workers.conflict_search (claim-conflict-search slice 1):
        # negated-paraphrase ANN sweep hunting each claim hub's opposition
        # in the corpus, paper_rank-budgeted verify with a small-voice
        # floor, disputes edges filed on confirmed contradicts verdicts,
        # coverage tracked in meta.conflict_search. Same shape as
        # hub_refine/hub_tagline just above: dark by default (§L: `service
        # prio` controls it, no live PRECIS_CONFLICT_SEARCH_ENABLED read).
        name="conflict_search",
        label="Claim conflict search",
        category="discovery",
        kind=ServiceKind.PASS,
        ref_pass=True,
        enable_env="PRECIS_CONFLICT_SEARCH_ENABLED",
        uses_model=True,
        # Blocking LLM calls: ``uses_external`` puts the pass under the
        # worker loop's PRECIS_REF_PASS_DEADLINE_S bound (gr493236).
        uses_external=("anthropic",),
        cost_sources=("conflict_search",),
        one_line=(
            "Negated-paraphrase ANN sweep — every claim hub hunts opposing "
            "corpus passages, paper_rank-budgeted verify, disputes filed, "
            "meta.conflict_search coverage ledger."
        ),
        doc_skill="precis-taproot-help",
    ),
    ServiceSpec(
        name="chase_trigger",
        label="Taproot chase trigger",
        category="discovery",
        kind=ServiceKind.PASS,
        ref_pass=True,
        enable_env="PRECIS_TAPROOT_CHASE_TRIGGER_ENABLED",
        cost_sources=("chase_trigger",),
        one_line=(
            "Marks a claim hub TAPROOT_DUE when a freshly-embedded near "
            "paper chunk lands, so hub_refine refreshes it promptly "
            "instead of waiting out the backstop."
        ),
        doc_skill="precis-taproot-help",
    ),
    ServiceSpec(
        # precis.workers.inbound_ground (taproot-inbound-grounding part b):
        # a freshly embedded paper is ANN-matched against the claim-hub
        # index, each near pair verified through the shared chase verifier
        # and attached as a certified evidence (or disputes) edge -- support
        # found with no citation path. Top-k hubs and a per-paper verifier
        # cap bound the spend. Same shape as the taproot services above:
        # dark by default (§L: `service prio` controls it) / --only
        # inbound_ground.
        name="inbound_ground",
        label="Inbound claim grounding",
        category="discovery",
        kind=ServiceKind.PASS,
        ref_pass=True,
        enable_env="PRECIS_INBOUND_GROUND_ENABLED",
        uses_model=True,
        cost_sources=("inbound_ground",),
        one_line=(
            "Newly ingested papers ANN-match claim hubs; each near pair is "
            "LLM-verified and attached as certified evidence (no citation "
            "path needed)."
        ),
        doc_skill="precis-taproot-help",
    ),
    ServiceSpec(
        name="inbound_ground_backfill",
        label="Inbound claim grounding backfill",
        category="discovery",
        kind=ServiceKind.PASS,
        ref_pass=True,
        enable_env="PRECIS_INBOUND_GROUND_BACKFILL_ENABLED",
        uses_model=True,
        one_line="Verify older papers against live claims on demand, resuming by pair.",
        doc_skill="precis-taproot-help",
    ),
    ServiceSpec(
        # S9 (td568212): past the ship-dark period — defaults on
        # everywhere now (default_profiles), same as the other _SYS
        # passes; a service_config row still overrides either way.
        # ``enable_env`` stays only as the deploy-time seed task's
        # legacy mirror (see registry.ServiceSpec's own docstring).
        name="llm_reconcile",
        label="LLM catalog reconcile",
        category="review",
        kind=ServiceKind.PASS,
        default_profiles=_SYS,
        ref_pass=True,
        enable_env="PRECIS_LLM_RECONCILE_ENABLED",
        uses_external=("openrouter", "devin"),
        one_line="Keep llm-catalog cards true vs OpenRouter; flag proxy "
        "drift; refresh the devin account's entitlement.",
        doc_skill="precis-llm-help",
    ),
    ServiceSpec(
        # S9 (td568212): the discovery+qualification path Groq/Cerebras/
        # OpenRouter free models enter through. Ships dark (`service
        # prio` / --only offer_discovery); the one Perplexity call is
        # throttled to 3 days but the qualification advances run every
        # cycle so an approved lead isn't stuck waiting on the next window.
        name="offer_discovery",
        label="Model offer discovery",
        category="discovery",
        kind=ServiceKind.PASS,
        ref_pass=True,
        enable_env="PRECIS_OFFER_DISCOVERY_ENABLED",
        uses_external=("perplexity",),
        one_line="Every 3 days: one Perplexity call surfaces a free-tier "
        "model lead; dark-seed + eval + ask before enabling it.",
        doc_skill="precis-llm-help",
    ),
    ServiceSpec(
        name="paper_glossary",
        label="Paper glossary",
        category="discovery",
        kind=ServiceKind.PASS,
        ref_pass=True,
        enable_env="PRECIS_PAPER_GLOSSARY_ENABLED",
        uses_model=True,
        cost_sources=("paper_glossary",),
        one_line="Per-paper inferred glossary as a card_glossary chunk.",
        doc_skill="precis-overview",
    ),
    ServiceSpec(
        # precis.workers.gen_abstract (gr635825): a LABELLED generated
        # abstract (card_gen_abstract chunk) for papers with no publisher
        # abstract, built from the body prose only. Default-OFF
        # (`service prio` / --only gen_abstract / enable env); the
        # publisher abstract always wins when one is later filled.
        name="gen_abstract",
        label="Generated abstract (no-abstract papers)",
        category="discovery",
        kind=ServiceKind.PASS,
        ref_pass=True,
        enable_env="PRECIS_GEN_ABSTRACT_ENABLED",
        uses_model=True,
        cost_sources=("gen_abstract",),
        one_line="Labelled generated card_gen_abstract per paper with no abstract.",
        doc_skill="precis-overview",
    ),
    ServiceSpec(
        name="paper_rank",
        label="Paper reading-priority rank",
        category="discovery",
        kind=ServiceKind.PASS,
        ref_pass=True,
        enable_env="PRECIS_PAPER_RANK",
        cost_sources=("paper_rank",),
        one_line="Deterministic five-signal reading-priority score "
        "(feynman PaperRank port) written to refs.meta['paper_rank'].",
        doc_skill="precis-overview",
    ),
    ServiceSpec(
        name="classify_topics",
        label="Topic-dossier classifier cascade",
        category="discovery",
        kind=ServiceKind.PASS,
        ref_pass=True,
        enable_env="PRECIS_CLASSIFY_TOPICS_ENABLED",
        uses_model=True,
        cost_sources=("classify_topics",),
        one_line="Paper→topic-dossier cascade, multi-label `topic:` tags.",
        doc_skill="precis-overview",
    ),
    ServiceSpec(
        name="axis",
        label="Axis classifier (generic)",
        category="discovery",
        kind=ServiceKind.PASS,
        ref_pass=True,
        enable_env="PRECIS_AXES_ENABLED",
        uses_model=True,
        cost_sources=("axis",),
        one_line=(
            "Generic data/axes/<id>.yaml classifier w/ prereq enforcement "
            "; PRECIS_AXES_ENABLED=<comma ids> picks which run."
        ),
        doc_skill="precis-overview",
    ),
    ServiceSpec(
        name="briefing_audio",
        label="Briefing audio (TTS)",
        category="audio",
        kind=ServiceKind.PASS,
        ref_pass=True,
        enable_env="PRECIS_BRIEFING_AUDIO_ENABLED",
        requires=frozenset({"tts"}),
        one_line="Narrate the morning news briefing onto the podcast feed.",
        doc_skill="precis-audio-help",
    ),
    ServiceSpec(
        name="cast_audio",
        label="Cast audio (TTS)",
        category="audio",
        kind=ServiceKind.PASS,
        ref_pass=True,
        enable_env="PRECIS_CAST_AUDIO_ENABLED",
        requires=frozenset({"tts"}),
        one_line="Narrate the daily reading-brief + nidra casts.",
        doc_skill="precis-audio-help",
    ),
    ServiceSpec(
        name="backlog_groom",
        label="Backlog groomer",
        category="jobs",
        kind=ServiceKind.PASS,
        ref_pass=True,
        enable_env="PRECIS_BACKLOG_GROOM_ENABLED",
        one_line="Promote open gripes into dispatchable fix_gripe todos.",
        doc_skill="precis-fix-gripe-help",
    ),
    ServiceSpec(
        # precis.workers.diagnose_scan: mints read-only diagnose_gripe
        # jobs for open, undiagnosed gripes — dark like backlog_groom (no
        # default_profiles), a separate flip from it: an operator can run the
        # cheap read-only diagnosis without also arming the FRONTIER-tier
        # autonomous fixer. One switch: its service_config prio
        # (`registers_dark`, no env; PRECIS_DIAGNOSE_SCAN_ENABLED was never
        # read). Arming history: docs/runbooks/fix-gripe-ops.md.
        name="diagnose_scan",
        label="Diagnose scanner",
        category="jobs",
        kind=ServiceKind.PASS,
        ref_pass=True,
        registers_dark=True,
        uses_model=True,
        cost_sources=("diagnose_gripe",),
        one_line="Mint read-only root-cause diagnosis jobs for open gripes.",
        doc_skill="precis-job-help",
    ),
    ServiceSpec(
        # The job_type diagnose_scan mints — kind=JOB (drained by
        # claude_inproc, registered separately above), not PASS. Registers
        # unconditionally (embed_batch/derived_drain shape, sandbox_run's
        # "register the job_type even where its driving pass is off" note):
        # a hand-put diagnose job works everywhere; diagnose_scan's gate
        # controls the auto-mint, not the job_type's existence.
        name="diagnose_gripe",
        label="Diagnose gripe (job)",
        category="jobs",
        kind=ServiceKind.JOB,
        requires=frozenset({"claude_bin", "git", "clones_dir", "claude_config_mount"}),
        uses_model=True,
        cost_sources=("diagnose_gripe",),
        one_line="Read-only root-cause diagnosis appended to a gripe as a "
        "gripe_comment — minted by diagnose_scan, dark by default.",
        doc_skill="precis-job-help",
    ),
    ServiceSpec(
        # The graph gardener (the closed graph-gardener spec): an
        # operator-seeded recurring todo (meta.schedule +
        # executor/job_type) mints the job on each tick; the
        # `graph_garden` service_config row is the on/off gate evaluated
        # per run in the job's dispatch, so the pass is dark until an
        # operator lights it. kind=JOB (drained by job_inproc, registered
        # unconditionally like diagnose_gripe).
        # Proposals only: the job writes `reviews` rows, never graph
        # edits.
        name="graph_garden",
        label="Graph garden (job)",
        category="jobs",
        kind=ServiceKind.JOB,
        uses_model=True,
        cost_sources=("graph_garden",),
        one_line="Proposals-only graph upkeep — merge/split/relink/"
        "prune/tag candidates judged by an LLM, filed to the reviews "
        "ledger; minted by a recurring todo, dark until service_config "
        "lights it.",
        doc_skill="precis-gardener-help",
    ),
    # ── Dark factory job types (td543917: capability placement) ──────
    # The slice, land and release ops run git/claude in a repo checkout on
    # the claiming host: `placement` holds them queued until a host whose
    # heartbeat advertises the tokens claims them. The tick, verdict poll
    # and gripe validation are DB/HTTP-only (job_inproc) and need none.
    ServiceSpec(
        name="run_slice",
        label="Run slice (job)",
        category="jobs",
        kind=ServiceKind.JOB,
        # ``builder`` = any lane binary (gr676054): a builder fleet host
        # may carry kimi/codex/devin without claude; ``placement_requires``
        # substitutes the picked/pinned adapter's ``<a>_bin`` token per job.
        placement=frozenset(
            {"repo_checkout", "builder", "git", "gate_image", "uv_bin"}
        ),
        uses_model=True,
        one_line="One slice headless: its lane's CLI in a worktree of the "
        "host's checkout; a clean exit mints land_slice.",
        doc_skill="precis-job-help",
    ),
    ServiceSpec(
        name="land_slice",
        label="Land slice (job)",
        category="jobs",
        kind=ServiceKind.JOB,
        # ``gh_bin`` over run_slice's floor: the drift helper and the PR
        # close shell out to ``gh`` (gr702380).
        placement=frozenset({"repo_checkout", "git", "gate_image", "uv_bin", "gh_bin"}),
        one_line="Land a slice's branch with scripts/ship --quick on the "
        "host that ran it.",
        doc_skill="precis-job-help",
    ),
    ServiceSpec(
        name="repo_release",
        label="Repo release (job)",
        category="jobs",
        kind=ServiceKind.JOB,
        placement=frozenset({"repo_checkout", "git"}),
        one_line="Release a second repo mechanically: version bump, push, "
        "CI wait, tag (refused until a profile names a releaser).",
        doc_skill="precis-job-help",
    ),
    ServiceSpec(
        name="pin_bump",
        label="Pin bump (job)",
        category="jobs",
        kind=ServiceKind.JOB,
        placement=frozenset({"repo_checkout", "git"}),
        one_line="Move precis's pin of a released second-repo engine "
        "mechanically, then hand the branch to land_slice (repos whose "
        "profile names it as pinner: catpath).",
        doc_skill="precis-job-help",
    ),
    ServiceSpec(
        name="reap_worktrees",
        label="Reap worktrees (job)",
        category="jobs",
        kind=ServiceKind.JOB,
        placement=frozenset({"repo_checkout", "git"}),
        one_line="Run scripts/reap-worktrees on demand and report local worktree "
        "and branch outcomes.",
        doc_skill="precis-job-help",
    ),
    ServiceSpec(
        name="release_cut",
        label="Release cut (job)",
        category="jobs",
        kind=ServiceKind.JOB,
        placement=frozenset({"repo_checkout", "git"}),
        one_line="Cut release/r<N> with scripts/release --cut-only in the "
        "host's checkout.",
        doc_skill="precis-job-help",
    ),
    ServiceSpec(
        name="release_deploy",
        label="Release deploy (job)",
        category="jobs",
        kind=ServiceKind.JOB,
        placement=frozenset({"repo_checkout", "git"}),
        one_line="Deploy an approved release with scripts/release "
        "--deploy-only on the release owner's host.",
        doc_skill="precis-job-help",
    ),
    ServiceSpec(
        name="release_confirm",
        label="Release confirm (job)",
        category="jobs",
        kind=ServiceKind.JOB,
        placement=frozenset({"repo_checkout", "git"}),
        one_line="Attest the deployed runtime (worker heartbeat shas, the "
        "web's boot sha when release.health_url is set), then "
        "scripts/round deploy --confirm-runtime and close on the release "
        "owner's host.",
        doc_skill="precis-job-help",
    ),
    ServiceSpec(
        name="ci_red_digest",
        label="CI red digest (job)",
        category="jobs",
        kind=ServiceKind.JOB,
        placement=frozenset({"repo_checkout", "git"}),
        uses_external=("github",),
        one_line="Digest the red check.yml run (scripts/ci-failed) into a "
        "brief: comment for the release-fix fixer; probe mode reports what "
        "the factory credential may read.",
        doc_skill="precis-job-help",
    ),
    ServiceSpec(
        name="ci_rerun",
        label="CI rerun (job)",
        category="jobs",
        kind=ServiceKind.JOB,
        placement=frozenset({"repo_checkout", "git"}),
        uses_external=("github",),
        one_line="Re-fire a red check.yml run's failed jobs "
        "(scripts/ci-rerun), once per run id, after a validated "
        "non-repro fix session.",
        doc_skill="precis-job-help",
    ),
    ServiceSpec(
        name="plan_dispatch",
        label="Plan dispatch tick (job)",
        category="jobs",
        kind=ServiceKind.JOB,
        one_line="Dark-factory tick: gates, loops, reviews, phases, one job "
        "per doable plan task, hygiene.",
        doc_skill="precis-job-help",
    ),
    ServiceSpec(
        name="factory_rescue_tick",
        label="Factory rescue tick (job)",
        category="jobs",
        kind=ServiceKind.JOB,
        one_line="Dark-factory stall watchdog: send plan nodes silent "
        "past their stage deadline to rescue, tick heartbeat included.",
        doc_skill="precis-job-help",
    ),
    ServiceSpec(
        # The same tick as ``plan_dispatch`` above, run as a worker PASS by a
        # dedicated lane (``--only plan_tick``) instead of a job minted by the
        # recurring todo. No ``default_profiles`` and no ``enable_env``:
        # opt-in via ``--only`` only, so exactly one lane claims it.
        name="plan_tick",
        label="Plan tick (pass)",
        category="jobs",
        kind=ServiceKind.PASS,
        ref_pass=True,
        default_profiles=frozenset(),
        one_line="Dark-factory tick as a pass: gates, loops, reviews, phases, "
        "dispatch, hygiene — for a dedicated lane.",
        doc_skill="precis-job-help",
    ),
    ServiceSpec(
        name="ci_verdict_poll",
        label="CI verdict poll (job)",
        category="jobs",
        kind=ServiceKind.JOB,
        uses_external=("github",),
        one_line="Record check.yml's verdict for a release cut on the plan root.",
        doc_skill="precis-job-help",
    ),
    ServiceSpec(
        name="release_poll",
        label="Release poll (job)",
        category="jobs",
        kind=ServiceKind.JOB,
        uses_external=("github",),
        one_line="Mint one release-pass plan when main is ahead of prod "
        "and nothing is in flight.",
        doc_skill="precis-job-help",
    ),
    ServiceSpec(
        name="weekly_report",
        label="Weekly report (job)",
        category="jobs",
        kind=ServiceKind.JOB,
        one_line="Collect factory numbers into report tables; optional draft section.",
        doc_skill="precis-job-help",
    ),
    ServiceSpec(
        name="gripe_validate",
        label="Gripe validate (job)",
        category="jobs",
        kind=ServiceKind.JOB,
        one_line="Close STATUS:verify gripes whose resolved sha is in prod.",
        doc_skill="precis-job-help",
    ),
    ServiceSpec(
        name="figure_render",
        label="Figure PNG render (job)",
        category="jobs",
        kind=ServiceKind.JOB,
        one_line="Rasterize an editable SVG canvas to a stored PNG in process.",
        doc_skill="precis-figure-help",
    ),
    ServiceSpec(
        # gr592838: a PDF export compiles through ``latexmk`` — a host
        # capability, not an executor property. ``placement`` (check-only,
        # td543917) holds the row queued on hosts whose heartbeat doesn't
        # advertise ``latexmk`` — on EVERY claim path, so a
        # ``claude_inproc`` claim on a TeX-less box waits for a capable
        # one instead of producing a PDF-less run — and the sweeper's
        # ``_alert_unschedulable_jobs`` pages when no live host offers it.
        name="draft_export",
        label="Draft export (job)",
        category="jobs",
        kind=ServiceKind.JOB,
        placement=frozenset({"latexmk"}),
        one_line="Render a draft to LaTeX and compile a PDF — needs a TeX "
        "toolchain (latexmk) on the claiming host.",
        doc_skill="precis-job-help",
    ),
    ServiceSpec(
        name="lane_health",
        label="Lane health probe (job)",
        category="jobs",
        kind=ServiceKind.JOB,
        # The probe must run where the sessions run (gr588221 review) —
        # anchored on ``claude_bin``, not run_slice's ``builder`` floor
        # (gr676054): its load-bearing read is the claude auth ping,
        # which a claude-less builder host could only stamp ``unprobed``.
        # The other lane CLIs absent report unprobed by design.
        placement=frozenset({"repo_checkout", "claude_bin", "git"}),
        one_line="Hourly credential probe per enabled lane: red parks it "
        "out of dispatch, green unparks; enabled stays the human switch.",
        doc_skill="precis-job-help",
    ),
    # Inbound pull requests (td543749): the poll is DB/HTTP-only; dep_check
    # (git + uv) and pr_action (gh) run on a slice host with the checkout.
    ServiceSpec(
        name="pr_poll",
        label="PR poll (job)",
        category="jobs",
        kind=ServiceKind.JOB,
        uses_external=("github",),
        one_line="Mint one pr-intake plan per open pull request, class "
        "decided in code.",
        doc_skill="precis-job-help",
    ),
    ServiceSpec(
        name="dep_check",
        label="Dependabot lock check (job)",
        category="jobs",
        kind=ServiceKind.JOB,
        placement=frozenset({"repo_checkout", "git"}),
        one_line="Resolve a Dependabot PR's lock for python 3.12/3.13 with "
        "uv --no-build; relock on the PR branch when stale.",
        doc_skill="precis-job-help",
    ),
    ServiceSpec(
        name="pr_action",
        label="PR action (job)",
        category="jobs",
        kind=ServiceKind.JOB,
        placement=frozenset({"repo_checkout", "git"}),
        uses_external=("github",),
        one_line="Act on an answered PR decision: let the land run, mint the "
        "fix slice, or comment/close on GitHub with gh.",
        doc_skill="precis-job-help",
    ),
    # The catalyst engine job types (gr543909): each imports `autocatpath` in
    # its dispatch, which only the `[catalyst]` venvs carry. An unpinned job
    # claimed by a node without it failed in 0.1 s on ModuleNotFoundError;
    # `placement` holds it queued until a host advertising `autocatpath` claims.
    # `has_mace` (gr548810 follow-up) marks the two that also need the MLIP
    # backend — kinetics re-measures gas/slab ledger refs, modes builds the
    # model calculator — and are minted UNPINNED, so the gateway's catch-all
    # `--profile all` worker (engine but no mace) could claim them and write
    # garbage. The rest stay `autocatpath`-only: seed/explore/coverage pin
    # `target_node` at mint (an unrouted mint is the EMT demo — deliberately
    # not mace-gated), aggregate is pure numpy, revalidate loads no MLIP.
    *(
        ServiceSpec(
            name=_name,
            label=f"{_name} (job)",
            category="jobs",
            kind=ServiceKind.JOB,
            placement=frozenset(_placement),
            one_line=_line,
            doc_skill="precis-pathway-help",
        )
        for _name, _line, _placement in (
            (
                "autocatpath_explore",
                "Legacy in-process reaction-network exploration.",
                {"autocatpath"},
            ),
            (
                "autocatpath_seed",
                "One (model, seed) unit of a pathway exploration.",
                {"autocatpath"},
            ),
            (
                "autocatpath_aggregate",
                "Combine seed partials into the pathway result.",
                {"autocatpath"},
            ),
            (
                "autocatpath_kinetics",
                "Refresh a stored pathway's kinetics and sweep.",
                {"autocatpath", "has_mace"},
            ),
            (
                "autocatpath_modes",
                "Measure missing normal modes on a stored pathway.",
                {"autocatpath", "has_mace"},
            ),
            (
                "autocatpath_revalidate",
                "Re-run a stored result from its manifest.",
                {"autocatpath"},
            ),
            (
                "surface_coverage_scan",
                "One model's coverage anchors on a slab.",
                {"autocatpath"},
            ),
        )
    ),
    ServiceSpec(
        # Gripe pipeline v2 slice 3 (precis.workers.gripe_triage): the
        # 15-minute `gripe_triage` scheduler cadence fires the pass; this
        # row names the service so `precis service` can light it. NO
        # `default_profiles` and no rotation wiring (ref_pass=False): the
        # pass is dark until a service_config row (prio > 0) lights it.
        # uses_model: one hosted Sonnet-class batch call per lit tick.
        name="gripe_triage",
        label="Gripe triage",
        category="health",
        kind=ServiceKind.PASS,
        # The batch call goes through claude_p-class transports — can't
        # containerize; the cadence's `eligible` mirrors this strictly.
        needs_claude="cli",
        uses_model=True,
        cost_sources=("gripe_triage",),
        one_line="15-minute LLM tick over the oldest open gripes — one "
        "batch call writes fix:/cluster:/size:/PRIO + STATUS:triaged, "
        "suggests duplicates, never closes; dark until service_config "
        "lights it.",
        doc_skill="precis-gripe-help",
    ),
    ServiceSpec(
        # gr652333 (precis.workers.asks_triage): the 15-minute
        # `asks_triage` scheduler cadence fires the pass over the asks
        # ("needs you") list; this row names the service so
        # `precis service` can light it. NO `default_profiles` and no
        # rotation wiring (ref_pass=False): dark until a service_config
        # row (prio > 0) lights it.
        # uses_model: one call per untriaged row (≤10/tick) on the
        # registered `asks_triage.tier` setting (default Sonnet-class
        # `big`; `frontier` is the spec's "clever" lift). Terminal rows
        # (needs-terminal/credentials) bypass the model — kept by rule
        # (gr812552).
        name="asks_triage",
        label="Asks triage",
        category="health",
        kind=ServiceKind.PASS,
        # The per-row call goes through claude_p-class transports —
        # can't containerize; the cadence's `eligible` mirrors this.
        needs_claude="cli",
        uses_model=True,
        cost_sources=("asks_triage",),
        one_line="15-minute LLM tick over the untriaged asks rows — "
        "resolves, routes (coordinator queue / chore batch) or rewrites "
        "each with an asks-triage: stamp; terminal rows keep by rule "
        "with no call; dark until service_config lights it.",
        doc_skill="precis-todo-help",
    ),
    ServiceSpec(
        name="pool_refresh",
        label="Pool refresh",
        category="health",
        kind=ServiceKind.PASS,
        one_line="10-minute model-free Codex fleet usage and Devin pause refresh; "
        "dark until service_config lights it.",
        doc_skill="precis-llm-ops-help",
    ),
    ServiceSpec(
        name="transcript_audit",
        label="Transcript audit",
        category="health",
        kind=ServiceKind.PASS,
        one_line="30-minute model-free sampler of closed factory chains; "
        "mints claude-sub audit tasks, dark until service_config lights it.",
        doc_skill="precis-work-help",
    ),
    ServiceSpec(
        # gr595545 (plans/outcome.py): the expensive half of the hard-gate
        # / sampled-quality split — mints one judge plan per flagged
        # run_slice job and lands `verdict:` on meta.verdict. No model
        # call of its own (the minted session is the spend); dark until
        # service_config lights it.
        name="run_quality",
        label="Run quality review",
        category="health",
        kind=ServiceKind.PASS,
        one_line="30-minute model-free pass: mints big-model judge plans "
        "for runs the outcome sampler flagged, lands their verdicts; "
        "dark until service_config lights it.",
        doc_skill="precis-work-help",
    ),
    ServiceSpec(
        # Dark factory intake (precis.workers.gripe_dispatch, td564019 cut
        # 3): the 10-minute `gripe_dispatch` scheduler cadence fires the
        # pass; this row names the service so `precis service` can light
        # it. NO `default_profiles`, no rotation wiring (ref_pass=False):
        # dark until a service_config row (prio > 0) lights it. No model
        # call: it only mints plan todos.
        name="gripe_dispatch",
        label="Gripe dispatch",
        category="health",
        kind=ServiceKind.PASS,
        one_line="10-minute tick that mints a gripe-fix-direct chain per free "
        "code-lane slot for the hottest fix:code/skill/docs/web/mcp gripe "
        "with no chain yet; dark until service_config lights it.",
        doc_skill="precis-work-help",
    ),
    ServiceSpec(
        # 2026-10 dream hygiene (precis.workers.dream_consolidate): the
        # daily `dream_consolidate` scheduler cadence fires the pass; this
        # row names the service so `precis service` can light it. NO
        # `default_profiles` and no rotation wiring (ref_pass=False): dark
        # until a service_config row (prio > 0) lights it — and even lit it
        # only reports until `dream_consolidate.dry_run` is set off.
        name="dream_consolidate",
        label="Dream consolidation sweep",
        category="health",
        kind=ServiceKind.PASS,
        one_line="Retire stale dreams under supersedes summaries — dark "
        "until service_config lights it, then dry-run until "
        "dream_consolidate.dry_run is disarmed.",
        doc_skill="precis-memory-help",
    ),
    ServiceSpec(
        name="watch_poll",
        label="Citation-forward watcher",
        category="acquisition",
        kind=ServiceKind.PASS,
        ref_pass=True,
        uses_external=("s2",),
        one_line="Poll S2 for papers citing due salient papers; mint stubs.",
        doc_skill="precis-overview",
    ),
    ServiceSpec(
        # gr606462: the nightly competency check (mesh_eval/competency.py).
        # Standing trigger is the daily `competency_check` scheduler
        # cadence; no `default_profiles`, no rotation wiring.
        name="competency_check",
        label="Competency check",
        category="health",
        kind=ServiceKind.PASS,
        one_line="Nightly: run quest competency questions against the "
        "evidence graph; alert on forbidden hits and dropped handles.",
        doc_skill="precis-overview",
    ),
    ServiceSpec(
        # gr513769: the OpenAlex cited-by watch (workers/citer_watch.py).
        # No `default_profiles`: the STANDING trigger is the daily
        # `citer_watch` scheduler cadence, which fires and advances its
        # lease while dark — the pass no-ops until a service_config row
        # lights `citer_watch` (prio > 0), so enabling is the prod flag
        # `precis service prio '*' citer_watch 1`. This registration is
        # for a manual `--only citer_watch` run only (the operator
        # escape hatch: enabled=True, still under the daily mint cap).
        name="citer_watch",
        label="OpenAlex cited-by watch",
        category="acquisition",
        kind=ServiceKind.PASS,
        ref_pass=True,
        uses_external=("openalex",),
        one_line="Poll OpenAlex for new works citing used held papers; "
        "top scorers mint stubs under a daily cap; dark until lit.",
        doc_skill="precis-overview",
    ),
    ServiceSpec(
        # gr690851: the preprint→published upgrade sweep
        # (precis.workers.preprint_upgrade). For a cited preprint with a
        # discoverable published version it mints/folds the published
        # paper (S2 externalIds linkage or a high-confidence title match
        # only — never a weak one), links published--supersedes-->preprint
        # and soft-retires the preprint (STATUS tag, ref kept); the shared
        # cite resolver + the draft retraction walk then resolve the cite
        # to the real Crossref DOI instead of a permanent "never checked".
        # Same dark-by-default shape as citer_watch just above: this
        # registration is for a manual `--only preprint_upgrade` run; the
        # live gate is a service_config row.
        name="preprint_upgrade",
        label="Preprint → published upgrade",
        category="acquisition",
        kind=ServiceKind.PASS,
        ref_pass=True,
        enable_env="PRECIS_PREPRINT_UPGRADE_ENABLED",
        uses_external=("s2", "crossref"),
        one_line="Upgrade cited preprints to their published version "
        "(S2-linked or high-confidence title match), soft-retiring the "
        "preprint so the retraction watch can check the cite.",
        doc_skill="precis-overview",
    ),
    ServiceSpec(
        # gr543879: the upstream issue/PR watch (workers/upstream_watch.py).
        # Same dark-by-default shape as citer_watch just above: the
        # STANDING trigger is the daily `upstream_watch` scheduler
        # cadence, which fires and advances its lease while dark — the
        # pass no-ops until a service_config row lights `upstream_watch`
        # (prio > 0), so enabling is the prod flag
        # `precis service prio '*' upstream_watch 1`. This registration is
        # for a manual `--only upstream_watch` run only.
        name="upstream_watch",
        label="Upstream issue watch",
        category="acquisition",
        kind=ServiceKind.PASS,
        ref_pass=True,
        uses_external=("github",),
        one_line="Daily watch of issues/PRs we filed on repos we do not "
        "own; movement flags the upstream:-tagged waiting todo or mints "
        "one; dark until lit.",
        doc_skill="precis-overview",
    ),
    ServiceSpec(
        # gr519676: the gripe auto-close prod check
        # (workers/gripe_autoclose.py). Same dark-by-default shape as
        # citer_watch just above: the STANDING trigger is the hourly
        # `gripe_autoclose` scheduler cadence, which fires and advances
        # its lease while dark — the pass no-ops until a service_config
        # row lights `gripe_autoclose` (prio > 0), so enabling is the
        # prod flag `precis service prio '*' gripe_autoclose 1`. This
        # registration is for a manual `--only gripe_autoclose` run only
        # (the operator escape hatch: enabled=True).
        name="gripe_autoclose",
        label="Gripe auto-close prod check",
        category="health",
        kind=ServiceKind.PASS,
        ref_pass=True,
        one_line="Run a gripe's meta.fix.check when its landed sha "
        "reaches prod; close on pass, close + refile a linked triage "
        "gripe on fail; dark until lit.",
        doc_skill="precis-gripe-loop-help",
    ),
    ServiceSpec(
        # gr543714: the novel-ideas digest (workers/idea_feed.py). Same
        # dark-by-default shape as citer_watch/upstream_watch above: the
        # STANDING trigger is the daily `idea_feed` scheduler cadence,
        # which fires and advances its lease while dark — the pass no-ops
        # until a service_config row lights `idea_feed` (prio > 0), so
        # enabling is the prod flag `precis service prio '*' idea_feed 1`.
        # This registration is for a manual `--only idea_feed` run only.
        name="idea_feed",
        label="Novel-ideas digest",
        category="acquisition",
        kind=ServiceKind.PASS,
        ref_pass=True,
        uses_model=True,
        uses_external=("arxiv", "hackernews"),
        cost_sources=("idea_feed",),
        one_line="Daily arXiv-RSS + HN top/show digest judged for novelty "
        "and relevance against pillars + open quests; one digest todo "
        "per run, $1/day judge cap; dark until lit.",
        doc_skill="precis-overview",
    ),
    ServiceSpec(
        # gr743232: the /eye walk → asked-queue bridge
        # (workers/walk_cards.py). No `default_profiles`: the STANDING
        # trigger is the daily `walk_cards` scheduler cadence; this
        # registration is for a manual `--only walk_cards` run only.
        # Unlike the dark-by-default watches above the pass is LIT — the
        # ruling is a standing product behaviour (pure local SQL, no
        # LLM/external spend, idempotent per owner+concept).
        name="walk_cards",
        label="/eye walk → card queue",
        category="discovery",
        kind=ServiceKind.PASS,
        ref_pass=True,
        one_line="Queue concepts met walking /eye via twin:asked "
        "(source=walk) so the forge mints them under its daily cap.",
        doc_skill="precis-anki-help",
    ),
    ServiceSpec(
        name="news_poll",
        label="News ingestion",
        category="acquisition",
        kind=ServiceKind.PASS,
        ref_pass=True,
        uses_external=("news-feeds",),
        one_line="Walk the news feed registry, mint new news refs.",
        doc_skill="precis-overview",
    ),
    ServiceSpec(
        # gr264357: the JLCPCB catalog ingest, wired at last — prod `parts`
        # was EMPTY because nothing ever called the parsing layer in
        # precis.vendor.catalog. Same shape as watch_poll/news_poll just
        # above: no `default_profiles`, so this registers a pass only for
        # a manual/ad-hoc `--only parts_refresh` run. The STANDING trigger
        # is the `parts_refresh` scheduler-lease cadence (workers/
        # scheduler.py CADENCES, daily, host-agnostic — the catalog moves
        # slowly). Dark (clean no-op) without JLCPCB Open API credentials —
        # the community jlcparts-dump bulk load stays the manual
        # `precis pcb refresh-parts --from-sqlite` CLI verb, not this pass.
        # See the retired pcb-guided-place-route spec (deleted 2026-11;
        # git history) "Footprint + catalog reality" (the PREREQUISITE
        # bullet) for the full context.
        name="parts_refresh",
        label="JLCPCB catalog refresh (Open API cursor walk)",
        category="acquisition",
        kind=ServiceKind.PASS,
        ref_pass=True,
        uses_external=("jlcpcb",),
        one_line="Resume the JLCPCB Open API `lastKey` cursor walk into "
        "`parts` (checkpointed, bounded per cycle); daily cadence.",
        doc_skill="precis-part-select-help",
    ),
    ServiceSpec(
        # me693596 slice 3: the standing
        # refresh over the public OpenAlex works dump. Same shape as
        # parts_refresh just above: no `default_profiles`, so this registers
        # a pass only for a manual/dedicated `--only openalex_snapshot` run —
        # the STANDING runner is the `worker-oasnap` unit playbook 20f
        # renders on `precis_capabilities.openalex_snapshot` hosts (the data
        # node: most local disk, wired uplink; a 675 GB full read must not
        # multiply across every `worker_system` host). The pass paces itself:
        # ~30d `_throttle.due` on `openalex_snapshot:last_run`, then the
        # manifest `date` diff makes most ticks a cheap no-op.
        name="openalex_snapshot",
        label="OpenAlex snapshot cites refresh",
        category="acquisition",
        kind=ServiceKind.PASS,
        ref_pass=True,
        uses_external=("openalex-snapshot",),
        one_line="Diff the OpenAlex works release into openalex_cite_edges "
        "(new/changed folders, deletion log, mint); ~30d cadence.",
        doc_skill="precis-overview",
    ),
    ServiceSpec(
        # email-kind slice 3. Dark until a `service prio` row lights it on one
        # host (PRECIS_MAIL_POLL_ENABLED is not read live and the deploy seed
        # task does not seed it) — no default profile, so it doesn't poll the
        # same mailbox from every node (a per-account lease that would make every-node safe is the
        # §15i scheduler, still dark). Per-account cadence + IMAP-error backoff
        # live in the pass; it fetches new bodies (BODY.PEEK) + depth-0 scans.
        name="mail_poll",
        label="Mailbox poll + depth-0 scan",
        category="acquisition",
        kind=ServiceKind.PASS,
        ref_pass=True,
        enable_env="PRECIS_MAIL_POLL_ENABLED",
        uses_external=("imap",),
        one_line="Poll email accounts for new mail; inline depth-0 injection scan.",
        doc_skill="precis-email-help",
    ),
    ServiceSpec(
        # email slice 4: the deep rung of the injection cascade. Leases depth-0
        # verdicts (email_scan_pending_idx), re-fetches the body from IMAP,
        # scores it with a local model (+ optional depth-2 escalate), and raises
        # an alert on `high`. DARK — no default profile; lit by a `service
        # prio` row (PRECIS_INJECT_SCAN_ENABLED is not read live and the deploy
        # seed task does not seed it) on the agent host where the
        # local model proxy resolves, alongside mail_poll.
        name="inject_scan",
        label="Email injection scan (depth 1/2)",
        category="acquisition",
        kind=ServiceKind.PASS,
        ref_pass=True,
        enable_env="PRECIS_INJECT_SCAN_ENABLED",
        uses_model=True,
        uses_external=("imap",),
        cost_sources=("inject_scan",),
        one_line="Model-score flagged email for prompt injection; quarantine on high.",
        doc_skill="precis-email-help",
    ),
    ServiceSpec(
        name="briefing",
        label="Morning briefing",
        category="review",
        kind=ServiceKind.PASS,
        ref_pass=True,
        uses_model=True,
        one_line="Summarize recent news refs into a dated digest.",
        doc_skill="precis-overview",
    ),
    ServiceSpec(
        name="dream_agent",
        label="Dream agent",
        category="review",
        kind=ServiceKind.PASS,
        ref_pass=True,
        needs_claude="agent",
        uses_model=True,
        uses_external=("anthropic",),
        prompt_env="PRECIS_DREAM_PROMPT_PATH",
        one_line="Reflective memory pass — §A scheduler-lease cadence "
        "(host-pinned to the agent host, PRECIS_DREAM_AGENT), default 15-min knob.",
        doc_skill="precis-overview",
        introspect=AgentIntrospect(
            # §A: the standalone com.precis.dream LaunchDaemon (dream-pass.sh)
            # is retired — dream_agent's trigger is now the `dream_agent`
            # scheduler cadence, running inside com.precis.worker (post-§L-b
            # collapsed unit; the old com.precis.worker-agent label is stale).
            launchd_label="com.precis.worker",
            model_default="",
            tier_default=Tier.BIG,
            model_env="PRECIS_DREAM_AGENT_MODEL",
            directive_prompt_env="PRECIS_DREAM_PROMPT_PATH",
            disallowed_tools=("WebFetch", "WebSearch"),
            max_turns=20,
            timeout_s=600,
            env_keys=(
                "PRECIS_DREAM_AGENT",
                "PRECIS_DREAM_AGENT_MODEL",
                "PRECIS_DREAM_PROMPT_PATH",
                "PRECIS_MCP_CONFIG",
                "PRECIS_DATABASE_URL",
                "PRECIS_PROCESS",
            ),
            gating=(
                ("PRECIS_DREAM_AGENT", "must be '1' / 'true' to run"),
                (
                    "PRECIS_MCP_CONFIG",
                    "must point at a readable file — the agent-profile marker "
                    "`eligible()` checks (a dream's whole deliverable is precis "
                    "tool calls)",
                ),
                ("PRECIS_DATABASE_URL", "runtime can't load without it"),
            ),
            # No wrapper script (§A) — dream-pass.sh is retired; the
            # com.precis.worker-agent plist sets the env directly.
        ),
    ),
    # ── Standalone daemons (separate processes, not gate flags) ─────
    ServiceSpec(
        name="embedder",
        label="Embedder (serve-embeddings)",
        category="daemon",
        kind=ServiceKind.DAEMON,
        one_line="Per-host bge-m3 model server the worker calls (/readyz).",
        doc_skill="precis-overview",
    ),
    ServiceSpec(
        name="web",
        label="Web UI (uvicorn)",
        category="daemon",
        kind=ServiceKind.DAEMON,
        one_line="The precis_web browser UI (the web host).",
        doc_skill="precis-overview",
    ),
    ServiceSpec(
        name="asa_bot",
        label="asa-bot (Discord)",
        category="daemon",
        kind=ServiceKind.DAEMON,
        uses_external=("discord",),
        one_line="The Discord bridge — our only Discord interface.",
        doc_skill="precis-overview",
    ),
    ServiceSpec(
        name="watch",
        label="Paper ingestor (watch)",
        category="daemon",
        kind=ServiceKind.DAEMON,
        one_line="Inline PDF-inbox ingestor (precis_add).",
        doc_skill="precis-overview",
    ),
    # ── LLM serving endpoint ────────────────────────────────────────
    ServiceSpec(
        name="llama_swap",
        label="llama-swap (VRAM swapper)",
        category="serving",
        kind=ServiceKind.SERVING,
        one_line="Per-node VRAM model-swapper serving local inference.",
        doc_skill="precis-llm-help",
    ),
    # ── Compute services (derived lane; GPU / container per job) ─────
    ServiceSpec(
        name="struct_relax",
        label="Structure relax (DFT/MLP)",
        category="compute",
        kind=ServiceKind.COMPUTE,
        requires=frozenset({"gpu"}),
        one_line="GPAW / ML-potential relax on a GPU node.",
        doc_skill="precis-structure-help",
    ),
    ServiceSpec(
        name="electronic_analysis",
        label="Electronic analysis (DFT single point)",
        category="compute",
        kind=ServiceKind.COMPUTE,
        requires=frozenset({"gpu"}),
        one_line=(
            "GPAW single point on a stored geometry; stamps Bader/d-band/"
            "PDOS/COHP descriptors on the structure."
        ),
        doc_skill="precis-structure-help",
    ),
    ServiceSpec(
        name="struct_search",
        label="Structure search (AGOX/GOFEE)",
        category="compute",
        kind=ServiceKind.COMPUTE,
        requires=frozenset({"gpu"}),
        one_line=(
            "AGOX/GOFEE surrogate structure search on the GPU node; write "
            "back the top-K distinct candidates as structure rows."
        ),
        doc_skill="precis-structure-help",
    ),
    ServiceSpec(
        name="struct_neb",
        label="Structure NEB edge (CI-NEB)",
        category="compute",
        kind=ServiceKind.COMPUTE,
        requires=frozenset({"gpu"}),
        one_line=(
            "One CI-NEB edge between two structure endpoints on the GPU "
            "node; sinks the band, trust records and TS design."
        ),
        doc_skill="precis-structure-help",
    ),
    ServiceSpec(
        name="struct_md",
        label="Structure MD run (NVT Langevin)",
        category="compute",
        kind=ServiceKind.COMPUTE,
        requires=frozenset({"gpu"}),
        one_line=(
            "One NVT Langevin MD run on a structure on the GPU node; sinks "
            "the extXYZ trajectory and the MSD/RDF summaries."
        ),
        doc_skill="precis-structure-help",
    ),
    ServiceSpec(
        name="fold",
        label="AlphaFold3 fold",
        category="compute",
        kind=ServiceKind.COMPUTE,
        requires=frozenset({"gpu"}),
        one_line="AlphaFold3 structure prediction on the GPU node.",
        doc_skill="precis-overview",
    ),
)


#: Fast lookup by ``name``.
class _ServicesByName(dict[str, "ServiceSpec"]):
    """``SERVICES_BY_NAME``: the built-in rows, plus the installed plugins' job
    types' rows, which are added the first time the dict is read. They are not
    added at import: a plugin's job-type module imports this module (through
    the executors), so discovering the plugins while this module is being
    imported meets half-initialised modules and loses job types."""

    def _fill(self) -> None:
        _ensure_plugin_services()

    def __getitem__(self, key: str) -> ServiceSpec:
        self._fill()
        return super().__getitem__(key)

    def get(self, key: str, default: Any = None) -> Any:
        self._fill()
        return super().get(key, default)

    def __contains__(self, key: object) -> bool:
        self._fill()
        return super().__contains__(key)

    def __iter__(self) -> Iterator[str]:
        self._fill()
        return super().__iter__()

    def __len__(self) -> int:
        self._fill()
        return super().__len__()

    def keys(self) -> Any:
        self._fill()
        return super().keys()

    def values(self) -> Any:
        self._fill()
        return super().values()

    def items(self) -> Any:
        self._fill()
        return super().items()


SERVICES_BY_NAME: dict[str, ServiceSpec] = _ServicesByName(
    {s.name: s for s in SERVICES}
)


def service_names_for_profile(profile: Profile) -> frozenset[str]:
    """Pass names that run in ``profile``'s default rotation.

    ``cli/worker.py`` derives its ``system_passes`` / ``agent_passes``
    from this instead of the old hand-written ``frozenset`` literals.

    ``"all"`` (§L-a collapsed-worker enablement, one-worker-per-host) is
    not a real ``default_profiles`` member on any :class:`ServiceSpec` —
    it's the union of the ``system`` and ``agent`` rotations, for the
    single collapsed worker that eventually replaces both split units on
    a host. Handled here, not at call sites, so ``--profile all`` reads
    like any other profile everywhere else in ``cli/worker.py``.
    """
    if profile == "all":
        return service_names_for_profile("system") | service_names_for_profile("agent")
    return frozenset(s.name for s in SERVICES if profile in s.default_profiles)


def enable_env_for(name: str) -> str | None:
    """The extra ``PRECIS_*_ENABLED`` flag for pass ``name``, if any."""
    spec = SERVICES_BY_NAME.get(name)
    return spec.enable_env if spec is not None else None


def agent_specs() -> tuple[ServiceSpec, ...]:
    """The passes that carry an :class:`AgentIntrospect` (the /env list)."""
    return tuple(s for s in SERVICES if s.introspect is not None)


def plugin_service_rows(
    specs: Mapping[str, Any], taken: Container[str]
) -> tuple[ServiceSpec, ...]:
    """The :class:`ServiceSpec` rows plugin job types declare (their
    ``JobTypeSpec.service``). A row is kept only when it is a JOB row named
    like its job type and no built-in row already holds the name."""
    rows: list[ServiceSpec] = []
    for name, spec in specs.items():
        row = getattr(spec, "service", None)
        if row is None:
            continue
        if not isinstance(row, ServiceSpec) or row.name != name:
            log.warning(
                "job type %r: its service row is not a ServiceSpec of that name", name
            )
            continue
        if row.kind is not ServiceKind.JOB:
            log.warning("job type %r: its service row must be kind JOB", name)
            continue
        if isinstance(taken, dict):  # read without the lazy fill
            held = dict.get(taken, name)
            present = dict.__contains__(taken, name)
        else:
            held, present = None, name in taken
        if held is row:
            continue  # this very row is already in: a second merge is a no-op
        if present:
            log.warning(
                "job type %r: a built-in service row already has the name", name
            )
            continue
        rows.append(row)
    return tuple(rows)


def merge_plugin_service_rows(specs: Mapping[str, Any]) -> None:
    """Add the plugin job types' service rows to ``SERVICES_BY_NAME`` (in
    place, so modules that imported the dict see them) and to the tuple
    :func:`all_services` returns. Idempotent: the row already present for a
    name is kept without a warning; only a clash with a *different* row (a
    built-in's, say) is logged and skipped."""
    global _PLUGIN_ROWS
    extra = plugin_service_rows(specs, SERVICES_BY_NAME)
    if extra:
        _PLUGIN_ROWS = (*_PLUGIN_ROWS, *extra)
        dict.update(SERVICES_BY_NAME, {s.name: s for s in extra})


#: The plugin rows merged so far (``SERVICES`` itself stays the built-in table).
_PLUGIN_ROWS: tuple[ServiceSpec, ...] = ()
_PLUGIN_ROWS_FINAL = False
_ENSURING = False


def _ensure_plugin_services() -> None:
    """Merge the installed plugins' job-type rows once their discovery has
    produced a final answer. A re-entrant ask (a plugin module is loading) or
    a discovery that is not final yet returns without marking itself done, so
    the next read tries again."""
    global _PLUGIN_ROWS_FINAL, _ENSURING
    if _PLUGIN_ROWS_FINAL or _ENSURING:
        return
    _ENSURING = True
    try:
        from precis.workers import job_types

        merge_plugin_service_rows(job_types._get_plugin_specs())
        _PLUGIN_ROWS_FINAL = job_types._plugin_discovery_final()
    finally:
        _ENSURING = False


def all_services() -> tuple[ServiceSpec, ...]:
    """Every service row: the built-ins (:data:`SERVICES`) then the installed
    plugins' job-type rows."""
    _ensure_plugin_services()
    return (*SERVICES, *_PLUGIN_ROWS)


__all__ = [
    "SERVICES",
    "SERVICES_BY_NAME",
    "AgentIntrospect",
    "Profile",
    "ServiceKind",
    "ServiceSpec",
    "agent_specs",
    "all_services",
    "enable_env_for",
    "merge_plugin_service_rows",
    "plugin_service_rows",
    "service_names_for_profile",
]
